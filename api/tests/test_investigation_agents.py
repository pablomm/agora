"""Tests for Milestone M4: Sandbox, LLM script generator, Agent orchestrator, Web research, Scheduler & CLI."""

from __future__ import annotations

import asyncio
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

REPO = Path(__file__).resolve().parents[2]
PIPELINES_DIR = REPO / "pipelines"
if str(PIPELINES_DIR) not in sys.path:
    sys.path.insert(0, str(PIPELINES_DIR))

from agora_api.investigation import agents, cli, db as inv_db, llm, sandbox, scheduler, web_research
from agora_api.investigation.sandbox import (
    SandboxTimeoutError,
    SandboxValidationError,
    execute_python_script,
    execute_sql_script,
    validate_findings_payload,
    validate_python_ast,
)
from common.db_loader import InvestigationLoader


def _populate_test_investigation_db(db_path: Path) -> dict[str, str]:
    """Seed a deterministic relational dataset exercising all investigative patterns."""
    with InvestigationLoader(db_path=db_path, sync_territories_if_empty=False) as loader:
        with loader.con:
            # Minimal territories for FK / territory_id checks
            loader.con.execute(
                "INSERT OR IGNORE INTO territories (id, level, code, name, parent_id, ccaa_code, province_code, nuts_code) "
                "VALUES ('es:country:es', 'country', 'ES', 'España', NULL, NULL, NULL, 'ES')"
            )
            loader.con.execute(
                "INSERT OR IGNORE INTO territories (id, level, code, name, parent_id, ccaa_code, province_code, nuts_code) "
                "VALUES ('es:ine:ccaa:13', 'autonomous_community', '13', 'Comunidad de Madrid', 'es:country:es', '13', NULL, 'ES30')"
            )
            loader.con.execute(
                "INSERT OR IGNORE INTO territories (id, level, code, name, parent_id, ccaa_code, province_code, nuts_code) "
                "VALUES ('es:ine:prov:28', 'province', '28', 'Madrid', 'es:ine:ccaa:13', '13', '28', 'ES300')"
            )
            loader.con.execute(
                "INSERT OR IGNORE INTO territories (id, level, code, name, parent_id, ccaa_code, province_code, nuts_code) "
                "VALUES ('es:ine:mun:28079', 'municipality', '28079', 'Madrid', 'es:ine:prov:28', '13', '28', NULL)"
            )

        run_id = loader.start_run("placsp_643", "m4_test_seed", raw_sha256="0" * 64)
        with loader.con:
            org_id = loader.upsert_organism(
                name="Ayuntamiento de Madrid",
                dir3_code="L01280796",
                nif="P2807900B",
                municipality_code="28079",
                source_id="bquant_municipios",
                ingestion_run_id=run_id,
            )

            # Company A: minor contract splitting + low capital + rapid award + shared director + shared address
            comp_a = loader.upsert_company(
                name="Servicios Rápidos Iberia S.L.",
                nif="B11111111",
                province_code="28",
                domicilio="Calle Mayor 42, Madrid",
                constitution_date="2025-01-10",
                capital_euros=3000.0,
                status="active",
                source_id="borme_api",
                ingestion_run_id=run_id,
            )
            # Company B: shares director & address with Company A
            comp_b = loader.upsert_company(
                name="Consultora Paralela Norte S.L.",
                nif="B22222222",
                province_code="28",
                domicilio="C/ Mayor 42, Madrid",
                constitution_date="2020-03-01",
                capital_euros=150000.0,
                status="active",
                source_id="borme_api",
                ingestion_run_id=run_id,
            )
            # Company C: dissolved company winning contract (for SQL insolvency/dissolution check)
            comp_c = loader.upsert_company(
                name="Obras Extinguidas Sur S.A.",
                nif="A33333333",
                province_code="28",
                domicilio="Avda. Libertad 5, Madrid",
                constitution_date="2015-05-05",
                capital_euros=60000.0,
                status="dissolved",
                source_id="borme_api",
                ingestion_run_id=run_id,
            )

            # Person who is shared director + electoral candidate + public official
            pers_id = loader.upsert_person(
                full_name="Elena Martín Vázquez",
                source_id="borme_api",
                ingestion_run_id=run_id,
            )
            loader.upsert_company_role(
                company_id=comp_a,
                person_id=pers_id,
                role="Administradora Única",
                action_type="nombramiento",
                borme_date="2025-01-10",
                source_id="borme_api",
                ingestion_run_id=run_id,
            )
            loader.upsert_company_role(
                company_id=comp_b,
                person_id=pers_id,
                role="Apoderada",
                action_type="nombramiento",
                borme_date="2024-06-01",
                source_id="borme_api",
                ingestion_run_id=run_id,
            )
            loader.upsert_electoral_candidacy(
                election_type="municipales",
                election_date="2023-05-28",
                year=2023,
                territory_id="es:ine:mun:28079",
                party_name="Agrupación Municipal Ejemplo",
                person_id=pers_id,
                candidate_name_raw="Elena Martín Vázquez",
                position_order=4,
                source_id="infoelectoral",
                ingestion_run_id=run_id,
            )
            loader.upsert_public_official(
                person_id=pers_id,
                full_name_raw="Elena Martín Vázquez",
                role_title="Directora de Área de Contratación",
                role_category="directivo_publico",
                organism_id=org_id,
                territory_id="es:ine:mun:28079",
                start_date="2023-07-01",
                is_active=1,
                source_id="boe_api",
                ingestion_run_id=run_id,
            )

            # 4 minor contracts to Company A in 2025 (splitting > 15k EUR) + rapid award (< 180d)
            for idx in range(1, 5):
                loader.upsert_contract(
                    contract_id=f"ctr:test:minor_{idx}",
                    external_id=f"minor_{idx}",
                    expediente=f"EXP-2025-MENOR-{idx}",
                    source_scope="local",
                    ccaa_code="13",
                    organism_id=org_id,
                    territory_id="es:ine:mun:28079",
                    title=f"Suministro material informático lote {idx}",
                    contract_type="suministros",
                    procedure_type="menor",
                    is_minor_contract=1,
                    award_amount=4900.0,
                    published_at="2025-02-01",
                    awarded_at="2025-02-10",
                    winner_company_id=comp_a,
                    winner_name_raw="Servicios Rápidos Iberia S.L.",
                    winner_nif_raw="B11111111",
                    source_id="placsp_1143",
                    ingestion_run_id=run_id,
                )

            # High-value single-bidder emergency contract to Company A (triggers low capital + single bidder + rapid award)
            ctr_big = loader.upsert_contract(
                contract_id="ctr:test:big_emerg",
                external_id="big_emerg",
                expediente="EXP-2025-EMERG-99",
                source_scope="local",
                ccaa_code="13",
                organism_id=org_id,
                territory_id="es:ine:mun:28079",
                title="Contrato de emergencia de soporte tecnológico integral",
                contract_type="servicios",
                procedure_type="emergencia",
                is_emergency=1,
                num_offers=1,
                award_amount=180000.0,
                published_at="2025-03-01",
                awarded_at="2025-03-05",
                winner_company_id=comp_a,
                winner_name_raw="Servicios Rápidos Iberia S.L.",
                winner_nif_raw="B11111111",
                source_id="placsp_643",
                ingestion_run_id=run_id,
            )

            # Contract to Company B (for shared director/address cluster)
            loader.upsert_contract(
                contract_id="ctr:test:comp_b_1",
                external_id="comp_b_1",
                expediente="EXP-2025-OPEN-12",
                source_scope="local",
                ccaa_code="13",
                organism_id=org_id,
                territory_id="es:ine:mun:28079",
                title="Consultoría estratégica municipal",
                contract_type="servicios",
                procedure_type="abierto",
                num_offers=3,
                award_amount=90000.0,
                published_at="2025-04-01",
                awarded_at="2025-04-15",
                winner_company_id=comp_b,
                winner_name_raw="Consultora Paralela Norte S.L.",
                winner_nif_raw="B22222222",
                source_id="placsp_643",
                ingestion_run_id=run_id,
            )

            # Contract to dissolved Company C (triggers SQL insolvency/dissolution check)
            loader.upsert_contract(
                contract_id="ctr:test:dissolved_1",
                external_id="dissolved_1",
                expediente="EXP-2025-OBR-77",
                source_scope="local",
                ccaa_code="13",
                organism_id=org_id,
                territory_id="es:ine:mun:28079",
                title="Rehabilitación nave municipal",
                contract_type="obras",
                procedure_type="abierto",
                num_offers=2,
                award_amount=75000.0,
                published_at="2025-04-10",
                awarded_at="2025-04-20",
                winner_company_id=comp_c,
                winner_name_raw="Obras Extinguidas Sur S.A.",
                winner_nif_raw="A33333333",
                source_id="placsp_643",
                ingestion_run_id=run_id,
            )

            # Subsidies: masked high-value subsidy + dual recipient (Company A)
            loader.upsert_subsidy(
                subsidy_id="sub:test:masked_1",
                bdns_convocatoria_id="778899",
                cod_concesion="CONC-2025-01",
                source_scope="ccaa",
                ccaa_code="13",
                organism_id=org_id,
                territory_id="es:ine:mun:28079",
                beneficiary_name_raw="Beneficiario no publicable",
                beneficiary_nif_raw="***1234**",
                is_masked_beneficiary=1,
                title="Subvención directa modernización energética",
                amount=65000.0,
                granted_at="2025-03-15",
                source_id="bdns_api",
                ingestion_run_id=run_id,
            )
            loader.upsert_subsidy(
                subsidy_id="sub:test:dual_a",
                bdns_convocatoria_id="778900",
                cod_concesion="CONC-2025-02",
                source_scope="local",
                ccaa_code="13",
                organism_id=org_id,
                territory_id="es:ine:mun:28079",
                beneficiary_company_id=comp_a,
                beneficiary_name_raw="Servicios Rápidos Iberia S.L.",
                beneficiary_nif_raw="B11111111",
                is_masked_beneficiary=0,
                title="Ayuda contratación digitalización",
                amount=35000.0,
                granted_at="2025-03-20",
                source_id="bdns_api",
                ingestion_run_id=run_id,
            )

            # Weak links so weak_link_high_centrality also triggers
            loader.upsert_entity_link(
                src_type="company",
                src_id=comp_a,
                dst_type="company",
                dst_id=comp_b,
                link_kind="inferred_weak",
                relation_code="shared_director_contractors",
                confidence=0.85,
                hop_count=2,
                path=[{"type": "company", "id": comp_a}, {"type": "person", "id": pers_id}, {"type": "company", "id": comp_b}],
                evidence={"person_id": pers_id},
                created_by="weak_link_engine",
            )
            loader.upsert_entity_link(
                src_type="company",
                src_id=comp_a,
                dst_type="organism",
                dst_id=org_id,
                link_kind="inferred_weak",
                relation_code="revolving_door_official",
                confidence=0.90,
                hop_count=2,
                path=[{"type": "company", "id": comp_a}, {"type": "person", "id": pers_id}, {"type": "organism", "id": org_id}],
                evidence={"person_id": pers_id},
                created_by="weak_link_engine",
            )

        loader.finish_run(run_id, records_read=15, records_upserted=15)
    return {
        "org_id": org_id,
        "comp_a": comp_a,
        "comp_b": comp_b,
        "comp_c": comp_c,
        "pers_id": pers_id,
        "ctr_big": ctr_big,
    }


