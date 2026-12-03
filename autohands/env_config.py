"""Per-script environment variable configuration.

Loads the profile yaml and builds a tailored environment dict for each script,
applying defaults and per-pattern overrides.
"""

import os
import re
import shlex
from pathlib import Path
from typing import Dict, List, Optional

import yaml


# The workspace-behavioural env family (PYAUTO_*) is owned by the profiles,
# never by the runner's shell: a PYAUTO_ var's value for a script run must be a
# function of (profile, script), and absence must mean "the library default",
# not "whatever leaked from a developer's rc or an unrelated CI step". So the
# whole prefix is scrubbed from the base env before the profile is layered on
# (docs/env_profile_redesign.md §5, #161 step 3).
#
# Only PYAUTO_* is scrubbed — NOT infrastructure/reproducibility vars (PATH,
# PYTHONPATH, JAX_ENABLE_X64, NUMBA_CACHE_DIR, MPLCONFIGDIR, …). Those are set
# identically by the profiles and the CI step env, so ambient-vs-profile never
# causes a reproducibility bug for them, and a deny-by-default allowlist over
# them would risk breaking the least-exercised, highest-consequence release
# path on a single missed key. The audit's actual leak is the PYAUTO_ family.
MANAGED_ENV_PREFIXES = ("PYAUTO_",)


# Diagnostics defaults layered onto the base env BEFORE the profile, so a
# profile that genuinely wants a different value can still override them.
#
# JAX_TRACEBACK_FILTERING=off: JAX strips its own internal frames from a
# traceback by default, which for a failure raised *inside* JAX leaves only
# the "For simplicity, JAX has removed its internal frames..." notice and no
# exception. A gate whose error messages are filtered away costs a night to
# diagnose — that is exactly what happened on 2026-07-30, when two release
# shards failed on an OOM whose message was eaten and read as an unrelated
# failure (PyAutoLabs/PyAutoFit#1452). The runner is non-interactive and its
# output is the only diagnostic artifact, so full frames always beat tidy ones
# here. This is an infrastructure/diagnostics var, not a PYAUTO_ workspace-
# behaviour var, so it is not part of the scrubbed managed family above.
# `PYTHONUNBUFFERED` and `PYTHONFAULTHANDLER` are here for the same reason, and
# they are what a *hang* needs rather than what a crash needs.
#
# The runners capture output through `subprocess.PIPE`. A pipe is not a tty, so
# a child's `print()` is BLOCK-buffered and flushed only at exit, while
# `logging` goes to stderr and arrives immediately. A script killed at its cap
# never exits cleanly, so its entire stdout buffer dies with it: every
# "and then silence" tail in the JAX-stall campaign
# (PyAutoLabs/PyAutoFit#1528) is silence of stderr only, with the script's own
# progress prints thrown away. Five scripts were quarantined across the two
# test workspaces on evidence that had been truncated before anyone read it.
# Unbuffered, the last line a killed script printed survives, which is usually
# enough to name the block it was in.
#
# `PYTHONFAULTHANDLER` then installs faulthandler's signal handlers, which is
# what makes the SIGABRT in `build_util.kill_group` produce a stack. It is a
# C-level handler and does not need the GIL, so it still reports when the
# process is parked inside a C extension -- which for a hung scientific script
# is exactly where it is.
#
# All three are infrastructure/diagnostics vars, not PYAUTO_ workspace-behaviour
# vars, so they are not part of the scrubbed managed family above.
DIAGNOSTIC_ENV_DEFAULTS = {
    "JAX_TRACEBACK_FILTERING": "off",
    "PYTHONUNBUFFERED": "1",
    "PYTHONFAULTHANDLER": "1",
}


