"""Agentic sweep orchestrator, DB record integrity verifier, and alert emitter."""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from . import db as inv_db
from . import llm, sandbox, web_research
from .config import get_investigation_db_path
from .sandbox import VALID_RECORD_TABLES, SandboxValidationError, validate_python_ast

log = logging.getLogger(__name__)

_SEVERITY_RANK = {"critical": 4, "high": 3, "medium": 2, "low": 1}


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _sha1_12(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:12]


def _verify_record_exists(
    con: sqlite3.Connection,
    record_table: str,
    record_id: str,
) -> dict[str, Any] | None:
    """Strictly verify that `(record_table, record_id)` exists in investigation.sqlite."""
    if record_table not in VALID_RECORD_TABLES:
        return None
    row = con.execute(
        f'SELECT * FROM "{record_table}" WHERE id = ?',
        (record_id,),
    ).fetchone()
    return dict(row) if row is not None else None


def _build_snapshot(
    db_row: dict[str, Any],
    hint_snapshot: dict[str, Any] | None,
) -> dict[str, Any]:
    """Build a compact JSON-serializable snapshot grounded in the actual DB row."""
    keys_of_interest = (
        "id", "name", "full_name", "title", "nif", "dir3_code", "expediente",
        "bdns_convocatoria_id", "award_amount", "amount", "capital_euros",
        "constitution_date", "awarded_at", "granted_at", "role", "role_title",
        "party_name", "year", "relation_code", "confidence", "status",
    )
    snap: dict[str, Any] = {}
    for k in keys_of_interest:
        if k in db_row and db_row[k] is not None:
            snap[k] = db_row[k]
    if hint_snapshot:
        for k, v in hint_snapshot.items():
            if k not in snap and v is not None:
                snap[k] = v
    return snap


def _infer_entity_ref(
    record_table: str,
    record_id: str,
    explicit_type: str | None,
    explicit_id: str | None,
) -> tuple[str | None, str | None]:
    table_to_entity = {
        "public_organisms": "organism",
        "companies": "company",
        "people": "person",
        "contracts": "contract",
        "tender_documents": "tender_document",
        "subsidies": "subsidy",
        "boe_events": "boe_event",
        "company_roles": "company_role",
        "electoral_candidacies": "electoral_candidacy",
        "public_officials": "public_official",
        "territories": "territory",
        "entity_links": "entity_link",
    }
    etype = explicit_type or table_to_entity.get(record_table)
    eid = explicit_id or record_id
    return etype, eid


def _ensure_schema_ready(db_path: Path) -> None:
    if not db_path.exists():
        inv_db.init_db(db_path, seed_sources=True, sync_territories_data=False)
        return
    con = inv_db.connect(readonly=False, db_path=db_path)
    try:
        has_runs = con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='agent_runs'"
        ).fetchone()
    finally:
        con.close()
    if not has_runs:
        inv_db.init_db(db_path, seed_sources=True, sync_territories_data=False)


