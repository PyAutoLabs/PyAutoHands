"""tests/test_board.py — the PyAutoHands Dashboard renderer (autohands/board.py).

Render is pure (snapshot in → string out), so everything here runs from
fixtures — no network. Fixture names are deliberately fake (SomeOrg, RepoA):
this file is not on the tenant-firewall allowlist, so no instance fact may
appear. The contract under test: every fmt renders, degraded sections say
"unavailable" rather than fabricating, failed train runs carry a copyable
Use the bug skill. prompt, the html is self-contained (no external assets), and the
version scheme drives both ordering and the shipped date.
"""

from __future__ import annotations

import datetime
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "autohands"))

import board  # noqa: E402

SNAP = {
    "schema_version": 1,
    "generated": "2026-06-03T00:00:00+00:00",
    "owner": "SomeOrg",
    "repo": "SomeHands",
    "libraries": [
        {"name": "RepoA", "package": "pkga", "version": "2026.6.1.1",
         "date": "2026-06-01", "pypi": "live",
         "tag_url": "https://github.com/SomeOrg/RepoA/releases/tag/2026.6.1.1"},
        {"name": "RepoB", "package": "pkgb", "version": "2026.6.2.1",
         "date": "2026-06-02", "pypi": "yanked",
         "tag_url": "https://github.com/SomeOrg/RepoB/releases/tag/2026.6.2.1"},
    ],
    "train": [
        {"date": "2026-06-02T03:00:00Z", "status": "completed",
         "conclusion": "success", "event": "workflow_dispatch", "attempt": 1,
         "duration_s": 800, "url": "https://ci.invalid/runs/2"},
        {"date": "2026-06-01T03:00:00Z", "status": "completed",
         "conclusion": "failure", "event": "workflow_dispatch", "attempt": 1,
         "duration_s": 3000, "url": "https://ci.invalid/runs/1"},
    ],
    "nightly": [
        {"date": "2026-06-02T02:00:00Z", "status": "completed",
         "conclusion": "success", "event": "schedule", "attempt": 1,
         "duration_s": 60, "url": "https://ci.invalid/n/2"},
    ],
    "errors": [],
}


def test_every_fmt_renders():
    for fmt in ("md", "md-brief", "html", "json", "badge"):
        out = board.render(SNAP, fmt)
        assert out and isinstance(out, str)


def test_latest_is_the_max_version_not_list_order():
    out = board.render(SNAP, "md")
    assert "**Latest release:** `2026.6.2.1`" in out


def test_shipped_date_comes_from_the_version_scheme():
    assert board.version_date("2026.6.2.1") == "2026-06-02"
    assert board.version_date("v1.15.2") is None
    assert board.version_date("pull") is None


def test_failed_train_run_carries_a_bug_prompt():
    html = board.render(SNAP, "html")
    assert "data-cmd=" in html  # the shared copy handler's payload hook
    assert "Use the bug skill. Release train: SomeHands release.yml run failed on 2026-06-01" in html
    assert "https://ci.invalid/runs/1" in html
    assert "orchestration-hands-prompt" in html
    assert "<span class='chip'>release" not in html


def test_degraded_sections_say_unavailable_never_fabricate():
    empty = {**SNAP, "libraries": [], "train": [], "nightly": [],
             "errors": ["release runs: kaboom"]}
    md = board.render(empty, "md")
    assert "unavailable" in md and "kaboom" in md
    html = board.render(empty, "html")
    assert "unavailable this render" in html
    badge = json.loads(board.render(empty, "badge"))
    assert badge["message"] == "unknown" and badge["color"] == "lightgrey"


def test_md_brief_is_one_line_with_board_link():
    out = board.render(SNAP, "md-brief")
    assert "\n" not in out
    assert "📦 **2026.6.2.1**" in out
    assert "https://someorg.github.io/SomeHands/" in out


def test_badge_shape():
    badge = json.loads(board.render(SNAP, "badge"))
    assert badge == {"schemaVersion": 1, "label": "released",
                     "message": badge["message"], "color": "blue"}
    assert badge["message"].startswith("2026.6.2.1")


