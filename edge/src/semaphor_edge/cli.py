"""CLI do Pi: controlador (run), ferramentas (monitor, set, simular, ble-scan) e visão
(calibrar, contar, count)."""

import argparse
import logging
import sys
import time
from pathlib import Path

import paho.mqtt.client as mqtt

from .config import Config
from .counting import SimulatedCounter, load_rois
from .emergency import EmergencyParams, ProximityDetector
from .phases import Timing
from .policy import QueueParams, QueuePolicy
from .protocol import ROADS, STATES, build_cmd, topic
from .runner import run, start_emergency
from .simulation import compare
from .traffic import BackgroundCounter, CountUnavailable, SimulatedTraffic, parse_arrivals

# Contagem da câmera mais velha que isto não vale: o verde volta ao fixo (GREEN_S).
CAMERA_MAX_AGE_S = 5.0


def _client(cfg: Config) -> mqtt.Client:
    c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
    c.connect(cfg.mqtt_host, cfg.mqtt_port)
    return c


def cmd_monitor(cfg: Config, _args) -> None:
    c = _client(cfg)
    c.on_message = lambda _c, _u, m: print(f"{m.topic}  {m.payload.decode()}")
    c.subscribe(f"semaphor/{cfg.intersection_id}/#")
    c.loop_forever()


def cmd_set(cfg: Config, args) -> None:
    try:
        roads = dict(pair.split("=", 1) for pair in args.roads)
        payload = build_cmd(roads)
    except ValueError as e:
        raise SystemExit(f"erro: {e}") from None
    c = _client(cfg)
    c.loop_start()
    c.publish(topic(cfg.intersection_id, "cmd"), payload, qos=1).wait_for_publish()
    c.loop_stop()


def _timing(cfg: Config, args) -> Timing:
    return Timing(
        green_s=args.green if args.green is not None else cfg.green_s,
        yellow_s=args.yellow if args.yellow is not None else cfg.yellow_s,
        all_red_s=args.all_red if args.all_red is not None else cfg.all_red_s,
    )


def _queue_params(cfg: Config) -> QueueParams:
    return QueueParams(cfg.min_green_s, cfg.max_green_s, cfg.sec_per_vehicle)


def _emergency_params(cfg: Config) -> EmergencyParams:
    return EmergencyParams(
        name=cfg.emergency_name,
        road=cfg.emergency_road,
        enter_dbm=cfg.emergency_enter_dbm,
        exit_dbm=cfg.emergency_exit_dbm,
        lost_s=cfg.emergency_lost_s,
        max_hold_s=cfg.emergency_max_s,
    )


def _setup_logging() -> None:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)-7s %(message)s", datefmt="%H:%M:%S"
    )


def _start_dashboard(cfg: Config, args, timing: Timing):
    """run --painel: estado + servidor HTTP do painel web (só leitura). Devolve ambos."""
    from .dashboard import DashboardServer, DashboardState, EventLogHandler

    state = DashboardState(cfg.intersection_id, timing, camera_max_age_s=CAMERA_MAX_AGE_S)
    port = args.porta if args.porta is not None else cfg.dashboard_port
    try:
        server = DashboardServer(state, args.host, port)
    except OSError as e:
        raise SystemExit(
            f"erro: não consegui abrir o painel na porta {port} ({e}); use --porta"
        ) from None
    logging.getLogger("semaphor_edge").addHandler(EventLogHandler(state))
    server.start()
    urls = [f"http://localhost:{server.port}"]
    if args.host != "127.0.0.1":
        ip = _lan_ip()
        if ip:
            urls.append(f"http://{ip}:{server.port}  (outros aparelhos na mesma rede)")
    print("Painel web: " + "\n             ".join(urls), flush=True)
    if args.abrir:
        import webbrowser

        webbrowser.open(urls[0])
    return state, server


def _lan_ip() -> str | None:
    """IP do Pi na rede local (rota padrão; nenhum pacote é enviado)."""
    import socket

    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))
            return s.getsockname()[0]
    except OSError:
        return None


def cmd_run(cfg: Config, args) -> None:
    _setup_logging()
    if args.camera and args.simulado:
        raise SystemExit("erro: use --camera ou --simulado, não os dois")
    try:
        timing = _timing(cfg, args)
        emergency = _emergency_params(cfg) if args.ambulancia else None
    except ValueError as e:
        raise SystemExit(f"erro: {e}") from None
    dashboard, server = _start_dashboard(cfg, args, timing) if args.painel else (None, None)
    try:
        _run_mode(cfg, args, timing, emergency, dashboard)
    except ValueError as e:
        raise SystemExit(f"erro: {e}") from None
    finally:
        if server:
            server.stop()


