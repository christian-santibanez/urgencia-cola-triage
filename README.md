# urgencia-cola-triage

Servicio de triage de una cola de urgencias: recibe eventos clínicos
(llegada, triage, inicio_atencion, alta, hospitalizacion), mantiene el
estado de cada paciente, calcula la cola de espera ordenada por urgencia,
audita escalamientos y alertas, y asigna box de atención a través de un
sistema de camas externo (simulado en este repositorio).

## Organización del repositorio

```
data/                  ← datos de entrada y objetivos (no se modifican)
db/schema.sql          ← esquema SQLite (7 tablas)
simulador_camas/       ← simulador del sistema de camas (servicio aparte)
src/
  dominio/             ← lógica pura: clock, objetivos, estados, validación,
                         escalamiento, cola, alertas, motor
  infra/repositorio.py ← persistencia SQLite (contexto, efectos, asignaciones)
  conector/camas.py    ← cliente HTTP al sistema de camas + circuit breaker
  api/                 ← FastAPI: routers de eventos, cola, alertas,
                         rechazados, pacientes y box; background.py (T-18)
  cli/reprocesar.py    ← reprocesamiento de archivos de eventos
tests/                 ← suite pytest (dominio, API, conector, box, fondo)
```

## Modelo de estados

### Estados clínicos del paciente

El estado clínico es el `estado_nuevo` del último `cambios_estado`
insertado. Los eventos válidos son `llegada`, `triage`,
`inicio_atencion`, `alta` y `hospitalizacion`; el tipo `triage` exige el
campo `categoria` (1–5) y `inicio_atencion` exige `box` no vacío.

```
   (sin eventos)
        │  llegada            (una sola vez; una 2ª llegada se rechaza)
        ▼
     llegada ──triage──► triage ──inicio_atencion──► inicio_atencion
                                                    │      │
                                          alta ─────┘      └───── hospitalizacion
                                                    (ambos terminales)
```

| Estado actual | Evento | Resultado |
|---|---|---|
| *(ninguno)* | `llegada` | aceptado |
| `llegada` | `triage` | aceptado |
| `triage` | `inicio_atencion` | aceptado (asigna box) |
| `inicio_atencion` | `alta` | aceptado |
| `inicio_atencion` | `hospitalizacion` | aceptado |
| `inicio_atencion` | `inicio_atencion` | **reconciliado** (excepción, ver abajo) |
| cualquier otro par | — | rechazado: `transición inválida: estado=X tipo=Y` (`estado=None` si el paciente no tiene eventos) |

Detalles del orden de evaluación (`dominio/motor.py`):

1. **Duplicado**: si el `event_id` ya está en `eventos` → `duplicado`,
   sin efectos.
2. **Reconciliación**: `inicio_atencion` sobre un paciente ya en
   `inicio_atencion` nunca se rechaza. Si el `box` difiere del registrado
   se inserta una fila en `discrepancias_box`; si hay una asignación de
   box activa se cancela. No genera cambio de estado ni evento de sistema.
3. **Validación de campos**: tipo desconocido, `categoria` ausente o
   fuera de rango, `box` faltante o no texto → rechazado con el motivo
   correspondiente.
4. **Transición**: la tabla `_TRANSICIONES` de `dominio/estados.py`
   decide; lo demás se rechaza con el motivo exacto de arriba.

Los rechazados quedan en `eventos_rechazados` y **se reevalúan** si se
reenvían (pueden pasar a aceptados o reconciliados cuando el estado del
paciente cambió). `alta` y `hospitalizacion` son terminales: no admiten
ningún evento posterior.

### Subestados de la asignación de box

`asignaciones_box` es la única tabla mutable del esquema y guarda el
subestado **operativo** de la asignación de box, independiente del estado
clínico. Mientras la fila está en `intentando` o `pendiente_box`, el
paciente sigue clínicamente en `triage` y permanece en la cola (visible
con `box_estado` en `GET /cola`).

