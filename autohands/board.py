"""autohands/board.py — the PyAutoHands Dashboard.

A phone-readable record of **what the Hands shipped**: the released library
versions (from git tags — the authoritative record; version stamps are
build-tree-only and never committed), their PyPI liveness, the release train's
recent runs, and the nightly driver's outcomes. The check-in prompt is the
entry point for release work; a failed train run retains its targeted bug prompt.

**Boundary.** Hands is a pure executor, so this board is a *past-tense record
of execution* — never a verdict, a score, or a gate. "Is it safe to release?"
lives with the Heart, whose board this page links.

**Shape.** ``collect()`` is the only I/O (GitHub REST via ``gh api`` + the
PyPI JSON API) and degrades per-section: a source that cannot be fetched
renders as "unavailable", never as fabricated data. ``render(snapshot, fmt)``
is pure — ``fmt = md | md-brief | html | json | badge | state`` — mirroring the
Heart's ``dashboard.py`` (one renderer, many surfaces). The GitHub owner is
derived from ``git remote`` and the library set from
``config/workspaces.yaml`` — organ code carries no instance facts (the
tenant firewall).

**Local validation runs.** ``run_logs/`` (``run_all.py``'s history) is
gitignored and machine-local, so the published board cannot see it.
``--publish-local-runs`` distills it into the committed
``state/local_runs.json``, which ``collect()`` reads back: counts only, each run
stamped with its age and dropped once older than ``LOCAL_RUNS_FRESH_DAYS``.

Published by ``.github/workflows/release_board.yml``: the Pages page +
``badge.json`` + ``state.json`` (the organ-cockpit feed, contract v1 owned by
the Brain) after every "PyAuto Release" run and daily, plus the README
strip between the ``hands:begin/end`` markers.

Usage:
    python -m autohands.board --collect snapshot.json   # gather, write, exit
    python -m autohands.board --publish-local-runs [OUT]  # distill run_logs/, write, exit
    python -m autohands.board [--snapshot F] --md|--md-brief|--html|--json|--badge|--state
"""

from __future__ import annotations

import datetime
import html as _html
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

try:  # `python -m autohands.board`
    from autohands import _workspace
except ImportError:  # imported flat, with autohands/ itself on sys.path
    import _workspace

HANDS_HOME = Path(__file__).resolve().parents[1]

# The family look lives once, in the Brain (``board/_theme.py``): the
# stylesheet, the hero that redraws this organ's logo as a mark, and the
# cross-board footer. Imported rather than copied, so the look moves for the
# whole family at once — release_board.yml checks PyAutoBrain out beside this
# repo, and a local run finds the sibling checkout the way the other PyAuto
# tools resolve each other.
BOARD_KEY = "hands"  # this board's entry in the Brain's palette table


def _workspace_root() -> Path:
    """Where the sibling PyAuto checkouts live — via `autohands/_workspace.py`.

    The workspace directory's own name is an instance fact, so it is never
    written here; neither is the `$HOME`-relative path this used to fall back
    to. That fallback named the directory ABOVE the workspace, so `_workspace_root() /
    "PyAutoBrain"` pointed at a path that has never existed — masked only
    because `theme()` tries it last, after the sibling checkout that answers.
    `$PYAUTO_ROOT` still wins, as the resolver's first rule.
    """
    return _workspace.workspace_root()


def theme():
    """The shared theme module, or a RuntimeError naming the fix.

    Only the html path needs it; ``--md``/``--badge``/``--json`` never call
    here, so the digest keeps working with no PyAutoBrain in reach.
    """
    for cand in (os.environ.get("PYAUTO_BRAIN"), HANDS_HOME / "PyAutoBrain",
                 HANDS_HOME.parent / "PyAutoBrain",
                 _workspace.repo_path(_workspace_root(), "PyAutoBrain")):
        if not cand:
            continue
        board = Path(cand) / "board"
        if (board / "_theme.py").is_file():
            if str(board) not in sys.path:
                sys.path.insert(0, str(board))
            import _theme
            return _theme
    raise RuntimeError(
        "the shared board theme (PyAutoBrain/board/_theme.py) is not in reach "
        "— check PyAutoBrain out beside this repo or set PYAUTO_BRAIN")
CONFIG_PATH = Path(__file__).resolve().parent / "config" / "workspaces.yaml"

SCHEMA_VERSION = 1
TRAIN_RUNS_SHOWN = 14
NIGHTLY_RUNS_SHOWN = 10

LOCAL_RUNS_FILE = HANDS_HOME / "state" / "local_runs.json"
LOCAL_RUNS_SCHEMA_VERSION = 1
LOCAL_RUNS_KEPT = 10
LOCAL_RUNS_FRESH_DAYS = 14
LOCAL_RUNS_AHEAD_DAYS = 1       # clock skew; a run dated later would never expire
LOCAL_RUN_TYPES = ("smoke", "release")
LOCAL_RUN_COUNTS = ("passed", "failed", "skipped", "timeout")