def test_html_is_self_contained():
    out = board.render(SNAP, "html")
    assert out.lstrip().startswith("<!doctype html>")
    # Keep the Markdown source without the redundant repository link.
    assert 'href="dashboard.md"' in out
    assert 'GitHub Page</a>' not in out
    # No external ASSETS: no src=, no <link>, no fetches; inline <script> is
    # the clipboard buttons; every URL sits in an href (same contract the
    # Heart board pins).
    assert "src=" not in out and "<link" not in out.lower()
    assert "fetch(" not in out and "XMLHttpRequest" not in out
    # Clipboard payloads and the exact orchestration preview are inert text,
    # not asset loads — strip them before checking the remaining URLs.
    stripped = re.sub(r'data-cmd="[^"]*"', "", out)
    stripped = re.sub(r'<textarea[^>]*data-orchestration-prompt[^>]*>.*?</textarea>',
                      "", stripped, flags=re.S)
    for m in re.finditer(r"(?:http|https)://", stripped):
        before = stripped[max(0, m.start() - 30):m.start()]
        assert 'href="' in before or "href='" in before, f"non-href URL at {m.start()}"


def test_owner_repo_parses_https_and_ssh():
    assert board.parse_owner_repo("https://github.com/SomeOrg/SomeHands.git") == \
        ("SomeOrg", "SomeHands")
    assert board.parse_owner_repo("git@github.com:SomeOrg/SomeHands.git") == \
        ("SomeOrg", "SomeHands")
    assert board.parse_owner_repo("") == ("", "")


def test_boundary_language_links_the_heart():
    md = board.render(SNAP, "md")
    html = board.render(SNAP, "html")
    for out in (md, html):
        assert "Heart" in out  # readiness explicitly deferred to the Heart
    assert "https://someorg.github.io/PyAutoHeart/" in html


def _family_without_hands() -> list[str]:
    """The canonical board family, in the order `PyAutoBrain/config/policy.yaml`
    `board: boards:` declares it, minus this board (`hands`).

    Derived from the Brain — the same `_theme.board_links` read the renderer
    makes — never written out here. A literal in this file pinned the
    six-board family and went red the day the Nerves and the Gut got boards
    (PyAutoMind#450); the next organ birth must not re-break it.
    """
    return list(board.theme().board_links("", board.BOARD_KEY))


def _footer(html: str) -> str:
    return re.search(r'<ul class="boards">.*?</ul>', html, re.S).group(0)


def test_the_family_footer_carries_the_cortex_in_the_canonical_order():
    """The footer's membership is the Brain's config, not a tuple in here.

    It used to be a tuple in here — written before the Cortex had a board —
    so this page linked five siblings in an ad-hoc order and silently missed
    the sixth. Reading `_theme.board_links` means adding a board to
    `config/policy.yaml` lights it in every footer at once.
    """
    footer = _footer(board.render(SNAP, "html"))
    family = _family_without_hands()
    assert "cortex" in family and board.BOARD_KEY not in family
    assert re.findall(r'data-organ="(\w+)"', footer) == family
    assert "https://someorg.github.io/PyAutoCortex/" in footer


def test_the_footer_never_links_the_page_it_is_on():
    footer = _footer(board.render(SNAP, "html"))
    assert f'data-organ="{board.BOARD_KEY}"' not in footer


def test_the_footer_falls_back_when_the_brain_checkout_predates_the_helper():
    """An older PyAutoBrain beside this repo has no `board_links`. The page
    must still render its footer — from the legacy tuple — rather than lose
    the whole board over a nav strip."""
    class _Older:
        def __init__(self, real):
            self.boards_footer = real.boards_footer

    real = board.theme()
    saved = board._boards_nav.__globals__["theme"]
    board._boards_nav.__globals__["theme"] = lambda: _Older(real)
    try:
        footer = board._boards_nav(SNAP)
    finally:
        board._boards_nav.__globals__["theme"] = saved
    assert re.findall(r'data-organ="(\w+)"', footer) == [
        k for k, _ in board.BOARD_FAMILY]


def test_html_wears_the_shared_family_theme():
    # The look is the Brain's `board/_theme.py`, not a stylesheet copied in
    # here: the page must carry this board's hero (mark, wordmark, tagline)
    # and its accent, or it has silently fallen out of the family.
    t = board.theme()
    html = board.render(SNAP, "html")
    assert t.MARKS[board.BOARD_KEY] in html
    assert t.ORGANS[board.BOARD_KEY]["tagline"] in html
    assert t.ORGANS[board.BOARD_KEY]["ink_dark"] in html
    assert "#58a6ff" not in html  # the old hard-coded GitHub blue


# --- the organ-cockpit feed (state.json, contract v1) -------------------------
# The contract is owned by the Brain's board/_state.py; these tests copy its
# required-key / enum checks instead of importing it, so the Hands suite needs
# no sibling checkout (release_board.yml runs the real validator in CI).
_STATE_REQUIRED = ("schema_version", "organ", "repo", "status", "headline",
                   "updated", "pages_url", "items")
