"""Unit tests for autohands/env_config.py — args_for_script() in particular.

build_env_for_script() is exercised indirectly by
test_workspace_config_precedence.py; here we focus on the args_default
plumbing added for workspaces whose scripts require CLI args (euclid).
"""

import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).parent.parent
AUTOHANDS_DIR = PROJECT_ROOT / "autohands"
sys.path.insert(0, str(AUTOHANDS_DIR))

from env_config import args_for_script  # noqa: E402


FAKE_FILE = Path("scripts/fake.py")


def test_args_for_script_none_env_config_returns_empty():
    assert args_for_script(FAKE_FILE, None) == []


def test_args_for_script_missing_key_returns_empty():
    assert args_for_script(FAKE_FILE, {"defaults": {"FOO": "bar"}}) == []


def test_args_for_script_empty_string_returns_empty():
    assert args_for_script(FAKE_FILE, {"args_default": ""}) == []


def test_args_for_script_whitespace_only_returns_empty():
    assert args_for_script(FAKE_FILE, {"args_default": "   \t  "}) == []


def test_args_for_script_simple_args():
    assert args_for_script(
        FAKE_FILE,
        {"args_default": "--dataset=foo --sample=bar"},
    ) == ["--dataset=foo", "--sample=bar"]


def test_args_for_script_quoted_arg_with_space():
    # shlex.split honours quoting so values containing spaces stay together.
    assert args_for_script(
        FAKE_FILE,
        {"args_default": '--name="a b" --flag'},
    ) == ["--name=a b", "--flag"]


# --- scrubbed baseline (docs/env_profile_redesign.md §5, #161 step 3) ---------
import os  # noqa: E402
from env_config import build_env_for_script  # noqa: E402


def test_ambient_pyauto_var_the_profile_is_silent_on_is_scrubbed(monkeypatch):
    # The audit's real leak: an ambient PYAUTO_ var the profile never mentions
    # must NOT reach the script (e.g. a developer's shell rc).
    monkeypatch.setenv("PYAUTO_SKIP_API_GATE", "1")
    env = build_env_for_script(Path("scripts/x.py"), {"defaults": {"PYAUTO_TEST_MODE": "2"}})
    assert "PYAUTO_SKIP_API_GATE" not in env
    assert env["PYAUTO_TEST_MODE"] == "2"


def test_profile_value_wins_over_ambient_for_a_managed_pyauto_key(monkeypatch):
    monkeypatch.setenv("PYAUTO_DISABLE_JAX", "1")
    env = build_env_for_script(Path("scripts/x.py"), {"defaults": {"PYAUTO_DISABLE_JAX": "0"}})
    assert env["PYAUTO_DISABLE_JAX"] == "0"


def test_non_pyauto_infra_vars_pass_through(monkeypatch):
    # Only PYAUTO_* is scrubbed — infra/reproducibility vars are untouched.
    monkeypatch.setenv("NUMBA_CACHE_DIR", "/tmp/numba")
    monkeypatch.setenv("PYTHONPATH", "/libs")
    monkeypatch.setenv("JAX_ENABLE_X64", "True")
    env = build_env_for_script(Path("scripts/x.py"), {"defaults": {"PYAUTO_TEST_MODE": "2"}})
    assert env["NUMBA_CACHE_DIR"] == "/tmp/numba"
    assert env["PYTHONPATH"] == "/libs"
    assert env["JAX_ENABLE_X64"] == "True"


def test_none_config_inherits_unchanged(monkeypatch):
    monkeypatch.setenv("PYAUTO_SKIP_API_GATE", "1")
    assert build_env_for_script(Path("scripts/x.py"), None) is None


# --- Diagnostics defaults (PyAutoLabs/PyAutoFit#1452) -------------------------


