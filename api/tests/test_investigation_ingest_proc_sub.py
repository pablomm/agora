"""Tests for Milestone M2: Procurement (PLACSP + Pliegos + CCAA), Subsidies (BDNS + CCAA), Export & Catalog."""

from __future__ import annotations

import hashlib
import io
import json
import sys
import zipfile
from pathlib import Path
from unittest.mock import patch

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

REPO = Path(__file__).resolve().parents[2]
PIPELINES_DIR = REPO / "pipelines"
if str(PIPELINES_DIR) not in sys.path:
    sys.path.insert(0, str(PIPELINES_DIR))

from agora_api.catalog import build as catalog_build
from agora_api.investigation.db import connect
from common.db_loader import InvestigationLoader
from pipelines.investigation.export import EXPORT_SPECS, export_investigation_parquet
from pipelines.procurement._http import assert_not_waf_payload
from pipelines.procurement.ccaa_procurement import parse_cat_pscp_rows, run_ccaa_procurement
from pipelines.procurement.placsp import persist_contract_records
from pipelines.procurement.pliegos import (
    extract_html_text,
    extract_pdf_text,
    fetch_and_parse_pliego,
    parse_pliego_clauses,
)
from pipelines.procurement.run import ingest_procurement
from pipelines.subsidies.bdns import parse_bdns_beneficiary
from pipelines.subsidies.ccaa_subsidies import run_ccaa_subsidies
from pipelines.subsidies.run import ingest_subsidies


