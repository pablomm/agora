"""Hardened AST validator and isolated read-only SQLite execution sandbox for agent scripts."""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

ALLOWED_STDLIB_IMPORTS: frozenset[str] = frozenset(
    {
        "json",
        "math",
        "statistics",
        "datetime",
        "collections",
        "re",
        "itertools",
        "decimal",
    }
)

FORBIDDEN_IMPORTS: frozenset[str] = frozenset(
    {
        "os",
        "subprocess",
        "sys",
        "socket",
        "http",
        "urllib",
        "requests",
        "httpx",
        "shutil",
        "ctypes",
        "importlib",
        "pickle",
        "marshal",
        "duckdb",
        "pathlib",
        "io",
        "builtins",
        "sqlite3",
        "posix",
        "nt",
        "pty",
        "fcntl",
        "signal",
        "threading",
        "multiprocessing",
        "asyncio",
        "inspect",
        "traceback",
        "types",
        "code",
        "codeop",
        "gc",
        "weakref",
        "mmap",
        "tempfile",
        "glob",
        "linecache",
        "tokenize",
        "ast",
    }
)

FORBIDDEN_BUILTINS: frozenset[str] = frozenset(
    {
        "exec",
        "eval",
        "compile",
        "__import__",
        "open",
        "getattr",
        "setattr",
        "delattr",
        "globals",
        "locals",
        "vars",
        "dir",
        "breakpoint",
        "input",
        "memoryview",
    }
)

FORBIDDEN_ATTRS: frozenset[str] = frozenset(
    {
        "gi_frame",
        "gi_code",
        "gi_yieldfrom",
        "cr_frame",
        "cr_code",
        "ag_frame",
        "ag_code",
        "f_globals",
        "f_locals",
        "f_builtins",
        "f_back",
        "f_code",
        "func_globals",
        "func_code",
        "func_closure",
        "mro",
        "subclasses",
        "format",
        "format_map",
    }
)

_DUNDER_STRINGS: frozenset[str] = frozenset(
    {
        "__class__",
        "__bases__",
        "__subclasses__",
        "__mro__",
        "__builtins__",
        "__globals__",
        "__locals__",
        "__import__",
        "__dict__",
        "__code__",
        "__closure__",
        "__init__",
        "__new__",
        "__getattribute__",
        "__getattr__",
        "__setattr__",
        "__delattr__",
        "__loader__",
        "__spec__",
    }
)

VALID_RECORD_TABLES: frozenset[str] = frozenset(
    {
        "public_organisms",
        "companies",
        "people",
        "contracts",
        "tender_documents",
        "subsidies",
        "boe_events",
        "company_roles",
        "electoral_candidacies",
        "public_officials",
        "territories",
        "entity_links",
    }
)

VALID_SEVERITIES: frozenset[str] = frozenset({"low", "medium", "high", "critical"})

DEFAULT_TIMEOUT_SECONDS = 30
DEFAULT_MAX_STDOUT_BYTES = 2 * 1024 * 1024  # 2 MB
DEFAULT_MAX_MEMORY_MB = 1024


class SandboxValidationError(ValueError):
    """Raised when a generated script violates static AST or output schema rules."""


class SandboxExecutionError(RuntimeError):
    """Raised when sandboxed execution fails in strict mode."""


class SandboxTimeoutError(SandboxExecutionError):
    """Raised when sandboxed execution exceeds its wall-clock timeout in strict mode."""


