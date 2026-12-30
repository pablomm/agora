"""Tests for Milestone M1: Investigation schema, territories sync, normalization, db_loader, and organisms."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
PIPELINES_DIR = REPO / "pipelines"
if str(PIPELINES_DIR) not in sys.path:
    sys.path.insert(0, str(PIPELINES_DIR))

from agora_api.investigation.config import DEFAULT_SOURCES, get_investigation_db_path
from agora_api.investigation.db import connect, init_db, seed_default_sources, sync_territories
from common.db_loader import InvestigationLoader
from common.normalize import (
    NUTS3_TO_PROVINCE,
    borme_2024_hash,
    infer_admin_level_from_dir3,
    is_masked_nif,
    is_valid_dir3,
    is_valid_nif,
    make_company_id,
    make_organism_id,
    make_person_id,
    normalize_address,
    normalize_company_name,
    normalize_dir3,
    normalize_name,
    normalize_nif,
    normalize_person_name,
    nuts_to_ccaa,
    nuts_to_province,
    province_to_ccaa,
)
from pipelines.organisms.dir3 import (
    download_strict,
    parse_face_relations_csv,
    parse_municipios_csv,
    run_organisms,
)


def test_config_env_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    default_path = get_investigation_db_path()
    assert default_path.name == "investigation.sqlite"

    custom = tmp_path / "custom_inv.sqlite"
    monkeypatch.setenv("AGORA_INVESTIGATION_DB", str(custom))
    assert get_investigation_db_path() == custom


def test_schema_creation_fks_and_check_constraints(tmp_path: Path) -> None:
    db_path = tmp_path / "inv.sqlite"
    init_db(db_path, sync_territories_data=False)

    # Read-only mode must fail on missing DB and enforce query_only=ON
    with pytest.raises(FileNotFoundError):
        connect(readonly=True, db_path=tmp_path / "does_not_exist.sqlite")

    ro = connect(readonly=True, db_path=db_path)
    try:
        with pytest.raises(sqlite3.OperationalError):
            ro.execute("DELETE FROM sources")
    finally:
        ro.close()

    rw = connect(readonly=False, db_path=db_path)
    try:
        assert rw.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert rw.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"

        # Seeded sources present
        src_count = rw.execute("SELECT count(*) FROM sources").fetchone()[0]
        assert src_count == len(DEFAULT_SOURCES)

        # FK enforcement: missing source_id in ingestion_runs fails
        with pytest.raises(sqlite3.IntegrityError):
            rw.execute(
                """
                INSERT INTO ingestion_runs (id, source_id, pipeline_name, started_at, status, extracted_at)
                VALUES ('r1', 'nonexistent_source', 'test', '2026-01-01T00:00:00Z', 'running', '2026-01-01T00:00:00Z')
                """
            )

        # Setup valid run -> agent_run -> agent_script -> alert to test CHECK on alert_evidence_records
        rw.execute(
            """
            INSERT INTO agent_runs (id, trigger, status, started_at)
            VALUES ('ar1', 'cli', 'running', '2026-01-01T00:00:00Z')
            """
        )
        rw.execute(
            """
            INSERT INTO agent_scripts (id, run_id, name, hypothesis, language, code, generator, created_at)
            VALUES ('sc1', 'ar1', 'test', 'hyp', 'sql', 'SELECT 1', 'deterministic', '2026-01-01T00:00:00Z')
            """
        )
        rw.execute(
            """
            INSERT INTO investigation_alerts (
                id, run_id, script_id, title, pattern_type, severity, status,
                summary, reasoning, query_or_script_ref, metrics_json, confidence, created_at
            ) VALUES (
                'al1', 'ar1', 'sc1', 'Alert', 'test', 'high', 'new',
                'sum', 'reason', 'sc1', '{}', 0.9, '2026-01-01T00:00:00Z'
            )
            """
        )

        allowed_tables = [
            "public_organisms",
            "companies",
            "people",
            "contracts",
            "tender_documents",
            "subsidies",
            "boe_events",
            "company_roles",
            "electoral_candidacies",
            "public_officials",
            "territories",
            "entity_links",
        ]
        for idx, tbl in enumerate(allowed_tables):
            rw.execute(
                """
                INSERT INTO alert_evidence_records (id, alert_id, record_table, record_id, role_in_alert, snapshot_json)
                VALUES (?, 'al1', ?, 'rec1', 'primary', '{}')
                """,
                (f"ev{idx}", tbl),
            )

        # Disallowed record_table fails CHECK constraint
        with pytest.raises(sqlite3.IntegrityError):
            rw.execute(
                """
                INSERT INTO alert_evidence_records (id, alert_id, record_table, record_id, role_in_alert, snapshot_json)
                VALUES ('ev_bad', 'al1', 'sources', 'placsp_643', 'primary', '{}')
                """
            )
    finally:
        rw.close()


def test_sync_territories_top_down_and_idempotent(tmp_path: Path) -> None:
    db_path = tmp_path / "territories.sqlite"
    init_db(db_path, sync_territories_data=False)

    con = connect(readonly=False, db_path=db_path)
    try:
        count1 = sync_territories(con)
        assert count1 == 55325
        assert con.execute("PRAGMA foreign_key_check").fetchall() == []

        # Verify hierarchy levels and derived ccaa_code / province_code
        madrid = con.execute(
            "SELECT id, level, parent_id, ccaa_code, province_code FROM territories WHERE id = 'es:ine:mun:28079'"
        ).fetchone()
        assert dict(madrid) == {
            "id": "es:ine:mun:28079",
            "level": "municipality",
            "parent_id": "es:ine:prov:28",
            "ccaa_code": "13",
            "province_code": "28",
        }
        prov28 = con.execute(
            "SELECT nuts_code, ccaa_code FROM territories WHERE id = 'es:ine:prov:28'"
        ).fetchone()
        assert prov28["nuts_code"] == "ES300"
        assert prov28["ccaa_code"] == "13"

        # Sources backfilled with territory_id
        cat_src = con.execute(
            "SELECT territory_id FROM sources WHERE id = 'cat_pscp'"
        ).fetchone()
        assert cat_src["territory_id"] == "es:ine:ccaa:09"

        # Idempotent second run
        count2 = sync_territories(con)
        assert count2 == count1
        assert con.execute("SELECT count(*) FROM territories").fetchone()[0] == count1
    finally:
        con.close()

    # Also test catalog.sqlite fallback path explicitly
    db_cat_path = tmp_path / "territories_from_cat.sqlite"
    init_db(db_cat_path, sync_territories_data=False)
    con2 = connect(readonly=False, db_path=db_cat_path)
    try:
        cat_db = REPO / "api" / "data" / "catalog.sqlite"
        count_cat = sync_territories(con2, catalog_db_path=cat_db)
        assert count_cat == 55325
        assert con2.execute("PRAGMA foreign_key_check").fetchall() == []
        mun = con2.execute(
            "SELECT ccaa_code, province_code FROM territories WHERE id = 'es:ine:mun:08019'"
        ).fetchone()
        assert mun["ccaa_code"] == "09"
        assert mun["province_code"] == "08"
    finally:
        con2.close()


def test_normalize_helpers_and_ids() -> None:
    # NIF/CIF/DNI/NIE
    assert normalize_nif(" es-b12.345.678 ") == "B12345678"
    assert normalize_nif("1234567a") == "01234567A"
    assert normalize_nif("***0456**") is None
    assert is_masked_nif("***0456**") is True
    assert is_masked_nif("Benef. no publicable") is True
    assert is_masked_nif("NO_PUBLICABLE") is True
    assert is_masked_nif("Confidencial") is True
    assert is_masked_nif("Reservado") is True
    assert normalize_nif("Benef. no publicable") is None
    assert is_valid_nif("P0100100G", check_digit=True) is True
    assert is_valid_nif("00000000T") is False
    assert is_valid_nif("invalid") is False

    # DIR3
    assert normalize_dir3(" l01-010014 ") == "L01010014"
    assert is_valid_dir3("L01010014") is True
    assert is_valid_dir3("GE0002194") is True
    assert is_valid_dir3("U01700167") is True
    assert is_valid_dir3("BAD12") is False
    assert infer_admin_level_from_dir3("L01010014") == "local"
    assert infer_admin_level_from_dir3("E00003901") == "age"
    assert infer_admin_level_from_dir3("A12009376") == "ccaa"
    assert infer_admin_level_from_dir3("U01700167") == "universidad"

    # NUTS3 / province / CCAA
    assert len(NUTS3_TO_PROVINCE) == 59
    assert nuts_to_province("es300") == "28"
    assert nuts_to_province("ES532") == "07"
    assert nuts_to_province("ES709") == "38"
    assert nuts_to_ccaa("ES511") == "09"
    assert province_to_ccaa("28") == "13"

    # Names & addresses
    assert normalize_name("Álava / Araba") == "ALAVA ARABA"
    assert normalize_company_name("Construcciones Ibéricas, S.L.U.") == "CONSTRUCCIONES IBERICAS"
    assert normalize_company_name("Servicios del Norte S.A.") == "SERVICIOS DEL NORTE"
    assert normalize_company_name("Grupo Alfa Sociedad Anónima Unipersonal") == "GRUPO ALFA"
    assert normalize_person_name("GARCÍA LÓPEZ, MARÍA JOSÉ") == "MARIA JOSE GARCIA LOPEZ"
    assert normalize_person_name("María José García López") == "MARIA JOSE GARCIA LOPEZ"
    assert normalize_address("C/ Alcalá, 45") == "CALLE ALCALA 45"
    assert normalize_address("Avda. de América 12") == "AVENIDA DE AMERICA 12"

    # BORME 2024 hash
    expected_hash = hashlib.sha256(b"borme_2024:MARIA JOSE GARCIA LOPEZ").hexdigest()[:16]
    assert borme_2024_hash("  maría josé garcía lópez ") != expected_hash  # raw upper keeps accents as spec states
    assert borme_2024_hash("  maria jose garcia lopez ") == hashlib.sha256(
        b"borme_2024:MARIA JOSE GARCIA LOPEZ"
    ).hexdigest()[:16]

    # Deterministic IDs
    assert make_organism_id(dir3="L01280796", nif="P2807900B", name="Madrid") == "org:dir3:L01280796"
    assert make_organism_id(nif="P2807900B", name="Madrid") == "org:nif:P2807900B"
    assert make_organism_id(name="Órgano Prueba").startswith("org:norm:")
    assert make_company_id(nif="B12345678", name="Acme SL") == "comp:nif:B12345678"
    assert make_company_id(province_code="28", hoja="M-12345") == "comp:borme:28:M-12345"
    assert make_company_id(name="Acme S.L.").startswith("comp:norm:")
    assert make_person_id(name="García, Ana") == make_person_id(name="Ana García")
    assert make_person_id(borme_hash="0123456789abcdef") == "pers:hash:0123456789abcdef"


def test_db_loader_upserts_fts_idempotency_and_merges(tmp_path: Path) -> None:
    db_path = tmp_path / "loader.sqlite"
    with InvestigationLoader(db_path=db_path, sync_territories_if_empty=True) as loader:
        # Start/fail run tracking
        failed_run = loader.start_run("placsp_643", "test_fail")
        loader.fail_run(failed_run, "HTTP 503 Service Unavailable", coverage_status="unavailable_with_reason")
        f_row = loader.con.execute(
            "SELECT status, error_message FROM ingestion_runs WHERE id = ?", (failed_run,)
        ).fetchone()
        assert f_row["status"] == "failed"
        assert "503" in f_row["error_message"]

        run_id = loader.start_run("bquant_municipios", "test_load", raw_sha256="abc123")
        with loader.con:
            org_id = loader.upsert_organism(
                name="Ayuntamiento de Madrid",
                dir3_code="L01280796",
                nif="P2807900B",
                municipality_code="28079",
                source_id="bquant_municipios",
                ingestion_run_id=run_id,
            )
            # Double-run upsert of same organism & company -> FTS5 must NOT duplicate!
            org_id_2 = loader.upsert_organism(
                name="Ayuntamiento de Madrid",
                dir3_code="L01280796",
                nif="P2807900B",
                municipality_code="28079",
                source_id="bquant_municipios",
                ingestion_run_id=run_id,
            )
            assert org_id == org_id_2 == "org:dir3:L01280796"

            comp_stub_id = loader.upsert_company(
                name="CONSTRUCTORA ALFA S.L.",
                borme_hoja_registral="M-99999",
                province_code="28",
                domicilio="C/ Mayor 10, Madrid",
                source_id="borme_bquant",
                ingestion_run_id=run_id,
            )
            assert comp_stub_id == "comp:borme:28:M-99999"

            # Unresolved BORME person hash + existing canonical person
            p_hash = borme_2024_hash("CARLOS PEREZ GOMEZ")
            pers_hash_id = loader.upsert_person(
                borme_persona_hash=p_hash,
                source_id="borme_bquant",
                ingestion_run_id=run_id,
            )
            assert pers_hash_id == f"pers:hash:{p_hash}"

            pers_canon_id = loader.upsert_person(
                full_name="Pérez Gómez, Carlos",
                source_id="infoelectoral",
                ingestion_run_id=run_id,
            )
            assert pers_canon_id.startswith("pers:norm:")

            # Create facts pointing to old stub IDs
            ctr_id = loader.upsert_contract(
                contract_id="ctr:test:1",
                external_id="1",
                source_scope="local",
                organism_id=org_id,
                title="Reforma plaza mayor",
                winner_company_id=comp_stub_id,
                winner_person_id=pers_hash_id,
                nuts_code="ES300",
                award_amount=50000.0,
                source_id="placsp_643",
                ingestion_run_id=run_id,
            )
            loader.upsert_tender_document(
                contract_id=ctr_id,
                doc_type="PCAP",
                title="Pliego de cláusulas",
                source_id="placsp_643",
                ingestion_run_id=run_id,
            )
            sub_id = loader.upsert_subsidy(
                subsidy_id="sub:test:1",
                source_scope="local",
                organism_id=org_id,
                beneficiary_company_id=comp_stub_id,
                beneficiary_person_id=pers_hash_id,
                title="Ayuda innovación",
                ccaa_code="13",
                amount=12000.0,
                source_id="bdns_api",
                ingestion_run_id=run_id,
            )
            boe_id = loader.upsert_boe_event(
                event_id="boe:BOE-A-2026-100",
                gazette="BOE",
                published_at="2026-02-01",
                title="Nombramiento cargo",
                event_type="nombramiento",
                source_url="https://www.boe.es/diario_boe/txt.php?id=BOE-A-2026-100",
                source_id="boe_api",
                ingestion_run_id=run_id,
            )
            loader.upsert_company_role(
                company_id=comp_stub_id,
                person_id=pers_hash_id,
                role="Administrador Único",
                action_type="nombramiento",
                borme_date="2025-05-01",
                boe_event_id=boe_id,
                source_id="borme_bquant",
                ingestion_run_id=run_id,
            )
            loader.upsert_electoral_candidacy(
                election_type="municipales",
                election_date="2023-05-28",
                year=2023,
                territory_id="es:ine:mun:28079",
                party_name="Partido Ejemplo",
                person_id=pers_canon_id,
                candidate_name_raw="Carlos Pérez Gómez",
                position_order=3,
                source_id="infoelectoral",
                ingestion_run_id=run_id,
            )
            loader.upsert_public_official(
                person_id=pers_canon_id,
                full_name_raw="Carlos Pérez Gómez",
                role_title="Director General",
                role_category="alto_cargo",
                organism_id=org_id,
                source_id="boe_api",
                ingestion_run_id=run_id,
            )
            loader.upsert_alias(
                entity_kind="company",
                entity_id=comp_stub_id,
                alias_name="Constructora Alfa",
                source_id="borme_bquant",
            )
            loader.upsert_alias(
                entity_kind="person",
                entity_id=pers_hash_id,
                alias_name="Persona hash BORME",
                source_id="borme_bquant",
            )
            loader.upsert_entity_link(
                src_type="person",
                src_id=pers_hash_id,
                dst_type="company",
                dst_id=comp_stub_id,
                link_kind="direct",
                relation_code="company_officer",
                confidence=1.0,
                path=[{"type": "person", "id": pers_hash_id}, {"type": "company", "id": comp_stub_id}],
                evidence={"source": "borme"},
                created_by="etl",
            )

            # Target existence enforcement on alias and link
            with pytest.raises(ValueError):
                loader.upsert_alias(
                    entity_kind="company",
                    entity_id="comp:nif:DOESNOTEXIST",
                    alias_name="Bad",
                    source_id="borme_bquant",
                )
            with pytest.raises(ValueError):
                loader.upsert_entity_link(
                    src_type="company",
                    src_id="comp:nif:DOESNOTEXIST",
                    dst_type="organism",
                    dst_id=org_id,
                    link_kind="direct",
                    relation_code="contractor",
                    confidence=1.0,
                    path=[],
                    evidence={},
                    created_by="etl",
                )

        # Verify FTS5 has exactly 1 entry per entity (even after re-upsert)
        fts_org_rows = loader.con.execute(
            "SELECT count(*) FROM investigation_fts WHERE entity_kind = 'organism' AND entity_id = ?",
            (org_id,),
        ).fetchone()[0]
        assert fts_org_rows == 1

        # Insert an alert_evidence_records referencing stub person & company to test merge re-pointing
        with loader.con:
            loader.con.execute(
                "INSERT INTO agent_runs (id, trigger, status, started_at) VALUES ('ar_m', 'cli', 'running', '2026-01-01T00:00:00Z')"
            )
            loader.con.execute(
                "INSERT INTO agent_scripts (id, run_id, name, hypothesis, language, code, generator, created_at) VALUES ('sc_m', 'ar_m', 'm', 'h', 'sql', 'SELECT 1', 'deterministic', '2026-01-01T00:00:00Z')"
            )
            loader.con.execute(
                """
                INSERT INTO investigation_alerts (
                    id, run_id, script_id, title, pattern_type, severity, status,
                    summary, reasoning, query_or_script_ref, metrics_json, confidence, created_at
                ) VALUES ('al_m', 'ar_m', 'sc_m', 'T', 'p', 'medium', 'new', 's', 'r', 'sc_m', '{}', 0.8, '2026-01-01T00:00:00Z')
                """
            )
            loader.con.execute(
                """
                INSERT INTO alert_evidence_records (id, alert_id, record_table, record_id, entity_type, entity_id, role_in_alert, snapshot_json)
                VALUES
                  ('ev_p', 'al_m', 'people', ?, 'person', ?, 'officer', '{}'),
                  ('ev_c', 'al_m', 'companies', ?, 'company', ?, 'awardee', '{}')
                """,
                (pers_hash_id, pers_hash_id, comp_stub_id, comp_stub_id),
            )

        # Canonical person merge
        merged_pid = loader.merge_person(
            pers_hash_id,
            pers_canon_id,
            full_name="Carlos Pérez Gómez",
            deanonymized_method="hash_lookup_verified",
        )
        assert merged_pid == pers_canon_id
        assert loader.con.execute("SELECT 1 FROM people WHERE id = ?", (pers_hash_id,)).fetchone() is None
        canon_p = dict(loader.con.execute("SELECT * FROM people WHERE id = ?", (pers_canon_id,)).fetchone())
        assert canon_p["borme_persona_hash"] == p_hash
        assert canon_p["is_deanonymized"] == 1
        assert loader.con.execute("SELECT person_id FROM company_roles").fetchone()[0] == pers_canon_id
        assert loader.con.execute("SELECT winner_person_id FROM contracts WHERE id = ?", (ctr_id,)).fetchone()[0] == pers_canon_id
        assert loader.con.execute("SELECT beneficiary_person_id FROM subsidies WHERE id = ?", (sub_id,)).fetchone()[0] == pers_canon_id
        assert loader.con.execute("SELECT src_id FROM entity_links WHERE src_type = 'person'").fetchone()[0] == pers_canon_id
        assert loader.con.execute("SELECT record_id FROM alert_evidence_records WHERE id = 'ev_p'").fetchone()[0] == pers_canon_id
        assert loader.con.execute("SELECT count(*) FROM investigation_fts WHERE entity_kind = 'person' AND entity_id = ?", (pers_hash_id,)).fetchone()[0] == 0

        # Canonical company merge
        merged_cid = loader.merge_company(comp_stub_id, "comp:nif:B87654321", nif="B87654321")
        assert merged_cid == "comp:nif:B87654321"
        assert loader.con.execute("SELECT 1 FROM companies WHERE id = ?", (comp_stub_id,)).fetchone() is None
        assert loader.con.execute("SELECT winner_company_id FROM contracts WHERE id = ?", (ctr_id,)).fetchone()[0] == "comp:nif:B87654321"
        assert loader.con.execute("SELECT beneficiary_company_id FROM subsidies WHERE id = ?", (sub_id,)).fetchone()[0] == "comp:nif:B87654321"
        assert loader.con.execute("SELECT company_id FROM company_roles").fetchone()[0] == "comp:nif:B87654321"
        assert loader.con.execute("SELECT dst_id FROM entity_links WHERE dst_type = 'company'").fetchone()[0] == "comp:nif:B87654321"
        assert loader.con.execute("SELECT record_id FROM alert_evidence_records WHERE id = 'ev_c'").fetchone()[0] == "comp:nif:B87654321"

        # Territory resolver checks
        assert loader.resolve_territory_id(municipality_code="28079") == "es:ine:mun:28079"
        assert loader.resolve_territory_id(nuts_code="ES511") == "es:ine:prov:08"
        assert loader.resolve_territory_id(name="Cataluña") == "es:ine:ccaa:09"
        assert loader.resolve_territory_id(name="Catalunya") == "es:ine:ccaa:09"

        # FTS5 search accent-insensitive
        hits = loader.con.execute(
            "SELECT entity_kind, entity_id FROM investigation_fts WHERE investigation_fts MATCH 'perez'"
        ).fetchall()
        assert len(hits) >= 1

        loader.finish_run(run_id, records_read=5, records_upserted=5)
        assert loader.con.execute("PRAGMA foreign_key_check").fetchall() == []

        # Verify merge inside an outer transaction uses a savepoint and does NOT commit early
        with loader.con:
            stub_cid = loader.upsert_company(
                name="TX TEST BETA S.L.",
                borme_hoja_registral="M-77777",
                province_code="28",
                source_id="borme_bquant",
                ingestion_run_id=run_id,
            )
            assert loader.con.in_transaction is True
            merged_in_tx = loader.merge_company(stub_cid, "comp:nif:B99999999", nif="B99999999")
            assert merged_in_tx == "comp:nif:B99999999"
            assert loader.con.in_transaction is True  # outer tx still open!
        assert loader.con.in_transaction is False
        assert loader.con.execute("SELECT 1 FROM companies WHERE id = 'comp:nif:B99999999'").fetchone() is not None


def test_organisms_pipeline_parsing_waf_and_idempotency(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AGORA_DATA_DIR", str(tmp_path / "data"))
    db_path = tmp_path / "org.sqlite"

    municipios_csv = tmp_path / "municipios.csv"
    municipios_csv.write_text(
        "ine,dc,nombre,cpro,ccaa,provincia,nuts3,ine_tempus_id,sigpac,sigpac_cruce,dir3,nif,lat,lon,nucleo\n"
        "01001,4,Alegría-Dulantzi,01,16,Araba/Álava,ES211,6080,1:1,nombre,L01010014,P0100100G,42.84,-2.51,Alegría-Dulantzi\n"
        "28079,0,Madrid,28,13,Madrid,ES300,1000,1:1,nombre,L01280796,P2807900B,40.41,-3.70,Madrid\n",
        encoding="utf-8",
    )

    face_csv = tmp_path / "face_relations.csv"
    # UTF-8 with BOM (like live FACe) + active and inactive rows
    face_content = (
        "oficinaContableNombre;oficinaContableCodigoDir3;organoGestorNombre;organoGestorCodigoDir3;unidadTramitadoraNombre;unidadTramitadoraCodigoDir3;activo\n"
        '"Intervención General";E00003901;"Ministerio de Hacienda";E00003902;"Subdirección de Compras";EA0003903;1\n'
        '"Unidad Inactiva";E00009999;"Unidad Inactiva";E00009999;"Unidad Inactiva";E00009999;0\n'
    )
    face_csv.write_bytes(b"\xef\xbb\xbf" + face_content.encode("utf-8"))

    m_recs = parse_municipios_csv(municipios_csv)
    assert len(m_recs) == 2
    assert m_recs[0]["dir3_code"] == "L01010014"
    assert m_recs[0]["ccaa_code"] == "16"

    f_recs = parse_face_relations_csv(face_csv)
    assert len(f_recs) == 3  # inactive E00009999 excluded
    assert {r["dir3_code"] for r in f_recs} == {"E00003901", "E00003902", "EA0003903"}

    # First run
    res1 = run_organisms(
        db_path=db_path,
        municipios_file=municipios_csv,
        face_file=face_csv,
    )
    assert res1["total_organisms"] == 5
    assert Path(res1["parquet_path"]).exists()

    # Second run (idempotency check: organism count & FTS count must stay exact!)
    res2 = run_organisms(
        db_path=db_path,
        municipios_file=municipios_csv,
        face_file=face_csv,
    )
    assert res2["total_organisms"] == 5

    con = connect(readonly=True, db_path=db_path)
    try:
        assert con.execute("SELECT count(*) FROM public_organisms").fetchone()[0] == 5
        assert con.execute("SELECT count(*) FROM investigation_fts WHERE entity_kind = 'organism'").fetchone()[0] == 5
        # Parent DIR3 hierarchy resolved cleanly
        ut = con.execute(
            "SELECT parent_dir3, parent_id FROM public_organisms WHERE dir3_code = 'EA0003903'"
        ).fetchone()
        assert ut["parent_dir3"] == "E00003902"
        assert ut["parent_id"] == "org:dir3:E00003902"

        # Two ingestion runs recorded for each source with SHA-256
        runs = con.execute(
            "SELECT source_id, status, raw_sha256, records_upserted FROM ingestion_runs ORDER BY started_at"
        ).fetchall()
        assert len(runs) == 4
        assert all(r["status"] == "success" and len(r["raw_sha256"]) == 64 for r in runs)
    finally:
        con.close()

    # HTML WAF rejection check
    waf_csv = tmp_path / "waf.csv"
    waf_csv.write_text("<html><head><title>403 Forbidden</title></head></html>", encoding="utf-8")
    with pytest.raises(ValueError, match="HTML/WAF"):
        parse_municipios_csv(waf_csv)

    # Verify download_strict rejects HTML WAF 200 responses
    import httpx
    from unittest.mock import MagicMock, patch

    fake_resp = MagicMock()
    fake_resp.headers = {"content-type": "text/html"}
    fake_resp.raise_for_status = MagicMock()
    fake_cm = MagicMock()
    fake_cm.__enter__ = MagicMock(return_value=fake_resp)
    fake_cm.__exit__ = MagicMock(return_value=False)

    with patch.dict(sys.modules, {"requests": None}):
        with patch.object(httpx, "stream", return_value=fake_cm):
            with pytest.raises(ValueError, match="text/html"):
                download_strict("https://example.invalid/bad.csv", tmp_path / "out.csv")