_STATE_STATUSES = ("green", "yellow", "red", "stale", "grey")
_STATE_SEVERITIES = ("red", "yellow", "info")


def _assert_state_shape(state: dict) -> None:
    assert all(k in state for k in _STATE_REQUIRED), state
    assert state["schema_version"] == 1 and state["organ"] == "hands"
    assert state["status"] in _STATE_STATUSES
    assert state["headline"].strip() and "\n" not in state["headline"]
    assert state["pages_url"].strip()
    for item in state["items"]:
        assert item["severity"] in _STATE_SEVERITIES
        assert item["text"].strip() and len(item["text"]) <= 160


def _snap(**over) -> dict:
    return {**json.loads(json.dumps(SNAP)), **over}


def _run(status="completed", conclusion="success", url="https://ci.invalid/r"):
    return {"date": "2026-06-02T03:00:00Z", "status": status,
            "conclusion": conclusion, "event": "workflow_dispatch",
            "attempt": 1, "duration_s": 60, "url": url}


def test_state_carries_the_contract_keys():
    state = board.to_state(SNAP)
    _assert_state_shape(state)
    assert state["repo"] == "SomeHands"
    assert state["pages_url"] == "https://someorg.github.io/SomeHands/"


def test_state_green_when_the_latest_runs_succeeded():
    # the older failed train run was superseded by a success: not actionable
    state = board.to_state(SNAP)
    assert state["status"] == "green"
    assert state["items"] == []
    assert state["headline"].startswith("2026.6.2.1 · ")


def test_state_updated_is_whole_second_utc_z():
    for generated in ("2026-06-03T00:00:00.123456+00:00", "2026-06-03T00:00:00",
                      "not a timestamp", None):
        updated = board.to_state(_snap(generated=generated))["updated"]
        assert updated.endswith("Z") and "." not in updated
        datetime.datetime.fromisoformat(updated[:-1] + "+00:00")
    assert board.to_state(SNAP)["updated"] == "2026-06-03T00:00:00Z"


def test_state_failed_train_run_is_red_with_url_and_prompt():
    snap = _snap(train=[_run(conclusion="failure", url="https://ci.invalid/runs/9")])
    state = board.to_state(snap)
    _assert_state_shape(state)
    assert state["status"] == "red"
    assert state["headline"].startswith("RED — release failed · 2026.6.2.1")
    red = [i for i in state["items"] if i["severity"] == "red"]
    assert red[0]["url"] == "https://ci.invalid/runs/9"
    assert red[0]["prompt"].startswith("Use the bug skill. Release train: SomeHands release.yml")
    assert "https://ci.invalid/runs/9" in red[0]["prompt"]


def test_state_failed_nightly_run_is_red():
    snap = _snap(nightly=[_run(conclusion="failure", url="https://ci.invalid/n/9")])
    state = board.to_state(snap)
    assert state["status"] == "red"
    item = state["items"][0]
    assert item["severity"] == "red" and item["url"] == "https://ci.invalid/n/9"
    assert "nightly-release.yml" in item["prompt"]


def test_state_in_progress_train_run_is_yellow():
    snap = _snap(train=[_run(status="in_progress", conclusion="",
                             url="https://ci.invalid/runs/10")] + SNAP["train"])
    state = board.to_state(snap)
    assert state["status"] == "yellow"
    assert state["headline"].startswith("YELLOW — release in progress")
    assert state["items"] == [{"severity": "yellow",
                               "text": "release train in_progress since 2026-06-02",
                               "url": "https://ci.invalid/runs/10", "prompt": None}]


def test_state_errors_are_info_items_and_yellow():
    state = board.to_state(_snap(errors=["nightly runs: boom", "x" * 400]))
    _assert_state_shape(state)
    assert state["status"] == "yellow"
    assert [i["severity"] for i in state["items"]] == ["info", "info"]
    assert all(i["url"] is None for i in state["items"])
    assert len(state["items"][1]["text"]) == 160


def test_state_empty_snapshot_is_grey_never_green():
    for snap in ({}, _snap(libraries=[])):
        state = board.to_state(snap)
        _assert_state_shape(state)
        assert state["status"] == "grey"


def test_state_render_is_valid_json():
    for snap in (SNAP, {}):
        _assert_state_shape(json.loads(board.render(snap, "state")))


