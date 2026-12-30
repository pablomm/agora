"""Export normalized `investigation.sqlite` tables to Parquet snapshots with `.meta.json`."""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq

from common.db_loader import InvestigationLoader
from common.paths import output_dir

log = logging.getLogger(__name__)


def _default_investigation_output_dir() -> Path:
    env_dir = os.environ.get("AGORA_DATA_DIR")
    if env_dir:
        out = Path(env_dir) / "processed" / "investigation"
        out.mkdir(parents=True, exist_ok=True)
        return out
    return output_dir("investigation")

EXPORT_SPECS: dict[str, dict[str, Any]] = {
    "public_organisms": {
        "sql": """
            SELECT id, dir3_code, nif, name, name_norm, admin_level, organism_type,
                   parent_dir3, parent_id, territory_id, ccaa_code, province_code,
                   municipality_code, source_id, updated_at
            FROM public_organisms
            ORDER BY id
        """,
        "schema": pa.schema([
            ("id", pa.string()), ("dir3_code", pa.string()), ("nif", pa.string()),
            ("name", pa.string()), ("name_norm", pa.string()), ("admin_level", pa.string()),
            ("organism_type", pa.string()), ("parent_dir3", pa.string()), ("parent_id", pa.string()),
            ("territory_id", pa.string()), ("ccaa_code", pa.string()), ("province_code", pa.string()),
            ("municipality_code", pa.string()), ("source_id", pa.string()), ("updated_at", pa.string()),
        ]),
    },
    "companies": {
        "sql": """
            SELECT id, nif, name, name_norm, borme_hoja_registral, province_code,
                   territory_id, domicilio, domicilio_norm, constitution_date,
                   capital_euros, status, is_sme, source_id, updated_at
            FROM companies
            ORDER BY id
        """,
        "schema": pa.schema([
            ("id", pa.string()), ("nif", pa.string()), ("name", pa.string()),
            ("name_norm", pa.string()), ("borme_hoja_registral", pa.string()), ("province_code", pa.string()),
            ("territory_id", pa.string()), ("domicilio", pa.string()), ("domicilio_norm", pa.string()),
            ("constitution_date", pa.string()), ("capital_euros", pa.float64()), ("status", pa.string()),
            ("is_sme", pa.int64()), ("source_id", pa.string()), ("updated_at", pa.string()),
        ]),
    },
    "contracts": {
        "sql": """
            SELECT id, external_id, expediente, source_scope, ccaa_code, organism_id,
                   territory_id, title, contract_type, procedure_type, status_code,
                   cpv_code, nuts_code, estimated_value, budget_no_vat, budget_with_vat,
                   award_amount, award_amount_with_vat, num_offers, is_minor_contract,
                   is_emergency, published_at, awarded_at, updated_at,
                   winner_company_id, winner_person_id, winner_name_raw, winner_nif_raw,
                   source_url, source_id, extracted_at
            FROM contracts
            ORDER BY id
        """,
        "schema": pa.schema([
            ("id", pa.string()), ("external_id", pa.string()), ("expediente", pa.string()),
            ("source_scope", pa.string()), ("ccaa_code", pa.string()), ("organism_id", pa.string()),
            ("territory_id", pa.string()), ("title", pa.string()), ("contract_type", pa.string()),
            ("procedure_type", pa.string()), ("status_code", pa.string()), ("cpv_code", pa.string()),
            ("nuts_code", pa.string()), ("estimated_value", pa.float64()), ("budget_no_vat", pa.float64()),
            ("budget_with_vat", pa.float64()), ("award_amount", pa.float64()), ("award_amount_with_vat", pa.float64()),
            ("num_offers", pa.int64()), ("is_minor_contract", pa.int64()), ("is_emergency", pa.int64()),
            ("published_at", pa.string()), ("awarded_at", pa.string()), ("updated_at", pa.string()),
            ("winner_company_id", pa.string()), ("winner_person_id", pa.string()),
            ("winner_name_raw", pa.string()), ("winner_nif_raw", pa.string()),
            ("source_url", pa.string()), ("source_id", pa.string()), ("extracted_at", pa.string()),
        ]),
    },
    "subsidies": {
        "sql": """
            SELECT id, bdns_convocatoria_id, cod_concesion, source_scope, ccaa_code,
                   organism_id, territory_id, beneficiary_company_id, beneficiary_person_id,
                   beneficiary_name_raw, beneficiary_nif_raw, is_masked_beneficiary,
                   title, instrument, amount, equivalent_aid, granted_at, registered_at,
                   regulatory_url, source_url, source_id, extracted_at
            FROM subsidies
            ORDER BY id
        """,
        "schema": pa.schema([
            ("id", pa.string()), ("bdns_convocatoria_id", pa.string()), ("cod_concesion", pa.string()),
            ("source_scope", pa.string()), ("ccaa_code", pa.string()), ("organism_id", pa.string()),
            ("territory_id", pa.string()), ("beneficiary_company_id", pa.string()),
            ("beneficiary_person_id", pa.string()), ("beneficiary_name_raw", pa.string()),
            ("beneficiary_nif_raw", pa.string()), ("is_masked_beneficiary", pa.int64()),
            ("title", pa.string()), ("instrument", pa.string()), ("amount", pa.float64()),
            ("equivalent_aid", pa.float64()), ("granted_at", pa.string()), ("registered_at", pa.string()),
            ("regulatory_url", pa.string()), ("source_url", pa.string()),
            ("source_id", pa.string()), ("extracted_at", pa.string()),
        ]),
    },
    "boe_events": {
        "sql": """
            SELECT id, gazette, section, published_at, boe_id, title, department_name,
                   organism_id, territory_id, event_type, summary_text, source_url,
                   source_id, extracted_at
            FROM boe_events
            ORDER BY id
        """,
        "schema": pa.schema([
            ("id", pa.string()), ("gazette", pa.string()), ("section", pa.string()),
            ("published_at", pa.string()), ("boe_id", pa.string()), ("title", pa.string()),
            ("department_name", pa.string()), ("organism_id", pa.string()), ("territory_id", pa.string()),
            ("event_type", pa.string()), ("summary_text", pa.string()), ("source_url", pa.string()),
            ("source_id", pa.string()), ("extracted_at", pa.string()),
        ]),
    },
    "electoral_candidacies": {
        "sql": """
            SELECT id, election_type, election_date, year, territory_id, constituency_name,
                   party_code, party_name, person_id, candidate_name_raw, position_order,
                   is_substitute, elected, boe_event_id, source_url, source_id
            FROM electoral_candidacies
            ORDER BY id
        """,
        "schema": pa.schema([
            ("id", pa.string()), ("election_type", pa.string()), ("election_date", pa.string()),
            ("year", pa.int64()), ("territory_id", pa.string()), ("constituency_name", pa.string()),
            ("party_code", pa.string()), ("party_name", pa.string()), ("person_id", pa.string()),
            ("candidate_name_raw", pa.string()), ("position_order", pa.int64()),
            ("is_substitute", pa.int64()), ("elected", pa.int64()), ("boe_event_id", pa.string()),
            ("source_url", pa.string()), ("source_id", pa.string()),
        ]),
    },
    "public_officials": {
        "sql": """
            SELECT id, person_id, full_name_raw, role_title, role_category,
                   organism_id, territory_id, start_date, end_date, is_active,
                   annual_remuneration, post_cessation_activity, boe_event_id,
                   source_url, source_id
            FROM public_officials
            ORDER BY id
        """,
        "schema": pa.schema([
            ("id", pa.string()), ("person_id", pa.string()), ("full_name_raw", pa.string()),
            ("role_title", pa.string()), ("role_category", pa.string()), ("organism_id", pa.string()),
            ("territory_id", pa.string()), ("start_date", pa.string()), ("end_date", pa.string()),
            ("is_active", pa.int64()), ("annual_remuneration", pa.float64()),
            ("post_cessation_activity", pa.string()), ("boe_event_id", pa.string()),
            ("source_url", pa.string()), ("source_id", pa.string()),
        ]),
    },
    "entity_links": {
        "sql": """
            SELECT id, src_type, src_id, dst_type, dst_id, link_kind, relation_code,
                   confidence, hop_count, path_json, evidence_json, created_by, created_at
            FROM entity_links
            ORDER BY id
        """,
        "schema": pa.schema([
            ("id", pa.string()), ("src_type", pa.string()), ("src_id", pa.string()),
            ("dst_type", pa.string()), ("dst_id", pa.string()), ("link_kind", pa.string()),
            ("relation_code", pa.string()), ("confidence", pa.float64()), ("hop_count", pa.int64()),
            ("path_json", pa.string()), ("evidence_json", pa.string()), ("created_by", pa.string()),
            ("created_at", pa.string()),
        ]),
    },
}


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def export_investigation_parquet(
    *,
    db_path: Path | str | None = None,
    dest_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Export all normalized investigation tables to Parquet + `.meta.json` under `processed/investigation/`."""
    out = Path(dest_dir) if dest_dir is not None else _default_investigation_output_dir()
    out.mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    results: dict[str, Any] = {"output_dir": str(out), "tables": {}}

    with InvestigationLoader(db_path=db_path) as loader:
        db_file = loader.db_path
        db_sha = _file_sha256(db_file)
        db_size = db_file.stat().st_size

        for name, spec in EXPORT_SPECS.items():
            rows = [dict(r) for r in loader.con.execute(spec["sql"]).fetchall()]
            table = pa.Table.from_pylist(rows, schema=spec["schema"])
            parquet_path = out / f"{name}.parquet"
            partial = out / f"{name}.parquet.part"
            pq.write_table(table, partial, compression="zstd")
            partial.replace(parquet_path)

            meta = {
                "dataset": f"investigation_{name}",
                "retrieved_at": now[:10],
                "generated_at": now,
                "source": {
                    "kind": "sqlite_snapshot",
                    "database": str(db_file),
                    "tables": [name],
                },
                "raw": {
                    "path": str(db_file),
                    "bytes": db_size,
                    "sha256": db_sha,
                },
                "rows": table.num_rows,
            }
            meta_path = out / f"{name}.meta.json"
            meta_path.write_text(json.dumps(meta, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            results["tables"][name] = {
                "rows": table.num_rows,
                "parquet_path": str(parquet_path),
                "meta_path": str(meta_path),
            }
            log.info("Exported %s (%d rows) -> %s", name, table.num_rows, parquet_path)

    return results


def main() -> None:
    parser = argparse.ArgumentParser(description="Export investigation.sqlite tables to Parquet snapshots.")
    parser.add_argument("--db", type=Path, default=None, help="Override investigation.sqlite path")
    parser.add_argument("--out", type=Path, default=None, help="Override output directory")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    res = export_investigation_parquet(db_path=args.db, dest_dir=args.out)
    print(json.dumps(res, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