CHECKIN_PROMPT = (
    "Use the release skill and treat this chat as an ongoing place to manage {owner} "
    "release work. Read PyAutoHands/AGENTS.md and inspect current release-train, nightly, "
    "library and workspace evidence. Check freshness and distinguish verified outcomes from "
    "missing or unavailable information.\n\n"
    "When I give no particular direction, review what shipped, what is in progress, what "
    "failed and what is waiting on a decision. Summarize blockers and recommend the next "
    "useful steps, linking to supporting evidence.\n\n"
    "When I name a release, package, run or question, make that the main focus. Help me "
    "understand release status, investigate a failed build or publication, inspect validation "
    "results, prepare a release, or work through a rehearsal. Bring in related release "
    "dependencies where relevant; do not repeat the full board review on every follow-up.\n\n"
    "Distinguish preparation, rehearsal, validation and publication. Explain what the "
    "requested action will do and which prerequisites remain. Use Heart’s authoritative "
    "readiness evidence and preserve the Brain → Heart → Hands workflow.\n\n"
    "Carry clearly authorized release work through the existing procedures, retaining "
    "decisions and approvals already given in this conversation. Obtain the required human "
    "version choice and release approval before publication. Do not dispatch a release, "
    "publish packages, create release tags or merge merely because this check-in identifies "
    "them as next steps.\n\n"
    "Route implementation fixes through the development workflow, checking existing tasks and "
    "claims before creating overlapping work. After a failure, establish which stages "
    "completed and which remain before proposing recovery.\n\n"
    "After taking action, report what ran, what was produced or published, what verification "
    "showed and what remains unresolved. Stop at the session deliverable without scheduling "
    "background follow-up."
)


# --- identity (derived, never hardcoded — tenant firewall) -------------------
def _owner_repo() -> tuple[str, str]:
    """(owner, repo) from this checkout's origin URL (https or ssh)."""
    out = subprocess.run(
        ["git", "-C", str(HANDS_HOME), "remote", "get-url", "origin"],
        capture_output=True, text=True,
    ).stdout.strip()
    return parse_owner_repo(out)


def parse_owner_repo(url: str) -> tuple[str, str]:
    m = re.search(r"[:/]([^/:]+)/([^/]+?)(?:\.git)?/?$", url)
    if not m:
        return "", ""
    return m.group(1), m.group(2)


def _libraries() -> list[dict]:
    """The released library set from the declared config surface.

    ``package`` is the PyPI name: ``pypi`` where an entry declares one, else the
    import name.
    """
    import yaml

    cfg = yaml.safe_load(CONFIG_PATH.read_text()) or {}
    libs = cfg.get("libraries") or []
    return [
        {"name": str(l["name"]), "package": str(l.get("pypi") or l["package"])}
        for l in libs
        if isinstance(l, dict) and l.get("name") and l.get("package")
    ]


# --- collect (the only I/O) ---------------------------------------------------
def _gh_api(path: str) -> object:
    res = subprocess.run(["gh", "api", path], capture_output=True, text=True,
                         timeout=60)
    if res.returncode != 0:
        raise RuntimeError(res.stderr.strip().splitlines()[-1] if res.stderr else "gh api failed")
    return json.loads(res.stdout)


def _pypi_status(package: str, version: str) -> str:
    """'live' | 'yanked' | 'missing' for one released version on PyPI."""
    try:
        with urllib.request.urlopen(
            f"https://pypi.org/pypi/{package}/json", timeout=30
        ) as resp:
            data = json.load(resp)
    except (urllib.error.URLError, TimeoutError, ValueError) as e:
        raise RuntimeError(f"pypi {package}: {e}") from e
    files = (data.get("releases") or {}).get(version)
    if not files:
        return "missing"
    if all(f.get("yanked") for f in files):
        return "yanked"
    return "live"


# The release version scheme: YYYY.M.D.minor (+ optional .attempt). The tags
# API is NOT date-ordered, and the tagged commit's date is the last commit
# before the release, not the release itself — the version string is the
# authoritative ship date, so both come from parsing it.
_VERSION_RE = re.compile(r"^(\d{4})\.(\d{1,2})\.(\d{1,2})\.(\d+)(?:\.(\d+))?$")


def _version_key(tag_name: str) -> tuple | None:
    m = _VERSION_RE.match(tag_name)
    if not m:
        return None
    return tuple(int(g) if g else 0 for g in m.groups())


def version_date(version: str) -> str | None:
    """The ship date a YYYY.M.D.* version encodes, as ISO, else None."""
    key = _version_key(version)
    if not key:
        return None
    try:
        return datetime.date(key[0], key[1], key[2]).isoformat()
    except ValueError:
        return None


def _collect_library(owner: str, lib: dict) -> dict:
    name, package = lib["name"], lib["package"]
    entry = {"name": name, "package": package, "version": None, "date": None,
             "pypi": "unavailable", "tag_url": None}
    tags = _gh_api(f"repos/{owner}/{name}/tags?per_page=100")
    versioned = [(k, str(t["name"])) for t in tags or []
                 if (k := _version_key(str(t.get("name") or ""))) is not None]
    if not versioned:
        return entry
    _, version = max(versioned)
    entry["version"] = version
    entry["date"] = version_date(version)
    entry["tag_url"] = f"https://github.com/{owner}/{name}/releases/tag/{version}"
    try:
        entry["pypi"] = _pypi_status(package, version)
    except RuntimeError:
        entry["pypi"] = "unavailable"
    return entry


