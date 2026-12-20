from datetime import datetime, timedelta

from src.dominio.alertas import evaluar_saturacion, evaluar_tiempo_excedido
from src.dominio.cola import calcular_cola
from src.dominio.estados import PacienteEnCola

T = datetime(2026, 12, 16, 10, 0)


def _pac(pid, cat, minutos_espera):
    return PacienteEnCola(pid, cat, T - timedelta(minutes=minutos_espera))


def _cola_con_c3_efectivas(n, ahora):
    # C4 con espera > 240 min -> efectiva C3
    return calcular_cola([_pac(f"P{i}", 4, 300) for i in range(n)], ahora)


def test_saturacion_al_umbral():
    ahora = T + timedelta(hours=5)
    cola = _cola_con_c3_efectivas(5, ahora)
    alerta = evaluar_saturacion(cola, ahora, None)
    assert alerta is not None
    assert alerta.tipo == "saturacion_c3"
    assert alerta.paciente_id is None


def test_saturacion_bajo_umbral():
    ahora = T + timedelta(hours=5)
    cola = _cola_con_c3_efectivas(4, ahora)
    assert evaluar_saturacion(cola, ahora, None) is None


def test_no_segunda_alerta_59min():
    ahora = T + timedelta(hours=5)
    cola = _cola_con_c3_efectivas(5, ahora)
    assert evaluar_saturacion(cola, ahora, None) is not None
    assert (
        evaluar_saturacion(cola, ahora + timedelta(minutes=59), ahora)
        is None
    )


def test_nueva_alerta_60min():
    ahora = T + timedelta(hours=5)
    cola = _cola_con_c3_efectivas(5, ahora)
    assert evaluar_saturacion(cola, ahora, None) is not None
    alerta = evaluar_saturacion(
        cola, ahora + timedelta(minutes=60), ahora
    )
    assert alerta is not None


def test_tiempo_excedido_una_vez():
    pac = _pac("PAC-X", 3, 61)  # C3 objetivo 60 -> excede
    ahora = T
    alerta = evaluar_tiempo_excedido(pac, ahora, ya_tiene_alerta=False)
    assert alerta is not None
    assert alerta.tipo == "tiempo_excedido"
    assert alerta.paciente_id == "PAC-X"
    assert alerta.hora_cruce_determinista == T - timedelta(minutes=61) + timedelta(
        minutes=60
    )
    assert evaluar_tiempo_excedido(pac, ahora, ya_tiene_alerta=True) is None


def test_hora_cruce_en_alerta_tiempo_excedido():
    # PAC-104: C4 original, hora_triage 07:00 -> cruce a las 09:00
    pac = PacienteEnCola(
        "PAC-104", 4, datetime(2026, 12, 16, 7, 0)
    )
    ahora = datetime(2026, 12, 16, 11, 5)
    alerta = evaluar_tiempo_excedido(pac, ahora, ya_tiene_alerta=False)
    assert alerta.hora_cruce_determinista == datetime(2026, 12, 16, 9, 0)