def test_sandbox_ast_rejects_dangerous_constructs() -> None:
    dangerous_snippets = [
        "import os\nFINDINGS = []",
        "import subprocess\nFINDINGS = []",
        "import duckdb\nFINDINGS = []",
        "import sqlite3\nFINDINGS = []",
        "from sys import exit\nFINDINGS = []",
        "from pathlib import Path\nFINDINGS = []",
        "from . import helper\nFINDINGS = []",
        "from json import *\nFINDINGS = []",
        "f = open('/etc/passwd')\nFINDINGS = []",
        "eval('1+1')\nFINDINGS = []",
        "exec('x=1')\nFINDINGS = []",
        "compile('1', 'x', 'eval')\nFINDINGS = []",
        "x = getattr(object, 'mro')\nFINDINGS = []",
        "x = globals()\nFINDINGS = []",
        "x = ().__class__.__bases__[0].__subclasses__()\nFINDINGS = []",
        "x = __builtins__['open']('/etc/passwd')\nFINDINGS = []",
        "x = builtins['eval']\nFINDINGS = []",
        "s = '__subclasses__'\nFINDINGS = []",
        "d = {}\nx = d['__class__']\nFINDINGS = []",
        "def f():\n    yield 1\ng = f()\nx = g.gi_frame\nFINDINGS = []",
        's = "{0._" + "_globals__[sqlite3]}"\nprint(s.format(query))\nFINDINGS = []',
        's = "{0.__class__}"\nprint(s.format_map({"a": 1}))\nFINDINGS = []',
        'print(str.format("{0}", query))\nFINDINGS = []',
    ]
    for code in dangerous_snippets:
        with pytest.raises(SandboxValidationError):
            validate_python_ast(code)

    # Safe analytical imports + query() pass
    safe_code = """
import json
import math
import statistics
from collections import defaultdict
from datetime import datetime
import re
import itertools
from decimal import Decimal

rows = query("SELECT id FROM contracts LIMIT 5")
FINDINGS = []
"""
    tree = validate_python_ast(safe_code)
    assert tree is not None