def _collect_runs(owner: str, repo: str, workflow: str, limit: int) -> list[dict]:
    data = _gh_api(
        f"repos/{owner}/{repo}/actions/workflows/{workflow}/runs?per_page={limit}"
    )
    runs = []
    for r in data.get("workflow_runs") or []:
        created = str(r.get("created_at") or "")
        updated = str(r.get("updated_at") or "")
        # run_started_at restarts on re-attempts, so the duration stays the
        # attempt's own, not created→updated across a multi-day gap.
        started = str(r.get("run_started_at") or created)
        duration = None
        t0, t1 = _parse_ts(started), _parse_ts(updated)
        if t0 and t1:
            duration = int((t1 - t0).total_seconds())
        runs.append({
            "date": created,
            "status": str(r.get("status") or ""),
            "conclusion": str(r.get("conclusion") or ""),
            "event": str(r.get("event") or ""),
            "attempt": int(r.get("run_attempt") or 1),
            "duration_s": duration,
            "url": str(r.get("html_url") or ""),
        })
    return runs


# --- local validation runs (run_logs/ → the committed state/local_runs.json) ---
def _counts(raw: object) -> dict:
    raw = raw if isinstance(raw, dict) else {}
    return {k: v if type(v := raw.get(k)) is int and v >= 0 else 0
            for k in LOCAL_RUN_COUNTS}


def _public_run(row: object, projects: set[str]) -> dict | None:
    """One run, rebuilt from values this repo already publishes, or None.

    The file is committed to a public repo, so nothing is scrubbed out of a
    free string: no free string is carried. A run is a parsed timestamp, a
    known run type, known project names and integers; any other run type or
    project name (a path, a user or a host name) becomes ``other``."""
    row = row if isinstance(row, dict) else {}
    try:
        at = datetime.datetime.strptime(
            str(row.get("timestamp")), "%Y-%m-%dT%H-%M-%SZ")
    except ValueError:
        return None
    per_project: dict = {}
    raw = row.get("per_project")
    for name, counts in (raw if isinstance(raw, dict) else {}).items():
        total = per_project.setdefault(name if name in projects else "other", _counts({}))
        for key, n in _counts(counts).items():
            total[key] += n
    kind = row.get("run_type")
    return {"timestamp": at.strftime("%Y-%m-%dT%H-%M-%SZ"),
            "run_type": kind if kind in LOCAL_RUN_TYPES else "other",
            **_counts(row), "per_project": per_project}


def _known_projects() -> set[str]:
    """The project labels in ``config/workspaces.yaml``'s run matrix."""
    import yaml

    matrix = (yaml.safe_load(CONFIG_PATH.read_text()) or {}).get("run_all") or {}
    return set(matrix) | {spec["report"] for spec in matrix.values()}


def _public_runs(rows: list) -> list[dict]:
    known = _known_projects()
    latest = (datetime.datetime.now(datetime.timezone.utc)
              + datetime.timedelta(days=LOCAL_RUNS_AHEAD_DAYS)).strftime("%Y-%m-%dT%H-%M-%SZ")
    runs = [r for r in (_public_run(row, known) for row in rows)
            if r and r["timestamp"] <= latest]
    return sorted(runs, key=lambda r: r["timestamp"], reverse=True)[:LOCAL_RUNS_KEPT]


def _run_all():
    """The run-log writer (the module this one is imported beside)."""
    try:
        from autohands import run_all
    except ImportError:
        import run_all
    return run_all


def distill_local_runs(base: Path | None = None) -> dict:
    """The newest runs under ``run_logs/``, as the committed document."""
    run_all = _run_all()
    base = Path(base) if base else run_all.RESULTS_BASE
    rows = []
    for run_dir in sorted((base / "runs").glob("*/*/*/*")):
        if not run_dir.is_dir():
            continue
        try:   # the rows `run_logs/index.md` is written from
            rows.append(run_all._read_run_summary(run_dir))
        except (AttributeError, TypeError):
            print(f"skipped {run_dir.name}: its report.json is not in the expected shape",
                  file=sys.stderr)
    return {"schema_version": LOCAL_RUNS_SCHEMA_VERSION, "runs": _public_runs(rows)}


def _load_local_runs(path: Path | None = None) -> list[dict]:
    """The committed runs, through the same allowlist; [] when none published."""
    path = path or LOCAL_RUNS_FILE
    if not path.is_file():
        return []
    doc = json.loads(path.read_text())
    rows = doc.get("runs") if isinstance(doc, dict) else None
    if not isinstance(rows, list):
        raise ValueError(f"{path.name} holds no runs list")
    return _public_runs(rows)


def _run_ts(run: dict) -> str:
    """The run's directory timestamp (``T12-30-00Z``) as ISO 8601."""
    day, _, clock = str(run.get("timestamp")).partition("T")
    return f"{day}T{clock.replace('-', ':')}"


def _local_runs(snapshot: dict, now: datetime.datetime | None = None) -> tuple[list[dict], str]:
    """(the runs still fresh, what to say when there are none)."""
    runs = snapshot.get("local_runs") or []
    now = now or datetime.datetime.now(datetime.timezone.utc)
    limit = datetime.timedelta(days=LOCAL_RUNS_FRESH_DAYS)
    fresh = [r for r in runs if (t := _parse_ts(_run_ts(r))) and now - t <= limit]
    if fresh:
        return fresh, ""
    if runs:
        return [], (f"expired: the newest published local run is {_age(_run_ts(runs[0]), now)} "
                    f"(shown for {LOCAL_RUNS_FRESH_DAYS} days)")
    return [], "none published"