def test_jax_traceback_filtering_off_by_default(monkeypatch):
    # A JAX failure inside the runner must show its real frames: on 2026-07-30
    # the filter ate an OOM's exception and the failure read as unrelated.
    monkeypatch.delenv("JAX_TRACEBACK_FILTERING", raising=False)
    env = build_env_for_script(Path("scripts/x.py"), {"defaults": {"PYAUTO_TEST_MODE": "2"}})
    assert env["JAX_TRACEBACK_FILTERING"] == "off"


def test_diagnostic_default_overrides_ambient(monkeypatch):
    # An ambient value must not silently re-enable filtering for a profiled run.
    monkeypatch.setenv("JAX_TRACEBACK_FILTERING", "on")
    env = build_env_for_script(Path("scripts/x.py"), {"defaults": {"PYAUTO_TEST_MODE": "2"}})
    assert env["JAX_TRACEBACK_FILTERING"] == "off"


def test_profile_can_still_override_diagnostic_default(monkeypatch):
    # Layered BEFORE apply_profile, so an explicit profile value still wins.
    monkeypatch.delenv("JAX_TRACEBACK_FILTERING", raising=False)
    env = build_env_for_script(
        Path("scripts/x.py"), {"defaults": {"JAX_TRACEBACK_FILTERING": "on"}}
    )
    assert env["JAX_TRACEBACK_FILTERING"] == "on"


def test_profile_override_pattern_can_set_diagnostic_default(monkeypatch):
    monkeypatch.delenv("JAX_TRACEBACK_FILTERING", raising=False)
    cfg = {
        "defaults": {"PYAUTO_TEST_MODE": "2"},
        "overrides": [
            {"pattern": "scripts/x.py", "set": {"JAX_TRACEBACK_FILTERING": "on"}}
        ],
    }
    assert build_env_for_script(Path("scripts/x.py"), cfg)["JAX_TRACEBACK_FILTERING"] == "on"
    assert build_env_for_script(Path("scripts/y.py"), cfg)["JAX_TRACEBACK_FILTERING"] == "off"


def test_diagnostic_default_absent_from_profileless_run(monkeypatch):
    # The None path's contract is unchanged: parent env inherited verbatim.
    assert build_env_for_script(Path("scripts/x.py"), None) is None


# --- JAX-marker derivation (docs/env_profile_redesign.md §3, #161 step 4) -----
from env_config import is_jax_marked  # noqa: E402

DERIVING_RELEASE = {
    "defaults": {"PYAUTO_DISABLE_JAX": "1"},
    "derive_jax_markers": True,
}


def test_derivation_enables_jax_for_marked_script():
    env = build_env_for_script(Path("scripts/jax_assertions/nnls.py"), DERIVING_RELEASE)
    assert env["PYAUTO_DISABLE_JAX"] == "0"


def test_derivation_leaves_unmarked_script_on_default():
    env = build_env_for_script(Path("scripts/imaging/run.py"), DERIVING_RELEASE)
    assert env["PYAUTO_DISABLE_JAX"] == "1"


def test_no_derivation_key_means_no_derivation():
    cfg = {"defaults": {"PYAUTO_DISABLE_JAX": "1"}}
    env = build_env_for_script(Path("scripts/jax_assertions/nnls.py"), cfg)
    assert env["PYAUTO_DISABLE_JAX"] == "1"


def test_derivation_applies_after_overrides():
    # The marker set is derived, never enumerated — an override cannot carve
    # a marked script back out of it.
    cfg = {
        "defaults": {"PYAUTO_DISABLE_JAX": "1"},
        "overrides": [
            {"pattern": "jax_assertions/", "set": {"PYAUTO_DISABLE_JAX": "1"}}
        ],
        "derive_jax_markers": True,
    }
    env = build_env_for_script(Path("scripts/jax_assertions/nnls.py"), cfg)
    assert env["PYAUTO_DISABLE_JAX"] == "0"