def test_sandbox_sql_authorizer_clean_env_timeout_and_schema(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "sandbox.sqlite"
    ids = _populate_test_investigation_db(db_path)

    # Secrets in parent env must NOT leak, and os cannot even be imported
    monkeypatch.setenv("AGORA_LLM_API_KEY", "super-secret-token-should-not-leak")

    # 1. SQL authorizer blocks INSERT / UPDATE / DELETE / ATTACH / PRAGMA in SQL scripts
    for bad_sql in (
        f"INSERT INTO companies (id, name, name_norm, source_id, ingestion_run_id, updated_at) VALUES ('x', 'X', 'X', 'placsp_643', 'r', '2026-01-01')",
        f"UPDATE companies SET name = 'HACKED' WHERE id = '{ids['comp_a']}'",
        f"DELETE FROM contracts WHERE id = '{ids['ctr_big']}'",
        "ATTACH DATABASE ':memory:' AS mem2",
        "PRAGMA table_info(contracts)",
        "DROP TABLE contracts",
    ):
        res = execute_sql_script(bad_sql, db_path, validate_findings=False)
        assert res["exit_code"] != 0
        assert res["error"] is not None

    # 2. SQL authorizer blocks DML/ATTACH/PRAGMA via Python query() helper too
    py_write_attempt = """
rows = query("DELETE FROM contracts")
FINDINGS = []
"""
    res_py_write = execute_python_script(py_write_attempt, db_path)
    assert res_py_write["exit_code"] != 0
    assert "not authorized" in (res_py_write["error"] or "").lower() or "readonly" in (res_py_write["error"] or "").lower()

    # 3. Read-only SELECT + WITH RECURSIVE works cleanly
    py_read_ok = f"""
rows = query("WITH RECURSIVE c(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM c WHERE n < 3) SELECT count(*) AS cnt FROM c")
FINDINGS = [{{
    "title": "Prueba lectura autorizada",
    "pattern_type": "test_pattern",
    "severity": "low",
    "summary": f"CTE count={{rows[0]['cnt']}}",
    "reasoning": "Verificación de lectura",
    "confidence": 0.9,
    "metrics": {{"cnt": rows[0]["cnt"]}},
    "evidence_records": [{{"record_table": "contracts", "record_id": "{ids['ctr_big']}"}}]
}}]
"""
    res_ok = execute_python_script(py_read_ok, db_path)
    assert res_ok["exit_code"] == 0
    assert len(res_ok["findings"]) == 1
    assert res_ok["findings"][0]["metrics"]["cnt"] == 3

    # 4. Timeout enforcement
    res_timeout = execute_python_script("while True:\n    pass", db_path, timeout_seconds=1)
    assert res_timeout["exit_code"] == 124
    assert res_timeout["timed_out"] is True

    with pytest.raises(SandboxTimeoutError):
        execute_python_script("while True:\n    pass", db_path, timeout_seconds=1, strict=True)

    # 5. Output schema validation rejections
    with pytest.raises(SandboxValidationError):
        validate_findings_payload({"not_findings": []})
    with pytest.raises(SandboxValidationError):
        validate_findings_payload([{"title": "T", "pattern_type": "p", "severity": "ultra", "summary": "s", "reasoning": "r", "evidence_records": [{"record_table": "contracts", "record_id": "1"}]}])
    with pytest.raises(SandboxValidationError):
        validate_findings_payload([{"title": "T", "pattern_type": "p", "severity": "high", "summary": "s", "reasoning": "r", "evidence_records": [{"record_table": "sources", "record_id": "placsp_643"}]}])
    with pytest.raises(SandboxValidationError):
        validate_findings_payload([{"title": "T", "pattern_type": "p", "severity": "high", "summary": "s", "reasoning": "r", "evidence_records": []}])


def test_llm_planner_deterministic_focus_and_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "llm.sqlite"
    _populate_test_investigation_db(db_path)

    # Default without keys -> deterministic
    for env_var in ("AGORA_LLM_PROVIDER", "AGORA_LLM_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY"):
        monkeypatch.delenv(env_var, raising=False)
    provider, cred = llm.resolve_llm_provider()
    assert provider == "deterministic"
    assert cred is None

    scripts = llm.generate_investigation_scripts(db_path, prompt="fraccionamiento menores", max_scripts=4)
    assert 1 <= len(scripts) <= 4
    assert scripts[0]["name"] == "contract_splitting_minor"
    assert all(s["generator"] == "deterministic" for s in scripts)
    for s in scripts:
        if s["language"] == "python":
            validate_python_ast(s["code"])

    # If external LLM returns unsafe script (e.g., import os), must fall back cleanly to deterministic_fallback
    monkeypatch.setenv("AGORA_LLM_PROVIDER", "openai")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-fake")
    with patch.object(
        llm,
        "_call_llm_provider",
        return_value=[{"name": "bad_llm", "hypothesis": "h", "language": "python", "code": "import os\nFINDINGS = []"}],
    ):
        fb_scripts = llm.generate_investigation_scripts(db_path, max_scripts=3)
    assert len(fb_scripts) == 3
    assert all(s["generator"] == "deterministic_fallback" for s in fb_scripts)


def test_agent_sweep_emits_verified_alerts_and_rejects_phantoms(tmp_path: Path) -> None:
    db_path = tmp_path / "agents.sqlite"
    ids = _populate_test_investigation_db(db_path)

    # 1. Full deterministic sweep across all populated tables (Python + SQL scripts)
    res = agents.run_agent_sweep(
        db_path,
        trigger="manual",
        investigate=False,
        max_scripts=9,
    )
    assert res["status"] == "success"
    assert res["scripts_generated"] == 9
    assert res["scripts_succeeded"] == 9
    assert res["scripts_failed"] == 0
    assert res["alerts_emitted"] >= 8
    assert res["rejected_findings"] == 0

    con = inv_db.connect(readonly=True, db_path=db_path)
    try:
        run_row = con.execute("SELECT * FROM agent_runs WHERE id = ?", (res["run_id"],)).fetchone()
        assert run_row["status"] == "success"
        assert run_row["alerts_emitted"] == res["alerts_emitted"]

        scripts = con.execute("SELECT * FROM agent_scripts WHERE run_id = ?", (res["run_id"],)).fetchall()
        assert all(s["ast_verified"] == 1 and s["exit_code"] == 0 for s in scripts)
        assert any(s["language"] == "sql" for s in scripts)

        patterns = {
            r["pattern_type"]
            for r in con.execute("SELECT pattern_type FROM investigation_alerts").fetchall()
        }
        assert {
            "contract_splitting",
            "new_company_rapid_award",
            "low_capital_high_award",
            "shared_director_cluster",
            "shared_address_cluster",
            "electoral_contractor_overlap",
            "revolving_door",
            "single_bidder_emergency",
            "weak_link_centrality",
            "masked_subsidy_anomaly",
            "dual_contract_subsidy_recipient",
            "insolvency_or_dissolution_award",
        }.issubset(patterns)

        # Every single evidence record must resolve to a real row in its declared record_table
        ev_rows = con.execute("SELECT record_table, record_id FROM alert_evidence_records").fetchall()
        assert len(ev_rows) > 0
        for ev in ev_rows:
            exists = con.execute(
                f'SELECT 1 FROM "{ev["record_table"]}" WHERE id = ?',
                (ev["record_id"],),
            ).fetchone()
            assert exists is not None, f"Phantom evidence record found: {dict(ev)}"

        # FTS5 alert entries present and distinct
        fts_alerts = con.execute(
            "SELECT count(*) FROM investigation_fts WHERE entity_kind = 'alert'"
        ).fetchone()[0]
        assert fts_alerts == res["alerts_emitted"]
    finally:
        con.close()

    # 2. Phantom-record rejection gate
    phantom_script = {
        "name": "phantom_probe",
        "hypothesis": "Verify phantom record rejection",
        "language": "python",
        "generator": "test",
        "code": f"""
FINDINGS = [
    {{
        "title": "Alerta puramente fantasma",
        "pattern_type": "phantom_test",
        "severity": "high",
        "summary": "Cita un contrato inexistente",
        "reasoning": "Debe ser descartada",
        "confidence": 0.9,
        "evidence_records": [
            {{"record_table": "contracts", "record_id": "ctr:nonexistent:99999"}}
        ],
    }},
    {{
        "title": "Alerta mixta con un registro real",
        "pattern_type": "mixed_test",
        "severity": "medium",
        "summary": "Tiene un registro real y uno fantasma",
        "reasoning": "Solo conserva el real",
        "confidence": 0.8,
        "evidence_records": [
            {{"record_table": "contracts", "record_id": "ctr:nonexistent:88888"}},
            {{"record_table": "companies", "record_id": "{ids['comp_a']}"}},
        ],
    }},
]
""",
    }
    res2 = agents.run_agent_sweep(
        db_path,
        trigger="manual",
        investigate=False,
        scripts_override=[phantom_script],
    )
    assert res2["alerts_emitted"] == 1
    assert res2["rejected_findings"] == 1
    assert res2["rejected_phantom_records"] == 2

    con = inv_db.connect(readonly=True, db_path=db_path)
    try:
        kept_alert = con.execute(
            "SELECT id, title FROM investigation_alerts WHERE id = ?", (res2["alert_ids"][0],)
        ).fetchone()
        assert kept_alert["title"] == "Alerta mixta con un registro real"
        kept_ev = con.execute(
            "SELECT record_table, record_id FROM alert_evidence_records WHERE alert_id = ?",
            (kept_alert["id"],),
        ).fetchall()
        assert [(r["record_table"], r["record_id"]) for r in kept_ev] == [("companies", ids["comp_a"])]
    finally:
        con.close()


def test_web_research_queries_verification_and_error_handling(tmp_path: Path) -> None:
    db_path = tmp_path / "web.sqlite"
    ids = _populate_test_investigation_db(db_path)

    sweep = agents.run_agent_sweep(
        db_path,
        trigger="manual",
        investigate=False,
        max_scripts=1,
        prompt="fraccionamiento menores",
    )
    alert_id = sweep["alert_ids"][0]

    # Mock HTTP transport covering DuckDuckGo search, Wikipedia ES, valid 200 registry/gazette pages, 404, and off-topic 200
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "html.duckduckgo.com" in url:
            html_body = """
            <html><body>
              <a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fwww.boe.es%2Fborme%2Fdias%2F2025%2F01%2F15%2Fpdfs%2FBORME-A-2025-10-28.pdf">BORME Servicios Rápidos Iberia</a>
              <a class="result__a" href="https://contrataciondelestado.es/wps/portal/licitaciones/exp-2025-menor-1">PLACSP Ayuntamiento de Madrid</a>
              <a class="result__a" href="https://example.invalid/missing-page">Missing 404</a>
              <a class="result__a" href="https://example.invalid/unrelated">Unrelated Recipe Blog</a>
            </body></html>
            """
            return httpx.Response(200, text=html_body, headers={"content-type": "text/html; charset=utf-8"})
        if "es.wikipedia.org/w/api.php" in url:
            return httpx.Response(200, json={"query": {"search": []}}, headers={"content-type": "application/json"})
        if "www.boe.es" in url:
            return httpx.Response(
                200,
                text="<html><head><title>BORME - Servicios Rápidos Iberia S.L.</title></head>"
                "<body>Constitución de Servicios Rápidos Iberia S.L. NIF B11111111 en Madrid.</body></html>",
                headers={"content-type": "text/html; charset=utf-8"},
            )
        if "contrataciondelestado.es" in url:
            return httpx.Response(
                200,
                text="<html><head><title>PLACSP - Ayuntamiento de Madrid - Servicios Rápidos Iberia</title></head>"
                "<body>Adjudicación de contratos menores de Ayuntamiento de Madrid a Servicios Rápidos Iberia S.L. (B11111111).</body></html>",
                headers={"content-type": "text/html; charset=utf-8"},
            )
        if "missing-page" in url:
            return httpx.Response(404, text="Not Found", headers={"content-type": "text/html"})
        if "unrelated" in url:
            return httpx.Response(
                200,
                text="<html><head><title>Receta de tortilla</title></head><body>Patatas y huevos sin relación.</body></html>",
                headers={"content-type": "text/html"},
            )
        return httpx.Response(404)

    mock_client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)
    try:
        res = web_research.investigate_alert(db_path, alert_id, max_sources=4, client=mock_client)
    finally:
        mock_client.close()

    assert 2 <= len(res["queries"]) <= 4
    assert res["sources_found"] == 2
    assert res["status"] == "investigated"

    con = inv_db.connect(readonly=True, db_path=db_path)
    try:
        web_rows = con.execute(
            "SELECT * FROM alert_web_sources WHERE alert_id = ? ORDER BY relevance_score DESC",
            (alert_id,),
        ).fetchall()
        assert len(web_rows) == 2
        assert {r["source_kind"] for r in web_rows} == {"gazette", "official_registry"}
        assert all(r["http_status"] == 200 and len(r["content_sha256"]) == 64 for r in web_rows)
        alert_row = con.execute(
            "SELECT status, web_investigation_summary, investigated_at FROM investigation_alerts WHERE id = ?",
            (alert_id,),
        ).fetchone()
        assert alert_row["status"] == "investigated"
        assert alert_row["investigated_at"] is not None
        assert "2 fuente(s)" in alert_row["web_investigation_summary"]
    finally:
        con.close()

    # Network failure / offline search error handling must never crash
    def failing_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("Network unreachable", request=request)

    failing_client = httpx.Client(transport=httpx.MockTransport(failing_handler))
    try:
        res_fail = web_research.investigate_alert(db_path, alert_id, client=failing_client)
    finally:
        failing_client.close()
    assert res_fail["sources_found"] == 0
    assert "sin fuentes externas" in res_fail["web_investigation_summary"]

    # Entity-grounded relevance & Socrata classification checks
    assert web_research._classify_source_kind("analisi.transparenciacatalunya.cat", "https://analisi.transparenciacatalunya.cat/resource/qjue-2pk9.json") == "official_registry"
    enriched = web_research._enrich_bare_socrata_url(
        "https://analisi.transparenciacatalunya.cat/resource/qjue-2pk9.json",
        expediente="EXP-999",
        company_name="PROCLINIC SA",
    )
    assert "codi_d_expedient=EXP-999" in enriched

    low_score = web_research.compute_relevance_score(
        ["ics", "material", "odontologico"],
        "Generic Socrata JSON",
        "ICS - Altre Centre EMPRESA DIFERENTE SL manteniment ascensors",
        "https://analisi.transparenciacatalunya.cat/resource/qjue-2pk9.json",
        identifying_terms=["proclinic", "1101413611"],
        is_direct_registry=True,
    )
    assert low_score < 0.35

    # Legal suffix stripping leaves no trailing comma/dot
    assert web_research.strip_company_legal_suffix("DIAGNOSIS VIRTUAL, S.L.") == "DIAGNOSIS VIRTUAL"
    assert web_research.strip_company_legal_suffix("TURING LOCKE LIVING, S.L.U.") == "TURING LOCKE LIVING"

    # Single-token partial matches on multi-word entities must score <= 0.25 (rejected, never 0.72)
    groups_diag = web_research.extract_identifying_groups(
        {"companies": [{"name": "DIAGNOSIS VIRTUAL, S.L."}]}
    )
    single_tok_boe = web_research.compute_relevance_score(
        ["diagnosis", "virtual"],
        "Real Decreto 1996 sobre diagnosis médica",
        "Texto de decreto de 1996 que solo menciona diagnosis sin relación con la empresa.",
        "https://www.boe.es/buscar/doc.php?id=BOE-A-1996-1234",
        identifying_groups=groups_diag,
        is_direct_registry=True,
    )
    assert single_tok_boe <= 0.25

    groups_turing = web_research.extract_identifying_groups(
        {"companies": [{"name": "Turing Locke Living S.L."}]}
    )
    single_tok_wiki = web_research.compute_relevance_score(
        ["turing", "locke", "living"],
        "The Cost of Living (Lost)",
        "Episodio de televisión sobre John Locke y the cost of living en la isla.",
        "https://es.wikipedia.org/wiki/The_Cost_of_Living_(Lost)",
        identifying_groups=groups_turing,
        is_direct_registry=False,
    )
    assert single_tok_wiki < 0.40

    groups_faes = web_research.extract_identifying_groups(
        {"companies": [{"name": "FAES FARMA, S.A."}]}
    )
    exact_wiki = web_research.compute_relevance_score(
        ["faes", "farma"],
        "Faes Farma - Wikipedia",
        "Faes Farma es una compañía farmacéutica española con sede en Bizkaia.",
        "https://es.wikipedia.org/wiki/Faes_Farma",
        identifying_groups=groups_faes,
        is_direct_registry=False,
    )
    assert exact_wiki >= 0.40

    # Exact multi-word phrase match passes with >= 0.72 on direct registry
    exact_phrase_boe = web_research.compute_relevance_score(
        ["diagnosis", "virtual"],
        "Anuncio adjudicación Diagnosis Virtual",
        "Se adjudica el contrato a DIAGNOSIS VIRTUAL S.L. por importe de 14.000 euros.",
        "https://www.boe.es/buscar/doc.php?id=BOE-B-2025-999",
        identifying_groups=groups_diag,
        is_direct_registry=True,
    )
    assert exact_phrase_boe >= 0.72

    # Empty JSON collection `[]` is rejected cleanly
    assert web_research._extract_title_and_text(b"[]", "application/json", "https://example.invalid/x.json")[2] is True

    # BOE buscador mock resolves BOE doc URLs and scores entity match cleanly
    def boe_handler(request: httpx.Request) -> httpx.Response:
        u = str(request.url)
        if "boe.es/buscar/boe.php" in u:
            return httpx.Response(
                200,
                text='<a href="../buscar/doc.php?id=BOE-B-2025-12345">Anuncio licitacion</a>',
                headers={"content-type": "text/html"},
            )
        if "BOE-B-2025-12345" in u:
            return httpx.Response(
                200,
                text="<html><head><title>BOE-B-2025-12345 Ayuntamiento de Madrid</title></head>"
                "<body>Adjudicación a Servicios Rápidos Iberia S.L. NIF B11111111.</body></html>",
                headers={"content-type": "text/html"},
            )
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(boe_handler), follow_redirects=True) as boe_c:
        res_boe = web_research.investigate_alert(db_path, alert_id, max_sources=3, client=boe_c)
    assert res_boe["sources_found"] >= 1
    assert any(s["domain"] == "www.boe.es" and s["source_kind"] == "gazette" for s in res_boe["sources"])


