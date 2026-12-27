import os
import subprocess
from pathlib import Path

import yaml

SCRIPT = Path(__file__).resolve().parent.parent / "autohands" / "bump_colab_urls.sh"


def run(directory, tag, *paths):
    return subprocess.run(
        ["bash", str(SCRIPT), tag, *paths],
        capture_output=True,
        text=True,
        cwd=directory,
    )


def test_bumps_workspace_tag(tmp_path):
    f = tmp_path / "README.rst"
    f.write_text(
        "https://colab.research.google.com/github/PyAutoLabs/autolens_workspace/blob/2026.4.13.6/start_here.ipynb"
    )
    result = run(tmp_path, "2026.5.0.0")
    assert result.returncode == 0, result.stderr
    assert (
        f.read_text()
        == "https://colab.research.google.com/github/PyAutoLabs/autolens_workspace/blob/2026.5.0.0/start_here.ipynb"
    )


def test_bumps_all_three_workspaces(tmp_path):
    contents = (
        "autofit:    https://colab.research.google.com/github/PyAutoLabs/autofit_workspace/blob/2026.1.0.0/a.ipynb\n"
        "autogalaxy: https://colab.research.google.com/github/PyAutoLabs/autogalaxy_workspace/blob/2026.2.0.0/b.ipynb\n"
        "autolens:   https://colab.research.google.com/github/PyAutoLabs/autolens_workspace/blob/2026.3.0.0/c.ipynb\n"
    )
    f = tmp_path / "all.md"
    f.write_text(contents)
    result = run(tmp_path, "2026.5.0.0")
    assert result.returncode == 0, result.stderr
    out = f.read_text()
    assert out.count("/blob/2026.5.0.0/") == 3
    assert "2026.1.0.0" not in out
    assert "2026.2.0.0" not in out
    assert "2026.3.0.0" not in out


def test_idempotent(tmp_path):
    f = tmp_path / "README.rst"
    original = (
        "https://colab.research.google.com/github/PyAutoLabs/autolens_workspace/blob/2026.5.0.0/start_here.ipynb"
    )
    f.write_text(original)
    run(tmp_path, "2026.5.0.0")
    run(tmp_path, "2026.5.0.0")
    assert f.read_text() == original


def test_leaves_jammy2211_alone(tmp_path):
    """Owner cleanup is the URL sweep PR's job, not the bumper's."""
    original = (
        "https://colab.research.google.com/github/Jammy2211/autolens_workspace/blob/2026.1.0.0/start_here.ipynb"
    )
    f = tmp_path / "README.rst"
    f.write_text(original)
    result = run(tmp_path, "2026.5.0.0")
    assert result.returncode == 0
    assert f.read_text() == original


def test_leaves_release_ref_alone(tmp_path):
    """Branch refs are not date-tagged, so the bumper skips them — url_check.sh catches these instead."""
    original = (
        "https://colab.research.google.com/github/PyAutoLabs/autolens_workspace/blob/release/start_here.ipynb"
    )
    f = tmp_path / "README.rst"
    f.write_text(original)
    result = run(tmp_path, "2026.5.0.0")
    assert result.returncode == 0
    assert f.read_text() == original


def test_leaves_non_workspace_urls_alone(tmp_path):
    original = (
        "https://colab.research.google.com/github/PyAutoLabs/PyAutoFit/blob/2026.1.0.0/some.ipynb"
    )
    f = tmp_path / "README.rst"
    f.write_text(original)
    result = run(tmp_path, "2026.5.0.0")
    assert result.returncode == 0
    assert f.read_text() == original


def test_rejects_non_date_tag(tmp_path):
    result = run(tmp_path, "v1.15.2")
    assert result.returncode == 2
    assert "YYYY.M.D.B" in result.stderr


def test_rejects_missing_arg(tmp_path):
    result = subprocess.run(
        ["bash", str(SCRIPT)], capture_output=True, text=True, cwd=tmp_path
    )
    assert result.returncode == 2


def test_handles_empty_directory(tmp_path):
    result = run(tmp_path, "2026.5.0.0")
    assert result.returncode == 0


def test_recurses_into_subdirectories(tmp_path):
    nested = tmp_path / "docs" / "howto"
    nested.mkdir(parents=True)
    f = nested / "intro.rst"
    f.write_text(
        "https://colab.research.google.com/github/PyAutoLabs/autofit_workspace/blob/2026.1.0.0/a.ipynb"
    )
    result = run(tmp_path, "2026.5.0.0")
    assert result.returncode == 0
    assert "/blob/2026.5.0.0/" in f.read_text()


def test_leaves_unscanned_extensions(tmp_path):
    f = tmp_path / "data.txt"
    original = (
        "https://colab.research.google.com/github/PyAutoLabs/autolens_workspace/blob/2026.1.0.0/x.ipynb"
    )
    f.write_text(original)
    result = run(tmp_path, "2026.5.0.0")
    assert result.returncode == 0
    assert f.read_text() == original


# --- the assistants' own notebooks --------------------------------------------