| Subestado | Quién lo establece | Transiciones |
|---|---|---|
| `intentando` | `POST /box/siguiente` (INSERT), `POST /box/reintentar` y el segundo plano (UPDATE condicional desde `pendiente_box`) | → `asignado` (éxito del conector), → `pendiente_box` (fallos agotados), → fila borrada (`circuit_open` con 0 intentos en `/box/siguiente`) o restaurada a `pendiente_box` con `proximo_reintento = abierto_hasta` (mismo caso en `/box/reintentar` y en el fondo), → `cancelado` (evento externo que saca al paciente) |
| `pendiente_box` | resultado fallido del conector (en cualquiera de los tres caminos) | → `intentando` (reintento manual o ciclo del fondo vencido), → `asignado` / `pendiente_box` (resultado del reintento), → `cancelado` (evento externo); con `proximo_reintento = NULL` solo sale por reintento manual |
| `asignado` | paso 11/12 exitoso del flujo box | terminal |
| `cancelado` | evento `inicio_atencion`/`alta`/`hospitalizacion` externo sobre paciente con asignación activa, o reconciliación | terminal |

El exito del conector y la verificación de carrera (pasos 11/12) ocurren
en un `BEGIN IMMEDIATE` propio: si el paciente ya salió de `triage` por un
evento externo, la respuesta es `reconciliado` (con posible
discrepancia de box) y la fila queda como la dejó el evento.

### Lo que NO es un estado almacenado

- **`categoria_efectiva`**: función pura de `(categoria, hora_triage,
  ahora)` — una categoría por encima de la original si la espera supera
  `2 × objetivo`, una sola vez. Se recalcula en cada consulta de cola y
  no se persiste.
- **La posición en la cola**: `calcular_cola` ordena por
  `categoria_efectiva`, espera descendente y `paciente_id` en cada
  llamada; no hay tabla de cola.

Los **escalamientos** sí se auditan: una fila por paciente en la tabla
`escalamientos` (categoría original → nueva, umbral, evento disparador),
escrita una sola vez al procesar un evento aceptado no reconciliado o al
llamar a `/box/*`. El **historial** del paciente queda en
`cambios_estado` (append-only: cada transición válida inserta una fila
con estado anterior/nuevo, categoría, evento y fecha).

## Puesta en marcha

Requiere Python >= 3.12.

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
```

Tests:

```bash
.venv/bin/python -m pytest
# 178 passed
```

### Demo rápida (2 minutos)

Recarga el archivo de eventos de ejemplo hasta el corte de las 12:00,
levanta el simulador en modo rápido y la API con el reloj fijo en ese
mismo instante:

```bash
# 1) reprocesar data/eventos.jsonl en una base temporal
.venv/bin/python -m src.cli.reprocesar data/eventos.jsonl \
    --corte "2026-12-16T12:00:00" --db /tmp/demo.db

# 2) simulador de camas (semilla 42, latencia /10)
.venv/bin/python -m simulador_camas.app --port 8001 --fast --seed 42 &

# 3) API sobre la misma base, con el reloj fijo en el corte
URGENCIA_DB=/tmp/demo.db CAMAS_BASE_URL=http://127.0.0.1:8001 \
URGENCIA_CLOCK_FIXED=2026-12-16T12:00:00 \
.venv/bin/python -m uvicorn src.api.main:app --port 8000 &
```

Con la API arriba:

```bash
curl "localhost:8000/cola?ahora=2026-12-16T12:00:00"   # cola del reproceso
curl "localhost:8000/alertas?tipo=saturacion_c3"      # alertas de saturación
curl localhost:8000/rechazados                        # eventos rechazados
curl -X POST localhost:8000/box/siguiente             # asigna box (jefe de turno)
```

> **Nota:** `URGENCIA_CLOCK_FIXED` fija el instante de arranque del reloj
> (que sigue avanzando en tiempo real desde ahí). Sin él, la cola se
> calcula con la hora actual del sistema: los pacientes del archivo
> (todos del 2026-12-16) aparecerían con esperas de días y todos
> escalados. Con el reloj fijo en el corte, `/cola` muestra exactamente
> el estado del reproceso.

### Simulador de camas

```bash
# con latencia y fallos reales (0-6 s, 1 de cada 5 falla, semilla 42)
.venv/bin/python -m simulador_camas.app --port 8001 --seed 42

