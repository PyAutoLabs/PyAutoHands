import ast
import datetime
import logging
import os
import re
import resource
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import traceback
import uuid
from pathlib import Path
from typing import List

TIMEOUT_SECS = int(os.environ.get("BUILD_SCRIPT_TIMEOUT", "300"))
BUILD_PATH = Path(__file__).parent

BUILD_PYTHON_INTERPRETER = os.environ.get("BUILD_PYTHON_INTERPRETER", "python3")

# Characters of captured child output kept from each stream when a run times
# out. A timed-out script is killed mid-flight, so its tail is the only clue to
# which block was executing — enough to name the block, not so much that a
# chatty script floods the report.
#
# One exception: a faulthandler dump (the stack `kill_group`'s SIGABRT exists to
# produce) is kept WHOLE and the cap applies only to the text before it. The cap
# used to swallow it — the dump's trailing `Extension modules:` list alone runs
# to ~1900 of these 2000 characters, so a hang's own stack was written and then
# cut (the delaunay.py timeout in the lens workspace-test repo, #287). That list is dropped; the frames are the
# evidence.
TIMEOUT_OUTPUT_TAIL_CHARS = 2000

# A faulthandler dump opens with one of these lines and runs to the end of the
# stream; its final paragraph is the loaded-extension list, which carries no
# diagnostic information.
_FAULTHANDLER_MARKER_RE = re.compile(
    r"^(?:Fatal Python error:|Current thread 0x)", re.MULTILINE
)
_EXTENSION_MODULES_RE = re.compile(r"^Extension modules:.*\Z", re.MULTILINE | re.DOTALL)


def _split_faulthandler_dump(text: str):
    """Split ``text`` into ``(text before any dump, the dump)``.

    Returns ``(text, "")`` when the stream carries no faulthandler dump.
    """
    match = _FAULTHANDLER_MARKER_RE.search(text)
    if match is None:
        return text, ""
    dump = _EXTENSION_MODULES_RE.sub("", text[match.start() :]).rstrip()
    return text[: match.start()].rstrip(), dump


def timeout_for(env=None) -> int:
    """Return the per-run timeout in seconds for a script or notebook.

    ``TIMEOUT_SECS`` is read once at import from the parent's own environment,
    so on its own it can only ever express ONE cap for a whole run. The
    per-script environment built by ``env_config.build_env_for_script`` is
    handed to the child, and a profile may set ``BUILD_SCRIPT_TIMEOUT`` on it
    for a matching pattern — but the ``run_capped(timeout=...)`` kill timer
    lives in the PARENT, so that value has no effect unless the parent reads it
    back out. This resolves it.

    Precedence (highest first):

    1. ``BUILD_SCRIPT_TIMEOUT`` on the per-script ``env`` (a profile override),
    2. ``TIMEOUT_SECS`` — the ambient/global value at import.

    A profile value deliberately wins over the ambient global. The alternative
    ("an explicitly supplied global always wins") is unimplementable here:
    ``run_all`` exports ``BUILD_SCRIPT_TIMEOUT`` unconditionally, even when 300
    was merely its CLI default, so the parent cannot tell an operator's
    deliberate cap from the default. Under that rule per-script budgets would
    work in CI (which does not go through ``run_all``) and be silently ignored
    locally — the exact silent-divergence class this function exists to remove.

    Malformed, zero or negative values fall back to ``TIMEOUT_SECS``: a bad
    profile entry must not disable the cap altogether.
    """
    if not env:
        return TIMEOUT_SECS
    raw = env.get("BUILD_SCRIPT_TIMEOUT")
    if raw is None:
        return TIMEOUT_SECS
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return TIMEOUT_SECS
    return value if value > 0 else TIMEOUT_SECS


def _timeout_output(e: subprocess.TimeoutExpired) -> str:
    """Render the tail of a timed-out child's captured output.

    ``subprocess.TimeoutExpired`` carries whatever was captured before the kill,
    but only when the call captured it (``capture_output``/``stdout=PIPE``);
    otherwise both attributes are None and the child wrote straight to the
    console. Streams may be bytes or str depending on ``text=``.

    A faulthandler dump is kept whole (minus its ``Extension modules:`` list)
    and only the text preceding it is capped, so the stack the SIGABRT was sent
    to obtain survives into the report. Without a dump the behaviour is the
    plain tail it has always been.
    """

    def cap(text: str) -> str:
        if len(text) > TIMEOUT_OUTPUT_TAIL_CHARS:
            return "...[truncated]...\n" + text[-TIMEOUT_OUTPUT_TAIL_CHARS:]
        return text

    def tail(stream) -> str:
        if not stream:
            return ""
        if isinstance(stream, bytes):
            stream = stream.decode("utf-8", errors="replace")
        stream = stream.strip()
        before, dump = _split_faulthandler_dump(stream)
        if not dump:
            return cap(stream)
        before = cap(before)
        return f"{before}\n{dump}" if before else dump

    parts = []
    for label, stream in (("stdout", e.stdout), ("stderr", e.stderr)):
        text = tail(stream)
        if text:
            parts.append(f"--- last {label} before timeout ---\n{text}")
    return "\n".join(parts)


# The SIGABRT below leaves the child dying of a core-dumping signal. Nothing
# here wants a core: the stack has already been written to stderr, and a
# multi-GB core per timed-out script would fill a runner's disk over a mega-run.
# Lowering a soft limit always succeeds, and children inherit it -- which covers
# the workspace runners' own `Popen` calls too, not just `run_capped`'s, since
# they import this module in the same process.
try:
    _soft, _hard = resource.getrlimit(resource.RLIMIT_CORE)
    resource.setrlimit(resource.RLIMIT_CORE, (0, _hard))
except (ValueError, OSError):  # pragma: no cover - platform without RLIMIT_CORE
    pass


# How long a script killed at its cap may spend writing its own traceback
# before the group is killed outright. Only ever spent on a run that has
# already burned its full cap, so it buys evidence at no cost to a healthy run.
ABORT_GRACE_SECS = 5.0


def kill_group(proc: subprocess.Popen, dump_traceback_first: bool = True) -> None:
    """Kill the child's whole process group, tolerating an already-dead one.

    Public (unprefixed) because the workspace `run_smoke.py` runners import it
    rather than each growing a copy.

    A capped script is SIGABRT'd first so it leaves a stack behind. SIGKILL
    cannot be caught, so a group killed outright says nothing about where it
    was -- and "where was it?" is the only question a hang poses. With
    `PYTHONFAULTHANDLER` set (`env_config.DIAGNOSTIC_ENV_DEFAULTS`), SIGABRT
    makes the interpreter dump every thread's Python stack to stderr before it
    dies. faulthandler's handler is C-level and does not take the GIL, so it
    reports even when the process is parked inside a C extension holding it,
    which is where a hung scientific script actually is.

    This is the general form of the narrow watchdog in the fit library's
    `jax_compile.py`, which can only cover the first JAX compile: that watchdog
    is disarmed the moment the compile returns, so a script that hangs later --
    as `imaging/jax_likelihood/mge_group.py` does, ~1780s after its compile
    finished -- produces no stack at all. See the `jax-compile-stall` epic in
    PyAutoMind for the investigation this came out of.

    `dump_traceback_first=False` skips the grace period for callers unwinding
    on an interrupt, where the user wants the process gone now and there is no
    failure to diagnose.

    The dump is best-effort by construction. Nothing drains the output pipe
    during the grace period, so a child whose pipe is already full cannot write
    its traceback and will not exit; the wait is bounded so that costs the
    grace period and nothing more.
    """
    try:
        pgid = os.getpgid(proc.pid)
    except (ProcessLookupError, PermissionError):  # pragma: no cover - race
        proc.kill()
        return

    if dump_traceback_first:
        try:
            # The direct child only, not the group: it is the script whose
            # stack is wanted, and aborting arbitrary grandchildren risks core
            # dumps from processes nobody is asking about.
            proc.send_signal(signal.SIGABRT)
        except (ProcessLookupError, PermissionError):  # pragma: no cover - race
            pass
        else:
            try:
                proc.wait(timeout=ABORT_GRACE_SECS)
            except subprocess.TimeoutExpired:
                pass

    try:
        os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):  # pragma: no cover - race
        proc.kill()