def validate_python_ast(code: str) -> ast.Module:
    """
    Strictly validate generated Python script AST before any execution.

    Rejects:
    - Syntax errors or empty scripts
    - Any import outside ALLOWED_STDLIB_IMPORTS (explicitly blocking os, subprocess, sys, duckdb, sqlite3, etc.)
    - Any forbidden builtin reference/call (exec, eval, compile, __import__, open, getattr, ...)
    - ALL dunder attribute/name access (`__*`) and dangerous frame/reflection attributes
    - String subscript tricks targeting builtins or dunder reflection names
    """
    if not isinstance(code, str) or not code.strip():
        raise SandboxValidationError("Python script code must be a non-empty string")

    try:
        tree = ast.parse(code, mode="exec")
    except SyntaxError as exc:
        raise SandboxValidationError(f"Syntax error in Python script: {exc}") from exc

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".", 1)[0]
                if root not in ALLOWED_STDLIB_IMPORTS:
                    raise SandboxValidationError(
                        f"Forbidden import '{alias.name}': only {sorted(ALLOWED_STDLIB_IMPORTS)} are allowed"
                    )

        elif isinstance(node, ast.ImportFrom):
            if node.level != 0 or not node.module:
                raise SandboxValidationError("Relative imports are forbidden")
            root = node.module.split(".", 1)[0]
            if root not in ALLOWED_STDLIB_IMPORTS:
                raise SandboxValidationError(
                    f"Forbidden import from '{node.module}': only {sorted(ALLOWED_STDLIB_IMPORTS)} are allowed"
                )
            for alias in node.names:
                if alias.name == "*":
                    raise SandboxValidationError("Wildcard imports ('*') are forbidden")

        elif isinstance(node, ast.Attribute):
            if node.attr.startswith("__") or node.attr in FORBIDDEN_ATTRS:
                raise SandboxValidationError(
                    f"Forbidden dunder or reflection attribute access: '.{node.attr}'"
                )

        elif isinstance(node, ast.Name):
            if node.id.startswith("__"):
                raise SandboxValidationError(f"Forbidden dunder name access: '{node.id}'")
            if node.id in FORBIDDEN_BUILTINS:
                raise SandboxValidationError(f"Forbidden builtin reference: '{node.id}'")
            if node.id == "builtins":
                raise SandboxValidationError("Forbidden reference to 'builtins'")

        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id in FORBIDDEN_BUILTINS:
                raise SandboxValidationError(f"Forbidden builtin call: '{node.func.id}()'")

        elif isinstance(node, ast.Subscript):
            if isinstance(node.value, ast.Name) and (
                node.value.id.startswith("__")
                or node.value.id in FORBIDDEN_BUILTINS
                or node.value.id == "builtins"
            ):
                raise SandboxValidationError(
                    f"Forbidden subscript access on '{node.value.id}'"
                )
            if isinstance(node.slice, ast.Constant) and isinstance(node.slice.value, str):
                if node.slice.value.startswith("__"):
                    raise SandboxValidationError(
                        f"Forbidden dunder subscript key: {node.slice.value!r}"
                    )

        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            val = node.value
            if val.startswith("__") or any(tok in val for tok in _DUNDER_STRINGS):
                raise SandboxValidationError(
                    f"Forbidden dunder string literal in script: {val!r}"
                )

    return tree