def _run_mode(cfg: Config, args, timing: Timing, emergency, dashboard) -> None:
    if args.camera:
        _run_camera(cfg, args, timing, emergency, dashboard)
        return
    green_policy = on_tick = priority = scanner = None
    if args.simulado:
        params = _queue_params(cfg)
        arrivals = parse_arrivals(args.chegadas or cfg.arrivals)
        traffic = SimulatedTraffic(arrivals, headway_s=params.sec_per_vehicle)
        logging.getLogger("semaphor_edge").info(
            "tráfego SIMULADO, chegadas/s %s; verde de %.0f a %.0f s conforme a fila",
            arrivals,
            params.min_green_s,
            params.max_green_s,
        )
        green_policy, on_tick = QueuePolicy(traffic, params), traffic.update
        if dashboard:
            dashboard.attach_policy(green_policy, "simulado", traffic.counts)
    if emergency and dashboard:  # Bluetooth ligado aqui para o painel mostrar a ambulância
        scanner, priority, detector = start_emergency(emergency)
        dashboard.attach_emergency(detector, scanner)
        emergency = None
    try:
        run(
            cfg,
            timing,
            heartbeat_s=cfg.heartbeat_s,
            green_policy=green_policy,
            on_tick=on_tick,
            emergency=emergency,
            priority=priority,
            dashboard=dashboard,
        )
    finally:
        if scanner:
            scanner.stop()


def cmd_ble_scan(cfg: Config, args) -> None:
    """Calibração: mostra o RSSI do celular (bruto e médio) e se ele conta como perto."""
    from .ble import BleScanner, describe_error

    _setup_logging()
    try:
        params = _emergency_params(cfg)
    except ValueError as e:
        raise SystemExit(f"erro: {e}") from None
    detector = ProximityDetector(params)
    last_print: dict[str, float] = {}

    def on_advert(name: str | None, address: str, rssi: int) -> None:
        now = time.monotonic()
        if name == params.name:
            detector.observe(rssi, now)
            state = "PERTO" if detector.active(now) else "longe"
            print(f"{name}  RSSI {rssi:4d} dBm  média {detector.smoothed:6.1f} dBm  {state}")
        elif now - last_print.get(address, -10.0) >= 2.0:  # só com --todos; 1 linha a cada 2 s
            last_print[address] = now
            print(f"  {name or '(sem nome)':<24} {address}  {rssi:4d} dBm")

    print(
        f"Procurando {params.name!r}: perto com média >= {params.enter_dbm:.0f} dBm, "
        f"longe abaixo de {params.exit_dbm:.0f} dBm ou {params.lost_s:.0f} s sem sinal. "
        "Ctrl+C para sair.",
        flush=True,
    )
    scanner = BleScanner(on_advert, None if args.todos else params.name)
    scanner.start()
    was_near = False
    try:
        while scanner.error is None:
            time.sleep(0.5)
            near = detector.active(time.monotonic())
            if was_near and not near and detector.smoothed is None:
                print(f"{params.name}  sem sinal há {params.lost_s:.0f} s  longe")
            was_near = near
    except KeyboardInterrupt:
        pass
    finally:
        scanner.stop()
    if scanner.error is not None:
        raise SystemExit(f"erro no Bluetooth: {describe_error(scanner.error)}")


