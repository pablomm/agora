"""Pluggable agent planner & investigative script generator (LLM + deterministic fallback)."""

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
from pathlib import Path
from typing import Any

import httpx

from . import db as inv_db
from .sandbox import SandboxValidationError, validate_python_ast

log = logging.getLogger(__name__)

SUPPORTED_PROVIDERS = frozenset({"openai", "anthropic", "gemini", "ollama", "deterministic"})


def resolve_llm_provider() -> tuple[str, str | None]:
    """
    Determine active LLM provider from environment variables.

    Defaults automatically to `'deterministic'` whenever no provider key/URL is configured.
    """
    raw = (os.environ.get("AGORA_LLM_PROVIDER") or "").strip().lower()
    if not raw or raw == "deterministic":
        return "deterministic", None

    if raw == "openai":
        key = os.environ.get("AGORA_LLM_API_KEY") or os.environ.get("OPENAI_API_KEY")
        return ("openai", key) if key else ("deterministic", None)
    if raw == "anthropic":
        key = os.environ.get("AGORA_LLM_API_KEY") or os.environ.get("ANTHROPIC_API_KEY")
        return ("anthropic", key) if key else ("deterministic", None)
    if raw == "gemini":
        key = (
            os.environ.get("AGORA_LLM_API_KEY")
            or os.environ.get("GEMINI_API_KEY")
            or os.environ.get("GOOGLE_API_KEY")
        )
        return ("gemini", key) if key else ("deterministic", None)
    if raw == "ollama":
        url = os.environ.get("OLLAMA_BASE_URL") or os.environ.get("AGORA_OLLAMA_URL")
        return ("ollama", url) if url else ("deterministic", None)

    return "deterministic", None


def inspect_schema(db_path: Path | str | None = None) -> dict[str, Any]:
    """Inspect live investigation.sqlite tables, columns, row counts, and sample values."""
    con = inv_db.connect(readonly=True, db_path=db_path)
    try:
        objects = con.execute(
            """
            SELECT name, type
            FROM sqlite_master
            WHERE type IN ('table', 'view')
              AND name NOT LIKE 'sqlite_%'
              AND name NOT LIKE 'investigation_fts%'
            ORDER BY name
            """
        ).fetchall()

        table_counts: dict[str, int] = {}
        columns: dict[str, list[str]] = {}
        for row in objects:
            tname = row["name"]
            if not re.fullmatch(r"[A-Za-z0-9_]+", tname):
                continue
            try:
                cnt = con.execute(f'SELECT count(*) FROM "{tname}"').fetchone()[0]
                table_counts[tname] = int(cnt)
                cols = con.execute(f'PRAGMA table_info("{tname}")').fetchall()
                columns[tname] = [c["name"] for c in cols]
            except sqlite3.DatabaseError:
                continue

        samples: dict[str, Any] = {}
        sample_queries = {
            "contract_ccaa": "SELECT DISTINCT ccaa_code FROM contracts WHERE ccaa_code IS NOT NULL LIMIT 10",
            "contract_procedures": "SELECT DISTINCT procedure_type FROM contracts WHERE procedure_type IS NOT NULL LIMIT 10",
            "subsidy_ccaa": "SELECT DISTINCT ccaa_code FROM subsidies WHERE ccaa_code IS NOT NULL LIMIT 10",
            "weak_link_relations": "SELECT DISTINCT relation_code FROM entity_links WHERE link_kind = 'inferred_weak' LIMIT 15",
            "official_categories": "SELECT DISTINCT role_category FROM public_officials LIMIT 10",
        }
        for key, sql in sample_queries.items():
            try:
                rows = con.execute(sql).fetchall()
                samples[key] = [r[0] for r in rows]
            except sqlite3.DatabaseError:
                samples[key] = []

        return {
            "table_counts": table_counts,
            "columns": columns,
            "samples": samples,
        }
    finally:
        con.close()


# ---------------------------------------------------------------------------
# Deterministic investigative script templates
# ---------------------------------------------------------------------------

def _script_contract_splitting(schema: dict[str, Any]) -> dict[str, Any]:
    code = '''
import collections

rows = query("""
    SELECT
        c.id AS contract_id,
        c.title,
        c.expediente,
        c.organism_id,
        o.name AS organism_name,
        c.winner_company_id,
        comp.name AS company_name,
        comp.nif AS company_nif,
        c.contract_type,
        c.procedure_type,
        c.is_minor_contract,
        COALESCE(c.award_amount, c.budget_no_vat, c.estimated_value, 0.0) AS amount,
        substr(COALESCE(c.awarded_at, c.published_at, ''), 1, 4) AS year,
        c.cpv_code
    FROM contracts c
    JOIN public_organisms o ON o.id = c.organism_id
    JOIN companies comp ON comp.id = c.winner_company_id
    WHERE c.winner_company_id IS NOT NULL
      AND (c.is_minor_contract = 1 OR c.procedure_type = 'menor')
""")

groups = collections.defaultdict(list)
for r in rows:
    yr = r["year"] or "sin_fecha"
    groups[(r["organism_id"], r["winner_company_id"], yr)].append(r)

findings = []
for (org_id, comp_id, yr), items in groups.items():
    if len(items) < 3:
        continue
    total = round(sum(float(i["amount"] or 0.0) for i in items), 2)
    has_obras = any((i["contract_type"] or "").lower() == "obras" for i in items)
    threshold = 40000.0 if has_obras else 15000.0
    if total < threshold * 0.8:
        continue

    org_name = items[0]["organism_name"]
    comp_name = items[0]["company_name"]
    severity = "critical" if total >= threshold * 2.0 or len(items) >= 6 else ("high" if total >= threshold else "medium")
    confidence = min(0.95, 0.65 + 0.05 * len(items))

    evidence = [
        {
            "record_table": "public_organisms",
            "record_id": org_id,
            "entity_type": "organism",
            "entity_id": org_id,
            "role_in_alert": "contracting_organism",
            "snapshot": {"name": org_name},
        },
        {
            "record_table": "companies",
            "record_id": comp_id,
            "entity_type": "company",
            "entity_id": comp_id,
            "role_in_alert": "repeat_minor_contractor",
            "snapshot": {"name": comp_name, "nif": items[0]["company_nif"]},
        },
    ]
    for it in items[:15]:
        evidence.append(
            {
                "record_table": "contracts",
                "record_id": it["contract_id"],
                "entity_type": "contract",
                "entity_id": it["contract_id"],
                "role_in_alert": "minor_contract_in_cluster",
                "snapshot": {
                    "title": it["title"],
                    "amount": it["amount"],
                    "expediente": it["expediente"],
                },
            }
        )

    findings.append(
        {
            "title": f"Posible fraccionamiento de contratos menores: {comp_name} en {org_name} ({yr})",
            "pattern_type": "contract_splitting",
            "severity": severity,
            "summary": (
                f"{org_name} adjudicó {len(items)} contratos menores en {yr} a {comp_name} "
                f"por un importe acumulado de {total:,.2f} EUR (umbral LCSP: {threshold:,.0f} EUR)."
            ),
            "reasoning": (
                "La concentración de múltiples contratos menores al mismo adjudicatario por el mismo órgano "
                "en un mismo ejercicio superando o rozando el umbral legal de contratación menor sugiere "
                "posible fraccionamiento del objeto contractual."
            ),
            "confidence": round(confidence, 3),
            "metrics": {
                "contract_count": len(items),
                "total_amount": total,
                "lcsp_threshold": threshold,
                "year": yr,
            },
            "evidence_records": evidence,
        }
    )

FINDINGS = findings
'''
    return {
        "name": "contract_splitting_minor",
        "hypothesis": "Detectar posible fraccionamiento de contratos menores por órgano, adjudicatario y año frente a umbrales LCSP.",
        "language": "python",
        "code": code.strip(),
        "required_tables": ("contracts", "public_organisms", "companies"),
        "keywords": ("fraccionamiento", "menor", "menores", "contrato", "contratos", "lcsp", "umbral"),
    }