# Which assistants exist is the release matrix's to say: read, never named here.
RELEASE = yaml.safe_load(
    (SCRIPT.parents[1] / ".github" / "workflows" / "release.yml").read_text()
)["jobs"]["release_workspaces"]
ROWS = RELEASE["strategy"]["matrix"]["workspace"]
TAGGED = {r["repository"].split("/")[1] for r in ROWS}
# The assistant whose own Colab links a release re-pins.
ROW = next(r for r in ROWS if r.get("colab_url_paths"))

COLAB = "https://colab.research.google.com/github/PyAutoLabs"
NOTEBOOK = f"{COLAB}/{ROW['repository'].split('/')[1]}/blob/{{}}/docs/colab/ring_colab.ipynb"


def assistant_step():
    """(that assistant's matrix row, the bump step, the job's step names)."""
    (step,) = [s for s in RELEASE["steps"] if "bump_colab_urls.sh" in s.get("run", "")]
    return ROW, step, [s.get("name") for s in RELEASE["steps"]]


def test_exactly_the_assistants_a_release_tags_are_bumped(tmp_path):
    """A dated link in a repository this job never tags would move to a tag
    that does not exist. The rows' `assistant:` keys name every assistant,
    including one with no row of its own."""
    names = sorted({r["assistant"] for r in ROWS if r.get("assistant")}
                   | {n for n in TAGGED if n.endswith("_assistant")} | {"autonew_assistant"})
    f = tmp_path / "README.md"
    f.write_text("".join(f"{COLAB}/{n}/blob/2026.1.0.0/a.ipynb\n" for n in names))
    assert run(tmp_path, "2026.5.0.0").returncode == 0
    bumped = {n for n in names if f"{n}/blob/2026.5.0.0/" in f.read_text()}
    assert bumped == TAGGED & set(names)
    assert ROW["repository"].split("/")[1] in bumped and "autonew_assistant" not in bumped


def test_an_undated_assistant_link_is_reported_and_left_alone(tmp_path):
    (tmp_path / "docs").mkdir()
    for name in ("README.md", "docs/a.md"):
        (tmp_path / name).write_text(NOTEBOOK.format("main") * 2)
    (tmp_path / "docs" / "b.md").write_text(NOTEBOOK.format("2026.1.0.0"))
    res = run(tmp_path, "2026.5.0.0", "README.md", "docs")
    assert res.returncode == 0
    (line,) = res.stderr.splitlines()
    assert "left alone" in line and line.endswith("README.md docs/a.md")
    assert (tmp_path / "README.md").read_text() == NOTEBOOK.format("main") * 2
    assert "2026.5.0.0" in (tmp_path / "docs" / "b.md").read_text()
    # Nothing undated, or no listed path: silent.
    assert run(tmp_path, "2026.6.0.0", "docs/b.md").stderr == ""
    assert run(tmp_path, "2026.6.0.0").stderr == ""


def test_release_repins_the_assistants_own_links_and_nothing_else(tmp_path):
    """Run the release job's own arguments on a stand-in assistant checkout."""
    row, step, _ = assistant_step()
    assert "bump_colab_urls.sh\" \"$VERSION\" ${{ matrix.workspace.colab_url_paths }}" in step["run"]
    assert "matrix.workspace.colab_url_paths != ''" in step["if"]
    old = NOTEBOOK.format("2026.1.0.0")
    linked = ["README.md", "docs/colab/cosmos_web_ring_colab.py",
              "docs/colab/cosmos_web_ring_colab.ipynb"]
    record = "benchmarks/runs/2026_01.md"
    for name in [*linked, record]:
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(old)
    res = run(tmp_path, "2026.5.0.0", *row["colab_url_paths"].split())
    assert res.returncode == 0 and res.stderr == ""
    for name in linked:
        assert (tmp_path / name).read_text() == NOTEBOOK.format("2026.5.0.0"), name
    assert (tmp_path / record).read_text() == old     # a record of a past run


def test_release_repins_an_assistant_before_its_chat_bundle_is_built():
    """`chat_bundle.py --check` compares its artifacts byte for byte, so a link
    rewritten after the bundle was built would turn the assistant's CI red."""
    row, step, names = assistant_step()
    assert names.index(step["name"]) < names.index("Regenerate API audit baseline")
    # The bump alone: no new `latest-release` branch in the assistant.
    assert row["bump_colab_urls"] is False


def test_a_missing_path_is_reported_and_skipped(tmp_path):
    (tmp_path / "README.md").write_text(NOTEBOOK.format("2026.1.0.0"))
    res = run(tmp_path, "2026.5.0.0", "docs", "README.md")
    assert res.returncode == 0 and "no such path, skipped: docs" in res.stderr
    assert "2026.5.0.0" in (tmp_path / "README.md").read_text()
    # Every path missing rewrites nothing, rather than the whole tree.
    (tmp_path / "other.md").write_text(NOTEBOOK.format("2026.1.0.0"))
    assert run(tmp_path, "2026.5.0.0", "nowhere").returncode == 0
    assert "2026.1.0.0" in (tmp_path / "other.md").read_text()