def _run_camera(
    cfg: Config, args, timing: Timing, emergency: EmergencyParams | None = None, dashboard=None
) -> None:
    """Controlador com a fila contada pela câmera (YOLO sobre as faixas do make calibrar).

    A câmera e o YOLO (~1 s por leitura) rodam numa thread (BackgroundCounter); o controlador
    usa a última contagem ao abrir cada verde, sem atrasar o heartbeat (regra 3). A janela ao
    vivo é atualizada no laço principal (on_tick), porque o OpenCV só desenha nessa thread.
    Com `emergency` (--ambulancia), a prioridade da ambulância vale junto com a fila da câmera.
    """
    log = logging.getLogger("semaphor_edge")
    _lanes, vision = _vision()
    if not args.sem_janela:
        _require_display("'semaphor-edge run --camera --sem-janela'")
    try:
        calib = vision.Calibration.load(Path(args.pasta))
    except (FileNotFoundError, ValueError, KeyError) as e:
        raise SystemExit(f"erro: {e}") from None
    params = _queue_params(cfg)
    log.info("carregando o detector (%s)...", cfg.vision_model)
    counter = _make_counter(cfg, args, vision, calib)
    try:
        cam = vision.Camera()
    except RuntimeError as e:
        raise SystemExit(f"erro: {e}") from None

    def read():
        frame = cam.read()
        t0 = time.perf_counter()
        counts, extra = counter.count(frame)
        ms = (time.perf_counter() - t0) * 1000
        if dashboard:  # quadro anotado em JPEG, ainda nesta thread (não atrasa o controlador)
            img = vision.draw_camera_frame(frame, calib, counts, extra)
            dashboard.set_camera(counts, ms, vision.encode_jpeg(img))
        return counts, (frame, extra, ms)

    bg = BackgroundCounter(read, max_age_s=CAMERA_MAX_AGE_S)
    # O Bluetooth é ligado aqui (e não dentro do run) para a janela e o painel mostrarem a
    # ambulância.
    scanner, priority, detector = start_emergency(emergency) if emergency else (None, None, None)
    policy = QueuePolicy(bg, params, fallback_s=timing.green_s)
    if dashboard:
        dashboard.attach_policy(policy, "câmera")
        if detector:
            dashboard.attach_emergency(detector, scanner)
    view = None
    if not args.sem_janela:
        view = _LiveView(vision, calib, bg, Path(args.pasta), args, scanner, detector)
    bg.start()
    try:
        if not bg.wait_first(30):
            log.warning("a câmera ainda não contou nada; o verde fica fixo até a primeira leitura")
        else:
            r = bg.latest()
            log.info("câmera contando: %s (%.0f ms por leitura)", _fmt_counts(r.counts), r.extra[2])
        log.info(
            "fila pela CÂMERA (calibração em %s/); verde de %.0f a %.0f s conforme a fila",
            args.pasta,
            params.min_green_s,
            params.max_green_s,
        )
        run(
            cfg,
            timing,
            heartbeat_s=cfg.heartbeat_s,
            green_policy=policy,
            on_tick=view.update if view else None,
            priority=priority,
            dashboard=dashboard,
        )
    finally:
        if scanner:
            scanner.stop()
        bg.stop()
        cam.close()
        if view:
            view.close()


class _LiveView:
    """Janela do run --camera: câmera, caixas, fila e o estado atual de cada semáforo.

    Chamada a cada volta do controlador (on_tick, ~20 vezes/s); só redesenha quando chega uma
    leitura nova ou o semáforo muda. q/Esc ou fechar a janela encerra o controlador.
    """

    def __init__(
        self, vision, calib, bg: BackgroundCounter, folder: Path, args, scanner=None, detector=None
    ) -> None:
        import cv2

        self.cv2, self.vision, self.calib, self.bg = cv2, vision, calib, bg
        self.scanner, self.detector = scanner, detector  # ambulância pelo celular (--ambulancia)
        self.photos = folder / "fotos"
        self.win = "semaphor - controlador"
        self._shown: tuple | None = None
        self._view = None
        _open_window(cv2, self.win, args.tela_cheia)
        print(
            "Janela aberta: fila contada pela câmera e cor atual de cada semáforo.\n"
            f"  t = tela cheia   f = salvar foto em {self.photos}/   q / Esc = parar o controlador"
        )

    def update(self, _now: float, roads: dict[str, str]) -> None:
        cv2 = self.cv2
        reading = self.bg.latest()
        note, alert = self._emergency_note(_now)
        if note is None:
            try:
                self.bg.counts()
            except CountUnavailable as e:  # mostra o aviso na janela
                note = f"verde fixo: {e}"
        key_state = (reading.seq if reading else 0, tuple(sorted(roads.items())), note)
        if reading is not None and key_state != self._shown:
            frame, extra, ms = reading.extra
            boxes = extra if isinstance(extra, list) else None
            fg = None if boxes is not None else extra
            self._view = self.vision.draw_live_counts(
                frame,
                self.calib,
                reading.counts,
                fg,
                ms,
                boxes=boxes,
                lights=roads,
                note=note,
                alert=alert,
            )
            cv2.imshow(self.win, self._view)
            self._shown = key_state
        key = cv2.waitKey(1) & 0xFF
        if self._shown is not None and _window_closed(cv2, self.win, key):
            raise KeyboardInterrupt  # o run() trata como Ctrl+C e encerra limpo
        if key == ord("t"):
            _toggle_fullscreen(cv2, self.win)
        elif key == ord("f") and reading is not None:
            self.photos.mkdir(parents=True, exist_ok=True)
            name = time.strftime("%Y%m%d-%H%M%S")
            cv2.imwrite(str(self.photos / f"{name}.png"), reading.extra[0])
            cv2.imwrite(str(self.photos / f"{name}-contagem.png"), self._view)
            print(f"Foto salva: {self.photos / name}.png  ({_fmt_counts(reading.counts)})")

    def _emergency_note(self, now: float) -> tuple[str | None, bool]:
        """Aviso da ambulância (celular por Bluetooth) para o topo da janela, e se é alerta."""
        if self.scanner is not None and self.scanner.error is not None:
            return "Bluetooth com erro: sem prioridade para ambulância", False
        if self.detector is None:
            return None, False
        group = self.detector.requested_group(now)
        rssi = self.detector.smoothed
        if group is not None:
            road = self.detector.params.road
            return (
                f"AMBULÂNCIA na via {road} (RSSI {rssi:.0f} dBm): verde para o grupo {group}",
                True,
            )
        if self.detector.active(now):
            return "ambulância perto, mas o pedido passou do limite: afaste o celular", False
        return None, False

    def close(self) -> None:
        self.cv2.destroyAllWindows()


