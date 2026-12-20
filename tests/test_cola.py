from datetime import datetime, timedelta

from src.dominio.cola import calcular_cola
from src.dominio.estados import PacienteEnCola

AHORA = datetime(2026, 12, 16, 11, 5)


def _pac(pid, cat, hora_triage):
    return PacienteEnCola(pid, cat, hora_triage)


def test_orden_por_categoria():
    cola = calcular_cola(
        [
            _pac("A", 4, AHORA - timedelta(minutes=50)),
            _pac("B", 2, AHORA - timedelta(minutes=10)),
            _pac("C", 3, AHORA - timedelta(minutes=30)),
        ],
        AHORA,
    )
    assert [e.paciente_id for e in cola] == ["B", "C", "A"]


def test_desempate_por_espera():
    cola = calcular_cola(
        [
            _pac("RECIENTE", 3, AHORA - timedelta(minutes=5)),
            _pac("ANTIGUO", 3, AHORA - timedelta(minutes=50)),
        ],
        AHORA,
    )
    assert [e.paciente_id for e in cola] == ["ANTIGUO", "RECIENTE"]


def test_desempate_paciente_id():
    t = AHORA - timedelta(minutes=30)
    cola = calcular_cola([_pac("PAC-B", 3, t), _pac("PAC-A", 3, t)], AHORA)
    assert [e.paciente_id for e in cola] == ["PAC-A", "PAC-B"]


def test_excede_no_cambia_orden():
    # Mismo cat_efectiva y misma espera relativa: excede_objetivo no ordena
    cola = calcular_cola(
        [
            _pac("SIN_EXCEDE", 2, AHORA - timedelta(minutes=10)),
            _pac("CON_EXCEDE", 2, AHORA - timedelta(minutes=10)),
        ],
        AHORA,
    )
    # C2 objetivo 10: espera exactamente 10 min -> no excede en ninguno.
    assert all(not e.excede_objetivo for e in cola)
    assert [e.paciente_id for e in cola] == ["CON_EXCEDE", "SIN_EXCEDE"]


def _pac_ca(pid, cat, hhmm):
    return _pac(pid, cat, datetime(2026, 12, 16, *map(int, hhmm.split(":"))))


def test_ca1_orden_pac101_104():
    pacientes = [
        _pac_ca("PAC-101", 3, "10:00"),
        _pac_ca("PAC-102", 4, "10:05"),
        _pac_ca("PAC-103", 2, "10:20"),
        _pac_ca("PAC-104", 4, "07:00"),
    ]
    cola = calcular_cola(pacientes, AHORA)
    assert [(e.paciente_id, e.categoria_efectiva, e.escalada) for e in cola] == [
        ("PAC-103", 2, False),
        ("PAC-104", 3, True),
        ("PAC-101", 3, False),
        ("PAC-102", 4, False),
    ]


def test_ca2_motivo_pac104():
    cola = calcular_cola([_pac_ca("PAC-104", 4, "07:00")], AHORA)
    assert cola[0].motivo == (
        "escalada de C4 a C3: espera 245 min > 2 x 120 min"
    )


def test_r4_08_pac104_a_las_1105_sin_eventos():
    # PAC-104 triage C4 a las 07:00; consulta a las 11:05 (sin evento nuevo)
    entrada = calcular_cola([_pac_ca("PAC-104", 4, "07:00")], AHORA)[0]
    assert entrada.categoria_efectiva == 3
    assert entrada.escalada is True
