"""Painel web do controlador (run --painel): mostra o estado do semáforo e da ambulância.

- DashboardState: retrato do estado, alimentado pelo laço do controlador, pela thread do MQTT,
  pela thread da câmera e pelo log. Só copia números (lock curto): não atrasa o heartbeat.
- EventLogHandler: os logs do controlador (fases, decisões de verde, emergência, ESP32) viram a
  linha do tempo do painel.
- DashboardServer: HTTP da biblioteca padrão numa thread. GET / (página), /api/estado (JSON),
  /camera.mjpg (último quadro da câmera). Só leitura: o painel não comanda nada.

Sem cv2 e sem MQTT aqui: o quadro da câmera chega pronto em JPEG (vision.encode_jpeg).
"""

from __future__ import annotations

import json
import logging
import math
import threading
import time
from collections import deque
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from .phases import Phase, PhaseController, Timing
from .protocol import ROAD_GROUP, ROADS

HTML_PATH = Path(__file__).with_name("dashboard.html")

PHASE_INFO = {  # fase -> (grupo, tipo, rótulo)
    Phase.A_GREEN: ("A", "green", "Verde A (N/S)"),
    Phase.A_YELLOW: ("A", "yellow", "Amarelo A (N/S)"),
    Phase.RED_AFTER_A: (None, "red", "Vermelho geral"),
    Phase.B_GREEN: ("B", "green", "Verde B (L/O)"),
    Phase.B_YELLOW: ("B", "yellow", "Amarelo B (L/O)"),
    Phase.RED_AFTER_B: (None, "red", "Vermelho geral"),
}
RSSI_HISTORY_S = 60.0
RSSI_SAMPLE_S = 0.5
MAX_EVENTS = 40


