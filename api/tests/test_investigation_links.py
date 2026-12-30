"""Tests for Milestone M3: BOE/BORME, de-anonymization, electoral/officials, linker, and weak-link engine."""

from __future__ import annotations

import io
import json
import sys
import zipfile
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

REPO = Path(__file__).resolve().parents[2]
PIPELINES_DIR = REPO / "pipelines"
if str(PIPELINES_DIR) not in sys.path:
    sys.path.insert(0, str(PIPELINES_DIR))

from agora_api.investigation.db import connect, init_db
from agora_api.investigation.linker import rebuild_links
from agora_api.investigation.weak_links import discover_weak_links, explore_graph
from common.db_loader import InvestigationLoader
from common.normalize import borme_2024_hash, make_person_id
from pipelines.borme_boe._http import get_pypdf
from pipelines.borme_boe.boe_events import (
    ingest_boe_events,
    parse_boe_document_xml,
    parse_boe_sumario_json,
)
from pipelines.borme_boe.borme import (
    ingest_borme_live,
    ingest_borme_parquet,
    parse_borme_section_a_pdf,
    parse_borme_section_a_xml,
    parse_borme_sumario_json,
)
from pipelines.borme_boe.deanonymize import deanonymize_people
from pipelines.borme_boe.run import ingest_borme_boe
from pipelines.electoral_officials.electoral import (
    ingest_electoral_boe,
    ingest_electoral_local,
    parse_boe_proclamation_xml,
    parse_infoelectoral_dat_pair,
)
from pipelines.electoral_officials.officials import (
    ingest_officials_boe,
    ingest_officials_catalunya,
    ingest_officials_local,
)
from pipelines.electoral_officials.run import ingest_electoral_officials


def _setup_test_db(tmp_path: Path) -> Path:
    db_path = tmp_path / "inv_m3.sqlite"
    init_db(db_path, seed_sources=True, sync_territories_data=False)
    con = connect(readonly=False, db_path=db_path)
    try:
        with con:
            con.execute(
                "INSERT INTO territories (id, level, code, name, parent_id, ccaa_code, province_code, nuts_code) "
                "VALUES ('es:country:es', 'country', 'es', 'España', NULL, NULL, NULL, 'ES')"
            )
            con.execute(
                "INSERT INTO territories (id, level, code, name, parent_id, ccaa_code, province_code, nuts_code) "
                "VALUES ('es:ine:ccaa:13', 'autonomous_community', '13', 'Comunidad de Madrid', 'es:country:es', '13', NULL, 'ES30')"
            )
            con.execute(
                "INSERT INTO territories (id, level, code, name, parent_id, ccaa_code, province_code, nuts_code) "
                "VALUES ('es:ine:ccaa:09', 'autonomous_community', '09', 'Cataluña', 'es:country:es', '09', NULL, 'ES51')"
            )
            con.execute(
                "INSERT INTO territories (id, level, code, name, parent_id, ccaa_code, province_code, nuts_code) "
                "VALUES ('es:ine:prov:28', 'province', '28', 'Madrid', 'es:ine:ccaa:13', '13', '28', 'ES300')"
            )
            con.execute(
                "INSERT INTO territories (id, level, code, name, parent_id, ccaa_code, province_code, nuts_code) "
                "VALUES ('es:ine:mun:28079', 'municipality', '28079', 'Madrid', 'es:ine:prov:28', '13', '28', NULL)"
            )
            con.execute(
                "INSERT INTO territories (id, level, code, name, parent_id, ccaa_code, province_code, nuts_code) "
                "VALUES ('es:ine:prov:01', 'province', '01', 'Araba/Álava', 'es:country:es', '16', '01', 'ES211')"
            )
    finally:
        con.close()
    return db_path