def test_is_jax_marked_prefix_suffix_forms():
    assert is_jax_marked(Path("scripts/jax_grad/run.py"))
    assert is_jax_marked(Path("scripts/hessian_jax.py"))
    assert is_jax_marked(Path("scripts/imaging/modeling_visualization_jit.py"))
    assert not is_jax_marked(Path("scripts/imaging/visualization.py"))


def test_is_jax_marked_mid_stem_marker_does_not_match():
    # The decided shape (human, 2026-07-23): mid-stem markers are NOT matched;
    # such files are renamed to carry the suffix (e.g.
    # modeling_visualization_jit_delaunay.py -> ..._delaunay_jit.py).
    assert not is_jax_marked(
        Path("scripts/imaging/modeling_visualization_jit_delaunay.py")
    )
    assert is_jax_marked(
        Path("scripts/imaging/modeling_visualization_delaunay_jit.py")
    )


# --- In-file env declarations (docs/env_profile_redesign.md §10) --------------
import pytest  # noqa: E402
from env_config import (  # noqa: E402
    ENV_DECLARATION_TOKENS,
    apply_profile,
    read_env_declaration,
)


def _write_script(tmp_path, rel, body):
    p = tmp_path / "scripts" / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(body)
    return p


def test_read_declaration_none_when_absent(tmp_path):
    p = _write_script(tmp_path, "imaging/x.py", "import autolens as al\n")
    assert read_env_declaration(p) is None


def test_read_declaration_comment_form_removed_raises(tmp_path):
    # The legacy `# ENV:` comment form was removed once every repo migrated to
    # the `__Env__` section — a column-0 `# ENV:` line now raises rather than
    # parsing (docs/env_profile_redesign.md §10). The valid-parse / empty-tokens
    # / unknown-token / duplicate cases now live in docstring form below.
    p = _write_script(tmp_path, "imaging/x.py", "# ENV: jax full_datasets\nimport al\n")
    with pytest.raises(ValueError, match="the '# ENV:' comment form was removed"):
        read_env_declaration(p)


# --- Docstring form: the canonical `__Env__` section (docs §10) ---------------

_ENV_SECTION_BOTTOM = (
    'import autolens as al\n'
    'code()\n'
    '\n'
    '"""\n'
    '__Env__ (Developer Only)\n'
    '\n'
    'Not user documentation: this section configures the test harness.\n'
    '\n'
    'ENV: full_datasets\n'
    '"""\n'
)

_ENV_SECTION_TOP = (
    '"""\n'
    'Title\n'
    '=====\n'
    '"""\n'
    '"""\n'
    '__Env__\n'
    '\n'
    'Test-harness configuration.\n'
    '\n'
    'ENV: jax full_datasets\n'
    '"""\n'
    'import autolens as al\n'
)


def test_read_declaration_docstring_bottom_section(tmp_path):
    p = _write_script(tmp_path, "imaging/x.py", _ENV_SECTION_BOTTOM)
    assert read_env_declaration(p) == ["full_datasets"]


def test_read_declaration_docstring_top_section(tmp_path):
    # `_test`-repo placement: `__Env__` immediately after the module docstring.
    p = _write_script(tmp_path, "imaging/x.py", _ENV_SECTION_TOP)
    assert read_env_declaration(p) == ["jax", "full_datasets"]


def test_read_declaration_docstring_plain_header_no_parenthetical(tmp_path):
    body = '"""\n__Env__\n\nrationale.\n\nENV: real_output\n"""\n'
    p = _write_script(tmp_path, "imaging/x.py", body)
    assert read_env_declaration(p) == ["real_output"]