def _project_counts(run: dict) -> str:
    return "; ".join(f"{name} " + "/".join(str(c.get(k, 0)) for k in LOCAL_RUN_COUNTS)
                     for name, c in sorted((run.get("per_project") or {}).items()))


def collect() -> dict:
    """Gather the snapshot. Degrades per-section; never raises."""
    owner, repo = _owner_repo()
    snapshot: dict = {
        "schema_version": SCHEMA_VERSION,
        "generated": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "owner": owner,
        "repo": repo,
        "libraries": [],
        "train": [],
        "nightly": [],
        "local_runs": [],
        "errors": [],
    }
    try:
        snapshot["local_runs"] = _load_local_runs()
    except (OSError, ValueError) as e:
        snapshot["errors"].append(f"local runs: {e}")
    if not owner:
        snapshot["errors"].append("could not derive owner from git remote")
        return snapshot
    for lib in _libraries():
        try:
            snapshot["libraries"].append(_collect_library(owner, lib))
        except (RuntimeError, ValueError, KeyError) as e:
            snapshot["errors"].append(f"library {lib['name']}: {e}")
    try:
        snapshot["train"] = _collect_runs(owner, repo, "release.yml",
                                          TRAIN_RUNS_SHOWN)
    except (RuntimeError, ValueError) as e:
        snapshot["errors"].append(f"release runs: {e}")
    try:
        snapshot["nightly"] = _collect_runs(owner, "PyAutoBrain",
                                            "nightly-release.yml",
                                            NIGHTLY_RUNS_SHOWN)
    except (RuntimeError, ValueError) as e:
        snapshot["errors"].append(f"nightly runs: {e}")
    return snapshot


# --- pure helpers -------------------------------------------------------------
def _parse_ts(ts: object) -> datetime.datetime | None:
    try:
        t = datetime.datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return t.replace(tzinfo=datetime.timezone.utc) if t.tzinfo is None else t


def _age(ts: object, now: datetime.datetime | None = None) -> str:
    t = _parse_ts(ts)
    if t is None:
        return "unknown"
    ref = now or datetime.datetime.now(datetime.timezone.utc)
    s = (ref - t).total_seconds()
    if s < 3600:
        return f"{max(0, int(s // 60))}m ago"
    if s < 86400:
        return f"{int(s // 3600)}h ago"
    return f"{int(s // 86400)}d ago"


def _day(ts: object) -> str:
    t = _parse_ts(ts)
    return t.strftime("%Y-%m-%d") if t else "?"


def _dur(seconds: object) -> str:
    if not isinstance(seconds, int) or seconds < 0:
        return "?"
    return f"{seconds // 60}m{seconds % 60:02d}s"


def pages_url(snapshot: dict) -> str:
    owner = str(snapshot.get("owner") or "").lower()
    repo = snapshot.get("repo") or ""
    return f"https://{owner}.github.io/{repo}/" if owner and repo else ""


def _heart_board_url(snapshot: dict) -> str:
    owner = str(snapshot.get("owner") or "").lower()
    return f"https://{owner}.github.io/PyAutoHeart/" if owner else ""


# The one-tap board family — the cross-board footer nav every board carries,
# each board skipping its own entry.
#
# Membership and order are NOT decided here: they live once, in the Brain's
# `config/policy.yaml` `board: boards:`, and `_theme.board_links` is the read.
# This file used to keep its own tuple, written before the Cortex had a board
# — so this footer was short a chip and out of the family's order, and nothing
# noticed. The tuple below survives only as the fallback for an older
# PyAutoBrain checkout whose theme predates the helper; it is deliberately the
# old list, because a fallback that guessed at the current one would drift the
# same way. Owner still comes from the snapshot, so no instance name lives
# here beyond the family's repo identities.
BOARD_FAMILY = (("mind", "PyAutoMind"), ("brain", "PyAutoBrain"),
                ("heart", "PyAutoHeart"), ("memory", "PyAutoMemory"),
                ("organism", "PyAutoScientist"))


def _boards_nav(snapshot: dict) -> str:
    """The cross-board footer — one chip per sibling, each in its own organ's
    colour (the theme owns the chip palette AND the family's membership; this
    board owns only its owner and which page it is)."""
    owner = str(snapshot.get("owner") or "").lower()
    if not owner:
        return ""
    t_ = theme()
    base = f"https://{owner}.github.io"
    links = getattr(t_, "board_links", None)
    links = (links(base, BOARD_KEY) if links else
             {key: f"{base}/{repo}/" for key, repo in BOARD_FAMILY})
    return t_.boards_footer(links, BOARD_KEY)


def _latest(snapshot: dict) -> dict | None:
    """The headline: the newest released version across the library set."""
    libs = [(k, i, l) for i, l in enumerate(snapshot.get("libraries") or [])
            if (k := _version_key(str(l.get("version") or ""))) is not None]
    if not libs:
        return None
    return max(libs)[2]


