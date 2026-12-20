from datetime import datetime, timedelta

import pytest

from src.dominio.estados import (
    CancelarAsignacionBox,
    Contexto,
    InsertarAlerta,
    InsertarCambioEstado,
    InsertarDiscrepancia,
    InsertarEscalamiento,
    InsertarEvento,
    InsertarRechazo,
    PacienteEnCola,
    transicion_valida,
)
from src.dominio.motor import procesar
from src.dominio.validacion import validar_entrada

T = datetime(2026, 12, 16, 10, 0)


def _ctx(**kw):
    base = dict(
        estado_actual=None,
        pacientes_en_cola=[],
        ultima_alerta_saturacion=None,
        event_id_ya_existe=False,
    )
    base.update(kw)
    return Contexto(**base)


def _ev(pid="PAC-1", tipo="llegada", eid="EV-1", fh="2026-12-16T10:00", **extra):
    raw = {
        "event_id": eid,
        "paciente_id": pid,
        "tipo": tipo,
        "fecha_hora": fh,
    }
    raw.update(extra)
    return raw


# ── transicion_valida ────────────────────────────────────────────────────────


def test_transicion_valida_triage_sin_llegada():
    assert transicion_valida(None, "triage") is False


def test_transicion_valida_alta_sobre_inicio():
    assert transicion_valida("inicio_atencion", "alta") is True
    assert transicion_valida("inicio_atencion", "hospitalizacion") is True


def test_transicion_invalida_llegada_terminal():
    assert transicion_valida("alta", "llegada") is False
    assert transicion_valida("hospitalizacion", "llegada") is False


# ── validar_entrada ──────────────────────────────────────────────────────────


def test_validar_entrada_campo_event_id_ausente():
    r = validar_entrada(_ev(eid=None))
    assert isinstance(r, InsertarRechazo)
    assert r.motivo == "campo requerido ausente: event_id"


@pytest.mark.parametrize("vacio", ["", "   ", "\t\n"])
def test_validar_entrada_event_id_vacio(vacio):
    r = validar_entrada(_ev(eid=vacio))
    assert isinstance(r, InsertarRechazo)
    assert r.motivo == "campo requerido ausente: event_id"


@pytest.mark.parametrize("vacio", ["", "   "])
def test_validar_entrada_paciente_id_vacio(vacio):
    r = validar_entrada(_ev(pid=vacio))
    assert isinstance(r, InsertarRechazo)
    assert r.motivo == "campo requerido ausente: paciente_id"


def test_validar_entrada_ids_con_espacios_no_se_normalizan():
    r = validar_entrada(_ev(eid=" EV-1 ", pid=" PAC-1 "))
    assert not isinstance(r, InsertarRechazo)
    assert r.event_id == " EV-1 "
    assert r.paciente_id == " PAC-1 "


def test_validar_entrada_fecha_hora_normaliza_segundos():
    r = validar_entrada(_ev(fh="2026-12-16T10:00:00.123456"))
    assert not isinstance(r, InsertarRechazo)
    assert r.fecha_hora == datetime(2026, 12, 16, 10, 0, 0)


def test_validar_entrada_campo_paciente_id_no_string():
    r = validar_entrada(_ev(pid=123))
    assert isinstance(r, InsertarRechazo)
    assert r.motivo == "campo requerido ausente: paciente_id"


def test_validar_entrada_fecha_hora_invalida():
    for fh in (None, "no-es-fecha", 123):
        r = validar_entrada(_ev(fh=fh))
        assert isinstance(r, InsertarRechazo)
        assert r.motivo == "fecha_hora inválida"


def test_validar_entrada_fecha_hora_con_tz():
    r = validar_entrada(_ev(fh="2026-12-16T10:00:00+00:00"))
    assert isinstance(r, InsertarRechazo)
    assert r.motivo == "fecha_hora inválida"


def test_validar_entrada_tipo_desconocido():
    r = validar_entrada(_ev(tipo="TRIAGE"))
    assert isinstance(r, InsertarRechazo)
    assert r.motivo == "tipo desconocido"
    r = validar_entrada(_ev(tipo=5))
    assert r.motivo == "tipo desconocido"


