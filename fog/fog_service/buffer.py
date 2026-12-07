"""Buffer offline en SQLite, seguro entre hilos y con prioridad para los eventos críticos."""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time

log = logging.getLogger("fogguard.buffer")

PRIORIDAD_CRITICA = 0
PRIORIDAD_ADVERTENCIA = 1
PRIORIDAD_RESUMEN = 2


class BufferOffline:
    def __init__(self, ruta: str = "/data/buffer.db", max_filas: int = 200_000):
        directorio = os.path.dirname(ruta)
        if directorio:
            os.makedirs(directorio, exist_ok=True)
        self.ruta = ruta
        self.max_filas = max_filas
        self._candado = threading.Lock()
        self._con = sqlite3.connect(ruta, check_same_thread=False, isolation_level=None)
        with self._candado:
            self._con.execute("PRAGMA journal_mode=WAL")
            self._con.execute("PRAGMA synchronous=NORMAL")
            self._con.execute(
                """CREATE TABLE IF NOT EXISTS cola (
                       id INTEGER PRIMARY KEY AUTOINCREMENT,
                       prioridad INTEGER NOT NULL,
                       topico TEXT NOT NULL,
                       payload TEXT NOT NULL,
                       creado REAL NOT NULL
                   )"""
            )
            self._con.execute(
                "CREATE INDEX IF NOT EXISTS idx_cola_orden ON cola (prioridad, id)")

    def encolar(self, topico: str, payload: dict | str, prioridad: int = PRIORIDAD_RESUMEN) -> int:
        texto = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
        with self._candado:
            cur = self._con.execute(
                "INSERT INTO cola (prioridad, topico, payload, creado) VALUES (?, ?, ?, ?)",
                (int(prioridad), topico, texto, time.time()),
            )
            fila_id = cur.lastrowid
            self._recortar()
        return fila_id

    def _recortar(self) -> None:
        """Si el buffer supera `max_filas`, descarta lo más viejo y menos prioritario."""
        total = self._con.execute("SELECT COUNT(*) FROM cola").fetchone()[0]
        exceso = total - self.max_filas
        if exceso > 0:
            self._con.execute(
                "DELETE FROM cola WHERE id IN ("
                " SELECT id FROM cola ORDER BY prioridad DESC, id ASC LIMIT ?)",
                (exceso,),
            )
            log.warning("[BUFFER] lleno: se descartaron %d mensajes antiguos", exceso)

    def siguientes(self, n: int = 25) -> list[tuple[int, str, str]]:
        """Devuelve hasta `n` mensajes `(id, topico, payload)` en orden de salida, sin borrarlos."""
        with self._candado:
            return self._con.execute(
                "SELECT id, topico, payload FROM cola ORDER BY prioridad ASC, id ASC LIMIT ?",
                (int(n),),
            ).fetchall()

    def borrar(self, ids: list[int]) -> None:
        if not ids:
            return
        with self._candado:
            self._con.executemany("DELETE FROM cola WHERE id = ?", [(i,) for i in ids])

    def tamano(self) -> int:
        with self._candado:
            return self._con.execute("SELECT COUNT(*) FROM cola").fetchone()[0]

    def cerrar(self) -> None:
        with self._candado:
            self._con.close()
