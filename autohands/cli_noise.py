"""cli_noise.py — the smoke runs' CLI noise, as ``cli_noise/1`` (M7b).

PyAutoHeart#380's M7a recorder writes ``test-results/cli_noise.json`` for the
libraries' unit runs (``heart/pytest_cli_noise.py``). This module is the same
dataset for the workspace smoke runs: the Python warnings and the
WARNING-or-above log lines a script writes to **stderr**, parsed from the tail
``build_util.execute_script`` keeps, one row per distinct record with a count.
The file lands next to ``smoke_timings.json`` in the report dir, so Heart's
``smoke-timings-<py>`` artifact carries it and Heart's M7c reader
(``heart/checks/cli_noise.py``) ingests it.

Stdout is never scanned: tutorial scripts print on purpose.

Two lines are recognised:

* Python's warning format, ``<file>:<line>: <Category>: <message>``, followed
  by the indented source line ``warnings`` prints under it (consumed, kept as
  ``source``). The category must end in ``Warning``, which is what keeps a
  timestamped log line (``12:00:00: INFO: ...``) from reading as one.
* The ``logging`` default format, ``WARNING:<logger>:<message>`` (and
  ``ERROR`` / ``CRITICAL``), recorded as ``log.<LEVEL>`` under the logger's
  name. Unlike the unit plugin, every logger is kept, not only ``auto*``: a
  third-party logger in a smoke run is noise a user sees, and ``origin`` says
  whose it is.

The key. PyAutoHands cannot import the Heart, so its normaliser is NOT
re-implemented here: a row's key is the message's exact first line, and Heart
re-keys every record on ingest (``rekey``) from ``raw_example``, ``warncls``
and ``module``, summing rows that normalise to one key. Keying on the exact
line is never coarser than Heart's key (Heart's normaliser also reads the
first line only), so no two messages Heart would separate share a row here.

Stdlib only: this runs inside the runner, which must not grow dependencies.
"""

from __future__ import annotations

import datetime
import json
import re
import sys
from pathlib import Path
from typing import Iterable, List, Optional

SCHEMA = "cli_noise/1"
FILENAME = "cli_noise.json"
SCRIPT = "<script>"
UNKNOWN = "<unknown>"
RAW_MAX = 500
# Bounds, so a script that floods stderr cannot bloat the per-run JSON or the
# dataset: distinct warnings kept per script, and distinct rows per file.
MAX_PER_SCRIPT = 50
MAX_RECORDS = 2000

# Framework identity (the same set as heart/cli_noise.py's).
FIRST_PARTY_PACKAGES = frozenset({
    "autoconf", "autonerves", "autofit", "autoarray", "autogalaxy",
    "autolens", "autocti", "autoreduce", "autohands",
})

_WARNING_RE = re.compile(
    r"^(?P<file>\S.*?):(?P<line>\d+): "
    r"(?P<cat>[A-Za-z_][\w.]*Warning): (?P<msg>.*)$"
)
_LOG_RE = re.compile(r"^(?P<level>WARNING|ERROR|CRITICAL):(?P<logger>[^:\s]*):(?P<msg>.*)$")
_SITE_RE = re.compile(r"^.*/(?:site|dist)-packages/")
_STDLIB_RE = re.compile(r"^.*/lib/python\d+(?:\.\d+)?/")
_BRACKETED_RE = re.compile(r"^<([^\s<>]+)[^<>]*>$")


# --- parsing ------------------------------------------------------------------

def parse_stderr(text: Optional[str]) -> List[dict]:
    """Every warning and log line in ``text``, in order.

    A warning is ``{"kind": "warning", "category", "filename", "lineno",
    "message", "source"?}``; a log line is ``{"kind": "log", "category":
    "log.<LEVEL>", "logger", "message"}``. Anything else is ignored.
    """
    out: List[dict] = []
    lines = (text or "").splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        i += 1
        m = _WARNING_RE.match(line)
        if m:
            row = {
                "kind": "warning",
                "category": m.group("cat").rsplit(".", 1)[-1],
                "filename": m.group("file"),
                "lineno": int(m.group("line")),
                "message": m.group("msg").strip(),
            }
            # warnings.formatwarning puts the offending source line under the
            # header, indented; it is evidence, not a record of its own.
            source = []
            while i < len(lines) and lines[i][:1] in (" ", "\t") and lines[i].strip():
                source.append(lines[i].strip())
                i += 1
            if source:
                row["source"] = "\n".join(source)
            out.append(row)
            continue
        m = _LOG_RE.match(line)
        if m:
            out.append({
                "kind": "log",
                "category": "log." + m.group("level"),
                "logger": m.group("logger") or "root",
                "message": m.group("msg").strip(),
            })
    return out


# --- module and origin --------------------------------------------------------

def _dotted(rel: str) -> str:
    rel = rel.strip("/")
    if rel.endswith(".py"):
        rel = rel[:-3]
    parts = [p for p in rel.split("/") if p]
    if parts and parts[-1] == "__init__":
        parts.pop()
    if not parts or any(not p.isidentifier() for p in parts):
        return ""
    return ".".join(parts)