@pytest.mark.parametrize("cat", [True, False])
def test_validar_entrada_categoria_bool(cat):
    r = validar_entrada(_ev(tipo="triage", categoria=cat))
    assert isinstance(r, InsertarRechazo)
    assert r.motivo == "categoria inválida"


@pytest.mark.parametrize("cat", ["3", 3.5])
def test_validar_entrada_categoria_no_entera(cat):
    r = validar_entrada(_ev(tipo="triage", categoria=cat))
    assert r.motivo == "categoria inválida"


@pytest.mark.parametrize("cat", [0, 6])
def test_validar_entrada_categoria_fuera_rango(cat):
    r = validar_entrada(_ev(tipo="triage", categoria=cat))
    assert r.motivo == "categoria inválida"


def test_validar_entrada_categoria_ausente():
    r = validar_entrada(_ev(tipo="triage"))
    assert r.motivo == "categoria inválida"


def test_validar_entrada_box_faltante():
    r = validar_entrada(_ev(tipo="inicio_atencion"))
    assert isinstance(r, InsertarRechazo)
    assert r.motivo == "box faltante"


@pytest.mark.parametrize(
    "box",
    [None, "", "   ", "\t\n", 123, True, ["BOX-1"], {"box": "x"}, 4.5],
)
def test_validar_entrada_box_invalidos(box):
    r = validar_entrada(_ev(tipo="inicio_atencion", box=box))
    assert isinstance(r, InsertarRechazo)
    assert r.motivo == "box faltante"


def test_validar_entrada_box_strip():
    r = validar_entrada(_ev(tipo="inicio_atencion", box="  BOX-77  "))
    assert not isinstance(r, InsertarRechazo)
    assert r.box == "BOX-77"


def test_validar_entrada_box_en_otro_tipo_se_descarta():
    r = validar_entrada(_ev(tipo="llegada", box="BOX-1"))
    assert not isinstance(r, InsertarRechazo)
    assert r.box is None


def test_validar_entrada_ok():
    r = validar_entrada(
        _ev(tipo="triage", categoria=3, extra="permitido")
    )
    assert not isinstance(r, InsertarRechazo)
    assert r.event_id == "EV-1"
    assert r.tipo == "triage"
    assert r.categoria == 3
    assert r.fecha_hora == T


# ── motor: rechazos por transicion ───────────────────────────────────────────


def _motivo(resultado):
    assert resultado.codigo == "rechazado"
    assert len(resultado.efectos) == 1
    assert isinstance(resultado.efectos[0], InsertarRechazo)
    return resultado.efectos[0].motivo


def test_ev9001():
    r = procesar(_ev(tipo="alta"), _ctx())
    assert _motivo(r) == "transición inválida: estado=None tipo='alta'"


def test_ev9003():
    r = procesar(
        _ev(tipo="inicio_atencion", box="BOX-1"),
        _ctx(estado_actual="llegada"),
    )
    assert _motivo(r) == (
        "transición inválida: estado='llegada' tipo='inicio_atencion'"
    )


def test_ev9004():
    r = procesar(_ev(tipo="triage", categoria=3), _ctx())
    assert _motivo(r) == "transición inválida: estado=None tipo='triage'"


def test_ev0111_segunda_llegada():
    r = procesar(_ev(tipo="llegada"), _ctx(estado_actual="llegada"))
    assert _motivo(r) == "transición inválida: estado='llegada' tipo='llegada'"


def test_secuencia_completa():
    ctx = _ctx()
    r1 = procesar(_ev(eid="E1"), ctx)
    assert r1.codigo == "aceptado"

    ctx2 = _ctx(estado_actual="llegada")
    r2 = procesar(_ev(eid="E2", tipo="triage", categoria=3), ctx2)
    assert r2.codigo == "aceptado"

    ctx3 = _ctx(estado_actual="triage")
    r3 = procesar(
        _ev(eid="E3", tipo="inicio_atencion", box="BOX-9"), ctx3
    )
    assert r3.codigo == "aceptado"

    ctx4 = _ctx(estado_actual="inicio_atencion")
    r4 = procesar(_ev(eid="E4", tipo="alta"), ctx4)
    assert r4.codigo == "aceptado"