def cmd_simular(cfg: Config, args) -> None:
    try:
        timing = _timing(cfg, args)
        params = _queue_params(cfg)
        arrivals = parse_arrivals(args.chegadas or cfg.arrivals)
    except ValueError as e:
        raise SystemExit(f"erro: {e}") from None
    print(f"Chegadas (veículos/s): {arrivals}")
    print(
        f"Duração simulada: {args.duracao:.0f} s, {args.sementes} rodadas. Ciclo fixo com verde "
        f"{timing.green_s:.0f} s; adaptativo com verde de {params.min_green_s:.0f} a "
        f"{params.max_green_s:.0f} s.\n"
    )
    print(f"{'método':<20}{'espera média':>14}{'fila máxima':>13}{'atendidos':>11}")
    for s in compare(arrivals, args.duracao, timing, params, args.sementes):
        print(f"{s.name:<20}{s.avg_wait_s:>12.1f} s{s.max_queue:>13}{s.served:>11}")


def _vision():
    """Importa a visão só quando usada: o resto da CLI não precisa do OpenCV."""
    try:
        from . import lanes, vision
    except ImportError as e:
        raise SystemExit(
            f"erro: {e}. Instale o OpenCV: edge/.venv/bin/pip install -e 'edge[vision]'"
        ) from None
    return lanes, vision


def _read_image(path: str):
    import cv2

    img = cv2.imread(path)
    if img is None:
        raise SystemExit(f"erro: não consegui abrir a imagem {path}")
    return img


def _capture_one(vision):
    try:
        cam = vision.Camera()
    except RuntimeError as e:
        raise SystemExit(f"erro: {e}") from None
    try:
        return cam.read()
    finally:
        cam.close()


def _require_display(fallback: str) -> None:
    """Confere que há tela para a janela do OpenCV; `fallback` = o que usar sem tela."""
    import os

    if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        raise SystemExit(
            f"erro: a janela precisa de tela (desktop do Pi ou ssh -X). Sem tela, use {fallback}."
        )
    if os.environ.get("DISPLAY"):
        # o OpenCV do pip não traz o plugin Wayland do Qt; via X11 (Xwayland) abre sem aviso
        os.environ.setdefault("QT_QPA_PLATFORM", "xcb")


def _window_closed(cv2, win: str, key: int) -> bool:
    """q, Esc ou o X da janela."""
    return key in (ord("q"), 27) or cv2.getWindowProperty(win, cv2.WND_PROP_VISIBLE) < 1


def _open_window(cv2, win: str, fullscreen: bool) -> None:
    """Janela redimensionável, sem barra de ferramentas do Qt, mantendo a proporção da imagem."""
    flags = cv2.WINDOW_NORMAL | cv2.WINDOW_KEEPRATIO | cv2.WINDOW_GUI_NORMAL
    cv2.namedWindow(win, flags)
    if fullscreen:
        cv2.setWindowProperty(win, cv2.WND_PROP_FULLSCREEN, cv2.WINDOW_FULLSCREEN)


def _toggle_fullscreen(cv2, win: str) -> None:
    full = cv2.getWindowProperty(win, cv2.WND_PROP_FULLSCREEN) == cv2.WINDOW_FULLSCREEN
    cv2.setWindowProperty(
        win, cv2.WND_PROP_FULLSCREEN, cv2.WINDOW_NORMAL if full else cv2.WINDOW_FULLSCREEN
    )


