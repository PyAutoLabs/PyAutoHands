"""Witness for ruling R4 (shift-reliability phase 4): a release closes its own
superseded Colab URL bump PRs, with a "Superseded by #N" comment, merges none
of them and leaves every other PR alone. No real release, no network: the
``gh`` calls go to a fake runner over a fixture PR list."""

import json
import subprocess

from autohands import supersede_colab_bump_prs as s

BOT = "app/test-release-bot"


def pr(number, title, head, author=BOT, base="main"):
    return {
        "number": number,
        "title": title,
        "headRefName": head,
        "baseRefName": base,
        "author": {"login": author, "is_bot": author == BOT},
    }


def bump(number, version, **kw):
    return pr(number, f"release {version}: Colab URL bump", f"release/{version}", **kw)


NEW = 1820
NEW_V = "2026.12.6.1"
FIXTURE = [
    bump(NEW, "2026.12.6.1"),                                     # this release's PR
    bump(1819, "2026.12.3.1"),
    bump(1818, "2026.12.1.1"),
    bump(1804, "2026.11.27.1"),
    bump(1810, "2026.11.29.1", author="a-human"),                 # human, same title
    pr(1811, "release 2026.11.29.1: Colab URL bump", "my-branch", author="a-human"),
    pr(1812, "feat: something", "feature/x", author=BOT),         # bot, not a bump
    bump(1813, "2026.11.28.1", base="develop"),                   # not into main
    pr(1814, "release 2026.11.28.1: Colab URL bump (manual fix)", "release/2026.11.28.1"),
    bump(1825, "2026.12.9.1"),                                    # newer than NEW
]


class FakeGh:
    def __init__(self, prs):
        self.prs = prs
        self.calls = []

    def __call__(self, cmd):
        self.calls.append(cmd)
        assert cmd[0] == "gh"
        out = json.dumps(self.prs) if cmd[1:3] == ["pr", "list"] else ""
        return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")


def test_selects_only_older_bot_bump_prs_into_main():
    assert s.select_superseded(FIXTURE, NEW, NEW_V, BOT) == [1804, 1818, 1819]


def test_closes_each_superseded_pr_with_a_comment_and_merges_none():
    gh = FakeGh(FIXTURE)
    closed = s.close_superseded("owner/lib", NEW, NEW_V, BOT, run=gh)
    assert closed == [1804, 1818, 1819]

    closes = [c for c in gh.calls if c[1:3] == ["pr", "close"]]
    assert [c[3] for c in closes] == ["1804", "1818", "1819"]
    for c in closes:
        assert c[c.index("--repo") + 1] == "owner/lib"
        assert f"Superseded by #{NEW}" in c[c.index("--comment") + 1]
        assert "--delete-branch" not in c

    # Only one list and the three closes; nothing merged, edited or reviewed.
    assert len(gh.calls) == 1 + 3
    for c in gh.calls:
        assert "merge" not in c
        assert c[1:3] in (["pr", "list"], ["pr", "close"])


def test_human_and_unrelated_prs_and_the_new_pr_are_untouched():
    gh = FakeGh(FIXTURE)
    s.close_superseded("owner/lib", NEW, NEW_V, BOT, run=gh)
    touched = {c[3] for c in gh.calls if c[1:3] == ["pr", "close"]}
    for untouched in (NEW, 1810, 1811, 1812, 1813, 1814, 1825):
        assert str(untouched) not in touched


def test_no_superseded_prs_is_a_no_op():
    gh = FakeGh([bump(NEW, "2026.12.6.1"), pr(5, "docs: x", "docs/x", author="a-human")])
    assert s.close_superseded("owner/lib", NEW, NEW_V, BOT, run=gh) == []
    assert all(c[1:3] == ["pr", "list"] for c in gh.calls)


def test_empty_bot_login_matches_nothing():
    assert s.select_superseded(FIXTURE, NEW, NEW_V, "") == []


def test_cli_reports_closed_prs(monkeypatch, capsys):
    gh = FakeGh(FIXTURE)
    monkeypatch.setattr(s, "_run", gh)
    assert s.main(["--repo", "owner/lib", "--new", str(NEW), "--version", NEW_V, "--bot-login", BOT]) == 0
    assert "#1804, #1818, #1819" in capsys.readouterr().out


def test_rerun_of_an_older_release_never_closes_a_newer_release_pr():
    # An old release's bump job re-run after a newer release: its PR gets a
    # higher number but an older version, and must not close the newer PR.
    prs = FIXTURE + [bump(1830, "2026.12.1.5")]
    assert s.select_superseded(prs, 1830, "2026.12.1.5", BOT) == [1804, 1818]


def test_unparsable_versions_are_left_alone():
    prs = [bump(NEW, NEW_V), bump(7, "2026.12.x"), bump(8, "2026.11.1.1")]
    assert s.select_superseded(prs, NEW, NEW_V, BOT) == [8]
    assert s.select_superseded(prs, NEW, "not-a-version", BOT) == []