def _last_train(snapshot: dict) -> dict | None:
    for r in snapshot.get("train") or []:
        if r.get("status") == "completed":
            return r
    return None


def _bug_prompt(snapshot: dict, run: dict, workflow: str | None = None) -> str:
    """The copyable Use the bug skill. payload for a failed run. ``workflow`` names where the
    run lives; the default is this repo's release train, the nightly driver
    passes its own so the prompt never points a fix at the wrong workflow."""
    where = workflow or f"{snapshot.get('repo') or 'release'} release.yml"
    return (f"Use the bug skill. Release train: {where} "
            f"run failed on {_day(run.get('date'))} — {run.get('url')}")


# --- renderers ----------------------------------------------------------------
def _render_md(snapshot: dict) -> str:
    lines = ["# PyAutoHands Dashboard", ""]
    latest = _latest(snapshot)
    if latest:
        lines.append(f"**Latest release:** `{latest['version']}` "
                     f"({_day(latest.get('date'))}, {_age(latest.get('date'))})")
    else:
        lines.append("**Latest release:** unavailable")
    lines.append("")
    lines += ["| Library | Version | Shipped | PyPI |", "|---|---|---|---|"]
    for l in snapshot.get("libraries") or []:
        ver = f"[{l['version']}]({l['tag_url']})" if l.get("tag_url") else (l.get("version") or "?")
        lines.append(f"| {l['name']} | {ver} | {_day(l.get('date'))} | {l.get('pypi', '?')} |")
    if not snapshot.get("libraries"):
        lines.append("| _(library data unavailable)_ | | | |")
    lines += ["", "## Release train", ""]
    for r in (snapshot.get("train") or [])[:TRAIN_RUNS_SHOWN]:
        mark = ("✓" if r.get("conclusion") == "success"
                else "✗" if r.get("conclusion") else "…")
        lines.append(f"- {mark} [{_day(r.get('date'))}]({r.get('url')}) "
                     f"{r.get('conclusion') or r.get('status')} ({_dur(r.get('duration_s'))})")
    if not snapshot.get("train"):
        lines.append("- _(run history unavailable)_")
    lines += ["", "## Local validation runs", ""]
    runs, why = _local_runs(snapshot)
    if runs:
        lines += ["Run by hand on a developer machine; counts are "
                  "passed/failed/skipped/timeout.", "",
                  "| Run | Type | Passed | Failed | Skipped | Timeout | Per project |",
                  "|---|---|---|---|---|---|---|"]
        lines += [f"| {_day(_run_ts(r))} ({_age(_run_ts(r))}) | {r['run_type']} | "
                  + " | ".join(str(r[k]) for k in LOCAL_RUN_COUNTS)
                  + f" | {_project_counts(r)} |" for r in runs]
    else:
        lines.append(f"- _({why})_")
    if snapshot.get("errors"):
        lines += ["", "_Sections unavailable this render: "
                  + "; ".join(snapshot["errors"]) + "_"]
    url = pages_url(snapshot)
    if url:
        lines += ["", f"[Dashboard]({url}) · [PyAutoHeart Dashboard]({_heart_board_url(snapshot)})"]
    return "\n".join(lines)


def _render_md_brief(snapshot: dict) -> str:
    """The README strip: one line, no heading (the README supplies it)."""
    latest = _latest(snapshot)
    last = _last_train(snapshot)
    bits = []
    if latest:
        bits.append(f"📦 **{latest['version']}** · shipped {_day(latest.get('date'))} "
                    f"({_age(latest.get('date'))})")
    else:
        bits.append("📦 latest release unavailable")
    if last:
        mark = "✓" if last.get("conclusion") == "success" else "✗"
        bits.append(f"last train run {mark} [{_day(last.get('date'))}]({last.get('url')})")
    url = pages_url(snapshot)
    if url:
        bits.append(f"[dashboard →]({url})")
    return " · ".join(bits)


def _copy_btn(payload: str, label: str = "copy") -> str:
    """A one-tap payload chip. The behaviour is the family's shared script
    (``_theme.JS``): a delegated click handler reading ``data-cmd``."""
    return (f"<button class='copy' type='button' "
            f"title='{_html.escape(label, quote=True)}' "
            f"data-cmd=\"{_html.escape(payload, quote=True)}\">\U0001f4cb</button>")


_PYPI_CLS = {"live": "ok", "yanked": "fail", "missing": "warn", "unavailable": "unobs"}


# The lede, and the page-specific shapes the shared sheet has no opinion on:
# the status dot each row carries and the version chips. Written against the
# theme's variables, so this board follows the family accent rather than
# setting a second palette.
_LEDE = ("What the Hands shipped — a record of execution, newest first. Tap "
         "\U0001f4cb to put a command on your clipboard for an AI assistant chat.")