def _make_pdf_bytes(lines: list[str]) -> bytes:
    pypdf = get_pypdf()
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

    writer = pypdf.PdfWriter()
    page = writer.add_blank_page(width=595, height=842)
    font_dict = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    page[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font_dict)})}
    )
    ops = ["BT /F1 9 Tf 40 780 Td"]
    for idx, ln in enumerate(lines):
        safe = ln.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        if idx > 0:
            ops.append("0 -14 Td")
        ops.append(f"({safe}) Tj")
    ops.append("ET")
    stream = DecodedStreamObject()
    stream.set_data("\n".join(ops).encode("latin-1", errors="replace"))
    page[NameObject("/Contents")] = writer._add_object(stream)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def test_boe_events_parsing_and_live_mock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGORA_DATA_DIR", str(tmp_path / "data"))
    db_path = _setup_test_db(tmp_path)

    sample_sumario = {
        "status": {"code": "200", "text": "ok"},
        "data": {
            "sumario": {
                "metadatos": {"fecha_publicacion": "20261228"},
                "diario": {
                    "seccion": [
                        {
                            "codigo": "2A",
                            "nombre": "II. Autoridades y personal. - A. Nombramientos",
                            "departamento": {
                                "nombre": "MINISTERIO DE TRANSPORTES Y MOVILIDAD SOSTENIBLE",
                                "epigrafe": {
                                    "nombre": "Nombramientos",
                                    "item": {
                                        "identificador": "BOE-A-2026-99001",
                                        "titulo": "Real Decreto por el que se nombra Director General a don Carlos Mendoza Ruiz.",
                                        "url_xml": "https://www.boe.es/diario_boe/xml.php?id=BOE-A-2026-99001",
                                        "url_html": "https://www.boe.es/diario_boe/txt.php?id=BOE-A-2026-99001",
                                    },
                                },
                            },
                        },
                        {
                            "codigo": "3",
                            "nombre": "III. Otras disposiciones",
                            "departamento": {
                                "nombre": "MINISTERIO DE INDUSTRIA Y TURISMO",
                                "item": {
                                    "identificador": "BOE-A-2026-99002",
                                    "titulo": "Resolución por la que se convocan subvenciones de digitalización en Madrid.",
                                    "url_xml": "https://www.boe.es/diario_boe/xml.php?id=BOE-A-2026-99002",
                                },
                            },
                        },
                        {
                            "codigo": "5A",
                            "nombre": "V. Anuncios. - A. Contratación del Sector Público",
                            "departamento": {
                                "nombre": "MINISTERIO DE DEFENSA",
                                "item": {
                                    "identificador": "BOE-B-2026-99003",
                                    "titulo": "Anuncio de formalización de contratos de servicios TIC.",
                                    "url_xml": "https://www.boe.es/diario_boe/xml.php?id=BOE-B-2026-99003",
                                },
                            },
                        },
                    ]
                },
            }
        },
    }

    parsed_items = parse_boe_sumario_json(sample_sumario)
    assert [e["event_type"] for e in parsed_items] == ["nombramiento", "subvencion", "contratacion"]

    xml_2a = """<?xml version="1.0" encoding="UTF-8"?>
    <documento>
      <metadatos>
        <identificador>BOE-A-2026-99001</identificador>
        <departamento>Ministerio de Transportes y Movilidad Sostenible</departamento>
        <titulo>Real Decreto por el que se nombra Director General a don Carlos Mendoza Ruiz.</titulo>
        <fecha_publicacion>20261228</fecha_publicacion>
        <seccion>2</seccion><subseccion>A</subseccion>
      </metadatos>
      <texto>
        <p class="parrafo">Vengo en nombrar Director General de Carreteras a don Carlos Mendoza Ruiz.</p>
        <table>
          <thead><tr><th>Denominación</th><th>Localidad</th><th>Apellidos y nombre</th></tr></thead>
          <tbody><tr><td>Subdirectora General</td><td>Madrid</td><td>FERNANDEZ VERA, LAURA</td></tr></tbody>
        </table>
      </texto>
    </documento>"""

    doc_parsed = parse_boe_document_xml(xml_2a)
    assert len(doc_parsed["appointees"]) == 2
    assert doc_parsed["appointees"][0]["full_name"] == "Carlos Mendoza Ruiz"
    assert doc_parsed["appointees"][1]["full_name"] == "FERNANDEZ VERA, LAURA"

    def fake_fetch(url: str, target: Path, **kwargs) -> bytes:
        if "sumario" in url:
            return json.dumps(sample_sumario).encode("utf-8")
        if "BOE-A-2026-99001" in url:
            return xml_2a.encode("utf-8")
        return b"<documento><metadatos><titulo>Test</titulo></metadatos><texto><p>Detalle</p></texto></documento>"

    monkeypatch.setattr("pipelines.borme_boe.boe_events.fetch_and_cache", fake_fetch)

    res = ingest_boe_events(db_path=db_path, since="2026-12-28", until="2026-12-28", limit=10)
    assert res["upserted"] == 3

    # Also test officials extraction from BOE II.A
    monkeypatch.setattr("pipelines.electoral_officials.officials.fetch_and_cache", fake_fetch)
    off_res = ingest_officials_boe(db_path=db_path, limit=10)
    assert off_res["upserted"] == 2

    con = connect(readonly=True, db_path=db_path)
    try:
        ev_rows = con.execute("SELECT id, event_type, organism_id, territory_id FROM boe_events ORDER BY id").fetchall()
        assert len(ev_rows) == 3
        assert all(r["organism_id"] is not None for r in ev_rows)
        off_rows = con.execute("SELECT full_name_raw, role_category FROM public_officials").fetchall()
        assert len(off_rows) == 2
        off_run = con.execute(
            "SELECT status, raw_sha256 FROM ingestion_runs WHERE id = ?",
            (off_res["run_id"],),
        ).fetchone()
        assert off_run["status"] == "success"
        assert off_run["raw_sha256"] and len(off_run["raw_sha256"]) == 64
    finally:
        con.close()


