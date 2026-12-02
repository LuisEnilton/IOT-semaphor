"""Scanner Bluetooth LE (bleak + BlueZ) numa thread própria.

Só este módulo depende do `bleak`, e ele é importado só quando o scan começa, então os testes e o
CI não precisam de Bluetooth. O filtro é pelo nome anunciado, não pelo endereço: o iPhone usa
endereço aleatório que muda de tempos em tempos. O scan é ativo porque o iOS pode mandar o nome
na *scan response*.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import Callable

log = logging.getLogger("semaphor_edge")

# (nome anunciado ou None, endereço, RSSI em dBm)
OnAdvert = Callable[[str | None, str, int], None]


class BleScanner:
    def __init__(self, on_advert: OnAdvert, name: str | None = None) -> None:
        """`name=None` repassa todos os anúncios (usado na calibração)."""
        self._on_advert = on_advert
        self._name = name
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.error: BaseException | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="ble-scan", daemon=True)
        self._thread.start()

    def stop(self, timeout_s: float = 3.0) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout_s)

    def _run(self) -> None:
        try:
            asyncio.run(self._scan())
        except Exception as e:  # sem adaptador, BlueZ parado, sem permissão...
            self.error = e
            log.error("Bluetooth indisponível: %s", describe_error(e))

    async def _scan(self) -> None:
        from bleak import BleakScanner

        def callback(device, adv) -> None:
            name = adv.local_name or device.name
            if self._name is None or name == self._name:
                self._on_advert(name, device.address, adv.rssi)

        async with BleakScanner(detection_callback=callback, scanning_mode="active"):
            log.info(
                "scan Bluetooth ativo%s", f" (procurando {self._name!r})" if self._name else ""
            )
            while not self._stop.is_set():
                await asyncio.sleep(0.2)


def describe_error(e: BaseException) -> str:
    """Mensagem legível (o bleak às vezes guarda uma tupla em `args`)."""
    return str(e.args[0]) if e.args else repr(e)