def test_scheduler_and_cli_execution(tmp_path: Path) -> None:
    db_path = tmp_path / "sched.sqlite"
    _populate_test_investigation_db(db_path)

    con = inv_db.connect(readonly=False, db_path=db_path)
    try:
        seeded = scheduler.seed_default_schedules(con)
        assert seeded == 3
        # Disable ingest_and_link for isolated unit test so we don't hit live internet
        with con:
            con.execute("UPDATE scheduled_jobs SET enabled = 0 WHERE id = 'sched:ingest_and_link'")
    finally:
        con.close()

    def ok_web_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "html.duckduckgo.com" in url:
            return httpx.Response(
                200,
                text='<a class="result__a" href="https://www.boe.es/diario_boe/txt.php?id=BOE-A-2025-1">BOE</a>',
                headers={"content-type": "text/html"},
            )
        if "www.boe.es" in url:
            return httpx.Response(
                200,
                text="<html><head><title>BOE Servicios Rápidos Iberia Madrid</title></head>"
                "<body>Ayuntamiento de Madrid Servicios Rápidos Iberia S.L. B11111111</body></html>",
                headers={"content-type": "text/html"},
            )
        return httpx.Response(200, json={"query": {"search": []}}, headers={"content-type": "application/json"})

    mock_client = httpx.Client(transport=httpx.MockTransport(ok_web_handler), follow_redirects=True)
    try:
        now = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(minutes=1)
        executed = scheduler.run_due_jobs(db_path, now=now, web_client=mock_client)
        assert {e["job_id"] for e in executed} == {"sched:agent_sweep", "sched:investigate_pending"}
        assert all(e["status"] == "success" for e in executed)

        # Immediately calling run_due_jobs again at the same timestamp skips them (not due yet)
        executed_again = scheduler.run_due_jobs(db_path, now=now, web_client=mock_client)
        assert executed_again == []
    finally:
        mock_client.close()

    con = inv_db.connect(readonly=True, db_path=db_path)
    try:
        jobs = con.execute("SELECT * FROM scheduled_jobs WHERE enabled = 1").fetchall()
        assert all(j["last_status"] == "success" and j["last_run_at"] is not None for j in jobs)
    finally:
        con.close()

    # Async InvestigationScheduler lifecycle
    async def _exercise_async_sched() -> None:
        sched = scheduler.InvestigationScheduler(db_path=db_path, poll_interval_seconds=60.0)
        await sched.start()
        assert sched.is_running is True
        res = await sched.run_once(force=False)
        assert res == []
        await sched.stop()
        assert sched.is_running is False

    asyncio.run(_exercise_async_sched())

    # CLI smoke checks (init-db, link, run-agents, schedule-list, pipeline entrypoints)
    cli_db = tmp_path / "cli_inv.sqlite"
    assert cli.main(["init-db", "--db", str(cli_db), "--no-territories"]) == 0
    assert cli.main(["schedule-list", "--db", str(cli_db)]) == 0
    assert cli.main(["run-agents", "--db", str(cli_db), "--no-investigate", "--max-scripts", "2"]) == 0

    # Verify `cli.py link` runs rebuild_links + discover_weak_links cleanly on populated DB
    assert cli.main(["link", "--db", str(db_path)]) == 0
    con_link = inv_db.connect(readonly=True, db_path=db_path)
    try:
        link_kinds = {
            r["link_kind"]
            for r in con_link.execute("SELECT DISTINCT link_kind FROM entity_links").fetchall()
        }
        assert link_kinds == {"direct", "inferred_weak"}
    finally:
        con_link.close()

    # Verify all 5 _PIPELINE_MODULES resolve to callable entrypoints
    import importlib

    cli._ensure_pipelines_on_path()
    for key, (mod_name, fn_name) in cli._PIPELINE_MODULES.items():
        mod = importlib.import_module(mod_name)
        fn = getattr(mod, "run", None) or getattr(mod, fn_name, None)
        assert callable(fn), f"Pipeline {key} ({mod_name}.{fn_name}) is not callable"
