"""Single-user asyncio background scheduler and due-job executor for Agora investigation."""

from __future__ import annotations

import asyncio
import importlib
import json
import logging
import os
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx

from . import agents, db as inv_db, web_research
from .config import REPO, get_investigation_db_path

log = logging.getLogger(__name__)

DEFAULT_SCHEDULES: list[dict[str, Any]] = [
    {
        "id": "sched:ingest_and_link",
        "name": "Ingesta incremental y enlazado relacional",
        "job_type": "ingest_and_link",
        "interval_minutes": 1440,
        "config": {"limit": 200},
        "enabled": 1,
    },
    {
        "id": "sched:agent_sweep",
        "name": "Barrido periódico de agentes investigadores",
        "job_type": "agent_sweep",
        "interval_minutes": 360,
        "config": {"investigate": True, "max_scripts": 8, "max_alerts_to_investigate": 5},
        "enabled": 1,
    },
    {
        "id": "sched:investigate_pending",
        "name": "Investigación en internet de alertas pendientes",
        "job_type": "investigate_pending_alerts",
        "interval_minutes": 120,
        "config": {"limit": 10, "max_sources": 4},
        "enabled": 1,
    },
]


def _utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def _parse_iso(val: str | None) -> datetime | None:
    if not val:
        return None
    try:
        dt = datetime.fromisoformat(val.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def seed_default_schedules(con: sqlite3.Connection, *, now: datetime | None = None) -> int:
    """Idempotently seed default single-user scheduled jobs into `scheduled_jobs`."""
    ref_now = _iso(now or _utc_now())
    inserted = 0
    with con:
        for item in DEFAULT_SCHEDULES:
            cur = con.execute(
                """
                INSERT INTO scheduled_jobs (
                    id, name, job_type, interval_minutes, config_json, enabled, next_run_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO NOTHING
                """,
                (
                    item["id"],
                    item["name"],
                    item["job_type"],
                    int(item["interval_minutes"]),
                    json.dumps(item["config"], ensure_ascii=False),
                    int(item["enabled"]),
                    ref_now,
                ),
            )
            inserted += cur.rowcount or 0
    return inserted


def _ensure_pipelines_on_path() -> None:
    pipelines_dir = str(REPO / "pipelines")
    if pipelines_dir not in sys.path:
        sys.path.insert(0, pipelines_dir)


def _run_ingest_and_link(db_path: Path, config: dict[str, Any]) -> dict[str, Any]:
    _ensure_pipelines_on_path()
    steps: dict[str, Any] = {}
    limit = config.get("limit")
    pipeline_modules = config.get(
        "pipelines",
        [
            ("organisms", "pipelines.organisms.run", "run_organisms"),
            ("procurement", "pipelines.procurement.run", "ingest_procurement"),
            ("subsidies", "pipelines.subsidies.run", "ingest_subsidies"),
            ("borme_boe", "pipelines.borme_boe.run", "ingest_borme_boe"),
            ("electoral_officials", "pipelines.electoral_officials.run", "ingest_electoral_officials"),
        ],
    )

    for label, mod_name, fn_name in pipeline_modules:
        try:
            mod = importlib.import_module(mod_name)
            fn = getattr(mod, "run", None) or getattr(mod, fn_name, None)
            if callable(fn):
                kwargs: dict[str, Any] = {"db_path": db_path}
                if limit is not None:
                    kwargs["limit"] = limit
                steps[label] = fn(**kwargs)
            else:
                steps[label] = {"status": "skipped", "reason": "no callable entrypoint"}
        except ModuleNotFoundError as exc:
            steps[label] = {"status": "skipped", "reason": str(exc)}
        except Exception as exc:
            log.warning("Scheduled pipeline %s failed: %s", label, exc)
            steps[label] = {"status": "failed", "error": str(exc)}

    for label, mod_name, candidates in (
        ("linker", "agora_api.investigation.linker", ("rebuild_links", "run_linker", "build_direct_links", "run")),
        ("weak_links", "agora_api.investigation.weak_links", ("discover_weak_links", "run_weak_links", "run")),
    ):
        try:
            mod = importlib.import_module(mod_name)
            fn = next((getattr(mod, c) for c in candidates if callable(getattr(mod, c, None))), None)
            if fn is not None:
                steps[label] = fn(db_path=db_path)
        except ModuleNotFoundError as exc:
            steps[label] = {"status": "skipped", "reason": str(exc)}
        except Exception as exc:
            log.warning("Scheduled %s failed: %s", label, exc)
            steps[label] = {"status": "failed", "error": str(exc)}

    return {"job_type": "ingest_and_link", "steps": steps}


def _run_investigate_pending_alerts(
    db_path: Path,
    config: dict[str, Any],
    *,
    web_client: httpx.Client | None = None,
) -> dict[str, Any]:
    limit = int(config.get("limit", 10))
    max_sources = int(config.get("max_sources", 4))

    con = inv_db.connect(readonly=True, db_path=db_path)
    try:
        rows = con.execute(
            """
            SELECT id
            FROM investigation_alerts
            WHERE investigated_at IS NULL
               OR status = 'new'
            ORDER BY
                CASE severity
                    WHEN 'critical' THEN 4
                    WHEN 'high' THEN 3
                    WHEN 'medium' THEN 2
                    ELSE 1
                END DESC,
                confidence DESC,
                created_at DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        alert_ids = [r["id"] for r in rows]
    finally:
        con.close()

    investigated: list[str] = []
    errors: list[dict[str, str]] = []
    for aid in alert_ids:
        try:
            web_research.investigate_alert(
                db_path,
                aid,
                max_sources=max_sources,
                client=web_client,
            )
            investigated.append(aid)
        except Exception as exc:
            log.warning("Scheduled alert investigation failed for %s: %s", aid, exc)
            errors.append({"alert_id": aid, "error": str(exc)})

    return {
        "job_type": "investigate_pending_alerts",
        "pending_checked": len(alert_ids),
        "investigated_count": len(investigated),
        "investigated_ids": investigated,
        "errors": errors,
    }


def execute_scheduled_job(
    db_path: Path | str | None,
    job: dict[str, Any],
    *,
    web_client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Execute a single scheduled job descriptor."""
    resolved_db = Path(db_path) if db_path is not None else get_investigation_db_path()
    job_type = job["job_type"]
    try:
        config = json.loads(job.get("config_json") or "{}")
    except json.JSONDecodeError:
        config = {}

    if job_type == "agent_sweep":
        return agents.run_agent_sweep(
            resolved_db,
            trigger="scheduled",
            prompt=config.get("prompt"),
            investigate=bool(config.get("investigate", True)),
            max_scripts=int(config.get("max_scripts", 8)),
            max_alerts_to_investigate=int(config.get("max_alerts_to_investigate", 5)),
            web_client=web_client,
        )
    if job_type == "investigate_pending_alerts":
        return _run_investigate_pending_alerts(resolved_db, config, web_client=web_client)
    if job_type == "ingest_and_link":
        return _run_ingest_and_link(resolved_db, config)
    raise ValueError(f"Unsupported job_type: {job_type!r}")


def run_due_jobs(
    db_path: Path | str | None = None,
    *,
    now: datetime | None = None,
    force: bool = False,
    web_client: httpx.Client | None = None,
) -> list[dict[str, Any]]:
    """Run all enabled jobs in `scheduled_jobs` whose `next_run_at` is due (or all if `force=True`)."""
    resolved_db = Path(db_path) if db_path is not None else get_investigation_db_path()
    if not resolved_db.exists():
        inv_db.init_db(resolved_db, seed_sources=True, sync_territories_data=False)

    ref_now = now or _utc_now()
    ref_iso = _iso(ref_now)

    con = inv_db.connect(readonly=False, db_path=resolved_db)
    try:
        rows = con.execute(
            "SELECT * FROM scheduled_jobs WHERE enabled = 1 ORDER BY id"
        ).fetchall()
        jobs = [dict(r) for r in rows]
    finally:
        con.close()

    results: list[dict[str, Any]] = []
    for job in jobs:
        next_dt = _parse_iso(job.get("next_run_at"))
        is_due = force or next_dt is None or next_dt <= ref_now
        if not is_due:
            continue

        status_str = "success"
        outcome: dict[str, Any] | None = None
        error_str: str | None = None
        try:
            outcome = execute_scheduled_job(resolved_db, job, web_client=web_client)
        except Exception as exc:
            status_str = f"failed: {type(exc).__name__}: {exc}"
            error_str = str(exc)
            log.warning("Scheduled job %s (%s) failed: %s", job["id"], job["job_type"], exc)

        interval_mins = max(1, int(job.get("interval_minutes") or 60))
        next_run_iso = _iso(ref_now + timedelta(minutes=interval_mins))

        con_u = inv_db.connect(readonly=False, db_path=resolved_db)
        try:
            with con_u:
                con_u.execute(
                    """
                    UPDATE scheduled_jobs
                    SET last_run_at = ?,
                        next_run_at = ?,
                        last_status = ?
                    WHERE id = ?
                    """,
                    (ref_iso, next_run_iso, status_str[:500], job["id"]),
                )
        finally:
            con_u.close()

        results.append(
            {
                "job_id": job["id"],
                "job_type": job["job_type"],
                "status": "success" if error_str is None else "failed",
                "last_run_at": ref_iso,
                "next_run_at": next_run_iso,
                "result": outcome,
                "error": error_str,
            }
        )

    return results


class InvestigationScheduler:
    """Single-user asyncio background scheduler polling `scheduled_jobs`."""

    def __init__(
        self,
        db_path: Path | str | None = None,
        *,
        poll_interval_seconds: float = 30.0,
        seed_defaults: bool = True,
    ) -> None:
        self.db_path = Path(db_path) if db_path is not None else get_investigation_db_path()
        self.poll_interval_seconds = float(poll_interval_seconds)
        self.seed_defaults = seed_defaults
        self._task: asyncio.Task[None] | None = None
        self._stop_event: asyncio.Event | None = None

    @property
    def is_running(self) -> bool:
        return self._task is not None and not self._task.done()

    @staticmethod
    def is_enabled_from_env() -> bool:
        val = (os.environ.get("AGORA_SCHEDULER_ENABLED") or "1").strip().lower()
        return val not in {"0", "false", "no", "off"}

    async def run_once(self, *, force: bool = False) -> list[dict[str, Any]]:
        """Execute one due-jobs cycle in a worker thread without blocking the event loop."""
        return await asyncio.to_thread(run_due_jobs, self.db_path, force=force)

    async def _loop(self) -> None:
        assert self._stop_event is not None
        while not self._stop_event.is_set():
            try:
                await self.run_once()
            except Exception as exc:
                log.warning("Scheduler tick error: %s", exc)
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=self.poll_interval_seconds)
            except asyncio.TimeoutError:
                continue

    async def start(self) -> None:
        if self.is_running:
            return
        if self.seed_defaults:
            if not self.db_path.exists():
                inv_db.init_db(self.db_path, seed_sources=True, sync_territories_data=False)
            con = inv_db.connect(readonly=False, db_path=self.db_path)
            try:
                seed_default_schedules(con)
            finally:
                con.close()
        self._stop_event = asyncio.Event()
        self._task = asyncio.create_task(self._loop(), name="agora-investigation-scheduler")

    async def stop(self) -> None:
        if self._stop_event is not None:
            self._stop_event.set()
        if self._task is not None:
            try:
                await asyncio.wait_for(self._task, timeout=5.0)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                self._task.cancel()
            finally:
                self._task = None
                self._stop_event = None