def run_capped(args, timeout, check=False, stdout=None, stderr=None,
               text=False, env=None, cwd=None) -> subprocess.CompletedProcess:
    """`subprocess.run`, but a timeout kills the child's whole process GROUP.

    A drop-in for the `subprocess.run(..., timeout=...)` calls this module used
    to make: same `TimeoutExpired` and `CalledProcessError`, carrying the same
    captured `output`/`stderr`, so every caller's handling is unchanged.

    The group is the point. `subprocess.run` kills only the direct child, so a
    grandchild -- a Popen'd helper, a multiprocessing worker, a compile server
    -- outlives the cap and keeps running, holding whatever memory and devices
    it had. Over a run of hundreds of scripts those accumulate against every
    script that follows. `start_new_session=True` puts the child in its own
    group, and killing the group takes its descendants with it.

    The same mechanism matters more for a runner that captures output without
    a cap at all: there the parent waits for the stdout pipe to reach EOF, and
    a grandchild holding that pipe open keeps the read blocked after the child
    itself has exited -- a script whose work has finished hangs the runner
    indefinitely. That shape is a workspace-side bug, not this module's, but
    the fix is this same group kill.
    """
    proc = subprocess.Popen(
        args,
        stdout=stdout,
        stderr=stderr,
        text=text,
        env=env,
        cwd=cwd,
        start_new_session=True,
    )
    try:
        output, errs = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        kill_group(proc)
        # The group is gone, so this drains whatever was buffered and returns.
        output, errs = proc.communicate()
        raise subprocess.TimeoutExpired(
            args, timeout, output=output, stderr=errs
        ) from None
    except BaseException:
        # Matches subprocess.run's context manager: never leave the child (or
        # its group) running when the caller is unwinding, e.g. on Ctrl-C.
        # No traceback dump here: an interrupt is not a failure to diagnose,
        # and making Ctrl-C wait out a grace period is its own small cruelty.
        kill_group(proc, dump_traceback_first=False)
        proc.wait()
        raise
    if check and proc.returncode != 0:
        raise subprocess.CalledProcessError(
            proc.returncode, args, output=output, stderr=errs
        )
    return subprocess.CompletedProcess(args, proc.returncode, output, errs)


NOTEBOOK_CONVERTER = "ipynb-py-convert"


