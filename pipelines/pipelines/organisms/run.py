"""CLI entrypoint for public organisms (DIR3 / FACe / municipal crosswalk) ingestion."""

from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path

from .dir3 import run_organisms


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Ingest DIR3 public organisms (municipalities crosswalk, FACe relations, optional CTT XLSX)."
    )
    parser.add_argument("--db", type=Path, default=None, help="Override target investigation.sqlite path")
    parser.add_argument("--from-local", type=Path, nargs="*", default=None, help="Local CTT DIR3 XLSX or CSV files")
    parser.add_argument("--skip-municipios", action="store_true", help="Skip BquantFinance municipios.csv")
    parser.add_argument("--skip-face", action="store_true", help="Skip FACe live relations.csv")
    parser.add_argument("--refresh", action="store_true", help="Re-download today's raw files")
    parser.add_argument("--limit", type=int, default=None, help="Max records per source (for smoke tests)")
    parser.add_argument("--no-parquet", action="store_true", help="Skip Parquet export")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    result = run_organisms(
        db_path=args.db,
        from_local=args.from_local,
        skip_municipios=args.skip_municipios,
        skip_face=args.skip_face,
        refresh=args.refresh,
        limit=args.limit,
        export_parquet=not args.no_parquet,
    )
    print(json.dumps(result, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