_EXTRA_CSS = """
.chip{display:inline-block;background:var(--btn);border:1px solid var(--line);
 border-radius:999px;padding:.15rem .6rem;margin:.15rem .2rem 0 0;
 font-size:.85rem;white-space:nowrap}
table.recent td.dot{width:10px;padding-right:0}
table.recent td.dot::before{content:"";display:inline-block;width:10px;
 height:10px;border-radius:50%;margin-top:.35rem;background:var(--muted)}
tr.ok td.dot::before{background:var(--ok)}
tr.warn td.dot::before{background:var(--warn)}
tr.fail td.dot::before{background:var(--bad)}
table.recent td.name{font-weight:600;white-space:nowrap}
.ndot{display:inline-block;width:12px;height:12px;border-radius:50%;
 margin-right:.25rem;background:var(--muted)}
.ndot.ok{background:var(--ok)}
.ndot.fail{background:var(--bad)}
.errors{margin-top:1.2rem}
footer{margin-top:2rem;color:var(--muted);font-size:.82em}
"""


def _render_html(snapshot: dict) -> str:
    t_ = theme()
    latest = _latest(snapshot)
    head = (f"{_html.escape(latest['version'])}" if latest else "unavailable")
    head_age = _age(latest.get("date")) if latest else ""
    lib_rows = []
    for l in snapshot.get("libraries") or []:
        cls = _PYPI_CLS.get(str(l.get("pypi")), "unobs")
        ver = (f"<a href=\"{_html.escape(str(l.get('tag_url')), quote=True)}\">"
               f"{_html.escape(str(l.get('version')))}</a>"
               if l.get("tag_url") else "?")
        lib_rows.append(
            f"<tr class='{cls}'><td class='dot'></td>"
            f"<td class='name'>{_html.escape(l['name'])}</td>"
            f"<td>{ver}</td><td>{_day(l.get('date'))}</td>"
            f"<td>{_html.escape(str(l.get('pypi')))}</td></tr>"
        )
    if not lib_rows:
        lib_rows.append("<tr class='unobs'><td class='dot'></td>"
                        "<td class='name'>libraries</td>"
                        "<td colspan='3'>unavailable this render</td></tr>")
    train_rows = []
    for r in (snapshot.get("train") or [])[:TRAIN_RUNS_SHOWN]:
        ok = r.get("conclusion") == "success"
        cls = "ok" if ok else ("unobs" if not r.get("conclusion") else "fail")
        cell = (f"<a href=\"{_html.escape(str(r.get('url')), quote=True)}\">"
                f"{_day(r.get('date'))}</a> {_html.escape(r.get('conclusion') or r.get('status') or '?')}"
                f" <span class='meta'>({_dur(r.get('duration_s'))})</span>")
        if not ok and r.get("conclusion"):
            cell += " " + _copy_btn(_bug_prompt(snapshot, r),
                                    "copy a fix prompt for an AI assistant chat")
        train_rows.append(f"<tr class='{cls}'><td class='dot'></td>"
                          f"<td colspan='4'>{cell}</td></tr>")
    if not train_rows:
        train_rows.append("<tr class='unobs'><td class='dot'></td>"
                          "<td colspan='4'>run history unavailable this render</td></tr>")
    nightly = ""
    if snapshot.get("nightly"):
        dots = " ".join(
            f"<a class='ndot {('ok' if n.get('conclusion') == 'success' else 'fail')}' "
            f"href=\"{_html.escape(str(n.get('url')), quote=True)}\" "
            f"title='{_day(n.get('date'))}'></a>"
            for n in snapshot["nightly"][:NIGHTLY_RUNS_SHOWN]
        )
        nightly = (f"<p class='meta'>nightly driver, newest first: "
                   f"<span class='strip'>{dots}</span></p>")
    runs, why = _local_runs(snapshot)
    run_rows = [
        f"<tr class='{'fail' if r['failed'] or r['timeout'] else 'ok'}'><td class='dot'></td>"
        f"<td class='name'>{_day(_run_ts(r))}</td>"
        f"<td>{_html.escape(r['run_type'])} <span class='meta'>({_age(_run_ts(r))})</span></td>"
        f"<td>{', '.join(f'{r[k]} {k}' for k in LOCAL_RUN_COUNTS)}</td>"
        f"<td class='meta'>{_html.escape(_project_counts(r))}</td></tr>"
        for r in runs] or [f"<tr class='unobs'><td class='dot'></td>"
                           f"<td colspan='4'>{_html.escape(why)}</td></tr>"]
    errors = ""
    if snapshot.get("errors"):
        items = "".join(f"<li>{_html.escape(e)}</li>" for e in snapshot["errors"])
        errors = (f"<div class='errors'><p class='meta'>unavailable this "
                  f"render:</p><ul class='meta'>{items}</ul></div>")
    hero = t_.hero(BOARD_KEY, "Dashboard", _LEDE, navigation=[
        {"href": "#libraries", "label": "Libraries",
         "count": len(snapshot["libraries"]) if snapshot.get("libraries") is not None and not snapshot.get("errors") else None},
        {"href": "#release-train", "label": "Release train",
         "count": len(snapshot["train"][:TRAIN_RUNS_SHOWN]) if snapshot.get("train") is not None and not snapshot.get("errors") else None},
        {"href": "#local-runs", "label": "Local runs", "count": len(runs) or None},
    ])
    # The way back from the Pages board to the repository front door; owner
    # and repo come from the snapshot (the git remote), so nothing is
    # hardcoded and the segment drops out when the origin is unknown.
    gh_owner, gh_repo = snapshot.get("owner"), snapshot.get("repo")
    work_links = ([{"label": gh_repo, "href": f"https://github.com/{gh_owner}/{gh_repo}"}]
                  if gh_owner and gh_repo else [])
    panel = t_.orchestration_panel(
        "hands", "", "", CHECKIN_PROMPT.format(owner=gh_owner or "the organism’s"),
        work_links=work_links, organ="hands",
        refreshed_at=snapshot.get("generated") if not snapshot.get("errors") else None,
        refresh_url=(f"https://github.com/{gh_owner}/{gh_repo}/actions/workflows/release_board.yml"
                     if gh_owner and gh_repo else None))
    return t_.section_layout(f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>PyAutoHands Dashboard</title>
<style>{t_.css(BOARD_KEY)}{_EXTRA_CSS}</style>
</head>
<body>
{hero}
{panel}
<p class="verdict"><b>{head}</b><span class="muted">{head_age}</span></p>
<p><a href="dashboard.md">markdown version</a></p>
<h2 id="libraries">Libraries</h2>
<table class="recent">{''.join(lib_rows)}</table>
<h2 id="release-train">Release train</h2>
<table class="recent">{''.join(train_rows)}</table>
{nightly}
<h2 id="local-runs">Local validation runs</h2>
<p class="meta">Run by hand on a developer machine; per project, counts are
passed/failed/skipped/timeout.</p>
<table class="recent">{''.join(run_rows)}</table>
{errors}
{_boards_nav(snapshot)}
<footer>Rendered by <code>autohands/board.py</code> from the GitHub + PyPI
APIs · generated {_html.escape(str(snapshot.get('generated') or '?'))}.</footer>
<script>{t_.JS}</script>
</body></html>
""")


def badge_endpoint(snapshot: dict) -> dict:
    latest = _latest(snapshot)
    if not latest:
        return {"schemaVersion": 1, "label": "released",
                "message": "unknown", "color": "lightgrey"}
    return {"schemaVersion": 1, "label": "released",
            "message": f"{latest['version']} · {_age(latest.get('date'))}",
            "color": "blue"}


# --- the organ-cockpit feed (PyAutoBrain#416) --------------------------------
# One small, schema-pinned document per organ that the Brain's cockpit polls
# (``state.json`` on Pages). It is a PROJECTION of the same snapshot every other
# surface renders, so the cockpit can never disagree with this board; the
# contract (v1) is owned by the Brain (``board/state_schema.json``) and the
# Hands only emit it — never importing the Brain to do so (the validator runs
# in release_board.yml, against the published file).
STATE_SCHEMA_VERSION = 1
STATE_STATUSES = ("green", "yellow", "red", "stale", "grey")
_STATE_TEXT_MAX = 160
# GitHub conclusions that mean the run did not do its job. "cancelled" is left
# out on purpose: a superseded/cancelled train run is a human decision, not a
# failed execution.
_FAILED_CONCLUSIONS = ("failure", "timed_out", "startup_failure")
_NIGHTLY_WORKFLOW = "PyAutoBrain nightly-release.yml"
# The contract needs a non-empty pages_url, and with no owner in the snapshot
# (git remote unreadable) the absolute URL cannot be derived — and must not be
# hardcoded (tenant firewall). state.json is published beside index.html, so
# the relative board page is still a correct link from where the feed lives.
_PAGES_FALLBACK = "./"


def _iso_z(ts: object) -> str:
    """``ts`` as ISO-8601 UTC with a ``Z`` suffix, whole seconds.

    ``collect()`` stamps ``datetime.now(utc).isoformat()`` (``+00:00`` with
    microseconds) and a hand-written snapshot may be naive; the contract wants
    one clock across organs, so both normalise here. An unparseable or empty
    stamp becomes *now* — the moment the feed was written — rather than a
    string the validator would reject.
    """
    t = _parse_ts(ts) if ts else None
    if t is None:
        t = datetime.datetime.now(datetime.timezone.utc)
    return t.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _clip(text: object, limit: int = _STATE_TEXT_MAX) -> str:
    """One line, at most ``limit`` chars — the contract's row shape."""
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _failed(run: dict | None) -> bool:
    return bool(run) and run.get("conclusion") in _FAILED_CONCLUSIONS


def _in_flight(run: dict) -> bool:
    """Queued / in progress / waiting: anything not yet completed."""
    return bool(run.get("status")) and run.get("status") != "completed"


def _latest_nightly(snapshot: dict) -> dict | None:
    for r in snapshot.get("nightly") or []:
        if r.get("status") == "completed":
            return r
    return None


def to_state(snapshot: dict) -> dict:
    """The organ-cockpit feed (fmt='state'): contract v1 of PyAutoBrain#416.

    Status is read off the *current* outcome, not the whole history — an old
    failure a later success superseded is not something to act on:
      red    — the last completed train run, or the latest nightly driver run,
               failed (observed failure outranks everything, even missing
               library data);
      grey   — no released version could be read: nothing observed is
               "unknown", never "fine";
      yellow — a section could not be collected, or a train run is in flight;
      green  — otherwise.
    The headline is the badge message (``<version> · <age>``), prefixed with
    the state word when not green. Items are the rows that ask something of a
    human: failed runs (with their Use the bug skill. prompt), in-flight runs, and each
    collection error.
    """
    latest = _latest(snapshot)
    last_train = _last_train(snapshot)
    last_nightly = _latest_nightly(snapshot)
    errors = [e for e in snapshot.get("errors") or [] if str(e).strip()]
    in_flight = [r for r in snapshot.get("train") or [] if _in_flight(r)]

    items: list[dict] = []
    if _failed(last_train):
        items.append({
            "severity": "red",
            "text": _clip(f"release train failed on {_day(last_train.get('date'))}"
                          f" ({last_train.get('conclusion')})"),
            "url": last_train.get("url") or None,
            "prompt": _bug_prompt(snapshot, last_train),
        })
    if _failed(last_nightly):
        items.append({
            "severity": "red",
            "text": _clip(f"nightly driver failed on {_day(last_nightly.get('date'))}"
                          f" ({last_nightly.get('conclusion')})"),
            "url": last_nightly.get("url") or None,
            "prompt": _bug_prompt(snapshot, last_nightly, _NIGHTLY_WORKFLOW),
        })
    for r in in_flight:
        items.append({
            "severity": "yellow",
            "text": _clip(f"release train {r.get('status')} since {_day(r.get('date'))}"),
            "url": r.get("url") or None,
            "prompt": None,
        })
    items += [{"severity": "info", "text": _clip(f"unavailable this render: {e}"),
               "url": None, "prompt": None} for e in errors]

    if _failed(last_train) or _failed(last_nightly):
        status = "red"
        what = ("release failed" if _failed(last_train)
                else "nightly driver failed")
    elif latest is None:
        status, what = "grey", "no released version observed"
    elif in_flight:
        status, what = "yellow", "release in progress"
    elif errors:
        status, what = "yellow", f"{len(errors)} section(s) unavailable"
    else:
        status, what = "green", ""
    message = badge_endpoint(snapshot)["message"] if latest else ""
    if status == "green":
        headline = message
    else:
        headline = " · ".join(b for b in (f"{status.upper()} — {what}", message) if b)
    return {
        "schema_version": STATE_SCHEMA_VERSION,
        "organ": BOARD_KEY,
        "repo": snapshot.get("repo") or "PyAutoHands",
        "status": status,
        "headline": _clip(headline),
        "updated": _iso_z(snapshot.get("generated")),
        "pages_url": pages_url(snapshot) or _PAGES_FALLBACK,
        "items": items,
    }


def render(snapshot: dict, fmt: str = "md") -> str:
    if fmt == "md":
        return _render_md(snapshot)
    if fmt == "md-brief":
        return _render_md_brief(snapshot)
    if fmt == "html":
        return _render_html(snapshot)
    if fmt == "json":
        return json.dumps({**snapshot, "pages_url": pages_url(snapshot)},
                          indent=2, sort_keys=True)
    if fmt == "badge":
        return json.dumps(badge_endpoint(snapshot))
    if fmt == "state":
        return json.dumps(to_state(snapshot), indent=2)
    raise ValueError(f"unknown board fmt: {fmt!r}")


# --- CLI ----------------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    import argparse

    ap = argparse.ArgumentParser(prog="autohands board", description=__doc__)
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--md", action="store_true", help="markdown board (default)")
    g.add_argument("--md-brief", action="store_true", help="the README strip")
    g.add_argument("--html", action="store_true", help="the Pages page")
    g.add_argument("--json", action="store_true", help="the machine surface")
    g.add_argument("--badge", action="store_true", help="shields.io endpoint JSON")
    g.add_argument("--state", action="store_true",
                   help="the organ-cockpit state.json feed (PyAutoBrain#416 contract v1)")
    ap.add_argument("--collect", metavar="OUT", default=None,
                    help="collect a snapshot to OUT (json) and exit")
    ap.add_argument("--publish-local-runs", metavar="OUT", nargs="?", default=None,
                    const=str(LOCAL_RUNS_FILE),
                    help="distill run_logs/ to OUT (default: state/local_runs.json, "
                         "to commit by PR) and exit")
    ap.add_argument("--snapshot", metavar="F", default=None,
                    help="render from a previously collected snapshot file")
    ns = ap.parse_args(argv)

    if ns.collect:
        snap = collect()
        Path(ns.collect).write_text(json.dumps(snap, indent=2, sort_keys=True) + "\n")
        print(f"collected → {ns.collect} ({len(snap['libraries'])} libraries, "
              f"{len(snap['train'])} train runs, {len(snap['errors'])} error(s))",
              file=sys.stderr)
        return 0

    if ns.publish_local_runs:
        doc = distill_local_runs()
        if not doc["runs"]:
            print("no readable run under run_logs/ — nothing written", file=sys.stderr)
            return 2
        out = Path(ns.publish_local_runs)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(doc, indent=2, sort_keys=True) + "\n")
        print(f"distilled {len(doc['runs'])} run(s) → {out}; commit it by PR",
              file=sys.stderr)
        return 0

    snap = (json.loads(Path(ns.snapshot).read_text()) if ns.snapshot else collect())
    fmt = "md"
    for name, label in (("md", "md"), ("md_brief", "md-brief"),
                        ("html", "html"), ("json", "json"), ("badge", "badge"),
                        ("state", "state")):
        if getattr(ns, name):
            fmt = label
            break
    print(render(snap, fmt))
    return 0


if __name__ == "__main__":
    sys.exit(main())