# --- In-file env declarations (docs/env_profile_redesign.md §10) --------------
#
# A script declares the workspace-behaviour vars it wants RELEASED (unset), or
# SET, via a single bottom-of-file `__Env__` docstring section carrying an
# `ENV: <tokens>` line. There are two token tables:
#
#   * RELEASING tokens (``ENV_DECLARATION_TOKENS``, below) unset their managed
#     var(s) AFTER the profile's defaults/overrides/derivation are applied, so
#     the var falls back to the library default — which for all four vars is the
#     "absent == off == '0'" state (verified against the reader code, docs §10).
#     This is exactly the semantics of a profile `unset:` list, which is what
#     makes the profile->declaration migration a provable no-op (empty
#     resolved-env diff).
#   * SETTING tokens (``ENV_SETTING_TOKENS``, further down) set their var(s) to a
#     fixed value in EVERY profile — the inverse of a releasing token. Kept in a
#     separate table so everything that reads the releasing map (the dataset
#     allowlist guard, ``DECLARABLE_ENV_VARS``) is unaffected.
#
# Within one declaration, setting tokens apply FIRST and releasing tokens SECOND,
# so `ENV: test_mode full_datasets` runs in test mode at full resolution
# (PYAUTO_TEST_MODE=2, PYAUTO_FAST_PLOTS=1, PYAUTO_SMALL_DATASETS absent). A
# releasing token that releases a setting token's defining var (`test_mode` with
# `real_search` or `real_output`) is a contradiction and raises.
#
# The releasing token map (a token may release more than one var):
# NOTE `real_output` is a SUPERSET token -- it releases all four managed vars at
# once. When auditing "which scripts still run capped / on NumPy / in test mode",
# a script declaring `real_output` is already released on every one of them.
# Treating the map as four single-var tokens under-counts the released set and
# reports such a script as an offender; that mis-read cost real time during a
# cross-workspace audit. Derive membership from this map rather than hardcoding
# a token list -- see `check_dataset_allowlist._releasing_tokens`.
ENV_DECLARATION_TOKENS: Dict[str, tuple] = {
    "jax": ("PYAUTO_DISABLE_JAX",),
    "full_datasets": ("PYAUTO_SMALL_DATASETS",),
    "real_plots": ("PYAUTO_FAST_PLOTS",),
    "real_search": ("PYAUTO_TEST_MODE",),
    "real_output": (
        "PYAUTO_DISABLE_JAX",
        "PYAUTO_SMALL_DATASETS",
        "PYAUTO_FAST_PLOTS",
        "PYAUTO_TEST_MODE",
    ),
}

# The four vars a declaration can release — the union of every token's targets.
# Used by the validator's --strict-declarations gate to decide whether a profile
# override's effect is fully expressible as an in-file declaration.
DECLARABLE_ENV_VARS = frozenset(
    var for vars_ in ENV_DECLARATION_TOKENS.values() for var in vars_
)

# SETTING tokens: each sets its vars to the given values in EVERY profile,
# applied before the releasing tokens of the same declaration (see the comment
# block above). `test_mode` is the inverse of `real_search`: a script that tests
# a code path other than the sampler (e.g. database scraping) declares it so it
# runs with the sampler skipped in smoke AND release, instead of being listed in
# a profile override. JAX is untouched.
ENV_SETTING_TOKENS: Dict[str, Dict[str, str]] = {
    "test_mode": {
        "PYAUTO_TEST_MODE": "2",
        "PYAUTO_SMALL_DATASETS": "1",
        "PYAUTO_FAST_PLOTS": "1",
    },
}

# The var(s) that DEFINE each setting token. Releasing one of these in the same
# declaration contradicts the token (`test_mode real_search`) and raises; the
# token's other vars may be released to refine it (`test_mode full_datasets`).
_SETTING_TOKEN_DEFINING_VARS: Dict[str, tuple] = {
    "test_mode": ("PYAUTO_TEST_MODE",),
}

# Every valid declaration token, releasing or setting.
ALL_ENV_TOKENS = frozenset(ENV_DECLARATION_TOKENS) | frozenset(ENV_SETTING_TOKENS)