def test_read_declaration_merged_at_end_of_final_docstring(tmp_path):
    # Canonical user-facing form: `__Env__` is a section appended INSIDE the
    # final docstring, after its tutorial prose (not a close-then-reopen block).
    body = (
        'import autolens as al\n'
        'code()\n'
        '\n'
        '"""\n'
        'Wrap Up\n'
        '-------\n'
        '\n'
        'Closing tutorial prose.\n'
        '\n'
        '__Env__ (Developer Only)\n'
        '\n'
        'Developer-only note.\n'
        '\n'
        'ENV: full_datasets\n'
        '"""\n'
    )
    p = _write_script(tmp_path, "imaging/x.py", body)
    assert read_env_declaration(p) == ["full_datasets"]


def test_read_declaration_merged_at_end_of_module_docstring(tmp_path):
    # Canonical `_test` form: `__Env__` appended to the END of the module
    # docstring, after the overview prose.
    body = (
        '"""\n'
        'Overview\n'
        '========\n'
        '\n'
        'This script does X.\n'
        '\n'
        '__Env__\n'
        '\n'
        'Test-harness note.\n'
        '\n'
        'ENV: jax full_datasets\n'
        '"""\n'
        'import autolens as al\n'
    )
    p = _write_script(tmp_path, "imaging/x.py", body)
    assert read_env_declaration(p) == ["jax", "full_datasets"]


def test_read_declaration_two_env_headers_in_one_docstring_raises(tmp_path):
    # Two `__Env__` headers sharing one docstring block = duplicate declaration.
    body = (
        '"""\n'
        'Prose.\n'
        '\n'
        '__Env__\n'
        '\n'
        'ENV: jax\n'
        '\n'
        '__Env__\n'
        '\n'
        'ENV: real_plots\n'
        '"""\n'
    )
    p = _write_script(tmp_path, "imaging/x.py", body)
    with pytest.raises(ValueError, match="more than one env declaration"):
        read_env_declaration(p)


def test_read_declaration_docstring_unknown_token_raises(tmp_path):
    body = '"""\n__Env__\n\nENV: jax nonsense\n"""\n'
    p = _write_script(tmp_path, "imaging/x.py", body)
    with pytest.raises(ValueError, match="unknown env declaration token 'nonsense'"):
        read_env_declaration(p)


def test_read_declaration_docstring_missing_env_line_raises(tmp_path):
    body = '"""\n__Env__\n\njust prose, no ENV line.\n"""\n'
    p = _write_script(tmp_path, "imaging/x.py", body)
    with pytest.raises(ValueError, match="no 'ENV:' line"):
        read_env_declaration(p)


def test_read_declaration_docstring_empty_env_tokens_raises(tmp_path):
    # The docstring form cannot express an empty token list: a bare `ENV:` line
    # (the old comment form's `# ENV:` -> [] case) is not a valid ENV line, so
    # the section reads as having no ENV: line at all.
    body = '"""\n__Env__\n\nENV:\n"""\n'
    p = _write_script(tmp_path, "imaging/x.py", body)
    with pytest.raises(ValueError, match="no 'ENV:' line"):
        read_env_declaration(p)


def test_read_declaration_docstring_two_env_lines_raises(tmp_path):
    body = '"""\n__Env__\n\nENV: jax\nENV: real_plots\n"""\n'
    p = _write_script(tmp_path, "imaging/x.py", body)
    with pytest.raises(ValueError, match="more than one 'ENV:' line"):
        read_env_declaration(p)


def test_read_declaration_comment_form_raises_even_with_docstring_section(tmp_path):
    # The removed comment form raises even when a valid `__Env__` section is also
    # present — the column-0 `# ENV:` line is the removal trigger.
    body = '# ENV: jax\ncode\n"""\n__Env__\n\nENV: real_plots\n"""\n'
    p = _write_script(tmp_path, "imaging/x.py", body)
    with pytest.raises(ValueError, match="the '# ENV:' comment form was removed"):
        read_env_declaration(p)


def test_read_declaration_two_docstring_sections_raises(tmp_path):
    body = (
        '"""\n__Env__\n\nENV: jax\n"""\n'
        'code\n'
        '"""\n__Env__\n\nENV: real_plots\n"""\n'
    )
    p = _write_script(tmp_path, "imaging/x.py", body)
    with pytest.raises(ValueError, match="more than one env declaration"):
        read_env_declaration(p)


