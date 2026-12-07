"""Fixtures con cada Lambda cargada como un módulo con nombre propio (ver falsos.cargar)."""
import pytest

from falsos import cargar


@pytest.fixture(scope="session")
def procesa():
    return cargar("procesa_lecturas")


@pytest.fixture(scope="session")
def api():
    return cargar("api")


@pytest.fixture(scope="session")
def reporte():
    return cargar("reporte_diario")


# Las Lambdas de MLOps comparten el módulo mlops_comun: basta parchar comun._clientes una vez
@pytest.fixture(scope="session")
def entrenar():
    return cargar("mlops_entrenar")


@pytest.fixture(scope="session")
def evaluar():
    return cargar("mlops_evaluar")


@pytest.fixture(scope="session")
def desplegar():
    return cargar("mlops_desplegar")


@pytest.fixture(scope="session")
def avisar():
    return cargar("mlops_avisar")


@pytest.fixture(scope="session")
def comun(entrenar, evaluar, desplegar, avisar):
    assert entrenar.comun is evaluar.comun is desplegar.comun is avisar.comun
    return entrenar.comun


@pytest.fixture(scope="session")
def ingesta():
    return cargar("ingesta_iot")
