"""CLI de reprocesamiento: python -m src.cli.reprocesar archivo [--corte] [--db]."""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

from src.dominio.clock import AdvancableClock
from src.dominio.cola import calcular_cola
from src.infra import repositorio


def _cargar_eventos(ruta: Path) -> list[dict]:
    eventos = []
    with open(ruta, encoding="utf-8") as f:
        for linea in f:
            if linea.strip():
                eventos.append(json.loads(linea))
    return eventos


def _fecha_hora(raw: dict) -> datetime | None:
    fh = raw.get("fecha_hora")
    if not isinstance(fh, str):
        return None
    try:
        return datetime.fromisoformat(fh)
    except ValueError:
        return None


def procesar_archivo(
    path: str | Path, corte: datetime | None, db: str | Path
) -> dict:
    """Procesa el archivo sobre la base indicada. Devuelve el resumen."""
    ruta = Path(path)
    eventos = _cargar_eventos(ruta)

    if corte is None:
        fechas = [f for f in (_fecha_hora(e) for e in eventos) if f is not None]
        corte = max(fechas) if fechas else datetime.min

    clock = AdvancableClock(corte)
    conn = repositorio.conectar(db)
    try:
        conteos = {"aceptados": 0, "duplicados": 0, "rechazados": 0, "reconciliados": 0}
        for raw in eventos:
            fh = _fecha_hora(raw)
            if fh is not None and fh > corte:
                continue
            if fh is not None:
                clock.set(fh)
            resultado = repositorio.procesar_evento_completo(raw, conn, clock)
            clave = {
                "aceptado": "aceptados",
                "duplicado": "duplicados",
                "rechazado": "rechazados",
                "reconciliado": "reconciliados",
            }[resultado.codigo]
            conteos[clave] += 1

        pacientes = repositorio.pacientes_en_cola_consulta(conn, corte)
        cola = calcular_cola(pacientes, corte)
        alertas = repositorio.listar_alertas(conn)
        return {
            "archivo": str(ruta),
            "corte": corte,
            "conteos": conteos,
            "cola": cola,
            "alertas": alertas,
        }
    finally:
        conn.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="reprocesar",
        description="Reprocesa un archivo de eventos hasta un corte.",
    )
    parser.add_argument("archivo", type=Path)
    parser.add_argument(
        "--corte",
        type=str,
        default=None,
        help="Datetime naive ISO-8601, inclusivo (ej. 2026-12-16T12:00:00)",
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=Path("db") / "urgencia.db",
        help="Ruta de la base SQLite",
    )
    args = parser.parse_args(argv)

    corte = None
    if args.corte is not None:
        try:
            corte = datetime.fromisoformat(args.corte)
        except ValueError:
            print(f"corte inválido: {args.corte}", file=sys.stderr)
            return 2
        if corte.tzinfo is not None:
            print("el corte debe ser naive (sin zona horaria)", file=sys.stderr)
            return 2

    resumen = procesar_archivo(args.archivo, corte, args.db)

    c = resumen["conteos"]
    print(f"archivo: {resumen['archivo']}")
    print(f"corte:   {resumen['corte'].isoformat(timespec='seconds')}")
    print(f"aceptados:     {c['aceptados']}")
    print(f"duplicados:    {c['duplicados']}")
    print(f"rechazados:    {c['rechazados']}")
    print(f"reconciliados: {c['reconciliados']}")
    print(f"total:         {sum(c.values())}")
    print(f"cola ({len(resumen['cola'])} pacientes):")
    for e in resumen["cola"]:
        motivo = f"  motivo={e.motivo!r}" if e.motivo else ""
        print(
            f"  {e.paciente_id}  C{e.categoria_efectiva}"
            f"  escalada={e.escalada}  excede={e.excede_objetivo}"
            f"  espera={e.espera_minutos:.1f}min{motivo}"
        )
    print(f"alertas ({len(resumen['alertas'])}):")
    for a in resumen["alertas"]:
        print(f"  {a['fecha_hora']}  {a['tipo']}  paciente={a['paciente_id']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