def validate_findings_payload(payload: Any) -> list[dict[str, Any]]:
    """
    Validate and normalize structured JSON findings returned by an agent script.

    Accepts either a JSON list of finding dicts or `{"findings": [...]}`.
    Requires each finding to specify non-empty `title`, `pattern_type`, `severity`,
    `summary`, `reasoning`, and `evidence_records` (with valid `record_table` and `record_id`).
    """
    if isinstance(payload, dict):
        if "findings" not in payload:
            raise SandboxValidationError(
                "Dict output from script must contain a 'findings' key"
            )
        items = payload["findings"]
    elif isinstance(payload, list):
        items = payload
    else:
        raise SandboxValidationError(
            f"Script output must be a JSON list or {{'findings': [...]}} dict, got {type(payload).__name__}"
        )

    if not isinstance(items, list):
        raise SandboxValidationError("'findings' must be a list")

    normalized: list[dict[str, Any]] = []
    for idx, item in enumerate(items):
        if not isinstance(item, dict):
            raise SandboxValidationError(f"Finding at index {idx} must be a dict")

        title = item.get("title")
        pattern_type = item.get("pattern_type")
        severity = item.get("severity")
        summary = item.get("summary")
        reasoning = item.get("reasoning") or summary

        for field_name, value in (
            ("title", title),
            ("pattern_type", pattern_type),
            ("summary", summary),
            ("reasoning", reasoning),
        ):
            if not isinstance(value, str) or not value.strip():
                raise SandboxValidationError(
                    f"Finding at index {idx} missing non-empty string field '{field_name}'"
                )

        if not isinstance(severity, str) or severity.lower() not in VALID_SEVERITIES:
            raise SandboxValidationError(
                f"Finding at index {idx} has invalid severity {severity!r}; expected one of {sorted(VALID_SEVERITIES)}"
            )

        raw_confidence = item.get("confidence", 0.75)
        try:
            confidence = float(raw_confidence)
        except (TypeError, ValueError) as exc:
            raise SandboxValidationError(
                f"Finding at index {idx} has invalid confidence {raw_confidence!r}"
            ) from exc
        if not (0.0 < confidence <= 1.0):
            raise SandboxValidationError(
                f"Finding at index {idx} confidence must be in (0.0, 1.0], got {confidence}"
            )

        metrics = item.get("metrics")
        if metrics is None and isinstance(item.get("metrics_json"), str):
            try:
                metrics = json.loads(item["metrics_json"])
            except json.JSONDecodeError:
                metrics = {}
        if metrics is None:
            metrics = {}
        if not isinstance(metrics, dict):
            raise SandboxValidationError(f"Finding at index {idx} 'metrics' must be a dict")

        raw_evidence = item.get("evidence_records")
        if raw_evidence is None:
            raw_evidence = item.get("evidence")
        if raw_evidence is None and isinstance(item.get("evidence_json"), str):
            try:
                raw_evidence = json.loads(item["evidence_json"])
            except json.JSONDecodeError as exc:
                raise SandboxValidationError(
                    f"Finding at index {idx} has invalid evidence_json: {exc}"
                ) from exc

        if not isinstance(raw_evidence, list) or len(raw_evidence) == 0:
            raise SandboxValidationError(
                f"Finding at index {idx} must include non-empty 'evidence_records'"
            )

        evidence_records: list[dict[str, Any]] = []
        for ev_idx, ev in enumerate(raw_evidence):
            if not isinstance(ev, dict):
                raise SandboxValidationError(
                    f"Finding {idx} evidence[{ev_idx}] must be a dict"
                )
            table = ev.get("record_table")
            rec_id = ev.get("record_id")
            if not isinstance(table, str) or table not in VALID_RECORD_TABLES:
                raise SandboxValidationError(
                    f"Finding {idx} evidence[{ev_idx}] invalid record_table {table!r}"
                )
            if not isinstance(rec_id, str) or not rec_id.strip():
                raise SandboxValidationError(
                    f"Finding {idx} evidence[{ev_idx}] missing non-empty 'record_id'"
                )
            evidence_records.append(
                {
                    "record_table": table,
                    "record_id": rec_id.strip(),
                    "entity_type": ev.get("entity_type"),
                    "entity_id": ev.get("entity_id"),
                    "role_in_alert": str(ev.get("role_in_alert") or "evidence"),
                    "snapshot": ev.get("snapshot") if isinstance(ev.get("snapshot"), dict) else {},
                }
            )

        normalized.append(
            {
                "title": title.strip(),
                "pattern_type": pattern_type.strip(),
                "severity": severity.lower(),
                "summary": summary.strip(),
                "reasoning": reasoning.strip(),
                "confidence": round(confidence, 4),
                "metrics": metrics,
                "evidence_records": evidence_records,
            }
        )

    return normalized