# A declaration takes ONE on-disk form (docs/env_profile_redesign.md §10): an
# ``__Env__`` SECTION appended INSIDE an existing docstring — at the end of the
# final docstring in user-facing scripts, at the end of the module docstring in
# ``_test`` scripts (multiple ``__Section__`` headers share one docstring; they
# are never close-then-reopened). A standalone ``__Env__``-only docstring is the
# fallback for a script with no adjacent docstring.
#
#       """
#       Overview / tutorial prose ...
#
#       __Env__ (Developer Only)
#       ...
#       ENV: full_datasets
#       """
#   The header is a column-0 ``__Env__`` line ANYWHERE inside the block (a
#   trailing parenthetical such as ``(Developer Only)`` is allowed); exactly one
#   ``ENV: <tokens>`` line (no leading ``#``) must follow it before the closing
#   delimiter.
#
# The legacy ``# ENV:`` comment form was REMOVED once every repo migrated to the
# ``__Env__`` section (PyAutoHands#189/#190 + the workspace migrations): a
# ``# ENV:`` line anchored at column 0 now RAISES rather than parses. A file may
# carry at most one ``__Env__`` section; a second is a duplicate error. The
# parser stays deliberately line-based (no ``ast``), consistent with the rest of
# this module.
#
# ``_ENV_DECLARATION_RE`` is retained only to DETECT the removed comment form and
# raise on it (``add_notebook_quotes.strip_env_declarations`` also strips such
# lines defensively when generating notebooks/markdown).
_ENV_DECLARATION_RE = re.compile(r"^# ENV:(?P<tokens>.*)$")
# A bare triple-quote delimiter alone on its line (opens/closes a docstring),
# with the optional raw-string prefix an opener may carry. Missing the ``r``
# form would be silent and worse than a crash: the scan walks past the opener,
# matches the block's CLOSER as an opener instead, and every docstring parity
# after it inverts — so an ``__Env__`` section lower down is read as if it were
# outside a docstring and its ``ENV:`` declaration is lost without a word.
_DOCSTRING_DELIM_RE = re.compile(r"^[rR]?(?:\"\"\"|''')\s*$")
# The ``__Env__`` docstring header — the section marker, optional trailing text
# (e.g. a ``(Developer Only)`` note).
_ENV_SECTION_HEADER_RE = re.compile(r"^__Env__\b")
# The declaration line INSIDE an ``__Env__`` section: ``ENV: <tokens>`` (no #).
_ENV_SECTION_LINE_RE = re.compile(r"^ENV:\s+(?P<tokens>.*)$")

_DUPLICATE_DECLARATION_MSG = (
    "more than one env declaration (at most one '__Env__' docstring section "
    "is allowed)"
)


def _validate_tokens(path: Path, tokens: List[str]) -> None:
    """Raise if any token is unknown (in neither the releasing nor the setting
    table), or if a releasing token releases a setting token's defining var."""
    for token in tokens:
        if token not in ALL_ENV_TOKENS:
            raise ValueError(
                f"{path}: unknown env declaration token '{token}' "
                f"(allowed: {', '.join(sorted(ALL_ENV_TOKENS))})"
            )
    for setting in tokens:
        for var in _SETTING_TOKEN_DEFINING_VARS.get(setting, ()):
            for releasing in tokens:
                if var in ENV_DECLARATION_TOKENS.get(releasing, ()):
                    raise ValueError(
                        f"{path}: contradictory env declaration tokens "
                        f"'{setting}' and '{releasing}' ('{setting}' sets {var}, "
                        f"'{releasing}' releases it)"
                    )


