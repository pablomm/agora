"""BOE and BORME ingestion, PDF/XML parsing, and BORME de-anonymization pipelines."""

from .boe_events import ingest_boe_events, parse_boe_document_xml, parse_boe_sumario_json
from .borme import (
    ingest_borme_live,
    ingest_borme_parquet,
    parse_borme_section_a_pdf,
    parse_borme_section_a_text,
    parse_borme_section_a_xml,
    parse_borme_sumario_json,
)
from .deanonymize import deanonymize_people

__all__ = [
    "deanonymize_people",
    "ingest_boe_events",
    "ingest_borme_boe",
    "ingest_borme_live",
    "ingest_borme_parquet",
    "parse_boe_document_xml",
    "parse_boe_sumario_json",
    "parse_borme_section_a_pdf",
    "parse_borme_section_a_text",
    "parse_borme_section_a_xml",
    "parse_borme_sumario_json",
]


def __getattr__(name: str):
    if name == "ingest_borme_boe":
        from .run import ingest_borme_boe

        return ingest_borme_boe
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