def _calibrar_ao_vivo(lanes, vision, rotation: float, fullscreen: bool = False):
    """Janela com a câmera e as vias achadas a cada quadro, para posicionar a câmera.

    Devolve (frame, layout, rotação) quando o usuário salva, ou (None, None, rotação) se sair.
    """
    import cv2

    _require_display("'semaphor-edge calibrar' (uma foto só)")
    try:
        cam = vision.Camera()
    except RuntimeError as e:
        raise SystemExit(f"erro: {e}") from None
    win = "semaphor - calibrar"
    _open_window(cv2, win, fullscreen)
    print(
        "Janela aberta: ajuste a câmera até aparecer OK (verde) com as 4 vias.\n"
        "  s / Enter = salvar   r = girar rótulos 90°   t = tela cheia   q / Esc = sair sem salvar"
    )
    try:
        while True:
            frame = cam.read()
            layout = lanes.detect_layout(frame, rotation_deg=rotation)
            cv2.imshow(win, vision.draw_calibration(frame, layout, rotation))
            key = cv2.waitKey(1) & 0xFF
            if _window_closed(cv2, win, key):
                return None, None, rotation
            if key == ord("t"):
                _toggle_fullscreen(cv2, win)
            elif key == ord("r"):
                rotation = (rotation + 90) % 360
            elif key in (ord("s"), 13, 10):
                if layout.ok:
                    return frame, layout, rotation
                print(f"Ainda não dá para salvar: {layout.reason}")
    except KeyboardInterrupt:
        return None, None, rotation
    finally:
        cam.close()
        cv2.destroyAllWindows()


def cmd_calibrar(_cfg: Config, args) -> None:
    import cv2

    lanes, vision = _vision()
    folder = Path(args.pasta)
    rotation = args.rotacao
    if args.ao_vivo:
        if args.imagem:
            raise SystemExit("erro: use --ao-vivo (câmera) ou --imagem (foto), não os dois")
        frame, layout, rotation = _calibrar_ao_vivo(lanes, vision, rotation, args.tela_cheia)
        if frame is None:
            print("Saiu sem salvar a calibração.")
            return
    else:
        frame = _read_image(args.imagem) if args.imagem else _capture_one(vision)
        layout = lanes.detect_layout(frame, rotation_deg=rotation)
    folder.mkdir(parents=True, exist_ok=True)
    preview = folder / vision.PREVIEW_FILE
    cv2.imwrite(str(preview), vision.draw_calibration(frame, layout, rotation))
    if not layout.ok:
        raise SystemExit(
            f"calibração recusada: {layout.reason}.\n"
            f"Confira em {preview}. A maquete precisa estar vazia, inteira na imagem, "
            "com luz uniforme e fundo escuro em volta. Para posicionar a câmera: make calibrar"
        )
    calib = vision.Calibration.from_layout(layout, frame, rotation)
    calib.save(folder)
    capacity = vision.lane_capacity(layout)
    print(f"Calibração salva (rotação {rotation:.0f}°). Largura da via: {calib.width:.0f} px.")
    for road in lanes.ROADS:
        dashes = calib.lanes[road].dashes
        center = f"{dashes} traços" if dashes else "SEM tracejado (linha geométrica)"
        print(f"  {road}: linha central por {center}; cabem ~{capacity[road]:.1f} carros na faixa")
    print(f"Arquivos em {folder}/. CONFIRA {preview}: pontos rosa nas quinas das quadras,")
    print("faixa de chegada preenchida (mão direita) e rótulos N/L/S/O nas vias certas.")


def _make_counter(cfg: Config, args, vision, calib):
    """YOLO (padrão) ou o detector clássico, ambos sobre as faixas calibradas.

    As opções de detector só existem no `contar`; no `run --camera` valem as do .env.
    """
    if getattr(args, "detector", "yolo") == "classico":
        return vision.LaneCounter(calib, args.comprimento_carro)
    names = getattr(args, "classes", None)
    if names is not None:
        classes = [c.strip() for c in names.split(",") if c.strip()]
    else:
        classes = list(cfg.vision_classes)
    conf = getattr(args, "conf", None)
    try:
        detector = vision.YoloDetector(
            getattr(args, "modelo", None) or cfg.vision_model,
            classes,
            conf=conf if conf is not None else cfg.vision_conf,
            imgsz=cfg.vision_imgsz,
            track=cfg.vision_track,
            hold_frames=cfg.vision_hold,
            exclude=cfg.vision_exclude,
        )
    except (RuntimeError, ValueError, FileNotFoundError) as e:
        raise SystemExit(f"erro: {e}") from None
    return vision.YoloLaneCounter(calib, detector, smooth=cfg.vision_smooth)


def _render(vision, calib, frame, counts, extra, ms):
    """extra = caixas do YOLO (lista) ou máscara do detector clássico."""
    if isinstance(extra, list):
        return vision.draw_live_counts(frame, calib, counts, None, ms, boxes=extra)
    return vision.draw_live_counts(frame, calib, counts, extra, ms)


