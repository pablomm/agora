"""Real internet investigation pipeline for emitted investigative alerts."""

from __future__ import annotations

import hashlib
import html
import json
import logging
import os
import re
import sqlite3
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlencode, urlparse

import httpx

from . import db as inv_db

log = logging.getLogger(__name__)

MAX_FETCH_BYTES = 1_048_576  # 1 MB cap
DEFAULT_TIMEOUT_SECONDS = 12.0
MIN_RELEVANCE_SCORE = 0.40

_BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/json,text/plain;q=0.9,*/*;q=0.8",
    "Accept-Language": "es-ES,es;q=0.9,en;q=0.8",
}

_API_USER_AGENT = "AgoraInvestigativeJournalism/1.0 (https://github.com/agora)"

_WAF_MARKERS = (
    "just a moment",
    "checking your browser",
    "cf-browser-verification",
    "access denied",
    "403 forbidden",
    "captcha",
    "unusual traffic",
)

_STOPWORDS = frozenset(
    {
        "para", "con", "por", "los", "las", "del", "una", "uno", "unos", "unas",
        "sobre", "entre", "desde", "hasta", "como", "esta", "este", "esos", "esas",
        "empresa", "sociedad", "contrato", "contratos", "subvencion", "subvenciones",
        "organismo", "espana", "espaa", "publico", "publica", "limitada", "anonima",
        "unipersonal", "servicios", "grupo", "general", "area", "direccion",
        "ayuntamiento", "consejeria", "ministerio", "gerencia", "compres", "compras",
        "suministro", "suministros", "obras", "mantenimiento", "gestion", "catalunya",
        "madrid", "andalucia", "valencia", "euskadi", "aragon",
    }
)

_LEGAL_SUFFIX_RE = re.compile(
    r"(?:,|\s)*\b(?:"
    r"sociedad\s+limitada\s+unipersonal|"
    r"sociedad\s+anonima\s+unipersonal|"
    r"sociedad\s+limitada|"
    r"sociedad\s+anonima|"
    r"s\.?\s*l\.?\s*u\.?|"
    r"s\.?\s*a\.?\s*u\.?|"
    r"s\.?\s*l\.?\s*l\.?|"
    r"s\.?\s*c\.?\s*p\.?|"
    r"s\.?\s*l\.?|"
    r"s\.?\s*a\.?"
    r")\.?(?=\s|$|,|\.)",
    re.IGNORECASE,
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _sha1_12(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:12]


def _fold(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", text)
    ascii_str = "".join(ch for ch in nfkd if not unicodedata.combining(ch))
    return re.sub(r"\s+", " ", ascii_str).strip().lower()


def strip_company_legal_suffix(name: str) -> str:
    """Strip Spanish corporate legal suffixes and trailing punctuation cleanly."""
    cleaned = _LEGAL_SUFFIX_RE.sub(" ", name or "")
    cleaned = re.sub(r"^[\s,.;:\-]+|[\s,.;:\-]+$", "", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def _extract_keywords(texts: list[str]) -> list[str]:
    tokens: list[str] = []
    seen: set[str] = set()
    for txt in texts:
        folded = _fold(txt)
        for tok in re.findall(r"[a-z0-9]{3,}", folded):
            if tok in _STOPWORDS or tok in seen:
                continue
            seen.add(tok)
            tokens.append(tok)
    return tokens


def extract_identifying_groups(entities: dict[str, Any]) -> list[dict[str, Any]]:
    """
    Build structured entity-identifying match groups.

    Groups distinguish:
    - `exact_id`: NIF/CIF, contract expediente, BDNS ID, BOE ID, DIR3 code
    - `multi_token`: multi-word company or person names (requiring exact phrase or >=2 distinctive tokens)
    - `single_token`: single-word distinctive company names
    """
    groups: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str]] = set()

    def _add_exact(val: str) -> None:
        cleaned = _fold(val)
        if len(cleaned) >= 4 and ("exact", cleaned) not in seen_keys:
            seen_keys.add(("exact", cleaned))
            groups.append({"kind": "exact_id", "phrase": cleaned, "tokens": [cleaned]})

    def _add_name(raw: str, min_tok_len: int = 4) -> None:
        stripped = strip_company_legal_suffix(raw)
        phrase = re.sub(r"[^a-z0-9]+", " ", _fold(stripped)).strip()
        if len(phrase) < 4:
            return
        tokens = [
            w for w in phrase.split()
            if len(w) >= min_tok_len and w not in _STOPWORDS
        ]
        if not tokens:
            tokens = [w for w in phrase.split() if len(w) >= min_tok_len]
        if not tokens:
            return
        kind = "multi_token" if len(tokens) >= 2 else "single_token"
        if (kind, phrase) not in seen_keys:
            seen_keys.add((kind, phrase))
            groups.append({"kind": kind, "phrase": phrase, "tokens": tokens})

    for c in entities.get("companies", []):
        if c.get("nif"):
            _add_exact(str(c["nif"]))
        if c.get("name"):
            _add_name(str(c["name"]))

    for p in entities.get("people", []):
        full_name = str(p.get("full_name") or "").strip()
        if full_name:
            _add_name(full_name)

    for ctr in entities.get("contracts", []):
        if ctr.get("expediente"):
            _add_exact(str(ctr["expediente"]))
        if ctr.get("winner_nif_raw"):
            _add_exact(str(ctr["winner_nif_raw"]))

    for sub in entities.get("subsidies", []):
        if sub.get("bdns_convocatoria_id"):
            _add_exact(str(sub["bdns_convocatoria_id"]))
        if sub.get("cod_concesion"):
            _add_exact(str(sub["cod_concesion"]))

    for ev in entities.get("boe_events", []):
        if ev.get("boe_id"):
            _add_exact(str(ev["boe_id"]))

    if not groups:
        for o in entities.get("organisms", []):
            if o.get("dir3_code"):
                _add_exact(str(o["dir3_code"]))
            if o.get("nif"):
                _add_exact(str(o["nif"]))
            if o.get("name"):
                _add_name(str(o["name"]), min_tok_len=5)

    return groups


def extract_identifying_terms(entities: dict[str, Any]) -> list[str]:
    """Return flat list of identifying phrases/IDs for snippet highlighting and backwards compatibility."""
    out: list[str] = []
    seen: set[str] = set()
    for g in extract_identifying_groups(entities):
        p = g["phrase"]
        if p not in seen:
            seen.add(p)
            out.append(p)
    return out


def _classify_source_kind(domain: str, url: str) -> str:
    d = domain.lower()
    u = url.lower()
    if any(g in d for g in ("boe.es", "dogc.gencat.cat", "dogv.gva.es", "bocm.es", "boja")):
        return "gazette"
    if (
        d.endswith(".gob.es")
        or d.endswith(".gov.es")
        or any(
            reg in d
            for reg in (
                "contrataciondelestado.es",
                "infosubvenciones.es",
                "transparenciacatalunya.cat",
                "transparencia.",
                "gencat.cat",
                "euskadi.eus",
                "juntadeandalucia.es",
                "gva.es",
                "madrid.org",
                "comunidad.madrid",
                "xunta.gal",
                "jcyl.es",
                "aragon.es",
                "navarra.es",
                "larioja.org",
                "gobcan.es",
                "carm.es",
                "jccm.es",
                "juntaex.es",
                "caib.es",
                "cantabria.es",
                "asturias.es",
                "datos.gob.es",
            )
        )
    ):
        return "official_registry"
    if any(c in d for c in ("einforma.", "axesor.", "infocif.", "empresia.", "librebor.", "registradores.")):
        return "corporate"
    if any(
        n in d
        for n in (
            "elpais.", "elmundo.", "eldiario.", "lavanguardia.", "abc.es",
            "elconfidencial.", "civio.es", "rtve.es", "efe.com",
        )
    ) or "/noticias" in u:
        return "news"
    return "web"


def _extract_title_and_text(raw_bytes: bytes, content_type: str, fallback_url: str) -> tuple[str, str, bool]:
    """
    Extract `(title, clean_text, is_empty_payload)`.
    Detects empty JSON collections (`[]`, `{}`) so empty API responses are discarded.
    """
    text_raw = raw_bytes.decode("utf-8", errors="replace")
    ctype = (content_type or "").lower()

    if "json" in ctype:
        netloc = urlparse(fallback_url).netloc or fallback_url
        title = f"Datos JSON ({netloc})"
        is_empty = False
        try:
            parsed = json.loads(text_raw)
            if parsed in ([], {}):
                is_empty = True
            elif isinstance(parsed, dict):
                for key in ("results", "data", "concesiones", "convocatorias", "items"):
                    if key in parsed and parsed[key] == []:
                        is_empty = True
                        break
        except json.JSONDecodeError:
            pass
        cleaned = re.sub(r"\s+", " ", text_raw).strip()
        return title, cleaned, is_empty

    if "html" in ctype or "<html" in text_raw[:500].lower() or "<title" in text_raw[:2000].lower():
        title_match = re.search(r"<title[^>]*>(.*?)</title>", text_raw, re.IGNORECASE | re.DOTALL)
        title = html.unescape(re.sub(r"\s+", " ", title_match.group(1)).strip()) if title_match else fallback_url
        stripped = re.sub(
            r"<(script|style|noscript|svg)[^>]*>.*?</\1>",
            " ",
            text_raw,
            flags=re.IGNORECASE | re.DOTALL,
        )
        stripped = re.sub(r"<[^>]+>", " ", stripped)
        cleaned = html.unescape(re.sub(r"\s+", " ", stripped)).strip()
        return title[:300] or fallback_url, cleaned, len(cleaned) < 10

    cleaned = re.sub(r"\s+", " ", text_raw).strip()
    first_line = cleaned[:140] or fallback_url
    return first_line, cleaned, len(cleaned) < 10


def _build_snippet(text: str, terms: list[str], max_len: int = 420) -> str:
    if not text:
        return ""
    folded = _fold(text)
    best_pos = 0
    for kw in terms:
        idx = folded.find(kw)
        if idx >= 0:
            best_pos = max(0, idx - 80)
            break
    excerpt = text[best_pos : best_pos + max_len].strip()
    if best_pos > 0:
        excerpt = "..." + excerpt
    if best_pos + max_len < len(text):
        excerpt = excerpt + "..."
    return excerpt


def _group_matches_content(
    group: dict[str, Any],
    content: str,
    *,
    require_exact_phrase: bool = False,
) -> tuple[bool, bool]:
    """
    Return `(matched, is_strong_match)` for an identifying entity group.

    For multi-word names (`len(tokens) >= 2`), requires EITHER the exact normalized
    multi-word phrase OR (when `require_exact_phrase=False`) `>= 2` distinctive tokens
    from that entity. Matching only 1 generic token returns `(False, False)`.
    """
    kind = group["kind"]
    phrase = group["phrase"]
    tokens = group["tokens"]

    if kind == "exact_id":
        hit = bool(re.search(rf"(?<![a-z0-9]){re.escape(phrase)}(?![a-z0-9])", content))
        return hit, hit

    if kind == "multi_token":
        if re.search(rf"(?<![a-z0-9]){re.escape(phrase)}(?![a-z0-9])", content):
            return True, True
        if require_exact_phrase:
            return False, False
        token_hits = sum(
            1 for tok in tokens if re.search(rf"(?<![a-z0-9]){re.escape(tok)}(?![a-z0-9])", content)
        )
        return (token_hits >= 2, token_hits >= 2)

    # single_token
    hit = bool(re.search(rf"(?<![a-z0-9]){re.escape(tokens[0])}(?![a-z0-9])", content))
    return hit, hit


def compute_relevance_score(
    keywords: list[str],
    title: str,
    body_text: str,
    url: str,
    *,
    identifying_terms: list[str] | None = None,
    identifying_groups: list[dict[str, Any]] | None = None,
    is_direct_registry: bool = False,
) -> float:
    """
    Score fetched web content in [0.0, 1.0] against alert entity identifiers and keywords.

    - Matching only 1 word from a multi-word company/person name scores <= 0.25 (rejected).
    - Matching 0 identifying entity groups scores <= 0.25 (never floored to 0.72).
    - Only strong matches (exact ID, exact multi-word phrase, >=2 entity tokens, or
      distinctive single-word entity) receive >= 0.45 (or 0.72 floor for direct registries).
    """
    title_clean = "" if title.startswith(("http://", "https://")) else _fold(title)
    haystack_body = _fold(body_text[:60000])
    combined_content = re.sub(r"[^a-z0-9]+", " ", (title_clean + " " + haystack_body)).strip()

    groups: list[dict[str, Any]] = list(identifying_groups or [])
    if not groups and identifying_terms:
        for raw_t in identifying_terms:
            folded = re.sub(r"[^a-z0-9]+", " ", _fold(raw_t)).strip()
            if not folded:
                continue
            toks = [w for w in folded.split() if len(w) >= 4 and w not in _STOPWORDS]
            if not toks:
                toks = [folded]
            if len(toks) >= 2:
                groups.append({"kind": "multi_token", "phrase": folded, "tokens": toks})
            else:
                groups.append({"kind": "single_token", "phrase": folded, "tokens": toks})

    if not keywords and not groups:
        return 0.5 if is_direct_registry else 0.2

    hits_title = sum(1 for kw in keywords if kw in title_clean) if (keywords and title_clean) else 0
    hits_body = sum(1 for kw in keywords if kw in haystack_body) if keywords else 0
    denom = max(1, min(len(keywords), 6))
    context_score = (0.55 * min(hits_title, denom) + 0.45 * min(hits_body, denom)) / denom

    domain = urlparse(url).netloc.lower()
    source_kind = _classify_source_kind(domain, url)
    require_exact_phrase = ("wikipedia.org" in domain) or (source_kind == "web" and len(body_text) > 15000)

    if groups:
        matched_groups = 0
        strong_matches = 0
        for g in groups:
            ok, strong = _group_matches_content(
                g, combined_content, require_exact_phrase=require_exact_phrase
            )
            if ok:
                matched_groups += 1
            if strong:
                strong_matches += 1

        if matched_groups == 0:
            return round(min(0.25, context_score * 0.4), 4)

        grp_denom = max(1, min(len(groups), 3))
        grp_ratio = min(matched_groups, grp_denom) / grp_denom
        score = max(0.48, 0.65 * grp_ratio + 0.35 * context_score)
        if is_direct_registry and strong_matches >= 1:
            score = max(score, 0.72)
        return round(min(1.0, score), 4)

    if is_direct_registry and hits_body > 0:
        return round(min(1.0, max(context_score, 0.72)), 4)

    return round(min(1.0, context_score), 4)


def _enrich_bare_socrata_url(
    raw_url: str,
    *,
    expediente: str | None = None,
    company_name: str | None = None,
) -> str:
    """Append a record-specific Socrata filter when `source_url` is a bare `/resource/<id>.json` endpoint."""
    parsed = urlparse(raw_url)
    if parsed.query or not re.fullmatch(r"/resource/[a-z0-9]{4}-[a-z0-9]{4}\.json", parsed.path):
        return raw_url

    params: dict[str, str] = {"$limit": "5"}
    if ("qjue-2pk9" in parsed.path or "ybgg-dgi6" in parsed.path) and expediente:
        if "qjue-2pk9" in parsed.path:
            params["codi_d_expedient"] = expediente
        else:
            params["codi_expedient"] = expediente
    elif company_name:
        cleaned = strip_company_legal_suffix(company_name)
        if cleaned:
            params["$q"] = cleaned
    elif expediente:
        params["$q"] = expediente
    else:
        return raw_url

    return f"{raw_url}?{urlencode(params)}"


def _load_alert_context(con: sqlite3.Connection, alert_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
    alert_row = con.execute(
        "SELECT * FROM investigation_alerts WHERE id = ?", (alert_id,)
    ).fetchone()
    if alert_row is None:
        raise KeyError(f"Alert not found: {alert_id}")
    alert = dict(alert_row)

    ev_rows = con.execute(
        "SELECT * FROM alert_evidence_records WHERE alert_id = ?", (alert_id,)
    ).fetchall()

    companies: list[dict[str, Any]] = []
    people: list[dict[str, Any]] = []
    organisms: list[dict[str, Any]] = []
    contracts: list[dict[str, Any]] = []
    subsidies: list[dict[str, Any]] = []
    boe_events: list[dict[str, Any]] = []

    seen_ids: set[tuple[str, str]] = set()
    for ev in ev_rows:
        tbl = ev["record_table"]
        rid = ev["record_id"]
        if (tbl, rid) in seen_ids:
            continue
        seen_ids.add((tbl, rid))

        if tbl == "companies":
            r = con.execute("SELECT id, name, nif, domicilio FROM companies WHERE id = ?", (rid,)).fetchone()
            if r:
                companies.append(dict(r))
        elif tbl == "people":
            r = con.execute("SELECT id, full_name, borme_persona_hash FROM people WHERE id = ?", (rid,)).fetchone()
            if r:
                people.append(dict(r))
        elif tbl == "public_organisms":
            r = con.execute("SELECT id, name, dir3_code, nif FROM public_organisms WHERE id = ?", (rid,)).fetchone()
            if r:
                organisms.append(dict(r))
        elif tbl == "contracts":
            r = con.execute(
                "SELECT id, title, expediente, source_url, winner_nif_raw, winner_name_raw FROM contracts WHERE id = ?",
                (rid,),
            ).fetchone()
            if r:
                contracts.append(dict(r))
        elif tbl == "subsidies":
            r = con.execute(
                "SELECT id, title, bdns_convocatoria_id, cod_concesion, source_url, beneficiary_name_raw FROM subsidies WHERE id = ?",
                (rid,),
            ).fetchone()
            if r:
                subsidies.append(dict(r))
        elif tbl == "boe_events":
            r = con.execute("SELECT id, boe_id, gazette, title, source_url FROM boe_events WHERE id = ?", (rid,)).fetchone()
            if r:
                boe_events.append(dict(r))

    entities = {
        "companies": companies,
        "people": people,
        "organisms": organisms,
        "contracts": contracts,
        "subsidies": subsidies,
        "boe_events": boe_events,
    }
    return alert, entities


def build_search_queries(
    alert: dict[str, Any],
    entities: dict[str, Any],
) -> tuple[list[str], list[tuple[str, str]], list[str]]:
    """
    Build 2-4 targeted search queries, direct authoritative registry URLs, and keyword list.
    """
    queries: list[str] = []
    direct_urls: list[tuple[str, str]] = []
    kw_sources: list[str] = [alert.get("title", ""), alert.get("summary", "")]

    companies = entities.get("companies", [])
    people = entities.get("people", [])
    organisms = entities.get("organisms", [])
    contracts = entities.get("contracts", [])
    subsidies = entities.get("subsidies", [])
    boe_events = entities.get("boe_events", [])

    comp_name_raw = companies[0]["name"] if companies else None
    comp_name = strip_company_legal_suffix(comp_name_raw) if comp_name_raw else None
    comp_nif = companies[0].get("nif") if companies else None
    org_name = organisms[0]["name"] if organisms else None
    person_name = next((p["full_name"] for p in people if p.get("full_name")), None)

    for c in companies:
        kw_sources.extend([strip_company_legal_suffix(c.get("name") or ""), c.get("nif") or ""])
    for p in people:
        if p.get("full_name"):
            kw_sources.append(p["full_name"])
    for o in organisms:
        kw_sources.extend([o.get("name") or "", o.get("dir3_code") or ""])
    for ctr in contracts:
        kw_sources.extend([ctr.get("expediente") or "", ctr.get("title") or ""])
        if ctr.get("source_url") and str(ctr["source_url"]).startswith("http"):
            enriched = _enrich_bare_socrata_url(
                str(ctr["source_url"]),
                expediente=ctr.get("expediente"),
                company_name=comp_name or ctr.get("winner_name_raw"),
            )
            direct_urls.append((enriched, f"Registro contrato {ctr.get('expediente') or ctr['id']}"))
    for sub in subsidies:
        kw_sources.extend([sub.get("bdns_convocatoria_id") or "", sub.get("title") or ""])
        if sub.get("bdns_convocatoria_id"):
            bdns_code = str(sub["bdns_convocatoria_id"]).strip()
            direct_urls.append(
                (
                    f"https://www.infosubvenciones.es/bdnstrans/GE/es/convocatoria/{quote(bdns_code)}",
                    f"BDNS convocatoria {bdns_code}",
                )
            )
        if sub.get("source_url") and str(sub["source_url"]).startswith("http"):
            enriched = _enrich_bare_socrata_url(
                str(sub["source_url"]),
                expediente=sub.get("cod_concesion") or sub.get("bdns_convocatoria_id"),
                company_name=comp_name or sub.get("beneficiary_name_raw"),
            )
            direct_urls.append((enriched, f"Registro subvención {sub['id']}"))
    for ev in boe_events:
        kw_sources.extend([ev.get("boe_id") or "", ev.get("title") or ""])
        if ev.get("boe_id") and str(ev["boe_id"]).startswith("BOE-"):
            direct_urls.append(
                (
                    f"https://www.boe.es/diario_boe/txt.php?id={quote(str(ev['boe_id']))}",
                    f"BOE {ev['boe_id']}",
                )
            )
        if ev.get("source_url") and str(ev["source_url"]).startswith("http"):
            direct_urls.append((str(ev["source_url"]), f"Gaceta {ev.get('boe_id') or ev['id']}"))

    if comp_name and comp_nif:
        queries.append(f'"{comp_name}" "{comp_nif}"')
    elif comp_name:
        queries.append(f'"{comp_name}" BORME OR licitacion')

    if comp_name and org_name:
        queries.append(f'"{comp_name}" "{org_name}"')
    elif contracts and contracts[0].get("expediente") and org_name:
        queries.append(f'"{contracts[0]["expediente"]}" "{org_name}"')
    elif org_name:
        queries.append(f'"{org_name}" contratacion OR subvenciones')

    if person_name and comp_name:
        queries.append(f'"{person_name}" "{comp_name}"')
    elif person_name:
        queries.append(f'"{person_name}" cargo publico OR BOE')

    if subsidies and subsidies[0].get("bdns_convocatoria_id"):
        queries.append(f'BDNS "{subsidies[0]["bdns_convocatoria_id"]}" {comp_name or org_name or ""}'.strip())
    elif comp_name:
        queries.append(f'"{comp_name}" adjudicacion OR subvencion site:boe.es OR site:contrataciondelestado.es')

    if not queries:
        queries.append(alert.get("title", "contratacion publica espana")[:120])

    deduped_queries: list[str] = []
    seen_q: set[str] = set()
    for q in queries:
        q_clean = re.sub(r"\s+", " ", q).strip()
        if q_clean and q_clean not in seen_q:
            seen_q.add(q_clean)
            deduped_queries.append(q_clean)
    if len(deduped_queries) == 1:
        deduped_queries.append(f"{deduped_queries[0]} BOE transparencia")

    keywords = _extract_keywords(kw_sources)
    return deduped_queries[:4], direct_urls, keywords


def _decode_ddg_href(raw_href: str) -> str | None:
    href = html.unescape(raw_href).strip()
    if not href:
        return None
    if href.startswith("//"):
        href = "https:" + href
    parsed = urlparse(href)
    if "duckduckgo.com" in parsed.netloc and parsed.path.startswith("/l/"):
        qs = parse_qs(parsed.query)
        uddg = qs.get("uddg")
        if uddg:
            return unquote(uddg[0])
    if href.startswith("http://") or href.startswith("https://"):
        return href
    return None


def _search_duckduckgo(client: httpx.Client, query: str) -> list[str]:
    urls: list[str] = []
    attempts = (
        ("GET", "https://html.duckduckgo.com/html/", {"params": {"q": query, "kl": "es-es"}}),
        ("GET", "https://lite.duckduckgo.com/lite/", {"params": {"q": query}}),
        ("POST", "https://html.duckduckgo.com/html/", {"data": {"q": query, "kl": "es-es"}}),
    )
    for method, endpoint, kwargs in attempts:
        try:
            resp = client.request(method, endpoint, **kwargs)
            if resp.status_code != 200:
                continue
            body = resp.text
            found_here: list[str] = []
            for pattern in (
                r'<a[^>]*class="[^"]*result__a[^"]*"[^>]*href="([^"]+)"',
                r'<a[^>]*class="[^"]*result-link[^"]*"[^>]*href="([^"]+)"',
            ):
                for match in re.finditer(pattern, body, re.IGNORECASE):
                    resolved = _decode_ddg_href(match.group(1))
                    if resolved and "duckduckgo.com" not in urlparse(resolved).netloc:
                        found_here.append(resolved)
            if found_here:
                return found_here
        except Exception as exc:
            log.debug("DuckDuckGo %s %s failed for %r: %s", method, endpoint, query, exc)
    return urls


def _search_boe_buscador(client: httpx.Client, search_terms: list[str]) -> list[tuple[str, str]]:
    """Query BOE full-text search (`boe.es/buscar/boe.php`) using exact phrases for multi-word entities."""
    results: list[tuple[str, str]] = []
    seen: set[str] = set()
    for term in search_terms[:3]:
        clean = strip_company_legal_suffix(term) if not re.fullmatch(r"[A-Z0-9]{8,10}", term.strip(), re.I) else term.strip()
        if len(clean) < 4:
            continue
        dato = f'"{clean}"' if " " in clean else clean
        try:
            resp = client.get(
                "https://www.boe.es/buscar/boe.php",
                params={"campo[3]": "DOC", "dato[3]": dato, "accion": "Buscar"},
                headers={"User-Agent": _API_USER_AGENT},
            )
            if resp.status_code != 200:
                continue
            for match in re.finditer(r'doc\.php\?id=(BOE-[A-Z]-\d{4}-\d+)', resp.text):
                boe_id = match.group(1)
                doc_url = f"https://www.boe.es/buscar/doc.php?id={boe_id}"
                if doc_url not in seen:
                    seen.add(doc_url)
                    results.append((doc_url, f"BOE DOC {dato}"))
                if len(results) >= 4:
                    return results
        except Exception as exc:
            log.debug("BOE buscador lookup failed for %r: %s", clean, exc)
    return results


def _search_wikipedia_es(client: httpx.Client, query: str) -> list[str]:
    urls: list[str] = []
    clean_q = (
        query.replace('"', "")
        .replace("site:boe.es", "")
        .replace("site:contrataciondelestado.es", "")
        .replace(" OR ", " ")
        .strip()
    )
    if not clean_q:
        return urls
    try:
        resp = client.get(
            "https://es.wikipedia.org/w/api.php",
            params={
                "action": "query",
                "list": "search",
                "format": "json",
                "utf8": "1",
                "srsearch": clean_q,
                "srlimit": 2,
            },
            headers={"User-Agent": _API_USER_AGENT},
        )
        if resp.status_code == 200:
            data = resp.json()
            for item in data.get("query", {}).get("search", []):
                title = item.get("title")
                if title:
                    urls.append(f"https://es.wikipedia.org/wiki/{quote(str(title).replace(' ', '_'))}")
    except Exception as exc:
        log.debug("Wikipedia ES lookup failed for %r: %s", clean_q, exc)
    return urls


def _search_searxng(client: httpx.Client, query: str) -> list[str]:
    base = (os.environ.get("AGORA_SEARXNG_URL") or "").strip().rstrip("/")
    if not base:
        return []
    urls: list[str] = []
    try:
        resp = client.get(f"{base}/search", params={"q": query, "format": "json", "language": "es"})
        if 200 <= resp.status_code < 300:
            for item in resp.json().get("results", [])[:5]:
                if item.get("url"):
                    urls.append(str(item["url"]))
    except Exception as exc:
        log.warning("SearXNG search failed for %r: %s", query, exc)
    return urls


def _search_brave(client: httpx.Client, query: str) -> list[str]:
    key = (os.environ.get("AGORA_SEARCH_API_KEY") or os.environ.get("BRAVE_API_KEY") or "").strip()
    if not key:
        return []
    urls: list[str] = []
    try:
        resp = client.get(
            "https://api.search.brave.com/res/v1/web/search",
            headers={"X-Subscription-Token": key},
            params={"q": query, "count": 5, "country": "es", "search_lang": "es"},
        )
        if 200 <= resp.status_code < 300:
            for item in resp.json().get("web", {}).get("results", []):
                if item.get("url"):
                    urls.append(str(item["url"]))
    except Exception as exc:
        log.warning("Brave search failed for %r: %s", query, exc)
    return urls


def _search_tavily(client: httpx.Client, query: str) -> list[str]:
    key = (os.environ.get("AGORA_SEARCH_API_KEY") or os.environ.get("TAVILY_API_KEY") or "").strip()
    if not key:
        return []
    urls: list[str] = []
    try:
        resp = client.post(
            "https://api.tavily.com/search",
            json={"api_key": key, "query": query, "max_results": 5},
        )
        if 200 <= resp.status_code < 300:
            for item in resp.json().get("results", []):
                if item.get("url"):
                    urls.append(str(item["url"]))
    except Exception as exc:
        log.warning("Tavily search failed for %r: %s", query, exc)
    return urls


def _fetch_and_verify_url(
    client: httpx.Client,
    url: str,
    query_used: str,
    keywords: list[str],
    identifying_groups: list[dict[str, Any]],
    identifying_terms: list[str],
    *,
    is_direct_registry: bool = False,
) -> dict[str, Any] | None:
    try:
        buf = bytearray()
        req_headers = {"User-Agent": _API_USER_AGENT} if "wikipedia.org" in url else None
        with client.stream("GET", url, headers=req_headers) as resp:
            status = resp.status_code
            if not (200 <= status < 300):
                return None
            ctype = resp.headers.get("content-type", "")
            resolved_url = str(resp.url)
            for chunk in resp.iter_bytes():
                remaining = MAX_FETCH_BYTES - len(buf)
                if remaining <= 0:
                    break
                buf.extend(chunk[:remaining])
                if len(buf) >= MAX_FETCH_BYTES:
                    break
    except Exception as exc:
        log.debug("Failed fetching candidate URL %s: %s", url, exc)
        return None

    if not buf:
        return None

    raw_bytes = bytes(buf)
    title, text, is_empty = _extract_title_and_text(raw_bytes, ctype, resolved_url)
    if is_empty:
        return None

    head_folded = _fold(title + " " + text[:800])
    if any(sig in head_folded for sig in _WAF_MARKERS):
        return None

    relevance = compute_relevance_score(
        keywords,
        title,
        text,
        resolved_url,
        identifying_groups=identifying_groups,
        identifying_terms=identifying_terms,
        is_direct_registry=is_direct_registry,
    )
    if relevance < MIN_RELEVANCE_SCORE:
        return None

    domain = urlparse(resolved_url).netloc.lower()
    content_sha256 = hashlib.sha256(raw_bytes).hexdigest()
    snippet = _build_snippet(text, identifying_terms + keywords) or title
    source_kind = _classify_source_kind(domain, resolved_url)

    return {
        "query_used": query_used,
        "url": url,
        "resolved_url": resolved_url,
        "domain": domain,
        "title": title,
        "snippet": snippet,
        "http_status": status,
        "content_sha256": content_sha256,
        "fetched_at": _utc_now(),
        "relevance_score": relevance,
        "source_kind": source_kind,
    }


def investigate_alert(
    db_path: Path | str | None,
    alert_id: str,
    *,
    max_sources: int = 4,
    client: httpx.Client | None = None,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """
    Investigate an emitted alert on the internet, verify fetched sources, and persist
    verified records in `alert_web_sources` and `investigation_alerts`.
    """
    con = inv_db.connect(readonly=False, db_path=db_path)
    try:
        alert, entities = _load_alert_context(con, alert_id)
        queries, direct_urls, keywords = build_search_queries(alert, entities)
        identifying_groups = extract_identifying_groups(entities)
        identifying_terms = [g["phrase"] for g in identifying_groups]
        provider = (os.environ.get("AGORA_SEARCH_PROVIDER") or "duckduckgo").strip().lower()

        candidates: list[tuple[str, str, bool]] = []
        seen_urls: set[str] = set()

        def _add_candidate(u: str, q_label: str, direct: bool) -> None:
            clean_u = u.strip()
            if clean_u and clean_u not in seen_urls and clean_u.startswith(("http://", "https://")):
                seen_urls.add(clean_u)
                candidates.append((clean_u, q_label, direct))

        for u, q_label in direct_urls:
            _add_candidate(u, q_label, True)

        own_client = client is None
        http_client = client or httpx.Client(
            follow_redirects=True,
            timeout=timeout_seconds,
            headers=_BROWSER_HEADERS,
        )

        try:
            if provider != "offline":
                for q in queries:
                    if provider == "searxng":
                        found = _search_searxng(http_client, q)
                    elif provider == "brave":
                        found = _search_brave(http_client, q)
                    elif provider == "tavily":
                        found = _search_tavily(http_client, q)
                    else:
                        found = _search_duckduckgo(http_client, q)
                    for u in found[:4]:
                        _add_candidate(u, q, False)

                boe_search_terms = [
                    str(c["nif"]) for c in entities.get("companies", []) if c.get("nif")
                ] + [
                    strip_company_legal_suffix(str(c["name"]))
                    for c in entities.get("companies", [])
                    if c.get("name")
                ] + [
                    str(p["full_name"]) for p in entities.get("people", []) if p.get("full_name")
                ]
                for boe_url, boe_q in _search_boe_buscador(http_client, boe_search_terms):
                    _add_candidate(boe_url, boe_q, True)

                wiki_terms: list[str] = []
                if entities.get("companies"):
                    wiki_terms.append(strip_company_legal_suffix(str(entities["companies"][0]["name"])))
                if entities.get("people") and entities["people"][0].get("full_name"):
                    wiki_terms.append(str(entities["people"][0]["full_name"]))
                if entities.get("organisms"):
                    wiki_terms.append(str(entities["organisms"][0]["name"]))
                if not wiki_terms and queries:
                    wiki_terms.append(queries[0])
                for wt in wiki_terms[:2]:
                    for u in _search_wikipedia_es(http_client, wt):
                        _add_candidate(u, wt, False)

            verified_sources: list[dict[str, Any]] = []
            for url, query_used, is_direct in candidates:
                if len(verified_sources) >= max_sources * 2:
                    break
                item = _fetch_and_verify_url(
                    http_client,
                    url,
                    query_used,
                    keywords,
                    identifying_groups,
                    identifying_terms,
                    is_direct_registry=is_direct,
                )
                if item is not None:
                    verified_sources.append(item)
        finally:
            if own_client:
                http_client.close()

        verified_sources.sort(key=lambda s: s["relevance_score"], reverse=True)
        selected = verified_sources[:max_sources]
        now = _utc_now()

        if selected:
            domains = ", ".join(dict.fromkeys(s["domain"] for s in selected))
            summary_text = (
                f"Investigación web completada con {len(selected)} fuente(s) externa(s) verificada(s) "
                f"({domains}). Consultas ejecutadas: {len(queries)}."
            )
        else:
            summary_text = (
                f"Investigación web ejecutada ({len(queries)} consulta(s)), sin fuentes externas "
                f"verificables con suficiente relevancia en esta ejecución."
            )

        with con:
            for src in selected:
                src_url = src["resolved_url"] or src["url"]
                src_id = f"web:{_sha1_12(f'{alert_id}:{src_url}')}"
                con.execute(
                    """
                    INSERT INTO alert_web_sources (
                        id, alert_id, query_used, url, resolved_url, domain, title,
                        snippet, http_status, content_sha256, fetched_at, relevance_score, source_kind
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        query_used = excluded.query_used,
                        resolved_url = excluded.resolved_url,
                        title = excluded.title,
                        snippet = excluded.snippet,
                        http_status = excluded.http_status,
                        content_sha256 = excluded.content_sha256,
                        fetched_at = excluded.fetched_at,
                        relevance_score = excluded.relevance_score,
                        source_kind = excluded.source_kind
                    """,
                    (
                        src_id,
                        alert_id,
                        src["query_used"],
                        src["url"],
                        src["resolved_url"],
                        src["domain"],
                        src["title"],
                        src["snippet"],
                        src["http_status"],
                        src["content_sha256"],
                        src["fetched_at"],
                        src["relevance_score"],
                        src["source_kind"],
                    ),
                )

            new_status = "investigated" if alert.get("status") == "new" else alert.get("status", "investigated")
            con.execute(
                """
                UPDATE investigation_alerts
                SET web_investigation_summary = ?,
                    investigated_at = ?,
                    status = ?
                WHERE id = ?
                """,
                (summary_text, now, new_status, alert_id),
            )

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
                    alert["title"],
                    f"{alert['pattern_type']} · {alert['severity']} · {new_status}",
                    f"{alert['summary']} {alert['reasoning']} {summary_text}",
                ),
            )

        return {
            "alert_id": alert_id,
            "queries": queries,
            "sources_found": len(selected),
            "sources": selected,
            "web_investigation_summary": summary_text,
            "status": new_status,
            "investigated_at": now,
        }
    finally:
        con.close()