# modo rápido para desarrollo (latencia /10)
.venv/bin/python -m simulador_camas.app --port 8001 --fast
```

Endpoints del simulador: `POST /asignar`, `GET /estado` y, solo en modo
test (`SIMULADOR_TEST_MODE=1`), `POST /_control` y
`GET /_control/asignaciones`.

### API

```bash
URGENCIA_DB=/tmp/urgencia.db \
CAMAS_BASE_URL=http://127.0.0.1:8001 \
.venv/bin/python -m uvicorn src.api.main:app --port 8000
```

### CLI de reprocesamiento

```bash
.venv/bin/python -m src.cli.reprocesar data/eventos.jsonl \
    --corte "2026-12-16T12:00:00" --db /tmp/repro.db
```

Procesa las filas con `fecha_hora <= corte` (inclusive) y reporta
conteos, la cola final y las alertas. Sin `--corte` usa la `fecha_hora`
del último evento del archivo.

### Variables de entorno

| Variable | Default | Efecto |
|---|---|---|
| `URGENCIA_DB` | `db/urgencia.db` | Ruta de la base SQLite. |
| `URGENCIA_CLOCK_FIXED` | — | Fija el reloj a un `datetime` naive ISO (replays deterministas). |
| `URGENCIA_TZ=UTC` | hora local naive | El reloj devuelve UTC naive en vez de hora local naive. |
| `CAMAS_BASE_URL` | `http://127.0.0.1:8001` | URL base del sistema de camas. |
| `CAMAS_TIMEOUT` | `3.0` | Timeout por intento HTTP del conector (segundos). |
| `CAMAS_CB_THRESHOLD` | `5` | Fallos HTTP consecutivos para abrir el circuit breaker. |
| `CAMAS_CB_WAIT_SECS` | `60` | Espera antes de dejar pasar un probe tras abrir el circuito. |
| `URGENCIA_BG_ACTIVO` | `1` | `0` desactiva el segundo plano de reintentos. |
| `URGENCIA_BG_INTERVALO_SECS` | `5` | Intervalo del ciclo de reintentos en segundo plano. |
| `SIMULADOR_TEST_MODE` | — | `1` desactiva el azar del simulador y expone `/_control`. |

### Ejemplos de uso de la API

Ingreso de eventos (objeto o lista):

```bash
curl -X POST localhost:8000/eventos -H 'Content-Type: application/json' -d '{
  "event_id": "EV-1", "paciente_id": "PAC-1", "tipo": "llegada",
  "fecha_hora": "2026-12-16T08:00:00"
}'
# {"aceptados":1,"duplicados":0,"rechazados":[],"reconciliados":0,"resultados":[...]}
```

Cola actual (opcional `?ahora=`):

```bash
curl "localhost:8000/cola?ahora=2026-12-16T12:00:00"
# [{"paciente_id":"PAC-1","categoria_efectiva":3,"escalada":false,...,"box_estado":null}]
```

Asignación de box (jefe de turno) y reintento manual:

```bash
curl -X POST localhost:8000/box/siguiente
# {"paciente_id":"PAC-1","box":"BOX-1","estado":"inicio_atencion"}
# o {"paciente_id":"PAC-1","box":null,"estado":"pendiente_box"}
# o HTTP 503 {"estado":"circuit_open"} con cabecera Retry-After

curl -X POST localhost:8000/box/reintentar/PAC-1
```

Lecturas:

```bash
curl "localhost:8000/alertas?tipo=saturacion_c3&desde=2026-12-16T00:00:00&hasta=2026-12-16T23:59:59"
curl localhost:8000/rechazados
curl localhost:8000/pacientes/PAC-1
```

## Decisiones técnicas

- **La cola es una vista calculada, no una tabla.** `calcular_cola` ordena
  por `categoria_efectiva ASC`, espera `DESC`, `paciente_id ASC` en cada
  consulta; `categoria_efectiva` es función pura de
  `(categoria, hora_triage, ahora)`, así el orden es siempre exacto sin
  materializar nada.