def module_of(filename: str, root: Optional[Path] = None) -> str:
    """The dotted module a warning's file is, or ``<script>``.

    ``site-packages`` / ``dist-packages`` / stdlib prefixes are stripped; a
    PyAuto package directory anywhere in the path (an editable checkout) is
    the module's root, unless the file is under the workspace ``root``: the
    script being run, or a helper beside it, is ``<script>``, as is any other
    file outside a package. A non-path (``<frozen importlib._bootstrap>``) becomes its
    bracketed first word, or ``<unknown>``.
    """
    raw = str(filename or "").strip()
    bracketed = _BRACKETED_RE.match(raw)
    if bracketed:
        return "<%s>" % bracketed.group(1)
    if not raw:
        return UNKNOWN
    p = Path(raw)
    if not p.is_absolute():
        p = (root or Path.cwd()) / p
    path = str(p).replace("\\", "/")
    for regex in (_SITE_RE, _STDLIB_RE):
        if regex.match(path):
            return _dotted(regex.sub("", path, count=1)) or SCRIPT
    # A workspace file is a script even when a folder in it shares a PyAuto
    # package's name (a ``scripts/autofit/`` chapter is not autofit).
    ws = str(root or Path.cwd()).replace("\\", "/").rstrip("/")
    if ws and path.startswith(ws + "/"):
        return SCRIPT
    parts = path.split("/")
    for i, part in enumerate(parts[:-1]):
        if part in FIRST_PARTY_PACKAGES:
            dotted = _dotted("/".join(parts[i:]))
            if dotted:
                return dotted
    return SCRIPT


def origin(module: str) -> str:
    """``first_party`` (a PyAuto package or a workspace script) or not."""
    module = str(module or "")
    if module == SCRIPT:
        return "first_party"
    if module.startswith("<"):
        return "third_party"
    top = module.split(".", 1)[0]
    if top in FIRST_PARTY_PACKAGES or top.startswith("test_auto"):
        return "first_party"
    return "third_party"


def _relative(path: str, root: Path) -> str:
    p = Path(path)
    if not p.is_absolute():
        return str(p)
    try:
        return str(p.relative_to(root))
    except ValueError:
        return str(p)


# --- records ------------------------------------------------------------------

def records_for(repo: str, entry: str, warnings: Iterable[dict],
                root: Optional[Path] = None) -> List[dict]:
    """One script's parsed warnings as ``cli_noise/1`` rows, counted.

    ``entry`` is the workspace-relative script path: it stands where the unit
    plugin writes ``first_nodeid``.
    """
    root = root or Path.cwd()
    rows: dict = {}
    for w in warnings:
        raw = str(w.get("message") or "")
        first = raw.strip().splitlines()[0].strip() if raw.strip() else ""
        path = None
        if w.get("kind") == "log":
            warncls = str(w.get("category") or "log.WARNING")
            module = str(w.get("logger") or "root")
            kind = "log"
        else:
            warncls = str(w.get("category") or "Warning")
            module = module_of(str(w.get("filename") or ""), root)
            kind = "warning"
            if module == SCRIPT:
                path = "%s:%s" % (_relative(str(w.get("filename") or ""), root),
                                  w.get("lineno", ""))
        key = "noise:%s:%s:%s:%s" % (repo or "unknown", warncls, module, first)
        row = rows.get(key)
        if row is not None:
            row["count"] += 1
            continue
        if len(rows) >= MAX_PER_SCRIPT:
            continue
        row = {
            "key": key, "kind": kind, "repo": repo, "warncls": warncls,
            "module": module, "msg": first, "raw_example": raw.strip()[:RAW_MAX],
            "count": 1, "first_nodeid": entry, "origin": origin(module),
        }
        if path is not None:
            row["path"] = path
        rows[key] = row
    return list(rows.values())


def aggregate(by_script: dict) -> List[dict]:
    """Fold per-script rows into one row per key, counts summed.

    ``first_nodeid`` / ``path`` / ``raw_example`` are the first script's (in
    sorted script order, so the file is deterministic).
    """
    out: dict = {}
    for entry in sorted(by_script):
        for row in by_script[entry] or []:
            if not isinstance(row, dict) or "key" not in row:
                continue
            have = out.get(row["key"])
            if have is None:
                if len(out) >= MAX_RECORDS:
                    continue
                out[row["key"]] = dict(row)
            else:
                have["count"] += int(row.get("count") or 1)
    return sorted(out.values(), key=lambda r: r["key"])


def payload(repo: str, by_script: dict, errors: List[str]) -> dict:
    out = {
        "schema": SCHEMA,
        "repo": repo,
        "python": "%d.%d" % sys.version_info[:2],
        "at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "records": aggregate(by_script),
        # The per-script rows the aggregate is folded from. Heart ignores this
        # key; the runner reads it back so a second leg (or a re-run of one)
        # writing into the same report dir merges by script rather than
        # double-counting.
        "scripts": {k: by_script[k] for k in sorted(by_script)},
    }
    if errors:
        out["error"] = errors[0]
        out["errors"] = len(errors)
    return out


def write(output_dir: Path, repo: str, mine: dict, errors: List[str]) -> Path:
    """Merge this leg's per-script rows into ``<output_dir>/cli_noise.json``.

    Scripts this leg ran replace their earlier rows; other scripts' rows (a
    different leg's) are kept. An unreadable or foreign file is replaced.
    """
    path = Path(output_dir) / FILENAME
    by_script: dict = {}
    prior_error = None
    if path.exists():
        try:
            existing = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeError):
            existing = None
        if isinstance(existing, dict) and existing.get("schema") == SCHEMA:
            scripts = existing.get("scripts")
            if isinstance(scripts, dict):
                by_script.update(
                    {k: v for k, v in scripts.items() if isinstance(v, list)})
            prior_error = existing.get("error")
    by_script.update(mine)
    if not errors and prior_error:
        errors = [str(prior_error)]
    path.write_text(json.dumps(payload(repo, by_script, errors), indent=1,
                               sort_keys=True) + "\n", encoding="utf-8")
    return path

