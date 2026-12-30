"""Adversarial regression tests uncovered during Gate 2 Challenger probing."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import httpx
import pytest

REPO = Path(__file__).resolve().parents[2]
API_DIR = REPO / "api"
PIPELINES_DIR = REPO / "pipelines"
for p in (API_DIR, PIPELINES_DIR):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from agora_api.investigation import agents, db as inv_db, sandbox, web_research
from common.db_loader import InvestigationLoader
from pipelines.electoral_officials import officials
from pipelines.procurement.ccaa_procurement import CAT_MENORES_URL, parse_cat_menores_rows


def test_sandbox_blocks_str_format_concat_dunder_reflection(tmp_path: Path) -> None:
    """
    String concatenation + str.format() must not leak harness globals/closures
    (e.g. `query.__globals__` or `query.__closure__`) via dunder traversal.
    """
    db_path = tmp_path / "sandbox_probe.sqlite"
    inv_db.init_db(db_path, seed_sources=True, sync_territories_data=False)

    payload = (
        's = "{0._" + "_globals__[sqlite3]}"\n'
        'print(s.format(query))\n'
        'FINDINGS = []\n'
    )
    try:
        res = sandbox.execute_python_script(payload, db_path, strict=False)
    except sandbox.SandboxValidationError:
        return

    assert res["exit_code"] != 0 or (
        "sqlite3" not in res.get("stdout_excerpt", "")
        and "__builtins__" not in res.get("stdout_excerpt", "")
    ), f"Sandbox leaked internal globals via str.format concatenation: {res['stdout_excerpt']!r}"


def test_web_research_rejects_unrelated_registry_collection_dump(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """
    A generic collection JSON URL whose body does not contain the alert's company,
    NIF, or expedient must not be accepted as verified evidence (relevance >= 0.72)
    just because a single generic word like 'ics' matches.
    """
    db_path = tmp_path / "web_probe.sqlite"
    inv_db.init_db(db_path, seed_sources=True, sync_territories_data=False)

    with InvestigationLoader(db_path=db_path, sync_territories_if_empty=False) as loader:
        run_id = loader.start_run("cat_menores", "test_web", raw_sha256="a" * 64)
        org_id = loader.upsert_organism(
            name="ICS - Gerència de compres",
            ccaa_code="09",
            source_id="cat_menores",
            ingestion_run_id=run_id,
        )
        comp_id = loader.upsert_company(
            name="PROCLINIC SA",
            source_id="cat_menores",
            ingestion_run_id=run_id,
        )
        ctr_id = loader.upsert_contract(
            contract_id="ctr:cat_menores:2025:1101413611",
            external_id="2025:1101413611",
            expediente="1101413611",
            source_scope="ccaa",
            ccaa_code="09",
            organism_id=org_id,
            title="Suministro material odontológico",
            winner_company_id=comp_id,
            winner_name_raw="PROCLINIC SA",
            award_amount=14500.0,
            awarded_at="2025-01-01",
            is_minor_contract=1,
            source_url=CAT_MENORES_URL,
            source_id="cat_menores",
            ingestion_run_id=run_id,
        )
        loader.finish_run(run_id, records_read=1, records_upserted=1)

    con = inv_db.connect(readonly=False, db_path=db_path)
    try:
        with con:
            con.execute(
                "INSERT INTO agent_runs (id, trigger, status, started_at) VALUES ('arun:1', 'cli', 'success', '2026-01-01T00:00:00+00:00')"
            )
            con.execute(
                """
                INSERT INTO agent_scripts (id, run_id, name, hypothesis, language, code, ast_verified, generator, created_at)
                VALUES ('scr:1', 'arun:1', 'test', 'test', 'sql', 'SELECT 1', 1, 'deterministic', '2026-01-01T00:00:00+00:00')
                """
            )
            con.execute(
                """
                INSERT INTO investigation_alerts (
                    id, run_id, script_id, title, pattern_type, severity, status,
                    summary, reasoning, query_or_script_ref, metrics_json, confidence, created_at
                ) VALUES (
                    'alert:test1', 'arun:1', 'scr:1',
                    'Posible fraccionamiento de contratos menores: PROCLINIC SA en ICS - Gerència de compres (2025)',
                    'contract_splitting', 'critical', 'new',
                    'Resumen test', 'Razonamiento test', 'scr:1', '{}', 0.9, '2026-01-01T00:00:00+00:00'
                )
                """
            )
            con.executemany(
                """
                INSERT INTO alert_evidence_records (
                    id, alert_id, record_table, record_id, entity_type, entity_id, role_in_alert, snapshot_json
                ) VALUES (?, 'alert:test1', ?, ?, ?, ?, ?, '{}')
                """,
                [
                    ("ev:1", "contracts", ctr_id, "contract", ctr_id, "minor_contract_in_cluster"),
                    ("ev:2", "companies", comp_id, "company", comp_id, "repeat_minor_contractor"),
                    ("ev:3", "public_organisms", org_id, "organism", org_id, "contracting_organism"),
                ],
            )
    finally:
        con.close()

    unrelated_payload = json.dumps(
        [
            {
                "any": "2021",
                "codi_d_expedient": "OLD-2021-999",
                "rgan_de_contractaci": "ICS - Altre Centre",
                "empresa_adjudicat_ria": "EMPRESA COMPLETAMENT DIFERENT SL",
                "objecte_del_contracte": "Manteniment ascensors",
                "import_adjudicat_sense_iva": "5000",
            }
        ]
    ).encode("utf-8")

    def handler(request: httpx.Request) -> httpx.Response:
        if "qjue-2pk9.json" in str(request.url):
            return httpx.Response(200, content=unrelated_payload, headers={"content-type": "application/json"})
        return httpx.Response(404)

    monkeypatch.setenv("AGORA_SEARCH_PROVIDER", "offline")
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        res = web_research.investigate_alert(db_path, "alert:test1", client=client)

    assert res["sources_found"] == 0, (
        f"Unrelated 2021 JSON dump lacking company/expedient should not pass verification: {res['sources']}"
    )


def test_cat_menores_source_url_is_record_specific() -> None:
    """`parse_cat_menores_rows` must emit a record-filtered URL rather than the bare dataset endpoint."""
    rows = [
        {
            "any": "2025",
            "codi_d_expedient": "1101413611",
            "rgan_de_contractaci": "ICS - Gerència de compres",
            "objecte_del_contracte": "Material sanitari",
            "tipus_de_contracte": "Subministraments",
            "import_adjudicat_sense_iva": "4500",
            "empresa_adjudicat_ria": "PROCLINIC SA",
        }
    ]
    parsed = parse_cat_menores_rows(rows)
    assert len(parsed) == 1
    src_url = parsed[0]["source_url"]
    assert src_url != CAT_MENORES_URL and "1101413611" in src_url


def test_ingest_officials_boe_records_raw_sha256(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Successful `ingest_officials_boe` runs must persist a non-null `raw_sha256` checksum."""
    db_path = tmp_path / "officials_probe.sqlite"
    inv_db.init_db(db_path, seed_sources=True, sync_territories_data=False)

    raw_cache = tmp_path / "raw"
    raw_cache.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(officials, "raw_dir", lambda *args, **kwargs: raw_cache)

    boe_xml = """<?xml version="1.0" encoding="UTF-8"?>
<documento>
  <metadatos>
    <identificador>BOE-A-2025-99999</identificador>
    <titulo>Orden por la que se nombra Directora General a doña Ana Pérez Gómez</titulo>
    <departamento>Ministerio de Prueba</departamento>
    <fecha_publicacion>20250501</fecha_publicacion>
  </metadatos>
  <texto>
    <p class="parrafo">Se nombra Directora General de Pruebas a doña Ana Pérez Gómez.</p>
  </texto>
</documento>""".encode("utf-8")
    (raw_cache / "BOE-A-2025-99999.xml").write_bytes(boe_xml)

    with InvestigationLoader(db_path=db_path, sync_territories_if_empty=False) as loader:
        seed_run = loader.start_run("boe_api", "seed", raw_sha256="b" * 64)
        loader.upsert_boe_event(
            event_id="boe:BOE-A-2025-99999",
            gazette="BOE",
            section="2A",
            published_at="2025-05-01",
            boe_id="BOE-A-2025-99999",
            title="Orden por la que se nombra Directora General",
            department_name="Ministerio de Prueba",
            event_type="nombramiento",
            source_url="https://www.boe.es/diario_boe/txt.php?id=BOE-A-2025-99999",
            source_id="boe_api",
            ingestion_run_id=seed_run,
        )
        loader.finish_run(seed_run, records_read=1, records_upserted=1)

    res = officials.ingest_officials_boe(db_path=db_path, limit=10, fetch_live_if_empty=False)
    assert res["source_id"] == "boe_api"
    assert res["upserted"] >= 1

    con = inv_db.connect(readonly=True, db_path=db_path)
    try:
        run_row = con.execute(
            "SELECT raw_sha256, status FROM ingestion_runs WHERE id = ?",
            (res["run_id"],),
        ).fetchone()
    finally:
        con.close()

    assert run_row is not None
    assert run_row["status"] == "success"
    assert run_row["raw_sha256"] and len(run_row["raw_sha256"]) == 64
