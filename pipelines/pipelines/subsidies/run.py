"""CLI and Python entrypoint for subsidies ingestion (BDNS + CCAA)."""

from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path
from typing import Any

from common.db_loader import InvestigationLoader

from .bdns import ingest_bdns
from .ccaa_subsidies import CCAA_SUBSIDY_ADAPTERS, run_ccaa_subsidies

log = logging.getLogger(__name__)


def ingest_subsidies(
    db_path: Path | str | None = None,
    *,
    source: str = "all",
    ccaa: str | None = None,
    limit: int | None = 100,
    since: str | None = None,
    until: str | None = None,
    from_local: Path | str | None = None,
) -> dict[str, Any]:
    """
    Ingest subsidies into `investigation.sqlite`.

    `source` can be:
    - `'all'`: BDNS (`ESTATAL` + `AUTONOMICA` + `LOCAL`) + CCAA portals (`cat_raisc`, etc.)
    - `'bdns'` / `'bdns_api'`: BDNS API only
    - `'ccaa'`: all CCAA adapters
    - specific CCAA adapter ID (`'cat_raisc'`, `'andalucia_sub'`, `'valencia_sub'`, `'euskadi_sub'`)
    """
    local_path = Path(from_local) if from_local is not None else None
    ccaa_norm = ccaa.strip().zfill(2) if ccaa else None
    summary: dict[str, Any] = {"runs": [], "errors": []}

    with InvestigationLoader(db_path=db_path) as loader:
        if source in ("bdns", "bdns_api"):
            res = ingest_bdns(
                loader,
                ccaa=ccaa_norm,
                limit=limit,
                since=since,
                until=until,
                from_local=local_path,
            )
            summary["runs"].append(res)
        elif source in CCAA_SUBSIDY_ADAPTERS or source == "ccaa":
            ccaa_res = run_ccaa_subsidies(
                loader,
                source="all" if source == "ccaa" else source,
                ccaa=ccaa_norm,
                limit=limit,
                since=since,
                until=until,
                from_local=local_path,
            )
            summary["runs"].extend(ccaa_res["runs"])
            summary["errors"].extend(ccaa_res["errors"])
        elif source == "all":
            try:
                res = ingest_bdns(
                    loader,
                    ccaa=ccaa_norm,
                    limit=limit,
                    since=since,
                    until=until,
                )
                summary["runs"].append(res)
            except Exception as exc:
                log.warning("BDNS ingestion failed: %s", exc)
                summary["errors"].append({"source_id": "bdns_api", "error": str(exc)})

            ccaa_res = run_ccaa_subsidies(
                loader,
                source="all",
                ccaa=ccaa_norm,
                limit=limit,
                since=since,
                until=until,
            )
            summary["runs"].extend(ccaa_res["runs"])
            summary["errors"].extend(ccaa_res["errors"])
        else:
            raise ValueError(f"Unknown subsidies source={source!r}")

        summary["total_subsidies"] = loader.con.execute("SELECT count(*) FROM subsidies").fetchone()[0]

    return summary


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Ingest Spanish public subsidies (BDNS REST API + CCAA open-data portals)."
    )
    parser.add_argument("--db", type=Path, default=None, help="Override target investigation.sqlite path")
    parser.add_argument(
        "--source",
        default="all",
        help="Source selector: all, bdns, bdns_api, ccaa, cat_raisc, andalucia_sub, valencia_sub, euskadi_sub",
    )
    parser.add_argument("--ccaa", default=None, help="Filter CCAA code ('01'..'19')")
    parser.add_argument("--limit", type=int, default=100, help="Max records per source (default 100)")
    parser.add_argument("--since", default=None, help="Filter records on/after YYYY-MM-DD")
    parser.add_argument("--until", default=None, help="Filter records on/before YYYY-MM-DD")
    parser.add_argument("--from-local", type=Path, default=None, help="Local JSON/CSV fixture for replay")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    result = ingest_subsidies(
        db_path=args.db,
        source=args.source,
        ccaa=args.ccaa,
        limit=args.limit,
        since=args.since,
        until=args.until,
        from_local=args.from_local,
    )
    print(json.dumps(result, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
