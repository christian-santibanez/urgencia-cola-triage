import json

from src.dominio.objetivos import OBJETIVOS, cargar_objetivos


def test_objetivos_valores_correctos():
    assert OBJETIVOS == {1: 0, 2: 10, 3: 60, 4: 120, 5: 240}


def test_cargar_objetivos_ruta_temporal(tmp_path):
    datos = {
        "unidad": "minutos desde el triage hasta el inicio de atención",
        "objetivo": {"C1": 0, "C2": 5, "C3": 30, "C4": 60, "C5": 120},
        "nota": "Valores de ejemplo del desafío, no son norma técnica ni indicación clínica.",
    }
    f = tmp_path / "objetivos.json"
    f.write_text(json.dumps(datos), encoding="utf-8")
    assert cargar_objetivos(ruta=f) == {1: 0, 2: 5, 3: 30, 4: 60, 5: 120}
