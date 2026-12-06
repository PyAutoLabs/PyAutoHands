"""Close a library's superseded Colab URL bump PRs (shift-reliability phase 4).

Each live release opens one ``release <version>: Colab URL bump`` PR per
library, from ``release/<version>`` into ``main`` (``release.yml`` job
``bump_library_colab_urls``). Nothing used to close the earlier ones, so by
2026-12-06 seven stale bump PRs sat open on each library and kept PyAutoHeart's
``open-pr`` reason up at every launch.

Human ruling R4, 2026-12-06: "Close superseded". When a release opens or
updates its own bump PR, it closes that repo's earlier open bump PRs, each with
a "Superseded by #N" comment. It never merges them, and it touches no other PR:
only a PR whose author is the release bot, whose head is ``release/<version>``,
whose base is ``main`` and whose title is the bump title, and whose release version is
older than the new PR's (version, not PR number: a re-run of an old release
must not close a newer release's PR). A human-authored PR with the same title is left alone.

The selection is pure and offline-testable; the ``gh`` calls go through an
injectable runner. The bot login comes from the caller (``--bot-login``):
organ code names no instance repo or account (tenant firewall).
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from typing import Callable, Iterable

BUMP_TITLE = re.compile(r"^release \S+: Colab URL bump$")
HEAD_PREFIX = "release/"
BASE = "main"

Runner = Callable[[list], "subprocess.CompletedProcess"]


def _login(pr: dict) -> str:
    author = pr.get("author") or {}
    return author.get("login", "") if isinstance(author, dict) else str(author)


def is_colab_bump_pr(pr: dict, bot_login: str) -> bool:
    """A release-bot Colab bump PR from ``release/<version>`` into ``main``."""
    return (
        bool(bot_login)
        and _login(pr) == bot_login
        and pr.get("baseRefName") == BASE
        and str(pr.get("headRefName", "")).startswith(HEAD_PREFIX)
        and bool(BUMP_TITLE.match(str(pr.get("title", ""))))
    )


def version_key(version: str):
    """``2026.12.3.1`` -> ``(2026, 12, 3, 1)``; ``None`` when not all-numeric."""
    parts = str(version).split(".")
    return tuple(int(p) for p in parts) if all(p.isdigit() for p in parts) else None


def select_superseded(prs: Iterable[dict], new_number: int, new_version: str, bot_login: str) -> list:
    """Numbers of the open bump PRs the new bump PR supersedes, oldest first.

    Superseded means an older *release version* (from the ``release/<version>``
    head), not a lower PR number: re-running an old release's bump job after a
    newer release must not close the newer release's PR. A head whose version
    does not parse is left alone.
    """
    new_key = version_key(new_version)
    if new_key is None:
        return []
    picked = []
    for pr in prs:
        if not is_colab_bump_pr(pr, bot_login) or int(pr["number"]) == int(new_number):
            continue
        key = version_key(str(pr["headRefName"])[len(HEAD_PREFIX):])
        if key is not None and key < new_key:
            picked.append(int(pr["number"]))
    return sorted(picked)


def _run(cmd: list) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, check=True)


def list_open_prs(repo: str, run: Runner = None) -> list:
    out = (run or _run)([
        "gh", "pr", "list", "--repo", repo, "--state", "open", "--base", BASE,
        "--limit", "200", "--json", "number,title,headRefName,baseRefName,author",
    ]).stdout
    return json.loads(out or "[]")


def comment_for(new_number: int) -> str:
    return (
        f"Superseded by #{new_number}, the Colab URL bump of a later release. "
        "Closed unmerged by the release workflow; this branch's links are "
        "already out of date."
    )


def close_superseded(repo: str, new_number: int, new_version: str, bot_login: str,
                     run: Runner = None) -> list:
    """Close each superseded bump PR with a comment; never merge. Returns the numbers."""
    run = run or _run
    closed = []
    for number in select_superseded(list_open_prs(repo, run), new_number, new_version, bot_login):
        run([
            "gh", "pr", "close", str(number), "--repo", repo,
            "--comment", comment_for(new_number),
        ])
        closed.append(number)
    return closed


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--repo", required=True, help="owner/name of the library")
    p.add_argument("--new", type=int, required=True, help="number of this release's bump PR")
    p.add_argument("--version", required=True, help="this release's version (its release/<version> head)")
    p.add_argument("--bot-login", required=True,
                   help="gh author login of the release bot, e.g. app/<slug>")
    args = p.parse_args(argv)
    closed = close_superseded(args.repo, args.new, args.version, args.bot_login)
    if closed:
        print(f"Closed superseded Colab-bump PRs in {args.repo}: "
              + ", ".join(f"#{n}" for n in closed))
    else:
        print(f"No superseded Colab-bump PRs open in {args.repo}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
