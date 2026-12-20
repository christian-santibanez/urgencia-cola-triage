"""Motor de procesamiento de eventos. Funcion pura: devuelve efectos."""
from __future__ import annotations

from .alertas import evaluar_saturacion, evaluar_tiempo_excedido
from .cola import calcular_cola
from .estados import (
    CancelarAsignacionBox,
    Contexto,
    InsertarAlerta,
    InsertarCambioEstado,
    InsertarDiscrepancia,
    InsertarEscalamiento,
    InsertarEvento,
    InsertarRechazo,
    PacienteEnCola,
    ResultadoProcesamiento,
    motivo_transicion_invalida,
    transicion_valida,
)
from .escalamiento import categoria_efectiva, umbral_alcanzado_en
from .validacion import validar_entrada

_TIPOS_SALIDA_COLA = frozenset({"inicio_atencion", "alta", "hospitalizacion"})


def _rechazado(efecto: InsertarRechazo) -> ResultadoProcesamiento:
    return ResultadoProcesamiento(codigo="rechazado", efectos=[efecto])


def procesar(raw: dict, contexto: Contexto) -> ResultadoProcesamiento:
    event_id_raw = raw.get("event_id")

    # 1. Duplicado: solo event_id ya presente en 'eventos' (aceptados).
    if isinstance(event_id_raw, str) and contexto.event_id_ya_existe:
        return ResultadoProcesamiento(codigo="duplicado", efectos=[])

    # 2. Reconciliacion: solo inicio_atencion sobre estado inicio_atencion.
    if raw.get("tipo") == "inicio_atencion" and (
        contexto.estado_actual == "inicio_atencion"
    ):
        return _procesar_reconciliado(raw, contexto)

    # 3. Validacion de campos/tipo/categoria/box.
    validado = validar_entrada(raw)
    if isinstance(validado, InsertarRechazo):
        return _rechazado(validado)
    evento = validado

    # 4. Transicion de la maquina de estados.
    if not transicion_valida(contexto.estado_actual, evento.tipo):
        return _rechazado(
            InsertarRechazo(
                motivo=motivo_transicion_invalida(
                    contexto.estado_actual, evento.tipo
                ),
                event_id=evento.event_id,
                paciente_id=evento.paciente_id,
                tipo=evento.tipo,
                fecha_hora=raw.get("fecha_hora")
                if isinstance(raw.get("fecha_hora"), str)
                else None,
                payload=dict(raw),
            )
        )

    ahora = evento.fecha_hora
    efectos: list = []

    # 5. Auditoria de escalamientos y tiempo_excedido para toda la cola
    #    actual (incluido el paciente que este evento podria sacar).
    for pac in contexto.pacientes_en_cola:
        esc = _efecto_escalamiento(pac, ahora, contexto, evento.event_id)
        if esc is not None:
            efectos.append(esc)
        alerta_tiempo = evaluar_tiempo_excedido(
            pac,
            ahora,
            ya_tiene_alerta=pac.paciente_id
            in contexto.alertas_tiempo_excedido,
        )
        if alerta_tiempo is not None:
            efectos.append(alerta_tiempo)

    # 6. Cancelar asignacion de box activa si el evento saca al paciente.
    if (
        evento.tipo in _TIPOS_SALIDA_COLA
        and contexto.asignacion_activa
    ):
        efectos.append(CancelarAsignacionBox(paciente_id=evento.paciente_id))

    # 7. Evento y cambio de estado.
    efectos.append(
        InsertarEvento(
            event_id=evento.event_id,
            paciente_id=evento.paciente_id,
            tipo=evento.tipo,
            fecha_hora=evento.fecha_hora,
            payload=dict(raw),
        )
    )
    efectos.append(
        InsertarCambioEstado(
            paciente_id=evento.paciente_id,
            estado_anterior=contexto.estado_actual,
            estado_nuevo=evento.tipo,
            categoria=evento.categoria if evento.tipo == "triage" else None,
            event_id=evento.event_id,
            fecha_hora=evento.fecha_hora,
        )
    )

    # 8. Saturacion C3 evaluada sobre la cola POST-evento.
    cola_post = _cola_tras_evento(contexto.pacientes_en_cola, evento)
    entradas_post = calcular_cola(cola_post, ahora)
    alerta_saturacion = evaluar_saturacion(
        entradas_post, ahora, contexto.ultima_alerta_saturacion
    )
    if alerta_saturacion is not None:
        efectos.append(alerta_saturacion)

    return ResultadoProcesamiento(codigo="aceptado", efectos=efectos)


def _procesar_reconciliado(
    raw: dict, contexto: Contexto
) -> ResultadoProcesamiento:
    validado = validar_entrada(raw)
    if isinstance(validado, InsertarRechazo):
        return _rechazado(validado)
    evento = validado

    efectos: list = [
        InsertarEvento(
            event_id=evento.event_id,
            paciente_id=evento.paciente_id,
            tipo=evento.tipo,
            fecha_hora=evento.fecha_hora,
            payload=dict(raw),
        )
    ]
    if evento.box != contexto.box_actual:
        efectos.append(
            InsertarDiscrepancia(
                paciente_id=evento.paciente_id,
                box_sistema_camas=contexto.box_actual or "",
                box_evento_triage=evento.box or "",
                event_id=evento.event_id,
                fecha_hora=evento.fecha_hora,
            )
        )
    if contexto.asignacion_activa:
        efectos.append(CancelarAsignacionBox(paciente_id=evento.paciente_id))
    return ResultadoProcesamiento(codigo="reconciliado", efectos=efectos)


def _efecto_escalamiento(pac, ahora, contexto, event_id):
    cat_ef, escalada, _motivo = categoria_efectiva(
        pac.categoria, pac.hora_triage, ahora
    )
    if not escalada or pac.paciente_id in contexto.escalados:
        return None
    return InsertarEscalamiento(
        paciente_id=pac.paciente_id,
        categoria_original=pac.categoria,
        categoria_nueva=cat_ef,
        umbral_alcanzado_en=umbral_alcanzado_en(pac.categoria, pac.hora_triage),
        registrado_en=ahora,
        event_id_disparador=event_id,
    )


def _cola_tras_evento(
    pacientes_en_cola: list[PacienteEnCola], evento
) -> list[PacienteEnCola]:
    post = [p for p in pacientes_en_cola if p.paciente_id != evento.paciente_id]
    if evento.tipo == "triage":
        post.append(
            PacienteEnCola(
                paciente_id=evento.paciente_id,
                categoria=evento.categoria,
                hora_triage=evento.fecha_hora,
            )
        )
    return post