def _script_new_company_rapid_award(schema: dict[str, Any]) -> dict[str, Any]:
    code = '''
from datetime import datetime

def _parse_date(val):
    if not val:
        return None
    txt = str(val).strip()[:10]
    for fmt in ("%Y-%m-%d", "%Y/%m/%d"):
        try:
            return datetime.strptime(txt, fmt).date()
        except ValueError:
            pass
    return None

contracts = query("""
    SELECT
        'contracts' AS rec_table,
        c.id AS rec_id,
        c.title,
        c.organism_id,
        o.name AS organism_name,
        c.winner_company_id AS company_id,
        comp.name AS company_name,
        comp.nif AS company_nif,
        comp.constitution_date,
        COALESCE(c.awarded_at, c.published_at) AS award_date,
        COALESCE(c.award_amount, c.budget_no_vat, c.estimated_value, 0.0) AS amount
    FROM contracts c
    JOIN companies comp ON comp.id = c.winner_company_id
    JOIN public_organisms o ON o.id = c.organism_id
    WHERE comp.constitution_date IS NOT NULL
      AND COALESCE(c.awarded_at, c.published_at) IS NOT NULL
""")

subsidies = query("""
    SELECT
        'subsidies' AS rec_table,
        s.id AS rec_id,
        s.title,
        s.organism_id,
        o.name AS organism_name,
        s.beneficiary_company_id AS company_id,
        comp.name AS company_name,
        comp.nif AS company_nif,
        comp.constitution_date,
        COALESCE(s.granted_at, s.registered_at) AS award_date,
        COALESCE(s.amount, s.equivalent_aid, 0.0) AS amount
    FROM subsidies s
    JOIN companies comp ON comp.id = s.beneficiary_company_id
    JOIN public_organisms o ON o.id = s.organism_id
    WHERE comp.constitution_date IS NOT NULL
      AND COALESCE(s.granted_at, s.registered_at) IS NOT NULL
""")

findings = []
for row in contracts + subsidies:
    d_const = _parse_date(row["constitution_date"])
    d_award = _parse_date(row["award_date"])
    if not d_const or not d_award:
        continue
    delta_days = (d_award - d_const).days
    if delta_days > 180:
        continue
    amount = float(row["amount"] or 0.0)
    severity = "critical" if delta_days < 0 or (delta_days <= 45 and amount >= 100000) else ("high" if delta_days <= 90 or amount >= 50000 else "medium")
    kind_label = "contrato" if row["rec_table"] == "contracts" else "subvención"
    findings.append(
        {
            "title": f"Adjudicación rápida tras constitución BORME ({delta_days} días): {row['company_name']}",
            "pattern_type": "new_company_rapid_award",
            "severity": severity,
            "summary": (
                f"{row['company_name']} (constituida el {row['constitution_date']}) obtuvo {kind_label} "
                f"de {row['organism_name']} el {row['award_date']} ({delta_days} días tras constitución) "
                f"por {amount:,.2f} EUR."
            ),
            "reasoning": (
                "La obtención de contratos o subvenciones públicas a pocos días de la inscripción de la "
                "sociedad en el Registro Mercantil es un indicador clásico de empresa instrumental."
            ),
            "confidence": 0.88 if delta_days <= 60 else 0.78,
            "metrics": {
                "days_since_constitution": delta_days,
                "constitution_date": row["constitution_date"],
                "award_date": row["award_date"],
                "amount": amount,
            },
            "evidence_records": [
                {
                    "record_table": "companies",
                    "record_id": row["company_id"],
                    "entity_type": "company",
                    "entity_id": row["company_id"],
                    "role_in_alert": "newly_constituted_awardee",
                    "snapshot": {"name": row["company_name"], "constitution_date": row["constitution_date"]},
                },
                {
                    "record_table": row["rec_table"],
                    "record_id": row["rec_id"],
                    "entity_type": "contract" if row["rec_table"] == "contracts" else "subsidy",
                    "entity_id": row["rec_id"],
                    "role_in_alert": "rapid_award",
                    "snapshot": {"title": row["title"], "amount": amount},
                },
                {
                    "record_table": "public_organisms",
                    "record_id": row["organism_id"],
                    "entity_type": "organism",
                    "entity_id": row["organism_id"],
                    "role_in_alert": "granting_organism",
                    "snapshot": {"name": row["organism_name"]},
                },
            ],
        }
    )

FINDINGS = findings
'''
    return {
        "name": "new_company_rapid_award",
        "hypothesis": "Identificar empresas recién constituidas en el BORME (< 180 días) que reciben contratos o subvenciones.",
        "language": "python",
        "code": code.strip(),
        "required_tables": ("companies",),
        "keywords": ("constitucion", "borme", "reciente", "nueva", "rapida", "instrumental"),
    }


