"""Lambda mlops_avisar: correo SNS cuando hay un SVM nuevo en el fog o cuando el ciclo falla."""
from __future__ import annotations

import os

import mlops_comun as comun
from mlops_comun import log

TOPIC_ARN = os.environ.get("TOPIC_ARN", "")


def _texto_metricas(nombre: str, m: dict | None) -> str:
    if not m:
        return f"{nombre}: sin datos"
    return (f"{nombre}: precisión {m.get('precision')}, recall {m.get('recall')}, F1 {m.get('f1')}"
            f" | matriz: {m.get('vp')} VP, {m.get('fn')} FN, {m.get('fp')} FP, {m.get('vn')} VN")


def publicar(asunto: str, cuerpo: str) -> bool:
    """Publica en SNS; el asunto debe ser ASCII y de menos de 100 caracteres."""
    if not TOPIC_ARN:
        log.warning("[MLOPS] TOPIC_ARN vacío: no se envía el aviso %r", asunto)
        return False
    comun.cliente("sns").publish(TopicArn=TOPIC_ARN, Subject=asunto[:99], Message=cuerpo)
    log.info("[MLOPS] aviso enviado: %s", asunto)
    return True


def avisar_ok(e: dict) -> dict:
    version = e["candidato"]["version"]
    cuerpo = (f"El SVM de tráfico {version} se entrenó solo con {e.get('minutos_datos')} min de "
              f"tráfico real y ya está en el fog local ({e.get('desplegado_en', 'fog-a')}).\n"
              f"Motivo: {e.get('motivo')}\n\n"
              f"{_texto_metricas('Nuevo', e.get('metricas_candidato'))}\n"
              f"{_texto_metricas('Anterior ' + str(e.get('version_actual')), e.get('metricas_actual'))}")
    return {**e, "resultado": "desplegado",
            "avisado": publicar(f"FogGuard MLOps: SVM {version} en el fog", cuerpo)}


def avisar_descartado(e: dict) -> dict:
    """Un candidato que no mejora solo se registra; un error del ciclo sí se avisa."""
    error = e.get("error")
    if not error:
        log.info("[MLOPS] candidato descartado: %s", e.get("motivo"))
        return {**e, "resultado": "descartado", "avisado": False}
    motivo = f"{error.get('Error')}: {str(error.get('Cause'))[:500]}"
    comun.actualizar_modelo_item((e.get("candidato") or {}).get("version") or "error",
                                 estado="error", motivo=motivo, ts=comun.ahora_iso())
    enviado = publicar("FogGuard MLOps: fallo el reentrenamiento",
                       f"El ciclo de reentrenamiento del SVM falló.\n{motivo}")
    return {**e, "resultado": "error", "avisado": enviado, "motivo": motivo}


ACCIONES = {"avisar_ok": avisar_ok, "avisar_descartado": avisar_descartado}


def handler(event, _context):
    return comun.ejecutar(event, ACCIONES)
