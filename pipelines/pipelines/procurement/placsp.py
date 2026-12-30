"""
PLACSP (Plataforma de Contratación del Sector Público) ATOM/CODICE & Parquet ingestion.

Supports:
- Live ATOM/CODICE feeds: `placsp_643` (State), `placsp_1044` (Aggregated CCAA/Local), `placsp_1143` (Minor contracts)
- Local ATOM/XML files (`--from-local path/to/feed.atom`)
- `BquantFinance/licitaciones-espana` Parquet / ZIP archives (`--from-local path/to/archive.zip` or `.parquet`)
  with strict `SHA256SUMS.txt` verification when present.
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import re
import xml.etree.ElementTree as ET
import zipfile
from datetime import date
from pathlib import Path
from typing import Any

import pyarrow.parquet as pq

from common.db_loader import InvestigationLoader
from common.normalize import (
    infer_admin_level_from_dir3,
    is_masked_nif,
    normalize_dir3,
    normalize_name,
    normalize_nif,
    nuts_to_ccaa,
    nuts_to_province,
    sha1_12,
)
from ._http import bytes_sha256, file_sha256, get_raw_dir as raw_dir, stream_atom_prefix
from .pliegos import extract_codice_documents, fetch_and_parse_pliego

log = logging.getLogger(__name__)

PIPELINE = "procurement"

PLACSP_FEEDS: dict[str, dict[str, str]] = {
    "placsp_643": {
        "url": "https://contrataciondelestado.es/sindicacion/sindicacion_643/licitacionesPerfilesContratanteCompleto3.atom",
        "scope": "state",
    },
    "placsp_1044": {
        "url": "https://contrataciondelestado.es/sindicacion/sindicacion_1044/PlataformasAgregadasSinMenores.atom",
        "scope": "ccaa",
    },
    "placsp_1143": {
        "url": "https://contrataciondelestado.es/sindicacion/sindicacion_1143/contratosMenoresPerfilesContratantes.atom",
        "scope": "state",
    },
}

_CONTRACT_TYPE_MAP: dict[str, str] = {
    "1": "suministros",
    "2": "servicios",
    "3": "obras",
    "21": "concesion",
    "22": "concesion",
    "31": "concesion",
    "32": "concesion",
    "40": "privado",
    "50": "privado",
}

_PROCEDURE_TYPE_MAP: dict[str, str] = {
    "1": "abierto",
    "2": "restringido",
    "3": "negociado",
    "4": "negociado",
    "5": "negociado",
    "6": "negociado",
    "7": "marco",
    "8": "otro",
    "9": "menor",
    "10": "marco",
    "100": "abierto",
}

_PERSON_NIF_RE = re.compile(r"^(?:\d{8}[A-Z]|[XYZ]\d{7}[A-Z])$")
_LEGAL_ENTITY_TOKENS: tuple[str, ...] = (
    "SL", "SA", "SLU", "SAU", "SLL", "SAL", "SLNE", "SLP",
    "COOP", "SCOOP", "ASOCIACION", "FUNDACION", "UTE",
)
_LEGAL_ENTITY_PHRASES: tuple[str, ...] = (
    "S L", "S A", "S L U", "S A U", "S L L", "S A L", "S COOP",
    "SOCIEDAD LIMITADA", "SOCIEDAD ANONIMA", "UNION TEMPORAL",
)


def _has_legal_form_token(name: str | None) -> bool:
    if not name:
        return False
    norm = normalize_name(name)
    tokens = set(norm.split())
    if tokens & set(_LEGAL_ENTITY_TOKENS):
        return True
    padded = f" {norm} "
    return any(f" {phrase} " in padded for phrase in _LEGAL_ENTITY_PHRASES)


def _localname(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _find_first(el: ET.Element | None, *path: str) -> ET.Element | None:
    if el is None:
        return None
    cur: ET.Element | None = el
    for name in path:
        if cur is None:
            return None
        nxt = None
        for ch in cur:
            if _localname(ch.tag) == name:
                nxt = ch
                break
        cur = nxt
    return cur


def _find_all(el: ET.Element | None, name: str) -> list[ET.Element]:
    if el is None:
        return []
    return [ch for ch in el if _localname(ch.tag) == name]


def _text(el: ET.Element | None, *path: str) -> str | None:
    target = _find_first(el, *path) if path else el
    if target is not None and target.text:
        val = target.text.strip()
        return val or None
    return None


def _to_float(val: Any) -> float | None:
    if val is None or val == "":
        return None
    if isinstance(val, (int, float)):
        return float(val)
    s = str(val).strip().replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return None


def _to_int(val: Any) -> int | None:
    if val is None or val == "":
        return None
    if isinstance(val, int):
        return val
    try:
        return int(float(str(val).strip()))
    except ValueError:
        return None


def _date_only(val: str | None) -> str | None:
    if not val:
        return None
    s = val.strip()
    m = re.match(r"(\d{4}-\d{2}-\d{2})", s)
    return m.group(1) if m else s[:10]


def _extract_party_ids(party_el: ET.Element | None) -> tuple[str | None, str | None, str | None]:
    """Return `(dir3, nif, name)` from a CODICE `<cac:Party>` or `<cac:WinningParty>`."""
    if party_el is None:
        return None, None, None
    dir3: str | None = None
    nif: str | None = None
    for pid_el in _find_all(party_el, "PartyIdentification"):
        id_el = _find_first(pid_el, "ID")
        if id_el is None or not id_el.text:
            continue
        raw_val = id_el.text.strip()
        scheme = (id_el.attrib.get("schemeName") or "").strip().upper()
        if scheme == "DIR3":
            dir3 = normalize_dir3(raw_val) or dir3
        elif scheme in ("NIF", "CIF", "DNI", "NIE", "VAT", "NIF/CIF"):
            nif = normalize_nif(raw_val) or raw_val
        elif not nif and normalize_nif(raw_val):
            nif = normalize_nif(raw_val)
    name = _text(party_el, "PartyName", "Name")
    return dir3, nif, name


def parse_placsp_atom_bytes(
    xml_bytes: bytes,
    *,
    source_id: str = "placsp_643",
    default_scope: str = "state",
    since: str | None = None,
    until: str | None = None,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    """Parse PLACSP ATOM/CODICE XML bytes into normalized contract + organism + document dicts."""
    if not xml_bytes or xml_bytes.lstrip()[:200].lower().startswith((b"<!doctype html", b"<html")):
        raise ValueError(f"PLACSP payload for {source_id} is empty or HTML/WAF instead of ATOM XML")

    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError as exc:
        raise ValueError(f"Malformed PLACSP ATOM XML for {source_id}: {exc}") from exc

    entries = [ch for ch in root if _localname(ch.tag) == "entry"]
    records: list[dict[str, Any]] = []

    for entry in entries:
        folder = _find_first(entry, "ContractFolderStatus")
        if folder is None:
            continue

        atom_id = _text(entry, "id") or ""
        ext_id = atom_id.rstrip("/").rsplit("/", 1)[-1] if atom_id else None
        expediente = _text(folder, "ContractFolderID")
        external_id = ext_id or expediente
        if not external_id:
            continue

        link_el = _find_first(entry, "link")
        source_url = link_el.attrib.get("href") if link_el is not None else (atom_id or None)
        atom_title = _text(entry, "title")
        updated_at = _text(entry, "updated")
        status_code = _text(folder, "ContractFolderStatusCode")

        # Contracting organism
        loc_party = _find_first(folder, "LocatedContractingParty")
        party_el = _find_first(loc_party, "Party")
        org_dir3, org_nif, org_name = _extract_party_ids(party_el)
        parent_dir3: str | None = None
        parent_el = _find_first(loc_party, "ParentLocatedParty")
        if parent_el is not None:
            p_dir3, _, _ = _extract_party_ids(parent_el)
            if p_dir3 and p_dir3 != org_dir3:
                parent_dir3 = p_dir3

        if not org_name:
            org_name = _text(loc_party, "Party", "Contact", "Name") or "Órgano de contratación desconocido"

        # ProcurementProject
        proj = _find_first(folder, "ProcurementProject")
        title = _text(proj, "Name") or atom_title or f"Expediente {external_id}"
        ctype_raw = _text(proj, "TypeCode")
        contract_type = _CONTRACT_TYPE_MAP.get(ctype_raw or "", ctype_raw)

        budget_el = _find_first(proj, "BudgetAmount")
        estimated_value = _to_float(_text(budget_el, "EstimatedOverallContractAmount"))
        budget_no_vat = _to_float(_text(budget_el, "TaxExclusiveAmount"))
        budget_with_vat = _to_float(_text(budget_el, "TotalAmount"))

        cpv_code = _text(proj, "RequiredCommodityClassification", "ItemClassificationCode")
        nuts_code = _text(proj, "RealizedLocation", "CountrySubentityCode")

        # TenderingProcess
        proc_el = _find_first(folder, "TenderingProcess")
        proc_raw = _text(proc_el, "ProcedureCode")
        urgency_raw = _text(proc_el, "UrgencyCode")
        procedure_type = _PROCEDURE_TYPE_MAP.get(proc_raw or "", proc_raw)
        is_emergency = 1 if urgency_raw == "3" else 0
        if is_emergency:
            procedure_type = "emergencia"
        is_minor = 1 if (source_id == "placsp_1143" or procedure_type == "menor") else 0
        if is_minor and not procedure_type:
            procedure_type = "menor"

        # TenderResult(s)
        results = _find_all(folder, "TenderResult")
        award_dates: list[str] = []
        offers_list: list[int] = []
        award_no_vat_sum = 0.0
        has_award_no_vat = False
        award_vat_sum = 0.0
        has_award_vat = False
        winner_nif_raw: str | None = None
        winner_name_raw: str | None = None
        winner_nuts: str | None = None
        winner_is_sme: int | None = None

        for res in results:
            ad = _date_only(_text(res, "AwardDate"))
            if ad:
                award_dates.append(ad)
            no = _to_int(_text(res, "ReceivedTenderQuantity"))
            if no is not None:
                offers_list.append(no)
            sme_txt = (_text(res, "SMEAwardedIndicator") or "").lower()
            if sme_txt in ("true", "1", "si", "sí"):
                winner_is_sme = 1
            elif sme_txt in ("false", "0", "no"):
                winner_is_sme = 0 if winner_is_sme is None else winner_is_sme

            wp = _find_first(res, "WinningParty")
            _, w_nif, w_name = _extract_party_ids(wp)
            if w_name and not winner_name_raw:
                winner_name_raw = w_name
            if w_nif and not winner_nif_raw:
                winner_nif_raw = w_nif
            if not winner_nuts:
                winner_nuts = _text(wp, "PhysicalLocation", "CountrySubentityCode")

            lmt = _find_first(res, "AwardedTenderedProject", "LegalMonetaryTotal")
            a_no = _to_float(_text(lmt, "TaxExclusiveAmount"))
            a_vat = _to_float(_text(lmt, "PayableAmount"))
            if a_no is not None:
                award_no_vat_sum += a_no
                has_award_no_vat = True
            if a_vat is not None:
                award_vat_sum += a_vat
                has_award_vat = True

        awarded_at = max(award_dates) if award_dates else None
        num_offers = max(offers_list) if offers_list else None
        award_amount = round(award_no_vat_sum, 2) if has_award_no_vat else None
        award_amount_with_vat = round(award_vat_sum, 2) if has_award_vat else None

        # Notice dates / documents
        published_dates: list[str] = []
        for notice in _find_all(folder, "ValidNoticeInfo"):
            for st in _find_all(notice, "AdditionalPublicationStatus"):
                for ref in _find_all(st, "AdditionalPublicationDocumentReference"):
                    d = _date_only(_text(ref, "IssueDate"))
                    if d:
                        published_dates.append(d)
        published_at = min(published_dates) if published_dates else _date_only(updated_at)

        # Date filtering
        ref_date = awarded_at or published_at
        if since and ref_date and ref_date < since:
            continue
        if until and ref_date and ref_date > until:
            continue

        documents = extract_codice_documents(folder, published_at=published_at)

        # Infer scope and CCAA
        ccaa_code = nuts_to_ccaa(nuts_code)
        admin_lvl = infer_admin_level_from_dir3(org_dir3)
        scope = default_scope
        if admin_lvl == "local":
            scope = "local"
        elif admin_lvl == "ccaa":
            scope = "ccaa"
        elif admin_lvl == "age":
            scope = "state"

        records.append(
            {
                "external_id": external_id,
                "expediente": expediente,
                "source_scope": scope,
                "ccaa_code": ccaa_code,
                "province_code": nuts_to_province(nuts_code),
                "nuts_code": nuts_code,
                "title": title,
                "contract_type": contract_type,
                "procedure_type": procedure_type,
                "status_code": status_code,
                "cpv_code": cpv_code,
                "estimated_value": estimated_value,
                "budget_no_vat": budget_no_vat,
                "budget_with_vat": budget_with_vat,
                "award_amount": award_amount,
                "award_amount_with_vat": award_amount_with_vat,
                "num_offers": num_offers,
                "is_minor_contract": is_minor,
                "is_emergency": is_emergency,
                "published_at": published_at,
                "awarded_at": awarded_at,
                "updated_at": updated_at,
                "source_url": source_url,
                "organism": {
                    "dir3_code": org_dir3,
                    "nif": org_nif,
                    "name": org_name,
                    "parent_dir3": parent_dir3,
                    "admin_level": admin_lvl,
                    "ccaa_code": ccaa_code,
                    "province_code": nuts_to_province(nuts_code),
                },
                "winner": {
                    "name": winner_name_raw,
                    "nif": winner_nif_raw,
                    "nuts_code": winner_nuts,
                    "is_sme": winner_is_sme,
                },
                "documents": documents,
            }
        )
        if limit is not None and len(records) >= limit:
            break

    return records


def verify_sha256sums(target_path: Path, sums_file: Path | None = None) -> None:
    """
    Verify `target_path` against `SHA256SUMS.txt` (in `sums_file` or `target_path.parent / 'SHA256SUMS.txt'`).
    Raises `ValueError` on checksum mismatch.
    """
    candidate = sums_file or (target_path.parent / "SHA256SUMS.txt")
    if not candidate.exists():
        return
    expected: dict[str, str] = {}
    for line in candidate.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if len(parts) >= 2:
            digest = parts[0].lower()
            fname = parts[-1].lstrip("*").split("/")[-1]
            expected[fname] = digest
    if target_path.name in expected:
        actual = file_sha256(target_path).lower()
        if actual != expected[target_path.name]:
            raise ValueError(
                f"SHA-256 mismatch for {target_path.name}: expected {expected[target_path.name]}, got {actual}"
            )


def _parquet_row_to_record(row: dict[str, Any], *, default_scope: str) -> dict[str, Any] | None:
    def _pick(*keys: str) -> Any:
        for k in keys:
            if k in row and row[k] not in (None, ""):
                return row[k]
        return None

    external_id = str(
        _pick("external_id", "id_licitacion", "id", "expediente", "codi_expedient") or ""
    ).strip()
    if not external_id:
        return None

    expediente = _pick("expediente", "codi_expedient", "contract_folder_id")
    title = str(_pick("title", "titulo", "objeto", "objeto_contrato", "denominacio") or f"Contrato {external_id}").strip()
    org_name = str(_pick("organo_contratante", "nombre_organo", "organism_name", "nom_organ") or "Órgano de contratación").strip()
    org_dir3 = normalize_dir3(_pick("dir3_organo", "codi_dir3", "dir3"))
    org_nif = normalize_nif(_pick("nif_organo", "cif_organo"))
    nuts_code = _pick("nuts", "nuts_code", "codi_nuts")
    if nuts_code:
        nuts_code = str(nuts_code).strip().upper()
    ccaa_code = _pick("ccaa_code", "ccaa")
    if ccaa_code:
        ccaa_code = str(ccaa_code).strip().zfill(2)
    else:
        ccaa_code = nuts_to_ccaa(nuts_code)

    proc_raw = _pick("procedimiento", "procedure_type", "tipo_procedimiento")
    proc_norm = normalize_name(str(proc_raw)) if proc_raw else ""
    is_minor = 1 if ("MENOR" in proc_norm or str(_pick("es_menor", "is_minor_contract") or "") in ("1", "True", "true")) else 0
    is_emergency = 1 if ("EMERGENCIA" in proc_norm or str(_pick("es_emergencia", "is_emergency") or "") in ("1", "True", "true")) else 0

    documents_raw = _pick("documentos", "documents")
    documents: list[dict[str, Any]] = []
    if isinstance(documents_raw, str) and documents_raw.strip().startswith("["):
        try:
            parsed_docs = json.loads(documents_raw)
            if isinstance(parsed_docs, list):
                documents = parsed_docs
        except Exception:
            pass
    elif isinstance(documents_raw, list):
        documents = documents_raw

    admin_lvl = infer_admin_level_from_dir3(org_dir3)
    scope = default_scope
    if admin_lvl == "local":
        scope = "local"
    elif admin_lvl == "ccaa":
        scope = "ccaa"

    return {
        "external_id": external_id,
        "expediente": str(expediente).strip() if expediente else None,
        "source_scope": scope,
        "ccaa_code": ccaa_code,
        "province_code": nuts_to_province(nuts_code),
        "nuts_code": nuts_code,
        "title": title,
        "contract_type": _pick("tipo_contrato", "contract_type"),
        "procedure_type": str(proc_raw).strip() if proc_raw else ("menor" if is_minor else None),
        "status_code": _pick("estado", "status_code"),
        "cpv_code": str(_pick("cpv", "cpv_code", "codi_cpv") or "").strip() or None,
        "estimated_value": _to_float(_pick("valor_estimado", "estimated_value")),
        "budget_no_vat": _to_float(_pick("presupuesto_sin_iva", "budget_no_vat")),
        "budget_with_vat": _to_float(_pick("presupuesto_con_iva", "budget_with_vat")),
        "award_amount": _to_float(_pick("importe_adjudicacion_sin_iva", "importe_adjudicacion", "award_amount")),
        "award_amount_with_vat": _to_float(_pick("importe_adjudicacion_con_iva", "award_amount_with_vat")),
        "num_offers": _to_int(_pick("num_ofertas", "num_offers")),
        "is_minor_contract": is_minor,
        "is_emergency": is_emergency,
        "published_at": _date_only(str(_pick("fecha_publicacion", "published_at") or "") or None),
        "awarded_at": _date_only(str(_pick("fecha_adjudicacion", "awarded_at") or "") or None),
        "updated_at": _date_only(str(_pick("fecha_actualizacion", "updated_at") or "") or None),
        "source_url": _pick("url", "source_url", "enlace"),
        "organism": {
            "dir3_code": org_dir3,
            "nif": org_nif,
            "name": org_name,
            "parent_dir3": None,
            "admin_level": admin_lvl,
            "ccaa_code": ccaa_code,
            "province_code": nuts_to_province(nuts_code),
        },
        "winner": {
            "name": _pick("adjudicatario", "winner_name", "denominacio_adjudicatari"),
            "nif": _pick("nif_adjudicatario", "winner_nif", "identificacio_adjudicatari"),
            "nuts_code": None,
            "is_sme": _to_int(_pick("es_pyme", "is_sme")),
        },
        "documents": documents,
    }


def parse_licitaciones_parquet_or_zip(
    path: Path,
    *,
    default_scope: str = "state",
    since: str | None = None,
    until: str | None = None,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    """
    Parse a `BquantFinance/licitaciones-espana` `.parquet` or `.zip` archive,
    verifying `SHA256SUMS.txt` when present in the archive or sibling directory.
    """
    if not path.exists():
        raise FileNotFoundError(f"Procurement archive not found: {path}")

    verify_sha256sums(path)

    records: list[dict[str, Any]] = []

    def _consume_parquet_table(table) -> None:
        for row in table.to_pylist():
            rec = _parquet_row_to_record(row, default_scope=default_scope)
            if rec is None:
                continue
            ref_date = rec.get("awarded_at") or rec.get("published_at")
            if since and ref_date and ref_date < since:
                continue
            if until and ref_date and ref_date > until:
                continue
            records.append(rec)
            if limit is not None and len(records) >= limit:
                break

    if path.suffix.lower() == ".zip":
        with zipfile.ZipFile(path, "r") as zf:
            names = zf.namelist()
            if "SHA256SUMS.txt" in names:
                expected_inner: dict[str, str] = {}
                for line in zf.read("SHA256SUMS.txt").decode("utf-8").splitlines():
                    parts = line.strip().split()
                    if len(parts) >= 2:
                        expected_inner[parts[-1].lstrip("*")] = parts[0].lower()
                for member, digest in expected_inner.items():
                    if member in names:
                        actual = hashlib.sha256(zf.read(member)).hexdigest().lower()
                        if actual != digest:
                            raise ValueError(
                                f"SHA-256 mismatch inside {path.name} for {member}: expected {digest}, got {actual}"
                            )
            pq_members = sorted(n for n in names if n.lower().endswith(".parquet"))
            if not pq_members:
                raise ValueError(f"No .parquet files found inside {path}")
            for member in pq_members:
                if limit is not None and len(records) >= limit:
                    break
                buf = io.BytesIO(zf.read(member))
                _consume_parquet_table(pq.read_table(buf))
    elif path.suffix.lower() == ".parquet":
        _consume_parquet_table(pq.read_table(path))
    else:
        raise ValueError(f"Unsupported Parquet/ZIP format: {path}")

    return records


def persist_contract_records(
    loader: InvestigationLoader,
    records: list[dict[str, Any]],
    *,
    source_id: str,
    run_id: str,
    raw_sha256: str | None = None,
    parse_pliegos: bool = False,
    pliegos_raw_dir: Path | None = None,
) -> tuple[int, int, int]:
    """Persist normalized procurement records into `public_organisms`, `companies`/`people`, `contracts`, and `tender_documents`."""
    read_count = 0
    upserted = 0
    skipped = 0

    with loader.con:
        for rec in records:
            read_count += 1
            try:
                org = rec["organism"]
                org_id = loader.upsert_organism(
                    name=org["name"],
                    source_id=source_id,
                    ingestion_run_id=run_id,
                    dir3_code=org.get("dir3_code"),
                    nif=org.get("nif"),
                    admin_level=org.get("admin_level"),
                    parent_dir3=org.get("parent_dir3"),
                    ccaa_code=org.get("ccaa_code"),
                    province_code=org.get("province_code"),
                    raw_ref=f"{source_id}:{rec['external_id']}",
                )

                winner = rec.get("winner") or {}
                w_name = (winner.get("name") or "").strip() or None
                w_nif_raw = (winner.get("nif") or "").strip() or None
                w_nif_masked = bool(w_nif_raw and ("*" in w_nif_raw or is_masked_nif(w_nif_raw)))
                w_nif_norm = None if w_nif_masked else normalize_nif(w_nif_raw)
                winner_company_id: str | None = None
                winner_person_id: str | None = None

                if w_nif_norm and _PERSON_NIF_RE.match(w_nif_norm):
                    winner_person_id = loader.upsert_person(
                        full_name=w_name or f"Persona {w_nif_norm}",
                        dni_masked=f"***{w_nif_norm[3:7]}**",
                        source_id=source_id,
                        ingestion_run_id=run_id,
                    )
                elif w_nif_masked:
                    if w_name and _has_legal_form_token(w_name):
                        winner_company_id = loader.upsert_company(
                            name=w_name,
                            nif=None,
                            province_code=nuts_to_province(winner.get("nuts_code")) or rec.get("province_code"),
                            is_sme=winner.get("is_sme"),
                            source_id=source_id,
                            ingestion_run_id=run_id,
                            raw_ref=f"{source_id}:{rec['external_id']}",
                        )
                    elif w_name and not is_masked_nif(w_name) and "NO PUBLICABLE" not in normalize_name(w_name) and normalize_name(w_name) not in ("PERSONA FISICA", "ANONIMO"):
                        w_name_norm = normalize_name(w_name)
                        winner_person_id = loader.upsert_person(
                            person_id=f"pers:masked:{sha1_12(f'{w_nif_raw}|{w_name_norm}')}",
                            full_name=w_name,
                            dni_masked=w_nif_raw,
                            borme_persona_hash=None,
                            is_deanonymized=1,
                            deanonymized_method="native",
                            source_id=source_id,
                            ingestion_run_id=run_id,
                        )
                elif w_nif_norm or (w_name and not is_masked_nif(w_name)):
                    winner_company_id = loader.upsert_company(
                        name=w_name or f"Empresa {w_nif_norm}",
                        nif=w_nif_norm,
                        province_code=nuts_to_province(winner.get("nuts_code")) or rec.get("province_code"),
                        is_sme=winner.get("is_sme"),
                        source_id=source_id,
                        ingestion_run_id=run_id,
                        raw_ref=f"{source_id}:{rec['external_id']}",
                    )

                contract_id = f"ctr:{source_id}:{rec['external_id']}"
                loader.upsert_contract(
                    contract_id=contract_id,
                    external_id=rec["external_id"],
                    expediente=rec.get("expediente"),
                    source_scope=rec["source_scope"],
                    ccaa_code=rec.get("ccaa_code"),
                    organism_id=org_id,
                    title=rec["title"],
                    contract_type=rec.get("contract_type"),
                    procedure_type=rec.get("procedure_type"),
                    status_code=rec.get("status_code"),
                    cpv_code=rec.get("cpv_code"),
                    nuts_code=rec.get("nuts_code"),
                    estimated_value=rec.get("estimated_value"),
                    budget_no_vat=rec.get("budget_no_vat"),
                    budget_with_vat=rec.get("budget_with_vat"),
                    award_amount=rec.get("award_amount"),
                    award_amount_with_vat=rec.get("award_amount_with_vat"),
                    num_offers=rec.get("num_offers"),
                    is_minor_contract=rec.get("is_minor_contract", 0),
                    is_emergency=rec.get("is_emergency", 0),
                    published_at=rec.get("published_at"),
                    awarded_at=rec.get("awarded_at"),
                    updated_at=rec.get("updated_at"),
                    winner_company_id=winner_company_id,
                    winner_person_id=winner_person_id,
                    winner_name_raw=w_name,
                    winner_nif_raw=w_nif_raw,
                    source_url=rec.get("source_url"),
                    source_id=source_id,
                    ingestion_run_id=run_id,
                    raw_sha256=raw_sha256,
                )

                for idx, doc in enumerate(rec.get("documents") or []):
                    doc_url = doc.get("document_url")
                    doc_hash = doc.get("document_hash")
                    mime_type = doc.get("mime_type")
                    summary = doc.get("extracted_text_summary")
                    clauses_json = doc.get("clauses_json")

                    if parse_pliegos and doc_url and doc.get("doc_type") in ("PCAP", "PPT", "ACTA_ADJ"):
                        save_path = (
                            pliegos_raw_dir / f"{rec['external_id']}_{doc.get('doc_type')}_{idx}.bin"
                            if pliegos_raw_dir is not None
                            else None
                        )
                        parsed_doc = fetch_and_parse_pliego(doc_url, raw_save_path=save_path)
                        if parsed_doc.get("document_hash"):
                            doc_hash = parsed_doc["document_hash"]
                        if parsed_doc.get("mime_type"):
                            mime_type = parsed_doc["mime_type"]
                        if parsed_doc.get("extracted_text_summary"):
                            summary = parsed_doc["extracted_text_summary"]
                        if parsed_doc.get("clauses_json"):
                            clauses_json = parsed_doc["clauses_json"]

                    loader.upsert_tender_document(
                        contract_id=contract_id,
                        doc_type=doc.get("doc_type") or "OTRO",
                        title=doc.get("title") or doc.get("doc_type") or "Documento",
                        source_id=source_id,
                        ingestion_run_id=run_id,
                        document_url=doc_url,
                        document_hash=doc_hash,
                        mime_type=mime_type,
                        published_at=doc.get("published_at") or rec.get("published_at"),
                        extracted_text_summary=summary,
                        clauses_json=clauses_json,
                    )
                upserted += 1
            except Exception as exc:
                skipped += 1
                log.warning("Skipped PLACSP record %s: %s", rec.get("external_id"), exc)

    return read_count, upserted, skipped


def ingest_placsp_source(
    loader: InvestigationLoader,
    *,
    source_id: str = "placsp_643",
    limit: int | None = 100,
    since: str | None = None,
    until: str | None = None,
    parse_pliegos: bool = False,
    from_local: Path | None = None,
) -> dict[str, Any]:
    """Ingest one PLACSP feed (`placsp_643`, `placsp_1044`, `placsp_1143`) or local ATOM/Parquet/ZIP."""
    if source_id not in PLACSP_FEEDS and source_id != "licitaciones_espana":
        raise ValueError(f"Unknown PLACSP source_id={source_id!r}")

    retrieved = date.today().isoformat()
    rdir = raw_dir(PIPELINE, retrieved)
    feed_cfg = PLACSP_FEEDS.get(source_id, {"url": "", "scope": "state"})
    default_scope = feed_cfg["scope"]

    if from_local is not None:
        raw_path = Path(from_local)
        if not raw_path.exists():
            raise FileNotFoundError(f"Local PLACSP file not found: {raw_path}")
        digest = file_sha256(raw_path)
    else:
        raw_path = rdir / f"{source_id}.atom"
        xml_bytes = stream_atom_prefix(
            feed_cfg["url"],
            max_entries=limit if (not since and not until) else None,
        )
        partial = raw_path.with_suffix(".atom.part")
        partial.write_bytes(xml_bytes)
        partial.replace(raw_path)
        digest = bytes_sha256(xml_bytes)

    run_id = loader.start_run(
        source_id=source_id,
        pipeline_name=f"procurement:{source_id}",
        raw_path=raw_path,
        raw_sha256=digest,
        meta={"limit": limit, "since": since, "until": until, "parse_pliegos": parse_pliegos},
    )

    try:
        if raw_path.suffix.lower() in (".parquet", ".zip"):
            records = parse_licitaciones_parquet_or_zip(
                raw_path,
                default_scope=default_scope,
                since=since,
                until=until,
                limit=limit,
            )
        else:
            xml_bytes = raw_path.read_bytes()
            records = parse_placsp_atom_bytes(
                xml_bytes,
                source_id=source_id,
                default_scope=default_scope,
                since=since,
                until=until,
                limit=limit,
            )

        read_n, upserted_n, skipped_n = persist_contract_records(
            loader,
            records,
            source_id=source_id,
            run_id=run_id,
            raw_sha256=digest,
            parse_pliegos=parse_pliegos,
            pliegos_raw_dir=rdir / "pliegos" if parse_pliegos else None,
        )
        loader.finish_run(
            run_id,
            records_read=read_n,
            records_upserted=upserted_n,
            records_skipped=skipped_n,
            coverage_status="full_direct" if source_id == "placsp_643" else "placsp_aggregated",
        )
        return {
            "source_id": source_id,
            "run_id": run_id,
            "status": "success",
            "read": read_n,
            "upserted": upserted_n,
            "skipped": skipped_n,
            "raw_sha256": digest,
        }
    except Exception as exc:
        loader.fail_run(
            run_id,
            str(exc),
            coverage_status="unavailable_with_reason",
        )
        raise