def _script_low_capital_high_award(schema: dict[str, Any]) -> dict[str, Any]:
    code = '''
rows = query("""
    SELECT
        comp.id AS company_id,
        comp.name AS company_name,
        comp.nif,
        comp.capital_euros,
        c.id AS rec_id,
        'contracts' AS rec_table,
        c.title,
        c.organism_id,
        o.name AS organism_name,
        COALESCE(c.award_amount, c.budget_no_vat, c.estimated_value, 0.0) AS amount
    FROM companies comp
    JOIN contracts c ON c.winner_company_id = comp.id
    JOIN public_organisms o ON o.id = c.organism_id
    WHERE comp.capital_euros IS NOT NULL
      AND comp.capital_euros <= 10000.0
      AND COALESCE(c.award_amount, c.budget_no_vat, c.estimated_value, 0.0) >= 50000.0
    UNION ALL
    SELECT
        comp.id AS company_id,
        comp.name AS company_name,
        comp.nif,
        comp.capital_euros,
        s.id AS rec_id,
        'subsidies' AS rec_table,
        s.title,
        s.organism_id,
        o.name AS organism_name,
        COALESCE(s.amount, s.equivalent_aid, 0.0) AS amount
    FROM companies comp
    JOIN subsidies s ON s.beneficiary_company_id = comp.id
    JOIN public_organisms o ON o.id = s.organism_id
    WHERE comp.capital_euros IS NOT NULL
      AND comp.capital_euros <= 10000.0
      AND COALESCE(s.amount, s.equivalent_aid, 0.0) >= 50000.0
""")

findings = []
for r in rows:
    cap = float(r["capital_euros"])
    amt = float(r["amount"])
    ratio = round(amt / max(cap, 1.0), 2)
    severity = "critical" if amt >= 250000 or ratio >= 80 else ("high" if amt >= 100000 or ratio >= 30 else "medium")
    findings.append(
        {
            "title": f"Desproporción capital social vs adjudicación ({ratio}x): {r['company_name']}",
            "pattern_type": "low_capital_high_award",
            "severity": severity,
            "summary": (
                f"{r['company_name']} tiene un capital social registrado de {cap:,.2f} EUR pero recibió "
                f"una adjudicación de {amt:,.2f} EUR de {r['organism_name']}."
            ),
            "reasoning": (
                "Un capital social mínimo frente a importes públicos elevados puede indicar solvencia "
                "financiera insuficiente o uso de sociedades pantalla."
            ),
            "confidence": 0.82,
            "metrics": {
                "capital_euros": cap,
                "award_amount": amt,
                "award_to_capital_ratio": ratio,
            },
            "evidence_records": [
                {
                    "record_table": "companies",
                    "record_id": r["company_id"],
                    "entity_type": "company",
                    "entity_id": r["company_id"],
                    "role_in_alert": "low_capital_company",
                    "snapshot": {"name": r["company_name"], "capital_euros": cap},
                },
                {
                    "record_table": r["rec_table"],
                    "record_id": r["rec_id"],
                    "entity_type": "contract" if r["rec_table"] == "contracts" else "subsidy",
                    "entity_id": r["rec_id"],
                    "role_in_alert": "high_value_award",
                    "snapshot": {"title": r["title"], "amount": amt},
                },
                {
                    "record_table": "public_organisms",
                    "record_id": r["organism_id"],
                    "entity_type": "organism",
                    "entity_id": r["organism_id"],
                    "role_in_alert": "granting_organism",
                    "snapshot": {"name": r["organism_name"]},
                },
            ],
        }
    )

FINDINGS = findings
'''
    return {
        "name": "low_capital_high_award",
        "hypothesis": "Detectar sociedades con capital social <= 10.000 EUR adjudicatarias de grandes contratos o subvenciones.",
        "language": "python",
        "code": code.strip(),
        "required_tables": ("companies",),
        "keywords": ("capital", "solvencia", "borme", "pantalla", "desproporcion"),
    }


def _script_shared_director_and_address(schema: dict[str, Any]) -> dict[str, Any]:
    code = '''
import collections

awarded_companies = query("""
    SELECT
        comp.id AS company_id,
        comp.name AS company_name,
        comp.nif,
        comp.domicilio,
        comp.domicilio_norm,
        COALESCE(c_agg.total_c, 0.0) AS contract_total,
        COALESCE(s_agg.total_s, 0.0) AS subsidy_total,
        c_agg.sample_contract_id,
        s_agg.sample_subsidy_id
    FROM companies comp
    LEFT JOIN (
        SELECT winner_company_id, SUM(COALESCE(award_amount, budget_no_vat, 0.0)) AS total_c, MIN(id) AS sample_contract_id
        FROM contracts
        WHERE winner_company_id IS NOT NULL
        GROUP BY winner_company_id
    ) c_agg ON c_agg.winner_company_id = comp.id
    LEFT JOIN (
        SELECT beneficiary_company_id, SUM(COALESCE(amount, equivalent_aid, 0.0)) AS total_s, MIN(id) AS sample_subsidy_id
        FROM subsidies
        WHERE beneficiary_company_id IS NOT NULL
        GROUP BY beneficiary_company_id
    ) s_agg ON s_agg.beneficiary_company_id = comp.id
    WHERE c_agg.winner_company_id IS NOT NULL OR s_agg.beneficiary_company_id IS NOT NULL
""")
by_comp = {r["company_id"]: r for r in awarded_companies}

findings = []

# 1. Shared director across awarded companies
roles = query("""
    SELECT cr.id AS role_id, cr.company_id, cr.person_id, cr.role, p.full_name, p.borme_persona_hash, p.homonym_risk
    FROM company_roles cr
    JOIN people p ON p.id = cr.person_id
""")
by_person = collections.defaultdict(list)
for r in roles:
    if r["company_id"] in by_comp:
        by_person[r["person_id"]].append(r)

for pid, rlist in by_person.items():
    comp_ids = sorted({r["company_id"] for r in rlist})
    if len(comp_ids) < 2:
        continue
    pname = rlist[0]["full_name"] or rlist[0]["borme_persona_hash"] or pid
    total_volume = round(sum(float(by_comp[cid]["contract_total"]) + float(by_comp[cid]["subsidy_total"]) for cid in comp_ids), 2)
    evidence = [
        {
            "record_table": "people",
            "record_id": pid,
            "entity_type": "person",
            "entity_id": pid,
            "role_in_alert": "shared_officer",
            "snapshot": {"full_name": pname},
        }
    ]
    for cid in comp_ids[:8]:
        cinfo = by_comp[cid]
        evidence.append(
            {
                "record_table": "companies",
                "record_id": cid,
                "entity_type": "company",
                "entity_id": cid,
                "role_in_alert": "clustered_awardee_company",
                "snapshot": {"name": cinfo["company_name"], "nif": cinfo["nif"]},
            }
        )
        if cinfo["sample_contract_id"]:
            evidence.append(
                {
                    "record_table": "contracts",
                    "record_id": cinfo["sample_contract_id"],
                    "entity_type": "contract",
                    "entity_id": cinfo["sample_contract_id"],
                    "role_in_alert": "company_award",
                    "snapshot": {},
                }
            )
    for r in rlist[:8]:
        evidence.append(
            {
                "record_table": "company_roles",
                "record_id": r["role_id"],
                "entity_type": "company_role",
                "entity_id": r["role_id"],
                "role_in_alert": "borme_appointment",
                "snapshot": {"role": r["role"]},
            }
        )

    findings.append(
        {
            "title": f"Clúster de empresas adjudicatarias con administrador compartido: {pname}",
            "pattern_type": "shared_director_cluster",
            "severity": "high" if len(comp_ids) >= 3 or total_volume >= 100000 else "medium",
            "summary": (
                f"{pname} figura en cargos BORME de {len(comp_ids)} empresas distintas que acumulan "
                f"{total_volume:,.2f} EUR en contratos y subvenciones públicas."
            ),
            "reasoning": (
                "La presencia de un mismo administrador en múltiples adjudicatarias puede revelar grupos "
                "empresariales coordinados o licitaciones ficticias."
            ),
            "confidence": 0.72 if rlist[0]["homonym_risk"] else 0.86,
            "metrics": {
                "company_count": len(comp_ids),
                "total_public_volume": total_volume,
                "homonym_risk": bool(rlist[0]["homonym_risk"]),
            },
            "evidence_records": evidence,
        }
    )

# 2. Shared normalized address across awarded companies
by_addr = collections.defaultdict(list)
for cid, cinfo in by_comp.items():
    addr = (cinfo["domicilio_norm"] or "").strip()
    if len(addr) >= 8:
        by_addr[addr].append(cinfo)

for addr, clist in by_addr.items():
    if len(clist) < 2:
        continue
    total_volume = round(sum(float(c["contract_total"]) + float(c["subsidy_total"]) for c in clist), 2)
    evidence = []
    for c in clist[:10]:
        evidence.append(
            {
                "record_table": "companies",
                "record_id": c["company_id"],
                "entity_type": "company",
                "entity_id": c["company_id"],
                "role_in_alert": "shared_address_company",
                "snapshot": {"name": c["company_name"], "domicilio": c["domicilio"]},
            }
        )
        if c["sample_contract_id"]:
            evidence.append(
                {
                    "record_table": "contracts",
                    "record_id": c["sample_contract_id"],
                    "entity_type": "contract",
                    "entity_id": c["sample_contract_id"],
                    "role_in_alert": "awarded_contract",
                    "snapshot": {},
                }
            )
    findings.append(
        {
            "title": f"Domicilio social compartido entre {len(clist)} adjudicatarias ({addr[:45]})",
            "pattern_type": "shared_address_cluster",
            "severity": "high" if len(clist) >= 3 or total_volume >= 100000 else "medium",
            "summary": (
                f"{len(clist)} sociedades adjudicatarias comparten el domicilio '{clist[0]['domicilio'] or addr}' "
                f"con un volumen conjunto de {total_volume:,.2f} EUR."
            ),
            "reasoning": (
                "Empresas formalmente independientes con idéntico domicilio fiscal o social que concurren "
                "o reciben fondos públicos pueden indicar vinculación societaria oculta."
            ),
            "confidence": 0.79,
            "metrics": {
                "company_count": len(clist),
                "domicilio_norm": addr,
                "total_public_volume": total_volume,
            },
            "evidence_records": evidence,
        }
    )

FINDINGS = findings
'''
    return {
        "name": "shared_director_and_address_clusters",
        "hypothesis": "Detectar clústeres de empresas adjudicatarias que comparten administradores BORME o domicilio social.",
        "language": "python",
        "code": code.strip(),
        "required_tables": ("companies",),
        "keywords": ("administrador", "domicilio", "cluster", "compartido", "borme", "socios", "red"),
    }