def _persist_verified_findings(
    con: sqlite3.Connection,
    *,
    run_id: str,
    script_id: str,
    findings: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], int, int]:
    """
    Verify every cited record against investigation.sqlite and persist valid alerts.

    Any finding with zero verified DB records is dropped so alerts NEVER cite phantom records.
    Returns `(emitted_alerts, rejected_findings, rejected_phantom_records)`.
    """
    emitted: list[dict[str, Any]] = []
    rejected_findings = 0
    rejected_phantom_records = 0

    for idx, finding in enumerate(findings):
        verified_evidence: list[dict[str, Any]] = []
        seen_ev: set[tuple[str, str]] = set()

        for ev in finding.get("evidence_records", []):
            tbl = ev.get("record_table", "")
            rid = ev.get("record_id", "")
            db_row = _verify_record_exists(con, tbl, rid)
            if db_row is None:
                rejected_phantom_records += 1
                continue
            if (tbl, rid) in seen_ev:
                continue
            seen_ev.add((tbl, rid))
            etype, eid = _infer_entity_ref(tbl, rid, ev.get("entity_type"), ev.get("entity_id"))
            verified_evidence.append(
                {
                    "record_table": tbl,
                    "record_id": rid,
                    "entity_type": etype,
                    "entity_id": eid,
                    "role_in_alert": ev.get("role_in_alert") or "evidence",
                    "snapshot": _build_snapshot(db_row, ev.get("snapshot")),
                }
            )

        if not verified_evidence:
            rejected_findings += 1
            log.warning(
                "Dropped finding %r from script %s: zero verified DB records",
                finding.get("title"),
                script_id,
            )
            continue

        now = _utc_now()
        title_val = finding["title"]
        alert_id = f"alert:{_sha1_12(f'{run_id}:{script_id}:{idx}:{title_val}')}"
        metrics_json = json.dumps(finding.get("metrics") or {}, ensure_ascii=False)

        with con:
            con.execute(
                """
                INSERT INTO investigation_alerts (
                    id, run_id, script_id, title, pattern_type, severity, status,
                    summary, reasoning, query_or_script_ref, metrics_json, confidence, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'new', ?, ?, ?, ?, ?, ?)
                """,
                (
                    alert_id,
                    run_id,
                    script_id,
                    finding["title"],
                    finding["pattern_type"],
                    finding["severity"],
                    finding["summary"],
                    finding["reasoning"],
                    script_id,
                    metrics_json,
                    float(finding["confidence"]),
                    now,
                ),
            )

            ev_rows = []
            for ev_idx, ev in enumerate(verified_evidence):
                rtbl = ev["record_table"]
                rrid = ev["record_id"]
                ev_id = f"ev:{_sha1_12(f'{alert_id}:{ev_idx}:{rtbl}:{rrid}')}"
                ev_rows.append(
                    (
                        ev_id,
                        alert_id,
                        ev["record_table"],
                        ev["record_id"],
                        ev["entity_type"],
                        ev["entity_id"],
                        ev["role_in_alert"],
                        json.dumps(ev["snapshot"], ensure_ascii=False, default=str),
                    )
                )
            con.executemany(
                """
                INSERT INTO alert_evidence_records (
                    id, alert_id, record_table, record_id, entity_type, entity_id,
                    role_in_alert, snapshot_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                ev_rows,
            )

            # Idempotent FTS5 insert
            con.execute(
                "DELETE FROM investigation_fts WHERE entity_kind = 'alert' AND entity_id = ?",
                (alert_id,),
            )
            con.execute(
                """
                INSERT INTO investigation_fts (entity_kind, entity_id, title, subtitle, body)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    "alert",
                    alert_id,
                    finding["title"],
                    f"{finding['pattern_type']} · {finding['severity']} · new",
                    f"{finding['summary']} {finding['reasoning']}",
                ),
            )

        emitted.append(
            {
                "id": alert_id,
                "severity": finding["severity"],
                "confidence": float(finding["confidence"]),
                "pattern_type": finding["pattern_type"],
                "title": finding["title"],
            }
        )

    return emitted, rejected_findings, rejected_phantom_records