def read_env_declaration(path) -> Optional[List[str]]:
    """Return the declared env tokens for a script, or None if it declares none.

    Scans the whole file line-by-line (scripts are small) for the single
    declaration — the bottom-of-file ``__Env__`` docstring-section form
    (docs/env_profile_redesign.md §10). Returns the list of token strings (each a
    key of ``ENV_DECLARATION_TOKENS`` or ``ENV_SETTING_TOKENS``); an empty
    ``ENV:`` line returns ``[]``.

    The legacy ``# ENV:`` comment form was REMOVED after every repo migrated to
    the ``__Env__`` section: a ``# ENV:`` line anchored at column 0 now RAISES
    (loud beats a silently-ignored declaration).

    Raises
    ------
    ValueError
        If the file carries a removed ``# ENV:`` comment-form line, if it carries
        more than one ``__Env__`` section, if an ``__Env__`` section has no (or
        more than one) ``ENV:`` line, if a token is in neither token table, or
        if a releasing token releases a setting token's defining var (e.g.
        ``test_mode real_search``) — loud beats silent, in both the resolver and
        the validator (which catches and reports it as a config error).
    """
    path = Path(path)
    lines = path.read_text().splitlines()
    n = len(lines)

    # Comment form (REMOVED): any `# ENV:` line anchored at column 0 now raises —
    # every repo migrated to the `__Env__` docstring section (docs §10). Checked
    # in its own pass so the removal is loud wherever the line appears.
    for line in lines:
        if _ENV_DECLARATION_RE.match(line) is not None:
            raise ValueError(
                f"{path}: the '# ENV:' comment form was removed — declare env "
                "requirements in an '__Env__' docstring section instead "
                "(docs/env_profile_redesign.md §10)"
            )

    # Docstring form: scan each bare `"""`/`'''` block for a column-0 `__Env__`
    # header appended ANYWHERE inside it (docs §10) — the header may sit at the
    # end of a docstring that opens with module/tutorial prose (the canonical
    # merged form), or be the block's only content (the standalone fallback for a
    # script with no adjacent docstring). Exactly one `ENV: <tokens>` line must
    # follow the header before the block's closing delimiter.
    tokens: Optional[List[str]] = None
    i = 0
    while i < n:
        line = lines[i]

        if _DOCSTRING_DELIM_RE.match(line):
            # Find the block's closing delimiter and every column-0 `__Env__`
            # header inside it.
            closing = None
            header_idxs: List[int] = []
            k = i + 1
            while k < n:
                if _DOCSTRING_DELIM_RE.match(lines[k]):
                    closing = k
                    break
                if _ENV_SECTION_HEADER_RE.match(lines[k]):
                    header_idxs.append(k)
                k += 1

            if header_idxs:
                # Two headers in one block, or a header when another block already
                # declared, are both the duplicate-declaration error.
                if len(header_idxs) > 1 or tokens is not None:
                    raise ValueError(f"{path}: {_DUPLICATE_DECLARATION_MSG}")
                header = header_idxs[0]
                end = closing if closing is not None else n
                section_tokens: Optional[List[str]] = None
                for m in range(header + 1, end):
                    em = _ENV_SECTION_LINE_RE.match(lines[m].strip())
                    if em is not None:
                        if section_tokens is not None:
                            raise ValueError(
                                f"{path}: more than one 'ENV:' line inside the "
                                "'__Env__' docstring section (exactly one is "
                                "allowed)"
                            )
                        section_tokens = em.group("tokens").split()
                if section_tokens is None:
                    raise ValueError(
                        f"{path}: '__Env__' docstring section has no 'ENV:' line "
                        "(it must contain exactly one)"
                    )
                tokens = section_tokens
                _validate_tokens(path, tokens)

            # Skip past the whole block (env or not) — declarations only live in
            # `__Env__` sections, so nothing else inside a docstring is scanned.
            i = (closing + 1) if closing is not None else n
            continue

        i += 1

    return tokens


