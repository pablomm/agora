"""
CODICE tender document metadata extraction and PDF/HTML *pliego* parser.

Extracts `PCAP` (`LegalDocumentReference`), `PPT` (`TechnicalDocumentReference`),
`ACTA_ADJ` / `DOC_MOD` / `ANUNCIO` / `OTRO` (`AdditionalDocumentReference`,
`ValidNoticeInfo`) from PLACSP CODICE XML and optionally downloads & parses
PDF (`pypdf.PdfReader`) or HTML documents to extract text summaries and key clauses
(solvency thresholds, award criteria weights, deadlines).
"""

from __future__ import annotations

import html as html_lib
import io
import json
import logging
import re
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

from pypdf import PdfReader

from common.normalize import normalize_name

from ._http import bytes_sha256, fetch_bytes

log = logging.getLogger(__name__)

_SCRIPT_STYLE_RE = re.compile(r"<(script|style)\b[^>]*>.*?</\1>", re.IGNORECASE | re.DOTALL)
_TAG_RE = re.compile(r"<[^>]+>")
_SPACE_RE = re.compile(r"[ \t\r\f\v]+")
_MULTI_NL_RE = re.compile(r"\n{3,}")

_EURO_AMOUNT_RE = re.compile(
    r"(\d{1,3}(?:[.\s]\d{3})*(?:,\d{1,2})?|\d+(?:[.,]\d{1,2})?)\s*(?:€|eur|euros)\b",
    re.IGNORECASE,
)
_PERCENT_OR_POINTS_RE = re.compile(
    r"(?:hasta\s+)?(\d{1,3}(?:[.,]\d{1,2})?)\s*(%|puntos|ptos\.?)\b",
    re.IGNORECASE,
)
_DEADLINE_RE = re.compile(
    r"(?:plazo\s+(?:de\s+)?(?:presentación|presentacion|ejecución|ejecucion|duración|duracion)"
    r"|fecha\s+límite|fecha\s+limite|hasta\s+el\s+\d{1,2}[/-]\d{1,2}[/-]\d{2,4})"
    r"[^.\n]{0,160}",
    re.IGNORECASE,
)
_DURATION_RE = re.compile(
    r"(\d+\s+(?:días\s+naturales|días\s+hábiles|dias\s+naturales|dias\s+habiles|meses|años|anos))",
    re.IGNORECASE,
)


def _localname(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _child_text(el: ET.Element | None, *names: str) -> str | None:
    if el is None:
        return None
    cur: ET.Element | None = el
    for name in names:
        if cur is None:
            return None
        found = None
        for ch in cur:
            if _localname(ch.tag) == name:
                found = ch
                break
        cur = found
    if cur is not None and cur.text:
        val = cur.text.strip()
        return val or None
    return None


def _guess_mime_type(url: str | None, title: str | None) -> str | None:
    target = f"{url or ''} {title or ''}".lower()
    if ".pdf" in target:
        return "application/pdf"
    if ".html" in target or ".htm" in target:
        return "text/html"
    if ".xml" in target:
        return "application/xml"
    return None


def classify_doc_type(
    element_name: str,
    *,
    doc_type_code: str | None = None,
    title: str | None = None,
) -> str:
    """Map CODICE document reference tag/code/title to Agora `tender_documents.doc_type`."""
    if element_name == "LegalDocumentReference":
        return "PCAP"
    if element_name == "TechnicalDocumentReference":
        return "PPT"

    combined = normalize_name(f"{doc_type_code or ''} {title or ''}")
    if any(tok in combined for tok in ("PCAP", "CLAUSUL", "ADMINISTRAT")):
        return "PCAP"
    if any(tok in combined for tok in ("PPT", "PRESCRIP", "TECNIC")):
        return "PPT"
    if any(tok in combined for tok in ("ACTA", "ADJUDIC", "RESOLUCION", "MESA", "DOC ADJ")):
        return "ACTA_ADJ"
    if any(tok in combined for tok in ("MODIF", "RECTIF", "CORRECCION", "DOC MOD", "PRORROGA")):
        return "DOC_MOD"
    if any(tok in combined for tok in ("ANUNCIO", "CONVOCATORIA", "LICITACION", "DOC CN", "DOC CD")):
        return "ANUNCIO"
    return "OTRO"


def extract_codice_documents(
    folder_el: ET.Element,
    *,
    published_at: str | None = None,
) -> list[dict[str, Any]]:
    """
    Extract normalized document references (`PCAP`, `PPT`, `ACTA_ADJ`, `ANUNCIO`, `DOC_MOD`, `OTRO`)
    from a CODICE `<cac:ContractFolderStatus>` element.
    """
    docs: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str, str]] = set()

    for el in folder_el.iter():
        lname = _localname(el.tag)
        if lname in ("LegalDocumentReference", "TechnicalDocumentReference", "AdditionalDocumentReference"):
            title = _child_text(el, "ID") or _child_text(el, "DocumentType") or lname
            doc_code = _child_text(el, "DocumentTypeCode")
            url = _child_text(el, "Attachment", "ExternalReference", "URI")
            doc_hash = _child_text(el, "Attachment", "ExternalReference", "DocumentHash")
            mime_type = _child_text(el, "Attachment", "EmbeddedDocumentBinaryObject")
            if mime_type is not None:
                mime_type = None
            doc_date = _child_text(el, "IssueDate") or published_at
            doc_type = classify_doc_type(lname, doc_type_code=doc_code, title=title)
            mime_guess = _guess_mime_type(url, title)
            key = (doc_type, url or "", title)
            if key in seen_keys:
                continue
            seen_keys.add(key)
            docs.append(
                {
                    "doc_type": doc_type,
                    "title": title,
                    "document_url": url,
                    "document_hash": doc_hash,
                    "mime_type": mime_guess,
                    "published_at": doc_date,
                }
            )
        elif lname == "ValidNoticeInfo":
            notice_code = _child_text(el, "NoticeTypeCode")
            for status_el in el:
                if _localname(status_el.tag) != "AdditionalPublicationStatus":
                    continue
                media_name = _child_text(status_el, "PublicationMediaName") or "Perfil del contratante"
                for ref_el in status_el:
                    if _localname(ref_el.tag) != "AdditionalPublicationDocumentReference":
                        continue
                    issue_date = _child_text(ref_el, "IssueDate") or published_at
                    url = _child_text(ref_el, "Attachment", "ExternalReference", "URI") or _child_text(ref_el, "URI")
                    doc_type = classify_doc_type("ValidNoticeInfo", doc_type_code=notice_code, title=media_name)
                    title = f"{notice_code or 'ANUNCIO'} · {media_name}"
                    key = (doc_type, url or "", title)
                    if key in seen_keys:
                        continue
                    seen_keys.add(key)
                    docs.append(
                        {
                            "doc_type": doc_type,
                            "title": title,
                            "document_url": url,
                            "document_hash": None,
                            "mime_type": _guess_mime_type(url, title),
                            "published_at": issue_date,
                        }
                    )

    return docs