def test_duplicado():
    r = procesar(_ev(), _ctx(event_id_ya_existe=True))
    assert r.codigo == "duplicado"
    assert r.efectos == []


def test_tipo_desconocido():
    r = procesar(_ev(tipo="TRIAGE"), _ctx())
    assert _motivo(r) == "tipo desconocido"


def test_inicio_sin_box():
    r = procesar(
        _ev(tipo="inicio_atencion"), _ctx(estado_actual="triage")
    )
    assert _motivo(r) == "box faltante"


@pytest.mark.parametrize("cat", [0, 6])
def test_categoria_invalida(cat):
    r = procesar(
        _ev(tipo="triage", categoria=cat), _ctx(estado_actual="llegada")
    )
    assert _motivo(r) == "categoria inválida"


def test_alta_sobre_inicio_es_normal():
    r = procesar(_ev(tipo="alta"), _ctx(estado_actual="inicio_atencion"))
    assert r.codigo == "aceptado"


@pytest.mark.parametrize(
    "estado,tipo",
    [
        ("alta", "inicio_atencion"),
        ("hospitalizacion", "inicio_atencion"),
        ("alta", "llegada"),
        ("alta", "triage"),
        ("alta", "alta"),
        ("hospitalizacion", "llegada"),
        ("hospitalizacion", "alta"),
    ],
)
def test_transicion_sobre_terminal(estado, tipo):
    raw = _ev(tipo=tipo)
    if tipo == "inicio_atencion":
        raw["box"] = "BOX-1"
    if tipo == "triage":
        raw["categoria"] = 3
    r = procesar(raw, _ctx(estado_actual=estado))
    esperado = (
        f"transición inválida: estado='{estado}' tipo='{tipo}'"
    )
    assert _motivo(r) == esperado


# ── reconciliacion ───────────────────────────────────────────────────────────


def test_reconciliacion_mismo_box():
    r = procesar(
        _ev(tipo="inicio_atencion", box="BOX-1"),
        _ctx(estado_actual="inicio_atencion", box_actual="BOX-1"),
    )
    assert r.codigo == "reconciliado"
    tipos = [type(e) for e in r.efectos]
    assert InsertarEvento in tipos
    assert InsertarDiscrepancia not in tipos
    assert InsertarCambioEstado not in tipos


def test_reconciliacion_box_distinto():
    r = procesar(
        _ev(tipo="inicio_atencion", box="BOX-2"),
        _ctx(estado_actual="inicio_atencion", box_actual="BOX-1"),
    )
    assert r.codigo == "reconciliado"
    disc = [e for e in r.efectos if isinstance(e, InsertarDiscrepancia)]
    assert len(disc) == 1
    assert disc[0].box_sistema_camas == "BOX-1"
    assert disc[0].box_evento_triage == "BOX-2"


def test_reconciliado_no_audita_ni_satura():
    pac = PacienteEnCola("PAC-9", 4, T - timedelta(minutes=500))
    r = procesar(
        _ev(tipo="inicio_atencion", box="BOX-1"),
        _ctx(
            estado_actual="inicio_atencion",
            box_actual="BOX-1",
            pacientes_en_cola=[pac] * 5,
        ),
    )
    assert r.codigo == "reconciliado"
    assert not any(isinstance(e, InsertarEscalamiento) for e in r.efectos)
    assert not any(isinstance(e, InsertarAlerta) for e in r.efectos)


def test_inicio_externo_cancela_asignacion():
    r = procesar(
        _ev(tipo="inicio_atencion", box="BOX-1"),
        _ctx(estado_actual="triage", asignacion_activa=True),
    )
    assert r.codigo == "aceptado"
    assert any(isinstance(e, CancelarAsignacionBox) for e in r.efectos)