def test_docstring_section_resolves_in_apply_profile(tmp_path):
    # End-to-end: a `__Env__` section releases its var just like the comment did.
    p = _write_script(tmp_path, "imaging/x.py", _ENV_SECTION_BOTTOM)
    cfg = {"defaults": {"PYAUTO_SMALL_DATASETS": "1"}}
    env = apply_profile({}, p, cfg)
    assert "PYAUTO_SMALL_DATASETS" not in env


def test_non_env_docstring_section_is_not_a_declaration(tmp_path):
    # A normal `__Contents__`-style section must not be read as a declaration.
    body = '"""\n__Contents__\n\n- item\n"""\ncode\n'
    p = _write_script(tmp_path, "imaging/x.py", body)
    assert read_env_declaration(p) is None


def test_read_declaration_anchored_not_mid_line(tmp_path):
    # A '# ENV:' that is not at column 0 (indented / trailing comment) is prose.
    p = _write_script(tmp_path, "imaging/x.py", "code  # ENV: jax\n    # ENV: jax\n")
    assert read_env_declaration(p) is None


def test_real_output_expands_to_all_four(tmp_path):
    assert set(ENV_DECLARATION_TOKENS["real_output"]) == {
        "PYAUTO_DISABLE_JAX",
        "PYAUTO_SMALL_DATASETS",
        "PYAUTO_FAST_PLOTS",
        "PYAUTO_TEST_MODE",
    }
    _write_script(tmp_path, "imaging/x.py", '"""\n__Env__\n\nENV: real_output\n"""\n')
    cfg = {
        "defaults": {
            "PYAUTO_DISABLE_JAX": "1",
            "PYAUTO_SMALL_DATASETS": "1",
            "PYAUTO_FAST_PLOTS": "1",
            "PYAUTO_TEST_MODE": "2",
            "PYAUTO_SKIP_CHECKS": "1",  # not declarable — survives
        }
    }
    env = apply_profile({}, tmp_path / "scripts" / "imaging" / "x.py", cfg)
    for var in ENV_DECLARATION_TOKENS["real_output"]:
        assert var not in env
    assert env["PYAUTO_SKIP_CHECKS"] == "1"


def test_declaration_unsets_after_default(tmp_path):
    # A profile that pins SMALL_DATASETS=1 + a script declaring full_datasets:
    # the resolved env must LACK the var (falls back to the library default).
    _write_script(
        tmp_path, "imaging/x.py", '"""\n__Env__\n\nENV: full_datasets\n"""\ncode\n'
    )
    cfg = {"defaults": {"PYAUTO_SMALL_DATASETS": "1"}}
    env = apply_profile({}, tmp_path / "scripts" / "imaging" / "x.py", cfg)
    assert "PYAUTO_SMALL_DATASETS" not in env


def test_declaration_unsets_after_override(tmp_path):
    # Declarations apply LAST — after an override that sets the var.
    _write_script(tmp_path, "imaging/x.py", '"""\n__Env__\n\nENV: jax\n"""\ncode\n')
    cfg = {
        "defaults": {},
        "overrides": [{"pattern": "imaging/", "set": {"PYAUTO_DISABLE_JAX": "1"}}],
    }
    env = apply_profile({}, tmp_path / "scripts" / "imaging" / "x.py", cfg)
    assert "PYAUTO_DISABLE_JAX" not in env


def test_declaration_resolves_via_scripts_relative_path(tmp_path, monkeypatch):
    # The per-PR gate passes a path relative to scripts/, with cwd = repo root.
    _write_script(
        tmp_path, "imaging/x.py", '"""\n__Env__\n\nENV: real_search\n"""\ncode\n'
    )
    monkeypatch.chdir(tmp_path)
    cfg = {"defaults": {"PYAUTO_TEST_MODE": "2"}}
    env = apply_profile({}, Path("imaging/x.py"), cfg)
    assert "PYAUTO_TEST_MODE" not in env


