"""Unified CLI entrypoint for Agora investigative database, ingestion, linking, agents, and scheduler."""

from __future__ import annotations

import argparse
import importlib
import inspect
import json
import logging
import sys
from pathlib import Path
from typing import Any

from . import agents, db as inv_db, scheduler, web_research
from .config import REPO, get_investigation_db_path

log = logging.getLogger(__name__)

_PIPELINE_MODULES: dict[str, tuple[str, str]] = {
    "organisms": ("pipelines.organisms.run", "run_organisms"),
    "procurement": ("pipelines.procurement.run", "ingest_procurement"),
    "subsidies": ("pipelines.subsidies.run", "ingest_subsidies"),
    "borme_boe": ("pipelines.borme_boe.run", "ingest_borme_boe"),
    "electoral_officials": ("pipelines.electoral_officials.run", "ingest_electoral_officials"),
}


def _ensure_pipelines_on_path() -> None:
    p_dir = str(REPO / "pipelines")
    if p_dir not in sys.path:
        sys.path.insert(0, p_dir)


def _invoke_callable_filtered(fn: Any, candidate_kwargs: dict[str, Any]) -> Any:
    sig = inspect.signature(fn)
    params = sig.parameters
    accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    if accepts_var_kw:
        filtered = {k: v for k, v in candidate_kwargs.items() if v is not None}
    else:
        filtered = {
            k: v
            for k, v in candidate_kwargs.items()
            if k in params and v is not None
        }
    return fn(**filtered)


def _run_pipeline_module(
    key: str,
    *,
    db_path: Path,
    since: str | None = None,
    until: str | None = None,
    limit: int | None = None,
    ccaa: str | None = None,
    from_local: list[Path] | None = None,
) -> dict[str, Any]:
    _ensure_pipelines_on_path()
    mod_name, fallback_attr = _PIPELINE_MODULES[key]
    mod = importlib.import_module(mod_name)
    fn = getattr(mod, "run", None) or getattr(mod, fallback_attr, None)
    if callable(fn):
        local_single = from_local[0] if from_local else None
        candidate_kwargs: dict[str, Any] = {
            "db_path": db_path,
            "since": since,
            "until": until,
            "limit": limit,
            "ccaa": ccaa,
        }
        if key == "organisms":
            candidate_kwargs["from_local"] = from_local
        elif key == "borme_boe":
            candidate_kwargs["from_parquet"] = local_single
        else:
            candidate_kwargs["from_local"] = local_single
        return _invoke_callable_filtered(fn, candidate_kwargs)
    if callable(getattr(mod, "main", None)):
        argv = [mod_name, "--db", str(db_path)]
        if limit is not None:
            argv.extend(["--limit", str(limit)])
        if from_local:
            argv.append("--from-local")
            argv.extend(str(p) for p in from_local)
        old_argv = sys.argv
        try:
            sys.argv = argv
            mod.main()
        finally:
            sys.argv = old_argv
        return {"pipeline": key, "status": "completed_via_main"}
    raise RuntimeError(f"Module {mod_name} exposes neither run() nor main()")


def _cmd_init_db(args: argparse.Namespace) -> dict[str, Any]:
    db_path = args.db or get_investigation_db_path()
    out = inv_db.init_db(
        db_path,
        seed_sources=not args.no_sources,
        sync_territories_data=not args.no_territories,
    )
    con = inv_db.connect(readonly=False, db_path=out)
    try:
        seeded_sched = scheduler.seed_default_schedules(con)
        src_count = con.execute("SELECT count(*) FROM sources").fetchone()[0]
        terr_count = con.execute("SELECT count(*) FROM territories").fetchone()[0]
    finally:
        con.close()
    return {
        "db_path": str(out),
        "sources": int(src_count),
        "territories": int(terr_count),
        "schedules_seeded": int(seeded_sched),
    }


def _cmd_sync_territories(args: argparse.Namespace) -> dict[str, Any]:
    db_path = args.db or get_investigation_db_path()
    if not db_path.exists():
        inv_db.init_db(db_path, seed_sources=True, sync_territories_data=False)
    con = inv_db.connect(readonly=False, db_path=db_path)
    try:
        count = inv_db.sync_territories(
            con,
            parquet_path=args.parquet,
            catalog_db_path=args.catalog_db,
        )
    finally:
        con.close()
    return {"db_path": str(db_path), "territories_synced": int(count)}


def _cmd_ingest(args: argparse.Namespace) -> dict[str, Any]:
    db_path = args.db or get_investigation_db_path()
    targets = (
        list(_PIPELINE_MODULES.keys())
        if args.pipeline == "all"
        else [args.pipeline]
    )
    results: dict[str, Any] = {}
    for key in targets:
        results[key] = _run_pipeline_module(
            key,
            db_path=db_path,
            since=args.since,
            until=args.until,
            limit=args.limit,
            ccaa=args.ccaa,
            from_local=args.from_local,
        )
    return {"db_path": str(db_path), "pipelines": results}


def _cmd_link(args: argparse.Namespace) -> dict[str, Any]:
    db_path = args.db or get_investigation_db_path()
    out: dict[str, Any] = {"db_path": str(db_path)}

    linker_mod = importlib.import_module("agora_api.investigation.linker")
    linker_fn = next(
        (
            getattr(linker_mod, name)
            for name in ("rebuild_links", "run_linker", "build_direct_links", "run")
            if callable(getattr(linker_mod, name, None))
        ),
        None,
    )
    if linker_fn is None:
        raise RuntimeError("agora_api.investigation.linker exposes no runnable entrypoint")
    out["linker"] = _invoke_callable_filtered(linker_fn, {"db_path": db_path})

    if not args.skip_weak_links:
        wl_mod = importlib.import_module("agora_api.investigation.weak_links")
        wl_fn = next(
            (getattr(wl_mod, name) for name in ("discover_weak_links", "run_weak_links", "run") if callable(getattr(wl_mod, name, None))),
            None,
        )
        if wl_fn is None:
            raise RuntimeError("agora_api.investigation.weak_links exposes no runnable entrypoint")
        out["weak_links"] = _invoke_callable_filtered(wl_fn, {"db_path": db_path})

    return out