def test_borme_pdf_xml_parsing_and_live_mock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGORA_DATA_DIR", str(tmp_path / "data"))
    db_path = _setup_test_db(tmp_path)

    pdf_bytes = _make_pdf_bytes(
        [
            "584733 - MILEYNEK, S.L.",
            "Constitucion. Comienzo de operaciones: 20.11.26. Domicilio: C/ BOLIVIA, 13 (VITORIA-GASTEIZ).",
            "Capital: 5.000,00 Euros. Nombramientos. Adm. Unico: DEIBY MILEIDY RAMIREZ MURILLO.",
            "Datos registrales. S 8 , H VI 23378, I/A 1 (18.12.26).",
            "584736 - INVESTIRE PENA COLORADA, S.L.",
            "Ceses/Dimisiones. Adm. Unico: CASERO MIGUEL OSCAR. Revocaciones. Apoderado: SALABERRI BARANANO MIGUEL.",
            "Disolucion. Voluntaria. Datos registrales. S 8 , H VI 21329, I/A 6 (18.12.26).",
        ]
    )
    pdf_entries = parse_borme_section_a_pdf(
        pdf_bytes,
        borme_id="BORME-A-2026-246-01",
        province_code="01",
        borme_date="2026-12-28",
    )
    assert len(pdf_entries) == 2
    e1, e2 = pdf_entries
    assert e1["capital_euros"] == 5000.0
    assert e1["constitution_date"] == "2026-11-20"
    assert e1["status"] == "active"
    assert e1["borme_hoja_registral"] == "VI 23378"
    assert e1["officers"][0]["person_name"] == "DEIBY MILEIDY RAMIREZ MURILLO"
    assert e2["status"] == "dissolved"
    assert {o["action_type"] for o in e2["officers"]} == {"cese", "revocacion"}

    borme_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <documento>
      <metadatos>
        <identificador>BORME-A-2026-246-28</identificador>
        <fecha_publicacion>20261228</fecha_publicacion>
        <url_pdf>https://www.boe.es/borme/dias/2026/12/28/pdfs/BORME-A-2026-246-28.pdf</url_pdf>
      </metadatos>
      <texto>
        <p class="articulo">590001 - CONSTRUCTORA SOLVENTIA, S.L.</p>
        <p class="parrafo">Constitución. Comienzo de operaciones: 01.12.26. Domicilio: C/ ALCALA 100 (MADRID). Capital: 3.000,00 Euros. Nombramientos. Adm. Unico: GOMEZ PEREZ CARLOS. Datos registrales. T 100, H M 445566, I/A 1 (18.12.26).</p>
      </texto>
    </documento>"""
    xml_entries = parse_borme_section_a_xml(borme_xml)
    assert len(xml_entries) == 1
    assert xml_entries[0]["province_code"] == "28"
    assert xml_entries[0]["capital_euros"] == 3000.0

    sumario_borme = {
        "status": {"code": "200", "text": "ok"},
        "data": {
            "sumario": {
                "metadatos": {"fecha_publicacion": "20261228"},
                "diario": {
                    "seccion": {
                        "codigo": "A",
                        "item": [
                            {
                                "identificador": "BORME-A-2026-246-28",
                                "titulo": "MADRID",
                                "url_xml": "https://www.boe.es/diario_borme/xml.php?id=BORME-A-2026-246-28",
                                "url_pdf": {"texto": "https://www.boe.es/borme/dias/2026/12/28/pdfs/BORME-A-2026-246-28.pdf"},
                            }
                        ],
                    }
                },
            }
        },
    }

    def fake_fetch(url: str, target: Path, **kwargs) -> bytes:
        if "borme/sumario" in url:
            return json.dumps(sumario_borme).encode("utf-8")
        return borme_xml.encode("utf-8")

    monkeypatch.setattr("pipelines.borme_boe.borme.fetch_and_cache", fake_fetch)
    res = ingest_borme_live(db_path=db_path, since="2026-12-28", until="2026-12-28", limit=10)
    assert res["upserted"] == 1

    con = connect(readonly=True, db_path=db_path)
    try:
        comp = con.execute("SELECT name, capital_euros, borme_hoja_registral, status FROM companies").fetchone()
        assert comp["capital_euros"] == 3000.0
        assert comp["borme_hoja_registral"] == "M 445566"
        assert comp["status"] == "active"
        role = con.execute("SELECT role, action_type FROM company_roles").fetchone()
        assert role["action_type"] == "nombramiento"
    finally:
        con.close()


def test_borme_parquet_and_both_deanonymization_strategies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGORA_DATA_DIR", str(tmp_path / "data"))
    db_path = _setup_test_db(tmp_path)

    # Pre-seed an electoral candidate who ALSO appears pseudonymized in borme_cargos_pub
    # (one via PDF/XML match with comma-less surname-first order in BORME vs first-name-first
    # in infoelectoral; another via hash_lookup_verified)
    name_pdf = "LUCIA MARTINEZ TORRES"
    borme_surname_first = "MARTINEZ TORRES LUCIA"
    hash_pdf = borme_2024_hash(borme_surname_first)

    # Name stored in electoral list as "ELENA GOMEZ VARGAS", hashed in BORME as "GOMEZ VARGAS ELENA"
    name_elec = "ELENA GOMEZ VARGAS"
    hash_elec = borme_2024_hash("GOMEZ VARGAS ELENA")

    with InvestigationLoader(db_path=db_path) as loader:
        r_pre = loader.start_run("infoelectoral", "test_pre")
        with loader.con:
            p_existing = loader.upsert_person(
                source_id="infoelectoral",
                ingestion_run_id=r_pre,
                full_name=name_pdf,
            )
            loader.upsert_electoral_candidacy(
                election_type="municipales",
                election_date="2023-05-28",
                year=2023,
                party_name="Partido Test",
                person_id=p_existing,
                candidate_name_raw=name_pdf,
                source_id="infoelectoral",
                ingestion_run_id=r_pre,
                territory_id="es:ine:mun:28079",
            )
            p_elec = loader.upsert_person(
                source_id="infoelectoral",
                ingestion_run_id=r_pre,
                full_name=name_elec,
            )
            loader.upsert_electoral_candidacy(
                election_type="municipales",
                election_date="2023-05-28",
                year=2023,
                party_name="Partido Test",
                person_id=p_elec,
                candidate_name_raw=name_elec,
                source_id="infoelectoral",
                ingestion_run_id=r_pre,
                territory_id="es:ine:mun:28079",
            )
        loader.finish_run(r_pre, records_read=2, records_upserted=2)

    pdir = tmp_path / "borme_pq"
    pdir.mkdir()
    pq.write_table(
        pa.Table.from_pylist(
            [
                {
                    "empresa": "IBERIA PROYECTOS SL",
                    "provincia": "28",
                    "hoja": "M 998877",
                    "domicilio": "CALLE MAYOR 10, MADRID",
                    "fecha_constitucion": "2025-01-10",
                    "capital": 3000.0,
                    "estado": "activa",
                }
            ]
        ),
        pdir / "borme_empresas_pub.parquet",
    )
    pq.write_table(
        pa.Table.from_pylist(
            [
                {
                    "empresa": "IBERIA PROYECTOS SL",
                    "provincia": "28",
                    "hoja": "M 998877",
                    "cargo": "Adm. Unico",
                    "tipo_acto": "Nombramientos",
                    "fecha": "2025-01-15",
                    "persona_hash": hash_pdf,
                    "pdf_filename": "BORME-A-2025-010-28.pdf",
                    "num_entrada": "10500",
                },
                {
                    "empresa": "IBERIA PROYECTOS SL",
                    "provincia": "28",
                    "hoja": "M 998877",
                    "cargo": "Apoderado",
                    "tipo_acto": "Nombramientos",
                    "fecha": "2025-01-15",
                    "persona_hash": hash_elec,
                    "pdf_filename": "BORME-A-2025-011-28.pdf",
                    "num_entrada": "10501",
                },
            ]
        ),
        pdir / "borme_cargos_pub.parquet",
    )

    ingest_borme_parquet(db_path=db_path, parquet_dir=pdir)

    # Confirm both hashes start unresolved before de-anonymization
    con = connect(readonly=True, db_path=db_path)
    try:
        unres = con.execute(
            "SELECT count(*) FROM people WHERE is_deanonymized = 0 AND borme_persona_hash IS NOT NULL"
        ).fetchone()[0]
        assert unres == 2
    finally:
        con.close()

    # Mock BORME XML for BORME-A-2025-010-28 (Strategy 1, comma-less surname-first) and 404 for 011 (Strategy 2)
    borme_010_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
    <documento>
      <metadatos><identificador>BORME-A-2025-010-28</identificador><fecha_publicacion>20250115</fecha_publicacion></metadatos>
      <texto>
        <p class="articulo">10500 - IBERIA PROYECTOS SL.</p>
        <p class="parrafo">Nombramientos. Adm. Unico: {borme_surname_first}. Datos registrales. H M 998877.</p>
      </texto>
    </documento>"""

    def fake_deanon_fetch(url: str, target: Path, **kwargs) -> bytes:
        from pipelines.borme_boe._http import HttpStatusError

        if "BORME-A-2025-010-28" in url:
            return borme_010_xml.encode("utf-8")
        raise HttpStatusError(404, url)

    monkeypatch.setattr("pipelines.borme_boe.deanonymize.fetch_and_cache", fake_deanon_fetch)

    deanon_stats = deanonymize_people(db_path=db_path)
    assert deanon_stats["unresolved_before"] == 2
    assert deanon_stats["matched_boe_pdf_xml"] == 1
    assert deanon_stats["matched_hash_lookup"] == 1
    assert deanon_stats["unresolved_after"] == 0

    con = connect(readonly=True, db_path=db_path)
    try:
        # Both pers:hash:* stub rows must be merged cleanly into the 2 existing canonical pers:norm:* rows
        # (reconciling comma-less surname-first BORME extract without creating duplicate people rows)
        assert con.execute("SELECT count(*) FROM people").fetchone()[0] == 2
        hash_rows = con.execute("SELECT count(*) FROM people WHERE id LIKE 'pers:hash:%'").fetchone()[0]
        assert hash_rows == 0

        # Zero orphan person_ids in company_roles or electoral_candidacies
        orphan_roles = con.execute(
            "SELECT count(*) FROM company_roles cr LEFT JOIN people p ON p.id = cr.person_id WHERE p.id IS NULL"
        ).fetchone()[0]
        assert orphan_roles == 0

        canon_pdf = make_person_id(name=name_pdf)
        row_pdf = con.execute("SELECT * FROM people WHERE id = ?", (canon_pdf,)).fetchone()
        assert row_pdf["borme_persona_hash"] == hash_pdf
        assert row_pdf["is_deanonymized"] == 1
        assert row_pdf["deanonymized_method"] == "boe_pdf_xml_match"

        # Both electoral_candidacies and company_roles point to the merged canonical ID
        roles_for_pdf = con.execute("SELECT count(*) FROM company_roles WHERE person_id = ?", (canon_pdf,)).fetchone()[0]
        cands_for_pdf = con.execute("SELECT count(*) FROM electoral_candidacies WHERE person_id = ?", (canon_pdf,)).fetchone()[0]
        assert roles_for_pdf == 1
        assert cands_for_pdf == 1

        canon_elec = make_person_id(name=name_elec)
        row_elec = con.execute("SELECT * FROM people WHERE id = ?", (canon_elec,)).fetchone()
        assert row_elec["borme_persona_hash"] == hash_elec
        assert row_elec["deanonymized_method"] == "hash_lookup_verified"
    finally:
        con.close()


