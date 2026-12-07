"""Clientes de AWS falsos, rutas del repo y carga de Lambdas, compartidos por los tests."""
import importlib.util
import io
import json
import sys
from pathlib import Path

RAIZ = Path(__file__).resolve().parents[2]
LAMBDAS = RAIZ / "cloud" / "lambdas"


def cargar(nombre: str):
    """Carga cloud/lambdas/<nombre>/app.py (todas se llaman app.py) como lambda_<nombre>."""
    carpeta = LAMBDAS / nombre
    sys.path.insert(0, str(carpeta))
    try:
        spec = importlib.util.spec_from_file_location(f"lambda_{nombre}", carpeta / "app.py")
        modulo = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(modulo)
    finally:
        sys.path.remove(str(carpeta))
    return modulo


class ErrorAws(Exception):
    """Imita botocore.exceptions.ClientError (solo el atributo `response`)."""

    def __init__(self, codigo: str):
        super().__init__(codigo)
        self.response = {"Error": {"Code": codigo}}


class Registro:
    """Cliente falso de AWS: registra cada llamada y responde con lo configurado."""

    def __init__(self, **respuestas):
        self.llamadas = []
        self.respuestas = respuestas

    def __getattr__(self, metodo):
        def llamar(**kwargs):
            self.llamadas.append((metodo, kwargs))
            r = self.respuestas.get(metodo)
            if isinstance(r, Exception):
                raise r
            return r(**kwargs) if callable(r) else (r if r is not None else {})
        return llamar


def cuerpo(datos) -> dict:
    texto = datos if isinstance(datos, (str, bytes)) else json.dumps(datos)
    if isinstance(texto, str):
        texto = texto.encode()
    return {"Body": io.BytesIO(texto)}
