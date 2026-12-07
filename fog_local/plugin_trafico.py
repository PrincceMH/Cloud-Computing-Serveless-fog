"""Plugin de amqtt: pasa cada conexión y cada mensaje del broker al monitor de tráfico del fog."""
from __future__ import annotations

from dataclasses import dataclass

from amqtt.plugins.base import BasePlugin

MONITOR = None   # Lo asigna iniciar.py antes de arrancar el broker


class PluginTrafico(BasePlugin):
    @dataclass
    class Config:
        pass

    async def on_broker_client_connected(self, client_id: str, client_session=None) -> None:
        if MONITOR is not None:
            MONITOR.conexion(str(client_id or ""))

    async def on_broker_message_received(self, client_id: str, message=None) -> None:
        if MONITOR is not None and message is not None:
            MONITOR.mensaje(str(client_id or ""), str(message.topic), bytes(message.data or b""))