def test_notebook_entry_maps_to_source_script(tmp_path, monkeypatch):
    # A .ipynb entry resolves the declaration from its .py source under scripts/.
    _write_script(
        tmp_path, "imaging/x.py", '"""\n__Env__\n\nENV: real_plots\n"""\ncode\n'
    )
    monkeypatch.chdir(tmp_path)
    cfg = {"defaults": {"PYAUTO_FAST_PLOTS": "1"}}
    env = apply_profile({}, Path("imaging/x.ipynb"), cfg)
    assert "PYAUTO_FAST_PLOTS" not in env


def test_notebook_absolute_path_maps_notebooks_to_scripts(tmp_path):
    # The mega-run notebook runner passes an absolute path under notebooks/.
    _write_script(
        tmp_path, "imaging/x.py", '"""\n__Env__\n\nENV: real_plots\n"""\ncode\n'
    )
    nb = tmp_path / "notebooks" / "imaging" / "x.ipynb"
    nb.parent.mkdir(parents=True, exist_ok=True)
    nb.write_text("{}")
    cfg = {"defaults": {"PYAUTO_FAST_PLOTS": "1"}}
    env = apply_profile({}, nb, cfg)
    assert "PYAUTO_FAST_PLOTS" not in env


def test_declaration_absolute_script_path(tmp_path):
    # The mega-run script runner passes an absolute path under scripts/.
    p = _write_script(tmp_path, "imaging/x.py", '"""\n__Env__\n\nENV: jax\n"""\ncode\n')
    cfg = {"defaults": {"PYAUTO_DISABLE_JAX": "1"}}
    env = apply_profile({}, p, cfg)
    assert "PYAUTO_DISABLE_JAX" not in env


def test_no_declaration_leaves_env_untouched(tmp_path, monkeypatch):
    _write_script(tmp_path, "imaging/x.py", "code only\n")
    monkeypatch.chdir(tmp_path)
    cfg = {"defaults": {"PYAUTO_TEST_MODE": "2"}}
    env = apply_profile({}, Path("imaging/x.py"), cfg)
    assert env["PYAUTO_TEST_MODE"] == "2"


def test_unknown_token_raises_in_resolver(tmp_path):
    p = _write_script(tmp_path, "imaging/x.py", '"""\n__Env__\n\nENV: bogus\n"""\n')
    with pytest.raises(ValueError, match="unknown env declaration token"):
        apply_profile({}, p, {"defaults": {}})


# --- Raw-string (`r"""`) docstring openers -------------------------------------
# The workspace tutorial scripts carry LaTeX in their narrative docstrings, so
# those docstrings have to be raw (in a plain docstring `\theta` is a TAB
# followed by `heta`). `_DOCSTRING_DELIM_RE` matched a bare delimiter only, so
# an `r"""` opener was walked past and the block's CLOSER matched as an opener
# instead — parity inverted for the rest of the file and a later `__Env__`
# section was read as if it sat outside a docstring. Silent: no raise, just a
# lost `ENV:` declaration and a silently rerouted smoke profile.


def test_read_declaration_survives_an_earlier_raw_docstring(tmp_path):
    # The parity case a single-block test would miss: the RAW docstring is not
    # the one carrying the declaration. Before the fix this returned None.
    body = (
        'r"""\n'
        "Tutorial prose with LaTeX $\\theta_E$ and $\\frac{1}{2}$.\n"
        '"""\n'
        "\n"
        "import autolens as al\n"
        "code()\n"
        "\n"
        '"""\n'
        "Wrap Up\n"
        "-------\n"
        "\n"
        "__Env__\n"
        "\n"
        "ENV: full_datasets\n"
        '"""\n'
    )
    p = _write_script(tmp_path, "imaging/x.py", body)
    assert read_env_declaration(p) == ["full_datasets"]


