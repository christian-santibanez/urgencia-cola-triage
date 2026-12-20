-- Esquema SQLite — Problema 5 urgencia-cola-triage
-- Append-only salvo asignaciones_box (estado operacional).
-- Fechas: TEXT ISO-8601 naive con segundos.

CREATE TABLE IF NOT EXISTS eventos (
    event_id     TEXT PRIMARY KEY,
    paciente_id  TEXT NOT NULL,
    tipo         TEXT NOT NULL,
    fecha_hora   TEXT NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}',
    recibido_en  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS eventos_rechazados (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id     TEXT,
    paciente_id  TEXT,
    tipo         TEXT NOT NULL,
    fecha_hora   TEXT NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}',
    motivo       TEXT NOT NULL,
    recibido_en  TEXT NOT NULL,
    UNIQUE(event_id, motivo)
);

CREATE TABLE IF NOT EXISTS cambios_estado (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    paciente_id     TEXT    NOT NULL,
    estado_anterior TEXT,
    estado_nuevo    TEXT    NOT NULL,
    categoria       INTEGER,
    event_id        TEXT    NOT NULL REFERENCES eventos(event_id),
    fecha_hora      TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS asignaciones_box (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    paciente_id        TEXT    NOT NULL,
    estado             TEXT    NOT NULL,
    clave_idempotencia TEXT    NOT NULL,
    event_id_inicio    TEXT    NOT NULL,
    intentos           INTEGER NOT NULL DEFAULT 0,
    ultimo_intento_en  TEXT,
    proximo_reintento  TEXT,
    box                TEXT
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_asignaciones_activa
    ON asignaciones_box(paciente_id)
    WHERE estado IN ('intentando', 'pendiente_box');

CREATE TABLE IF NOT EXISTS escalamientos (
    id                     INTEGER PRIMARY KEY AUTOINCREMENT,
    paciente_id            TEXT    NOT NULL UNIQUE,
    categoria_original     INTEGER NOT NULL,
    categoria_nueva        INTEGER NOT NULL,
    umbral_alcanzado_en    TEXT    NOT NULL,
    registrado_en          TEXT    NOT NULL,
    event_id_disparador    TEXT    REFERENCES eventos(event_id)
);

CREATE TABLE IF NOT EXISTS alertas (
    id                       INTEGER PRIMARY KEY AUTOINCREMENT,
    tipo                     TEXT NOT NULL,
    paciente_id              TEXT,
    fecha_hora               TEXT NOT NULL,
    hora_cruce_determinista  TEXT,
    payload_json             TEXT NOT NULL DEFAULT '{}'
);

CREATE UNIQUE INDEX IF NOT EXISTS alertas_tiempo_excedido_unico
    ON alertas(tipo, paciente_id)
    WHERE tipo = 'tiempo_excedido';

CREATE UNIQUE INDEX IF NOT EXISTS alertas_pendiente_box_unico
    ON alertas(tipo, paciente_id)
    WHERE tipo = 'pendiente_box';

CREATE TABLE IF NOT EXISTS discrepancias_box (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    paciente_id       TEXT NOT NULL,
    box_sistema_camas TEXT NOT NULL,
    box_evento_triage TEXT NOT NULL,
    event_id          TEXT NOT NULL REFERENCES eventos(event_id),
    fecha_hora        TEXT NOT NULL
);