class DashboardState:
    """Retrato do controlador para o painel. Todos os métodos são thread-safe."""

    def __init__(
        self,
        intersection_id: str,
        timing: Timing,
        camera_max_age_s: float = 5.0,
        clock: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
    ) -> None:
        self.intersection_id = intersection_id
        self.timing = timing
        self.camera_max_age_s = camera_max_age_s
        self._clock, self._wall = clock, wall
        self._lock = threading.Lock()
        self._control: dict[str, Any] | None = None
        self._broker: bool | None = None
        self._esp32: dict[str, Any] = {"online": None, "mode": None, "roads": None, "note": None}
        self._policy = None
        self._source = "ciclo fixo"
        self._counts_fn: Callable[[], dict[str, int] | None] | None = None
        self._counts: dict[str, int] | None = None
        self._counts_at: float | None = None
        self._camera_ms: float | None = None
        self._jpeg: bytes | None = None
        self._jpeg_seq = 0
        self._detector = None
        self._scanner = None
        self._emergency: dict[str, Any] | None = None
        self._rssi: deque[tuple[float, float | None]] = deque()
        self._last_sample: float | None = None
        self._events: deque[dict[str, str]] = deque(maxlen=MAX_EVENTS)

    # --- ligações (feitas uma vez, antes do run) ----------------------------------------------

    def attach_policy(self, policy, source: str, counts_fn=None) -> None:
        """QueuePolicy (para explicar o verde) e de onde vem a fila ("câmera", "simulado").
        `counts_fn()` é lida no laço do controlador (ex.: tráfego simulado)."""
        with self._lock:
            self._policy, self._source, self._counts_fn = policy, source, counts_fn

    def attach_emergency(self, detector, scanner=None) -> None:
        """ProximityDetector e BleScanner da ambulância (runner.start_emergency)."""
        with self._lock:
            self._detector, self._scanner = detector, scanner

    # --- entradas ------------------------------------------------------------------------------

    def set_camera(self, counts: dict[str, int], ms: float, jpeg: bytes | None) -> None:
        """Leitura da câmera (thread da câmera): contagem, tempo de leitura e quadro anotado."""
        now = self._clock()
        with self._lock:
            self._counts, self._counts_at, self._camera_ms = dict(counts), now, ms
            if jpeg is not None:
                self._jpeg, self._jpeg_seq = jpeg, self._jpeg_seq + 1

    def set_broker(self, connected: bool) -> None:
        with self._lock:
            self._broker = connected

    def set_esp32_online(self, online: bool) -> None:
        with self._lock:
            self._esp32["online"] = online

    def set_esp32_state(self, mode: str | None, roads: dict[str, str] | None) -> None:
        with self._lock:
            self._esp32["mode"], self._esp32["roads"] = mode, roads

    def set_esp32_note(self, ok: bool, text: str) -> None:
        """Aviso do StateMonitor (ex.: "ESP32 seguindo os comandos do Pi")."""
        with self._lock:
            self._esp32["note"] = {"ok": ok, "text": text}

    def event(self, level: str, text: str) -> None:
        stamp = time.strftime("%H:%M:%S", time.localtime(self._wall()))
        with self._lock:
            self._events.append({"t": stamp, "level": level, "text": text})

    def update_control(self, now: float, controller: PhaseController, last_sent_at=None) -> None:
        """A cada volta do laço do controlador (mesma thread): fase, contagem, ambulância."""
        group, kind, label = PHASE_INFO[controller.phase]
        duration = controller.phase_duration
        control = {
            "phase": controller.phase.name,
            "label": label,
            "group": group,
            "kind": kind,
            "elapsed": now - controller.phase_start,
            "duration": None if math.isinf(duration) else duration,
            "holding": controller.holding,
            "priority": controller.priority,
            "roads": dict(controller.roads),
            "heartbeat_at": last_sent_at,
        }
        counts = self._counts_fn() if self._counts_fn else None
        emergency = self._read_emergency(now)
        with self._lock:
            self._control = control
            if counts is not None:
                self._counts, self._counts_at = dict(counts), now
            if emergency is not None:
                self._emergency = emergency
                if self._last_sample is None or now - self._last_sample >= RSSI_SAMPLE_S:
                    self._last_sample = now
                    self._rssi.append((now, emergency["smoothed"]))
                    while self._rssi and now - self._rssi[0][0] > RSSI_HISTORY_S:
                        self._rssi.popleft()

    def _read_emergency(self, now: float) -> dict[str, Any] | None:
        det = self._detector
        if det is None:
            return None
        p = det.params
        error = getattr(self._scanner, "error", None)
        group = det.requested_group(now)
        held = det.hold_elapsed(now)
        if error is not None:
            state = "erro"
        elif group is not None:
            state = "prioridade"
        elif det.active(now):
            state = "expirou"
        elif det.smoothed is not None:
            state = "longe"
        else:
            state = "sem_sinal"
        return {
            "state": state,
            "name": p.name,
            "road": p.road,
            "group": p.group,
            "rssi": det.last_rssi,
            "smoothed": det.smoothed,
            "enter": p.enter_dbm,
            "exit": p.exit_dbm,
            "hold_elapsed": held,
            "max_hold": p.max_hold_s,
            "error": str(error) if error is not None else None,
        }

    # --- saídas --------------------------------------------------------------------------------

    def jpeg(self) -> tuple[int, bytes | None]:
        with self._lock:
            return self._jpeg_seq, self._jpeg

    def snapshot(self) -> dict[str, Any]:
        """Estado completo para o /api/estado (só tipos JSON)."""
        now = self._clock()
        with self._lock:
            control = dict(self._control) if self._control else None
            if control and control["heartbeat_at"] is not None:
                control["heartbeat_age"] = now - control["heartbeat_at"]
            if control:
                control.pop("heartbeat_at", None)
            age = None if self._counts_at is None else now - self._counts_at
            queue = {
                "source": self._source,
                "counts": self._counts,
                "age": age,
                "ms": self._camera_ms,
                "stale": self._source == "câmera" and (age is None or age > self.camera_max_age_s),
            }
            decision = None
            policy = self._policy
            if policy is not None and policy.last_decision is not None:
                d, qp = policy.last_decision, policy.params
                decision = {
                    "group": d.group,
                    "queues": d.queues,
                    "green": d.green_s,
                    "fallback": d.fallback,
                    "min": qp.min_green_s,
                    "max": qp.max_green_s,
                    "sec_per_vehicle": qp.sec_per_vehicle,
                }
            emergency = dict(self._emergency) if self._emergency else None
            if emergency is not None:
                emergency["history"] = [
                    [round(t - now, 1), None if v is None else round(v, 1)] for t, v in self._rssi
                ]
            esp32 = dict(self._esp32)
            esp32["broker"] = self._broker
            sent = control["roads"] if control else None
            confirmed = esp32["roads"]
            esp32["following"] = (
                esp32["mode"] == "remote" and confirmed is not None and confirmed == sent
            )
            return {
                "id": self.intersection_id,
                "clock": time.strftime("%H:%M:%S", time.localtime(self._wall())),
                "timing": {
                    "green": self.timing.green_s,
                    "yellow": self.timing.yellow_s,
                    "all_red": self.timing.all_red_s,
                },
                "groups": {g: [r for r in ROADS if ROAD_GROUP[r] == g] for g in ("A", "B")},
                "control": control,
                "esp32": esp32,
                "queue": queue,
                "decision": decision,
                "emergency": emergency,
                "camera": self._jpeg is not None,
                "events": list(reversed(self._events)),
            }


