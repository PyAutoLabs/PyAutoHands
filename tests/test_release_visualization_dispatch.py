"""Guard the release's visualization re-render dispatches (#353).

Each `<lib>_visualization` repo's render.yml listens for a library-release
`repository_dispatch`, but nothing sent one, so the galleries never re-rendered
on a release. These tests hold the shape: the dispatch job runs after the stack
is on PyPI, is skipped in rehearsal, mints a token that fails loudly, and sends
every repo its event (names as in PyAutoEyes `registry.yaml`) without being able
to fail the release.

The repo names live only in release.yml (the tenant firewall keeps instance
names out of organ code), so these tests check the shape: each pair's event is
`py<lib>-release` for its `<lib>_visualization` repo, and the token covers
exactly the repos the loop dispatches to.
"""

import re
from pathlib import Path

import yaml

RELEASE_WORKFLOW = (
    Path(__file__).resolve().parents[1] / ".github" / "workflows" / "release.yml"
)

PAIR = re.compile(r'"(\w+)_visualization (py\w+)-release"')


def job():
    return yaml.safe_load(RELEASE_WORKFLOW.read_text())["jobs"][
        "dispatch_visualization_renders"
    ]


def test_dispatch_runs_after_the_stack_is_on_pypi_and_skips_rehearsal():
    j = job()
    assert "wait_for_released_stack" in j["needs"]
    assert "rehearsal != 'true'" in j["if"]


def send_step():
    (send,) = [s for s in job()["steps"] if s.get("name", "").startswith("Send")]
    return send


def pairs():
    """{repo: event} as dispatched by the send step's loop."""
    return {
        f"{lib}_visualization": f"{event}-release"
        for lib, event in PAIR.findall(send_step()["run"])
    }


def test_each_repo_gets_the_release_event_of_its_library():
    found = pairs()
    assert len(found) >= 2
    for repo, event in found.items():
        lib = repo.removesuffix("_visualization")
        assert event == f"py{lib}-release", repo


def test_mint_is_fatal_and_covers_exactly_the_dispatched_repos():
    (mint,) = [s for s in job()["steps"] if s.get("id") == "app_token"]
    assert "continue-on-error" not in mint
    assert set(mint["with"]["repositories"].split(",")) == set(pairs())
    assert mint["with"]["permission-contents"] == "write"


def test_a_failed_dispatch_only_warns():
    send = send_step()
    assert send["continue-on-error"] is True
    run = send["run"]
    assert "client_payload[version]=$VERSION" in run
    assert "::warning::" in run
    assert "exit 1" not in run