def _build_minimal_pdf(text_lines: list[str]) -> bytes:
    """Build a valid minimal PDF 1.4 binary containing `text_lines` readable by `pypdf.PdfReader`."""
    escaped = []
    for ln in text_lines:
        s = ln.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        # Encode Latin-1 characters cleanly for Helvetica WinAnsiEncoding
        escaped.append(f"({s}) Tj T*")
    stream_body = "BT\n/F1 11 Tf\n14 TL\n50 760 Td\n" + "\n".join(escaped) + "\nET\n"
    stream_bytes = stream_body.encode("latin-1", errors="replace")

    objs: list[bytes] = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>\nendobj\n",
        f"4 0 obj\n<< /Length {len(stream_bytes)} >>\nstream\n".encode("ascii")
        + stream_bytes
        + b"endstream\nendobj\n",
        b"5 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>\nendobj\n",
    ]

    out = bytearray(b"%PDF-1.4\n")
    offsets: list[int] = [0]
    for obj in objs:
        offsets.append(len(out))
        out.extend(obj)

    xref_pos = len(out)
    out.extend(f"xref\n0 {len(objs) + 1}\n".encode("ascii"))
    out.extend(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    out.extend(
        f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii")
    )
    return bytes(out)


SAMPLE_CODICE_ATOM = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom"
      xmlns:cbc="urn:dgpe:names:draft:codice:schema:xsd:CommonBasicComponents-2"
      xmlns:cac="urn:dgpe:names:draft:codice:schema:xsd:CommonAggregateComponents-2"
      xmlns:cbc-place-ext="urn:dgpe:names:draft:codice-place-ext:schema:xsd:CommonBasicComponents-2"
      xmlns:cac-place-ext="urn:dgpe:names:draft:codice-place-ext:schema:xsd:CommonAggregateComponents-2">
  <entry>
    <id>https://contrataciondelestado.es/sindicacion/licitacionesPerfilContratante/900001</id>
    <link href="https://contrataciondelestado.es/wps/poc?uri=deeplink:detalle&amp;idEvl=TEST1" />
    <title>Servicio de ciberseguridad integral</title>
    <updated>2026-06-15T10:00:00+02:00</updated>
    <cac-place-ext:ContractFolderStatus>
      <cbc:ContractFolderID>EXP-2026-001</cbc:ContractFolderID>
      <cbc-place-ext:ContractFolderStatusCode>ADJ</cbc-place-ext:ContractFolderStatusCode>
      <cac-place-ext:LocatedContractingParty>
        <cac:Party>
          <cac:PartyIdentification><cbc:ID schemeName="DIR3">E00003902</cbc:ID></cac:PartyIdentification>
          <cac:PartyIdentification><cbc:ID schemeName="NIF">S2826000H</cbc:ID></cac:PartyIdentification>
          <cac:PartyName><cbc:Name>Ministerio de Hacienda</cbc:Name></cac:PartyName>
        </cac:Party>
        <cac-place-ext:ParentLocatedParty>
          <cac:PartyIdentification><cbc:ID schemeName="DIR3">EA9999999</cbc:ID></cac:PartyIdentification>
          <cac:PartyName><cbc:Name>ADMINISTRACION GENERAL DEL ESTADO</cbc:Name></cac:PartyName>
        </cac-place-ext:ParentLocatedParty>
      </cac-place-ext:LocatedContractingParty>
      <cac:ProcurementProject>
        <cbc:Name>Servicio de ciberseguridad integral</cbc:Name>
        <cbc:TypeCode>2</cbc:TypeCode>
        <cac:BudgetAmount>
          <cbc:EstimatedOverallContractAmount currencyID="EUR">240000.00</cbc:EstimatedOverallContractAmount>
          <cbc:TotalAmount currencyID="EUR">145200.00</cbc:TotalAmount>
          <cbc:TaxExclusiveAmount currencyID="EUR">120000.00</cbc:TaxExclusiveAmount>
        </cac:BudgetAmount>
        <cac:RequiredCommodityClassification>
          <cbc:ItemClassificationCode>72000000</cbc:ItemClassificationCode>
        </cac:RequiredCommodityClassification>
        <cac:RealizedLocation>
          <cbc:CountrySubentityCode>ES300</cbc:CountrySubentityCode>
        </cac:RealizedLocation>
      </cac:ProcurementProject>
      <cac:TenderingProcess>
        <cbc:ProcedureCode>1</cbc:ProcedureCode>
        <cbc:UrgencyCode>1</cbc:UrgencyCode>
      </cac:TenderingProcess>
      <cac:TenderResult>
        <cbc:AwardDate>2026-06-10</cbc:AwardDate>
        <cbc:ReceivedTenderQuantity>4</cbc:ReceivedTenderQuantity>
        <cbc:SMEAwardedIndicator>true</cbc:SMEAwardedIndicator>
        <cac:WinningParty>
          <cac:PartyIdentification><cbc:ID schemeName="NIF">B12345678</cbc:ID></cac:PartyIdentification>
          <cac:PartyName><cbc:Name>CIBERDEFENSA IBERICA S.L.</cbc:Name></cac:PartyName>
          <cac:PhysicalLocation><cbc:CountrySubentityCode>ES300</cbc:CountrySubentityCode></cac:PhysicalLocation>
        </cac:WinningParty>
        <cac:AwardedTenderedProject>
          <cac:LegalMonetaryTotal>
            <cbc:TaxExclusiveAmount currencyID="EUR">112000.00</cbc:TaxExclusiveAmount>
            <cbc:PayableAmount currencyID="EUR">135520.00</cbc:PayableAmount>
          </cac:LegalMonetaryTotal>
        </cac:AwardedTenderedProject>
      </cac:TenderResult>
      <cac:LegalDocumentReference>
        <cbc:ID>PCAP_2026_001.pdf</cbc:ID>
        <cac:Attachment>
          <cac:ExternalReference>
            <cbc:URI>https://example.invalid/docs/pcap_001.pdf</cbc:URI>
            <cbc:DocumentHash>abc123base64hash==</cbc:DocumentHash>
          </cac:ExternalReference>
        </cac:Attachment>
      </cac:LegalDocumentReference>
      <cac:TechnicalDocumentReference>
        <cbc:ID>PPT_2026_001.html</cbc:ID>
        <cac:Attachment>
          <cac:ExternalReference>
            <cbc:URI>https://example.invalid/docs/ppt_001.html</cbc:URI>
          </cac:ExternalReference>
        </cac:Attachment>
      </cac:TechnicalDocumentReference>
      <cac:AdditionalDocumentReference>
        <cbc:ID>Acta mesa de adjudicacion.pdf</cbc:ID>
        <cbc:DocumentTypeCode>ACTA_ADJ</cbc:DocumentTypeCode>
        <cac:Attachment>
          <cac:ExternalReference>
            <cbc:URI>https://example.invalid/docs/acta_001.pdf</cbc:URI>
          </cac:ExternalReference>
        </cac:Attachment>
      </cac:AdditionalDocumentReference>
      <cac:AdditionalDocumentReference>
        <cbc:ID>Modificacion plazos.pdf</cbc:ID>
        <cbc:DocumentTypeCode>DOC_MOD</cbc:DocumentTypeCode>
        <cac:Attachment>
          <cac:ExternalReference>
            <cbc:URI>https://example.invalid/docs/mod_001.pdf</cbc:URI>
          </cac:ExternalReference>
        </cac:Attachment>
      </cac:AdditionalDocumentReference>
      <cac-place-ext:ValidNoticeInfo>
        <cbc-place-ext:NoticeTypeCode>DOC_CN</cbc-place-ext:NoticeTypeCode>
        <cac-place-ext:AdditionalPublicationStatus>
          <cbc-place-ext:PublicationMediaName>Perfil del contratante</cbc-place-ext:PublicationMediaName>
          <cac-place-ext:AdditionalPublicationDocumentReference>
            <cbc:IssueDate>2026-05-02</cbc:IssueDate>
          </cac-place-ext:AdditionalPublicationDocumentReference>
        </cac-place-ext:AdditionalPublicationStatus>
      </cac-place-ext:ValidNoticeInfo>
    </cac-place-ext:ContractFolderStatus>
  </entry>
</feed>
""".encode("utf-8")


def test_pliegos_pdf_html_parsing_and_clauses(tmp_path: Path) -> None:
    pdf_bytes = _build_minimal_pdf([
        "PLIEGO DE CLAUSULAS ADMINISTRATIVAS PARTICULARES",
        "Solvencia economica: volumen anual de negocios minimo de 250.000,00 EUR.",
        "Criterios evaluables mediante formulas (oferta economica): hasta 60 puntos.",
        "Criterios sometidos a juicio de valor: 40 puntos.",
        "Plazo de presentacion de ofertas: 15 dias naturales desde la publicacion.",
        "No procede la division en lotes del objeto del contrato.",
    ])

    text = extract_pdf_text(pdf_bytes)
    assert "PLIEGO DE CLAUSULAS ADMINISTRATIVAS" in text
    assert "250.000,00 EUR" in text

    summary, clauses = parse_pliego_clauses(text)
    assert len(summary) > 40
    assert any(a["eur"] == 250000.0 for s in clauses["solvency"] for a in s["amounts_eur"])
    assert len(clauses["award_criteria"]) >= 2
    assert any("15 dias naturales" in d for dl in clauses["deadlines"] for d in dl["durations"])
    assert "no_lots" in clauses["flags"]

    html_bytes = b"""<html><body><h1>PPT Tecnico</h1>
    <p>Plazo de ejecucion: 12 meses. Solvencia tecnica minima 120.000 EUR.</p>
    </body></html>"""
    html_text = extract_html_text(html_bytes)
    assert "PPT Tecnico" in html_text
    assert "12 meses" in html_text

    # Mocked HTTP fetch for PDF pliego with raw checksum & save
    raw_save = tmp_path / "raw_pcap.pdf"
    with patch(
        "pipelines.procurement.pliegos.fetch_bytes",
        return_value=(pdf_bytes, {"content-type": "application/pdf"}),
    ):
        parsed = fetch_and_parse_pliego("https://example.invalid/pcap.pdf", raw_save_path=raw_save)
    assert parsed["error"] is None
    assert parsed["mime_type"] == "application/pdf"
    assert parsed["document_hash"] == hashlib.sha256(pdf_bytes).hexdigest()
    assert raw_save.read_bytes() == pdf_bytes
    assert json.loads(parsed["clauses_json"])["solvency"]

    # Corrupt PDF handled cleanly when strict=False and fails loudly when strict=True
    with patch(
        "pipelines.procurement.pliegos.fetch_bytes",
        return_value=(b"%PDF-corrupt-garbage", {"content-type": "application/pdf"}),
    ):
        soft_err = fetch_and_parse_pliego("https://example.invalid/bad.pdf", strict=False)
        assert soft_err["error"] is not None
        with pytest.raises(ValueError, match="Invalid PDF"):
            fetch_and_parse_pliego("https://example.invalid/bad.pdf", strict=True)


def test_placsp_codice_ingestion_pliegos_and_idempotency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGORA_DATA_DIR", str(tmp_path / "data"))
    db_path = tmp_path / "proc.sqlite"
    atom_path = tmp_path / "placsp_643.atom"
    atom_path.write_bytes(SAMPLE_CODICE_ATOM)

    pdf_bytes = _build_minimal_pdf([
        "PCAP Ciberseguridad 2026",
        "Solvencia economica exigida: 180.000,00 EUR.",
        "Oferta economica: 70 puntos.",
        "Plazo de presentacion: 20 dias habiles.",
    ])
    html_bytes = b"<html><body><p>PPT Ciberseguridad: plazo de ejecucion 24 meses.</p></body></html>"

    def fake_fetch_bytes(url: str, **kwargs):
        if url.endswith("pcap_001.pdf"):
            return pdf_bytes, {"content-type": "application/pdf"}
        if url.endswith("ppt_001.html"):
            return html_bytes, {"content-type": "text/html"}
        if url.endswith("acta_001.pdf"):
            return pdf_bytes, {"content-type": "application/pdf"}
        raise RuntimeError(f"Unexpected URL {url}")

    with patch("pipelines.procurement.pliegos.fetch_bytes", side_effect=fake_fetch_bytes):
        res1 = ingest_procurement(
            db_path=db_path,
            source="placsp_643",
            from_local=atom_path,
            parse_pliegos=True,
        )
        res2 = ingest_procurement(
            db_path=db_path,
            source="placsp_643",
            from_local=atom_path,
            parse_pliegos=True,
        )

    assert res1["total_contracts"] == 1
    assert res2["total_contracts"] == 1
    assert res1["total_tender_documents"] == 5
    assert res2["total_tender_documents"] == 5

    con = connect(readonly=True, db_path=db_path)
    try:
        assert con.execute("PRAGMA foreign_key_check").fetchall() == []
        ctr = dict(con.execute("SELECT * FROM contracts").fetchone())
        assert ctr["external_id"] == "900001"
        assert ctr["expediente"] == "EXP-2026-001"
        assert ctr["organism_id"] == "org:dir3:E00003902"
        assert ctr["winner_company_id"] == "comp:nif:B12345678"
        assert ctr["territory_id"] == "es:ine:prov:28"
        assert ctr["ccaa_code"] == "13"
        assert ctr["contract_type"] == "servicios"
        assert ctr["procedure_type"] == "abierto"
        assert ctr["award_amount"] == 112000.0
        assert ctr["num_offers"] == 4

        docs = {
            r["doc_type"]: dict(r)
            for r in con.execute("SELECT * FROM tender_documents WHERE contract_id = ?", (ctr["id"],)).fetchall()
        }
        assert {"PCAP", "PPT", "ACTA_ADJ", "DOC_MOD", "ANUNCIO"} == set(docs)
        assert docs["PCAP"]["document_hash"] == hashlib.sha256(pdf_bytes).hexdigest()
        assert "180.000,00 EUR" in (docs["PCAP"]["extracted_text_summary"] or "")
        assert "24 meses" in (docs["PPT"]["extracted_text_summary"] or "")

        # Idempotent FTS5 & run history
        assert con.execute("SELECT count(*) FROM investigation_fts WHERE entity_kind = 'contract'").fetchone()[0] == 1
        assert con.execute("SELECT count(*) FROM ingestion_runs WHERE source_id = 'placsp_643' AND status = 'success'").fetchone()[0] == 2
    finally:
        con.close()


def test_licitaciones_parquet_zip_and_sha256_verification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGORA_DATA_DIR", str(tmp_path / "data"))
    db_path = tmp_path / "parquet.sqlite"

    table = pa.table(
        {
            "id_licitacion": ["LIC-001", "LIC-002"],
            "expediente": ["2025/A1", "2025/A2"],
            "titulo": ["Obras colegio publico", "Contrato menor papeleria"],
            "organo_contratante": ["Ayuntamiento de Getafe", "Junta de Extremadura"],
            "dir3_organo": ["L01280650", "A11002925"],
            "nuts": ["ES300", "ES431"],
            "procedimiento": ["abierto", "menor"],
            "importe_adjudicacion_sin_iva": [85000.0, 4200.0],
            "adjudicatario": ["CONSTRUCCIONES SUR S.L.", "PAPELERIA MERIDA S.A."],
            "nif_adjudicatario": ["B81112233", "A06112233"],
            "fecha_adjudicacion": ["2025-11-10", "2025-11-12"],
        }
    )
    pq_buf = io.BytesIO()
    pq.write_table(table, pq_buf)
    pq_bytes = pq_buf.getvalue()
    pq_sha = hashlib.sha256(pq_bytes).hexdigest()

    zip_path = tmp_path / "nacional_2025.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("contratos.parquet", pq_bytes)
        zf.writestr("SHA256SUMS.txt", f"{pq_sha}  contratos.parquet\n")

    zip_sha = hashlib.sha256(zip_path.read_bytes()).hexdigest()
    (tmp_path / "SHA256SUMS.txt").write_text(f"{zip_sha}  nacional_2025.zip\n", encoding="utf-8")

    res = ingest_procurement(db_path=db_path, source="licitaciones_espana", from_local=zip_path)
    assert res["total_contracts"] == 2

    # Tampered SHA256SUMS must fail loudly and log failed run
    (tmp_path / "SHA256SUMS.txt").write_text("0" * 64 + "  nacional_2025.zip\n", encoding="utf-8")
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        ingest_procurement(db_path=db_path, source="licitaciones_espana", from_local=zip_path)

    con = connect(readonly=True, db_path=db_path)
    try:
        failed = con.execute(
            "SELECT status, error_message FROM ingestion_runs WHERE source_id = 'licitaciones_espana' ORDER BY started_at DESC LIMIT 1"
        ).fetchone()
        assert failed["status"] == "failed"
        assert "SHA-256 mismatch" in failed["error_message"]
    finally:
        con.close()


def test_ccaa_procurement_isolation_and_waf_rejection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGORA_DATA_DIR", str(tmp_path / "data"))
    db_path = tmp_path / "ccaa_iso.sqlite"

    # Explicit WAF HTML-200 check
    with pytest.raises(ValueError, match="HTML/WAF"):
        assert_not_waf_payload(
            b"<!doctype html><html><title>403 Forbidden</title></html>",
            url="https://example.invalid/api.json",
            content_type="text/html",
            expect_non_html=True,
        )

    cat_pscp_fixture = [
        {
            "id_intern": "PSCP-09-1",
            "codi_expedient": "CAT-2026-01",
            "codi_dir3": "L01080193",
            "nom_organ": "Ajuntament de Barcelona",
            "codi_ine10": "0801930001",
            "nom_ambit": "Entitats de l'administració local",
            "tipus_contracte": "Serveis",
            "procediment": "Obert",
            "fase_publicacio": "Adjudicació",
            "denominacio": "Auditoria energètica edificis municipals",
            "codi_cpv": "71314300-5",
            "codi_nuts": "ES511",
            "identificacio_adjudicatari": "B60123456",
            "denominacio_adjudicatari": "ENERGIA CATALANA S.L.",
            "import_adjudicacio_sense": "45000.50",
            "data_publicacio_contracte": "2026-04-01T00:00:00.000",
            "data_adjudicacio_contracte": "2026-05-15T00:00:00.000",
            "enllac_publicacio": {"url": "https://contractaciopublica.cat/detall/1"},
        }
    ]
    cat_menores_fixture = [
        {
            "any": "2026",
            "codi_d_expedient": "MEN-2026-77",
            "rgan_de_contractaci": "Departament de Cultura",
            "tipus_de_contracte": "Subministraments",
            "objecte_del_contracte": "Material exposició",
            "import_adjudicat_sense_iva": "3500.00",
            "empresa_adjudicat_ria": "GRAFIQUES DEL NORD S.L.",
        }
    ]
    andalucia_ckan_meta = {
        "success": True,
        "result": {
            "results": [
                {
                    "resources": [
                        {"format": "CSV", "url": "https://andalucia.invalid/menores_2026.csv"}
                    ]
                }
            ]
        },
    }
    andalucia_csv = (
        "EXPEDIENTE;ORGANO_CONTRATACION;OBJETO;ADJUDICATARIO;NIF_ADJUDICATARIO;IMPORTE_ADJUDICACION;FECHA_ADJUDICACION;PROCEDIMIENTO\n"
        "AND-2026-99;Consejeria de Salud;Suministro reactivos;BIOTEC SUR S.L.;B41123456;14200,50;2026-05-03;Menor\n"
    ).encode("utf-8")

    def fake_fetch_json(url: str, **kwargs):
        if "ybgg-dgi6" in url:
            return cat_pscp_fixture, json.dumps(cat_pscp_fixture).encode()
        if "qjue-2pk9" in url:
            return cat_menores_fixture, json.dumps(cat_menores_fixture).encode()
        if "api.euskadi.eus" in url:
            # Simulate WAF / 403 block on one CCAA portal
            assert_not_waf_payload(
                b"<html><title>403 Forbidden</title></html>",
                url=url,
                content_type="text/html",
                expect_non_html=True,
            )
        if "juntadeandalucia.es" in url:
            return andalucia_ckan_meta, json.dumps(andalucia_ckan_meta).encode()
        raise RuntimeError(f"Portal temporarily unreachable: {url}")

    def fake_fetch_bytes(url: str, **kwargs):
        if "andalucia.invalid" in url:
            return andalucia_csv, {"content-type": "text/csv"}
        raise RuntimeError(f"HTTP 503 for {url}")

    with (
        patch("pipelines.procurement.ccaa_procurement.fetch_json", side_effect=fake_fetch_json),
        patch("pipelines.procurement.ccaa_procurement.fetch_bytes", side_effect=fake_fetch_bytes),
        InvestigationLoader(db_path=db_path) as loader,
    ):
        res = run_ccaa_procurement(loader, source="all", limit=10)

    # Catalunya + Andalucía + Navarra statutory gap succeeded; Euskadi & others failed cleanly without aborting batch!
    success_ids = {r["source_id"] for r in res["runs"]}
    error_ids = {e["source_id"] for e in res["errors"]}
    assert {"cat_pscp", "cat_menores", "andalucia_proc", "navarra_proc"} <= success_ids
    assert "euskadi_proc" in error_ids

    con = connect(readonly=True, db_path=db_path)
    try:
        assert con.execute("PRAGMA foreign_key_check").fetchall() == []
        assert con.execute("SELECT count(*) FROM contracts").fetchone()[0] == 3

        euskadi_src = con.execute("SELECT coverage_status FROM sources WHERE id = 'euskadi_proc'").fetchone()
        assert euskadi_src["coverage_status"] == "unavailable_with_reason"

        euskadi_run = con.execute(
            "SELECT status, error_message FROM ingestion_runs WHERE source_id = 'euskadi_proc'"
        ).fetchone()
        assert euskadi_run["status"] == "failed"
        assert "HTML/WAF" in euskadi_run["error_message"]

        cat_src = con.execute("SELECT coverage_status FROM sources WHERE id = 'cat_pscp'").fetchone()
        assert cat_src["coverage_status"] == "full_direct"

        # Record-specific Socrata source_url for cat_menores (never bare collection URL)
        cat_men = con.execute("SELECT source_url FROM contracts WHERE external_id = '2026:MEN-2026-77'").fetchone()
        assert cat_men["source_url"] == (
            "https://analisi.transparenciacatalunya.cat/resource/qjue-2pk9.json?codi_d_expedient=MEN-2026-77"
        )
    finally:
        con.close()

    # Fallback record-specific Socrata URL for cat_pscp when enllac_publicacio is missing
    pscp_no_link = parse_cat_pscp_rows([{"id_intern": "PSCP-99", "codi_expedient": "EXP/99/2026", "nom_organ": "Test"}])
    assert pscp_no_link[0]["source_url"] == (
        "https://analisi.transparenciacatalunya.cat/resource/ybgg-dgi6.json?codi_expedient=EXP%2F99%2F2026"
    )


def test_subsidies_bdns_raisc_isolation_and_idempotency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGORA_DATA_DIR", str(tmp_path / "data"))
    db_path = tmp_path / "subs.sqlite"

    # Masked NIF parser check
    masked = parse_bdns_beneficiary("***0456** MARIA LOPEZ PEREZ")
    assert masked["is_masked"] == 1 and masked["is_person"] is True

    bdns_conv_resp = {"totalElements": 2, "content": []}
    bdns_conc_c = {
        "content": [
            {
                "id": 1001,
                "codConcesion": "SB1001",
                "fechaConcesion": "2026-06-01",
                "fechaAlta": "2026-06-02",
                "beneficiario": "B12345678 INNOVACION DIGITAL S.L.",
                "instrumento": "SUBVENCIÓN",
                "importe": 75000.0,
                "ayudaEquivalente": 75000.0,
                "numeroConvocatoria": "883212",
                "convocatoria": "Ayudas I+D 2026",
                "nivel1": "ESTATAL",
                "nivel2": "MINISTERIO DE CIENCIA",
                "nivel3": "CDTI",
                "urlBR": "https://www.boe.es/eli/test",
            }
        ]
    }
    bdns_conc_a = {
        "content": [
            {
                "id": 1002,
                "codConcesion": "SB1002",
                "fechaConcesion": "2026-06-03",
                "fechaAlta": "2026-06-04",
                "beneficiario": "***0456** PERSONA FISICA",
                "instrumento": "SUBVENCIÓN",
                "importe": 1500.0,
                "ayudaEquivalente": 1500.0,
                "numeroConvocatoria": "883212",
                "convocatoria": "Ayudas sociales Catalunya",
                "nivel1": "AUTONOMICA",
                "nivel2": "CATALUÑA",
                "nivel3": "GENERALITAT DE CATALUNYA",
            },
            {
                "id": 1003,
                "codConcesion": "SB1003",
                "fechaConcesion": "2026-06-03",
                "fechaAlta": "2026-06-04",
                "beneficiario": "***0456** MARIA LOPEZ PEREZ",
                "instrumento": "SUBVENCIÓN",
                "importe": 2400.0,
                "ayudaEquivalente": 2400.0,
                "numeroConvocatoria": "883212",
                "convocatoria": "Ayudas sociales nominativas",
                "nivel1": "AUTONOMICA",
                "nivel2": "CATALUÑA",
                "nivel3": "GENERALITAT DE CATALUNYA",
            },
        ]
    }
    raisc_rows = [
        {
            "clau": "BE-26-001-99 [20260603]",
            "codi_raisc": "BE-26-001",
            "codi_bdns": "883212",
            "discriminador_de_la_concessi": "99",
            "t_tol_convocat_ria_castell": "Subvenciones sociales RAISC",
            "tipus_d_instument_d_ajut_1": "Subvención",
            "cif_beneficiari": "Benef. no publicable",
            "ra_social_del_beneficiari": "Benef. no publicable",
            "codi_territorial": "13_08",
            "data_concessi": "2026-06-03T00:00:00.000",
            "import_subvenci_pr_stec_ajut": "1500",
            "import_ajuda_equivalent": "1500",
            "administraci_": "Autonòmica",
            "departament_o_entitat_local_d_adscripci_": "Departament de Drets Socials",
        },
        {
            "clau": "BE-26-001-100 [20260604]",
            "codi_raisc": "BE-26-001",
            "codi_bdns": "883212",
            "discriminador_de_la_concessi": "100",
            "t_tol_convocat_ria_castell": "Subvenciones entidades RAISC",
            "tipus_d_instument_d_ajut_1": "Subvención",
            "cif_beneficiari": "G60999888",
            "ra_social_del_beneficiari": "FUNDACIO EXEMPLE CAT",
            "codi_territorial": "13_08",
            "data_concessi": "2026-06-04T00:00:00.000",
            "import_subvenci_pr_stec_ajut": "12000",
            "import_ajuda_equivalent": "12000",
            "administraci_": "Autonòmica",
            "departament_o_entitat_local_d_adscripci_": "Departament de Drets Socials",
        },
    ]

    def fake_bdns_json(url: str, params=None, **kwargs):
        if "convocatorias/busqueda" in url:
            return bdns_conv_resp, json.dumps(bdns_conv_resp).encode()
        if "concesiones/busqueda" in url:
            ta = (params or {}).get("tipoAdministracion")
            if ta == "C":
                return bdns_conc_c, json.dumps(bdns_conc_c).encode()
            if ta == "A":
                return bdns_conc_a, json.dumps(bdns_conc_a).encode()
            return {"content": []}, b'{"content":[]}'
        raise RuntimeError(f"Unexpected BDNS URL {url}")

    def fake_ccaa_sub_json(url: str, **kwargs):
        if "s9xt-n979" in url:
            return raisc_rows, json.dumps(raisc_rows).encode()
        raise RuntimeError(f"Simulated CCAA portal outage for {url}")

    with (
        patch("pipelines.subsidies.bdns.fetch_json", side_effect=fake_bdns_json),
        patch("pipelines.subsidies.ccaa_subsidies.fetch_json", side_effect=fake_ccaa_sub_json),
    ):
        res1 = ingest_subsidies(db_path=db_path, source="all", limit=20)
        res2 = ingest_subsidies(db_path=db_path, source="all", limit=20)

    assert res1["total_subsidies"] == 5
    assert res2["total_subsidies"] == 5  # Idempotent!
    assert {r["source_id"] for r in res1["runs"]} == {"bdns_api", "cat_raisc"}
    assert len(res1["errors"]) == 3  # andalucia_sub, valencia_sub, euskadi_sub failed cleanly in isolation

    con = connect(readonly=True, db_path=db_path)
    try:
        assert con.execute("PRAGMA foreign_key_check").fetchall() == []
        bdns_auto = dict(con.execute("SELECT * FROM subsidies WHERE id = 'sub:bdns:SB1002'").fetchone())
        assert bdns_auto["ccaa_code"] == "09"
        assert bdns_auto["territory_id"] == "es:ine:ccaa:09"
        assert bdns_auto["is_masked_beneficiary"] == 1
        assert bdns_auto["beneficiary_person_id"] is None

        # Masked natural person with real unmasked name uses pers:masked:<sha1_12> and leaves borme_persona_hash NULL
        bdns_named = dict(con.execute("SELECT * FROM subsidies WHERE id = 'sub:bdns:SB1003'").fetchone())
        assert bdns_named["is_masked_beneficiary"] == 1
        assert bdns_named["beneficiary_person_id"] is not None
        assert bdns_named["beneficiary_person_id"].startswith("pers:masked:")
        named_person = dict(
            con.execute("SELECT * FROM people WHERE id = ?", (bdns_named["beneficiary_person_id"],)).fetchone()
        )
        assert named_person["full_name"] == "MARIA LOPEZ PEREZ"
        assert named_person["borme_persona_hash"] is None

        raisc_anon = dict(
            con.execute("SELECT * FROM subsidies WHERE cod_concesion = 'BE-26-001-99 [20260603]'").fetchone()
        )
        assert raisc_anon["bdns_convocatoria_id"] == "883212"
        assert raisc_anon["is_masked_beneficiary"] == 1
        assert raisc_anon["beneficiary_company_id"] is None
        assert raisc_anon["beneficiary_person_id"] is None

        # Ensure no synthetic 'Benef. no publicable' or 'masked_*' borme_persona_hash row exists in people
        assert (
            con.execute(
                "SELECT count(*) FROM people WHERE lower(coalesce(full_name, '')) LIKE '%no publicable%' OR coalesce(borme_persona_hash, '') LIKE 'masked_%'"
            ).fetchone()[0]
            == 0
        )

        raisc_comp = dict(
            con.execute("SELECT * FROM subsidies WHERE cod_concesion = 'BE-26-001-100 [20260604]'").fetchone()
        )
        assert raisc_comp["beneficiary_company_id"] == "comp:nif:G60999888"
        assert con.execute("SELECT count(*) FROM investigation_fts WHERE entity_kind = 'subsidy'").fetchone()[0] == 5
    finally:
        con.close()


def test_placsp_masked_winner_routing(tmp_path: Path) -> None:
    db_path = tmp_path / "masked_winners.sqlite"
    with InvestigationLoader(db_path=db_path) as loader:
        run_id = loader.start_run("placsp_643", "test_masked")
        records = [
            {
                "external_id": "M1",
                "expediente": "M-1",
                "source_scope": "state",
                "title": "Servicio persona natural enmascarada",
                "organism": {"name": "Organismo Test", "dir3_code": "E00003902"},
                "winner": {"name": "JUAN GARCIA PEREZ", "nif": "***1234**"},
                "documents": [],
            },
            {
                "external_id": "M2",
                "expediente": "M-2",
                "source_scope": "state",
                "title": "Servicio empresa NIF enmascarado",
                "organism": {"name": "Organismo Test", "dir3_code": "E00003902"},
                "winner": {"name": "SERVICIOS DEMO S.L.", "nif": "***9876**"},
                "documents": [],
            },
        ]
        persist_contract_records(loader, records, source_id="placsp_643", run_id=run_id)
        loader.finish_run(run_id, records_read=2, records_upserted=2)

        c1 = dict(loader.con.execute("SELECT * FROM contracts WHERE external_id = 'M1'").fetchone())
        assert c1["winner_company_id"] is None
        assert c1["winner_person_id"] is not None
        assert c1["winner_person_id"].startswith("pers:masked:")
        p1 = dict(loader.con.execute("SELECT * FROM people WHERE id = ?", (c1["winner_person_id"],)).fetchone())
        assert p1["borme_persona_hash"] is None

        c2 = dict(loader.con.execute("SELECT * FROM contracts WHERE external_id = 'M2'").fetchone())
        assert c2["winner_company_id"] is not None
        assert c2["winner_person_id"] is None


def test_investigation_parquet_export_and_catalog_build_reference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Populate a small investigation.sqlite
    data_dir = tmp_path / "data"
    monkeypatch.setenv("AGORA_DATA_DIR", str(data_dir))
    db_path = tmp_path / "export_test.sqlite"
    atom_path = tmp_path / "placsp.atom"
    atom_path.write_bytes(SAMPLE_CODICE_ATOM)
    ingest_procurement(db_path=db_path, source="placsp_643", from_local=atom_path, parse_pliegos=False)

    exp_res = export_investigation_parquet(db_path=db_path)
    out_dir = Path(exp_res["output_dir"])
    assert set(exp_res["tables"].keys()) == set(EXPORT_SPECS.keys())
    assert exp_res["tables"]["contracts"]["rows"] == 1
    assert (out_dir / "contracts.parquet").exists()
    assert (out_dir / "contracts.meta.json").exists()
    meta = json.loads((out_dir / "contracts.meta.json").read_text(encoding="utf-8"))
    assert meta["dataset"] == "investigation_contracts"
    assert len(meta["raw"]["sha256"]) == 64

    # Verify agora_api.catalog.build.build() indexes reference datasets cleanly with CC-BY-4.0
    import shutil
    import sqlite3

    tmp_pipelines = tmp_path / "pipelines"
    (tmp_pipelines / "investigation").mkdir(parents=True)
    shutil.copy(
        REPO / "pipelines" / "pipelines" / "investigation" / "catalog.json",
        tmp_pipelines / "investigation" / "catalog.json",
    )

    cat_target = tmp_path / "test_catalog.sqlite"
    monkeypatch.setattr(catalog_build, "PROCESSED_DIR", data_dir / "processed")
    monkeypatch.setattr(catalog_build, "PIPELINES_DIR", tmp_pipelines)
    monkeypatch.setattr(catalog_build, "CATALOG_DB", cat_target)
    monkeypatch.setattr(catalog_build, "territorial_entities", lambda _con: [catalog_build.COUNTRY])
    monkeypatch.setattr(catalog_build, "load_classifications", lambda _db, _con: None)
    catalog_build.KNOWN_LICENSES.clear()
    catalog_build.CHECKSUMS.clear()

    built_path = catalog_build.build(cat_target)
    assert built_path == cat_target

    db = sqlite3.connect(cat_target)
    try:
        rows = db.execute(
            "SELECT id, kind, license, downloadable, run FROM datasets WHERE pipeline = 'investigation' ORDER BY id"
        ).fetchall()
        assert len(rows) == 8
        assert all(r[1] == "reference" and r[3] == 1 for r in rows)
        ctr_row = next(r for r in rows if r[0] == "investigation_contracts")
        assert json.loads(ctr_row[2])["id"] == "CC-BY-4.0"
        assert json.loads(ctr_row[4])["generated_at"]
    finally:
        db.close()