def test_infoelectoral_dat_proclamation_and_officials_ingestion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGORA_DATA_DIR", str(tmp_path / "data"))
    db_path = _setup_test_db(tmp_path)

    # Build synthetic fixed-width infoelectoral 03 & 04 DAT files inside a zip
    # 03: tipo(2) + year(4) + month(2) + vuelta(1) + cod_cand(6) + siglas(50) + denom(150)
    line03 = (
        "04"
        + "2023"
        + "05"
        + "1"
        + "000123"
        + "AVANCE".ljust(50)
        + "AGRUPACION AVANCE MUNICIPAL".ljust(150)
    )
    # 04: tipo(2)+year(4)+month(2)+vuelta(1)+prov(2)+dist(1)+mun(3)+cand(6)+orden(3)+tipo_c(1)+nombre(25)+ap1(25)+ap2(25)+sexo(1)+fnac(8)+dni(10)+elegido(1)
    line04_a = (
        "042023051"
        + "28"
        + "9"
        + "079"
        + "000123"
        + "001"
        + "T"
        + "JAVIER".ljust(25)
        + "LOPEZ".ljust(25)
        + "NAVARRO".ljust(25)
        + "H"
        + "01011980"
        + "          "
        + "S"
    )
    line04_b = (
        "042023051"
        + "28"
        + "9"
        + "079"
        + "000123"
        + "002"
        + "S"
        + "MARTA".ljust(25)
        + "DIAZ".ljust(25)
        + "GIL".ljust(25)
        + "M"
        + "02021985"
        + "          "
        + "N"
    )
    zip_path = tmp_path / "muni_2023.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("03042305.DAT", line03.encode("latin-1"))
        zf.writestr("04042305.DAT", (line04_a + "\n" + line04_b).encode("latin-1"))

    parsed_dat = parse_infoelectoral_dat_pair(
        (line04_a + "\n" + line04_b).encode("latin-1"),
        line03.encode("latin-1"),
    )
    assert len(parsed_dat) == 2
    assert parsed_dat[0]["municipality_code"] == "28079"
    assert parsed_dat[0]["party_name"] == "AGRUPACION AVANCE MUNICIPAL"
    assert parsed_dat[0]["elected"] == 1
    assert parsed_dat[1]["is_substitute"] == 1

    res_dat = ingest_electoral_local(zip_path, db_path=db_path)
    assert res_dat["upserted"] == 2

    # Test BOE candidacy proclamation XML
    procl_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <documento>
      <metadatos>
        <identificador>BOE-A-2023-10001</identificador>
        <titulo>Candidaturas proclamadas para las elecciones al Congreso de los Diputados de 2023.</titulo>
        <fecha_publicacion>20230627</fecha_publicacion>
      </metadatos>
      <texto>
        <p>Circunscripción electoral de Madrid</p>
        <p>Candidatura núm. 1: PARTIDO EJEMPLO</p>
        <p>1. Don Alberto Ruiz Sánchez.</p>
        <p>Suplentes:</p>
        <p>1. Doña Beatriz Cano Martín.</p>
      </texto>
    </documento>"""
    procl = parse_boe_proclamation_xml(procl_xml)
    assert len(procl["candidates"]) == 2
    assert procl["candidates"][0]["is_substitute"] == 0
    assert procl["candidates"][1]["is_substitute"] == 1
    procl_path = tmp_path / "procl.xml"
    procl_path.write_text(procl_xml, encoding="utf-8")
    res_procl = ingest_electoral_local(procl_path, db_path=db_path)
    assert res_procl["upserted"] == 2

    # Verify ingest_electoral_boe records non-null raw_sha256 even when 0 proclamations match
    monkeypatch.setattr(
        "pipelines.electoral_officials.electoral.fetch_and_cache",
        lambda url, target, **kwargs: json.dumps({"status": {"code": "200"}, "data": {"sumario": {"diario": []}}}).encode("utf-8"),
    )
    res_elec_boe = ingest_electoral_boe(db_path=db_path, days=1)
    assert res_elec_boe["upserted"] == 0

    # Test Catalunya Socrata officials (mocked HTTP)
    def fake_cat_fetch(url: str, target: Path, **kwargs) -> bytes:
        if "x9au-abcn" in url:
            return json.dumps(
                [
                    {
                        "cognoms_nom": "PUIG SOLER, ANNA",
                        "denominacio_lloc": "Directora General",
                        "departament": "Departament d'Economia",
                        "retribucio_anual_prevista": "92.500,00 €",
                    }
                ]
            ).encode("utf-8")
        if "62n8-i8x7" in url:
            return json.dumps(
                [
                    {
                        "cognoms_i_nom": "ROCA VIDAL, MARC",
                        "denominaci_del_lloc": "Director gerent",
                        "entitat": "Agència Catalana de Prova",
                        "retribuci_fixa_anual_prevista": "85000.00",
                    }
                ]
            ).encode("utf-8")
        return json.dumps([]).encode("utf-8")

    monkeypatch.setattr("pipelines.electoral_officials.officials.fetch_and_cache", fake_cat_fetch)
    res_cat = ingest_officials_catalunya(db_path=db_path, limit=30)
    assert res_cat["upserted"] == 2

    # Test Transparencia AGE CSV (with post-cessation activity)
    transp_csv = tmp_path / "transparencia.csv"
    transp_csv.write_text(
        "Nombre y Apellidos;Cargo;Ministerio;Retribución anual;Fecha cese;Actividad privada autorizada\n"
        "ROBERTO SERRANO GIL;Director General de Contratación;Ministerio de Hacienda;105.000,00;2025-06-01;CONSTRUCCIONES DEL NORTE SL\n",
        encoding="utf-8",
    )
    res_tr = ingest_officials_local(transp_csv, db_path=db_path)
    assert res_tr["upserted"] == 1

    con = connect(readonly=True, db_path=db_path)
    try:
        assert con.execute("SELECT count(*) FROM electoral_candidacies").fetchone()[0] == 4
        assert (
            con.execute(
                "SELECT territory_id FROM electoral_candidacies WHERE candidate_name_raw = 'JAVIER LOPEZ NAVARRO'"
            ).fetchone()[0]
            == "es:ine:mun:28079"
        )
        assert con.execute("SELECT count(*) FROM public_officials").fetchone()[0] == 3
        tr_row = con.execute(
            "SELECT annual_remuneration, is_active, post_cessation_activity FROM public_officials WHERE full_name_raw = 'ROBERTO SERRANO GIL'"
        ).fetchone()
        assert tr_row["annual_remuneration"] == 105000.0
        assert tr_row["is_active"] == 0
        assert tr_row["post_cessation_activity"] == "CONSTRUCCIONES DEL NORTE SL"
        elec_boe_run = con.execute(
            "SELECT status, raw_sha256 FROM ingestion_runs WHERE id = ?",
            (res_elec_boe["run_id"],),
        ).fetchone()
        assert elec_boe_run["status"] == "success"
        assert elec_boe_run["raw_sha256"] and len(elec_boe_run["raw_sha256"]) == 64
    finally:
        con.close()


def test_linker_all_9_weak_links_and_explore_graph(tmp_path: Path) -> None:
    db_path = _setup_test_db(tmp_path)

    with InvestigationLoader(db_path=db_path) as loader:
        r_id = loader.start_run("placsp_643", "test_graph")
        with loader.con:
            org_min = loader.upsert_organism(
                name="Ministerio de Infraestructuras",
                source_id="placsp_643",
                ingestion_run_id=r_id,
                dir3_code="E00000001",
                ccaa_code="13",
                province_code="28",
            )
            org_ayto = loader.upsert_organism(
                name="Ayuntamiento de Madrid",
                source_id="placsp_643",
                ingestion_run_id=r_id,
                dir3_code="L01280796",
                municipality_code="28079",
            )

            # Person A: Electoral candidate + public official + company officer (rules 1, 3, 4)
            p_alice = loader.upsert_person(
                source_id="infoelectoral",
                ingestion_run_id=r_id,
                full_name="ALICIA MENDEZ RUIZ",
            )
            loader.upsert_electoral_candidacy(
                election_type="municipales",
                election_date="2023-05-28",
                year=2023,
                party_name="Lista Local",
                person_id=p_alice,
                candidate_name_raw="ALICIA MENDEZ RUIZ",
                source_id="infoelectoral",
                ingestion_run_id=r_id,
                territory_id="es:ine:mun:28079",
            )
            loader.upsert_public_official(
                person_id=p_alice,
                full_name_raw="ALICIA MENDEZ RUIZ",
                role_title="Directora General",
                role_category="alto_cargo",
                source_id="transparencia_age",
                ingestion_run_id=r_id,
                organism_id=org_min,
                territory_id="es:ine:ccaa:13",
                start_date="2022-01-01",
                end_date="2025-01-01",
                is_active=0,
            )

            # Company 1: Low capital (3000), rapid award (30d), shared director + address with C2
            c1 = loader.upsert_company(
                name="ALFA OBRAS Y SERVICIOS SL",
                source_id="borme_api",
                ingestion_run_id=r_id,
                nif="B11111111",
                province_code="28",
                domicilio="CALLE SERRANO 45, MADRID",
                constitution_date="2025-03-01",
                capital_euros=3000.0,
                status="active",
            )
            # Company 2: Same address + shared director + contract splitting cluster
            c2 = loader.upsert_company(
                name="BETA CONSULTORES ASOCIADOS SL",
                source_id="borme_api",
                ingestion_run_id=r_id,
                nif="B22222222",
                province_code="28",
                domicilio="C/ SERRANO 45, MADRID",
                constitution_date="2020-01-15",
                capital_euros=60000.0,
                status="active",
            )
            # Company 3: Dissolved / insolvent company receiving award
            c3 = loader.upsert_company(
                name="GAMMA EXTINGUIDA SL",
                source_id="borme_api",
                ingestion_run_id=r_id,
                nif="B33333333",
                province_code="28",
                constitution_date="2018-05-01",
                capital_euros=20000.0,
                status="dissolved",
            )

            loader.upsert_company_role(
                company_id=c1,
                person_id=p_alice,
                role="Adm. Unico",
                action_type="nombramiento",
                source_id="borme_api",
                ingestion_run_id=r_id,
                borme_date="2025-03-05",
            )
            loader.upsert_company_role(
                company_id=c2,
                person_id=p_alice,
                role="Apoderada",
                action_type="nombramiento",
                source_id="borme_api",
                ingestion_run_id=r_id,
                borme_date="2025-03-10",
            )

            # High-value rapid contract for C1 (triggers rules 5 & 6 + 1,2,3,4)
            loader.upsert_contract(
                contract_id="ctr:placsp:1001",
                external_id="1001",
                expediente="EXP-2025-1001",
                source_scope="state",
                ccaa_code="13",
                organism_id=org_min,
                territory_id="es:ine:mun:28079",
                title="Contrato mayor infraestructura",
                contract_type="servicios",
                procedure_type="abierto",
                award_amount=250000.0,
                awarded_at="2025-04-01",
                winner_company_id=c1,
                winner_name_raw="ALFA OBRAS Y SERVICIOS SL",
                winner_nif_raw="B11111111",
                source_id="placsp_643",
                ingestion_run_id=r_id,
            )

            # Contract splitting cluster for C2 at Ayto Madrid (3 minor contracts >= 15,000 -> rule 8)
            for idx in range(3):
                loader.upsert_contract(
                    contract_id=f"ctr:placsp:minor:{idx}",
                    external_id=f"MIN-{idx}",
                    expediente=f"MEN-2025-{idx}",
                    source_scope="local",
                    ccaa_code="13",
                    organism_id=org_ayto,
                    territory_id="es:ine:mun:28079",
                    title=f"Asistencia técnica lote {idx}",
                    contract_type="servicios",
                    procedure_type="menor",
                    is_minor_contract=1,
                    award_amount=6000.0,
                    awarded_at=f"2025-05-0{idx + 1}",
                    winner_company_id=c2,
                    winner_name_raw="BETA CONSULTORES ASOCIADOS SL",
                    winner_nif_raw="B22222222",
                    source_id="placsp_643",
                    ingestion_run_id=r_id,
                )

            # Dissolved C3 winning a contract (rule 7)
            loader.upsert_contract(
                contract_id="ctr:placsp:diss:1",
                external_id="DISS-1",
                source_scope="state",
                ccaa_code="13",
                organism_id=org_min,
                territory_id="es:ine:mun:28079",
                title="Suministro empresa disuelta",
                contract_type="suministros",
                procedure_type="abierto",
                award_amount=40000.0,
                awarded_at="2025-06-01",
                winner_company_id=c3,
                source_id="placsp_643",
                ingestion_run_id=r_id,
            )

            # Opaque CCAA subsidy + clear BDNS subsidy (rule 9)
            loader.upsert_subsidy(
                subsidy_id="sub:cat_raisc:opaque1",
                bdns_convocatoria_id="BDNS-777001",
                source_scope="ccaa",
                ccaa_code="09",
                organism_id=org_min,
                beneficiary_name_raw="Benef. no publicable",
                beneficiary_nif_raw="***9999**",
                is_masked_beneficiary=1,
                title="Ayuda innovación",
                amount=45000.0,
                granted_at="2025-05-10",
                source_id="cat_raisc",
                ingestion_run_id=r_id,
            )
            loader.upsert_subsidy(
                subsidy_id="sub:bdns:clear1",
                bdns_convocatoria_id="BDNS-777001",
                source_scope="state",
                ccaa_code="09",
                organism_id=org_min,
                beneficiary_company_id=c2,
                beneficiary_name_raw="BETA CONSULTORES ASOCIADOS SL",
                beneficiary_nif_raw="B22222222",
                is_masked_beneficiary=0,
                title="Ayuda innovación",
                amount=45000.0,
                granted_at="2025-05-12",
                source_id="bdns_api",
                ingestion_run_id=r_id,
            )

        loader.finish_run(r_id, records_read=10, records_upserted=10)

    link_stats = rebuild_links(db_path=db_path)
    assert link_stats["direct_links_written"] >= 15

    weak_stats = discover_weak_links(db_path=db_path)
    expected_rules = {
        "shared_director_contractors",
        "same_address_cluster",
        "electoral_candidate_to_awardee",
        "revolving_door_official",
        "new_company_rapid_award",
        "low_capital_high_award",
        "insolvency_or_dissolution_award",
        "contract_splitting_cluster",
        "opaque_subsidy_unmasked",
    }
    assert expected_rules.issubset(set(weak_stats["by_rule"].keys()))

    # Verify idempotency on second run
    link_stats_2 = rebuild_links(db_path=db_path)
    weak_stats_2 = discover_weak_links(db_path=db_path)
    assert link_stats_2["total_direct_links"] == link_stats["total_direct_links"]
    assert weak_stats_2["total_weak_links"] == weak_stats["total_weak_links"]

    con = connect(readonly=True, db_path=db_path)
    try:
        # Check confidence & hop invariants
        bad_direct = con.execute(
            "SELECT count(*) FROM entity_links WHERE link_kind = 'direct' AND (confidence != 1.0 OR hop_count != 1)"
        ).fetchone()[0]
        bad_weak = con.execute(
            "SELECT count(*) FROM entity_links WHERE link_kind = 'inferred_weak' AND (confidence < 0.35 OR confidence >= 0.95 OR hop_count < 2)"
        ).fetchone()[0]
        assert bad_direct == 0
        assert bad_weak == 0

        # BFS multi-hop exploration from Alice -> Company -> Contract -> Organism
        graph_all = explore_graph(
            con,
            node_type="person",
            node_id=p_alice,
            max_hops=3,
            include_inferred=True,
            limit=100,
        )
        assert graph_all["found"] is True
        edge_kinds = {e["link_kind"] for e in graph_all["edges"]}
        assert edge_kinds == {"direct", "inferred_weak"}
        node_ids = {n["id"] for n in graph_all["nodes"]}
        assert c1 in node_ids and c2 in node_ids and org_min in node_ids and org_ayto in node_ids
        assert any(p["contains_inferred"] for p in graph_all["paths"])

        # Direct-only filter must exclude inferred_weak edges
        graph_direct = explore_graph(
            con,
            node_type="person",
            node_id=p_alice,
            max_hops=3,
            include_inferred=False,
            limit=100,
        )
        assert all(e["link_kind"] == "direct" for e in graph_direct["edges"])
        assert all(not p["contains_inferred"] for p in graph_direct["paths"])
    finally:
        con.close()