def test_orchestration_panel_uses_executor_remote_and_preserves_actions():
    import html as html_module

    page = board.render(SNAP, "html")
    preview = re.search(r'<textarea id="orchestration-hands-prompt"[^>]*>(.*?)</textarea>',
                        page, re.S).group(1)
    assert html_module.unescape(preview) == (
        board.CHECKIN_PROMPT.format(owner=SNAP["owner"]) + "\n\nWork on GitHub:\n"
        "- SomeHands: https://github.com/SomeOrg/SomeHands")
    assert page.index('class="board-nav"') > page.index('id="orchestration-hands"')
    assert page.index('id="orchestration-hands"') < page.index('<p class="verdict">')
    assert board.theme().prompt_heading("hands", heading_id="orchestration-hands-heading") in page
    assert "<span class='chip'>" not in page
    assert html_module.escape(board._bug_prompt(SNAP, SNAP["train"][1]), quote=True) in page


def test_orchestration_without_remote_reports_unknown_destination():
    page = board.render({**SNAP, "owner": None, "repo": None}, "html")
    assert "Work repository unavailable in this snapshot." in page
    assert "https://github.com/None/None" not in page
    assert 'data-orchestration-copy' in page
    assert 'manage the organism’s release work' in page


def test_panel_refresh_uses_capture_not_release_time(monkeypatch):
    theme = board.theme()
    calls = []
    monkeypatch.setattr(theme, "orchestration_panel", lambda *a, **kw: calls.append(kw) or "")
    board.render(SNAP, "html")
    assert calls[0]["refreshed_at"] == SNAP["generated"]
    assert calls[0]["refresh_url"] == "https://github.com/SomeOrg/SomeHands/actions/workflows/release_board.yml"

    board.render({**SNAP, "errors": ["release collection unavailable"]}, "html")
    assert calls[-1]["refreshed_at"] is None


def test_failed_collection_does_not_claim_zero_items_in_section_counts():
    snapshot = dict(SNAP, libraries=[], train=[], errors=['Collection unavailable'])
    page = board._render_html(snapshot)
    nav = re.search(r'<nav class="board-nav".*?</nav>', page, re.S).group()
    assert 'board-nav-count' not in nav


# --- local validation runs (run_logs/ → state/local_runs.json) ------------------

def _project():
    """A project label of the run matrix, read from the config, never named here."""
    return sorted(board._known_projects())[0]


def _stamp(days_ago):
    t = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=days_ago)
    return t.strftime("%Y-%m-%dT%H-%M-%SZ")


def _run_dir(base, stamp, run_type="smoke", **report):
    d = base / "runs" / run_type / stamp[:4] / stamp[5:7] / stamp
    d.mkdir(parents=True)
    (d / "report.json").write_text(json.dumps(report))
    return d


def _local_run(stamp, **kw):
    counts = {"passed": 40, "failed": 2, "skipped": 3, "timeout": 1}
    return {"timestamp": stamp, "run_type": "smoke", **counts,
            "per_project": {"projx": dict(counts)}, **kw}


def test_distill_takes_the_index_rows_newest_first(tmp_path):
    counts = {"passed": 5, "failed": 1, "skipped": 2, "timeout": 1}
    _run_dir(tmp_path, "2026-06-01T02-00-00Z", summary={"passed": 1})
    _run_dir(tmp_path, "2026-06-03T02-00-00Z", "release",
             summary=counts, per_project={_project(): counts})
    (tmp_path / "runs" / "smoke" / "2026" / "06" / "2026-06-04T02-00-00Z").mkdir()  # crashed
    doc = board.distill_local_runs(tmp_path)
    assert [r["timestamp"] for r in doc["runs"]] == ["2026-06-03T02-00-00Z",
                                                     "2026-06-01T02-00-00Z"]
    assert doc["runs"][0] == {"timestamp": "2026-06-03T02-00-00Z", "run_type": "release",
                              **counts, "per_project": {_project(): counts}}


