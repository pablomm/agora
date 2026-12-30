"""Strict HTTP download/fetch helpers and pypdf loader for BOE/BORME pipelines."""

from __future__ import annotations

import hashlib
import logging
import sys
from pathlib import Path

log = logging.getLogger(__name__)

REPO = Path(__file__).resolve().parents[3]

BROWSER_HEADERS: dict[str, str] = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "es-ES,es;q=0.9,en;q=0.8",
}

_WAF_SIGNATURES = (
    b"<!doctype html",
    b"<html",
    b"<title>403 forbidden",
    b"access denied",
    b"just a moment",
    b"request rejected",
    b"the requested url was rejected",
)


def get_pypdf():
    """Import pypdf, falling back to pipelines/.venv site-packages if called from api/.venv."""
    try:
        import pypdf  # type: ignore

        return pypdf
    except ImportError:
        venv_lib = REPO / "pipelines" / ".venv" / "lib"
        if venv_lib.exists():
            for sp in sorted(venv_lib.glob("python*/site-packages")):
                sp_str = str(sp)
                if sp_str not in sys.path:
                    sys.path.append(sp_str)
        import pypdf  # type: ignore

        return pypdf


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def bytes_sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class HttpStatusError(RuntimeError):
    """HTTP error carrying status_code for explicit 404 vs fatal error handling."""

    def __init__(self, status_code: int, url: str, message: str = "") -> None:
        self.status_code = status_code
        self.url = url
        super().__init__(message or f"HTTP {status_code} for {url}")


def fetch_bytes(
    url: str,
    *,
    accept: str = "*/*",
    timeout: float = 30.0,
    expect_non_html: bool = True,
) -> bytes:
    """
    Fetch URL bytes strictly, failing loudly on HTTP non-200, empty payloads,
    or HTML WAF/error pages returning HTTP 200.
    Works with either `requests` (pipelines venv) or `httpx` (api venv).
    """
    headers = {**BROWSER_HEADERS, "Accept": accept}
    try:
        import requests  # type: ignore

        resp = requests.get(url, headers=headers, timeout=timeout)
        if resp.status_code >= 400:
            raise HttpStatusError(resp.status_code, url)
        ctype = (resp.headers.get("Content-Type") or "").lower()
        content = resp.content
    except ImportError:
        import httpx

        resp = httpx.get(url, headers=headers, follow_redirects=True, timeout=timeout)
        if resp.status_code >= 400:
            raise HttpStatusError(resp.status_code, url)
        ctype = (resp.headers.get("content-type") or "").lower()
        content = resp.content

    if not content:
        raise ValueError(f"Empty response body from {url}")
    head = content[:1024].lstrip().lower()
    if expect_non_html:
        if "text/html" in ctype:
            raise ValueError(f"Unexpected text/html Content-Type from {url} (possible WAF/error page)")
        if any(sig in head for sig in _WAF_SIGNATURES):
            raise ValueError(f"Received HTML/WAF payload instead of data from {url}")
    return content


def fetch_and_cache(
    url: str,
    target: Path,
    *,
    accept: str = "*/*",
    timeout: float = 30.0,
    expect_non_html: bool = True,
    refresh: bool = False,
) -> bytes:
    """Fetch URL and persist raw bytes atomically to `target`, reusing existing file unless refresh=True."""
    if target.exists() and not refresh:
        return target.read_bytes()
    data = fetch_bytes(url, accept=accept, timeout=timeout, expect_non_html=expect_non_html)
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_suffix(target.suffix + ".part")
    try:
        partial.write_bytes(data)
        partial.rename(target)
    except BaseException:
        partial.unlink(missing_ok=True)
        raise
    return data
