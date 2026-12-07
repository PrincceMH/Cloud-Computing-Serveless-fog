"""Pruebas del buffer offline (SQLite con prioridad)."""
import threading

from buffer import (BufferOffline, PRIORIDAD_ADVERTENCIA, PRIORIDAD_CRITICA,
                    PRIORIDAD_RESUMEN)


def test_criticos_salen_primero(tmp_path):
    b = BufferOffline(str(tmp_path / "b.db"))
    b.encolar("t/resumen", {"n": 1}, PRIORIDAD_RESUMEN)
    b.encolar("t/evento", {"n": 2}, PRIORIDAD_ADVERTENCIA)
    b.encolar("t/evento", {"n": 3}, PRIORIDAD_CRITICA)
    b.encolar("t/resumen", {"n": 4}, PRIORIDAD_RESUMEN)
    orden = [payload for (_, _, payload) in b.siguientes(10)]
    assert orden == ['{"n": 3}', '{"n": 2}', '{"n": 1}', '{"n": 4}']


def test_solo_se_borra_lo_confirmado_y_persiste(tmp_path):
    ruta = str(tmp_path / "b.db")
    b = BufferOffline(ruta)
    for i in range(5):
        b.encolar("t", {"i": i})
    ids = [fila[0] for fila in b.siguientes(2)]
    b.borrar(ids)
    assert b.tamano() == 3
    b.cerrar()
    assert BufferOffline(ruta).tamano() == 3  # Sobrevive a un reinicio


def test_recorta_al_superar_el_maximo(tmp_path):
    b = BufferOffline(str(tmp_path / "b.db"), max_filas=3)
    b.encolar("t", {"i": "critico"}, PRIORIDAD_CRITICA)
    for i in range(5):
        b.encolar("t", {"i": i}, PRIORIDAD_RESUMEN)
    assert b.tamano() == 3
    payloads = [p for (_, _, p) in b.siguientes(10)]
    assert payloads[0] == '{"i": "critico"}'  # Lo crítico no se descarta primero


def test_seguro_entre_hilos(tmp_path):
    b = BufferOffline(str(tmp_path / "b.db"))

    def productor():
        for i in range(200):
            b.encolar("t", {"i": i})

    hilos = [threading.Thread(target=productor) for _ in range(4)]
    for h in hilos:
        h.start()
    for h in hilos:
        h.join()
    assert b.tamano() == 800
