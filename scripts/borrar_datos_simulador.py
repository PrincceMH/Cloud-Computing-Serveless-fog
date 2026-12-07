"""Borra de DynamoDB los resúmenes y eventos del simulador (sim-valle-1, sim-altura-1)."""
from __future__ import annotations

import argparse
import os
from collections import Counter

PREFIJO_SIM = "sim-"


def es_del_simulador(item: dict) -> bool:
    """True si el item viene de una estación simulada o mezcla datos simulados."""
    estaciones = str(item.get("estaciones") or "").split(",")
    estacion = str(item.get("estacion") or "")
    return estacion.startswith(PREFIJO_SIM) or any(
        e.strip().startswith(PREFIJO_SIM) for e in estaciones)


def buscar(tabla) -> list[dict]:
    """Recorre la tabla completa con un filtro en el servidor y devuelve las claves."""
    claves, inicio = [], None
    while True:
        argumentos = {
            "FilterExpression": "contains(estaciones, :sim) OR begins_with(estacion, :sim)",
            "ExpressionAttributeValues": {":sim": PREFIJO_SIM},
            "ProjectionExpression": "pk, sk, estaciones, estacion",
        }
        if inicio:
            argumentos["ExclusiveStartKey"] = inicio
        respuesta = tabla.scan(**argumentos)
        claves += [i for i in respuesta.get("Items", []) if es_del_simulador(i)]
        inicio = respuesta.get("LastEvaluatedKey")
        if not inicio:
            return claves


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tabla", default="fogguard-historial")
    parser.add_argument("--region", default=os.environ.get("AWS_REGION", "us-east-1"))
    parser.add_argument("--borrar", action="store_true",
                        help="borra de verdad; sin esta opción solo cuenta lo que se borraría")
    args = parser.parse_args()

    import boto3

    tabla = boto3.resource("dynamodb", region_name=args.region).Table(args.tabla)
    items = buscar(tabla)
    por_tipo = Counter(str(i["pk"]).split("#")[0] for i in items)
    detalle = ", ".join(f"{tipo}={n}" for tipo, n in sorted(por_tipo.items())) or "ninguno"
    print(f"Items del simulador en {args.tabla}: {len(items)} ({detalle})")
    if not items:
        return
    if not args.borrar:
        print("Modo de prueba: no se borró nada. Para borrarlos agrega --borrar")
        return
    with tabla.batch_writer() as lote:
        for item in items:
            lote.delete_item(Key={"pk": item["pk"], "sk": item["sk"]})
    print(f"Borrados {len(items)} items. Los datos en S3 se conservan; Athena ya los excluye.")


if __name__ == "__main__":
    main()
