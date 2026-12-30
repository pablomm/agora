"""
Orchestrator & CLI for electoral lists (`electoral_candidacies`) and public officials (`public_officials`).

Usage:
    python -m pipelines.electoral_officials.run --source all --limit 100
    python -m pipelines.electoral_officials.run --source electoral --from-local /path/to/infoelectoral.zip
    python -m pipelines.electoral_officials.run --source transparencia --from-local /path/to/altos_cargos.csv
"""

from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path
from typing import Any

from .electoral import ingest_electoral_boe, ingest_electoral_local
from .officials import ingest_officials_boe, ingest_officials_catalunya, ingest_officials_local


def ingest_electoral_officials(
    db_path: Path | str | None = None,
    *,
    source: str = "all",
    limit: int = 100,
    from_local: Path | str | None = None,
    refresh: bool = False,
) -> dict[str, Any]:
    """
    Ingest electoral lists and/or administrative public officials.

    Args:
        db_path: Optional override for investigation.sqlite.
        source: One of 'all', 'electoral', 'officials', 'catalunya', 'boe', 'transparencia'.
        limit: Max records per source.
        from_local: Local `.DAT`/`.zip`/`.csv`/`.json`/`.xml` path for electoral or transparencia ingestion.
    """
    src = source.lower().strip()
    valid = ("all", "electoral", "officials", "catalunya", "boe", "transparencia")
    if src not in valid:
        raise ValueError(f"Unsupported source={source!r}; expected one of {valid}")

    result: dict[str, Any] = {"source": src, "runs": []}

    if from_local is not None:
        lp = Path(from_local)
        if src == "transparencia" or (src == "officials" and lp.suffix.lower() in (".csv", ".xlsx", ".xls")):
            result["runs"].append(ingest_officials_local(lp, db_path=db_path, limit=limit))
        else:
            result["runs"].append(ingest_electoral_local(lp, db_path=db_path, limit=limit))
        if src != "all":
            return result

    if src in ("all", "electoral") and from_local is None:
        result["runs"].append(ingest_electoral_boe(db_path=db_path, limit=limit, refresh=refresh))

    if src in ("all", "officials", "boe"):
        result["runs"].append(ingest_officials_boe(db_path=db_path, limit=limit, refresh=refresh))

    if src in ("all", "officials", "catalunya"):
        result["runs"].append(ingest_officials_catalunya(db_path=db_path, limit=limit, refresh=refresh))

    return result


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Ingest electoral candidate lists (infoelectoral DAT/CSV/BOE) and public officials (BOE II.A, Catalunya Socrata, Transparencia AGE)."
    )
    parser.add_argument("--db", type=Path, default=None, help="Override target investigation.sqlite path")
    parser.add_argument(
        "--source",
        default="all",
        choices=["all", "electoral", "officials", "catalunya", "boe", "transparencia"],
        help="Source subset to run",
    )
    parser.add_argument("--limit", type=int, default=100, help="Max records per source")
    parser.add_argument("--from-local", type=Path, default=None, help="Local infoelectoral DAT/zip/CSV or Transparencia file")
    parser.add_argument("--refresh", action="store_true", help="Re-download cached files")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    out = ingest_electoral_officials(
        db_path=args.db,
        source=args.source,
        limit=args.limit,
        from_local=args.from_local,
        refresh=args.refresh,
    )
    print(json.dumps(out, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