def test_no_path_user_or_host_reaches_the_committed_json(tmp_path, monkeypatch):
    """The file goes to a public repo. Every string a report can carry is
    poisoned here, run type and project names included; only the allowlisted
    values come out."""
    secrets = ["/home/someuser/work", "C:\\Users\\someuser", "someuser", "somehost",
               "someuser@somehost", "/mnt/scratch", "~/runs"]
    poison = " ".join(secrets)
    base = tmp_path / "someuser" / "run_logs"
    result = {"file": poison, "status": "failed", "error_message": poison,
              "traceback": poison, "project": poison}
    _run_dir(base, "2026-06-01T02-00-00Z", "someuser-somehost",
             summary={"passed": 3, "failed": 1, poison: 9, "skipped": poison},
             per_project={_project(): {"passed": 3, poison: 1},
                          "/home/someuser/work": {"failed": 1}, "somehost": {"failed": 2}},
             failures=[result], skipped=[result], slowest=[result], pr_changes=[poison],
             runs=[{"project": poison, "directory": poison}], surface={poison: poison})
    out = tmp_path / "local_runs.json"
    monkeypatch.setattr(board._run_all(), "RESULTS_BASE", base)
    assert board.main(["--publish-local-runs", str(out)]) == 0
    text = out.read_text()
    assert [s for s in secrets if s in text] == []
    assert "/" not in text and "\\" not in text and "~" not in text and "@" not in text
    (run,) = json.loads(text)["runs"]
    assert run["run_type"] == "other" and run["skipped"] == 0
    assert set(run["per_project"]) == {_project(), "other"}
    assert run["per_project"]["other"]["failed"] == 3
    # A hand-edited file goes through the same allowlist on the way in.
    out.write_text(json.dumps({"runs": [{**run, "host": "somehost", "run_type": "someuser"}]}))
    assert board._load_local_runs(out) == [run]


def test_a_report_in_another_shape_is_skipped_with_one_line(tmp_path, capsys):
    good = _run_dir(tmp_path, "2026-06-01T02-00-00Z", summary={"passed": 1})
    for stamp, body in (("2026-06-02T02-00-00Z", [1, 2]),
                        ("2026-06-03T02-00-00Z", {"summary": ["passed"]})):
        (_run_dir(tmp_path, stamp) / "report.json").write_text(json.dumps(body))
    doc = board.distill_local_runs(tmp_path)
    assert [r["timestamp"] for r in doc["runs"]] == [good.name]
    err = capsys.readouterr().err.splitlines()
    assert [line.split(":")[0] for line in err] == ["skipped 2026-06-02T02-00-00Z",
                                                    "skipped 2026-06-03T02-00-00Z"]


def test_a_run_dated_in_the_future_is_dropped(tmp_path):
    """It would never expire. Up to a day ahead is clock skew."""
    skewed, wrong = _stamp(-0.5), _stamp(-2)
    for stamp in (skewed, wrong):
        _run_dir(tmp_path, stamp, summary={"passed": 1})
    assert [r["timestamp"] for r in board.distill_local_runs(tmp_path)["runs"]] == [skewed]
    committed = tmp_path / "local_runs.json"
    committed.write_text(json.dumps({"runs": [_local_run(skewed), _local_run(wrong)]}))
    assert [r["timestamp"] for r in board._load_local_runs(committed)] == [skewed]


def test_nothing_to_distill_writes_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(board._run_all(), "RESULTS_BASE", tmp_path / "run_logs")
    assert board.main(["--publish-local-runs", str(tmp_path / "out.json")]) == 2
    assert not (tmp_path / "out.json").exists()


def test_local_runs_render_with_their_age_and_expire():
    old = board.LOCAL_RUNS_FRESH_DAYS + 1
    snap = {**SNAP, "local_runs": [_local_run(_stamp(2)), _local_run(_stamp(old), passed=777)]}
    md = board.render(snap, "md")
    assert "## Local validation runs" in md
    assert "(2d ago) | smoke | 40 | 2 | 3 | 1 | projx 40/2/3/1 |" in md
    html = board.render(snap, "html")
    assert 'id="local-runs"' in html and "40 passed, 2 failed, 3 skipped, 1 timeout" in html
    assert "(2d ago)" in html and "projx 40/2/3/1" in html
    assert "777" not in md + html                       # the older run has expired
    # All expired, and none published, each say so; neither fabricates a row.
    for runs, said in (([_local_run(_stamp(old))], f"expired: the newest published local run is {old}d ago"),
                       ([], "none published")):
        for fmt in ("md", "html"):
            out = board.render({**SNAP, "local_runs": runs}, fmt)
            assert said in out and "projx" not in out


def test_the_committed_local_runs_file_is_what_the_board_would_write():
    """Whatever is committed holds only allowlisted values (absent is fine)."""
    if board.LOCAL_RUNS_FILE.is_file():
        doc = json.loads(board.LOCAL_RUNS_FILE.read_text())
        assert doc["runs"] == board._load_local_runs()


def test_local_runs_do_not_change_the_other_surfaces():
    """A record of hand-run validation is not a verdict: the badge, the README
    strip and the cockpit feed ignore it."""
    snap = {**SNAP, "local_runs": [_local_run(_stamp(1))]}
    for fmt in ("md-brief", "badge", "state"):
        assert board.render(snap, fmt) == board.render(SNAP, fmt), fmt