def _script_electoral_official_overlap(schema: dict[str, Any]) -> dict[str, Any]:
    code = '''
electoral_rows = query("""
    SELECT
        ec.id AS elec_id,
        ec.person_id,
        p.full_name,
        ec.party_name,
        ec.election_type,
        ec.year,
        ec.territory_id AS elec_territory_id,
        cr.id AS role_id,
        cr.role,
        comp.id AS company_id,
        comp.name AS company_name,
        comp.nif AS company_nif
    FROM electoral_candidacies ec
    JOIN people p ON p.id = ec.person_id
    JOIN company_roles cr ON cr.person_id = ec.person_id
    JOIN companies comp ON comp.id = cr.company_id
""")

official_rows = query("""
    SELECT
        po.id AS official_id,
        po.person_id,
        p.full_name,
        po.role_title,
        po.role_category,
        po.organism_id AS official_org_id,
        po.territory_id AS official_territory_id,
        po.post_cessation_activity,
        cr.id AS role_id,
        cr.role,
        comp.id AS company_id,
        comp.name AS company_name,
        comp.nif AS company_nif
    FROM public_officials po
    JOIN people p ON p.id = po.person_id
    JOIN company_roles cr ON cr.person_id = po.person_id
    JOIN companies comp ON comp.id = cr.company_id
""")

company_awards = {}
for c in query("""
    SELECT id, winner_company_id AS company_id, organism_id, territory_id, title,
           COALESCE(award_amount, budget_no_vat, 0.0) AS amount, 'contracts' AS rec_table
    FROM contracts WHERE winner_company_id IS NOT NULL
    UNION ALL
    SELECT id, beneficiary_company_id AS company_id, organism_id, territory_id, title,
           COALESCE(amount, equivalent_aid, 0.0) AS amount, 'subsidies' AS rec_table
    FROM subsidies WHERE beneficiary_company_id IS NOT NULL
"""):
    company_awards.setdefault(c["company_id"], []).append(c)

findings = []
seen = set()

for r in electoral_rows:
    awards = company_awards.get(r["company_id"], [])
    if not awards:
        continue
    key = ("electoral", r["person_id"], r["company_id"])
    if key in seen:
        continue
    seen.add(key)
    total = round(sum(float(a["amount"] or 0.0) for a in awards), 2)
    same_terr = any(r["elec_territory_id"] and a["territory_id"] == r["elec_territory_id"] for a in awards)
    evidence = [
        {
            "record_table": "people",
            "record_id": r["person_id"],
            "entity_type": "person",
            "entity_id": r["person_id"],
            "role_in_alert": "electoral_candidate_and_officer",
            "snapshot": {"full_name": r["full_name"]},
        },
        {
            "record_table": "electoral_candidacies",
            "record_id": r["elec_id"],
            "entity_type": "electoral_candidacy",
            "entity_id": r["elec_id"],
            "role_in_alert": "electoral_list_entry",
            "snapshot": {"party_name": r["party_name"], "year": r["year"]},
        },
        {
            "record_table": "company_roles",
            "record_id": r["role_id"],
            "entity_type": "company_role",
            "entity_id": r["role_id"],
            "role_in_alert": "corporate_role",
            "snapshot": {"role": r["role"]},
        },
        {
            "record_table": "companies",
            "record_id": r["company_id"],
            "entity_type": "company",
            "entity_id": r["company_id"],
            "role_in_alert": "awardee_company",
            "snapshot": {"name": r["company_name"], "nif": r["company_nif"]},
        },
    ]
    for a in awards[:5]:
        evidence.append(
            {
                "record_table": a["rec_table"],
                "record_id": a["id"],
                "entity_type": "contract" if a["rec_table"] == "contracts" else "subsidy",
                "entity_id": a["id"],
                "role_in_alert": "linked_award",
                "snapshot": {"title": a["title"], "amount": a["amount"]},
            }
        )
    findings.append(
        {
            "title": f"Cruce candidato electoral y adjudicataria: {r['full_name']} / {r['company_name']}",
            "pattern_type": "electoral_contractor_overlap",
            "severity": "critical" if same_terr and total >= 50000 else ("high" if same_terr or total >= 50000 else "medium"),
            "summary": (
                f"{r['full_name']} (candidatura {r['party_name']}, {r['election_type']} {r['year']}) "
                f"ocupa cargo ({r['role']}) en {r['company_name']}, que obtuvo {len(awards)} adjudicación(es) "
                f"por {total:,.2f} EUR."
            ),
            "reasoning": (
                "La coincidencia entre integrantes de listas electorales y administradores de sociedades "
                "adjudicatarias exige verificar posibles conflictos de interés."
            ),
            "confidence": 0.87 if same_terr else 0.76,
            "metrics": {
                "awards_count": len(awards),
                "total_amount": total,
                "same_territory": same_terr,
            },
            "evidence_records": evidence,
        }
    )

for r in official_rows:
    awards = company_awards.get(r["company_id"], [])
    if not awards:
        continue
    key = ("official", r["person_id"], r["company_id"])
    if key in seen:
        continue
    seen.add(key)
    total = round(sum(float(a["amount"] or 0.0) for a in awards), 2)
    same_org = any(r["official_org_id"] and a["organism_id"] == r["official_org_id"] for a in awards)
    evidence = [
        {
            "record_table": "people",
            "record_id": r["person_id"],
            "entity_type": "person",
            "entity_id": r["person_id"],
            "role_in_alert": "public_official_and_officer",
            "snapshot": {"full_name": r["full_name"]},
        },
        {
            "record_table": "public_officials",
            "record_id": r["official_id"],
            "entity_type": "public_official",
            "entity_id": r["official_id"],
            "role_in_alert": "public_office_held",
            "snapshot": {"role_title": r["role_title"], "role_category": r["role_category"]},
        },
        {
            "record_table": "company_roles",
            "record_id": r["role_id"],
            "entity_type": "company_role",
            "entity_id": r["role_id"],
            "role_in_alert": "corporate_role",
            "snapshot": {"role": r["role"]},
        },
        {
            "record_table": "companies",
            "record_id": r["company_id"],
            "entity_type": "company",
            "entity_id": r["company_id"],
            "role_in_alert": "awardee_company",
            "snapshot": {"name": r["company_name"], "nif": r["company_nif"]},
        },
    ]
    for a in awards[:5]:
        evidence.append(
            {
                "record_table": a["rec_table"],
                "record_id": a["id"],
                "entity_type": "contract" if a["rec_table"] == "contracts" else "subsidy",
                "entity_id": a["id"],
                "role_in_alert": "linked_award",
                "snapshot": {"title": a["title"], "amount": a["amount"]},
            }
        )
    findings.append(
        {
            "title": f"Posible puerta giratoria o conflicto de cargo público: {r['full_name']} / {r['company_name']}",
            "pattern_type": "revolving_door",
            "severity": "critical" if same_org else "high",
            "summary": (
                f"{r['full_name']} ({r['role_title']}) figura en cargo societario ({r['role']}) "
                f"de {r['company_name']}, adjudicataria de {len(awards)} contrato(s)/ayuda(s) por {total:,.2f} EUR."
            ),
            "reasoning": (
                "El vínculo entre cargos públicos de la administración y empresas que contratan o reciben "
                "ayudas públicas requiere comprobación de compatibilidades e incompatibilidades."
            ),
            "confidence": 0.92 if same_org else 0.81,
            "metrics": {
                "awards_count": len(awards),
                "total_amount": total,
                "same_organism": same_org,
            },
            "evidence_records": evidence,
        }
    )

FINDINGS = findings
'''
    return {
        "name": "electoral_official_contractor_overlap",
        "hypothesis": "Cruzar listas electorales y cargos públicos con administradores de empresas adjudicatarias (puertas giratorias y conflictos).",
        "language": "python",
        "code": code.strip(),
        "required_tables": ("company_roles",),
        "keywords": ("electoral", "candidato", "cargo", "publico", "puerta", "giratoria", "conflicto"),
    }