- **Reloj inyectable.** Todo el sistema depende de la interfaz `Clock`;
  `UTCClock` (hora local naive, o UTC con `URGENCIA_TZ=UTC`),
  `FixedClock`, `AdvancableClock` y `ShiftedClock` (para
  `URGENCIA_CLOCK_FIXED`) permiten tests deterministas y replay del
  archivo de eventos. `datetime.now()` solo se llama dentro de
  `clock.py`.
- **Dominio puro con efectos.** `procesar(raw, contexto)` devuelve una
  lista de efectos (`InsertarEvento`, `InsertarCambioEstado`,
  `InsertarEscalamiento`, `InsertarAlerta`, `InsertarRechazo`,
  `InsertarDiscrepancia`, `CancelarAsignacionBox`) sin tocar la base; el
  repositorio los aplica dentro de `BEGIN IMMEDIATE`. Esto permite el
  test diferencial dominio-vs-SQLite y el `RepoFalso` de tests.
- **Idempotencia solo para aceptados.** `eventos.event_id` es UNIQUE;
  los rechazados viven en `eventos_rechazados` con
  `UNIQUE(event_id, motivo)` y **se reevalúan** al reenviarse (R1-09). En
  el reproceso del archivo real esto hace que un rechazo antiguo pueda
  convertirse en `reconciliado` o cambiar de motivo porque se evalúa
  contra el estado final del paciente, no contra el del momento del
  archivo; el estado clínico final no cambia.
- **Reconciliación.** Un `inicio_atencion` sobre un paciente ya en
  `inicio_atencion` nunca es error: mismo box → solo inserta el evento;
  box distinto → además registra `discrepancias_box`. Es la única
  excepción a la máquina de estados (REC-1).
- **Clave de idempotencia y timeouts.** El conector usa siempre la clave
  `box:{paciente_id}`; el simulador registra la asignación antes de
  dormir, de modo que un timeout del cliente no pierde el box: el
  reintento con la misma clave devuelve el mismo box sin nueva latencia.
- **`pendiente_box` es un subestado de la asignación, no del paciente.**
  El estado clínico sigue en `triage` y el paciente permanece en la
  cola. Equivalencia de nombres: el "pendiente de box" del enunciado se
  expone como `pendiente_box` — en `box_estado` de `GET /cola`, en el
  campo `estado` de las respuestas de `/box/*` y como tipo de alerta.
- **Circuit breaker con probe único.** Tras `CAMAS_CB_THRESHOLD` fallos
  HTTP el circuito abre por `CAMAS_CB_WAIT_SECS`; vencida la espera solo
  un probe llega al simulador (los demás reciben `circuit_open`), y el
  probe exitoso cierra. El breaker usa el `Clock` inyectable, nunca
  `time.time()`.
- **Segundo plano.** Una tarea asyncio del lifespan reintenta las filas
  `pendiente_box` vencidas, de a una, con el mismo reclamo condicional y
  la misma verificación de carrera que el reintento manual; respeta el
  circuit breaker posponiendo a `abierto_hasta` y espacia 30/60/120 s
  según `intentos` (R6-03).
- **SQLite síncrono con `BEGIN IMMEDIATE` y WAL.** `isolation_level=None`
  y transacciones manuales: leer el contexto dentro de la transacción,
  aplicar `InsertarEvento` primero por las FK y `COMMIT`; `ROLLBACK` ante
  cualquier error. WAL + `busy_timeout` permiten los tests de
  concurrencia (20 hilos, mismo `event_id`) sin "database is locked".

## ¿Qué pasa si el sistema de camas queda caído dos horas en un turno de noche?

El conector acumula fallos HTTP; al llegar a `CAMAS_CB_THRESHOLD` (5 por
defecto) el circuit breaker abre y `/box/siguiente` responde **503 con
`Retry-After` en menos de un segundo y sin llamar al simulador**. Pasados
`CAMAS_CB_WAIT_SECS` (60 s) deja pasar **un solo probe**; si falla,
reabre. Mientras tanto:

- Los pacientes que ya estaban en `pendiente_box` **siguen en la cola** y
  `GET /cola` y `POST /eventos` funcionan con normalidad.
