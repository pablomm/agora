"""Integration tests for Milestone M5: Investigation REST API, MCP tools, CORS & scheduler."""

from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

REPO = Path(__file__).resolve().parents[2]
PIPELINES_DIR = REPO / "pipelines"
if str(PIPELINES_DIR) not in sys.path:
    sys.path.insert(0, str(PIPELINES_DIR))

from agora_api import main as api_main  # noqa: E402
from agora_api.investigation import agents, linker, weak_links  # noqa: E402
from agora_api.mcp import server as mcp_tools  # noqa: E402
from common.db_loader import InvestigationLoader  # noqa: E402


def _seed_investigation_db(db_path: Path) -> dict[str, str]:
    """Populate an isolated temporary investigation.sqlite with rich multi-domain records."""
    with InvestigationLoader(db_path=db_path, sync_territories_if_empty=False) as loader:
        with loader.con:
            loader.con.executemany(
                """
                INSERT OR IGNORE INTO territories (id, level, code, name, parent_id, ccaa_code, province_code, nuts_code)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    ("es:country:es", "country", "ES", "España", None, None, None, "ES"),
                    ("es:ine:ccaa:13", "autonomous_community", "13", "Madrid, Comunidad de", "es:country:es", "13", None, "ES30"),
                    ("es:ine:ccaa:09", "autonomous_community", "09", "Cataluña", "es:country:es", "09", None, "ES51"),
                    ("es:ine:prov:28", "province", "28", "Madrid", "es:ine:ccaa:13", "13", "28", "ES300"),
                    ("es:ine:mun:28079", "municipality", "28079", "Madrid", "es:ine:prov:28", "13", "28", None),
                ],
            )

        run_id = loader.start_run("placsp_643", "m5_api_seed", raw_sha256="a" * 64)
        with loader.con:
            org_id = loader.upsert_organism(
                name="Ayuntamiento de Madrid",
                dir3_code="L01280796",
                nif="P2807900B",
                municipality_code="28079",
                source_id="bquant_municipios",
                ingestion_run_id=run_id,
            )
            org_cat = loader.upsert_organism(
                name="Generalitat de Catalunya",
                dir3_code="A09000001",
                nif="S0811001G",
                ccaa_code="09",
                admin_level="ccaa",
                source_id="cat_pscp",
                ingestion_run_id=run_id,
            )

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
            comp_b = loader.upsert_company(
                name="Consultora Paralela Norte S.L.",
                nif="B22222222",
                province_code="28",
                domicilio="C/ Mayor 42, Madrid",
                constitution_date="2020-03-01",
                capital_euros=120000.0,
                status="active",
                source_id="borme_api",
                ingestion_run_id=run_id,
            )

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
                borme_date="2022-05-15",
                source_id="borme_api",
                ingestion_run_id=run_id,
            )

            cand_id = loader.upsert_electoral_candidacy(
                election_type="municipales",
                election_date="2023-05-28",
                year=2023,
                territory_id="es:ine:mun:28079",
                constituency_name="Madrid",
                party_code="P1",
                party_name="Agrupación Cívica Madrid",
                person_id=pers_id,
                candidate_name_raw="Elena Martín Vázquez",
                position_order=3,
                elected=1,
                source_id="infoelectoral",
                ingestion_run_id=run_id,
            )

            off_id = loader.upsert_public_official(
                person_id=pers_id,
                full_name_raw="Elena Martín Vázquez",
                role_title="Directora General de Contratación",
                role_category="alto_cargo",
                organism_id=org_id,
                territory_id="es:ine:mun:28079",
                start_date="2023-06-20",
                end_date="2024-11-30",
                is_active=0,
                annual_remuneration=78500.0,
                post_cessation_activity="Consultoría privada",
                source_id="boe_api",
                ingestion_run_id=run_id,
            )

            # 4 minor contracts for splitting cluster + 1 large contract with tender document
            contract_ids: list[str] = []
            for idx in range(1, 5):
                cid = loader.upsert_contract(
                    contract_id=f"ctr:placsp:M5-MIN-{idx}",
                    external_id=f"M5-MIN-{idx}",
                    expediente=f"EXP-2025-MIN-00{idx}",
                    source_scope="local",
                    ccaa_code="13",
                    organism_id=org_id,
                    territory_id="es:ine:mun:28079",
                    title=f"Suministro informático lote {idx}",
                    contract_type="suministros",
                    procedure_type="menor",
                    estimated_value=4500.0,
                    award_amount=4400.0,
                    is_minor_contract=1,
                    published_at=f"2025-02-0{idx}",
                    awarded_at=f"2025-02-1{idx}",
                    winner_company_id=comp_a,
                    winner_name_raw="Servicios Rápidos Iberia S.L.",
                    winner_nif_raw="B11111111",
                    source_url=f"https://contrataciondelestado.es/wps/poc/M5-MIN-{idx}",
                    source_id="placsp_643",
                    ingestion_run_id=run_id,
                )
                contract_ids.append(cid)

            big_ctr = loader.upsert_contract(
                contract_id="ctr:cat:M5-BIG-1",
                external_id="M5-BIG-1",
                expediente="EXP-2025-BIG-001",
                source_scope="ccaa",
                ccaa_code="09",
                organism_id=org_cat,
                territory_id="es:ine:ccaa:09",
                title="Plataforma analítica autonómica",
                contract_type="servicios",
                procedure_type="abierto",
                estimated_value=140000.0,
                award_amount=135000.0,
                is_minor_contract=0,
                published_at="2025-03-01",
                awarded_at="2025-04-01",
                winner_company_id=comp_a,
                winner_name_raw="Servicios Rápidos Iberia S.L.",
                winner_nif_raw="B11111111",
                source_id="cat_pscp",
                ingestion_run_id=run_id,
            )
            loader.upsert_tender_document(
                contract_id=big_ctr,
                doc_type="PCAP",
                title="Pliego de Cláusulas Administrativas Particulares",
                document_url="https://contractaciopublica.cat/docs/pcap-001.pdf",
                mime_type="application/pdf",
                published_at="2025-03-01",
                extracted_text_summary="Criterios de solvencia técnica y puntuación subjetiva 40%",
                clauses_json=json.dumps({"subjective_weight": 40, "objective_weight": 60}),
                source_id="cat_pscp",
                ingestion_run_id=run_id,
            )

            sub_masked = loader.upsert_subsidy(
                subsidy_id="sub:raisc:CONC-RAISC-1",
                bdns_convocatoria_id="801234",
                cod_concesion="CONC-RAISC-1",
                source_scope="ccaa",
                ccaa_code="09",
                organism_id=org_cat,
                territory_id="es:ine:ccaa:09",
                beneficiary_name_raw="Benef. no publicable",
                beneficiary_nif_raw="***1111**",
                is_masked_beneficiary=1,
                title="Ayuda innovación digital PYME",
                amount=25000.0,
                granted_at="2025-02-20",
                source_id="cat_raisc",
                ingestion_run_id=run_id,
            )
            sub_clear = loader.upsert_subsidy(
                subsidy_id="sub:bdns:CONC-BDNS-1",
                bdns_convocatoria_id="801234",
                cod_concesion="CONC-BDNS-1",
                source_scope="state",
                ccaa_code="13",
                organism_id=org_id,
                territory_id="es:ine:mun:28079",
                beneficiary_company_id=comp_a,
                beneficiary_name_raw="Servicios Rápidos Iberia S.L.",
                beneficiary_nif_raw="B11111111",
                is_masked_beneficiary=0,
                title="Ayuda innovación digital PYME",
                amount=25000.0,
                granted_at="2025-02-21",
                source_id="bdns_api",
                ingestion_run_id=run_id,
            )

            boe_ev = loader.upsert_boe_event(
                event_id="boe:BOE-A-2025-99999",
                boe_id="BOE-A-2025-99999",
                gazette="BOE",
                section="II.A",
                published_at="2025-01-15",
                title="Resolución de nombramiento de alto cargo en Madrid",
                department_name="Ayuntamiento de Madrid",
                organism_id=org_id,
                territory_id="es:ine:mun:28079",
                event_type="nombramiento",
                summary_text="Nombramiento de Elena Martín Vázquez",
                source_url="https://www.boe.es/diario_boe/txt.php?id=BOE-A-2025-99999",
                source_id="boe_api",
                ingestion_run_id=run_id,
            )

            # Alias entry for dossier test
            loader.con.execute(
                """
                INSERT OR IGNORE INTO entity_aliases (
                    id, entity_kind, entity_id, alias_name, alias_norm,
                    identifier_type, identifier_value, source_id, confidence
                ) VALUES ('al:test:1', 'company', ?, 'SERVICIOS RAPIDOS IBERIA SL', 'SERVICIOS RAPIDOS IBERIA', 'NIF', 'B11111111', 'borme_api', 1.0)
                """,
                (comp_a,),
            )

        loader.finish_run(run_id, records_read=12, records_upserted=12)

    linker.rebuild_links(db_path)
    weak_links.discover_weak_links(db_path)

    return {
        "org_id": org_id,
        "org_cat": org_cat,
        "comp_a": comp_a,
        "comp_b": comp_b,
        "pers_id": pers_id,
        "big_ctr": big_ctr,
        "minor_ctr": contract_ids[0],
        "sub_masked": sub_masked,
        "sub_clear": sub_clear,
        "boe_ev": boe_ev,
        "cand_id": cand_id,
        "off_id": off_id,
    }


def _mock_web_transport() -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "duckduckgo.com/html" in url:
            html_body = (
                '<html><body>'
                '<a class="result__a" href="https://www.boe.es/diario_boe/txt.php?id=BOE-A-2025-99999">BOE Registro Servicios Rápidos Iberia</a>'
                '<a class="result__a" href="https://www.contrataciondelestado.es/portal/expediente-1">PLACSP Ayuntamiento de Madrid</a>'
                '</body></html>'
            )
            return httpx.Response(200, text=html_body, headers={"content-type": "text/html"})
        if "es.wikipedia.org" in url:
            return httpx.Response(200, json={"query": {"search": []}})
        if "boe.es" in url:
            return httpx.Response(
                200,
                text="<html><title>BOE Servicios Rápidos Iberia S.L.</title><body>Servicios Rápidos Iberia S.L. B11111111 Ayuntamiento de Madrid</body></html>",
                headers={"content-type": "text/html"},
            )
        return httpx.Response(
            200,
            text="<html><title>Contratación Pública Madrid</title><body>Servicios Rápidos Iberia S.L. B11111111 contrato Ayuntamiento de Madrid</body></html>",
            headers={"content-type": "text/html"},
        )

    return httpx.MockTransport(handler)


def test_missing_db_graceful_defaults(client, monkeypatch, tmp_path):
    missing_db = tmp_path / "does_not_exist.sqlite"
    monkeypatch.setenv("AGORA_INVESTIGATION_DB", str(missing_db))

    summary = client.get("/investigation/summary")
    assert summary.status_code == 200
    sbody = summary.json()
    assert sbody["db_exists"] is False
    assert sbody["counts"]["contracts"] == 0
    assert sbody["counts"]["alerts_total"] == 0

    cov = client.get("/investigation/coverage")
    assert cov.status_code == 200
    cbody = cov.json()
    assert len(cbody["territorial_coverage"]) == 19
    assert cbody["sources"] == []

    # Map territory summary ALWAYS returns HTTP 200 even when DB does not exist
    terr = client.get("/investigation/territories/es:ine:mun:28079/summary")
    assert terr.status_code == 200
    assert terr.json()["found"] is False
    assert terr.json()["counts"]["contracts"] == 0

    assert client.get("/investigation/search", params={"q": "Madrid"}).json() == {"items": [], "total": 0}
    assert client.get("/investigation/contracts").json()["total"] == 0
    assert client.get("/investigation/alerts").json()["total"] == 0
    assert client.get("/investigation/entities/company/missing").status_code == 404


def test_cors_allows_investigation_methods(client):
    resp = client.options(
        "/investigation/agents/run",
        headers={
            "Origin": "http://localhost:5173",
            "Access-Control-Request-Method": "PATCH",
        },
    )
    assert resp.status_code == 200
    allowed = {m.strip().upper() for m in resp.headers.get("access-control-allow-methods", "").split(",")}
    assert {"GET", "HEAD", "POST", "PATCH", "DELETE", "OPTIONS"} <= allowed


def test_rest_exploration_endpoints_and_dossiers(client, monkeypatch, tmp_path):
    db_path = tmp_path / "inv_api.sqlite"
    seeded = _seed_investigation_db(db_path)
    monkeypatch.setenv("AGORA_INVESTIGATION_DB", str(db_path))

    # Summary & Coverage
    summary = client.get("/investigation/summary").json()
    assert summary["db_exists"] is True
    assert summary["counts"]["contracts"] == 5
    assert summary["counts"]["tender_documents"] == 1
    assert summary["counts"]["subsidies"] == 2
    assert summary["counts"]["electoral_candidacies"] == 1
    assert summary["counts"]["public_officials"] == 1
    assert summary["counts"]["entity_links_direct"] > 0
    assert summary["counts"]["entity_links_weak"] > 0

    cov = client.get("/investigation/coverage").json()
    assert len(cov["territorial_coverage"]) == 19
    by_ccaa = {c["ccaa_code"]: c for c in cov["territorial_coverage"]}
    assert by_ccaa["13"]["procurement_count"] == 4
    assert by_ccaa["09"]["procurement_count"] == 1
    assert len(cov["recent_runs"]) >= 1

    # Search (including accent/punctuation edge cases & CCAA filter)
    sr1 = client.get("/investigation/search", params={"q": "Servicios Rapidos Iberia!"}).json()
    assert sr1["total"] >= 1
    assert any(it["entity_id"] == seeded["comp_a"] for it in sr1["items"])

    sr_punct = client.get("/investigation/search", params={"q": "---***"}).json()
    assert sr_punct["total"] == 0

    sr_ccaa = client.get("/investigation/search", params={"q": "Catalunya", "kind": "organism", "ccaa": "09"}).json()
    assert any(it["entity_id"] == seeded["org_cat"] for it in sr_ccaa["items"])

    # Contracts list & detail
    ctrs = client.get("/investigation/contracts", params={"minor_only": True, "year": 2025, "ccaa": "13"}).json()
    assert ctrs["total"] == 4
    cdetail = client.get(f"/investigation/contracts/{seeded['big_ctr']}").json()
    assert cdetail["contract"]["id"] == seeded["big_ctr"]
    assert cdetail["organism"]["id"] == seeded["org_cat"]
    assert cdetail["winner_company"]["id"] == seeded["comp_a"]
    assert len(cdetail["documents"]) == 1
    assert cdetail["documents"][0]["clauses"]["subjective_weight"] == 40
    assert client.get("/investigation/contracts/ctr:nope").status_code == 404

    # Subsidies, BOE, Companies, Organisms, Electoral, Officials
    subs = client.get("/investigation/subsidies", params={"masked_only": True}).json()
    assert subs["total"] == 1 and subs["items"][0]["id"] == seeded["sub_masked"]

    boe = client.get("/investigation/boe", params={"gazette": "BOE", "event_type": "nombramiento"}).json()
    assert boe["total"] == 1 and boe["items"][0]["id"] == seeded["boe_ev"]

    comps = client.get("/investigation/companies", params={"q": "Iberia", "status": "active"}).json()
    assert comps["total"] == 1 and comps["items"][0]["contracts_count"] == 5

    orgs = client.get("/investigation/organisms", params={"ccaa": "09"}).json()
    assert orgs["total"] == 1 and orgs["items"][0]["id"] == seeded["org_cat"]

    elec = client.get("/investigation/electoral", params={"election_type": "municipales", "year": 2023}).json()
    assert elec["total"] == 1 and elec["items"][0]["person_id"] == seeded["pers_id"]

    offs = client.get("/investigation/officials", params={"category": "alto_cargo", "active_only": False}).json()
    assert offs["total"] == 1 and offs["items"][0]["person_id"] == seeded["pers_id"]

    # Entity dossiers (company, person, organism, territory + aliases + src_label/dst_label + person_name)
    comp_dossier = client.get(f"/investigation/entities/empresa/{seeded['comp_a']}").json()
    assert comp_dossier["kind"] == "company"
    assert len(comp_dossier["aliases"]) >= 1
    assert len(comp_dossier["direct_links"]) > 0
    assert len(comp_dossier["inferred_weak_links"]) > 0
    assert all("src_label" in lk and "dst_label" in lk for lk in comp_dossier["direct_links"])
    assert all("src_label" in lk and "dst_label" in lk for lk in comp_dossier["inferred_weak_links"])
    assert len(comp_dossier["contracts"]) == 5
    assert len(comp_dossier["company_roles"]) == 1
    assert comp_dossier["company_roles"][0]["person_name"] == "Elena Martín Vázquez"

    pers_dossier = client.get(f"/investigation/entities/person/{seeded['pers_id']}").json()
    assert len(pers_dossier["electoral_candidacies"]) == 1
    assert len(pers_dossier["public_officials"]) == 1
    assert len(pers_dossier["company_roles"]) == 2

    terr_dossier = client.get("/investigation/entities/territory/es:ine:ccaa:13").json()
    assert terr_dossier["kind"] == "territory"
    assert len(terr_dossier["contracts"]) == 4

    # Fact-record dossiers (contract, subsidy, boe_event, electoral_candidacy, public_official)
    ctr_dossier = client.get(f"/investigation/entities/contract/{seeded['big_ctr']}").json()
    assert ctr_dossier["kind"] == "contract"
    assert ctr_dossier["entity"]["id"] == seeded["big_ctr"]
    assert len(ctr_dossier["documents"]) == 1
    assert len(ctr_dossier["direct_links"]) > 0

    sub_dossier = client.get(f"/investigation/entities/subsidy/{seeded['sub_clear']}").json()
    assert sub_dossier["kind"] == "subsidy"
    assert sub_dossier["entity"]["id"] == seeded["sub_clear"]
    assert len(sub_dossier["subsidies"]) == 1

    boe_dossier = client.get(f"/investigation/entities/boe_event/{seeded['boe_ev']}").json()
    assert boe_dossier["kind"] == "boe_event"
    assert boe_dossier["entity"]["id"] == seeded["boe_ev"]

    cand_dossier = client.get(f"/investigation/entities/electoral_candidacy/{seeded['cand_id']}").json()
    assert cand_dossier["kind"] == "electoral_candidacy"
    assert cand_dossier["entity"]["id"] == seeded["cand_id"]
    assert len(cand_dossier["electoral_candidacies"]) == 1

    off_dossier = client.get(f"/investigation/entities/public_official/{seeded['off_id']}").json()
    assert off_dossier["kind"] == "public_official"
    assert off_dossier["entity"]["id"] == seeded["off_id"]
    assert len(off_dossier["public_officials"]) == 1

    assert client.get("/investigation/entities/company/comp:missing").status_code == 404
    assert client.get("/investigation/entities/contract/ctr:missing").status_code == 404
    assert client.get("/investigation/entities/unknown_kind/123").status_code == 400

    # Territory summary (found and not found -> always 200)
    ts_found = client.get("/investigation/territories/es:ine:mun:28079/summary")
    assert ts_found.status_code == 200
    assert ts_found.json()["found"] is True
    assert ts_found.json()["counts"]["contracts"] == 4

    ts_missing = client.get("/investigation/territories/es:ine:mun:99999/summary")
    assert ts_missing.status_code == 200
    assert ts_missing.json()["found"] is False

    # Graph exploration
    graph = client.get(
        "/investigation/links/explore",
        params={"node_type": "company", "node_id": seeded["comp_a"], "max_hops": 2, "include_inferred": True},
    ).json()
    assert graph["found"] is True
    assert any(e["link_kind"] == "inferred_weak" for e in graph["edges"])
    assert any(e["link_kind"] == "direct" for e in graph["edges"])


def test_agent_runs_alerts_web_research_and_schedules(client, monkeypatch, tmp_path):
    db_path = tmp_path / "inv_agents_api.sqlite"
    _seed_investigation_db(db_path)
    monkeypatch.setenv("AGORA_INVESTIGATION_DB", str(db_path))
    monkeypatch.setenv("AGORA_LLM_PROVIDER", "deterministic")

    transport = _mock_web_transport()
    real_client = httpx.Client

    def _patched_client(*args, **kwargs):
        kwargs["transport"] = transport
        return real_client(*args, **kwargs)

    with patch("agora_api.investigation.web_research.httpx.Client", side_effect=_patched_client):
        # 1. Synchronous bounded agent run
        run_resp = client.post(
            "/investigation/agents/run",
            json={
                "prompt": "Detectar fraccionamiento y puertas giratorias",
                "investigate": True,
                "async_run": False,
                "max_scripts": 4,
                "max_alerts_to_investigate": 2,
            },
        )
        assert run_resp.status_code == 200
        run_data = run_resp.json()
        assert run_data["status"] == "success"
        assert run_data["alerts_emitted"] >= 1

        # 2. List & detail runs
        runs = client.get("/investigation/runs").json()
        assert runs["total"] >= 1
        run_detail = client.get(f"/investigation/runs/{run_data['run_id']}").json()
        assert run_detail["run"]["id"] == run_data["run_id"]
        assert len(run_detail["scripts"]) >= 1
        assert len(run_detail["alerts"]) >= 1

        # 3. Alerts list & detail
        alerts = client.get("/investigation/alerts").json()
        assert alerts["total"] >= 1
        first_alert_id = alerts["items"][0]["id"]

        detail = client.get(f"/investigation/alerts/{first_alert_id}").json()
        assert detail["alert"]["id"] == first_alert_id
        assert detail["script"] is not None
        assert len(detail["evidence_records"]) >= 1
        assert all(ev["exists_in_db"] is True for ev in detail["evidence_records"])
        assert isinstance(detail["evidence_records"][0]["snapshot"], dict)

        # 4. On-demand investigate endpoint
        inv_resp = client.post(
            f"/investigation/alerts/{first_alert_id}/investigate",
            json={"max_sources": 3},
        )
        assert inv_resp.status_code == 200
        assert inv_resp.json()["sources_found"] >= 1

        detail_after = client.get(f"/investigation/alerts/{first_alert_id}").json()
        assert len(detail_after["web_sources"]) >= 1
        assert all(ws["http_status"] == 200 for ws in detail_after["web_sources"])

        # 5. PATCH alert status
        patch_resp = client.patch(
            f"/investigation/alerts/{first_alert_id}",
            json={"status": "confirmed"},
        )
        assert patch_resp.status_code == 200
        assert patch_resp.json()["status"] == "confirmed"
        assert client.patch(f"/investigation/alerts/{first_alert_id}", json={"status": "bogus"}).status_code == 400
        assert client.patch("/investigation/alerts/alert:nope", json={"status": "confirmed"}).status_code == 404

        # 6. Async agent run + polling until complete
        async_resp = client.post(
            "/investigation/agents/run",
            json={
                "investigate": False,
                "async_run": True,
                "max_scripts": 2,
                "max_alerts_to_investigate": 0,
            },
        )
        assert async_resp.status_code == 200
        async_body = async_resp.json()
        assert async_body["async_run"] is True
        async_run_id = async_body["run_id"]
        assert async_run_id

        final_status = None
        for _ in range(100):
            polled = client.get(f"/investigation/runs/{async_run_id}").json()
            final_status = polled["run"]["status"]
            if final_status != "running":
                break
            time.sleep(0.05)
        assert final_status == "success"

    # 7. Schedule CRUD
    created_sched = client.post(
        "/investigation/schedules",
        json={
            "name": "Barrido nocturno",
            "job_type": "agent_sweep",
            "interval_minutes": 180,
            "config": {"investigate": False},
            "enabled": True,
        },
    )
    assert created_sched.status_code == 200
    sched_id = created_sched.json()["id"]
    assert created_sched.json()["enabled"] is True

    scheds = client.get("/investigation/schedules").json()
    assert any(s["id"] == sched_id for s in scheds["items"])

    patched_sched = client.patch(
        f"/investigation/schedules/{sched_id}",
        json={"enabled": False, "interval_minutes": 240},
    )
    assert patched_sched.status_code == 200
    assert patched_sched.json()["enabled"] is False
    assert patched_sched.json()["interval_minutes"] == 240

    run_now_sched = client.patch(
        f"/investigation/schedules/{sched_id}",
        json={"run_now": True},
    )
    assert run_now_sched.status_code == 200
    rn_body = run_now_sched.json()
    assert rn_body["last_status"] == "success"
    assert rn_body["last_run_at"] is not None
    assert rn_body["execution_result"]["status"] == "success"

    assert client.patch("/investigation/schedules/sched:missing", json={"enabled": False}).status_code == 404


def test_mcp_investigation_tools(monkeypatch, tmp_path):
    db_path = tmp_path / "inv_mcp.sqlite"
    seeded = _seed_investigation_db(db_path)
    monkeypatch.setenv("AGORA_INVESTIGATION_DB", str(db_path))
    monkeypatch.setenv("AGORA_LLM_PROVIDER", "deterministic")

    # Verify all 7 investigative tools + 12 original tools are registered on MCPServer
    registered = {t.name for t in mcp_tools.server._tool_manager.list_tools()}
    assert {
        "search_investigation",
        "get_investigation_dossier",
        "explore_weak_links",
        "list_investigation_alerts",
        "get_alert_detail",
        "run_investigation_agents",
        "investigate_alert_online",
    } <= registered
    assert len(registered) == 19

    # 1. search_investigation
    sr = mcp_tools.search_investigation("Iberia")
    assert sr["total"] >= 1

    # 2. get_investigation_dossier
    dossier = mcp_tools.get_investigation_dossier("company", seeded["comp_a"])
    assert dossier["id"] == seeded["comp_a"]
    assert len(dossier["inferred_weak_links"]) >= 1

    # 3. explore_weak_links
    graph = mcp_tools.explore_weak_links("company", seeded["comp_a"], max_hops=2, include_inferred=True)
    assert graph["found"] is True
    assert len(graph["edges"]) >= 1

    # 4-7. run_investigation_agents, list_investigation_alerts, get_alert_detail, investigate_alert_online
    transport = _mock_web_transport()
    real_client = httpx.Client

    def _patched_client(*args, **kwargs):
        kwargs["transport"] = transport
        return real_client(*args, **kwargs)

    with patch("agora_api.investigation.web_research.httpx.Client", side_effect=_patched_client):
        run_res = mcp_tools.run_investigation_agents(prompt="Contratos menores y cargos", investigate=False)
        assert run_res["alerts_emitted"] >= 1

        alerts_res = mcp_tools.list_investigation_alerts()
        assert alerts_res["total"] >= 1
        aid = alerts_res["items"][0]["id"]

        inv_res = mcp_tools.investigate_alert_online(aid)
        assert inv_res["sources_found"] >= 1

        detail_res = mcp_tools.get_alert_detail(aid)
        assert detail_res["alert"]["id"] == aid
        assert len(detail_res["web_sources"]) >= 1
        assert all(ev["exists_in_db"] is True for ev in detail_res["evidence_records"])


def test_scheduler_env_gate(monkeypatch):
    monkeypatch.delenv("AGORA_SCHEDULER_ENABLED", raising=False)
    assert api_main._should_start_scheduler() is False
    monkeypatch.setenv("AGORA_SCHEDULER_ENABLED", "1")
    assert api_main._should_start_scheduler() is True
    monkeypatch.setenv("AGORA_SCHEDULER_ENABLED", "false")
    assert api_main._should_start_scheduler() is False


def test_slash_encoded_ids_in_routes(client, monkeypatch, tmp_path):
    db_path = tmp_path / "inv_slash.sqlite"
    seeded = _seed_investigation_db(db_path)
    slash_ctr_id = "ctr:valencia_proc:2024/237"
    slash_alert_id = "alert:valencia/2024/1"

    with InvestigationLoader(db_path=db_path, sync_territories_if_empty=False) as loader:
        run_id = loader.start_run("valencia_proc", "m5_slash_seed", raw_sha256="b" * 64)
        with loader.con:
            loader.upsert_contract(
                contract_id=slash_ctr_id,
                external_id="2024/237",
                expediente="2024/237",
                source_scope="ccaa",
                ccaa_code="10",
                organism_id=seeded["org_id"],
                title="Contrato autonómico con barra en ID",
                contract_type="servicios",
                procedure_type="abierto",
                award_amount=42000.0,
                winner_company_id=seeded["comp_a"],
                source_id="valencia_proc",
                ingestion_run_id=run_id,
            )
            loader.con.execute(
                """
                INSERT INTO agent_runs (id, trigger, status, started_at)
                VALUES ('arun:slash/1', 'cli', 'success', '2026-01-01T00:00:00+00:00')
                """
            )
            loader.con.execute(
                """
                INSERT INTO agent_scripts (id, run_id, name, hypothesis, language, code, ast_verified, generator, created_at)
                VALUES ('scr:slash/1', 'arun:slash/1', 'slash', 'slash', 'sql', 'SELECT 1', 1, 'deterministic', '2026-01-01T00:00:00+00:00')
                """
            )
            loader.con.execute(
                """
                INSERT INTO investigation_alerts (
                    id, run_id, script_id, title, pattern_type, severity, status,
                    summary, reasoning, query_or_script_ref, metrics_json, confidence, created_at
                ) VALUES (
                    ?, 'arun:slash/1', 'scr:slash/1', 'Alerta con barra', 'contract_splitting',
                    'medium', 'new', 'Resumen', 'Motivo', 'scr:slash/1', '{}', 0.8, '2026-01-01T00:00:00+00:00'
                )
                """,
                (slash_alert_id,),
            )
            loader.con.execute(
                """
                INSERT INTO alert_evidence_records (
                    id, alert_id, record_table, record_id, entity_type, entity_id, role_in_alert, snapshot_json
                ) VALUES ('ev:slash1', ?, 'contracts', ?, 'contract', ?, 'evidence', '{}')
                """,
                (slash_alert_id, slash_ctr_id, slash_ctr_id),
            )
        loader.finish_run(run_id, records_read=1, records_upserted=1)

    monkeypatch.setenv("AGORA_INVESTIGATION_DB", str(db_path))

    ctr_resp = client.get("/investigation/contracts/ctr%3Avalencia_proc%3A2024%2F237")
    assert ctr_resp.status_code == 200
    assert ctr_resp.json()["contract"]["id"] == slash_ctr_id

    dossier_resp = client.get("/investigation/entities/contract/ctr%3Avalencia_proc%3A2024%2F237")
    assert dossier_resp.status_code == 200
    assert dossier_resp.json()["id"] == slash_ctr_id
    assert dossier_resp.json()["entity"]["id"] == slash_ctr_id

    run_resp = client.get("/investigation/runs/arun%3Aslash%2F1")
    assert run_resp.status_code == 200
    assert run_resp.json()["run"]["id"] == "arun:slash/1"

    alert_resp = client.get("/investigation/alerts/alert%3Avalencia%2F2024%2F1")
    assert alert_resp.status_code == 200
    assert alert_resp.json()["alert"]["id"] == slash_alert_id

    patch_resp = client.patch(
        "/investigation/alerts/alert%3Avalencia%2F2024%2F1",
        json={"status": "confirmed"},
    )
    assert patch_resp.status_code == 200
    assert patch_resp.json()["status"] == "confirmed"

    monkeypatch.setenv("AGORA_SEARCH_PROVIDER", "offline")
    inv_resp = client.post("/investigation/alerts/alert%3Avalencia%2F2024%2F1/investigate")
    assert inv_resp.status_code == 200
    assert inv_resp.json()["alert_id"] == slash_alert_id
