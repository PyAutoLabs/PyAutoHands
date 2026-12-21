"""Refuse a built distribution whose version is not the release version.

``release.yml`` runs this between building and uploading, for every library.
The ``__version__`` stamp only proves what the source says; this proves what
the wheel and sdist would be published as. It is the only version check for a
library whose matrix row sets ``version_from_metadata: true`` (one that reads
``__version__`` from its installed metadata and so has no literal to stamp).

Standard library only: it runs on a bare runner Python.
"""

from __future__ import annotations

import argparse
import sys
import tarfile
import zipfile
from email.parser import HeaderParser
from pathlib import Path


def _metadata_text(path: Path) -> str:
    if path.suffix == ".whl":
        with zipfile.ZipFile(path) as z:
            names = [n for n in z.namelist() if n.endswith(".dist-info/METADATA")]
            if len(names) != 1:
                raise ValueError(f"{path.name}: expected one METADATA file, found {len(names)}")
            return z.read(names[0]).decode("utf-8", "replace")
    with tarfile.open(path) as t:
        # The sdist's own PKG-INFO sits at `<name>-<version>/PKG-INFO`.
        members = [m for m in t.getmembers() if m.name.count("/") == 1 and m.name.endswith("/PKG-INFO")]
        if len(members) != 1:
            raise ValueError(f"{path.name}: expected one top-level PKG-INFO, found {len(members)}")
        return t.extractfile(members[0]).read().decode("utf-8", "replace")


def problems(dist_dir: Path, version: str) -> list[str]:
    """Every reason the distributions in ``dist_dir`` must not be uploaded."""
    if not version:
        return ["the release version is empty"]
    wheels = sorted(dist_dir.glob("*.whl"))
    sdists = sorted(dist_dir.glob("*.tar.gz"))
    out = []
    if not wheels:
        out.append(f"no wheel in {dist_dir}")
    if not sdists:
        out.append(f"no sdist in {dist_dir}")
    for path in wheels + sdists:
        try:
            built = HeaderParser().parsestr(_metadata_text(path)).get("Version")
        except ValueError as err:
            out.append(str(err))
            continue
        if built != version:
            out.append(f"{path.name} is version {built}, not {version}")
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dist", type=Path, required=True)
    parser.add_argument("--version", required=True)
    args = parser.parse_args(argv)
    found = problems(args.dist, args.version)
    for problem in found:
        print(f"::error::{problem}")
    if not found:
        print(f"OK: every distribution in {args.dist} is version {args.version}")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