def extract_pdf_text(pdf_bytes: bytes, *, max_pages: int = 40) -> str:
    """Extract readable text from PDF bytes using `pypdf.PdfReader`."""
    if not pdf_bytes:
        raise ValueError("Empty PDF payload")
    try:
        reader = PdfReader(io.BytesIO(pdf_bytes))
    except Exception as exc:
        raise ValueError(f"Invalid PDF document: {exc}") from exc

    chunks: list[str] = []
    for page in reader.pages[:max_pages]:
        txt = page.extract_text() or ""
        if txt.strip():
            chunks.append(txt.strip())
    return "\n\n".join(chunks).strip()


def extract_html_text(html_bytes: bytes) -> str:
    """Extract readable plain text from an HTML *pliego* document."""
    if not html_bytes:
        raise ValueError("Empty HTML payload")
    for enc in ("utf-8", "cp1252", "latin-1"):
        try:
            raw = html_bytes.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    else:
        raw = html_bytes.decode("utf-8", errors="replace")

    cleaned = _SCRIPT_STYLE_RE.sub(" ", raw)
    cleaned = re.sub(r"</(?:p|div|li|tr|h[1-6]|br)\s*>", "\n", cleaned, flags=re.IGNORECASE)
    cleaned = _TAG_RE.sub(" ", cleaned)
    cleaned = html_lib.unescape(cleaned)
    lines = [_SPACE_RE.sub(" ", ln).strip() for ln in cleaned.splitlines()]
    text = "\n".join(ln for ln in lines if ln)
    return _MULTI_NL_RE.sub("\n\n", text).strip()


def _parse_es_number(num_str: str) -> float | None:
    s = num_str.strip().replace(" ", "")
    if "," in s and "." in s:
        s = s.replace(".", "").replace(",", ".")
    elif "," in s:
        s = s.replace(",", ".")
    elif s.count(".") >= 1:
        parts = s.split(".")
        if len(parts[-1]) == 3:
            s = "".join(parts)
    try:
        return float(s)
    except ValueError:
        return None