def _script_single_bidder_emergency(schema: dict[str, Any]) -> dict[str, Any]:
    code = '''
rows = query("""
    SELECT
        c.id AS contract_id,
        c.title,
        c.expediente,
        c.organism_id,
        o.name AS organism_name,
        c.winner_company_id,
        comp.name AS company_name,
        comp.nif AS company_nif,
        c.procedure_type,
        c.num_offers,
        c.is_emergency,
        COALESCE(c.award_amount, c.budget_no_vat, c.estimated_value, 0.0) AS amount,
        (SELECT count(*) FROM tender_documents td WHERE td.contract_id = c.id) AS doc_count
    FROM contracts c
    JOIN public_organisms o ON o.id = c.organism_id
    LEFT JOIN companies comp ON comp.id = c.winner_company_id
    WHERE (c.is_emergency = 1 OR c.num_offers = 1 OR c.procedure_type IN ('emergencia', 'negociado'))
      AND COALESCE(c.award_amount, c.budget_no_vat, c.estimated_value, 0.0) >= 30000.0
    ORDER BY amount DESC
    LIMIT 25
""")

findings = []
for r in rows:
    amt = float(r["amount"] or 0.0)
    is_emerg = bool(r["is_emergency"]) or r["procedure_type"] == "emergencia"
    single = r["num_offers"] == 1
    reasons = []
    if is_emerg:
        reasons.append("tramitación de emergencia")
    if single:
        reasons.append("licitador único (1 oferta)")
    elif r["procedure_type"] == "negociado":
        reasons.append("procedimiento negociado")
    if int(r["doc_count"] or 0) == 0:
        reasons.append("sin pliegos/documentos registrados")

    severity = "critical" if (is_emerg and amt >= 150000) or (single and amt >= 250000) else ("high" if amt >= 100000 else "medium")
    evidence = [
        {
            "record_table": "contracts",
            "record_id": r["contract_id"],
            "entity_type": "contract",
            "entity_id": r["contract_id"],
            "role_in_alert": "flagged_tender",
            "snapshot": {"title": r["title"], "amount": amt, "num_offers": r["num_offers"]},
        },
        {
            "record_table": "public_organisms",
            "record_id": r["organism_id"],
            "entity_type": "organism",
            "entity_id": r["organism_id"],
            "role_in_alert": "contracting_organism",
            "snapshot": {"name": r["organism_name"]},
        },
    ]
    if r["winner_company_id"]:
        evidence.append(
            {
                "record_table": "companies",
                "record_id": r["winner_company_id"],
                "entity_type": "company",
                "entity_id": r["winner_company_id"],
                "role_in_alert": "awardee",
                "snapshot": {"name": r["company_name"], "nif": r["company_nif"]},
            }
        )

    findings.append(
        {
            "title": f"Licitación de alto importe con competencia limitada: {r['title'][:70]}",
            "pattern_type": "single_bidder_emergency",
            "severity": severity,
            "summary": (
                f"{r['organism_name']} adjudicó '{r['title']}' por {amt:,.2f} EUR "
                f"({', '.join(reasons)})."
            ),
            "reasoning": (
                "Los contratos de importe significativo adjudicados por emergencia, negociado sin "
                "publicidad o con un único licitador presentan mayor riesgo de restricción de competencia."
            ),
            "confidence": 0.80,
            "metrics": {
                "amount": amt,
                "num_offers": r["num_offers"],
                "is_emergency": is_emerg,
                "doc_count": int(r["doc_count"] or 0),
            },
            "evidence_records": evidence,
        }
    )

FINDINGS = findings
'''
    return {
        "name": "single_bidder_emergency_high_value",
        "hypothesis": "Detectar licitaciones de emergencia, procedimiento negociado o licitador único de alto importe.",
        "language": "python",
        "code": code.strip(),
        "required_tables": ("contracts", "public_organisms"),
        "keywords": ("emergencia", "unico", "oferta", "negociado", "pliego", "licitacion"),
    }