def _declaration_source_path(file: Path) -> Optional[Path]:
    """Resolve the on-disk source file whose ``__Env__`` declaration governs ``file``.

    The ``file`` argument reaches us in different forms from different callers
    (all keeping the fixed positional signature — no vendored copy is edited):

    * per-PR gate (``run_smoke.py``): a path RELATIVE to ``scripts/``, e.g.
      ``imaging/model_fit.py`` (or ``imaging/model_fit.ipynb`` for a notebook),
      with cwd = workspace root;
    * mega-run script runner (``build_util.execute_scripts_in_folder`` via
      ``run_python.py``): an ABSOLUTE path under ``scripts/``;
    * mega-run notebook runner (``build_util.execute_notebooks_in_folder`` via
      ``run.py``): an ABSOLUTE path under ``notebooks/``.

    A ``.ipynb`` entry is first mapped to its ``.py`` source — notebooks are
    generated from scripts and the declaration lives in the script.

    Candidate order (first existing wins):
      1. ``Path(file)`` as given — the absolute script path from the mega-run
         script runner, or any scripts/-prefixed path;
      2. ``Path("scripts") / file`` relative to cwd — the per-PR gate's
         scripts-relative path;
      3. the ``notebooks/`` -> ``scripts/`` mirror path — the mega-run notebook
         runner's absolute path under ``notebooks/`` maps to the source script
         under ``scripts/``.

    Returns None when no candidate exists on disk (no declaration). The
    validator, which walks the real ``scripts/`` tree, is the drift catcher —
    the resolver stays silent so a moved/absent file never crashes a run.
    """
    src = Path(file)
    if src.suffix == ".ipynb":
        src = src.with_suffix(".py")

    candidates = [src, Path("scripts") / src]

    parts = src.parts
    if "notebooks" in parts:
        # Swap the LAST 'notebooks' segment for 'scripts' (mirror layout).
        idx = len(parts) - 1 - parts[::-1].index("notebooks")
        candidates.append(Path(*parts[:idx], "scripts", *parts[idx + 1 :]))

    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


# The per-script env profile filename for each kind. The legacy env_vars*.yaml
# names died at #161 step-6 stage 3 — canonical names only.
PROFILE_NAMES = {
    "smoke": "profile_smoke.yaml",
    "release": "profile_release.yaml",
}

# The legacy env_vars*.yaml names, kept only so the validator can raise a
# targeted "you renamed away from this" error if one creeps back.
LEGACY_PROFILE_NAMES = {
    "env_vars.yaml": "profile_smoke.yaml",
    "env_vars_release.yaml": "profile_release.yaml",
}


def find_profile(build_dir: Path, kind: str) -> Optional[Path]:
    """Return the canonical profile file of the given kind ("smoke"/"release")
    in ``build_dir``, or None if it does not exist.

    The legacy ``env_vars*.yaml`` names died at #161 step-6 stage 3.
    """
    candidate = build_dir / PROFILE_NAMES[kind]
    return candidate if candidate.is_file() else None


def load_env_config(config_path: Path) -> dict:
    """Load and return the parsed profile yaml."""
    with open(config_path) as f:
        return yaml.safe_load(f)


def build_env_for_script(
    file: Path,
    env_config: Optional[dict],
) -> Optional[Dict[str, str]]:
    """Build the environment dict for a given script or notebook.

    Parameters
    ----------
    file
        Path to the script or notebook being executed.
    env_config
        Parsed env config from load_env_config(), or None.

    Returns
    -------
    A dict suitable for subprocess.run(env=...), or None when env_config
    is None (inherit parent environment unchanged).

    The ambient environment is inherited EXCEPT for the managed PYAUTO_* family
    (see ``MANAGED_ENV_PREFIXES``), which is stripped before defaults/overrides
    are applied — so an ambient ``PYAUTO_DISABLE_JAX`` / ``PYAUTO_SKIP_*`` the
    profile is silent on cannot leak into the script run.

    ``DIAGNOSTIC_ENV_DEFAULTS`` is then layered on BEFORE ``apply_profile``, so
    every profiled run gets full JAX tracebacks while a profile that sets the
    same key still wins. Returning ``None`` for a profile-less run is
    deliberate and unchanged: that path's contract is "inherit the parent
    environment unchanged", so the developer's own shell governs there.
    """
    if env_config is None:
        return None

    env = os.environ.copy()
    for key in list(env):
        if key.startswith(MANAGED_ENV_PREFIXES):
            del env[key]

    env.update(DIAGNOSTIC_ENV_DEFAULTS)

    return apply_profile(env, file, env_config)


