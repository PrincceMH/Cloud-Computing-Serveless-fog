"""Consultas a Athena; copia idéntica en api, mlops_entrenar y mlops_evaluar."""
from __future__ import annotations

import os
import time

ESTADOS_FINALES = ("SUCCEEDED", "FAILED", "CANCELLED")
_TIPOS_ENTEROS = ("tinyint", "smallint", "integer", "int", "bigint")
_TIPOS_REALES = ("double", "float", "real", "decimal")

_cliente = None


def _athena():
    global _cliente
    if _cliente is None:
        import boto3  # Diferido: los tests no necesitan AWS

        _cliente = boto3.client("athena")
    return _cliente


def convertir(valor: str | None, tipo: str):
    """Convierte el texto que devuelve Athena al tipo de la columna."""
    if valor is None:
        return None
    tipo = (tipo or "").lower()
    try:
        if tipo in _TIPOS_ENTEROS:
            return int(valor)
        if tipo in _TIPOS_REALES:
            return float(valor)
        if tipo == "boolean":
            return valor.lower() == "true"
    except ValueError:
        return None
    return valor


def filas_de_resultado(paginas: list[dict]) -> list[dict]:
    """Une las páginas de get_query_results en una lista de diccionarios, sin la cabecera."""
    filas: list[dict] = []
    columnas: list[tuple[str, str]] | None = None
    primera = True
    for pagina in paginas:
        resultado = pagina["ResultSet"]
        if columnas is None:
            columnas = [(c["Name"], c.get("Type", "varchar"))
                        for c in resultado["ResultSetMetadata"]["ColumnInfo"]]
        for fila in resultado["Rows"]:
            if primera:  # La primera fila de la primera página es la cabecera
                primera = False
                continue
            valores = [d.get("VarCharValue") for d in fila["Data"]]
            filas.append({nombre: convertir(v, tipo)
                          for (nombre, tipo), v in zip(columnas, valores)})
    return filas


def consultar(sql: str, parametros: list[str] | None = None, espera_max_s: float = 25.0,
              max_filas: int = 10000) -> list[dict]:
    """Ejecuta sql con sus parámetros en ATHENA_WG y devuelve las filas ya convertidas."""
    athena = _athena()
    argumentos = {
        "QueryString": sql,
        "QueryExecutionContext": {"Database": os.environ.get("GLUE_DB", "fogguard_db")},
        "WorkGroup": os.environ.get("ATHENA_WG", "fogguard-wg"),
    }
    if parametros:
        argumentos["ExecutionParameters"] = parametros
    qid = athena.start_query_execution(**argumentos)["QueryExecutionId"]

    fin = time.monotonic() + espera_max_s
    pausa = 0.3
    while True:
        estado = athena.get_query_execution(QueryExecutionId=qid)["QueryExecution"]["Status"]
        if estado["State"] in ESTADOS_FINALES:
            break
        if time.monotonic() >= fin:
            athena.stop_query_execution(QueryExecutionId=qid)
            raise TimeoutError(f"Athena no terminó en {espera_max_s:.0f} s (consulta {qid})")
        time.sleep(pausa)
        pausa = min(pausa * 1.5, 2.0)
    if estado["State"] != "SUCCEEDED":
        raise RuntimeError(f"Athena {estado['State']}: {estado.get('StateChangeReason', '')}")

    paginas = []
    total = 0
    for pagina in athena.get_paginator("get_query_results").paginate(QueryExecutionId=qid):
        paginas.append(pagina)
        total += len(pagina["ResultSet"]["Rows"])
        if total > max_filas:
            break
    return filas_de_resultado(paginas)[:max_filas]
