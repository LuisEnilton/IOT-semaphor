"""Contagem de veículos por via (E2).

- VehicleCounter: interface que o algoritmo de fila usa. A visão computacional (E4)
  vai implementar a mesma interface.
- SimulatedTraffic: tráfego simulado. Veículos chegam aleatoriamente em cada via e
  saem durante o verde. Também mede o tempo de espera (métrica D3).
- BackgroundCounter: roda uma contagem lenta (câmera + YOLO, ~1 s) numa thread e entrega a
  última leitura na hora, para não atrasar o heartbeat do controlador.
"""

from __future__ import annotations

import logging
import random
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

from .protocol import ROADS

log = logging.getLogger("semaphor_edge")

# Cenário padrão: via A (N/S) mais carregada que a via B (L/O). Veículos por segundo.
DEFAULT_ARRIVALS = {"N": 0.35, "S": 0.3, "L": 0.1, "O": 0.1}


class VehicleCounter(Protocol):
    def counts(self) -> dict[str, int]:
        """Veículos parados em cada via (`N`, `L`, `S`, `O`)."""
        ...


def parse_arrivals(text: str) -> dict[str, float]:
    """Converte 'N=0.3,S=0.3,L=0.1,O=0.1' em taxas de chegada (veículos/s)."""
    rates = dict.fromkeys(ROADS, 0.0)
    for part in filter(None, (p.strip() for p in text.split(","))):
        road, _, value = part.partition("=")
        road = road.strip().upper()
        if road not in ROADS:
            raise ValueError(f"via inválida em --chegadas: {road!r} (use {ROADS})")
        try:
            rate = float(value)
        except ValueError:
            raise ValueError(f"taxa inválida para {road}: {value!r}") from None
        if rate < 0:
            raise ValueError(f"taxa negativa para {road}")
        rates[road] = rate
    return rates


@dataclass
class TrafficStats:
    served: int = 0
    total_wait_s: float = 0.0
    max_queue: dict[str, int] = field(default_factory=lambda: dict.fromkeys(ROADS, 0))
    # Espera dos veículos que ainda estavam na fila ao fim da medição.
    pending: int = 0
    pending_wait_s: float = 0.0

    @property
    def avg_wait_s(self) -> float:
        """Tempo médio de espera, contando também quem ainda está na fila."""
        n = self.served + self.pending
        return (self.total_wait_s + self.pending_wait_s) / n if n else 0.0


class SimulatedTraffic:
    """Filas simuladas por via.

    Chegadas: processo aleatório com taxa `arrivals[via]` (veículos/s).
    Saídas: com a via em verde, sai um veículo a cada `headway_s` segundos.
    """

    def __init__(
        self,
        arrivals: dict[str, float] | None = None,
        headway_s: float = 1.0,
        seed: int | None = None,
    ) -> None:
        self.arrivals = {r: (arrivals or DEFAULT_ARRIVALS).get(r, 0.0) for r in ROADS}
        self.headway_s = headway_s
        self._rng = random.Random(seed)
        self._queues: dict[str, deque[float]] = {r: deque() for r in ROADS}
        self._credit = dict.fromkeys(ROADS, 0.0)
        self._last: float | None = None
        self.stats = TrafficStats()

    def counts(self) -> dict[str, int]:
        return {r: len(q) for r, q in self._queues.items()}

    def update(self, now: float, roads: dict[str, str]) -> None:
        """Avança a simulação até `now` com o estado atual do semáforo."""
        if self._last is None:
            self._last = now
            return
        dt = now - self._last
        self._last = now
        if dt <= 0:
            return
        for road, queue in self._queues.items():
            # Chegadas: em média `rate * dt` veículos neste intervalo.
            expected = self.arrivals[road] * dt
            arrivals = int(expected) + (self._rng.random() < expected - int(expected))
            queue.extend([now] * arrivals)
            # Saídas durante o verde.
            if roads.get(road) == "green":
                self._credit[road] += dt / self.headway_s
                while self._credit[road] >= 1 and queue:
                    self._credit[road] -= 1
                    self.stats.served += 1
                    self.stats.total_wait_s += now - queue.popleft()
                if not queue:
                    self._credit[road] = 0.0  # não acumula vazão com a via vazia
            else:
                self._credit[road] = 0.0
            self.stats.max_queue[road] = max(self.stats.max_queue[road], len(queue))

    def finish(self, now: float) -> TrafficStats:
        """Fecha a medição incluindo a espera de quem ainda está na fila."""
        self.stats.pending = sum(len(q) for q in self._queues.values())
        self.stats.pending_wait_s = sum(now - t for q in self._queues.values() for t in q)
        return self.stats


class CountUnavailable(RuntimeError):
    """A contagem não está disponível agora (câmera sem leitura ou leitura velha demais)."""


@dataclass(frozen=True)
class Reading:
    at: float  # relógio (monotonic) do fim da leitura
    counts: dict[str, int]
    extra: Any  # o que a fonte quiser guardar junto (ex.: frame e caixas, para a janela)
    seq: int  # número da leitura, para saber se chegou uma nova


class BackgroundCounter:
    """VehicleCounter que lê `read()` sem parar numa thread e devolve a última contagem.

    `read()` devolve (contagens, extra). `counts()` não bloqueia: devolve a última leitura ou
    levanta CountUnavailable se ainda não houve leitura ou se ela tem mais de `max_age_s`
    (câmera travada). Erros de `read()` são registrados e a leitura é tentada de novo.
    """

    def __init__(
        self,
        read: Callable[[], tuple[dict[str, int], Any]],
        max_age_s: float = 5.0,
        retry_s: float = 1.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._read = read
        self.max_age_s = max_age_s
        self._retry_s = retry_s
        self._clock = clock
        self._lock = threading.Lock()
        self._latest: Reading | None = None
        self._last_error: str | None = None
        self._stop = threading.Event()
        self._new = threading.Event()
        self._thread: threading.Thread | None = None

    def step(self) -> bool:
        """Faz uma leitura (a thread chama em laço). Devolve False se `read()` falhou."""
        try:
            counts, extra = self._read()
        except Exception as e:  # câmera/modelo: registra e tenta de novo
            msg = f"{type(e).__name__}: {e}"
            if msg != self._last_error:
                log.warning("contagem falhou (%s); tentando de novo", msg)
                self._last_error = msg
            return False
        if self._last_error is not None:
            log.info("contagem voltou")
            self._last_error = None
        with self._lock:
            seq = self._latest.seq + 1 if self._latest else 1
            self._latest = Reading(self._clock(), dict(counts), extra, seq)
        self._new.set()
        return True

    def latest(self) -> Reading | None:
        with self._lock:
            return self._latest

    def counts(self) -> dict[str, int]:
        r = self.latest()
        if r is None:
            raise CountUnavailable("ainda sem leitura da câmera")
        age = self._clock() - r.at
        if age > self.max_age_s:
            raise CountUnavailable(f"última leitura da câmera há {age:.0f} s")
        return dict(r.counts)

    def wait_first(self, timeout_s: float) -> bool:
        """Espera a primeira leitura (o modelo leva alguns segundos para carregar)."""
        return self._new.wait(timeout_s)

    def start(self) -> None:
        def loop() -> None:
            while not self._stop.is_set():
                if not self.step():
                    self._stop.wait(self._retry_s)

        self._thread = threading.Thread(target=loop, name="contagem", daemon=True)
        self._thread.start()

    def stop(self, timeout_s: float = 5.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout_s)