def run_agent_sweep(
    db_path: Path | str | None = None,
    *,
    trigger: str = "manual",
    prompt: str | None = None,
    investigate: bool = True,
    max_scripts: int = 8,
    max_alerts_to_investigate: int = 10,
    timeout_seconds: int = 30,
    scripts_override: list[dict[str, Any]] | None = None,
    web_client: httpx.Client | None = None,
) -> dict[str, Any]:
    """
    Execute an end-to-end agentic sweep:
    1. Generate investigative scripts tailored to investigation.sqlite
    2. Validate AST & execute each script inside the read-only sandbox
    3. Verify every cited DB record against investigation.sqlite (reject phantom findings)
    4. Emit `investigation_alerts`, `alert_evidence_records`, and FTS5 entries
    5. Optionally run `web_research.investigate_alert` on newly emitted alerts
    """
    resolved_db = Path(db_path) if db_path is not None else get_investigation_db_path()
    _ensure_schema_ready(resolved_db)

    now = _utc_now()
    run_id = f"arun:{now.replace(':', '').replace('-', '')}:{uuid.uuid4().hex[:8]}"

    con = inv_db.connect(readonly=False, db_path=resolved_db)
    scripts_generated = 0
    scripts_succeeded = 0
    scripts_failed = 0
    emitted_alerts: list[dict[str, Any]] = []
    total_rejected_findings = 0
    total_rejected_phantom_records = 0

    try:
        with con:
            con.execute(
                """
                INSERT INTO agent_runs (id, trigger, prompt, status, started_at)
                VALUES (?, ?, ?, 'running', ?)
                """,
                (run_id, trigger, prompt, now),
            )

        try:
            script_specs = (
                scripts_override
                if scripts_override is not None
                else llm.generate_investigation_scripts(
                    resolved_db,
                    prompt=prompt,
                    max_scripts=max_scripts,
                )
            )
            scripts_generated = len(script_specs)

            for idx, spec in enumerate(script_specs):
                name = str(spec.get("name") or f"script_{idx}")
                hypothesis = str(spec.get("hypothesis") or prompt or name)
                language = str(spec.get("language") or "python").lower()
                code = str(spec.get("code") or "")
                generator = str(spec.get("generator") or "deterministic")
                script_id = f"scr:{_sha1_12(f'{run_id}:{idx}:{name}')}"
                created_at = _utc_now()

                ast_ok = False
                ast_err: str | None = None
                if language == "python":
                    try:
                        validate_python_ast(code)
                        ast_ok = True
                    except SandboxValidationError as exc:
                        ast_err = str(exc)
                elif language == "sql":
                    if code.strip():
                        ast_ok = True
                    else:
                        ast_err = "Empty SQL script"
                else:
                    ast_err = f"Unsupported language: {language}"

                with con:
                    con.execute(
                        """
                        INSERT INTO agent_scripts (
                            id, run_id, name, hypothesis, language, code,
                            ast_verified, generator, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            script_id,
                            run_id,
                            name,
                            hypothesis,
                            language if language in ("python", "sql") else "python",
                            code,
                            1 if ast_ok else 0,
                            generator,
                            created_at,
                        ),
                    )

                if not ast_ok:
                    scripts_failed += 1
                    with con:
                        con.execute(
                            """
                            UPDATE agent_scripts
                            SET exit_code = -2, duration_ms = 0, stderr_excerpt = ?
                            WHERE id = ?
                            """,
                            ((ast_err or "AST validation failed")[:4000], script_id),
                        )
                    continue

                exec_res = sandbox.execute_script(
                    language,
                    code,
                    resolved_db,
                    timeout_seconds=timeout_seconds,
                )

                with con:
                    con.execute(
                        """
                        UPDATE agent_scripts
                        SET exit_code = ?, duration_ms = ?, stdout_excerpt = ?, stderr_excerpt = ?
                        WHERE id = ?
                        """,
                        (
                            exec_res["exit_code"],
                            exec_res["duration_ms"],
                            exec_res.get("stdout_excerpt", "")[:4000],
                            exec_res.get("stderr_excerpt", "")[:4000],
                            script_id,
                        ),
                    )

                if exec_res["exit_code"] != 0:
                    scripts_failed += 1
                    continue

                scripts_succeeded += 1
                new_alerts, rej_f, rej_p = _persist_verified_findings(
                    con,
                    run_id=run_id,
                    script_id=script_id,
                    findings=exec_res.get("findings", []),
                )
                emitted_alerts.extend(new_alerts)
                total_rejected_findings += rej_f
                total_rejected_phantom_records += rej_p

            finished_at = _utc_now()
            with con:
                con.execute(
                    """
                    UPDATE agent_runs
                    SET status = 'success',
                        finished_at = ?,
                        scripts_generated = ?,
                        scripts_succeeded = ?,
                        scripts_failed = ?,
                        alerts_emitted = ?
                    WHERE id = ?
                    """,
                    (
                        finished_at,
                        scripts_generated,
                        scripts_succeeded,
                        scripts_failed,
                        len(emitted_alerts),
                        run_id,
                    ),
                )
        except Exception as exc:
            finished_at = _utc_now()
            with con:
                con.execute(
                    """
                    UPDATE agent_runs
                    SET status = 'failed',
                        finished_at = ?,
                        scripts_generated = ?,
                        scripts_succeeded = ?,
                        scripts_failed = ?,
                        alerts_emitted = ?,
                        error_message = ?
                    WHERE id = ?
                    """,
                    (
                        finished_at,
                        scripts_generated,
                        scripts_succeeded,
                        scripts_failed,
                        len(emitted_alerts),
                        f"{type(exc).__name__}: {exc}",
                        run_id,
                    ),
                )
            raise
    finally:
        con.close()

    investigated_count = 0
    investigation_errors: list[dict[str, str]] = []
    if investigate and emitted_alerts and max_alerts_to_investigate > 0:
        prioritized = sorted(
            emitted_alerts,
            key=lambda a: (_SEVERITY_RANK.get(a["severity"], 0), a["confidence"]),
            reverse=True,
        )[:max_alerts_to_investigate]

        for al in prioritized:
            try:
                web_research.investigate_alert(
                    resolved_db,
                    al["id"],
                    client=web_client,
                )
                investigated_count += 1
            except Exception as exc:
                log.warning("Web investigation failed for alert %s: %s", al["id"], exc)
                investigation_errors.append({"alert_id": al["id"], "error": str(exc)})

    return {
        "run_id": run_id,
        "status": "success",
        "scripts_generated": scripts_generated,
        "scripts_succeeded": scripts_succeeded,
        "scripts_failed": scripts_failed,
        "alerts_emitted": len(emitted_alerts),
        "alert_ids": [a["id"] for a in emitted_alerts],
        "rejected_findings": total_rejected_findings,
        "rejected_phantom_records": total_rejected_phantom_records,
        "investigated_alerts": investigated_count,
        "investigation_errors": investigation_errors,
    }
