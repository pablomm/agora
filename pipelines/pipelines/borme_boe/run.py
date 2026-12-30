"""
Orchestrator & CLI for BOE/BORME ingestion and BORME de-anonymization.

Usage:
    python -m pipelines.borme_boe.run --source all --days 3 --limit 50
    python -m pipelines.borme_boe.run --source parquet --from-parquet /path/to/borme_dir
"""

from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path
from typing import Any

from .boe_events import ingest_boe_events
from .borme import ingest_borme_live, ingest_borme_parquet
from .deanonymize import deanonymize_people


def ingest_borme_boe(
    db_path: Path | str | None = None,
    *,
    source: str = "all",
    days: int = 3,
    since: str | None = None,
    until: str | None = None,
    limit: int = 50,
    from_parquet: Path | str | None = None,
    deanonymize: bool = True,
    fetch_xml: bool = True,
    prefer_pdf: bool = False,
    refresh: bool = False,
) -> dict[str, Any]:
    """
    Run BOE/BORME ingestion and optional BORME de-anonymization.

    Args:
        db_path: Optional override for investigation.sqlite path.
        source: One of 'all', 'boe', 'borme', 'parquet', 'deanonymize'.
        days: Number of recent days to query when `since` is omitted.
        since: Inclusive start date (YYYY-MM-DD).
        until: Inclusive end date (YYYY-MM-DD).
        limit: Max items/entries per source.
        from_parquet: Path to `borme_empresas_pub.parquet` / `borme_cargos_pub.parquet` or directory.
        deanonymize: Whether to run `deanonymize_people` after ingestion.
    """
    src = source.lower().strip()
    if src not in ("all", "boe", "borme", "parquet", "deanonymize"):
        raise ValueError(f"Unsupported source={source!r}; expected all|boe|borme|parquet|deanonymize")

    result: dict[str, Any] = {"source": src, "runs": []}

    if src in ("all", "boe"):
        result["runs"].append(
            ingest_boe_events(
                db_path=db_path,
                days=days,
                since=since,
                until=until,
                limit=limit,
                fetch_xml=fetch_xml,
                refresh=refresh,
            )
        )

    if src in ("all", "borme"):
        result["runs"].append(
            ingest_borme_live(
                db_path=db_path,
                days=days,
                since=since,
                until=until,
                limit=limit,
                prefer_pdf=prefer_pdf,
                refresh=refresh,
            )
        )

    if from_parquet is not None or src == "parquet":
        if from_parquet is None:
            raise ValueError("--from-parquet path is required when source='parquet'")
        result["runs"].append(
            ingest_borme_parquet(
                db_path=db_path,
                parquet_dir=from_parquet,
                limit=limit,
            )
        )

    if deanonymize or src == "deanonymize":
        result["deanonymize"] = deanonymize_people(
            db_path=db_path,
            refresh=refresh,
        )

    return result


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Ingest BOE (II.A, III, V.A), BORME Section A (PDF/XML or Parquet), and de-anonymize BORME hashes."
    )
    parser.add_argument("--db", type=Path, default=None, help="Override target investigation.sqlite path")
    parser.add_argument(
        "--source",
        default="all",
        choices=["all", "boe", "borme", "parquet", "deanonymize"],
        help="Pipeline subset to execute",
    )
    parser.add_argument("--days", type=int, default=3, help="Recent days to query when --since is not set")
    parser.add_argument("--since", type=str, default=None, help="Start date YYYY-MM-DD")
    parser.add_argument("--until", type=str, default=None, help="End date YYYY-MM-DD")
    parser.add_argument("--limit", type=int, default=50, help="Max entries/events per source")
    parser.add_argument("--from-parquet", type=Path, default=None, help="Parquet file or directory containing borme_*_pub.parquet")
    parser.add_argument("--no-deanonymize", action="store_true", help="Skip post-ingestion BORME de-anonymization")
    parser.add_argument("--no-xml", action="store_true", help="Skip fetching individual BOE document XMLs")
    parser.add_argument("--prefer-pdf", action="store_true", help="Prefer BORME PDF parsing over XML")
    parser.add_argument("--refresh", action="store_true", help="Re-download cached raw files")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    out = ingest_borme_boe(
        db_path=args.db,
        source=args.source,
        days=args.days,
        since=args.since,
        until=args.until,
        limit=args.limit,
        from_parquet=args.from_parquet,
        deanonymize=not args.no_deanonymize,
        fetch_xml=not args.no_xml,
        prefer_pdf=args.prefer_pdf,
        refresh=args.refresh,
    )
    print(json.dumps(out, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
