"""Strict HTTP fetch helpers supporting both `requests` and `httpx` with WAF detection."""

from __future__ import annotations

import hashlib
import logging
import os
from pathlib import Path
from typing import Any

from common.paths import raw_dir as _base_raw_dir

log = logging.getLogger(__name__)


def get_raw_dir(pipeline: str, version: str) -> Path:
    """Resolve raw download directory honoring live `AGORA_DATA_DIR` overrides."""
    env_dir = os.environ.get("AGORA_DATA_DIR")
    if env_dir:
        path = Path(env_dir) / "raw" / pipeline / version
        path.mkdir(parents=True, exist_ok=True)
        return path
    return _base_raw_dir(pipeline, version)

BROWSER_HEADERS: dict[str, str] = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json,application/atom+xml,application/xml,text/csv,text/plain,*/*",
    "Accept-Language": "es-ES,es;q=0.9,en;q=0.8",
}

WAF_SIGNATURES: tuple[bytes, ...] = (
    b"<!doctype html",
    b"<html",
    b"<title>403 forbidden",
    b"<title>404",
    b"access denied",
    b"just a moment",
    b"request rejected",
    b"the requested url was rejected",
    b"cloudflare",
    b"akamai",
)

WAF_TEXT_SIGNATURES: tuple[str, ...] = (
    "<title>403 forbidden",
    "<title>access denied",
    "just a moment...",
    "the requested url was rejected",
    "enable javascript and cookies",
    "attention required! | cloudflare",
    "request blocked",
)


def bytes_sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def assert_not_waf_payload(
    data: bytes,
    *,
    url: str,
    content_type: str = "",
    expect_non_html: bool = True,
) -> None:
    """Fail loudly on empty payloads, text/html when expecting data, or WAF challenge HTML."""
    if not data:
        raise ValueError(f"Empty response payload from {url}")
    ctype = content_type.lower()
    head = data[:2048].lstrip().lower()

    if expect_non_html:
        if "text/html" in ctype or any(sig in head for sig in WAF_SIGNATURES):
            raise ValueError(
                f"Received HTML/WAF error payload instead of structured data from {url}"
            )
    else:
        # Even when HTML is allowed (e.g., HTML pliego), reject explicit WAF block pages
        decoded = head.decode("utf-8", errors="ignore")
        if any(sig in decoded for sig in WAF_TEXT_SIGNATURES):
            raise ValueError(f"Received WAF challenge/error HTML page from {url}")


def fetch_bytes(
    url: str,
    *,
    params: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: tuple[int, int] = (20, 90),
    expect_non_html: bool = True,
) -> tuple[bytes, dict[str, str]]:
    """Fetch URL bytes strictly, failing loudly on HTTP non-200 or WAF HTML payloads."""
    req_headers = {**BROWSER_HEADERS, **(headers or {})}
    try:
        import requests  # type: ignore

        resp = requests.get(url, params=params, headers=req_headers, timeout=timeout)
        resp.raise_for_status()
        data = resp.content
        resp_headers = {k.lower(): v for k, v in resp.headers.items()}
    except ImportError:
        import httpx

        with httpx.Client(follow_redirects=True, timeout=timeout[1]) as client:
            resp = client.get(url, params=params, headers=req_headers)
            resp.raise_for_status()
            data = resp.content
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}

    assert_not_waf_payload(
        data,
        url=url,
        content_type=resp_headers.get("content-type", ""),
        expect_non_html=expect_non_html,
    )
    return data, resp_headers


def fetch_json(
    url: str,
    *,
    params: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: tuple[int, int] = (20, 90),
) -> tuple[Any, bytes]:
    """Fetch and decode JSON strictly; returns `(parsed_json, raw_bytes)`."""
    import json

    req_headers = {"Accept": "application/json,*/*", **(headers or {})}
    data, _ = fetch_bytes(
        url,
        params=params,
        headers=req_headers,
        timeout=timeout,
        expect_non_html=True,
    )
    try:
        parsed = json.loads(data.decode("utf-8-sig"))
    except Exception as exc:
        raise ValueError(f"Invalid JSON payload from {url}: {exc}") from exc
    return parsed, data


def stream_atom_prefix(
    url: str,
    *,
    max_entries: int | None = None,
    headers: dict[str, str] | None = None,
    timeout: tuple[int, int] = (20, 120),
) -> bytes:
    """
    Fetch a PLACSP ATOM feed; when `max_entries` is given, stream only until
    `max_entries` `<entry>...</entry>` blocks are buffered and close `</feed>` cleanly.
    """
    req_headers = {
        **BROWSER_HEADERS,
        "Accept": "application/atom+xml,application/xml,text/xml,*/*",
        **(headers or {}),
    }
    if max_entries is None:
        data, _ = fetch_bytes(url, headers=req_headers, timeout=timeout, expect_non_html=True)
        return data

    buf = bytearray()
    try:
        import requests  # type: ignore

        with requests.get(url, headers=req_headers, stream=True, timeout=timeout) as resp:
            resp.raise_for_status()
            ctype = (resp.headers.get("Content-Type") or "").lower()
            if "text/html" in ctype:
                raise ValueError(f"Unexpected text/html Content-Type from {url}")
            for chunk in resp.iter_content(chunk_size=32768):
                if not chunk:
                    continue
                if not buf:
                    assert_not_waf_payload(chunk, url=url, content_type=ctype, expect_non_html=True)
                buf.extend(chunk)
                if buf.count(b"</entry>") >= max_entries:
                    break
    except ImportError:
        import httpx

        with httpx.stream("GET", url, headers=req_headers, follow_redirects=True, timeout=timeout[1]) as resp:
            resp.raise_for_status()
            ctype = (resp.headers.get("content-type") or "").lower()
            if "text/html" in ctype:
                raise ValueError(f"Unexpected text/html Content-Type from {url}")
            for chunk in resp.iter_bytes(chunk_size=32768):
                if not chunk:
                    continue
                if not buf:
                    assert_not_waf_payload(chunk, url=url, content_type=ctype, expect_non_html=True)
                buf.extend(chunk)
                if buf.count(b"</entry>") >= max_entries:
                    break

    raw = bytes(buf)
    assert_not_waf_payload(raw, url=url, expect_non_html=True)
    if b"</feed>" in raw:
        return raw
    last_end = raw.rfind(b"</entry>")
    if last_end == -1:
        raise ValueError(f"No complete <entry> elements found in ATOM feed {url}")
    return raw[: last_end + len(b"</entry>")] + b"\n</feed>"


def download_file_strict(
    url: str,
    target: Path,
    *,
    headers: dict[str, str] | None = None,
    timeout: tuple[int, int] = (20, 180),
    expect_non_html: bool = True,
) -> Path:
    """Download a file atomically via `.part` with WAF checking."""
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_suffix(target.suffix + ".part")
    try:
        data, _ = fetch_bytes(
            url,
            headers=headers,
            timeout=timeout,
            expect_non_html=expect_non_html,
        )
        partial.write_bytes(data)
    except BaseException:
        partial.unlink(missing_ok=True)
        raise
    partial.replace(target)
    return target