_HARNESS_SOURCE = '''
import _strptime  # pre-warm stdlib strptime helper for datetime.strptime()
import io
import json
import resource
import sqlite3
import sys

def _apply_limits(cpu_seconds: int, max_memory_mb: int) -> None:
    try:
        soft, hard = resource.getrlimit(resource.RLIMIT_CPU)
        target = cpu_seconds if hard in (-1, resource.RLIM_INFINITY) else min(cpu_seconds, hard)
        resource.setrlimit(resource.RLIMIT_CPU, (target, hard))
    except (ValueError, OSError):
        pass
    mem_bytes = int(max_memory_mb) * 1024 * 1024
    try:
        soft, hard = resource.getrlimit(resource.RLIMIT_AS)
        target = mem_bytes if hard in (-1, resource.RLIM_INFINITY) else min(mem_bytes, hard)
        resource.setrlimit(resource.RLIMIT_AS, (target, hard))
    except (ValueError, OSError):
        pass

_ALLOWED_IMPORTS = frozenset({
    "json", "math", "statistics", "datetime", "collections", "re", "itertools", "decimal"
})

def _safe_import(name, globals=None, locals=None, fromlist=(), level=0):
    if level != 0:
        raise ImportError("Relative imports are forbidden")
    if name == "_strptime":
        return _strptime
    root = name.split(".", 1)[0]
    if root not in _ALLOWED_IMPORTS:
        raise ImportError(f"Import of {name!r} is forbidden in sandbox")
    return __import__(name, globals, locals, fromlist, 0)

_SAFE_BUILTINS = {
    "abs": abs,
    "all": all,
    "any": any,
    "bool": bool,
    "dict": dict,
    "enumerate": enumerate,
    "filter": filter,
    "float": float,
    "frozenset": frozenset,
    "int": int,
    "isinstance": isinstance,
    "len": len,
    "list": list,
    "map": map,
    "max": max,
    "min": min,
    "pow": pow,
    "print": print,
    "range": range,
    "repr": repr,
    "reversed": reversed,
    "round": round,
    "set": set,
    "slice": slice,
    "sorted": sorted,
    "str": str,
    "sum": sum,
    "tuple": tuple,
    "zip": zip,
    "Exception": Exception,
    "ValueError": ValueError,
    "KeyError": KeyError,
    "TypeError": TypeError,
    "IndexError": IndexError,
    "ZeroDivisionError": ZeroDivisionError,
    "__import__": _safe_import,
}

_ALLOWED_ACTIONS = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION}
if hasattr(sqlite3, "SQLITE_RECURSIVE"):
    _ALLOWED_ACTIONS.add(sqlite3.SQLITE_RECURSIVE)

_DENIED_FUNCTIONS = frozenset({"load_extension", "fts3_tokenizer", "edit", "writefile"})

def _authorizer(action, arg1, arg2, db_name, trigger_name):
    if action not in _ALLOWED_ACTIONS:
        return sqlite3.SQLITE_DENY
    if action == sqlite3.SQLITE_FUNCTION and arg2 and str(arg2).lower() in _DENIED_FUNCTIONS:
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK

class _CappedStdout(io.StringIO):
    def __init__(self, max_bytes: int) -> None:
        super().__init__()
        self._max_bytes = max_bytes
        self._written = 0

    def write(self, s: str) -> int:
        encoded_len = len(s.encode("utf-8", errors="replace"))
        if self._written + encoded_len > self._max_bytes:
            raise RuntimeError("Script stdout exceeded maximum byte cap")
        self._written += encoded_len
        return super().write(s)

def main() -> None:
    with open(sys.argv[1], "r", encoding="utf-8") as fh:
        cfg = json.load(fh)

    _apply_limits(int(cfg["cpu_seconds"]), int(cfg["max_memory_mb"]))

    db_path = cfg["db_path"]
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10.0)
    con.execute("PRAGMA query_only = ON")
    con.set_authorizer(_authorizer)

    def query(sql: str, params=()) -> list[dict]:
        if not isinstance(sql, str):
            raise TypeError("sql must be a string")
        if not isinstance(params, (tuple, list)):
            raise TypeError("params must be a tuple or list")
        cur = con.execute(sql, tuple(params))
        cols = [d[0] for d in (cur.description or ())]
        rows = cur.fetchall()
        return [dict(zip(cols, r)) for r in rows]

    real_stdout = sys.stdout
    buf = _CappedStdout(int(cfg["max_stdout_bytes"]))
    sys.stdout = buf
    try:
        if cfg["language"] == "sql":
            rows = query(cfg["code"])
            if len(rows) == 1 and set(rows[0].keys()) <= {"findings", "json"}:
                raw_val = next(iter(rows[0].values()))
                payload = json.loads(raw_val) if isinstance(raw_val, str) else raw_val
            else:
                payload = rows
            result = {"ok": True, "payload": payload, "rows": rows, "stdout": buf.getvalue()}
        else:
            ns = {"__builtins__": _SAFE_BUILTINS, "query": query}
            compiled = compile(cfg["code"], "<agent_script>", "exec")
            exec(compiled, ns, ns)
            payload = None
            if ns.get("FINDINGS") is not None:
                payload = ns["FINDINGS"]
            elif ns.get("RESULT") is not None:
                payload = ns["RESULT"]
            elif callable(ns.get("analyze")):
                payload = ns["analyze"](query)
            elif callable(ns.get("run")):
                payload = ns["run"]()
            elif callable(ns.get("main")):
                payload = ns["main"]()
            else:
                text = buf.getvalue().strip()
                payload = json.loads(text) if text else []
            result = {"ok": True, "payload": payload, "rows": None, "stdout": buf.getvalue()}
    except Exception as exc:
        result = {
            "ok": False,
            "error": f"{type(exc).__name__}: {exc}",
            "stdout": buf.getvalue(),
        }
    finally:
        sys.stdout = real_stdout
        con.close()

    encoded = json.dumps(result, ensure_ascii=False, default=str)
    real_stdout.write(encoded)
    real_stdout.flush()

if __name__ == "__main__":
    main()
'''