# ── auditoria y saturacion ───────────────────────────────────────────────────


def _pac_cola(pid, cat, minutos_espera, ahora=T):
    return PacienteEnCola(pid, cat, ahora - timedelta(minutes=minutos_espera))


def test_escalamiento_todos_en_cola():
    ahora = T
    cola = [_pac_cola("P1", 4, 300, ahora), _pac_cola("P2", 3, 130, ahora)]
    r = procesar(
        _ev(tipo="llegada", pid="PAC-NUEVO"),
        _ctx(estado_actual=None, pacientes_en_cola=cola),
    )
    esc = [e for e in r.efectos if isinstance(e, InsertarEscalamiento)]
    assert {e.paciente_id for e in esc} == {"P1", "P2"}
    for e in esc:
        assert e.registrado_en == ahora
        assert e.event_id_disparador == "EV-1"


def test_escalamiento_no_repite():
    cola = [_pac_cola("P1", 4, 300)]
    r = procesar(
        _ev(tipo="llegada", pid="PAC-N"),
        _ctx(
            pacientes_en_cola=cola,
            escalados=frozenset({"P1"}),
        ),
    )
    assert not any(isinstance(e, InsertarEscalamiento) for e in r.efectos)


def test_duplicado_no_evalua_saturacion():
    cola = [_pac_cola(f"P{i}", 4, 300) for i in range(5)]
    r = procesar(
        _ev(),
        _ctx(
            pacientes_en_cola=cola,
            event_id_ya_existe=True,
        ),
    )
    assert r.codigo == "duplicado"
    assert r.efectos == []


def test_rechazado_no_evalua_saturacion():
    cola = [_pac_cola(f"P{i}", 4, 300) for i in range(5)]
    r = procesar(_ev(tipo="triage", categoria=9), _ctx(pacientes_en_cola=cola))
    assert r.codigo == "rechazado"
    assert not any(isinstance(e, InsertarAlerta) for e in r.efectos)


def test_saturacion_tras_evento_aceptado():
    # 5 pacientes C4 con espera >240min -> efectiva C3
    cola = [_pac_cola(f"P{i}", 4, 300) for i in range(5)]
    r = procesar(
        _ev(tipo="llegada", pid="PAC-N"),
        _ctx(pacientes_en_cola=cola),
    )
    sats = [
        e for e in r.efectos
        if isinstance(e, InsertarAlerta) and e.tipo == "saturacion_c3"
    ]
    assert len(sats) == 1
    assert sats[0].fecha_hora == T


def test_saturacion_max_uno_por_hora():
    cola = [_pac_cola(f"P{i}", 4, 300) for i in range(5)]
    ultima = T - timedelta(minutes=59)
    r = procesar(
        _ev(tipo="llegada", pid="PAC-N"),
        _ctx(pacientes_en_cola=cola, ultima_alerta_saturacion=ultima),
    )
    assert not any(
        isinstance(e, InsertarAlerta) and e.tipo == "saturacion_c3"
        for e in r.efectos
    )
    # exactamente 60 min -> si emite
    r2 = procesar(
        _ev(tipo="llegada", pid="PAC-N", eid="EV-2"),
        _ctx(
            pacientes_en_cola=cola,
            ultima_alerta_saturacion=T - timedelta(minutes=60),
        ),
    )
    assert any(
        isinstance(e, InsertarAlerta) and e.tipo == "saturacion_c3"
        for e in r2.efectos
    )


def test_tiempo_excedido_alerta_unica():
    cola = [_pac_cola("P1", 3, 61)]
    r = procesar(
        _ev(tipo="llegada", pid="PAC-N"),
        _ctx(pacientes_en_cola=cola),
    )
    te = [
        e for e in r.efectos
        if isinstance(e, InsertarAlerta) and e.tipo == "tiempo_excedido"
    ]
    assert len(te) == 1
    assert te[0].paciente_id == "P1"
    # hora_cruce = hora_triage + 60min (C3 original)
    assert te[0].hora_cruce_determinista == T - timedelta(minutes=1)