def cmd_contar(cfg: Config, args) -> None:
    import cv2

    _lanes, vision = _vision()
    folder = Path(args.pasta)
    try:
        calib = vision.Calibration.load(folder)
    except (FileNotFoundError, ValueError, KeyError) as e:
        raise SystemExit(f"erro: {e}") from None
    counter = _make_counter(cfg, args, vision, calib)
    out = Path(args.saida) if args.saida else folder / "contagem.png"

    def show(frame) -> None:
        t0 = time.perf_counter()
        try:
            counts, extra = counter.count(frame)
        except ValueError as e:
            raise SystemExit(f"erro: {e}") from None
        ms = (time.perf_counter() - t0) * 1000
        cv2.imwrite(str(out), _render(vision, calib, frame, counts, extra, ms))
        line = "  ".join(f"{r}={counts[r]}" for r in vision.ROADS)
        print(f"{time.strftime('%H:%M:%S')}  {line}  ({ms:.0f} ms)", flush=True)

    if args.imagem:
        show(_read_image(args.imagem))
        print(f"Imagem com a contagem: {out}")
        return
    if args.ao_vivo:
        _contar_ao_vivo(vision, calib, counter, folder, args.intervalo, args.tela_cheia)
        return
    try:
        cam = vision.Camera()
    except RuntimeError as e:
        raise SystemExit(f"erro: {e}") from None
    print(f"Contando pela câmera (Ctrl+C para parar). Imagem atualizada em {out}")
    try:
        while True:
            start = time.monotonic()
            show(cam.read())
            if args.uma_vez:
                break
            time.sleep(max(0.0, args.intervalo - (time.monotonic() - start)))
    except KeyboardInterrupt:
        pass
    finally:
        cam.close()


def _contar_ao_vivo(
    vision, calib, counter, folder: Path, print_every_s: float, fullscreen: bool = False
) -> None:
    """Janela com a câmera, os veículos vistos (vermelho) e a fila de cada via, quadro a quadro."""
    import cv2

    _require_display("'semaphor-edge contar' (só terminal)")
    try:
        cam = vision.Camera()
    except RuntimeError as e:
        raise SystemExit(f"erro: {e}") from None
    win = "semaphor - contar"
    _open_window(cv2, win, fullscreen)
    photos = folder / "fotos"
    print(
        "Janela aberta: fila por via ao vivo (o terminal também imprime).\n"
        f"  f = salvar foto em {photos}/ (para validar a contagem)   t = tela cheia"
        "   q / Esc = sair"
    )
    last_print = 0.0
    try:
        while True:
            frame = cam.read()
            t0 = time.perf_counter()
            try:
                counts, extra = counter.count(frame)
            except ValueError as e:
                raise SystemExit(f"erro: {e}") from None
            ms = (time.perf_counter() - t0) * 1000
            view = _render(vision, calib, frame, counts, extra, ms)
            cv2.imshow(win, view)
            now = time.monotonic()
            if now - last_print >= print_every_s:
                last_print = now
                line = "  ".join(f"{r}={counts[r]}" for r in vision.ROADS)
                print(f"{time.strftime('%H:%M:%S')}  {line}  ({ms:.0f} ms)", flush=True)
            key = cv2.waitKey(1) & 0xFF
            if _window_closed(cv2, win, key):
                break
            if key == ord("t"):
                _toggle_fullscreen(cv2, win)
            if key == ord("f"):
                photos.mkdir(parents=True, exist_ok=True)
                name = time.strftime("%Y%m%d-%H%M%S")
                cv2.imwrite(str(photos / f"{name}.png"), frame)
                cv2.imwrite(str(photos / f"{name}-contagem.png"), view)
                fila = " ".join(f"{r}={counts[r]}" for r in vision.ROADS)
                print(f"Foto salva: {photos / name}.png  (contagem: {fila})")
    except KeyboardInterrupt:
        pass
    finally:
        cam.close()
        cv2.destroyAllWindows()


def _fmt_counts(counts: dict[str, int]) -> str:
    return "  ".join(f"{road}={counts[road]:2d}" for road in ROADS)


def _yolo_counter(cfg: Config):
    rois_file = Path(cfg.rois_path)
    if rois_file.is_file():
        rois = load_rois(rois_file)
    else:
        print(
            f"aviso: {rois_file} não existe; todas as vias vão contar 0 (copie rois.example.json)"
        )
        rois = {}
    try:
        from .vision import YoloCounter
    except ImportError as e:  # pragma: no cover - depende do ambiente
        sys.exit(f"erro: {e}. No Pi, rode 'make setup-vision' (ver docs/visao.md)")
    return YoloCounter(
        cfg.vision_model,
        rois,
        cfg.vision_classes,
        conf=cfg.vision_conf,
        imgsz=cfg.vision_imgsz,
        smooth_window=cfg.vision_smooth,
        track=cfg.vision_track,
        hold_frames=cfg.vision_hold,
        exclude=cfg.vision_exclude,
    )