def assistant_behind_origin(root):
    """
    How many commits the assistant checkout at ``root`` is behind its local
    ``origin/main`` ref, or None when that cannot be told (not a git checkout,
    no such ref). Reads local refs only — it never fetches.
    """
    try:
        result = subprocess.run(
            ["git", "-C", str(root), "rev-list", "--count", "HEAD..origin/main"],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    try:
        return int(result.stdout.strip())
    except ValueError:
        return None


def py_to_notebook(filename: Path):
    subprocess.run(
        ["python3", f"{BUILD_PATH}/add_notebook_quotes.py", filename, "temp.py"],
        check=True,
    )
    new_filename = filename.with_suffix(".ipynb")
    subprocess.run(
        [NOTEBOOK_CONVERTER, "temp.py", new_filename],
        check=True,
    )
    os.remove("temp.py")
    uncomment_jupyter_magic(new_filename)
    return new_filename


# Projects whose generated notebooks receive the Colab setup cell, mapped to
# the public package through which local users access ``setup_colab``. The keys
# must stay in sync with the `_PROJECTS` registry in PyAutoNerves's
# `autonerves/setup_colab.py`.
COLAB_PROJECTS = {
    "autofit": "autofit",
    "autogalaxy": "autogalaxy",
    "autolens": "autolens",
    "autocti": "autocti",
    "howtofit": "autofit",
    "howtogalaxy": "autogalaxy",
    "howtolens": "autolens",
}

COLAB_SETUP_MARKDOWN = """__Google Colab Setup__

Run this cell to install {name} and download the files needed for this notebook on Google Colab.
If you’re running locally or in HTML, it leaves your installation unchanged."""

def _colab_setup_config():
    """Read project names and entry points from the adopter-owned workspace config."""
    import yaml

    path = BUILD_PATH / "config" / "workspaces.yaml"
    return (yaml.safe_load(path.read_text()) or {})["colab_setup"]


_COLAB_SETUP = _colab_setup_config()
_COLAB_INTRO_NOTEBOOKS = {
    project: config["intro_url"] for project, config in _COLAB_SETUP.items()
}


def _colab_setup_markdown(notebook_path, project):
    """Introduce setup once; later examples link to their project's introduction."""
    path = Path(notebook_path)
    config = _COLAB_SETUP[project]
    introductory = path.stem == "start_here" or any(
        path.match(pattern) for pattern in config["intro_patterns"]
    )
    if introductory:
        return COLAB_SETUP_MARKDOWN.format(name=config["name"])
    return (
        "__Google Colab Setup__\n\nSet up Google Colab as in "
        f"[the introductory notebook]({_COLAB_INTRO_NOTEBOOKS[project]})."
    )


COLAB_SETUP_CODE = """try:
    import google.colab
except ImportError:
    from {package} import setup_colab as _setup_colab
else:
    import importlib
    import subprocess
    import sys

    subprocess.check_call(
        [sys.executable, "-m", "pip", "install", "autonerves", "--no-deps"]
    )
    _setup_colab = importlib.import_module("autonerves.setup_colab")

_setup_colab.setup("{project}")"""


def _compact_setup_cell(cell):
    """Use Colab's form view and Jupyter's collapsed input without hiding outputs."""
    source = "".join(cell["source"])
    title = '# @title Set up Google Colab { display-mode: "form" }\n'
    if not source.startswith(title):
        cell["source"] = (title + source).splitlines(keepends=True)
    metadata = cell.setdefault("metadata", {})
    metadata["cellView"] = "form"
    metadata.setdefault("jupyter", {})["source_hidden"] = True


def _expand_setup_cell(cell, project):
    """Recognize the maintained import/call or legacy bootstrap, never arbitrary code.

    Return a fresh bootstrap and optional science-code tail. Unknown custom setup
    is left untouched rather than changing its meaning or hiding science code.
    """
    source = "".join(cell.get("source", []))
    try:
        nodes = ast.parse(source).body
    except SyntaxError:
        return None
    if len(nodes) < 2:
        return None
    first, second = nodes[:2]
    if first.end_lineno >= second.lineno or (
        len(nodes) > 2 and second.end_lineno >= nodes[2].lineno
    ):
        return None
    package = COLAB_PROJECTS[project]
    if (
        isinstance(first, ast.ImportFrom)
        and first.module == package
        and len(first.names) == 1
    ):
        imported = first.names[0]
        if imported.name != "setup_colab":
            return None
        alias = imported.asname or imported.name
    else:
        legacy = ast.parse(
            COLAB_SETUP_CODE.format(package=package, project=project)
        ).body[0]
        if ast.dump(first) != ast.dump(legacy):
            return None
        alias = "_setup_colab"
    if not isinstance(second, ast.Expr) or not isinstance(second.value, ast.Call):
        return None
    call = second.value
    if not (
        isinstance(call.func, ast.Attribute)
        and isinstance(call.func.value, ast.Name)
        and call.func.value.id == alias
        and call.func.attr in {"setup", *(f"for_{p}" for p in COLAB_PROJECTS)}
    ):
        return None
    # Preserve the original call, including CPU/GPU options and inline comments.
    lines = source.splitlines(keepends=True)
    call_source = "".join(lines[second.lineno - 1 : second.end_lineno])
    bootstrap = COLAB_SETUP_CODE.format(package=package, project=project)
    bootstrap = bootstrap.rsplit("_setup_colab.setup(", 1)[0].replace(
        "_setup_colab", alias
    )
    tail = "".join(lines[second.end_lineno :])
    return bootstrap + call_source, tail if tail.strip() else ""


def inject_colab_setup(notebook_path, project: str):
    """
    Insert or normalize a compact, self-contained setup cell. Preserve supported
    handwritten setup options and keep subsequent science code visible. Unknown
    custom setup is left untouched. Return True only when the notebook changes.
    """
    import json

    if project not in COLAB_PROJECTS:
        raise ValueError(
            f"inject_colab_setup: unknown project '{project}' — add it to "
            f"COLAB_PROJECTS here and to the _PROJECTS registry in "
            f"PyAutoNerves's autonerves/setup_colab.py. Known: {sorted(COLAB_PROJECTS)}"
        )

    with open(notebook_path, "r") as f:
        notebook = json.load(f)

    cells = notebook["cells"]

    if not any(
        cell["cell_type"] == "code" and "".join(cell.get("source", [])).strip()
        for cell in cells
    ):
        return False

    original = json.dumps(notebook, sort_keys=True)
    setup_markdown = _colab_setup_markdown(notebook_path, project) + "\n"
    for index, cell in enumerate(cells):
        if cell["cell_type"] != "code":
            continue
        expanded = _expand_setup_cell(cell, project)
        if expanded is None:
            if "setup_colab" in "".join(cell.get("source", [])):
                return False
            continue
        setup, tail = expanded
        cell["source"] = setup.splitlines(keepends=True)
        _compact_setup_cell(cell)
        if tail:
            # Never collapse unrelated science code along with the setup.
            cells.insert(
                index + 1,
                {
                    "cell_type": "code",
                    "metadata": {},
                    "execution_count": None,
                    "outputs": [],
                    "source": tail.splitlines(keepends=True),
                },
            )
        # A source introduction may include the setup heading in its last section.
        previous = cells[index - 1] if index else None
        if (
            previous
            and previous["cell_type"] == "markdown"
            and "__Google Colab Setup__" in "".join(previous["source"])
        ):
            text = "".join(previous["source"])
            text = re.sub(
                r"__Google Colab Setup__.*?(?=\n(?:__[^\n]+__|#{1,6} |[^\n]+\n[=-]{3,}\s*(?:\n|$))|\Z)",
                setup_markdown,
                text,
                flags=re.S,
            )
            previous["source"] = text.splitlines(keepends=True)
        else:
            cells.insert(
                index,
                {
                    "cell_type": "markdown",
                    "metadata": {},
                    "source": setup_markdown.splitlines(keepends=True),
                },
            )
        if json.dumps(notebook, sort_keys=True) == original:
            return False
        with open(notebook_path, "w") as f:
            json.dump(notebook, f, indent=1)
        return True

    markdown_cell = {
        "cell_type": "markdown",
        "metadata": {},
        "source": setup_markdown.splitlines(keepends=True),
    }
    code_cell = {
        "cell_type": "code",
        "execution_count": None,
        "metadata": {},
        "outputs": [],
        "source": COLAB_SETUP_CODE.format(
            project=project, package=COLAB_PROJECTS[project]
        ).splitlines(keepends=True),
    }

    _compact_setup_cell(code_cell)
    insert_at = 1 if cells and cells[0]["cell_type"] == "markdown" else 0
    cells[insert_at:insert_at] = [markdown_cell, code_cell]

    with open(notebook_path, "w") as f:
        json.dump(notebook, f, indent=1)

    return True


# Colab Gemini instructions (PyAutoHands#324). Colab's Gemini sidebar cannot
# read a repository, but it honours per-notebook instructions stored in
# `metadata.colab.aiContexts` + `selectedAiContext` (verified in Colab
# 2026-10-26, contexts up to at least 52k characters). Each project's assistant
# owns `colab/contexts.yaml` — notebook-path globs mapped to skills, plus a
# preface and core rules — and generation writes the assembled text into every
# notebook as its active instruction: a release-time snapshot of the skills,
# which stay single-sourced in the assistant.
#
# Which assistant maps which project's notebooks, the repository those
# notebooks live in, and the id URL template are instance facts, so they live
# in config/workspaces.yaml (`colab_gemini:`), not here. The repo name is the
# "<repo>/" prefix the mapping globs match; it cannot be read from the cwd
# because the release runner checks every workspace out into `workspace/`.
# CTI is listed there although it is not in COLAB_PROJECTS: its workspace is
# outside the release generate and is stamped with `autohands gemini_context apply`.
def _colab_gemini_config() -> dict:
    import yaml

    path = BUILD_PATH / "config" / "workspaces.yaml"
    return (yaml.safe_load(path.read_text()) or {})["colab_gemini"]


_COLAB_GEMINI = _colab_gemini_config()

# Project -> the assistant repository holding its mapping.
COLAB_ASSISTANTS = {
    project: spec["assistant"] for project, spec in _COLAB_GEMINI["projects"].items()
}

# Project -> the repository its notebooks live in.
COLAB_WORKSPACE_REPOS = {
    project: spec["repo"] for project, spec in _COLAB_GEMINI["projects"].items()
}

GEMINI_CONTEXT_FILE = Path("colab") / "contexts.yaml"

# Human choice (#324): one instruction never exceeds this. Over-cap fails
# generation naming the mapping entry; the text is never truncated. An
# assistant may set its own `cap:` in colab/contexts.yaml (its skills may be
# longer), up to GEMINI_CONTEXT_CAP_MAX — the size the human verified Colab
# honours (52k tested, 2026-10-26).
GEMINI_CONTEXT_CAP = 20_000
GEMINI_CONTEXT_CAP_MAX = 50_000


def gemini_context_cap(contexts: dict) -> int:
    """The cap in force for a loaded mapping: its `cap:`, else the default."""
    return contexts.get("cap", GEMINI_CONTEXT_CAP)

# Fixed URL template for the per-project instruction id (uuid5 over it), so
# regenerating a notebook rewrites the same `aiContexts` entry rather than
# adding another. The assistants' own notebook stamper
# (autoassistant/colab_contexts.py) derives ids from the same URL; change both
# or neither — ids already committed in notebooks would stop matching.
_GEMINI_ID_URL = _COLAB_GEMINI["id_url"]


def gemini_context_id(project: str) -> str:
    """The deterministic `aiContexts` id for ``project``'s notebooks."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, _GEMINI_ID_URL.format(project=project)))


def load_gemini_contexts(assistant_root, enforce_never_map: bool = True) -> dict:
    """
    Read and validate ``<assistant_root>/colab/contexts.yaml``.

    A missing file raises: callers only pass a root when the project's
    assistant is meant to supply instructions, so silence would ship
    notebooks without them. An entry mapping a skill on the file's own
    ``never_map`` list raises too, unless ``enforce_never_map`` is False (the
    coverage report lists such entries instead of stopping at the first).
    """
    import yaml

    path = Path(assistant_root) / GEMINI_CONTEXT_FILE
    if not path.is_file():
        raise FileNotFoundError(
            f"Gemini instructions: no mapping at {path}. An assistant root was given, "
            f"so its colab/contexts.yaml must exist (add it to the assistant, or do not "
            f"pass --assistant-root / PYAUTO_ASSISTANT_ROOT for this project)."
        )
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    cap = data.get("cap", GEMINI_CONTEXT_CAP)
    if isinstance(cap, bool) or not isinstance(cap, int) or not 0 < cap <= GEMINI_CONTEXT_CAP_MAX:
        raise ValueError(
            f"Gemini instructions: {path} sets cap {cap!r}; it must be a positive "
            f"integer no larger than {GEMINI_CONTEXT_CAP_MAX}."
        )
    for key in ("preface", "rules", "default", "contexts"):
        if key not in data:
            raise ValueError(f"Gemini instructions: {path} has no '{key}' entry.")
    if not data["default"].get("skills"):
        raise ValueError(f"Gemini instructions: {path} 'default' maps no skills.")
    for entry in data["contexts"]:
        if not entry.get("match") or not entry.get("skills"):
            raise ValueError(
                f"Gemini instructions: {path} has an entry without 'match' and 'skills': {entry}"
            )
    never_map = set(data.get("never_map") or [])
    if enforce_never_map and never_map:
        entries = [("default", data["default"]["skills"])] + [
            (e["match"], e["skills"]) for e in data["contexts"]
        ]
        for label, skills in entries:
            banned = sorted(never_map.intersection(skills))
            if banned:
                raise ValueError(
                    f"Gemini instructions: {path} entry '{label}' maps never_map "
                    f"skill(s) {banned}."
                )
    return data


def validate_gemini_contexts(assistant_root, notebook_names, contexts=None) -> None:
    """
    Assemble every name in ``notebook_names`` ("<repo>/<relpath>") and raise
    one error listing each that would fail (missing skill, over the cap).

    ``generate.py`` calls this before it clears ``notebooks/``, so a bad
    mapping stops the run with the committed notebooks intact rather than
    halfway through regenerating them.
    """
    if contexts is None:
        contexts = load_gemini_contexts(assistant_root)
    problems = []
    for name in notebook_names:
        try:
            gemini_context_from(assistant_root, name, contexts=contexts)
        except (FileNotFoundError, ValueError) as exc:
            problems.append(str(exc))
    if problems:
        raise ValueError(
            f"Gemini instructions: {len(problems)} notebook(s) would fail; nothing was "
            f"modified.\n" + "\n".join(problems)
        )


def match_gemini_context(contexts: dict, notebook_name: str):
    """
    Return ``(entry_label, skills)`` for ``notebook_name`` ("<repo>/<relpath>").

    The first `contexts` entry whose fnmatch glob matches wins (the file lists
    them most specific first); otherwise the `default` entry applies.
    """
    import fnmatch

    for entry in contexts["contexts"]:
        if fnmatch.fnmatchcase(notebook_name, entry["match"]):
            return entry["match"], list(entry["skills"])
    return "default", list(contexts["default"]["skills"])


def assemble_gemini_context(assistant_root, notebook_name: str, contexts: dict):
    """
    Assemble the Gemini instruction for ``notebook_name`` ("<repo>/<relpath>")
    without enforcing anything — the coverage report needs sizes and missing
    skills reported, not raised. ``gemini_context_from`` is the enforcing door.

    Preface + rules (``{notebook}`` / ``{repo}`` filled in) + the text of each
    mapped skill, in mapping order. Returns
    ``(entry_label, skills, text, missing_skills)``.
    """
    assistant_root = Path(assistant_root)
    label, skills = match_gemini_context(contexts, notebook_name)
    repo, _, relpath = notebook_name.partition("/")

    sections = [
        contexts["preface"].strip(),
        contexts["rules"].replace("{notebook}", relpath).replace("{repo}", repo).strip(),
        "# Reference material: assistant skills",
    ]
    missing = []
    for skill in skills:
        skill_path = assistant_root / "skills" / f"{skill}.md"
        if not skill_path.is_file():
            missing.append(skill)
            continue
        sections.append(f"## Skill: {skill}\n\n{skill_path.read_text(encoding='utf-8').strip()}")
    return label, skills, "\n\n".join(sections) + "\n", missing


def gemini_context_from(assistant_root, notebook_name: str, contexts=None):
    """
    Assemble the Gemini instruction for ``notebook_name`` ("<repo>/<relpath>").

    Returns ``(entry_label, skills, text)``. Raises if a mapped skill file is
    missing or the text exceeds the mapping's cap (``gemini_context_cap``) —
    never truncates.
    """
    assistant_root = Path(assistant_root)
    if contexts is None:
        contexts = load_gemini_contexts(assistant_root)
    label, skills, text, missing = assemble_gemini_context(
        assistant_root, notebook_name, contexts
    )
    if missing:
        raise FileNotFoundError(
            f"Gemini instructions: mapping entry '{label}' names skill(s) {missing} "
            f"with no file under {assistant_root / 'skills'}."
        )
    cap = gemini_context_cap(contexts)
    if len(text) > cap:
        raise ValueError(
            f"Gemini instructions for {notebook_name}: mapping entry '{label}' "
            f"(skills {skills}) assembles to {len(text)} characters, over the "
            f"{cap} cap. Map fewer or smaller skills to it in "
            f"{assistant_root / GEMINI_CONTEXT_FILE}; the text is never truncated."
        )
    return label, skills, text


def dump_notebook_like(original_text: str, notebook: dict) -> str:
    """
    Serialise ``notebook`` in the JSON layout ``original_text`` was written in.

    Notebooks reach here from several writers (ipynb-py-convert, json.dump with
    indent=1, nbformat's sorted keys), so the layout that reproduces the
    original byte-for-byte is reused, and a metadata write stays a metadata-only
    diff. Falls back to nbformat's own layout when none reproduces it.
    """
    import itertools
    import json

    original = json.loads(original_text)
    newline = "\n" if original_text.endswith("\n") else ""
    for indent, ensure_ascii, sort_keys in itertools.product((1, 2, 4), (False, True), (False, True)):
        kwargs = dict(indent=indent, ensure_ascii=ensure_ascii, sort_keys=sort_keys)
        if json.dumps(original, **kwargs) + newline == original_text:
            return json.dumps(notebook, **kwargs) + newline
    return json.dumps(notebook, indent=1, ensure_ascii=False, sort_keys=True) + "\n"


def inject_gemini_instructions(
    notebook_path, project: str, assistant_root, notebook_relpath, repo_name=None, contexts=None
):
    """
    Write the project's assistant instructions into a notebook's Colab metadata.

    Sets ``metadata.colab.aiContexts[<id>] = {id, name, context}`` and makes it
    the ``selectedAiContext``; any other keys under ``metadata.colab`` (and any
    other `aiContexts` entries) are kept. The id is fixed per project
    (``gemini_context_id``), so rerunning rewrites the same entry. Applies to
    every notebook, prose-only and hand-written-setup ones included.

    Parameters
    ----------
    notebook_relpath
        The notebook's path relative to its repository root, e.g.
        ``notebooks/imaging/modeling.ipynb`` or ``start_here.ipynb``.
    repo_name
        The repository the notebook lives in; defaults to the project's entry
        in ``COLAB_WORKSPACE_REPOS``.

    Returns the mapping entry that matched.
    """
    import json

    if project not in COLAB_ASSISTANTS:
        raise ValueError(
            f"inject_gemini_instructions: unknown project '{project}' — add it to "
            f"COLAB_ASSISTANTS in build_util.py. Known: {sorted(COLAB_ASSISTANTS)}"
        )
    if contexts is None:
        contexts = load_gemini_contexts(assistant_root)
    repo_name = repo_name or COLAB_WORKSPACE_REPOS[project]
    notebook_name = f"{repo_name}/{Path(notebook_relpath).as_posix()}"
    label, _, text = gemini_context_from(assistant_root, notebook_name, contexts=contexts)

    original_text = Path(notebook_path).read_text(encoding="utf-8")
    notebook = json.loads(original_text)
    context_id = gemini_context_id(project)
    colab = notebook.setdefault("metadata", {}).setdefault("colab", {})
    colab.setdefault("aiContexts", {})[context_id] = {
        "id": context_id,
        "name": contexts.get("name") or f"{COLAB_ASSISTANTS[project]} instructions",
        "context": text,
    }
    colab["selectedAiContext"] = context_id

    new_text = dump_notebook_like(original_text, notebook)
    if new_text != original_text:
        Path(notebook_path).write_text(new_text, encoding="utf-8")
    return label


def resolve_assistant_root(project: str, explicit=None):
    """
    The assistant checkout whose mapping stamps ``project``'s notebooks, or None.

    Order: ``explicit`` (``--assistant-root``), then ``$PYAUTO_ASSISTANT_ROOT``,
    then — local runs only — the project's assistant in this workspace, found
    through the Brain's repo-path resolver (``_workspace.repo_path``).

    An explicit or environment root is returned as given, and a missing
    ``colab/contexts.yaml`` under it then fails generation loudly. A
    workspace-resolved root without the file is skipped with a warning
    instead: that is an assistant whose mapping has not landed yet (e.g. a newly
    added project), and the release must not break before it does.
    """
    if project not in COLAB_ASSISTANTS:
        return None
    given = explicit or os.environ.get("PYAUTO_ASSISTANT_ROOT")
    if given:
        return Path(given).resolve()

    assistant = COLAB_ASSISTANTS[project]
    try:
        import _workspace

        candidate = Path(_workspace.repo_path(_workspace.workspace_root(), assistant))
    except Exception as exc:  # no Brain / no workspace root in reach (e.g. CI)
        print(
            f"WARNING: Gemini instructions skipped for '{project}': no --assistant-root or "
            f"PYAUTO_ASSISTANT_ROOT, and {assistant} could not be resolved locally ({exc}).",
            file=sys.stderr,
        )
        return None
    if not (candidate / GEMINI_CONTEXT_FILE).is_file():
        print(
            f"WARNING: Gemini instructions skipped for '{project}': no "
            f"{GEMINI_CONTEXT_FILE} in {candidate} (pass --assistant-root or set "
            f"PYAUTO_ASSISTANT_ROOT to require one).",
            file=sys.stderr,
        )
        return None
    return candidate


def uncomment_jupyter_magic(f):
    with open(f, "r") as sources:
        lines = sources.readlines()
    with open(f, "w") as sources:
        for line in lines:
            line = re.sub(
                r"# from (auto\w+) import setup_notebook; setup_notebook\(\)",
                r"from \1 import setup_notebook; setup_notebook()",
                line,
            )
            sources.write(line)


def no_run_list_with_extension_from(no_run_list: List[str], extension: str):
    for i, no_run in enumerate(no_run_list):
        if not no_run.endswith(extension):
            no_run_list[i] = f"{no_run}{extension}"

    return no_run_list


def should_skip(file: Path, no_run_list: List[str]) -> bool:
    """
    Return True if the file matches any entry in no_run_list.

    Entries with a '/' are treated as path-specific patterns and are
    substring-matched against the file's full path **including extension** —
    so a pattern may include ``.py`` to anchor against the script form (e.g.
    ``imaging/visualization.py`` matches ``scripts/imaging/visualization.py``
    but not ``scripts/imaging/visualization_jax.py``).
    Entries without a '/' match any file whose stem equals the entry.
    """
    file_str = str(file)
    for pattern in no_run_list:
        if "/" in pattern:
            if pattern in file_str:
                return True
        else:
            if file.stem == pattern:
                return True
    return False


def _find_skip_reason(file: Path, no_run_list: List[str], skip_reasons: dict) -> str:
    """Find the reason a file is being skipped from the skip_reasons dict."""
    file_str = str(file)
    for pattern in no_run_list:
        if "/" in pattern:
            if pattern in file_str:
                return skip_reasons.get(pattern, "No reason documented")
        else:
            if file.stem == pattern:
                return skip_reasons.get(pattern, "No reason documented")
    return "No reason documented"


_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*m")
_SKIP_EXIT_RE = re.compile(r"^SystemExit\s*:\s*0$")


def is_clean_skip_exit(output: str) -> bool:
    """
    Return True when a notebook run failed *only* because a cell called
    ``sys.exit(0)`` — the workspace optional-dependency skip idiom:

        if importlib.util.find_spec("<optional-dep>") is None:
            print("Skipping ...")
            sys.exit(0)

    As a ``.py`` script that is a clean exit 0. Under Jupyter the same call
    raises ``SystemExit`` in the kernel, nbclient marks the cell as errored and
    ``jupyter nbconvert --execute`` exits non-zero — so an intentional skip is
    reported as a failure. CI never sees it (its matrices install the optional
    extras), but any user or local run without them does.

    ``output`` is the combined stdout/stderr of the ``jupyter nbconvert`` run.
    nbclient aborts at the *first* erroring cell, so its ``CellExecutionError``
    message ends with that one cell's terminal ``<ename>: <evalue>`` line. We
    therefore require the last non-empty line after the ``CellExecutionError``
    marker to be exactly ``SystemExit: 0``: a non-zero ``sys.exit`` renders as
    ``SystemExit: 1`` and any other error renders as its own ename, so both
    stay failures. The traceback is ANSI-coloured by IPython, so escapes are
    stripped before matching.
    """
    if not output:
        return False
    plain = _ANSI_ESCAPE_RE.sub("", output)
    idx = plain.rfind("CellExecutionError")
    if idx == -1:
        return False
    tail = [line.strip() for line in plain[idx:].splitlines() if line.strip()]
    return bool(tail) and _SKIP_EXIT_RE.match(tail[-1]) is not None


def regenerate_notebook(nb_path, scripts_dir, rel=None) -> Path:
    """
    Regenerate one notebook from its source ``.py`` into a temp dir.

    The recovery for a *stale* notebook: the script moved on but the committed
    ``.ipynb`` was never refreshed by ``generate.py``. Whole-workspace
    regeneration stays ``generate.py``'s job — this regenerates only the single
    notebook in front of the runner, so the recovery is cheap.

    The regenerated copy lives in a temp dir; the committed ``notebooks/`` tree
    is never touched, so a smoke run leaves the worktree clean.

    Parameters
    ----------
    nb_path
        The notebook that failed, e.g. ``notebooks/imaging/model_fit.ipynb``.
    scripts_dir
        The directory holding the source scripts, e.g. ``<workspace>/scripts``.
    rel
        The notebook's path RELATIVE to its own ``notebooks/`` root, e.g.
        ``imaging/model_fit.ipynb``. The source script is that same relative
        path under ``scripts_dir`` with a ``.py`` suffix. Omitting it falls back
        to the bare filename, which is only correct for a notebook sitting at
        the root — every workspace notebook lives in a subdirectory, so callers
        iterating a tree must pass this.

    Returns
    -------
    The path to the regenerated notebook.

    Raises
    ------
    FileNotFoundError
        If no source script exists — nothing to regenerate from.
    """
    nb_path = Path(nb_path)
    scripts_dir = Path(scripts_dir)
    rel = Path(rel) if rel is not None else Path(nb_path.name)
    script_path = scripts_dir / rel.with_suffix(".py")
    if not script_path.exists():
        raise FileNotFoundError(f"No source script at {script_path}")

    tmp_dir = Path(tempfile.mkdtemp(prefix="smoke_regen_"))
    tmp_script = tmp_dir / script_path.name
    shutil.copy(script_path, tmp_script)
    old_cwd = os.getcwd()
    try:
        os.chdir(tmp_dir)
        return Path(py_to_notebook(tmp_script))
    finally:
        os.chdir(old_cwd)


def _run_notebook_once(f, report=None, env=None, recorded=None, write_back=True):
    """
    Run one notebook once and classify the outcome.

    Returns ``"passed"``, ``"failed"`` or ``"timeout"`` so the caller can decide
    whether a retry is warranted; results are still appended to ``report`` here,
    under ``recorded`` (which may differ from ``f`` when a regenerated temp copy
    is standing in for the committed notebook).
    """
    print(f"Running <{f}> at {datetime.datetime.now().isoformat()}")

    timeout_secs = timeout_for(env)
    recorded = str(recorded if recorded is not None else f)

    run_target = Path(f)
    scratch_dir = None
    if not write_back:
        # run_notebook.py writes the executed notebook back in place, so point
        # it at a throwaway copy to leave the committed tree clean. The kernel's
        # cwd is pinned to the repo root either way, so relative dataset/ and
        # output/ paths resolve identically.
        scratch_dir = Path(tempfile.mkdtemp(prefix="smoke_nb_"))
        run_target = scratch_dir / Path(f).name
        shutil.copyfile(f, run_target)

    try:
        return _classify_notebook_run(run_target, recorded, report, env, timeout_secs)
    finally:
        if scratch_dir is not None:
            shutil.rmtree(scratch_dir, ignore_errors=True)


def _classify_notebook_run(run_target, recorded, report, env, timeout_secs):
    start = time.time()
    try:
        # stderr is always captured so a clean `sys.exit(0)` skip guard can be
        # told apart from a genuine cell failure (is_clean_skip_exit); stdout
        # keeps streaming live unless the report collector wants it.
        # Run via run_notebook.py rather than `jupyter nbconvert --execute`:
        # nbconvert starts the kernel in the notebook's own directory, but the
        # workspaces document (and their auto-simulate guards require) execution
        # from the repo root. nbconvert has no CLI flag for the kernel cwd, so
        # the runner sets resources['metadata']['path'] via the Python API.
        # Still a subprocess, so isolation/timeout/env are unchanged.
        #
        # It is invoked through sys.executable, NOT a bare `jupyter` binary, so
        # a missing notebook toolchain surfaces as an ordinary non-zero exit
        # (one FAIL, run continues) rather than a FileNotFoundError escaping and
        # aborting the whole run with no summary line.
        run_capped(
            [
                sys.executable,
                str(Path(__file__).parent / "run_notebook.py"),
                str(run_target),
                str(Path.cwd()),
            ],
            check=True,
            timeout=timeout_secs,
            stdout=subprocess.PIPE if report is not None else None,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
    except subprocess.TimeoutExpired as e:
        duration = time.time() - start
        if report is not None:
            from result_collector import ScriptResult, Status
            print(f"  TIMEOUT ({duration:.0f}s)")
            # Same reasoning as execute_script: stderr is always piped here, so
            # the failing cell's tail survives the kill and reaches the report.
            message = "Timed out after {:.0f}s (cap {}s)".format(duration, timeout_secs)
            captured = _timeout_output(e)
            if captured:
                message = f"{message}\n{captured}"
            report.results.append(ScriptResult(
                file=recorded,
                status=Status.TIMEOUT,
                duration_seconds=duration,
                error_message=message,
                cap_seconds=timeout_secs,
            ))
            return "timeout"
        logging.exception(e)
        sys.exit(1)
    except subprocess.CalledProcessError as e:
        duration = time.time() - start
        captured = (getattr(e, "stdout", "") or "") + (getattr(e, "stderr", "") or "")

        if is_clean_skip_exit(captured):
            # An optional-dependency skip guard fired: `.py` semantics are a
            # clean exit 0, so the notebook form is a PASS too.
            if report is not None:
                from result_collector import ScriptResult, Status
                print(f"  PASS (skipped via sys.exit(0), {duration:.1f}s)")
                report.results.append(ScriptResult(
                    file=recorded,
                    status=Status.PASSED,
                    duration_seconds=duration,
                    error_message="sys.exit(0) skip guard (ignored)",
                    cap_seconds=timeout_secs,
                    exit_code=e.returncode,
                ))
            else:
                print(f"  PASS (skipped via sys.exit(0), {duration:.1f}s)")
            return "passed"

        if "InversionException" in traceback.format_exc():
            if report is not None:
                from result_collector import ScriptResult, Status
                print(f"  PASS (InversionException, {duration:.1f}s)")
                report.results.append(ScriptResult(
                    file=recorded,
                    status=Status.PASSED,
                    duration_seconds=duration,
                    error_message="InversionException (ignored)",
                    cap_seconds=timeout_secs,
                    exit_code=e.returncode,
                ))
            return "passed"

        if report is not None:
            from result_collector import ScriptResult, Status
            stderr = getattr(e, 'stderr', '') or ''
            last_line = stderr.strip().splitlines()[-1] if stderr.strip() else str(e)
            print(f"  FAIL ({duration:.1f}s) {last_line}")
            report.results.append(ScriptResult(
                file=recorded,
                status=Status.FAILED,
                duration_seconds=duration,
                error_message=str(e),
                traceback=stderr,
                cap_seconds=timeout_secs,
                exit_code=e.returncode,
            ))
            return "failed"
        # stderr is captured now (see the subprocess call above), so echo it
        # before dying or the failure would be silent.
        if captured:
            print(captured, file=sys.stderr)
        logging.exception(e)
        sys.exit(1)

    duration = time.time() - start
    if report is not None:
        from result_collector import ScriptResult, Status
        print(f"  PASS ({duration:.1f}s)")
        report.results.append(ScriptResult(
            file=recorded,
            status=Status.PASSED,
            duration_seconds=duration,
            cap_seconds=timeout_secs,
            exit_code=0,
        ))
    return "passed"


def execute_notebook(f, report=None, env=None, write_back=True,
                     retry_from_scripts=None, report_as=None, notebook_rel=None):
    """
    Execute one notebook as a subprocess, with the kernel cwd at the repo root.

    ``write_back`` controls whether the notebook keeps its executed outputs.
    True (the default) is the generation/release contract: ``run_notebook.py``
    writes back in place, matching ``nbconvert --output <f> <f>``, so a
    partially-executed notebook keeps its outputs and generated notebooks are
    committed with them. False executes a throwaway copy and leaves the
    committed tree untouched — what a **PR smoke gate** needs, since dirtying
    ``notebooks/`` on every run would have the gate mutate the tree it is
    testing.

    ``retry_from_scripts``, set to a workspace's ``scripts`` directory, turns a
    genuine failure into one regenerate-and-retry: the notebook is rebuilt from
    its source ``.py`` (:func:`regenerate_notebook`) and run once more. This
    catches a *stale* notebook — the script moved on but the committed
    ``.ipynb`` was never refreshed by ``generate.py``. Deliberately narrow:

    * a TIMEOUT is never retried — it would burn a second full cap to reach the
      same result, doubling the slowest entry's cost;
    * a clean skip-guard exit is already a PASS and never reaches the retry;
    * the retry's verdict REPLACES the first attempt's, so one notebook
      contributes exactly one result.

    ``report_as`` is the path recorded in the report, defaulting to ``f``; the
    retry passes the original notebook so a temp path never leaks into results.

    Returns ``"passed"``, ``"failed"`` or ``"timeout"``.
    """
    recorded = report_as if report_as is not None else f
    mark = len(report.results) if report is not None else None

    status = _run_notebook_once(
        f, report=report, env=env, recorded=recorded, write_back=write_back
    )
    if status != "failed" or retry_from_scripts is None:
        return status

    print("  notebook failed; regenerating from source script and retrying...")
    try:
        regenerated = regenerate_notebook(f, retry_from_scripts, rel=notebook_rel)
    except Exception as exc:
        # No source script, or generation itself failed. The first attempt's
        # FAIL stands — the recovery was unavailable, not the notebook fixed.
        print(f"  [regenerate_notebook] {exc}")
        return status

    if report is not None:
        # Drop the first attempt so the retry's verdict is the only one recorded.
        del report.results[mark:]
    # The regenerated notebook is already a throwaway in /tmp, so writing its
    # outputs back costs nothing and touches no committed file.
    return _run_notebook_once(
        regenerated, report=report, env=env, recorded=recorded, write_back=True
    )


def execute_notebooks_in_folder(
    directory,
    no_run_list,
    visualise_dict=None,
    report=None,
    skip_reasons=None,
    env_config=None,
    files=None,
    write_back=True,
    retry_from_scripts=None,
):
    """
    Run the notebooks under ``directory``, honouring ``no_run_list``.

    ``files`` selects the discovery model, mirroring
    :func:`execute_scripts_in_folder`: omitted, notebooks are discovered
    recursively (opt-out coverage); supplied by :func:`files_from_list`, exactly
    those entries run in that order (opt-in). ``no_run_list`` applies to
    DISCOVERY ONLY — with an allowlist the list is authoritative, for the same
    reason as :func:`execute_scripts_in_folder`.

    ``write_back`` and ``retry_from_scripts`` are passed through to
    :func:`execute_notebook`; a PR smoke gate wants ``write_back=False`` (leave
    the committed tree clean) plus the workspace's ``scripts`` directory for the
    stale-notebook recovery.
    """
    # Infrastructure files — always skip, never report
    infra_skip = ["__init__", "README"]
    no_run_list.extend(infra_skip)

    files_are_allowlist = files is not None
    if files is None:
        files = sorted((Path.cwd() / directory).rglob("*.ipynb"))
        print(f"Found {len(files)} notebooks")
    else:
        print(f"Running {len(files)} listed notebooks")

    for file in files:
        if file.stem in infra_skip:
            continue
        if visualise_dict is not None:
            without_suffix = str(file.with_suffix(""))
            if not any(
                map(
                    without_suffix.endswith,
                    visualise_dict,
                )
            ):
                continue
        # The allowlist is the policy when there is one: no_run.yaml governs
        # OTHER runs (the release mega-run, notebook generation), not this one.
        if not files_are_allowlist and should_skip(file, no_run_list):
            # Before the existence check, for the same reason as the script
            # runner: an excluded notebook that has also been deleted is still
            # excluded, and a failure would contradict the exclusion.
            if report is not None:
                from result_collector import ScriptResult, Status
                reason = _find_skip_reason(file, no_run_list, skip_reasons or {})
                report.results.append(ScriptResult(
                    file=str(file),
                    status=Status.SKIPPED,
                    skip_reason=reason,
                ))
        elif not file.exists():
            # Only reachable from an allowlist. One FAIL, run continues.
            print(f"  {file} ...  FAIL (listed but not found)")
            if report is not None:
                from result_collector import ScriptResult, Status
                report.results.append(ScriptResult(
                    file=str(file),
                    status=Status.FAILED,
                    error_message=f"Listed in the notebook list but not found at {file}",
                ))
            else:
                sys.exit(1)
        else:
            from env_config import build_env_for_script
            env = build_env_for_script(file, env_config)
            # The path relative to the notebooks root is what maps a notebook
            # to its source script; the bare filename would collide across
            # subdirectories and miss the source entirely.
            try:
                notebook_rel = file.relative_to(Path.cwd() / directory)
            except ValueError:  # pragma: no cover - file outside the root
                notebook_rel = Path(file.name)
            execute_notebook(
                file,
                report=report,
                env=env,
                write_back=write_back,
                retry_from_scripts=retry_from_scripts,
                notebook_rel=notebook_rel,
            )


def _parse_noise(stderr, stdout) -> dict:
    """A passing script's CLI noise, as ScriptResult keyword arguments.

    Never raises: a parse failure becomes ``noise_error`` (written into
    cli_noise.json as ``error``) and the script's PASS is untouched.
    """
    try:
        import cli_noise
        return {"warnings": cli_noise.parse_streams(stderr or "", stdout or "")}
    except Exception as exc:  # noqa: BLE001 - must never fail a script
        return {"warnings": None, "noise_error": "parse: %r" % (exc,)}


def execute_script(f, report=None, env=None, extra_args=None):
    args = [BUILD_PYTHON_INTERPRETER, f]
    effective_env = os.environ if env is None else env
    if effective_env.get("PYAUTO_TEST_MODE") == "2":
        args = [BUILD_PYTHON_INTERPRETER, str(BUILD_PATH / "smoke_dependencies.py"), f]
    if extra_args:
        args.extend(extra_args)
    script_name = Path(f).relative_to(Path.cwd()) if Path(f).is_relative_to(Path.cwd()) else Path(f).name
    print(f"  {script_name} ...", end=" ", flush=True)

    timeout_secs = timeout_for(env)

    start = time.time()
    try:
        if report is not None:
            result = run_capped(
                args,
                check=True,
                timeout=timeout_secs,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
            )
        else:
            run_capped(
                args,
                check=True,
                timeout=timeout_secs,
                env=env,
            )
    except subprocess.TimeoutExpired as e:
        duration = time.time() - start
        if report is not None:
            from result_collector import ScriptResult, Status
            print(f"  TIMEOUT ({duration:.0f}s)")
            # Keep the child's captured tail: a killed script never reports its
            # own progress, so without this a TIMEOUT cannot say WHICH block was
            # running and every diagnosis restarts from zero.
            message = "Timed out after {:.0f}s (cap {}s)".format(duration, timeout_secs)
            captured = _timeout_output(e)
            if captured:
                message = f"{message}\n{captured}"
            report.results.append(ScriptResult(
                file=str(f),
                status=Status.TIMEOUT,
                duration_seconds=duration,
                error_message=message,
                cap_seconds=timeout_secs,
            ))
            return
        logging.exception(e)
        sys.exit(1)
    except subprocess.CalledProcessError as e:
        duration = time.time() - start

        if report is not None:
            from result_collector import ScriptResult, Status
            stderr = getattr(e, 'stderr', '') or ''
            # One-line console summary; full details go to the report file
            last_line = stderr.strip().splitlines()[-1] if stderr.strip() else str(e)
            print(f"  FAIL ({duration:.1f}s) {last_line}")
            report.results.append(ScriptResult(
                file=str(f),
                status=Status.FAILED,
                duration_seconds=duration,
                error_message=str(e),
                traceback=stderr,
                cap_seconds=timeout_secs,
                exit_code=e.returncode,
            ))
            return
        logging.exception(e)
        sys.exit(1)

    duration = time.time() - start
    if report is not None:
        from result_collector import ScriptResult, Status
        print(f"  PASS ({duration:.1f}s)")
        report.results.append(ScriptResult(
            file=str(f),
            status=Status.PASSED,
            duration_seconds=duration,
            cap_seconds=timeout_secs,
            exit_code=0,
            # A PASS's CLI noise (M7b, PyAutoHeart#380) is parsed here from
            # the FULL streams, which are already in memory; only the parsed
            # rows outlive this call, never the output itself.
            **_parse_noise(getattr(result, "stderr", ""),
                           getattr(result, "stdout", "")),
        ))


def find_scripts_in_folder(directory: str) -> List[Path]:
    """
    Find all the Python scripts in a folder recursively.

    Order the scripts such that:
    - Any script with "simulator" in the path comes first
    - Any script named "start_here.py" comes next
    - Any other script comes last

    Parameters
    ----------
    directory
        The directory to search in

    Returns
    -------
    A list of paths to the scripts
    """
    files = list((Path.cwd() / directory).rglob("*.py"))
    return sorted(
        files,
        key=lambda f: (
            ("simulator" not in str(f), f.name != "start_here.py", str(f)),
            f,
        ),
    )


def shard_of(files: List[Path], shard) -> List[Path]:
    """
    One part of a list of files, for a gate which splits its list over several machines.

    ``shard`` is ``"2of3"`` for the second of three parts, which holds every third file starting at the second.
    The parts together hold every file once. ``None`` or ``""`` returns the whole list. A part can be empty, if the
    list is shorter than the number of parts.

    Raises
    ------
    ValueError
        If ``shard`` is anything else. Running the wrong scripts, or none, would be a vacuously green gate.
    """
    if not shard:
        return files

    match = re.fullmatch(r"([0-9]+)of([0-9]+)", shard)
    index, total = (int(n) for n in match.groups()) if match else (0, 0)

    if not 1 <= index <= total:
        raise ValueError(f"SMOKE_SHARD is {shard!r}, expected for example '2of3'")

    part = files[index - 1 :: total]
    print(f"Shard {index} of {total}: {len(part)} of the {len(files)} files in the list")
    return part


def files_from_list(directory: str, list_path) -> List[Path]:
    """
    Resolve an explicit allowlist of scripts to run, in the allowlist's own order.

    The opt-in counterpart to :func:`find_scripts_in_folder`. Blank lines and
    ``#`` comments are ignored; every other line is a path relative to
    ``directory``. Duplicated entries are collapsed to their first occurrence so
    a repeated line does not run the script twice.

    Order is the file's order, deliberately — NOT ``find_scripts_in_folder``'s
    simulator-first sort. An allowlist is hand-maintained, so its sequence is
    the author's statement of what must run before what, and re-sorting it would
    silently reorder a suite whose entries depend on an earlier one's output.

    Entries are returned whether or not they exist on disk; a missing one is
    reported per-entry by the caller rather than aborting the run.

    Parameters
    ----------
    directory
        The directory the allowlist's entries are relative to.
    list_path
        The allowlist file (e.g. a workspace's ``smoke_tests.txt``).

    Returns
    -------
    A list of paths to the scripts, in allowlist order.

    Raises
    ------
    FileNotFoundError
        If the allowlist file itself is missing. That is a configuration error,
        not a script failure: silently running nothing would be a vacuously
        green gate.
    """
    list_path = Path(list_path)
    if not list_path.exists():
        raise FileNotFoundError(f"no script list at {list_path}")

    root = Path.cwd() / directory
    files: List[Path] = []
    seen = set()
    for line in list_path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line in seen:
            continue
        seen.add(line)
        files.append(root / line)
    return files


def execute_scripts_in_folder(directory, no_run_list=None, report=None, skip_reasons=None,
                              env_config=None, files=None, retry_failed=False,
                              quarantine=None):
    """
    Run the scripts under ``directory``, honouring ``no_run_list``.

    ``files`` selects the discovery model. Omitted (the default), scripts are
    discovered recursively under ``directory`` — coverage is opt-out, and
    excluding one is an entry in ``no_run.yaml``. Supplied (from
    :func:`files_from_list`), exactly those entries run, in that order —
    coverage is opt-in.

    ``no_run_list`` applies to DISCOVERY ONLY. When ``files`` is supplied the
    list is authoritative and ``no_run.yaml`` is NOT consulted: the two express
    policy for **different runs**. ``no_run.yaml`` governs the release mega-run
    and notebook generation; an allowlist governs the PR smoke gate. A script
    legitimately appears in both — excluded from the full build, required in
    smoke — so filtering the list by ``no_run`` would silently delete coverage.
    Measured before this was settled: honouring ``no_run`` over the workspaces'
    allowlists would have dropped 13 scripts across four repos, every one of
    which runs today.

    ``retry_failed`` and ``quarantine`` are Stage 3's (release validation,
    PyAutoHeart#344; the human ruling of 2026-11-12) and need a ``report``:

    * ``retry_failed`` re-runs a FAILED script once. A pass on the retry is
      recorded PASSED with ``flaky`` set and the first error kept — recorded,
      not hidden; a second failure stays FAILED (``attempts`` 2). A TIMEOUT is
      not retried: it already spent its whole cap, and slowness is not flake.
    * ``quarantine`` is the list of ACTIVE entries Heart resolved for this
      workspace (``{"script", "bug", "expires"}``; Heart owns the expiry, the
      bug-ref and the 3-entry rules). A matching script is SKIPPED with the
      entry's bug ref, never run — the gate it would have failed is reported by
      Heart as YELLOW, never GREEN.
    """
    no_run_list = no_run_list or []
    quarantine = [q for q in (quarantine or []) if isinstance(q, dict) and q.get("script")]
    # Infrastructure files — always skip, never report
    infra_skip = ["__init__", "README"]
    no_run_list.extend(infra_skip)

    files_are_allowlist = files is not None
    if files is None:
        files = find_scripts_in_folder(directory)
        print(f"Found {len(files)} scripts")
    else:
        print(f"Running {len(files)} listed scripts")

    for file in files:
        if file.stem in infra_skip:
            continue
        q = _quarantine_match(file, quarantine)
        if q is not None:
            print(f"  {file} ...  QUARANTINED ({q.get('bug')}, until {q.get('expires')})")
            if report is not None:
                from result_collector import ScriptResult, Status
                report.results.append(ScriptResult(
                    file=str(file),
                    status=Status.SKIPPED,
                    skip_reason=f"quarantined: {q.get('bug')} (expires {q.get('expires')})",
                    quarantined=str(q.get("bug")),
                    quarantine_entry={k: q.get(k) for k in
                                      ("workspace", "script", "bug", "expires")},
                ))
            continue
        # The allowlist is the policy when there is one: no_run.yaml governs
        # OTHER runs (the release mega-run, notebook generation), not this one.
        if not files_are_allowlist and should_skip(file, no_run_list):
            # Checked BEFORE existence: an excluded script that has also been
            # deleted is still excluded, and reporting it as a failure would
            # contradict the exclusion.
            if report is not None:
                from result_collector import ScriptResult, Status
                reason = _find_skip_reason(file, no_run_list, skip_reasons or {})
                report.results.append(ScriptResult(
                    file=str(file),
                    status=Status.SKIPPED,
                    skip_reason=reason,
                ))
        elif not file.exists():
            # Only reachable from an allowlist — discovery cannot yield a
            # missing path. Report it and carry on: the runner's contract is to
            # continue through failures, and a stale allowlist entry must not
            # cost coverage of every entry after it.
            print(f"  {file} ...  FAIL (listed but not found)")
            if report is not None:
                from result_collector import ScriptResult, Status
                report.results.append(ScriptResult(
                    file=str(file),
                    status=Status.FAILED,
                    error_message=f"Listed in the script list but not found at {file}",
                ))
            else:
                sys.exit(1)
        else:
            from env_config import build_env_for_script, args_for_script
            env = build_env_for_script(file, env_config)
            extra_args = args_for_script(file, env_config)
            before = output_snapshot() if retry_failed and report is not None else None
            execute_script(str(file), report=report, env=env, extra_args=extra_args)
            if before is not None:
                _retry_once(file, report, env, extra_args, before)


def _quarantine_match(file, quarantine):
    """The quarantine entry naming exactly this script, or None.

    Matched on the EXACT workspace-relative path (the runner's cwd is the
    workspace root), never as a substring: an entry for ``scripts/imaging/fit.py``
    must not also skip ``scripts/multi_imaging/fit.py``."""
    from pathlib import PurePosixPath
    from result_collector import workspace_relative
    rel = PurePosixPath(Path(workspace_relative(str(file))).as_posix())
    for q in quarantine:
        if PurePosixPath(str(q["script"])) == rel:
            return q
    return None


#: Where workspace scripts write (autonerves' default ``output_path`` is
#: ``<cwd>/output``; the runner's cwd is the workspace root).
OUTPUT_DIRNAME = "output"


def output_snapshot(root=None) -> frozenset:
    """Every path under ``<root>/output`` that exists now — taken before an
    attempt, so the retry's clean can tell the attempt's own output apart."""
    out = Path(root or Path.cwd()) / OUTPUT_DIRNAME
    return frozenset(out.rglob("*")) if out.is_dir() else frozenset()


def clean_output_new_since(before, root=None) -> int:
    """Delete every path under ``<root>/output`` that was NOT in ``before`` (the
    snapshot taken before the failed attempt). Returns the number of files
    removed.

    New paths are exactly the failed attempt's own output: a model-fit search
    that completed before the script failed leaves its finished samples there,
    and a retry would RESUME from them and pass without re-running the search.
    A path that already existed is kept even if the attempt rewrote it — a
    script resuming an earlier script's search restores that search's zip
    with fresh mtimes and rewrites the zip, and deleting it would make later
    scripts re-run or fail: a false red. (What the attempt unzipped from it is
    new, so it goes; the zip it came from stays.)"""
    out = Path(root or Path.cwd()) / OUTPUT_DIRNAME
    if not out.is_dir():
        return 0
    removed = 0
    for f in sorted(out.rglob("*"), key=lambda p: len(p.parts), reverse=True):
        if f in before:
            continue
        try:
            if f.is_symlink() or f.is_file():
                f.unlink()
                removed += 1
            elif f.is_dir() and not any(f.iterdir()):
                f.rmdir()
        except OSError:
            pass
    return removed


def _retry_once(file, report, env, extra_args, before: frozenset = frozenset()) -> None:
    """Stage 3's one retry of a FAILED script (see execute_scripts_in_folder).
    The failed attempt's output is removed first, so the retry runs from
    scratch and cannot resume a search the first attempt finished."""
    from result_collector import Status
    first = report.results[-1] if report.results else None
    if first is None or first.file != str(file) or first.status != Status.FAILED:
        return
    removed = clean_output_new_since(before)
    print(f"  failed; removed {removed} new output file(s) it wrote; retrying once (Stage 3)...")
    report.results.pop()
    execute_script(str(file), report=report, env=env, extra_args=extra_args)
    second = report.results[-1]
    second.attempts = 2
    if second.status == Status.PASSED:
        second.flaky = True
        tail = (first.traceback or "").strip().splitlines()[-1:] or [first.error_message or ""]
        second.first_error = tail[0]
