import json
import os
import sys

import pytest

DIR_SERVICIO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, DIR_SERVICIO)


@pytest.fixture
def modelo():
    with open(os.path.join(DIR_SERVICIO, "modelo_inicial.json"), encoding="utf-8") as f:
        return json.load(f)
