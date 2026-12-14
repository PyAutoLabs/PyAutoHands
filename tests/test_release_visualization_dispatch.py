"""Guard the release's visualization re-render dispatches (#353).

Each `<lib>_visualization` repo's render.yml listens for a library-release
`repository_dispatch`, but nothing sent one, so the galleries never re-rendered
on a release. These tests hold the shape: the dispatch job runs after the stack
is on PyPI, is skipped in rehearsal, mints a token that fails loudly, and sends
every repo its event (names as in PyAutoEyes `registry.yaml`) without being able
to fail the release.
"""

from pathlib import Path

import yaml

RELEASE_WORKFLOW = (
    Path(__file__).resolve().parents[1] / ".github" / "workflows" / "release.yml"
)

PAIRS = {
    "autolens_visualization": "pyautolens-release",
    "autogalaxy_visualization": "pyautogalaxy-release",
    "autofit_visualization": "pyautofit-release",
    "autocti_visualization": "pyautocti-release",
}


def job():
    return yaml.safe_load(RELEASE_WORKFLOW.read_text())["jobs"][
        "dispatch_visualization_renders"
    ]


def test_dispatch_runs_after_the_stack_is_on_pypi_and_skips_rehearsal():
    j = job()
    assert "wait_for_released_stack" in j["needs"]
    assert "rehearsal != 'true'" in j["if"]


def test_mint_is_fatal_and_covers_every_visualization_repo():
    (mint,) = [s for s in job()["steps"] if s.get("id") == "app_token"]
    assert "continue-on-error" not in mint
    assert set(mint["with"]["repositories"].split(",")) == set(PAIRS)
    assert mint["with"]["permission-contents"] == "write"


def test_every_repo_gets_its_event_and_a_failure_only_warns():
    (send,) = [s for s in job()["steps"] if s.get("name", "").startswith("Send")]
    assert send["continue-on-error"] is True
    run = send["run"]
    for repo, event in PAIRS.items():
        assert f'"{repo} {event}"' in run, repo
    assert "client_payload[version]=$VERSION" in run
    assert "::warning::" in run
    assert "exit 1" not in run