- El segundo plano pospone los reintentos a `abierto_hasta` sin generar
  tráfico al sistema caído.
- Un `POST /eventos` con `inicio_atencion` sobre un paciente en
  `pendiente_box` es una **transición normal** (`triage` →
  `inicio_atencion`): el paciente queda atendido y su asignación
  pendiente se cancela, **sin** registrar discrepancia (la discrepancia
  solo existe en reconciliación —paciente ya en `inicio_atencion` con
  otro box— o en la carrera del paso 11). Verificado en
  `tests/test_box.py::test_bypass_pendiente_box_sin_discrepancia` y en
  `test_camas_caidas_2_horas`.
- Cuando el sistema se recupera, el probe cierra el circuito y el segundo
  plano retoma los reintentos: las filas con `proximo_reintento` vencido
  o pospuesto a `abierto_hasta` vuelven a intentarse solas. Las filas
  que agotaron el espaciado (`proximo_reintento = NULL`, tras 3 ciclos
  fallidos extra) **no** las toca el fondo: quedan solo para el
  reintento manual `POST /box/reintentar/{paciente_id}`.

Todo esto está verificado de punta a punta en
`tests/test_box.py::test_camas_caidas_2_horas` (4 pacientes, `fail_next_n`
alto, reloj avanzado 2 h con `AdvancableClock`) y en los tests del
circuit breaker de `tests/test_conector.py`.

## Matriz de trazabilidad

