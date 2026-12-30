"""Idempotent database loader, FTS5 maintainer, and canonical entity merger for investigation.sqlite."""

from __future__ import annotations

import json
import re
import sqlite3
import sys
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .normalize import (
    infer_admin_level_from_dir3,
    is_masked_nif,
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
    sha1_12,
    sha1_8,
)

REPO = Path(__file__).resolve().parents[2]
API_DIR = REPO / "api"


def _import_investigation_db():
    try:
        from agora_api.investigation import db as inv_db  # type: ignore
        return inv_db
    except ImportError:
        if str(API_DIR) not in sys.path:
            sys.path.insert(0, str(API_DIR))
        from agora_api.investigation import db as inv_db  # type: ignore
        return inv_db


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


_ENTITY_KIND_TO_TABLE: dict[str, str] = {
    "organism": "public_organisms",
    "public_organism": "public_organisms",
    "public_organisms": "public_organisms",
    "company": "companies",
    "companies": "companies",
    "person": "people",
    "people": "people",
    "contract": "contracts",
    "contracts": "contracts",
    "tender_document": "tender_documents",
    "tender_documents": "tender_documents",
    "subsidy": "subsidies",
    "subsidies": "subsidies",
    "boe_event": "boe_events",
    "boe_events": "boe_events",
    "company_role": "company_roles",
    "company_roles": "company_roles",
    "electoral_candidacy": "electoral_candidacies",
    "electoral_candidacies": "electoral_candidacies",
    "public_official": "public_officials",
    "public_officials": "public_officials",
    "territory": "territories",
    "territories": "territories",
}


