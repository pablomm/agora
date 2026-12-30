"""Electoral candidate lists and public officials ingestion pipelines."""

from .electoral import (
    ingest_electoral_boe,
    ingest_electoral_local,
    parse_boe_proclamation_xml,
    parse_electoral_csv_json,
    parse_infoelectoral_dat_pair,
)
from .officials import (
    ingest_officials_boe,
    ingest_officials_catalunya,
    ingest_officials_local,
    parse_catalunya_officials_rows,
    parse_transparencia_csv_rows,
)

__all__ = [
    "ingest_electoral_boe",
    "ingest_electoral_local",
    "ingest_electoral_officials",
    "ingest_officials_boe",
    "ingest_officials_catalunya",
    "ingest_officials_local",
    "parse_boe_proclamation_xml",
    "parse_catalunya_officials_rows",
    "parse_electoral_csv_json",
    "parse_infoelectoral_dat_pair",
    "parse_transparencia_csv_rows",
]


def __getattr__(name: str):
    if name == "ingest_electoral_officials":
        from .run import ingest_electoral_officials

        return ingest_electoral_officials
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