def _script_weak_link_centrality(schema: dict[str, Any]) -> dict[str, Any]:
    code = '''
import collections

links = query("""
    SELECT id, src_type, src_id, dst_type, dst_id, relation_code, confidence, hop_count
    FROM entity_links
    WHERE link_kind = 'inferred_weak'
""")

type_to_table = {
    "organism": "public_organisms",
    "company": "companies",
    "person": "people",
    "contract": "contracts",
    "subsidy": "subsidies",
    "boe_event": "boe_events",
    "territory": "territories",
}

node_links = collections.defaultdict(list)
for lk in links:
    node_links[(lk["src_type"], lk["src_id"])].append(lk)
    node_links[(lk["dst_type"], lk["dst_id"])].append(lk)

findings = []
for (ntype, nid), lks in sorted(node_links.items(), key=lambda kv: len(kv[1]), reverse=True)[:15]:
    if len(lks) < 2 or ntype not in type_to_table:
        continue
    rel_codes = sorted({x["relation_code"] for x in lks})
    max_conf = max(float(x["confidence"]) for x in lks)
    evidence = [
        {
            "record_table": type_to_table[ntype],
            "record_id": nid,
            "entity_type": ntype,
            "entity_id": nid,
            "role_in_alert": "high_centrality_entity",
            "snapshot": {"weak_link_count": len(lks)},
        }
    ]
    for x in lks[:10]:
        evidence.append(
            {
                "record_table": "entity_links",
                "record_id": x["id"],
                "entity_type": "entity_link",
                "entity_id": x["id"],
                "role_in_alert": "inferred_weak_link",
                "snapshot": {"relation_code": x["relation_code"], "confidence": x["confidence"]},
            }
        )
    findings.append(
        {
            "title": f"Nodo con alta centralidad en conexiones débiles ({len(lks)} vínculos): {nid}",
            "pattern_type": "weak_link_centrality",
            "severity": "high" if len(lks) >= 4 else "medium",
            "summary": (
                f"La entidad {ntype} '{nid}' acumula {len(lks)} conexiones débiles inferidas "
                f"({', '.join(rel_codes[:5])})."
            ),
            "reasoning": (
                "La convergencia de múltiples señales indirectas independientes sobre un mismo nodo "
                "incrementa la prioridad investigadora de la red."
            ),
            "confidence": round(min(0.94, max_conf + 0.05), 3),
            "metrics": {
                "weak_link_count": len(lks),
                "relation_codes": rel_codes,
                "max_link_confidence": max_conf,
            },
            "evidence_records": evidence,
        }
    )

FINDINGS = findings
'''
    return {
        "name": "weak_link_high_centrality",
        "hypothesis": "Priorizar entidades con convergencia de múltiples conexiones débiles inferidas en entity_links.",
        "language": "python",
        "code": code.strip(),
        "required_tables": ("entity_links",),
        "keywords": ("debil", "debiles", "centralidad", "grafo", "conexion", "red"),
    }