def cmd_count(cfg: Config, args) -> None:
    """Imprime a fila por via continuamente (câmera + YOLO, ou simulada com --sim)."""
    if args.sim:
        counter = SimulatedCounter(seed=args.seed)
        while True:
            print(_fmt_counts(counter.counts()), flush=True)
            time.sleep(args.interval)

    counter = _yolo_counter(cfg)
    if args.show:
        import cv2

        from .vision import draw_rois as draw
    try:
        while True:
            t0 = time.monotonic()
            counts = counter.counts()
            ms = (time.monotonic() - t0) * 1000
            print(
                f"{_fmt_counts(counts)}  ({len(counter.last_boxes)} det, {ms:.0f} ms)", flush=True
            )
            if args.show:
                cv2.imshow(
                    "semaphor", draw(counter.last_frame, counter.rois, counter.last_boxes, counts)
                )
                if cv2.waitKey(1) == ord("q"):
                    break
            if args.interval:
                time.sleep(args.interval)
    except KeyboardInterrupt:
        pass
    finally:
        counter.close()


def cmd_snapshot(_cfg: Config, args) -> None:
    """Salva um frame da câmera (para desenhar as ROIs ou montar o dataset)."""
    import cv2

    from .vision import Camera

    try:
        cam = Camera()  # já espera a exposição automática se acomodar
    except RuntimeError as e:
        raise SystemExit(f"erro: {e}") from None
    try:
        out = Path(args.output or f"snapshots/{time.strftime('%Y%m%d-%H%M%S')}.jpg")
        out.parent.mkdir(parents=True, exist_ok=True)
        cv2.imwrite(str(out), cam.read())
        print(f"salvo em {out}")
    finally:
        cam.close()