| Regla | Implementación | Tests |
|---|---|---|
| R1-01 duplicado | `dominio/motor.py`, `infra/repositorio.py` | `test_motor.py::test_duplicado`, `test_aceptacion.py::test_dia_completo_conteos`, `test_concurrencia.py::test_20_hilos_mismo_event_id` |
| R1-02 transición inválida | `dominio/estados.py`, `dominio/motor.py` | `test_motor.py::test_transicion_invalida_llegada_terminal`, `test_aceptacion.py::test_dia_completo_rechazos_motivos_exactos` |
| R1-03 secuencia válida | `dominio/motor.py` | `test_motor.py::test_secuencia_completa` |
| R1-04 segunda llegada | `dominio/motor.py` | `test_motor.py::test_ev0111_segunda_llegada` |
| R1-05 tipo desconocido | `dominio/validacion.py` | `test_motor.py::test_tipo_desconocido`, `test_validar_entrada_tipo_desconocido` |
| R1-06 inicio sin box | `dominio/validacion.py` | `test_motor.py::test_inicio_sin_box`, `test_validar_entrada_box_faltante`, `test_validar_entrada_box_invalidos`, `test_validar_entrada_box_strip` |
| R1-07 alta/hosp. sobre inicio | `dominio/estados.py` | `test_motor.py::test_alta_sobre_inicio_es_normal`, `test_transicion_valida_alta_sobre_inicio` |
| R1-08 sobre terminales | `dominio/estados.py` | `test_motor.py::test_transicion_sobre_terminal` (8 casos) |
| R1-09 rechazado reevaluado | `infra/repositorio.py`, `dominio/motor.py` | `test_aceptacion.py::test_evento_rechazado_reevaluado`, `test_persistencia.py::test_reprocesar_dos_veces_mismo_estado` |
| R1-10..R1-13 validaciones | `dominio/validacion.py` | `test_validar_entrada_categoria_*`, `test_validar_entrada_campo_*`, `test_validar_entrada_fecha_hora_*` |
| R2-01/02 objetivos | `dominio/objetivos.py` | `test_objetivos.py::test_objetivos_valores_correctos`, `test_cargar_objetivos_ruta_temporal` |
| R3-01..03 orden de cola | `dominio/cola.py` | `test_cola.py::test_orden_por_categoria`, `test_desempate_por_espera`, `test_desempate_paciente_id` |
| R4-01..05 escalamiento | `dominio/escalamiento.py` | `test_escalamiento.py` (umbral estricto, una categoría, C1/C2, motivo con ceil) |
| R4-06 auditoría en eventos | `dominio/motor.py` | `test_motor.py::test_escalamiento_todos_en_cola`, `test_escalamiento_no_repite` |
| R4-07 auditoría en /box | `api/routers/box.py` | `test_box.py::test_escalamiento_antes_de_asignar` |
| R4-08 sin eventos | `dominio/escalamiento.py`, `dominio/cola.py` | `test_cola.py::test_r4_08_pac104_a_las_1105_sin_eventos` |
| R5-01..08 conector y CB | `conector/camas.py` | `test_conector.py` (éxito, fallos, timeout, CB, probe único) |
| R5-09 exclusión | `infra/repositorio.py`, `api/routers/box.py` | `test_box.py::test_excluye_pendiente_box`, `test_dos_siguientes_simultaneos` |
| R6-01 pendiente_box | `api/routers/box.py`, `infra/repositorio.py` | `test_box.py::test_ca6_pendiente_box`, `test_conector.py::test_fail3_pendiente` |
| R6-02 reintento manual | `api/routers/box.py` | `test_box.py::test_ca6_pendiente_box`, `test_reintentar_409_simultaneos`, `test_reintento_fallido_no_duplica_alerta`, `test_asignado_limpia_proximo_reintento` |
| R6-03 segundo plano | `api/background.py` | `test_background.py` (espaciado, CB, cancelación, carrera, bucle) |
| R7-01..04 saturación | `dominio/alertas.py`, `dominio/motor.py` | `test_alertas.py`, `test_motor.py::test_saturacion_*`, `test_aceptacion.py::test_11_alertas_saturacion` |
| Modelo de estados | `dominio/estados.py`, `dominio/motor.py`, `api/routers/box.py`, `api/background.py`, `infra/repositorio.py` | `test_motor.py::test_transicion_*`, `test_secuencia_completa`, `test_ev0111_segunda_llegada`, `test_reconciliacion_*`, `test_inicio_externo_cancela_asignacion`, `test_manual_cancela_asignacion`, `test_cancelado_limpia_proximo_reintento`, `test_rec05_*`, `test_bypass_pendiente_box_sin_discrepancia`, `test_background.py` |
| REC-01/02/04 reconciliación y bypass | `dominio/motor.py`, `infra/repositorio.py` | `test_motor.py::test_reconciliacion_*`, `test_inicio_externo_cancela_asignacion`, `test_aceptacion.py::test_reconciliacion_no_cuenta_como_aceptado_ni_duplica`, `test_box.py::test_bypass_pendiente_box_sin_discrepancia`, `test_box.py::test_cancelado_limpia_proximo_reintento` |
| REC-03 dos discrepancias | `dominio/motor.py`, `infra/repositorio.py` | `test_persistencia.py::test_b1_b2_b2_dos_discrepancias` |
| REC-05 carrera paso 11 | `api/routers/box.py` | `test_box.py::test_rec05_box_distinto_genera_discrepancia`, `test_rec05_en_fallo_no_genera_discrepancia`, `test_rec05_mismo_box_sin_discrepancia` |
| R-API-1 historial | `api/routers/pacientes.py` | `test_api.py::test_paciente_historial_y_404` |
| CA1 | `dominio/cola.py` | `test_cola.py::test_ca1_orden_pac101_104`, `test_aceptacion.py::test_ca1_orden_pac101_104_a_1105`, `test_api.py::test_ca1_y_ca2_api` |
| CA2 | `dominio/escalamiento.py` | `test_cola.py::test_ca2_motivo_pac104`, `test_aceptacion.py::test_ca2_motivo_pac104` |
| CA3 | `infra/repositorio.py` | `test_aceptacion.py::test_ca3_idempotencia`, `test_api.py::test_ca3_idempotencia_api`, `test_persistencia.py::test_reprocesar_dos_veces_mismo_estado` |
| CA4 | `dominio/motor.py`, `api/routers/eventos.py` | `test_aceptacion.py::test_ca4_alta_antes_de_triage_rechazada`, `test_api.py::test_ca4_rechazo_api` |
| CA5 | `conector/camas.py`, `api/routers/box.py` | `test_box.py::test_ca5_exito_tras_2_fallos`, `test_conector.py::test_fail2_exito3` |
| CA6 | `api/routers/box.py` | `test_box.py::test_ca6_pendiente_box` |
| DC-1 | `infra/repositorio.py`, `api/routers/cola.py` | `test_aceptacion.py::test_dia_completo_cola_12h`, `test_api.py::test_dc1_cola_api`, `test_diferencial.py::test_cola_sqlite_vs_falso_y_ejemplos` |
| DC-2 | `api/routers/eventos.py`, `cli/reprocesar.py` | `test_aceptacion.py::test_dia_completo_conteos`, `test_api.py::test_dc2_conteos_api`, `test_persistencia.py::test_cli_salida_corte_12` |
| DC-3 | `dominio/alertas.py` | `test_aceptacion.py::test_11_alertas_saturacion`, `test_api.py::test_alertas_api_dia_completo` |
| DC-4 | `dominio/motor.py`, `infra/repositorio.py` | `test_aceptacion.py::test_24_escalamientos_dia_completo` |