def _script_masked_and_dual_subsidies(schema: dict[str, Any]) -> dict[str, Any]:
    code = '''
masked = query("""
    SELECT s.id, s.title, s.organism_id, o.name AS organism_name,
           s.bdns_convocatoria_id, s.beneficiary_name_raw,
           COALESCE(s.amount, s.equivalent_aid, 0.0) AS amount
    FROM subsidies s
    JOIN public_organisms o ON o.id = s.organism_id
    WHERE s.is_masked_beneficiary = 1
      AND COALESCE(s.amount, s.equivalent_aid, 0.0) >= 10000.0
    ORDER BY amount DESC
    LIMIT 15
""")

dual = query("""
    SELECT
        c.organism_id,
        o.name AS organism_name,
        c.winner_company_id AS company_id,
        comp.name AS company_name,
        comp.nif AS company_nif,
        MIN(c.id) AS sample_contract_id,
        MIN(s.id) AS sample_subsidy_id,
        COUNT(DISTINCT c.id) AS contract_count,
        COUNT(DISTINCT s.id) AS subsidy_count,
        SUM(DISTINCT COALESCE(c.award_amount, c.budget_no_vat, 0.0)) AS contract_sum,
        SUM(DISTINCT COALESCE(s.amount, s.equivalent_aid, 0.0)) AS subsidy_sum
    FROM contracts c
    JOIN subsidies s
      ON s.beneficiary_company_id = c.winner_company_id
     AND s.organism_id = c.organism_id
    JOIN public_organisms o ON o.id = c.organism_id
    JOIN companies comp ON comp.id = c.winner_company_id
    GROUP BY c.organism_id, c.winner_company_id
""")

findings = []
for r in masked:
    amt = float(r["amount"] or 0.0)
    findings.append(
        {
            "title": f"Subvención elevada con beneficiario anonimizado/enmascarado ({amt:,.0f} EUR)",
            "pattern_type": "masked_subsidy_anomaly",
            "severity": "high" if amt >= 50000 else "medium",
            "summary": (
                f"{r['organism_name']} concedió {amt:,.2f} EUR en '{r['title']}' a un beneficiario "
                f"enmascarado ('{r['beneficiary_name_raw'] or 'opaco'}')."
            ),
            "reasoning": (
                "Las subvenciones de cuantía elevada publicadas con beneficiario oculto o anonimizado "
                "requieren contraste cruzado con BDNS y registros autonómicos."
            ),
            "confidence": 0.77,
            "metrics": {"amount": amt, "bdns_convocatoria_id": r["bdns_convocatoria_id"]},
            "evidence_records": [
                {
                    "record_table": "subsidies",
                    "record_id": r["id"],
                    "entity_type": "subsidy",
                    "entity_id": r["id"],
                    "role_in_alert": "masked_subsidy",
                    "snapshot": {"title": r["title"], "amount": amt},
                },
                {
                    "record_table": "public_organisms",
                    "record_id": r["organism_id"],
                    "entity_type": "organism",
                    "entity_id": r["organism_id"],
                    "role_in_alert": "granting_organism",
                    "snapshot": {"name": r["organism_name"]},
                },
            ],
        }
    )

for d in dual:
    total = round(float(d["contract_sum"] or 0.0) + float(d["subsidy_sum"] or 0.0), 2)
    findings.append(
        {
            "title": f"Doble vía contratos + subvenciones del mismo organismo: {d['company_name']}",
            "pattern_type": "dual_contract_subsidy_recipient",
            "severity": "high" if total >= 100000 else "medium",
            "summary": (
                f"{d['company_name']} recibió simultáneamente {d['contract_count']} contrato(s) y "
                f"{d['subsidy_count']} subvención(es) de {d['organism_name']} por {total:,.2f} EUR."
            ),
            "reasoning": (
                "La concurrencia de contratos públicos y subvenciones directas desde el mismo órgano "
                "hacia la misma sociedad mercantil merece revisión de doble financiación o dependencia."
            ),
            "confidence": 0.75,
            "metrics": {
                "contract_count": d["contract_count"],
                "subsidy_count": d["subsidy_count"],
                "total_amount": total,
            },
            "evidence_records": [
                {
                    "record_table": "companies",
                    "record_id": d["company_id"],
                    "entity_type": "company",
                    "entity_id": d["company_id"],
                    "role_in_alert": "dual_recipient",
                    "snapshot": {"name": d["company_name"], "nif": d["company_nif"]},
                },
                {
                    "record_table": "public_organisms",
                    "record_id": d["organism_id"],
                    "entity_type": "organism",
                    "entity_id": d["organism_id"],
                    "role_in_alert": "granting_organism",
                    "snapshot": {"name": d["organism_name"]},
                },
                {
                    "record_table": "contracts",
                    "record_id": d["sample_contract_id"],
                    "entity_type": "contract",
                    "entity_id": d["sample_contract_id"],
                    "role_in_alert": "sample_contract",
                    "snapshot": {},
                },
                {
                    "record_table": "subsidies",
                    "record_id": d["sample_subsidy_id"],
                    "entity_type": "subsidy",
                    "entity_id": d["sample_subsidy_id"],
                    "role_in_alert": "sample_subsidy",
                    "snapshot": {},
                },
            ],
        }
    )

FINDINGS = findings
'''
    return {
        "name": "masked_or_anomalous_subsidies",
        "hypothesis": "Detectar subvenciones elevadas con beneficiario oculto y empresas con doble flujo de contratos y ayudas.",
        "language": "python",
        "code": code.strip(),
        "required_tables": ("subsidies", "public_organisms"),
        "keywords": ("subvencion", "subvenciones", "bdns", "raisc", "enmascarado", "doble"),
    }


def _script_insolvency_dissolution_sql(schema: dict[str, Any]) -> dict[str, Any]:
    sql = """
SELECT
    'Adjudicación a empresa disuelta o concursal: ' || comp.name AS title,
    'insolvency_or_dissolution_award' AS pattern_type,
    'critical' AS severity,
    comp.name || ' consta en estado "' || comp.status || '" pero figura como adjudicataria en ' || o.name || '.' AS summary,
    'La adjudicación de fondos públicos a sociedades extinguidas, disueltas o en situación concursal constituye un indicador de anomalía grave.' AS reasoning,
    0.93 AS confidence,
    json_object('company_status', comp.status, 'amount', COALESCE(c.award_amount, c.budget_no_vat, 0.0)) AS metrics_json,
    json_array(
        json_object('record_table', 'companies', 'record_id', comp.id, 'entity_type', 'company', 'entity_id', comp.id, 'role_in_alert', 'insolvent_or_dissolved_company'),
        json_object('record_table', 'contracts', 'record_id', c.id, 'entity_type', 'contract', 'entity_id', c.id, 'role_in_alert', 'awarded_contract'),
        json_object('record_table', 'public_organisms', 'record_id', o.id, 'entity_type', 'organism', 'entity_id', o.id, 'role_in_alert', 'contracting_organism')
    ) AS evidence_json
FROM contracts c
JOIN companies comp ON comp.id = c.winner_company_id
JOIN public_organisms o ON o.id = c.organism_id
WHERE comp.status IN ('dissolved', 'insolvent')
LIMIT 20
"""
    return {
        "name": "insolvency_or_dissolution_award_sql",
        "hypothesis": "Consulta SQL directa para detectar adjudicaciones a sociedades disueltas o en concurso.",
        "language": "sql",
        "code": sql.strip(),
        "required_tables": ("contracts", "companies", "public_organisms"),
        "keywords": ("concurso", "concursal", "disuelta", "insolvente", "extinguida", "sql"),
    }


_TEMPLATE_BUILDERS = (
    _script_contract_splitting,
    _script_new_company_rapid_award,
    _script_low_capital_high_award,
    _script_shared_director_and_address,
    _script_electoral_official_overlap,
    _script_single_bidder_emergency,
    _script_weak_link_centrality,
    _script_masked_and_dual_subsidies,
    _script_insolvency_dissolution_sql,
)


def _generate_deterministic_scripts(
    schema: dict[str, Any],
    *,
    prompt: str | None = None,
    max_scripts: int = 8,
    generator_label: str = "deterministic",
) -> list[dict[str, Any]]:
    counts = schema.get("table_counts", {})
    prompt_lower = (prompt or "").lower()

    candidates: list[tuple[int, int, dict[str, Any]]] = []
    for idx, builder in enumerate(_TEMPLATE_BUILDERS):
        spec = builder(schema)
        req_tables = spec.pop("required_tables", ())
        keywords = spec.pop("keywords", ())
        # Skip scripts whose required core tables are completely empty
        if any(counts.get(tbl, 0) == 0 for tbl in req_tables):
            continue
        score = 0
        if prompt_lower:
            score = sum(10 for kw in keywords if kw in prompt_lower)
        candidates.append((-score, idx, spec))

    # If the database has no populated tables yet, still keep basic templates so runs aren't empty
    if not candidates:
        for idx, builder in enumerate(_TEMPLATE_BUILDERS[:max_scripts]):
            spec = builder(schema)
            spec.pop("required_tables", None)
            spec.pop("keywords", None)
            candidates.append((0, idx, spec))

    candidates.sort(key=lambda item: (item[0], item[1]))
    selected: list[dict[str, Any]] = []
    for _, _, spec in candidates[: max(1, max_scripts)]:
        spec["generator"] = generator_label
        selected.append(spec)
    return selected