class EventLogHandler(logging.Handler):
    """Manda os logs (INFO para cima) do controlador para a linha do tempo do painel."""

    def __init__(self, state: DashboardState, level: int = logging.INFO) -> None:
        super().__init__(level)
        self.state = state

    def emit(self, record: logging.LogRecord) -> None:
        if record.name != "semaphor_edge":
            return  # picamera2, ultralytics etc. não interessam ao avaliador
        level = "error" if record.levelno >= logging.ERROR else record.levelname.lower()
        try:
            self.state.event(
                level if level in ("info", "warning", "error") else "info", record.getMessage()
            )
        except Exception:  # o log nunca pode derrubar o controlador
            self.handleError(record)


class DashboardServer:
    """Servidor HTTP do painel numa thread daemon. Só leitura."""

    def __init__(self, state: DashboardState, host: str = "0.0.0.0", port: int = 8080) -> None:
        self.state = state
        self._stop = threading.Event()
        handler = _make_handler(state, self._stop)
        self.httpd = ThreadingHTTPServer(
            (host, port), handler
        )  # OSError se a porta estiver ocupada
        self.httpd.daemon_threads = True
        self._thread: threading.Thread | None = None

    @property
    def port(self) -> int:
        return self.httpd.server_address[1]

    def start(self) -> None:
        self._thread = threading.Thread(target=self.httpd.serve_forever, name="painel", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self.httpd.shutdown()
        self.httpd.server_close()


def _make_handler(state: DashboardState, stop: threading.Event):
    page = HTML_PATH.read_bytes()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args) -> None:  # sem uma linha por requisição no terminal
            pass

        def _send(self, body: bytes, ctype: str) -> None:
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802 (nome do http.server)
            path = self.path.split("?", 1)[0]
            try:
                if path in ("/", "/index.html"):
                    self._send(page, "text/html; charset=utf-8")
                elif path == "/api/estado":
                    body = json.dumps(state.snapshot(), ensure_ascii=False).encode()
                    self._send(body, "application/json; charset=utf-8")
                elif path == "/camera.mjpg":
                    self._mjpeg()
                else:
                    self.send_error(404)
            except (BrokenPipeError, ConnectionResetError):
                pass  # navegador fechou a aba

        def _mjpeg(self) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=quadro")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            last = -1
            while not stop.is_set():
                seq, jpeg = state.jpeg()
                if jpeg is None or seq == last:
                    stop.wait(0.1)
                    continue
                last = seq
                self.wfile.write(b"--quadro\r\nContent-Type: image/jpeg\r\n")
                self.wfile.write(f"Content-Length: {len(jpeg)}\r\n\r\n".encode())
                self.wfile.write(jpeg + b"\r\n")
                self.wfile.flush()

    return Handler