## Límites conocidos

- No hay segundas visitas del mismo `paciente_id`: el modelo asume un
  episodio por paciente.
- `box` es informativo: el mismo box puede aparecer en pacientes
  distintos sin alta intermedia (los datos reales tienen ~33 casos).
- El escalamiento sube una sola categoría por evento, con umbral
  estricto en segundos.
- El circuit breaker y el flag de probe son estado **en memoria**: un
  restart los pierde, y el diseño asume **un solo worker** de uvicorn
  (el servicio no es multiworker: el lock de asignación y el segundo
  plano viven en el proceso).
- Los endpoints **no tienen autenticación ni autorización**:
  `POST /box/*` se asume reservado al jefe de turno y el control de
  acceso queda fuera del alcance del servicio.
- Una fila `asignaciones_box` en `intentando` queda huérfana si el
  proceso muere entre el INSERT y la resolución (la tabla de riesgos del
  diseño lo contempla: intervención manual sobre la DB).
- Las alertas de `tiempo_excedido` y los escalamientos se auditan solo
  tras eventos aceptados no reconciliados o llamadas a `/box/*`; la cola
  siempre se calcula exacta en cada consulta.
- El segundo plano atiende pendientes por orden de inserción
  (`ORDER BY id`), no por urgencia clínica.
- `fecha_hora` no se valida como monótona por paciente: el orden lo
  decide el último `cambios_estado` insertado.
- Con tiempo real y el simulador sin `--fast`, la latencia de 0-6 s hace
  que muchos intentos expiren el timeout de 3 s; el reintento con la
  misma clave responde al instante porque el box ya quedó registrado.
- Las fechas se guardan como texto ISO naive en hora **local** del
  sistema; mezclar `fecha_hora` en UTC con el reloj local desplaza los
  eventos (no hay conversión de zonas).

## Decisiones no especificadas (consolidadas)

- `URGENCIA_DB` para la ruta de la base; `deps.get_clock()` cachea un
  único clock por proceso.
- En reconciliación se ejecuta `validar_entrada` antes de aceptar.
- `box` válido = string no vacío tras `strip()`.
- `estado_actual` = último `cambios_estado` por orden de inserción.
- `InsertarRechazo` con ids no-string se persiste con columnas NULL.
- `aplicar_efectos` aplica todos los `InsertarEvento` primero (FK) y
  luego el resto en orden.
- `INSERT OR IGNORE` en `escalamientos`, `alertas` y `eventos_rechazados`.
- `GET /cola` sin `ahora` usa `clock.now()` truncado a segundos;
  `ahora`/`desde`/`hasta` con zona horaria → 422.
- Ítems no-dict dentro de una lista se tratan como `{}` → rechazo.
- `GET /pacientes/{id}` devuelve historial de cambios, eventos y
  asignación vigente.
- `sqlite3.connect(..., check_same_thread=False)`: FastAPI crea la
  conexión del request en un hilo y la usa en otro; cada request tiene
  la suya y la exclusión la dan `BEGIN IMMEDIATE` + `asyncio.Lock`.
