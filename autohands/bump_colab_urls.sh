#!/usr/bin/env bash
# bump_colab_urls.sh - bump the tag ref in Colab URLs across the cwd.
#
# Usage: bump_colab_urls.sh <new-tag> [path...]
#
# Replaces every URL of the form
#   colab.research.google.com/github/PyAutoLabs/<repo>/blob/<old-tag>/...
# with <new-tag>, in-place across *.rst, *.md, *.ipynb, *.py. With paths, only
# in those files and directories (a missing one is reported and skipped).
#
# <repo> is one of:
#   autofit_workspace, autogalaxy_workspace, autolens_workspace, autocti_workspace
#   HowToGalaxy, HowToLens, HowToFit
#   an *_assistant that release.yml's release_workspaces matrix lists: any other
#   assistant is never tagged, so its links must not move to a new tag
# <old-tag> must match the date-based scheme YYYY.M.D.B (anything else is left alone,
# so the bumper is a no-op until the URL sweep migrates URLs to canonical form).
# With paths, an assistant link still on `blob/main` is reported, not rewritten.
# The script is idempotent: running it twice with the same tag is a no-op.

set -eu

NEW_TAG="${1:-}"
if [ -z "$NEW_TAG" ]; then
  echo "Usage: bump_colab_urls.sh <new-tag> [path...]" >&2
  exit 2
fi

if ! [[ "$NEW_TAG" =~ ^[0-9]{4}\.[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
  echo "bump_colab_urls.sh: tag must look like YYYY.M.D.B; got: $NEW_TAG" >&2
  exit 2
fi

# `- repository:` items are matrix rows, and only release_workspaces' name an
# assistant (tests/test_bump_colab_urls.py compares this with the parsed YAML).
MATRIX="$(dirname "${BASH_SOURCE[0]}")/../.github/workflows/release.yml"
if [ ! -r "$MATRIX" ]; then
  echo "bump_colab_urls.sh: cannot read the release matrix: $MATRIX" >&2
  exit 1
fi
ASSISTANTS="$(sed -nE 's#^ +- repository: PyAutoLabs/(auto[a-z]+_assistant) *$#|\1#p' "$MATRIX" | tr -d '\n')"

PATTERN="(colab\.research\.google\.com/github/PyAutoLabs/((autofit|autogalaxy|autolens|autocti)_workspace|HowToGalaxy|HowToLens|HowToFit${ASSISTANTS})/blob/)[0-9]{4}\.[0-9]+\.[0-9]+\.[0-9]+/"
REPLACE="\${1}${NEW_TAG}/"

UNDATED='colab\.research\.google\.com/github/PyAutoLabs/auto[a-z]+_assistant/blob/main/'

shift
LISTED=$#
[ "$#" -gt 0 ] || set -- .
PATHS=()
for path in "$@"; do
  if [ -e "$path" ]; then
    PATHS+=("$path")
  else
    echo "bump_colab_urls.sh: no such path, skipped: $path" >&2
  fi
done
[ "${#PATHS[@]}" -gt 0 ] || exit 0

FILES=(-type f \( -name '*.rst' -o -name '*.md' -o -name '*.ipynb' -o -name '*.py' \))
find "${PATHS[@]}" "${FILES[@]}" -exec perl -i -pe "s#${PATTERN}#${REPLACE}#g" {} +

if [ "$LISTED" -gt 0 ]; then
  left="$(find "${PATHS[@]}" "${FILES[@]}" -exec grep -lE "$UNDATED" {} + | sort | tr '\n' ' ' || true)"
  [ -z "$left" ] || echo "bump_colab_urls.sh: left alone, Colab link on blob/main (pin it to a tag once by hand): ${left% }" >&2
fi