def apply_profile(
    env: Dict[str, str],
    file: Path,
    env_config: dict,
) -> Dict[str, str]:
    """Apply a profile to a base env dict: defaults, then overrides in order,
    then the JAX-marker derivation (when the profile opts in), then the script's
    own in-file ``__Env__`` declaration.

    The single resolution path shared by the runner (``build_env_for_script``,
    base = scrubbed ambient env) and the validator (``resolve_clean``, base =
    empty dict) — docs/env_profile_redesign.md §5. Mutates and returns ``env``.

    Precedence (last wins): scrub -> defaults -> overrides -> derivation ->
    declarations (setting tokens, then releasing tokens). Declarations are
    applied LAST so no profile pattern can silently defeat a script's declared
    intent (docs §10).
    """
    for key, value in (env_config.get("defaults") or {}).items():
        env[key] = str(value)

    file = Path(file)

    for override in env_config.get("overrides") or []:
        pattern = override["pattern"]
        if _pattern_matches(file, pattern):
            for var_name in override.get("unset") or []:
                env.pop(var_name, None)
            for key, value in (override.get("set") or {}).items():
                env[key] = str(value)

    # The derivation rule (docs/env_profile_redesign.md §3): a profile that
    # declares `derive_jax_markers: true` runs JAX-marked scripts with JAX on.
    # Applied last — the marker set is derived from names, never enumerated,
    # so a profile override cannot (and must not) carve exceptions out of it.
    if env_config.get("derive_jax_markers") and is_jax_marked(file):
        env["PYAUTO_DISABLE_JAX"] = "0"

    # In-file declaration (docs/env_profile_redesign.md §10), applied LAST.
    # Setting tokens first (each SETS its vars to fixed values), then releasing
    # tokens (each UNSETS its managed var(s), so the var falls back to the
    # library default == absent == "0"/off). So `test_mode full_datasets` gives
    # test mode at full resolution. read_env_declaration RAISES on an unknown
    # token, a contradictory pair or a duplicate section — loud beats silent in
    # the resolver too.
    source = _declaration_source_path(file)
    if source is not None:
        tokens = read_env_declaration(source) or []
        for token in tokens:
            for var, value in ENV_SETTING_TOKENS.get(token, {}).items():
                env[var] = value
        for token in tokens:
            for var in ENV_DECLARATION_TOKENS.get(token, ()):
                env.pop(var, None)

    return env


def args_for_script(
    file: Path,
    env_config: Optional[dict],
) -> List[str]:
    """Return CLI args to append after the script path, based on env_config.

    Reads the ``args_default`` field of the profile yaml — a single string
    that is shlex-split into argv tokens and appended to every
    ``python <script>`` invocation. Used by workspaces whose scripts
    require CLI args (e.g. euclid needs ``--dataset`` and ``--sample``).
    Mirrors the semantics of ``args_default`` in the ``/smoke_test`` skill.

    Returns ``[]`` when env_config is None, args_default is missing, or
    args_default is empty/whitespace — making this a no-op for every
    workspace that does not opt in.
    """
    if env_config is None:
        return []
    raw = env_config.get("args_default", "")
    if not raw or not str(raw).strip():
        return []
    return shlex.split(str(raw))


def is_jax_marked(script: Path) -> bool:
    """The derivation rule: a script is JAX-intent iff a path segment starts
    with ``jax_`` or a segment/stem ends with ``_jax`` or ``_jit``
    (docs/env_profile_redesign.md §3). A mid-stem marker (``*_jit_*``) does
    NOT match — files carry the marker as a prefix/suffix, by convention."""
    for part in Path(script).parts:
        stem = part[:-3] if part.endswith(".py") else part
        if stem.startswith("jax_") or stem.endswith("_jax") or stem.endswith("_jit"):
            return True
    return False


def _pattern_matches(file: Path, pattern: str) -> bool:
    """Match a pattern against a file path.

    Patterns containing '/' are substring-matched against the file's full
    path **including extension** — so a pattern may include ``.py`` to anchor
    against the script form (e.g. ``imaging/visualization.py`` matches
    ``scripts/imaging/visualization.py`` but not
    ``scripts/imaging/visualization_jax.py``). Patterns without '/' match the
    file stem exactly. Same convention as build_util.should_skip().
    """
    if "/" in pattern:
        return pattern in str(file)
    else:
        return file.stem == pattern