def _cmd_run_agents(args: argparse.Namespace) -> dict[str, Any]:
    db_path = args.db or get_investigation_db_path()
    return agents.run_agent_sweep(
        db_path,
        trigger="cli",
        prompt=args.prompt,
        investigate=not args.no_investigate,
        max_scripts=args.max_scripts,
        max_alerts_to_investigate=args.max_alerts,
        timeout_seconds=args.timeout,
    )


def _cmd_investigate_alert(args: argparse.Namespace) -> dict[str, Any]:
    db_path = args.db or get_investigation_db_path()
    return web_research.investigate_alert(
        db_path,
        args.alert_id,
        max_sources=args.max_sources,
    )


def _cmd_schedule_list(args: argparse.Namespace) -> dict[str, Any]:
    db_path = args.db or get_investigation_db_path()
    if not db_path.exists():
        inv_db.init_db(db_path, seed_sources=True, sync_territories_data=False)
    con = inv_db.connect(readonly=False, db_path=db_path)
    try:
        scheduler.seed_default_schedules(con)
        rows = con.execute("SELECT * FROM scheduled_jobs ORDER BY id").fetchall()
        jobs = [dict(r) for r in rows]
    finally:
        con.close()
    return {"db_path": str(db_path), "jobs": jobs}


def _cmd_schedule_run(args: argparse.Namespace) -> dict[str, Any]:
    db_path = args.db or get_investigation_db_path()
    if not db_path.exists():
        inv_db.init_db(db_path, seed_sources=True, sync_territories_data=False)
    con = inv_db.connect(readonly=False, db_path=db_path)
    try:
        scheduler.seed_default_schedules(con)
    finally:
        con.close()
    executed = scheduler.run_due_jobs(db_path, force=args.force)
    return {"db_path": str(db_path), "executed": executed}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m agora_api.investigation.cli",
        description="Agora investigative journalism database, pipelines, agents, and scheduler CLI.",
    )
    parser.add_argument("--db", type=Path, default=None, help="Path to investigation.sqlite")
    parser.add_argument("--verbose", action="store_true", help="Enable INFO logging")

    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init-db", help="Initialize investigation.sqlite schema, sources, territories, and schedules")
    p_init.add_argument("--db", type=Path, default=None)
    p_init.add_argument("--no-sources", action="store_true")
    p_init.add_argument("--no-territories", action="store_true")
    p_init.set_defaults(func=_cmd_init_db)

    p_terr = sub.add_parser("sync-territories", help="Sync Agora territories into investigation.sqlite")
    p_terr.add_argument("--db", type=Path, default=None)
    p_terr.add_argument("--parquet", type=Path, default=None)
    p_terr.add_argument("--catalog-db", type=Path, default=None)
    p_terr.set_defaults(func=_cmd_sync_territories)

    p_ing = sub.add_parser("ingest", help="Run one or all ingestion pipelines")
    p_ing.add_argument("--db", type=Path, default=None)
    p_ing.add_argument(
        "--pipeline",
        choices=["all", *list(_PIPELINE_MODULES.keys())],
        default="all",
    )
    p_ing.add_argument("--since", type=str, default=None)
    p_ing.add_argument("--until", type=str, default=None)
    p_ing.add_argument("--limit", type=int, default=None)
    p_ing.add_argument("--ccaa", type=str, default=None)
    p_ing.add_argument("--from-local", type=Path, nargs="*", default=None)
    p_ing.set_defaults(func=_cmd_ingest)

    p_lnk = sub.add_parser("link", help="Materialize direct links and infer weak links")
    p_lnk.add_argument("--db", type=Path, default=None)
    p_lnk.add_argument("--skip-weak-links", action="store_true")
    p_lnk.set_defaults(func=_cmd_link)

    p_ag = sub.add_parser("run-agents", help="Generate and execute investigative scripts and emit alerts")
    p_ag.add_argument("--db", type=Path, default=None)
    p_ag.add_argument("--prompt", type=str, default=None)
    p_ag.add_argument("--no-investigate", action="store_true")
    p_ag.add_argument("--max-scripts", type=int, default=8)
    p_ag.add_argument("--max-alerts", type=int, default=10)
    p_ag.add_argument("--timeout", type=int, default=30)
    p_ag.set_defaults(func=_cmd_run_agents)

    p_inv = sub.add_parser("investigate-alert", help="Investigate a single alert on the internet")
    p_inv.add_argument("--db", type=Path, default=None)
    p_inv.add_argument("--alert-id", required=True)
    p_inv.add_argument("--max-sources", type=int, default=4)
    p_inv.set_defaults(func=_cmd_investigate_alert)

    p_sl = sub.add_parser("schedule-list", help="List configured scheduled jobs")
    p_sl.add_argument("--db", type=Path, default=None)
    p_sl.set_defaults(func=_cmd_schedule_list)

    p_sr = sub.add_parser("schedule-run", help="Run all due scheduled jobs")
    p_sr.add_argument("--db", type=Path, default=None)
    p_sr.add_argument("--force", action="store_true", help="Run all enabled jobs regardless of next_run_at")
    p_sr.set_defaults(func=_cmd_schedule_run)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.verbose:
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    result = args.func(args)
    print(json.dumps(result, indent=2, ensure_ascii=False, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