class InvestigationLoader:
    """Thread-local / single-run idempotent loader into investigation.sqlite."""

    def __init__(
        self,
        db_path: Path | str | None = None,
        *,
        auto_init: bool = True,
        sync_territories_if_empty: bool = True,
    ) -> None:
        inv_db = _import_investigation_db()
        self._inv_db = inv_db
        self.db_path = Path(db_path) if db_path is not None else inv_db.get_investigation_db_path()

        if auto_init:
            if not self.db_path.exists():
                inv_db.init_db(
                    self.db_path,
                    seed_sources=True,
                    sync_territories_data=sync_territories_if_empty,
                )
            else:
                probe = inv_db.connect(readonly=False, db_path=self.db_path)
                try:
                    has_tables = probe.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sources'"
                    ).fetchone()
                    if not has_tables:
                        probe.close()
                        inv_db.init_db(
                            self.db_path,
                            seed_sources=True,
                            sync_territories_data=sync_territories_if_empty,
                        )
                    else:
                        inv_db.seed_default_sources(probe)
                        if sync_territories_if_empty:
                            t_count = probe.execute("SELECT count(*) FROM territories").fetchone()[0]
                            if t_count == 0:
                                inv_db.sync_territories(probe)
                finally:
                    try:
                        probe.close()
                    except Exception:
                        pass

        self.con: sqlite3.Connection = inv_db.connect(readonly=False, db_path=self.db_path)
        self._territory_cache: dict[str, Any] | None = None

    def __enter__(self) -> InvestigationLoader:
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()

    def close(self) -> None:
        if self.con:
            self.con.close()

    def commit(self) -> None:
        self.con.commit()

    @contextmanager
    def _tx(self):
        """Use a savepoint if already inside an outer transaction; else start/commit a transaction."""
        if self.con.in_transaction:
            sp = f"sp_{uuid.uuid4().hex[:10]}"
            self.con.execute(f"SAVEPOINT {sp}")
            try:
                yield
            except BaseException:
                self.con.execute(f"ROLLBACK TO SAVEPOINT {sp}")
                self.con.execute(f"RELEASE SAVEPOINT {sp}")
                raise
            else:
                self.con.execute(f"RELEASE SAVEPOINT {sp}")
        else:
            with self.con:
                yield

    # ------------------------------------------------------------------
    # Provenance / ingestion_runs
    # ------------------------------------------------------------------

    def start_run(
        self,
        source_id: str,
        pipeline_name: str,
        *,
        extracted_at: str | None = None,
        raw_path: str | Path | None = None,
        raw_sha256: str | None = None,
        meta: dict[str, Any] | None = None,
        run_id: str | None = None,
    ) -> str:
        src = self.con.execute("SELECT id FROM sources WHERE id = ?", (source_id,)).fetchone()
        if src is None:
            raise ValueError(f"Unknown source_id={source_id!r}; register it in sources first")

        now = utc_now()
        rid = run_id or f"run:{pipeline_name}:{now.replace(':', '')}:{uuid.uuid4().hex[:8]}"
        with self.con:
            self.con.execute(
                """
                INSERT INTO ingestion_runs (
                    id, source_id, pipeline_name, started_at, status,
                    extracted_at, raw_path, raw_sha256, meta_json
                ) VALUES (?, ?, ?, ?, 'running', ?, ?, ?, ?)
                """,
                (
                    rid,
                    source_id,
                    pipeline_name,
                    now,
                    extracted_at or now,
                    str(raw_path) if raw_path is not None else None,
                    raw_sha256,
                    json.dumps(meta, ensure_ascii=False) if meta is not None else None,
                ),
            )
        return rid

    def finish_run(
        self,
        run_id: str,
        *,
        records_read: int = 0,
        records_upserted: int = 0,
        records_skipped: int = 0,
        raw_path: str | Path | None = None,
        raw_sha256: str | None = None,
        meta: dict[str, Any] | None = None,
        coverage_status: str | None = None,
    ) -> None:
        now = utc_now()
        with self.con:
            self.con.execute(
                """
                UPDATE ingestion_runs
                SET finished_at = ?,
                    status = 'success',
                    records_read = ?,
                    records_upserted = ?,
                    records_skipped = ?,
                    raw_path = COALESCE(?, raw_path),
                    raw_sha256 = COALESCE(?, raw_sha256),
                    meta_json = COALESCE(?, meta_json)
                WHERE id = ?
                """,
                (
                    now,
                    records_read,
                    records_upserted,
                    records_skipped,
                    str(raw_path) if raw_path is not None else None,
                    raw_sha256,
                    json.dumps(meta, ensure_ascii=False) if meta is not None else None,
                    run_id,
                ),
            )
            row = self.con.execute(
                "SELECT source_id FROM ingestion_runs WHERE id = ?", (run_id,)
            ).fetchone()
            if row:
                if coverage_status:
                    self.con.execute(
                        "UPDATE sources SET last_synced_at = ?, coverage_status = ? WHERE id = ?",
                        (now, coverage_status, row[0]),
                    )
                else:
                    self.con.execute(
                        "UPDATE sources SET last_synced_at = ? WHERE id = ?",
                        (now, row[0]),
                    )

    def fail_run(
        self,
        run_id: str,
        error_message: str,
        *,
        records_read: int = 0,
        records_upserted: int = 0,
        records_skipped: int = 0,
        meta: dict[str, Any] | None = None,
        coverage_status: str | None = None,
    ) -> None:
        now = utc_now()
        with self.con:
            self.con.execute(
                """
                UPDATE ingestion_runs
                SET finished_at = ?,
                    status = 'failed',
                    records_read = ?,
                    records_upserted = ?,
                    records_skipped = ?,
                    error_message = ?,
                    meta_json = COALESCE(?, meta_json)
                WHERE id = ?
                """,
                (
                    now,
                    records_read,
                    records_upserted,
                    records_skipped,
                    error_message[:4000],
                    json.dumps(meta, ensure_ascii=False) if meta is not None else None,
                    run_id,
                ),
            )
            if coverage_status:
                row = self.con.execute(
                    "SELECT source_id FROM ingestion_runs WHERE id = ?", (run_id,)
                ).fetchone()
                if row:
                    self.con.execute(
                        "UPDATE sources SET coverage_status = ? WHERE id = ?",
                        (coverage_status, row[0]),
                    )

    # ------------------------------------------------------------------
    # FTS5 & territory helpers
    # ------------------------------------------------------------------

    def _delete_fts_rows(self, entity_kind: str, entity_id: str) -> None:
        if entity_id.isascii():
            tokens = re.findall(r"[0-9A-Za-z]+", entity_id)
            if tokens:
                # Use the longest/last token with FTS5 inverted index, then verify exact match
                rarest = max(reversed(tokens), key=len)
                match_q = f'entity_id : "{rarest}"'
                rowids = [
                    r[0]
                    for r in self.con.execute(
                        """
                        SELECT rowid FROM investigation_fts
                        WHERE investigation_fts MATCH ? AND entity_kind = ? AND entity_id = ?
                        """,
                        (match_q, entity_kind, entity_id),
                    ).fetchall()
                ]
                if rowids:
                    placeholders = ",".join("?" * len(rowids))
                    self.con.execute(
                        f"DELETE FROM investigation_fts WHERE rowid IN ({placeholders})",
                        rowids,
                    )
                return
        self.con.execute(
            "DELETE FROM investigation_fts WHERE entity_kind = ? AND entity_id = ?",
            (entity_kind, entity_id),
        )

    def upsert_fts(
        self,
        entity_kind: str,
        entity_id: str,
        title: str,
        subtitle: str = "",
        body: str = "",
    ) -> None:
        """Idempotent FTS5 upsert: delete-before-insert prevents duplicate rows."""
        self._delete_fts_rows(entity_kind, entity_id)
        self.con.execute(
            """
            INSERT INTO investigation_fts (entity_kind, entity_id, title, subtitle, body)
            VALUES (?, ?, ?, ?, ?)
            """,
            (entity_kind, entity_id, title or "", subtitle or "", body or ""),
        )

    def delete_fts(self, entity_kind: str, entity_id: str) -> None:
        self._delete_fts_rows(entity_kind, entity_id)

    def _ensure_territory_cache(self) -> dict[str, Any]:
        if self._territory_cache is not None:
            return self._territory_cache

        ids: set[str] = set()
        mun_by_code: dict[str, str] = {}
        prov_by_code: dict[str, str] = {}
        ccaa_by_code: dict[str, str] = {}
        mun_by_norm: dict[str, str] = {}
        prov_by_norm: dict[str, str] = {}
        ccaa_by_norm: dict[str, str] = {}

        rows = self.con.execute(
            "SELECT id, level, code, name FROM territories"
        ).fetchall()
        for tid, level, code, name in rows:
            ids.add(tid)
            norm = normalize_name(name)
            variants = [norm] if norm else []
            if "/" in name:
                for part in name.split("/"):
                    p_norm = normalize_name(part)
                    if p_norm:
                        variants.append(p_norm)

            if level == "municipality":
                mun_by_code[code.zfill(5)] = tid
                for v in variants:
                    mun_by_norm.setdefault(v, tid)
            elif level == "province":
                prov_by_code[code.zfill(2)] = tid
                for v in variants:
                    prov_by_norm.setdefault(v, tid)
            elif level == "autonomous_community":
                ccaa_by_code[code.zfill(2)] = tid
                for v in variants:
                    ccaa_by_norm.setdefault(v, tid)

        self._territory_cache = {
            "ids": ids,
            "mun_by_code": mun_by_code,
            "prov_by_code": prov_by_code,
            "ccaa_by_code": ccaa_by_code,
            "mun_by_norm": mun_by_norm,
            "prov_by_norm": prov_by_norm,
            "ccaa_by_norm": ccaa_by_norm,
        }
        return self._territory_cache

    def invalidate_territory_cache(self) -> None:
        self._territory_cache = None

    def resolve_territory_id(
        self,
        *,
        territory_id: str | None = None,
        ccaa_code: str | None = None,
        province_code: str | None = None,
        municipality_code: str | None = None,
        nuts_code: str | None = None,
        name: str | None = None,
    ) -> str | None:
        cache = self._ensure_territory_cache()
        ids = cache["ids"]

        if territory_id and territory_id in ids:
            return territory_id

        if municipality_code:
            m_code = str(municipality_code).strip().zfill(5)
            if m_code in cache["mun_by_code"]:
                return cache["mun_by_code"][m_code]

        if province_code:
            p_code = str(province_code).strip().zfill(2)
            if p_code in cache["prov_by_code"]:
                return cache["prov_by_code"][p_code]

        if nuts_code:
            n_up = nuts_code.strip().upper()
            p_from_nuts = nuts_to_province(n_up)
            if p_from_nuts and p_from_nuts in cache["prov_by_code"]:
                return cache["prov_by_code"][p_from_nuts]
            c_from_nuts = nuts_to_ccaa(n_up)
            if c_from_nuts and c_from_nuts in cache["ccaa_by_code"]:
                return cache["ccaa_by_code"][c_from_nuts]
            if n_up == "ES" and "es:country:es" in ids:
                return "es:country:es"

        if ccaa_code:
            c_code = str(ccaa_code).strip().zfill(2)
            if c_code in cache["ccaa_by_code"]:
                return cache["ccaa_by_code"][c_code]

        if name:
            nm = normalize_name(name)
            if nm in cache["mun_by_norm"]:
                return cache["mun_by_norm"][nm]
            if nm in cache["prov_by_norm"]:
                return cache["prov_by_norm"][nm]
            if nm in cache["ccaa_by_norm"]:
                return cache["ccaa_by_norm"][nm]

        return None

    def entity_exists(self, entity_kind: str, entity_id: str) -> bool:
        table = _ENTITY_KIND_TO_TABLE.get(entity_kind)
        if not table:
            return False
        row = self.con.execute(f"SELECT 1 FROM {table} WHERE id = ? LIMIT 1", (entity_id,)).fetchone()
        return row is not None

    # ------------------------------------------------------------------
    # Entity & Fact Upserts
    # ------------------------------------------------------------------

    def upsert_organism(
        self,
        *,
        name: str,
        source_id: str,
        ingestion_run_id: str,
        organism_id: str | None = None,
        dir3_code: str | None = None,
        nif: str | None = None,
        admin_level: str | None = None,
        organism_type: str | None = None,
        parent_dir3: str | None = None,
        parent_id: str | None = None,
        territory_id: str | None = None,
        ccaa_code: str | None = None,
        province_code: str | None = None,
        municipality_code: str | None = None,
        raw_ref: str | None = None,
        updated_at: str | None = None,
    ) -> str:
        dir3_norm = normalize_dir3(dir3_code)
        nif_norm = normalize_nif(nif)
        name_clean = name.strip()
        name_norm = normalize_name(name_clean)
        if not name_norm:
            raise ValueError("Organism name cannot be empty")

        oid = organism_id or make_organism_id(dir3=dir3_norm, nif=nif_norm, name=name_clean)

        # Avoid UNIQUE(dir3_code) collision if an organism was previously registered under org:nif / org:norm
        if dir3_norm:
            existing = self.con.execute(
                "SELECT id FROM public_organisms WHERE dir3_code = ?", (dir3_norm,)
            ).fetchone()
            if existing and existing[0] != oid:
                oid = existing[0]

        p_dir3 = normalize_dir3(parent_dir3)
        resolved_parent_id: str | None = None
        if parent_id and self.entity_exists("organism", parent_id):
            resolved_parent_id = parent_id
        elif p_dir3 and p_dir3 != dir3_norm:
            candidate_parent = f"org:dir3:{p_dir3}"
            if self.entity_exists("organism", candidate_parent):
                resolved_parent_id = candidate_parent

        mun_code = str(municipality_code).strip().zfill(5) if municipality_code else None
        prov_code = str(province_code).strip().zfill(2) if province_code else (
            mun_code[:2] if mun_code and len(mun_code) >= 2 else None
        )
        cc_code = str(ccaa_code).strip().zfill(2) if ccaa_code else province_to_ccaa(prov_code)

        resolved_territory = self.resolve_territory_id(
            territory_id=territory_id,
            ccaa_code=cc_code,
            province_code=prov_code,
            municipality_code=mun_code,
        )

        lvl = admin_level or infer_admin_level_from_dir3(dir3_norm)
        now = updated_at or utc_now()

        self.con.execute(
            """
            INSERT INTO public_organisms (
                id, dir3_code, nif, name, name_norm, admin_level, organism_type,
                parent_dir3, parent_id, territory_id, ccaa_code, province_code,
                municipality_code, source_id, ingestion_run_id, raw_ref, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                dir3_code = COALESCE(excluded.dir3_code, public_organisms.dir3_code),
                nif = COALESCE(excluded.nif, public_organisms.nif),
                name = CASE WHEN length(excluded.name) >= length(public_organisms.name)
                            THEN excluded.name ELSE public_organisms.name END,
                name_norm = CASE WHEN length(excluded.name) >= length(public_organisms.name)
                            THEN excluded.name_norm ELSE public_organisms.name_norm END,
                admin_level = COALESCE(excluded.admin_level, public_organisms.admin_level),
                organism_type = COALESCE(excluded.organism_type, public_organisms.organism_type),
                parent_dir3 = COALESCE(excluded.parent_dir3, public_organisms.parent_dir3),
                parent_id = COALESCE(excluded.parent_id, public_organisms.parent_id),
                territory_id = COALESCE(excluded.territory_id, public_organisms.territory_id),
                ccaa_code = COALESCE(excluded.ccaa_code, public_organisms.ccaa_code),
                province_code = COALESCE(excluded.province_code, public_organisms.province_code),
                municipality_code = COALESCE(excluded.municipality_code, public_organisms.municipality_code),
                raw_ref = COALESCE(excluded.raw_ref, public_organisms.raw_ref),
                ingestion_run_id = excluded.ingestion_run_id,
                updated_at = excluded.updated_at
            """,
            (
                oid, dir3_norm, nif_norm, name_clean, name_norm, lvl, organism_type,
                p_dir3, resolved_parent_id, resolved_territory, cc_code, prov_code,
                mun_code, source_id, ingestion_run_id, raw_ref, now,
            ),
        )

        # Link any children waiting for this DIR3 parent
        if dir3_norm:
            self.con.execute(
                """
                UPDATE public_organisms
                SET parent_id = ?
                WHERE parent_dir3 = ? AND parent_id IS NULL AND id != ?
                """,
                (oid, dir3_norm, oid),
            )

        subtitle = " · ".join(p for p in [dir3_norm, nif_norm, lvl] if p)
        body = " ".join(p for p in [name_norm, dir3_norm, nif_norm, organism_type, cc_code, prov_code] if p)
        self.upsert_fts("organism", oid, name_clean, subtitle, body)
        return oid

    def upsert_company(
        self,
        *,
        name: str,
        source_id: str,
        ingestion_run_id: str,
        company_id: str | None = None,
        nif: str | None = None,
        borme_hoja_registral: str | None = None,
        province_code: str | None = None,
        territory_id: str | None = None,
        domicilio: str | None = None,
        constitution_date: str | None = None,
        capital_euros: float | None = None,
        status: str = "unknown",
        is_sme: int | None = None,
        raw_ref: str | None = None,
        updated_at: str | None = None,
    ) -> str:
        nif_norm = normalize_nif(nif)
        name_clean = name.strip()
        name_norm = normalize_company_name(name_clean) or normalize_name(name_clean)
        if not name_norm:
            raise ValueError("Company name cannot be empty")

        prov_code = str(province_code).strip().zfill(2) if province_code else None
        cid = company_id or make_company_id(
            nif=nif_norm,
            province_code=prov_code,
            hoja=borme_hoja_registral,
            name=name_clean,
        )

        # Handle UNIQUE(nif) gracefully if company already exists under comp:nif:<NIF> or another ID
        if nif_norm:
            existing = self.con.execute(
                "SELECT id FROM companies WHERE nif = ?", (nif_norm,)
            ).fetchone()
            if existing and existing[0] != cid:
                if self.entity_exists("company", cid):
                    cid = self.merge_company(cid, existing[0], nif=nif_norm, name=name_clean)
                else:
                    cid = existing[0]

        dom_clean = domicilio.strip() if domicilio else None
        dom_norm = normalize_address(dom_clean) if dom_clean else None
        resolved_territory = self.resolve_territory_id(
            territory_id=territory_id,
            province_code=prov_code,
        )
        now = updated_at or utc_now()

        self.con.execute(
            """
            INSERT INTO companies (
                id, nif, name, name_norm, borme_hoja_registral, province_code,
                territory_id, domicilio, domicilio_norm, constitution_date,
                capital_euros, status, is_sme, source_id, ingestion_run_id, raw_ref, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                nif = COALESCE(excluded.nif, companies.nif),
                name = CASE WHEN length(excluded.name) >= length(companies.name)
                            THEN excluded.name ELSE companies.name END,
                name_norm = CASE WHEN length(excluded.name) >= length(companies.name)
                            THEN excluded.name_norm ELSE companies.name_norm END,
                borme_hoja_registral = COALESCE(excluded.borme_hoja_registral, companies.borme_hoja_registral),
                province_code = COALESCE(excluded.province_code, companies.province_code),
                territory_id = COALESCE(excluded.territory_id, companies.territory_id),
                domicilio = COALESCE(excluded.domicilio, companies.domicilio),
                domicilio_norm = COALESCE(excluded.domicilio_norm, companies.domicilio_norm),
                constitution_date = COALESCE(excluded.constitution_date, companies.constitution_date),
                capital_euros = COALESCE(excluded.capital_euros, companies.capital_euros),
                status = CASE WHEN excluded.status != 'unknown' THEN excluded.status ELSE companies.status END,
                is_sme = COALESCE(excluded.is_sme, companies.is_sme),
                raw_ref = COALESCE(excluded.raw_ref, companies.raw_ref),
                ingestion_run_id = excluded.ingestion_run_id,
                updated_at = excluded.updated_at
            """,
            (
                cid, nif_norm, name_clean, name_norm, borme_hoja_registral, prov_code,
                resolved_territory, dom_clean, dom_norm, constitution_date,
                capital_euros, status, is_sme, source_id, ingestion_run_id, raw_ref, now,
            ),
        )

        subtitle = " · ".join(p for p in [nif_norm, borme_hoja_registral, prov_code] if p)
        body = " ".join(p for p in [name_norm, nif_norm, dom_norm, borme_hoja_registral] if p)
        self.upsert_fts("company", cid, name_clean, subtitle, body)
        return cid

    def upsert_person(
        self,
        *,
        source_id: str,
        ingestion_run_id: str,
        person_id: str | None = None,
        full_name: str | None = None,
        dni_masked: str | None = None,
        borme_persona_hash: str | None = None,
        is_deanonymized: int | None = None,
        deanonymized_method: str | None = None,
        homonym_risk: int = 0,
        updated_at: str | None = None,
    ) -> str:
        name_clean = full_name.strip() if full_name and full_name.strip() else None
        name_norm = normalize_person_name(name_clean) if name_clean else None
        bhash = borme_persona_hash.strip().lower() if borme_persona_hash and borme_persona_hash.strip() else None

        pid = person_id or make_person_id(name=name_clean, borme_hash=bhash)
        deanon = is_deanonymized if is_deanonymized is not None else (1 if name_clean else 0)
        method = deanonymized_method or ("native" if name_clean else "unresolved")
        now = updated_at or utc_now()

        self.con.execute(
            """
            INSERT INTO people (
                id, full_name, name_norm, dni_masked, borme_persona_hash,
                is_deanonymized, deanonymized_method, homonym_risk,
                source_id, ingestion_run_id, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                full_name = COALESCE(excluded.full_name, people.full_name),
                name_norm = COALESCE(excluded.name_norm, people.name_norm),
                dni_masked = COALESCE(excluded.dni_masked, people.dni_masked),
                borme_persona_hash = COALESCE(excluded.borme_persona_hash, people.borme_persona_hash),
                is_deanonymized = CASE WHEN excluded.is_deanonymized = 1 OR people.is_deanonymized = 1 THEN 1 ELSE 0 END,
                deanonymized_method = CASE
                    WHEN excluded.full_name IS NOT NULL AND (people.full_name IS NULL OR people.deanonymized_method = 'unresolved')
                    THEN excluded.deanonymized_method
                    ELSE COALESCE(people.deanonymized_method, excluded.deanonymized_method)
                END,
                homonym_risk = MAX(people.homonym_risk, excluded.homonym_risk),
                ingestion_run_id = excluded.ingestion_run_id,
                updated_at = excluded.updated_at
            """,
            (
                pid, name_clean, name_norm, dni_masked, bhash,
                deanon, method, homonym_risk,
                source_id, ingestion_run_id, now,
            ),
        )

        title = name_clean or (f"Persona BORME ({bhash})" if bhash else pid)
        subtitle = " · ".join(p for p in [dni_masked, bhash, method] if p)
        body = " ".join(p for p in [name_norm, bhash, dni_masked] if p)
        self.upsert_fts("person", pid, title, subtitle, body)
        return pid

    def upsert_alias(
        self,
        *,
        entity_kind: str,
        entity_id: str,
        alias_name: str,
        source_id: str,
        identifier_type: str | None = None,
        identifier_value: str | None = None,
        confidence: float = 1.0,
        alias_id: str | None = None,
    ) -> str:
        if entity_kind not in ("organism", "company", "person"):
            raise ValueError(f"Invalid alias entity_kind={entity_kind!r}")
        if not self.entity_exists(entity_kind, entity_id):
            raise ValueError(f"Target {entity_kind} {entity_id!r} does not exist for alias")

        alias_clean = alias_name.strip()
        alias_norm = (
            normalize_person_name(alias_clean)
            if entity_kind == "person"
            else normalize_company_name(alias_clean)
            if entity_kind == "company"
            else normalize_name(alias_clean)
        ) or normalize_name(alias_clean)

        aid = alias_id or f"alias:{entity_kind}:{sha1_12(f'{entity_id}|{alias_norm}|{identifier_type}|{identifier_value}')}"
        self.con.execute(
            """
            INSERT INTO entity_aliases (
                id, entity_kind, entity_id, alias_name, alias_norm,
                identifier_type, identifier_value, source_id, confidence
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                alias_name = excluded.alias_name,
                alias_norm = excluded.alias_norm,
                identifier_type = COALESCE(excluded.identifier_type, entity_aliases.identifier_type),
                identifier_value = COALESCE(excluded.identifier_value, entity_aliases.identifier_value),
                confidence = MAX(entity_aliases.confidence, excluded.confidence)
            """,
            (aid, entity_kind, entity_id, alias_clean, alias_norm, identifier_type, identifier_value, source_id, confidence),
        )
        return aid

    def upsert_contract(
        self,
        *,
        contract_id: str,
        external_id: str,
        source_scope: str,
        organism_id: str,
        title: str,
        source_id: str,
        ingestion_run_id: str,
        extracted_at: str | None = None,
        expediente: str | None = None,
        ccaa_code: str | None = None,
        territory_id: str | None = None,
        contract_type: str | None = None,
        procedure_type: str | None = None,
        status_code: str | None = None,
        cpv_code: str | None = None,
        nuts_code: str | None = None,
        estimated_value: float | None = None,
        budget_no_vat: float | None = None,
        budget_with_vat: float | None = None,
        award_amount: float | None = None,
        award_amount_with_vat: float | None = None,
        num_offers: int | None = None,
        is_minor_contract: int = 0,
        is_emergency: int = 0,
        published_at: str | None = None,
        awarded_at: str | None = None,
        updated_at: str | None = None,
        winner_company_id: str | None = None,
        winner_person_id: str | None = None,
        winner_name_raw: str | None = None,
        winner_nif_raw: str | None = None,
        source_url: str | None = None,
        raw_sha256: str | None = None,
    ) -> str:
        resolved_territory = self.resolve_territory_id(
            territory_id=territory_id,
            ccaa_code=ccaa_code,
            nuts_code=nuts_code,
        )
        cc_code = ccaa_code or nuts_to_ccaa(nuts_code)
        now = extracted_at or utc_now()

        self.con.execute(
            """
            INSERT INTO contracts (
                id, external_id, expediente, source_scope, ccaa_code, organism_id, territory_id,
                title, contract_type, procedure_type, status_code, cpv_code, nuts_code,
                estimated_value, budget_no_vat, budget_with_vat, award_amount, award_amount_with_vat,
                num_offers, is_minor_contract, is_emergency, published_at, awarded_at, updated_at,
                winner_company_id, winner_person_id, winner_name_raw, winner_nif_raw,
                source_url, source_id, ingestion_run_id, extracted_at, raw_sha256
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                expediente = COALESCE(excluded.expediente, contracts.expediente),
                ccaa_code = COALESCE(excluded.ccaa_code, contracts.ccaa_code),
                organism_id = excluded.organism_id,
                territory_id = COALESCE(excluded.territory_id, contracts.territory_id),
                title = excluded.title,
                contract_type = COALESCE(excluded.contract_type, contracts.contract_type),
                procedure_type = COALESCE(excluded.procedure_type, contracts.procedure_type),
                status_code = COALESCE(excluded.status_code, contracts.status_code),
                cpv_code = COALESCE(excluded.cpv_code, contracts.cpv_code),
                nuts_code = COALESCE(excluded.nuts_code, contracts.nuts_code),
                estimated_value = COALESCE(excluded.estimated_value, contracts.estimated_value),
                budget_no_vat = COALESCE(excluded.budget_no_vat, contracts.budget_no_vat),
                budget_with_vat = COALESCE(excluded.budget_with_vat, contracts.budget_with_vat),
                award_amount = COALESCE(excluded.award_amount, contracts.award_amount),
                award_amount_with_vat = COALESCE(excluded.award_amount_with_vat, contracts.award_amount_with_vat),
                num_offers = COALESCE(excluded.num_offers, contracts.num_offers),
                is_minor_contract = MAX(contracts.is_minor_contract, excluded.is_minor_contract),
                is_emergency = MAX(contracts.is_emergency, excluded.is_emergency),
                published_at = COALESCE(excluded.published_at, contracts.published_at),
                awarded_at = COALESCE(excluded.awarded_at, contracts.awarded_at),
                updated_at = COALESCE(excluded.updated_at, contracts.updated_at),
                winner_company_id = COALESCE(excluded.winner_company_id, contracts.winner_company_id),
                winner_person_id = COALESCE(excluded.winner_person_id, contracts.winner_person_id),
                winner_name_raw = COALESCE(excluded.winner_name_raw, contracts.winner_name_raw),
                winner_nif_raw = COALESCE(excluded.winner_nif_raw, contracts.winner_nif_raw),
                source_url = COALESCE(excluded.source_url, contracts.source_url),
                ingestion_run_id = excluded.ingestion_run_id,
                extracted_at = excluded.extracted_at,
                raw_sha256 = COALESCE(excluded.raw_sha256, contracts.raw_sha256)
            """,
            (
                contract_id, external_id, expediente, source_scope, cc_code, organism_id, resolved_territory,
                title, contract_type, procedure_type, status_code, cpv_code, nuts_code,
                estimated_value, budget_no_vat, budget_with_vat, award_amount, award_amount_with_vat,
                num_offers, is_minor_contract, is_emergency, published_at, awarded_at, updated_at,
                winner_company_id, winner_person_id, winner_name_raw, winner_nif_raw,
                source_url, source_id, ingestion_run_id, now, raw_sha256,
            ),
        )
        subtitle = " · ".join(p for p in [expediente or external_id, winner_name_raw, cpv_code] if p)
        body = " ".join(p for p in [title, expediente, winner_name_raw, winner_nif_raw, cpv_code] if p)
        self.upsert_fts("contract", contract_id, title, subtitle, body)
        return contract_id

    def upsert_tender_document(
        self,
        *,
        contract_id: str,
        doc_type: str,
        title: str,
        source_id: str,
        ingestion_run_id: str,
        doc_id: str | None = None,
        document_url: str | None = None,
        document_hash: str | None = None,
        mime_type: str | None = None,
        published_at: str | None = None,
        extracted_text_summary: str | None = None,
        clauses_json: str | None = None,
        extracted_at: str | None = None,
    ) -> str:
        did = doc_id or f"doc:{contract_id}:{doc_type}:{sha1_8(document_url or title)}"
        now = extracted_at or utc_now()
        self.con.execute(
            """
            INSERT INTO tender_documents (
                id, contract_id, doc_type, title, document_url, document_hash, mime_type,
                published_at, extracted_text_summary, clauses_json,
                source_id, ingestion_run_id, extracted_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                title = excluded.title,
                document_url = COALESCE(excluded.document_url, tender_documents.document_url),
                document_hash = COALESCE(excluded.document_hash, tender_documents.document_hash),
                mime_type = COALESCE(excluded.mime_type, tender_documents.mime_type),
                published_at = COALESCE(excluded.published_at, tender_documents.published_at),
                extracted_text_summary = COALESCE(excluded.extracted_text_summary, tender_documents.extracted_text_summary),
                clauses_json = COALESCE(excluded.clauses_json, tender_documents.clauses_json),
                ingestion_run_id = excluded.ingestion_run_id,
                extracted_at = excluded.extracted_at
            """,
            (
                did, contract_id, doc_type, title, document_url, document_hash, mime_type,
                published_at, extracted_text_summary, clauses_json,
                source_id, ingestion_run_id, now,
            ),
        )
        return did

    def upsert_subsidy(
        self,
        *,
        subsidy_id: str,
        source_scope: str,
        organism_id: str,
        title: str,
        source_id: str,
        ingestion_run_id: str,
        bdns_convocatoria_id: str | None = None,
        cod_concesion: str | None = None,
        ccaa_code: str | None = None,
        territory_id: str | None = None,
        beneficiary_company_id: str | None = None,
        beneficiary_person_id: str | None = None,
        beneficiary_name_raw: str | None = None,
        beneficiary_nif_raw: str | None = None,
        is_masked_beneficiary: int | None = None,
        instrument: str | None = None,
        amount: float | None = None,
        equivalent_aid: float | None = None,
        granted_at: str | None = None,
        registered_at: str | None = None,
        regulatory_url: str | None = None,
        source_url: str | None = None,
        extracted_at: str | None = None,
    ) -> str:
        resolved_territory = self.resolve_territory_id(
            territory_id=territory_id,
            ccaa_code=ccaa_code,
        )
        masked = (
            is_masked_beneficiary
            if is_masked_beneficiary is not None
            else (1 if is_masked_nif(beneficiary_nif_raw) else 0)
        )
        now = extracted_at or utc_now()
        self.con.execute(
            """
            INSERT INTO subsidies (
                id, bdns_convocatoria_id, cod_concesion, source_scope, ccaa_code, organism_id,
                territory_id, beneficiary_company_id, beneficiary_person_id, beneficiary_name_raw,
                beneficiary_nif_raw, is_masked_beneficiary, title, instrument, amount, equivalent_aid,
                granted_at, registered_at, regulatory_url, source_url, source_id, ingestion_run_id, extracted_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                bdns_convocatoria_id = COALESCE(excluded.bdns_convocatoria_id, subsidies.bdns_convocatoria_id),
                cod_concesion = COALESCE(excluded.cod_concesion, subsidies.cod_concesion),
                ccaa_code = COALESCE(excluded.ccaa_code, subsidies.ccaa_code),
                organism_id = excluded.organism_id,
                territory_id = COALESCE(excluded.territory_id, subsidies.territory_id),
                beneficiary_company_id = COALESCE(excluded.beneficiary_company_id, subsidies.beneficiary_company_id),
                beneficiary_person_id = COALESCE(excluded.beneficiary_person_id, subsidies.beneficiary_person_id),
                beneficiary_name_raw = COALESCE(excluded.beneficiary_name_raw, subsidies.beneficiary_name_raw),
                beneficiary_nif_raw = COALESCE(excluded.beneficiary_nif_raw, subsidies.beneficiary_nif_raw),
                is_masked_beneficiary = excluded.is_masked_beneficiary,
                title = excluded.title,
                instrument = COALESCE(excluded.instrument, subsidies.instrument),
                amount = COALESCE(excluded.amount, subsidies.amount),
                equivalent_aid = COALESCE(excluded.equivalent_aid, subsidies.equivalent_aid),
                granted_at = COALESCE(excluded.granted_at, subsidies.granted_at),
                registered_at = COALESCE(excluded.registered_at, subsidies.registered_at),
                regulatory_url = COALESCE(excluded.regulatory_url, subsidies.regulatory_url),
                source_url = COALESCE(excluded.source_url, subsidies.source_url),
                ingestion_run_id = excluded.ingestion_run_id,
                extracted_at = excluded.extracted_at
            """,
            (
                subsidy_id, bdns_convocatoria_id, cod_concesion, source_scope, ccaa_code, organism_id,
                resolved_territory, beneficiary_company_id, beneficiary_person_id, beneficiary_name_raw,
                beneficiary_nif_raw, masked, title, instrument, amount, equivalent_aid,
                granted_at, registered_at, regulatory_url, source_url, source_id, ingestion_run_id, now,
            ),
        )
        subtitle = " · ".join(p for p in [bdns_convocatoria_id, beneficiary_name_raw, granted_at] if p)
        body = " ".join(p for p in [title, beneficiary_name_raw, beneficiary_nif_raw, instrument] if p)
        self.upsert_fts("subsidy", subsidy_id, title, subtitle, body)
        return subsidy_id

    def upsert_boe_event(
        self,
        *,
        event_id: str,
        gazette: str,
        published_at: str,
        title: str,
        event_type: str,
        source_url: str,
        source_id: str,
        ingestion_run_id: str,
        section: str | None = None,
        boe_id: str | None = None,
        department_name: str | None = None,
        organism_id: str | None = None,
        territory_id: str | None = None,
        summary_text: str | None = None,
        extracted_at: str | None = None,
    ) -> str:
        now = extracted_at or utc_now()
        self.con.execute(
            """
            INSERT INTO boe_events (
                id, gazette, section, published_at, boe_id, title, department_name,
                organism_id, territory_id, event_type, summary_text, source_url,
                source_id, ingestion_run_id, extracted_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                section = COALESCE(excluded.section, boe_events.section),
                boe_id = COALESCE(excluded.boe_id, boe_events.boe_id),
                title = excluded.title,
                department_name = COALESCE(excluded.department_name, boe_events.department_name),
                organism_id = COALESCE(excluded.organism_id, boe_events.organism_id),
                territory_id = COALESCE(excluded.territory_id, boe_events.territory_id),
                event_type = excluded.event_type,
                summary_text = COALESCE(excluded.summary_text, boe_events.summary_text),
                source_url = excluded.source_url,
                ingestion_run_id = excluded.ingestion_run_id,
                extracted_at = excluded.extracted_at
            """,
            (
                event_id, gazette, section, published_at, boe_id, title, department_name,
                organism_id, territory_id, event_type, summary_text, source_url,
                source_id, ingestion_run_id, now,
            ),
        )
        subtitle = " · ".join(p for p in [gazette, published_at, department_name] if p)
        body = " ".join(p for p in [title, department_name, summary_text, boe_id] if p)
        self.upsert_fts("boe_event", event_id, title, subtitle, body)
        return event_id

    def upsert_company_role(
        self,
        *,
        company_id: str,
        person_id: str,
        role: str,
        action_type: str,
        source_id: str,
        ingestion_run_id: str,
        role_id: str | None = None,
        borme_date: str | None = None,
        boe_event_id: str | None = None,
        is_active_inferred: int = 1,
    ) -> str:
        rid = role_id or f"role:{sha1_12(f'{company_id}|{person_id}|{role}|{action_type}|{borme_date}')}"
        self.con.execute(
            """
            INSERT INTO company_roles (
                id, company_id, person_id, role, action_type, borme_date,
                boe_event_id, is_active_inferred, source_id, ingestion_run_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                borme_date = COALESCE(excluded.borme_date, company_roles.borme_date),
                boe_event_id = COALESCE(excluded.boe_event_id, company_roles.boe_event_id),
                is_active_inferred = excluded.is_active_inferred,
                ingestion_run_id = excluded.ingestion_run_id
            """,
            (
                rid, company_id, person_id, role, action_type, borme_date,
                boe_event_id, is_active_inferred, source_id, ingestion_run_id,
            ),
        )
        return rid

    def upsert_electoral_candidacy(
        self,
        *,
        election_type: str,
        election_date: str,
        year: int,
        party_name: str,
        person_id: str,
        candidate_name_raw: str,
        source_id: str,
        ingestion_run_id: str,
        candidacy_id: str | None = None,
        territory_id: str | None = None,
        constituency_name: str | None = None,
        party_code: str | None = None,
        position_order: int | None = None,
        is_substitute: int = 0,
        elected: int | None = None,
        boe_event_id: str | None = None,
        source_url: str | None = None,
    ) -> str:
        cid = candidacy_id or f"cand:{sha1_12(f'{election_type}|{election_date}|{territory_id}|{party_name}|{person_id}|{position_order}')}"
        self.con.execute(
            """
            INSERT INTO electoral_candidacies (
                id, election_type, election_date, year, territory_id, constituency_name,
                party_code, party_name, person_id, candidate_name_raw, position_order,
                is_substitute, elected, boe_event_id, source_url, source_id, ingestion_run_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                territory_id = COALESCE(excluded.territory_id, electoral_candidacies.territory_id),
                constituency_name = COALESCE(excluded.constituency_name, electoral_candidacies.constituency_name),
                party_code = COALESCE(excluded.party_code, electoral_candidacies.party_code),
                elected = COALESCE(excluded.elected, electoral_candidacies.elected),
                boe_event_id = COALESCE(excluded.boe_event_id, electoral_candidacies.boe_event_id),
                source_url = COALESCE(excluded.source_url, electoral_candidacies.source_url),
                ingestion_run_id = excluded.ingestion_run_id
            """,
            (
                cid, election_type, election_date, year, territory_id, constituency_name,
                party_code, party_name, person_id, candidate_name_raw, position_order,
                is_substitute, elected, boe_event_id, source_url, source_id, ingestion_run_id,
            ),
        )
        subtitle = f"{party_name} · {election_type} {year}"
        body = " ".join(p for p in [candidate_name_raw, party_name, constituency_name, election_type] if p)
        self.upsert_fts("electoral_candidacy", cid, candidate_name_raw, subtitle, body)
        return cid

    def upsert_public_official(
        self,
        *,
        person_id: str,
        full_name_raw: str,
        role_title: str,
        role_category: str,
        source_id: str,
        ingestion_run_id: str,
        official_id: str | None = None,
        organism_id: str | None = None,
        territory_id: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        is_active: int = 1,
        annual_remuneration: float | None = None,
        post_cessation_activity: str | None = None,
        boe_event_id: str | None = None,
        source_url: str | None = None,
    ) -> str:
        oid = official_id or f"off:{sha1_12(f'{person_id}|{role_title}|{organism_id}|{start_date}')}"
        self.con.execute(
            """
            INSERT INTO public_officials (
                id, person_id, full_name_raw, role_title, role_category,
                organism_id, territory_id, start_date, end_date, is_active,
                annual_remuneration, post_cessation_activity, boe_event_id,
                source_url, source_id, ingestion_run_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                organism_id = COALESCE(excluded.organism_id, public_officials.organism_id),
                territory_id = COALESCE(excluded.territory_id, public_officials.territory_id),
                end_date = COALESCE(excluded.end_date, public_officials.end_date),
                is_active = excluded.is_active,
                annual_remuneration = COALESCE(excluded.annual_remuneration, public_officials.annual_remuneration),
                post_cessation_activity = COALESCE(excluded.post_cessation_activity, public_officials.post_cessation_activity),
                boe_event_id = COALESCE(excluded.boe_event_id, public_officials.boe_event_id),
                source_url = COALESCE(excluded.source_url, public_officials.source_url),
                ingestion_run_id = excluded.ingestion_run_id
            """,
            (
                oid, person_id, full_name_raw, role_title, role_category,
                organism_id, territory_id, start_date, end_date, is_active,
                annual_remuneration, post_cessation_activity, boe_event_id,
                source_url, source_id, ingestion_run_id,
            ),
        )
        subtitle = f"{role_title} ({role_category})"
        body = " ".join(p for p in [full_name_raw, role_title, post_cessation_activity] if p)
        self.upsert_fts("public_official", oid, full_name_raw, subtitle, body)
        return oid

    def upsert_entity_link(
        self,
        *,
        src_type: str,
        src_id: str,
        dst_type: str,
        dst_id: str,
        link_kind: str,
        relation_code: str,
        confidence: float,
        path: list[dict[str, Any]] | str,
        evidence: dict[str, Any] | list[Any] | str,
        created_by: str,
        hop_count: int = 1,
        link_id: str | None = None,
        created_at: str | None = None,
    ) -> str:
        if not self.entity_exists(src_type, src_id):
            raise ValueError(f"Link source {src_type}:{src_id} does not exist")
        if not self.entity_exists(dst_type, dst_id):
            raise ValueError(f"Link destination {dst_type}:{dst_id} does not exist")
        if link_kind not in ("direct", "inferred_weak"):
            raise ValueError(f"Invalid link_kind={link_kind!r}")
        if not (0.0 < confidence <= 1.0):
            raise ValueError(f"Invalid confidence={confidence!r}; must be in (0, 1]")

        lid = link_id or f"link:{sha1_12(f'{src_type}|{src_id}|{dst_type}|{dst_id}|{link_kind}|{relation_code}')}"
        path_json = path if isinstance(path, str) else json.dumps(path, ensure_ascii=False)
        ev_json = evidence if isinstance(evidence, str) else json.dumps(evidence, ensure_ascii=False)
        now = created_at or utc_now()

        self.con.execute(
            """
            INSERT INTO entity_links (
                id, src_type, src_id, dst_type, dst_id, link_kind,
                relation_code, confidence, hop_count, path_json, evidence_json,
                created_by, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                confidence = MAX(entity_links.confidence, excluded.confidence),
                hop_count = MIN(entity_links.hop_count, excluded.hop_count),
                path_json = excluded.path_json,
                evidence_json = excluded.evidence_json,
                created_by = excluded.created_by
            """,
            (
                lid, src_type, src_id, dst_type, dst_id, link_kind,
                relation_code, confidence, hop_count, path_json, ev_json,
                created_by, now,
            ),
        )
        return lid

    # ------------------------------------------------------------------
    # Canonical Entity Merge Helpers (De-anonymization & NIF enrichment)
    # ------------------------------------------------------------------

    def merge_person(
        self,
        old_hash_id: str,
        canonical_norm_id: str,
        *,
        full_name: str | None = None,
        deanonymized_method: str = "boe_pdf_xml_match",
    ) -> str:
        """
        Atomically merge `old_hash_id` (e.g. `pers:hash:...`) into `canonical_norm_id`
        (`pers:norm:...`), re-pointing all referencing FKs and polymorphic references
        without leaving orphan FKs or stale FTS entries.
        """
        if old_hash_id == canonical_norm_id:
            if full_name:
                nm = normalize_person_name(full_name)
                with self._tx():
                    self.con.execute(
                        """
                        UPDATE people
                        SET full_name = ?, name_norm = ?, is_deanonymized = 1,
                            deanonymized_method = ?, updated_at = ?
                        WHERE id = ?
                        """,
                        (full_name.strip(), nm, deanonymized_method, utc_now(), canonical_norm_id),
                    )
                    self.upsert_fts("person", canonical_norm_id, full_name.strip(), deanonymized_method, nm)
            return canonical_norm_id

        old_row = self.con.execute("SELECT * FROM people WHERE id = ?", (old_hash_id,)).fetchone()
        canon_row = self.con.execute("SELECT * FROM people WHERE id = ?", (canonical_norm_id,)).fetchone()
        if old_row is None:
            if canon_row is not None:
                return canonical_norm_id
            raise ValueError(f"Cannot merge missing person {old_hash_id!r}")

        old_dict = dict(old_row)
        resolved_name = (full_name.strip() if full_name and full_name.strip() else None) or old_dict.get("full_name")
        resolved_norm = normalize_person_name(resolved_name) if resolved_name else old_dict.get("name_norm")
        now = utc_now()

        with self._tx():
            if canon_row is None:
                self.con.execute(
                    """
                    INSERT INTO people (
                        id, full_name, name_norm, dni_masked, borme_persona_hash,
                        is_deanonymized, deanonymized_method, homonym_risk,
                        source_id, ingestion_run_id, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        canonical_norm_id,
                        resolved_name,
                        resolved_norm,
                        old_dict.get("dni_masked"),
                        old_dict.get("borme_persona_hash"),
                        1 if resolved_name else old_dict.get("is_deanonymized", 0),
                        deanonymized_method if resolved_name else old_dict.get("deanonymized_method"),
                        old_dict.get("homonym_risk", 0),
                        old_dict["source_id"],
                        old_dict["ingestion_run_id"],
                        now,
                    ),
                )
            else:
                canon_dict = dict(canon_row)
                final_name = canon_dict.get("full_name") or resolved_name
                final_norm = canon_dict.get("name_norm") or resolved_norm
                self.con.execute(
                    """
                    UPDATE people
                    SET full_name = ?,
                        name_norm = ?,
                        dni_masked = COALESCE(dni_masked, ?),
                        borme_persona_hash = COALESCE(borme_persona_hash, ?),
                        is_deanonymized = CASE WHEN ? IS NOT NULL THEN 1 ELSE is_deanonymized END,
                        deanonymized_method = CASE
                            WHEN borme_persona_hash IS NULL AND ? IS NOT NULL THEN ?
                            ELSE COALESCE(deanonymized_method, ?)
                        END,
                        homonym_risk = MAX(homonym_risk, ?),
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        final_name,
                        final_norm,
                        old_dict.get("dni_masked"),
                        old_dict.get("borme_persona_hash"),
                        final_name,
                        old_dict.get("borme_persona_hash"),
                        deanonymized_method,
                        deanonymized_method,
                        old_dict.get("homonym_risk", 0),
                        now,
                        canonical_norm_id,
                    ),
                )

            # Re-point all FK references
            self.con.execute("UPDATE company_roles SET person_id = ? WHERE person_id = ?", (canonical_norm_id, old_hash_id))
            self.con.execute("UPDATE contracts SET winner_person_id = ? WHERE winner_person_id = ?", (canonical_norm_id, old_hash_id))
            self.con.execute("UPDATE subsidies SET beneficiary_person_id = ? WHERE beneficiary_person_id = ?", (canonical_norm_id, old_hash_id))
            self.con.execute("UPDATE electoral_candidacies SET person_id = ? WHERE person_id = ?", (canonical_norm_id, old_hash_id))
            self.con.execute("UPDATE public_officials SET person_id = ? WHERE person_id = ?", (canonical_norm_id, old_hash_id))
            self.con.execute("UPDATE entity_links SET src_id = ? WHERE src_type = 'person' AND src_id = ?", (canonical_norm_id, old_hash_id))
            self.con.execute("UPDATE entity_links SET dst_id = ? WHERE dst_type = 'person' AND dst_id = ?", (canonical_norm_id, old_hash_id))
            self.con.execute("UPDATE entity_aliases SET entity_id = ? WHERE entity_kind = 'person' AND entity_id = ?", (canonical_norm_id, old_hash_id))
            self.con.execute("UPDATE alert_evidence_records SET record_id = ? WHERE record_table = 'people' AND record_id = ?", (canonical_norm_id, old_hash_id))
            self.con.execute("UPDATE alert_evidence_records SET entity_id = ? WHERE entity_type = 'person' AND entity_id = ?", (canonical_norm_id, old_hash_id))

            # Record superseded ID / hash as alias
            alias_label = old_dict.get("full_name") or old_dict.get("borme_persona_hash") or old_hash_id
            self.upsert_alias(
                entity_kind="person",
                entity_id=canonical_norm_id,
                alias_name=alias_label,
                source_id=old_dict["source_id"],
                identifier_type="merged_person_id",
                identifier_value=old_hash_id,
            )

            self.delete_fts("person", old_hash_id)
            self.con.execute("DELETE FROM people WHERE id = ?", (old_hash_id,))

            updated = dict(self.con.execute("SELECT * FROM people WHERE id = ?", (canonical_norm_id,)).fetchone())
            title = updated.get("full_name") or canonical_norm_id
            subtitle = " · ".join(p for p in [updated.get("borme_persona_hash"), updated.get("deanonymized_method")] if p)
            body = " ".join(p for p in [updated.get("name_norm"), updated.get("borme_persona_hash")] if p)
            self.upsert_fts("person", canonical_norm_id, title, subtitle, body)

        return canonical_norm_id

    def merge_company(
        self,
        old_borme_id: str,
        canonical_nif_id: str,
        *,
        nif: str | None = None,
        name: str | None = None,
    ) -> str:
        """
        Atomically merge `old_borme_id` (e.g. `comp:borme:...` or `comp:norm:...`)
        into `canonical_nif_id` (`comp:nif:...`), re-pointing all FKs and removing
        the superseded stub row without violating UNIQUE(nif) or FKs.
        """
        if old_borme_id == canonical_nif_id:
            return canonical_nif_id

        old_row = self.con.execute("SELECT * FROM companies WHERE id = ?", (old_borme_id,)).fetchone()
        canon_row = self.con.execute("SELECT * FROM companies WHERE id = ?", (canonical_nif_id,)).fetchone()
        if old_row is None:
            if canon_row is not None:
                return canonical_nif_id
            raise ValueError(f"Cannot merge missing company {old_borme_id!r}")

        old_dict = dict(old_row)
        nif_norm = normalize_nif(nif) or old_dict.get("nif")
        if nif_norm is None and canonical_nif_id.startswith("comp:nif:"):
            nif_norm = normalize_nif(canonical_nif_id.split("comp:nif:", 1)[1])

        resolved_name = (name.strip() if name and name.strip() else None) or old_dict["name"]
        resolved_norm = normalize_company_name(resolved_name) or old_dict["name_norm"]
        now = utc_now()

        with self._tx():
            # Clear UNIQUE(nif) on old_row before updating/creating canonical row
            if old_dict.get("nif") is not None:
                self.con.execute("UPDATE companies SET nif = NULL WHERE id = ?", (old_borme_id,))

            if canon_row is None:
                self.con.execute(
                    """
                    INSERT INTO companies (
                        id, nif, name, name_norm, borme_hoja_registral, province_code,
                        territory_id, domicilio, domicilio_norm, constitution_date,
                        capital_euros, status, is_sme, source_id, ingestion_run_id, raw_ref, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        canonical_nif_id,
                        nif_norm,
                        resolved_name,
                        resolved_norm,
                        old_dict.get("borme_hoja_registral"),
                        old_dict.get("province_code"),
                        old_dict.get("territory_id"),
                        old_dict.get("domicilio"),
                        old_dict.get("domicilio_norm"),
                        old_dict.get("constitution_date"),
                        old_dict.get("capital_euros"),
                        old_dict.get("status", "unknown"),
                        old_dict.get("is_sme"),
                        old_dict["source_id"],
                        old_dict["ingestion_run_id"],
                        old_dict.get("raw_ref"),
                        now,
                    ),
                )
            else:
                self.con.execute(
                    """
                    UPDATE companies
                    SET nif = COALESCE(nif, ?),
                        borme_hoja_registral = COALESCE(borme_hoja_registral, ?),
                        province_code = COALESCE(province_code, ?),
                        territory_id = COALESCE(territory_id, ?),
                        domicilio = COALESCE(domicilio, ?),
                        domicilio_norm = COALESCE(domicilio_norm, ?),
                        constitution_date = COALESCE(constitution_date, ?),
                        capital_euros = COALESCE(capital_euros, ?),
                        status = CASE WHEN status = 'unknown' THEN ? ELSE status END,
                        is_sme = COALESCE(is_sme, ?),
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        nif_norm,
                        old_dict.get("borme_hoja_registral"),
                        old_dict.get("province_code"),
                        old_dict.get("territory_id"),
                        old_dict.get("domicilio"),
                        old_dict.get("domicilio_norm"),
                        old_dict.get("constitution_date"),
                        old_dict.get("capital_euros"),
                        old_dict.get("status", "unknown"),
                        old_dict.get("is_sme"),
                        now,
                        canonical_nif_id,
                    ),
                )

            # Re-point all FK references
            self.con.execute("UPDATE contracts SET winner_company_id = ? WHERE winner_company_id = ?", (canonical_nif_id, old_borme_id))
            self.con.execute("UPDATE subsidies SET beneficiary_company_id = ? WHERE beneficiary_company_id = ?", (canonical_nif_id, old_borme_id))
            self.con.execute("UPDATE company_roles SET company_id = ? WHERE company_id = ?", (canonical_nif_id, old_borme_id))
            self.con.execute("UPDATE entity_links SET src_id = ? WHERE src_type = 'company' AND src_id = ?", (canonical_nif_id, old_borme_id))
            self.con.execute("UPDATE entity_links SET dst_id = ? WHERE dst_type = 'company' AND dst_id = ?", (canonical_nif_id, old_borme_id))
            self.con.execute("UPDATE entity_aliases SET entity_id = ? WHERE entity_kind = 'company' AND entity_id = ?", (canonical_nif_id, old_borme_id))
            self.con.execute("UPDATE alert_evidence_records SET record_id = ? WHERE record_table = 'companies' AND record_id = ?", (canonical_nif_id, old_borme_id))
            self.con.execute("UPDATE alert_evidence_records SET entity_id = ? WHERE entity_type = 'company' AND entity_id = ?", (canonical_nif_id, old_borme_id))

            self.upsert_alias(
                entity_kind="company",
                entity_id=canonical_nif_id,
                alias_name=old_dict["name"],
                source_id=old_dict["source_id"],
                identifier_type="merged_company_id",
                identifier_value=old_borme_id,
            )

            self.delete_fts("company", old_borme_id)
            self.con.execute("DELETE FROM companies WHERE id = ?", (old_borme_id,))

            updated = dict(self.con.execute("SELECT * FROM companies WHERE id = ?", (canonical_nif_id,)).fetchone())
            subtitle = " · ".join(p for p in [updated.get("nif"), updated.get("borme_hoja_registral"), updated.get("province_code")] if p)
            body = " ".join(p for p in [updated.get("name_norm"), updated.get("nif"), updated.get("domicilio_norm")] if p)
            self.upsert_fts("company", canonical_nif_id, updated["name"], subtitle, body)

        return canonical_nif_id
