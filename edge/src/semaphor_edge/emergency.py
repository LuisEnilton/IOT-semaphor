"""Detecção de veículo de emergência por proximidade Bluetooth (lógica pura, sem BLE).

Na maquete, a "ambulância" é um celular anunciando BLE com um nome fixo (ex.: `AMB-1`, pelo
nRF Connect). O Pi mede o RSSI de cada anúncio e decide se o celular está perto:

- média exponencial do RSSI (um pico isolado não dispara);
- histerese: liga com a média >= `enter_dbm` e só desliga com a média < `exit_dbm`;
- sem anúncio por `lost_s`, considera que o veículo foi embora;
- um pedido dura no máximo `max_hold_s`; depois disso fica travado até o celular se afastar,
  para um celular esquecido perto do Pi não deixar a outra via sem verde.

A via da ambulância é fixa (`road`): um único receptor mede distância, não direção.
O tempo é sempre passado de fora (`now`, em segundos), como em `phases.py`.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass

from .protocol import ROAD_GROUP, ROADS


@dataclass(frozen=True)
class EmergencyParams:
    name: str = "AMB-1"
    road: str = "N"
    enter_dbm: float = -60.0
    exit_dbm: float = -72.0
    lost_s: float = 3.0
    max_hold_s: float = 30.0
    alpha: float = 0.3

    def __post_init__(self) -> None:
        if not self.name:
            raise ValueError("nome do anúncio BLE vazio")
        if self.road not in ROADS:
            raise ValueError(f"via inválida: {self.road!r} (use {ROADS})")
        if self.exit_dbm >= self.enter_dbm:
            raise ValueError("o limiar de saída deve ser menor que o de entrada (histerese)")
        if self.lost_s <= 0 or self.max_hold_s <= 0:
            raise ValueError("tempos de emergência devem ser maiores que zero")
        if not 0 < self.alpha <= 1:
            raise ValueError("alpha da média deve estar entre 0 (exclusivo) e 1")

    @property
    def group(self) -> str:
        return ROAD_GROUP[self.road]


class ProximityDetector:
    """Recebe o RSSI dos anúncios (thread do Bluetooth) e responde se há pedido de prioridade
    (thread do controlador). Os métodos públicos são protegidos por lock."""

    def __init__(self, params: EmergencyParams) -> None:
        self.params = params
        self._lock = threading.Lock()
        self.last_rssi: int | None = None
        self.smoothed: float | None = None
        self._last_seen: float | None = None
        self._near = False
        self._near_since: float | None = None

    def observe(self, rssi: int, now: float) -> None:
        with self._lock:
            self._refresh(now)
            a = self.params.alpha
            self.last_rssi = rssi
            self.smoothed = rssi if self.smoothed is None else a * rssi + (1 - a) * self.smoothed
            self._last_seen = now
            self._refresh(now)

    def active(self, now: float) -> bool:
        """True se o celular está perto (independente do limite de tempo)."""
        with self._lock:
            self._refresh(now)
            return self._near

    def hold_elapsed(self, now: float) -> float | None:
        """Segundos desde que o celular ficou perto (conta para `max_hold_s`), ou None se longe."""
        with self._lock:
            self._refresh(now)
            return None if self._near_since is None else now - self._near_since

    def requested_group(self, now: float) -> str | None:
        """Grupo ("A"/"B") que deve receber prioridade agora, ou None."""
        with self._lock:
            self._refresh(now)
            if not self._near or now - self._near_since >= self.params.max_hold_s:
                return None
            return self.params.group

    def _refresh(self, now: float) -> None:
        p = self.params
        if self._last_seen is None or now - self._last_seen > p.lost_s:
            self._near = False
            self.smoothed = None  # recomeça a média no próximo anúncio
        elif not self._near and self.smoothed >= p.enter_dbm:
            self._near = True
        elif self._near and self.smoothed < p.exit_dbm:
            self._near = False
        if not self._near:
            self._near_since = None
        elif self._near_since is None:
            self._near_since = now