- `circuit_open` con `intentos_realizados == 0` en `/box/siguiente`
  borra la fila `intentando` (el paciente sigue elegible); en
  `/box/reintentar` y en el fondo la restaura a `pendiente_box` con
  `proximo_reintento = abierto_hasta`, sin alerta ni intentos.
- `circuit_open` con `intentos_realizados > 0` se trata como fallo
  normal: `pendiente_box`, intentos sumados, `proximo_reintento =
  abierto_hasta`, alerta deduplicada y 503 con `Retry-After`.
- Excepción inesperada del conector = intento fallido (`intentos +1`)
  y respuesta 502 con el cuerpo `AsignacionResponse`.
- `_proximo_tras_cb`: `abierto_hasta` si es futuro; si el probe está en
  curso y ya venció, `now + CAMAS_CB_WAIT_SECS`.
- Con CB abierto, el fondo pospone solo las filas **vencidas** a
  `abierto_hasta` (las futuras conservan su horario).
- El reintento manual y cada ciclo del fondo hacen **1 intento**
  (design.md §5 para manual; T-18 para el fondo).
- `fila_asignacion_activa` = `intentando`/`pendiente_box`;
  `marcar_asignado` y la cancelación de una asignación dejan
  `proximo_reintento = NULL`;
  `paciente_en_triage` = último `cambios_estado` por `id DESC`;
  `box_externo_inicio` lee el `box` del `payload_json` del evento.
- `GET /estado` del simulador devuelve `{"asignaciones": {clave: {...}}}`;
  `/_control` solo existe en test mode y sus parámetros son absolutos.
- En el simulador, un fallo NO registra la asignación; el éxito
  registra antes de dormir.

## Uso de IA

Usé tres asistentes de IA con roles distintos. Todo lo que se entrega fue
revisado y ejecutado antes de aceptarse; el código no se tomó tal como salió.

**Herramientas y para qué se usó cada una**
- Kiro IDE: reconocimiento inicial de los datos (un script de perfilado,
  Fase 0) y redacción de la especificación de la Fase 1 (requisitos,
  diseño y lista de tareas).
- Claude (Anthropic): revisión crítica de la especificación, análisis de
  casos de borde, redacción de las instrucciones de cada lote de
  implementación y revisión de cada entrega (lectura del código y de los
  reportes de pruebas).
- Devin: implementación del código, las pruebas y el README, por lotes, a
  partir de instrucciones concretas. Ejecutó las pruebas y reportó los
  resultados.

**Qué decidí yo**
- La elección del problema, el alcance y el recorte del plan (qué entra y
  qué queda como límite documentado).
- Las decisiones de diseño que se listan en este documento (reloj
  inyectable, cola como vista calculada, idempotencia solo de eventos
  aceptados, reconciliación, circuit breaker).
- Aceptar o devolver cada lote según los resultados de las pruebas y la
  revisión del código.

**Cómo verifiqué lo que produjo la IA**
- Los criterios de aceptación y el día completo se comprueban contra
  los valores de data/ejemplos_aceptacion.json con pruebas que llaman al
  código real, no a un script aparte.
- El script de perfilado de la Fase 0 (no incluido en este repositorio)
  funcionó como implementación independiente para contrastar la cola, los
  rechazos y las alertas antes de escribir la aplicación.
- Cada lote pasó la suite completa varias veces seguidas para detectar
  pruebas inestables, y el flujo del README se probó desde un clon limpio.

**Errores de la IA que la revisión encontró y se corrigieron**
- La validación aceptaba como box valores que no eran texto (números,
  booleanos).
- Una asignación podía quedar atascada en "intentando" si el circuito
  se abría justo antes de llamar al sistema de camas.
- El probe del circuit breaker no era único bajo concurrencia, y otra
  petición podía liberar su bandera.
- El bucle de reintentos en segundo plano moría en silencio ante una
  excepción.
- El README afirmaba que el bypass manual registraba una discrepancia
  de box, lo cual no ocurre.

**Límites**
Los datos usados son ficticios. No hay pruebas con un sistema de camas
real: el simulador es propio. Los límites del diseño están en la sección
"Límites conocidos".