def parse_pliego_clauses(text: str) -> tuple[str, dict[str, Any]]:
    """
    Produce a concise `extracted_text_summary` and structured `clauses` dict
    (solvency thresholds, award criteria weights, deadlines, lots/subcontracting).
    """
    cleaned = _MULTI_NL_RE.sub("\n\n", text.strip())
    lines = [ln.strip() for ln in cleaned.splitlines() if ln.strip()]
    summary = " ".join(lines)[:600].strip()

    clauses: dict[str, Any] = {
        "solvency": [],
        "award_criteria": [],
        "deadlines": [],
        "flags": [],
    }

    for ln in lines:
        low = ln.lower()
        # Solvency clauses
        if any(k in low for k in ("solvencia", "volumen anual de negocios", "patrimonio neto", "experiencia previa")):
            amounts = [
                {"raw": m.group(0), "eur": _parse_es_number(m.group(1))}
                for m in _EURO_AMOUNT_RE.finditer(ln)
            ]
            clauses["solvency"].append({"excerpt": ln[:240], "amounts_eur": amounts})

        # Award criteria weights
        if any(
            k in low
            for k in (
                "criterio",
                "evaluables mediante fórmulas",
                "evaluables mediante formulas",
                "juicio de valor",
                "oferta económica",
                "oferta economica",
                "ponderación",
                "ponderacion",
                "puntuación",
                "puntuacion",
            )
        ):
            weights = [
                {"raw": m.group(0), "value": _parse_es_number(m.group(1)), "unit": m.group(2).lower()}
                for m in _PERCENT_OR_POINTS_RE.finditer(ln)
            ]
            kind = "subjective" if "juicio de valor" in low or "subjetiv" in low else (
                "price_or_formula" if any(t in low for t in ("precio", "económ", "econom", "fórmula", "formula", "automátic", "automatic")) else "other"
            )
            if weights or kind != "other":
                clauses["award_criteria"].append(
                    {"kind": kind, "excerpt": ln[:240], "weights": weights}
                )

        # Deadlines / durations
        if _DEADLINE_RE.search(ln) or any(k in low for k in ("plazo de presentación", "plazo de ejecución", "duración del contrato")):
            durations = [m.group(1) for m in _DURATION_RE.finditer(ln)]
            clauses["deadlines"].append({"excerpt": ln[:240], "durations": durations})

    joined_low = normalize_name(cleaned)
    if "NO PROCEDE LA DIVISION EN LOTES" in joined_low or "SIN DIVISION EN LOTES" in joined_low:
        clauses["flags"].append("no_lots")
    elif "LOTE 1" in joined_low or "DIVISION EN LOTES" in joined_low:
        clauses["flags"].append("divided_into_lots")
    if "PROCEDIMIENTO NEGOCIADO SIN PUBLICIDAD" in joined_low:
        clauses["flags"].append("negotiated_no_publicity")
    if "TRAMITACION DE EMERGENCIA" in joined_low:
        clauses["flags"].append("emergency_procedure")

    # Bound list sizes for compact JSON storage
    clauses["solvency"] = clauses["solvency"][:10]
    clauses["award_criteria"] = clauses["award_criteria"][:15]
    clauses["deadlines"] = clauses["deadlines"][:10]
    return summary, clauses


def parse_pliego_bytes(
    data: bytes,
    *,
    content_type: str = "",
    url: str | None = None,
) -> dict[str, Any]:
    """Parse raw *pliego* bytes (PDF or HTML/text) and compute SHA-256 + clauses."""
    digest = bytes_sha256(data)
    ctype = content_type.lower()
    is_pdf = data.lstrip()[:5] == b"%PDF-" or "application/pdf" in ctype or (url or "").lower().endswith(".pdf")

    if is_pdf:
        text = extract_pdf_text(data)
        mime_type = "application/pdf"
    elif "html" in ctype or b"<html" in data[:1024].lower() or b"<!doctype html" in data[:1024].lower():
        text = extract_html_text(data)
        mime_type = "text/html"
    else:
        text = data.decode("utf-8", errors="replace").strip()
        mime_type = ctype.split(";")[0].strip() or "text/plain"

    summary, clauses = parse_pliego_clauses(text)
    return {
        "document_hash": digest,
        "mime_type": mime_type,
        "raw_bytes_len": len(data),
        "extracted_text_summary": summary,
        "clauses_json": json.dumps(clauses, ensure_ascii=False),
        "clauses": clauses,
    }


def fetch_and_parse_pliego(
    url: str,
    *,
    raw_save_path: Path | None = None,
    timeout: tuple[int, int] = (15, 45),
    strict: bool = False,
) -> dict[str, Any]:
    """
    Download a *pliego* URL (PDF or HTML), optionally save raw bytes untouched,
    compute SHA-256 checksum, and extract text summary + clauses.
    """
    try:
        data, resp_headers = fetch_bytes(
            url,
            headers={"Accept": "application/pdf,text/html,application/xhtml+xml,*/*"},
            timeout=timeout,
            expect_non_html=False,
        )
        if raw_save_path is not None:
            raw_save_path.parent.mkdir(parents=True, exist_ok=True)
            partial = raw_save_path.with_suffix(raw_save_path.suffix + ".part")
            partial.write_bytes(data)
            partial.replace(raw_save_path)
        parsed = parse_pliego_bytes(
            data,
            content_type=resp_headers.get("content-type", ""),
            url=url,
        )
        parsed["error"] = None
        return parsed
    except Exception as exc:
        if strict:
            raise
        log.warning("Failed to fetch/parse pliego %s: %s", url, exc)
        return {
            "document_hash": None,
            "mime_type": _guess_mime_type(url, None),
            "raw_bytes_len": 0,
            "extracted_text_summary": None,
            "clauses_json": json.dumps({"error": str(exc)}, ensure_ascii=False),
            "clauses": {"error": str(exc)},
            "error": str(exc),
        }
