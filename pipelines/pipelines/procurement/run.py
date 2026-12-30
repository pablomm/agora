"""CLI and Python entrypoint for public procurement ingestion (PLACSP + Pliegos + CCAA)."""

from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path
from typing import Any

from common.db_loader import InvestigationLoader

from .ccaa_procurement import CCAA_ADAPTERS, CCAA_COVERAGE_MATRIX, run_ccaa_procurement
from .placsp import PLACSP_FEEDS, ingest_placsp_source

log = logging.getLogger(__name__)


def ingest_procurement(
    db_path: Path | str | None = None,
    *,
    source: str = "all",
    ccaa: str | None = None,
    limit: int | None = 100,
    since: str | None = None,
    until: str | None = None,
    parse_pliegos: bool = False,
    from_local: Path | str | None = None,
) -> dict[str, Any]:
    """
    Ingest public procurement (contracts + *pliegos* `tender_documents`) into `investigation.sqlite`.

    `source` can be:
    - `'all'`: PLACSP feeds (`643`, `1044`, `1143`) + isolated CCAA adapters
    - `'placsp'`: PLACSP feeds (`643`, `1044`, `1143`)
    - `'placsp_643'`, `'placsp_1044'`, `'placsp_1143'`, `'licitaciones_espana'`
    - `'ccaa'`: all CCAA adapters (or filtered by `ccaa`)
    - specific CCAA adapter ID (`'cat_pscp'`, `'cat_menores'`, `'euskadi_proc'`, etc.)
    """
    local_path = Path(from_local) if from_local is not None else None
    ccaa_norm = ccaa.strip().zfill(2) if ccaa else None
    summary: dict[str, Any] = {"runs": [], "errors": []}

    with InvestigationLoader(db_path=db_path) as loader:
        if source in (*PLACSP_FEEDS.keys(), "licitaciones_espana"):
            res = ingest_placsp_source(
                loader,
                source_id=source,
                limit=limit,
                since=since,
                until=until,
                parse_pliegos=parse_pliegos,
                from_local=local_path,
            )
            summary["runs"].append(res)
        elif source == "placsp":
            for feed_id in ("placsp_643", "placsp_1044", "placsp_1143"):
                try:
                    res = ingest_placsp_source(
                        loader,
                        source_id=feed_id,
                        limit=limit,
                        since=since,
                        until=until,
                        parse_pliegos=parse_pliegos,
                        from_local=local_path if feed_id == "placsp_643" else None,
                    )
                    summary["runs"].append(res)
                except Exception as exc:
                    log.warning("PLACSP feed %s failed: %s", feed_id, exc)
                    summary["errors"].append({"source_id": feed_id, "error": str(exc)})
        elif source in CCAA_ADAPTERS or source == "ccaa":
            ccaa_res = run_ccaa_procurement(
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
            if local_path is not None and local_path.suffix.lower() in (".parquet", ".zip"):
                res = ingest_placsp_source(
                    loader,
                    source_id="licitaciones_espana",
                    limit=limit,
                    since=since,
                    until=until,
                    parse_pliegos=parse_pliegos,
                    from_local=local_path,
                )
                summary["runs"].append(res)
            else:
                if ccaa_norm is None:
                    for feed_id in ("placsp_643", "placsp_1044", "placsp_1143"):
                        try:
                            res = ingest_placsp_source(
                                loader,
                                source_id=feed_id,
                                limit=limit,
                                since=since,
                                until=until,
                                parse_pliegos=parse_pliegos,
                                from_local=local_path if feed_id == "placsp_643" else None,
                            )
                            summary["runs"].append(res)
                        except Exception as exc:
                            log.warning("PLACSP feed %s failed: %s", feed_id, exc)
                            summary["errors"].append({"source_id": feed_id, "error": str(exc)})
                elif CCAA_COVERAGE_MATRIX.get(ccaa_norm, {}).get("default_status") == "placsp_aggregated":
                    try:
                        res = ingest_placsp_source(
                            loader,
                            source_id="placsp_1044",
                            limit=limit,
                            since=since,
                            until=until,
                            parse_pliegos=parse_pliegos,
                        )
                        summary["runs"].append(res)
                    except Exception as exc:
                        summary["errors"].append({"source_id": "placsp_1044", "error": str(exc)})

                ccaa_res = run_ccaa_procurement(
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
            raise ValueError(f"Unknown procurement source={source!r}")

        summary["total_contracts"] = loader.con.execute("SELECT count(*) FROM contracts").fetchone()[0]
        summary["total_tender_documents"] = loader.con.execute("SELECT count(*) FROM tender_documents").fetchone()[0]

    return summary


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Ingest Spanish public procurement (PLACSP ATOM/CODICE, Pliegos, and CCAA portals)."
    )
    parser.add_argument("--db", type=Path, default=None, help="Override target investigation.sqlite path")
    parser.add_argument(
        "--source",
        default="all",
        help="Source selector: all, placsp, placsp_643, placsp_1044, placsp_1143, licitaciones_espana, ccaa, cat_pscp, ...",
    )
    parser.add_argument("--ccaa", default=None, help="Filter CCAA code ('01'..'19')")
    parser.add_argument("--limit", type=int, default=100, help="Max records per source (default 100)")
    parser.add_argument("--since", default=None, help="Filter records on/after YYYY-MM-DD")
    parser.add_argument("--until", default=None, help="Filter records on/before YYYY-MM-DD")
    parser.add_argument("--parse-pliegos", action="store_true", help="Download and parse PDF/HTML pliego URLs")
    parser.add_argument("--from-local", "--from-parquet", dest="from_local", type=Path, default=None, help="Local ATOM/Parquet/ZIP/JSON fixture")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    result = ingest_procurement(
        db_path=args.db,
        source=args.source,
        ccaa=args.ccaa,
        limit=args.limit,
        since=args.since,
        until=args.until,
        parse_pliegos=args.parse_pliegos,
        from_local=args.from_local,
    )
    print(json.dumps(result, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