def main() -> None:
    p = argparse.ArgumentParser(prog="semaphor-edge")
    sub = p.add_subparsers(required=True)
    sub.add_parser("monitor", help="imprime todas as mensagens do cruzamento").set_defaults(
        fn=cmd_monitor
    )
    s = sub.add_parser("set", help="define estados, ex.: set N=green S=green L=red O=red")
    s.add_argument("roads", nargs="+", metavar="VIA=ESTADO", help=f"vias {ROADS}, estados {STATES}")
    s.set_defaults(fn=cmd_set)
    r = sub.add_parser(
        "run", help="controlador de fases: comanda o ESP32 (tempos do .env ou das opções)"
    )
    r.add_argument("--green", type=float, help="segundos de verde (padrão: GREEN_S)")
    r.add_argument("--yellow", type=float, help="segundos de amarelo (padrão: YELLOW_S)")
    r.add_argument("--all-red", type=float, help="segundos de vermelho geral (padrão: ALL_RED_S)")
    r.add_argument(
        "--simulado",
        action="store_true",
        help="usa tráfego simulado e o algoritmo de fila (verde dinâmico)",
    )
    r.add_argument(
        "--chegadas", help="taxas por via, ex.: N=0.4,S=0.3,L=0.1,O=0.1 (padrão: ARRIVALS)"
    )
    r.add_argument(
        "--ambulancia",
        action="store_true",
        help="prioridade para veículo de emergência detectado por Bluetooth (EMERGENCY_* no .env)",
    )
    r.add_argument(
        "--camera",
        action="store_true",
        help="fila contada pela câmera (YOLO, faixas do make calibrar) e janela ao vivo",
    )
    r.add_argument("--pasta", default="calibracao", help="calibração a usar (padrão: calibracao/)")
    r.add_argument("--sem-janela", action="store_true", help="com --camera: só terminal")
    r.add_argument("--tela-cheia", action="store_true", help="com --camera: janela em tela cheia")
    r.add_argument(
        "--painel",
        action="store_true",
        help="painel web (estado do semáforo, fila e ambulância) em http://<pi>:DASHBOARD_PORT",
    )
    r.add_argument("--porta", type=int, help="porta do painel (padrão: DASHBOARD_PORT, 8080)")
    r.add_argument(
        "--host", default="0.0.0.0", help="endereço do painel (127.0.0.1 = só no próprio Pi)"
    )
    r.add_argument("--abrir", action="store_true", help="abre o painel no navegador do Pi")
    r.set_defaults(fn=cmd_run)

    b = sub.add_parser(
        "ble-scan", help="calibração: RSSI do celular da ambulância (EMERGENCY_NAME)"
    )
    b.add_argument("--todos", action="store_true", help="lista também os outros dispositivos BLE")
    b.set_defaults(fn=cmd_ble_scan)

    m = sub.add_parser("simular", help="compara ciclo fixo e algoritmo de fila (offline, sem MQTT)")
    m.add_argument("--duracao", type=float, default=1800, help="segundos simulados (padrão 1800)")
    m.add_argument("--sementes", type=int, default=5, help="rodadas com sementes diferentes")
    m.add_argument("--chegadas", help="taxas por via, ex.: N=0.4,S=0.3,L=0.1,O=0.1")
    m.add_argument("--green", type=float, help="verde do ciclo fixo (padrão: GREEN_S)")
    m.add_argument("--yellow", type=float, help="amarelo (padrão: YELLOW_S)")
    m.add_argument("--all-red", type=float, help="vermelho geral (padrão: ALL_RED_S)")
    m.set_defaults(fn=cmd_simular)

    c = sub.add_parser(
        "calibrar", help="visão: acha as vias numa foto da maquete VAZIA e salva as faixas"
    )
    c.add_argument("--imagem", help="usa esta foto em vez da câmera")
    c.add_argument(
        "--ao-vivo",
        action="store_true",
        help="janela com a câmera ao vivo para posicionar (s = salvar, r = girar, q = sair)",
    )
    c.add_argument(
        "--tela-cheia", action="store_true", help="abre a janela em tela cheia (t alterna)"
    )
    c.add_argument(
        "--rotacao",
        type=float,
        default=0.0,
        help="giro da câmera em graus, sentido horário (0 = norte no topo da imagem)",
    )
    c.add_argument("--pasta", default="calibracao", help="onde salvar (padrão: calibracao/)")
    c.set_defaults(fn=cmd_calibrar)

    k = sub.add_parser("contar", help="visão: conta veículos por via (câmera ou --imagem)")
    k.add_argument("--imagem", help="conta nesta foto (uma vez) em vez da câmera")
    k.add_argument(
        "--ao-vivo",
        action="store_true",
        help="janela com a câmera e a fila por via ao vivo (f = salvar foto, q = sair)",
    )
    k.add_argument(
        "--tela-cheia", action="store_true", help="abre a janela em tela cheia (t alterna)"
    )
    k.add_argument("--pasta", default="calibracao", help="calibração a usar (padrão: calibracao/)")
    k.add_argument(
        "--intervalo",
        type=float,
        default=1.0,
        help="segundos entre leituras (no --ao-vivo, entre linhas impressas)",
    )
    k.add_argument("--uma-vez", action="store_true", help="faz uma leitura da câmera e sai")
    k.add_argument(
        "--detector",
        choices=("yolo", "classico"),
        default="yolo",
        help="yolo (padrão; modelo em VISION_MODEL) ou classico (textura/cor, sem rede neural)",
    )
    k.add_argument("--modelo", help="modelo YOLO (padrão: VISION_MODEL do .env)")
    k.add_argument(
        "--classes",
        help="classes que contam, ex.: car,truck (padrão VISION_CLASSES; vazio = todas)",
    )
    k.add_argument("--conf", type=float, help="confiança mínima do YOLO (padrão: VISION_CONF)")
    k.add_argument(
        "--comprimento-carro",
        type=float,
        default=0.66,
        help="só no detector clássico: carrinho ÷ largura da via (padrão 0.66)",
    )
    k.add_argument("--saida", help="imagem com a contagem (padrão: <pasta>/contagem.png)")
    k.set_defaults(fn=cmd_contar)
    c = sub.add_parser("count", help="mostra a fila de veículos por via (câmera + YOLO)")
    c.add_argument("--sim", action="store_true", help="contagem simulada, sem câmera")
    c.add_argument("--seed", type=int, default=None, help="semente da simulação")
    c.add_argument("--show", action="store_true", help="janela com caixas e ROIs (precisa de tela)")
    c.add_argument("--interval", type=float, default=None, help="pausa entre leituras (s)")
    c.set_defaults(fn=cmd_count)
    sn = sub.add_parser("snapshot", help="salva um frame da câmera em snapshots/")
    sn.add_argument("-o", "--output", help="arquivo de saída (.jpg)")
    sn.set_defaults(fn=cmd_snapshot)
    args = p.parse_args()
    if getattr(args, "interval", 0) is None:
        args.interval = 1.0 if args.sim else 0.0
    args.fn(Config.load(), args)