def test_read_declaration_in_a_raw_docstring_section(tmp_path):
    # The declaration inside the raw block itself.
    body = (
        "import autolens as al\n"
        "\n"
        'r"""\n'
        "Closing prose with $\\theta_E$.\n"
        "\n"
        "__Env__\n"
        "\n"
        "ENV: jax full_datasets\n"
        '"""\n'
    )
    p = _write_script(tmp_path, "imaging/x.py", body)
    assert read_env_declaration(p) == ["jax", "full_datasets"]


def test_read_declaration_raw_prefix_forms_all_parse(tmp_path):
    # `r`/`R` against both delimiters, each identical to the unprefixed form.
    for index, prefix in enumerate(("", "r", "R")):
        for delim in ('"""', "'''"):
            body = (
                f"{prefix}{delim}\n"
                "Prose with $\\theta_E$.\n"
                f"{delim}\n"
                "\n"
                "code()\n"
                "\n"
                f"{delim}\n"
                "__Env__\n"
                "\n"
                "ENV: jax\n"
                f"{delim}\n"
            )
            p = _write_script(tmp_path, f"imaging/x{index}{len(delim)}{delim[0]}.py", body)
            assert read_env_declaration(p) == ["jax"], (prefix, delim)


# --- Hang diagnostics (PyAutoLabs/PyAutoFit#1528) -----------------------------


def test_child_stdout_is_unbuffered_by_default(monkeypatch):
    # The runners capture through a PIPE, which is not a tty, so a child's
    # print() is block-buffered and dies with the process when the cap kills
    # it. Every "and then silence" tail in the JAX-stall campaign was stderr
    # only, with the script's own progress prints already discarded.
    monkeypatch.delenv("PYTHONUNBUFFERED", raising=False)
    env = build_env_for_script(Path("scripts/x.py"), {"defaults": {"PYAUTO_TEST_MODE": "2"}})
    assert env["PYTHONUNBUFFERED"] == "1"


def test_faulthandler_is_enabled_by_default(monkeypatch):
    # What makes kill_group's SIGABRT produce a stack rather than just a death.
    monkeypatch.delenv("PYTHONFAULTHANDLER", raising=False)
    env = build_env_for_script(Path("scripts/x.py"), {"defaults": {"PYAUTO_TEST_MODE": "2"}})
    assert env["PYTHONFAULTHANDLER"] == "1"


@pytest.mark.parametrize("var", ["PYTHONUNBUFFERED", "PYTHONFAULTHANDLER"])
def test_hang_diagnostics_override_ambient(monkeypatch, var):
    # An ambient "0" must not silently re-buffer or disarm a profiled run.
    monkeypatch.setenv(var, "0")
    env = build_env_for_script(Path("scripts/x.py"), {"defaults": {"PYAUTO_TEST_MODE": "2"}})
    assert env[var] == "1"


@pytest.mark.parametrize("var", ["PYTHONUNBUFFERED", "PYTHONFAULTHANDLER"])
def test_profile_can_still_override_hang_diagnostics(monkeypatch, var):
    monkeypatch.delenv(var, raising=False)
    env = build_env_for_script(Path("scripts/x.py"), {"defaults": {var: ""}})
    assert env[var] == ""


# --- Setting tokens: `test_mode` (docs/env_profile_redesign.md §10) -----------
from env_config import ENV_SETTING_TOKENS  # noqa: E402