# ---------------------------------------------------------------------------
# External LLM Providers
# ---------------------------------------------------------------------------

def _build_llm_messages(schema: dict[str, Any], prompt: str | None, max_scripts: int) -> tuple[str, str]:
    system_msg = (
        "You are an investigative data journalism script generator for Spanish public procurement, "
        "subsidies, BOE/BORME corporate acts, electoral lists, and public officials stored in SQLite.\n"
        "Return ONLY a JSON array of up to {max_scripts} objects, each with keys:\n"
        '- "name": short snake_case identifier\n'
        '- "hypothesis": concise Spanish hypothesis\n'
        '- "language": "python" or "sql"\n'
        '- "code": executable script\n'
        "Python scripts MUST:\n"
        "- Import ONLY from json, math, statistics, datetime, collections, re, itertools, decimal.\n"
        "- NEVER use os, subprocess, sys, open, getattr, eval, exec, or any __dunder__ attribute/name.\n"
        "- Query the DB ONLY via the pre-injected query(sql, params=()) -> list[dict] helper.\n"
        "- Assign FINDINGS = [...] where each finding has: title, pattern_type, severity (low|medium|high|critical), "
        "summary, reasoning, confidence (0..1), metrics (dict), evidence_records (list of {record_table, record_id, role_in_alert})."
    ).format(max_scripts=max_scripts)

    user_msg = (
        f"Live SQLite schema & row counts:\n{json.dumps(schema, ensure_ascii=False, indent=2)}\n\n"
        f"User focus prompt: {prompt or 'Detectar irregularidades, fraccionamiento, conflictos y conexiones débiles.'}"
    )
    return system_msg, user_msg


def _extract_json_array(text: str) -> list[dict[str, Any]]:
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```[a-zA-Z]*\n?", "", cleaned)
        cleaned = re.sub(r"\n?```$", "", cleaned).strip()
    data = json.loads(cleaned)
    if isinstance(data, dict) and isinstance(data.get("scripts"), list):
        data = data["scripts"]
    if not isinstance(data, list):
        raise ValueError("LLM response is not a JSON list")
    return data


def _call_llm_provider(
    provider: str,
    credential: str,
    schema: dict[str, Any],
    *,
    prompt: str | None,
    max_scripts: int,
) -> list[dict[str, Any]]:
    system_msg, user_msg = _build_llm_messages(schema, prompt, max_scripts)

    if provider == "openai":
        model = os.environ.get("AGORA_LLM_MODEL", "gpt-4o-mini")
        base_url = os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/")
        resp = httpx.post(
            f"{base_url}/chat/completions",
            headers={"Authorization": f"Bearer {credential}"},
            json={
                "model": model,
                "temperature": 0.1,
                "messages": [
                    {"role": "system", "content": system_msg},
                    {"role": "user", "content": user_msg},
                ],
            },
            timeout=45.0,
        )
        resp.raise_for_status()
        content = resp.json()["choices"][0]["message"]["content"]
        return _extract_json_array(content)

    if provider == "anthropic":
        model = os.environ.get("AGORA_LLM_MODEL", "claude-3-5-sonnet-latest")
        resp = httpx.post(
            "https://api.anthropic.com/v1/messages",
            headers={
                "x-api-key": credential,
                "anthropic-version": "2023-06-01",
            },
            json={
                "model": model,
                "max_tokens": 4096,
                "system": system_msg,
                "messages": [{"role": "user", "content": user_msg}],
            },
            timeout=45.0,
        )
        resp.raise_for_status()
        content = resp.json()["content"][0]["text"]
        return _extract_json_array(content)

    if provider == "gemini":
        model = os.environ.get("AGORA_LLM_MODEL", "gemini-2.0-flash")
        resp = httpx.post(
            f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
            params={"key": credential},
            json={
                "contents": [{"parts": [{"text": f"{system_msg}\n\n{user_msg}"}]}],
                "generationConfig": {"temperature": 0.1, "responseMimeType": "application/json"},
            },
            timeout=45.0,
        )
        resp.raise_for_status()
        content = resp.json()["candidates"][0]["content"]["parts"][0]["text"]
        return _extract_json_array(content)

    if provider == "ollama":
        model = os.environ.get("AGORA_LLM_MODEL", "llama3.1")
        base_url = credential.rstrip("/")
        resp = httpx.post(
            f"{base_url}/api/chat",
            json={
                "model": model,
                "stream": False,
                "format": "json",
                "messages": [
                    {"role": "system", "content": system_msg},
                    {"role": "user", "content": user_msg},
                ],
            },
            timeout=45.0,
        )
        resp.raise_for_status()
        content = resp.json()["message"]["content"]
        return _extract_json_array(content)

    raise ValueError(f"Unsupported LLM provider: {provider}")


def generate_investigation_scripts(
    db_path: Path | str | None = None,
    *,
    prompt: str | None = None,
    max_scripts: int = 8,
) -> list[dict[str, Any]]:
    """
    Generate validated investigative scripts tailored to the live database.

    Uses the configured LLM provider when available and falls back cleanly to
    data-driven deterministic scripts if no key is set or if LLM output fails AST checks.
    """
    schema = inspect_schema(db_path)
    provider, credential = resolve_llm_provider()

    if provider != "deterministic" and credential:
        try:
            raw_scripts = _call_llm_provider(
                provider, credential, schema, prompt=prompt, max_scripts=max_scripts
            )
            valid_scripts: list[dict[str, Any]] = []
            for item in raw_scripts[: max(1, max_scripts)]:
                if not isinstance(item, dict):
                    continue
                lang = str(item.get("language") or "").strip().lower()
                code = str(item.get("code") or "")
                name = str(item.get("name") or "llm_script").strip()
                hypothesis = str(item.get("hypothesis") or prompt or name).strip()
                if lang == "python":
                    try:
                        validate_python_ast(code)
                    except SandboxValidationError as exc:
                        log.warning("LLM script %r rejected by AST validator: %s", name, exc)
                        continue
                elif lang == "sql":
                    if not code.strip():
                        continue
                else:
                    continue
                valid_scripts.append(
                    {
                        "name": name,
                        "hypothesis": hypothesis,
                        "language": lang,
                        "code": code,
                        "generator": provider,
                    }
                )
            if valid_scripts:
                return valid_scripts
            log.warning("No valid AST-verified scripts from %s; falling back to deterministic", provider)
        except Exception as exc:
            log.warning("LLM provider %s failed (%s); falling back to deterministic", provider, exc)
        return _generate_deterministic_scripts(
            schema,
            prompt=prompt,
            max_scripts=max_scripts,
            generator_label="deterministic_fallback",
        )

    return _generate_deterministic_scripts(
        schema,
        prompt=prompt,
        max_scripts=max_scripts,
        generator_label="deterministic",
    )