def _run_in_isolated_subprocess(
    *,
    language: str,
    code: str,
    db_path: Path | str,
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
    max_stdout_bytes: int = DEFAULT_MAX_STDOUT_BYTES,
    max_memory_mb: int = DEFAULT_MAX_MEMORY_MB,
    validate_findings: bool = True,
    strict: bool = False,
) -> dict[str, Any]:
    resolved_db = Path(db_path).resolve()
    if not resolved_db.exists():
        raise FileNotFoundError(f"Investigation database not found: {resolved_db}")

    clean_env = {
        "PATH": "/usr/bin:/bin",
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "PYTHONNOUSERSITE": "1",
    }

    t0 = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="agora_sandbox_") as tmpdir:
        tmp = Path(tmpdir)
        harness_path = tmp / "_harness.py"
        cfg_path = tmp / "_config.json"
        harness_path.write_text(_HARNESS_SOURCE, encoding="utf-8")
        cfg_path.write_text(
            json.dumps(
                {
                    "language": language,
                    "code": code,
                    "db_path": str(resolved_db),
                    "cpu_seconds": max(1, int(timeout_seconds)),
                    "max_stdout_bytes": int(max_stdout_bytes),
                    "max_memory_mb": int(max_memory_mb),
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        try:
            proc = subprocess.run(
                [sys.executable, "-I", str(harness_path), str(cfg_path)],
                cwd=str(tmp),
                env=clean_env,
                capture_output=True,
                timeout=timeout_seconds,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            duration_ms = int((time.monotonic() - t0) * 1000)
            msg = f"Script timed out after {timeout_seconds}s"
            if strict:
                raise SandboxTimeoutError(msg) from exc
            return {
                "exit_code": 124,
                "duration_ms": duration_ms,
                "findings": [],
                "raw_rows": [],
                "stdout_excerpt": "",
                "stderr_excerpt": msg,
                "timed_out": True,
                "error": msg,
            }

    duration_ms = int((time.monotonic() - t0) * 1000)
    raw_stdout = proc.stdout or b""
    raw_stderr = proc.stderr or b""

    if len(raw_stdout) > max_stdout_bytes + 65536:
        msg = f"Sandbox stdout exceeded {max_stdout_bytes} byte cap"
        if strict:
            raise SandboxExecutionError(msg)
        return {
            "exit_code": 1,
            "duration_ms": duration_ms,
            "findings": [],
            "raw_rows": [],
            "stdout_excerpt": raw_stdout[:2000].decode("utf-8", errors="replace"),
            "stderr_excerpt": msg,
            "timed_out": False,
            "error": msg,
        }

    stdout_text = raw_stdout.decode("utf-8", errors="replace")
    stderr_text = raw_stderr.decode("utf-8", errors="replace")

    if proc.returncode != 0:
        msg = stderr_text.strip() or f"Sandbox process exited with code {proc.returncode}"
        if strict:
            raise SandboxExecutionError(msg)
        return {
            "exit_code": proc.returncode,
            "duration_ms": duration_ms,
            "findings": [],
            "raw_rows": [],
            "stdout_excerpt": stdout_text[:4000],
            "stderr_excerpt": msg[:4000],
            "timed_out": False,
            "error": msg,
        }

    try:
        envelope = json.loads(stdout_text)
    except json.JSONDecodeError as exc:
        msg = f"Invalid JSON envelope from sandbox: {exc}"
        if strict:
            raise SandboxExecutionError(msg) from exc
        return {
            "exit_code": 1,
            "duration_ms": duration_ms,
            "findings": [],
            "raw_rows": [],
            "stdout_excerpt": stdout_text[:4000],
            "stderr_excerpt": msg,
            "timed_out": False,
            "error": msg,
        }

    if not envelope.get("ok"):
        err_msg = str(envelope.get("error") or "Unknown sandbox execution error")
        if strict:
            raise SandboxExecutionError(err_msg)
        return {
            "exit_code": 1,
            "duration_ms": duration_ms,
            "findings": [],
            "raw_rows": [],
            "stdout_excerpt": str(envelope.get("stdout") or "")[:4000],
            "stderr_excerpt": err_msg[:4000],
            "timed_out": False,
            "error": err_msg,
        }

    payload = envelope.get("payload")
    raw_rows = envelope.get("rows") or []
    script_stdout = str(envelope.get("stdout") or "")

    findings: list[dict[str, Any]] = []
    if validate_findings:
        try:
            findings = validate_findings_payload(payload)
        except SandboxValidationError as exc:
            if strict:
                raise
            return {
                "exit_code": 1,
                "duration_ms": duration_ms,
                "findings": [],
                "raw_rows": raw_rows,
                "stdout_excerpt": script_stdout[:4000],
                "stderr_excerpt": str(exc)[:4000],
                "timed_out": False,
                "error": str(exc),
            }

    return {
        "exit_code": 0,
        "duration_ms": duration_ms,
        "findings": findings,
        "raw_rows": raw_rows,
        "stdout_excerpt": (script_stdout or json.dumps(payload, ensure_ascii=False))[:4000],
        "stderr_excerpt": stderr_text[:4000],
        "timed_out": False,
        "error": None,
    }


def execute_python_script(
    code: str,
    db_path: Path | str,
    *,
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
    max_stdout_bytes: int = DEFAULT_MAX_STDOUT_BYTES,
    max_memory_mb: int = DEFAULT_MAX_MEMORY_MB,
    validate_findings: bool = True,
    strict: bool = False,
) -> dict[str, Any]:
    """AST-validate and run a Python investigative script in an isolated read-only sandbox."""
    validate_python_ast(code)
    return _run_in_isolated_subprocess(
        language="python",
        code=code,
        db_path=db_path,
        timeout_seconds=timeout_seconds,
        max_stdout_bytes=max_stdout_bytes,
        max_memory_mb=max_memory_mb,
        validate_findings=validate_findings,
        strict=strict,
    )


def execute_sql_script(
    sql: str,
    db_path: Path | str,
    *,
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
    max_stdout_bytes: int = DEFAULT_MAX_STDOUT_BYTES,
    max_memory_mb: int = DEFAULT_MAX_MEMORY_MB,
    validate_findings: bool = True,
    strict: bool = False,
) -> dict[str, Any]:
    """Run a read-only SQL investigative script inside the pre-authorized SQLite harness."""
    if not isinstance(sql, str) or not sql.strip():
        raise SandboxValidationError("SQL script must be a non-empty string")
    return _run_in_isolated_subprocess(
        language="sql",
        code=sql,
        db_path=db_path,
        timeout_seconds=timeout_seconds,
        max_stdout_bytes=max_stdout_bytes,
        max_memory_mb=max_memory_mb,
        validate_findings=validate_findings,
        strict=strict,
    )


def execute_script(
    language: str,
    code: str,
    db_path: Path | str,
    **kwargs: Any,
) -> dict[str, Any]:
    """Dispatch script execution by language ('python' or 'sql')."""
    if language == "python":
        return execute_python_script(code, db_path, **kwargs)
    if language == "sql":
        return execute_sql_script(code, db_path, **kwargs)
    raise SandboxValidationError(f"Unsupported script language: {language!r}")