SMOKE_LIKE = {
    "defaults": {
        "PYAUTO_TEST_MODE": "2",
        "PYAUTO_SMALL_DATASETS": "1",
        "PYAUTO_FAST_PLOTS": "1",
        "PYAUTO_DISABLE_JAX": "1",
    }
}
RELEASE_LIKE = {
    "defaults": {
        "PYAUTO_TEST_MODE": "0",
        "PYAUTO_SMALL_DATASETS": "0",
        "PYAUTO_FAST_PLOTS": "0",
        "PYAUTO_DISABLE_JAX": "1",
    }
}
TEST_MODE_VALUES = {
    "PYAUTO_TEST_MODE": "2",
    "PYAUTO_SMALL_DATASETS": "1",
    "PYAUTO_FAST_PLOTS": "1",
}


def _declared(tmp_path, tokens):
    return _write_script(
        tmp_path, "misc/x.py", f'"""\n__Env__\n\nENV: {tokens}\n"""\ncode\n'
    )


def test_test_mode_token_values():
    assert ENV_SETTING_TOKENS["test_mode"] == TEST_MODE_VALUES
    # A setting token is not a releasing token.
    assert "test_mode" not in ENV_DECLARATION_TOKENS


@pytest.mark.parametrize("cfg", [SMOKE_LIKE, RELEASE_LIKE], ids=["smoke", "release"])
def test_test_mode_sets_values_in_every_profile(tmp_path, cfg):
    p = _declared(tmp_path, "test_mode")
    env = apply_profile({}, p, cfg)
    for var, value in TEST_MODE_VALUES.items():
        assert env[var] == value
    assert env["PYAUTO_DISABLE_JAX"] == "1"  # JAX untouched


def test_test_mode_beats_a_profile_override(tmp_path):
    # Declarations apply last: a release override setting TEST_MODE=0 loses.
    p = _declared(tmp_path, "test_mode")
    cfg = {
        "defaults": dict(RELEASE_LIKE["defaults"]),
        "overrides": [{"pattern": "misc/", "set": {"PYAUTO_TEST_MODE": "0"}}],
    }
    assert apply_profile({}, p, cfg)["PYAUTO_TEST_MODE"] == "2"


@pytest.mark.parametrize("cfg", [SMOKE_LIKE, RELEASE_LIKE], ids=["smoke", "release"])
@pytest.mark.parametrize(
    "tokens", ["test_mode full_datasets", "full_datasets test_mode"]
)
def test_test_mode_then_full_datasets_releases_small_datasets(tmp_path, cfg, tokens):
    # Setting tokens apply first, releasing second — regardless of token order.
    p = _declared(tmp_path, tokens)
    env = apply_profile({}, p, cfg)
    assert env["PYAUTO_TEST_MODE"] == "2"
    assert env["PYAUTO_FAST_PLOTS"] == "1"
    assert "PYAUTO_SMALL_DATASETS" not in env


def test_test_mode_with_jax_and_real_plots_is_allowed(tmp_path):
    p = _declared(tmp_path, "test_mode jax real_plots")
    env = apply_profile({}, p, RELEASE_LIKE)
    assert env["PYAUTO_TEST_MODE"] == "2"
    assert env["PYAUTO_SMALL_DATASETS"] == "1"
    assert "PYAUTO_FAST_PLOTS" not in env
    assert "PYAUTO_DISABLE_JAX" not in env


@pytest.mark.parametrize("releasing", ["real_search", "real_output"])
def test_test_mode_with_a_test_mode_releasing_token_raises(tmp_path, releasing):
    p = _declared(tmp_path, f"test_mode {releasing}")
    with pytest.raises(ValueError, match="contradictory env declaration tokens"):
        read_env_declaration(p)
    with pytest.raises(ValueError, match="contradictory env declaration tokens"):
        apply_profile({}, p, SMOKE_LIKE)


def test_unknown_token_still_raises_and_lists_test_mode(tmp_path):
    p = _declared(tmp_path, "test_mode bogus")
    with pytest.raises(ValueError, match="unknown env declaration token 'bogus'") as e:
        read_env_declaration(p)
    assert "test_mode" in str(e.value) and "real_search" in str(e.value)
