"""The built-version check release.yml runs before every upload (PyAutoHands#358)."""

import io
import tarfile
import zipfile
from pathlib import Path

import pytest
import yaml

from autohands import check_built_version as cbv

VERSION = "2026.12.22.1"
RELEASE_WORKFLOW = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "release.yml"
LIB_JOBS = ("release_test_pypi", "release")


def _dist(tmp_path, wheel=VERSION, sdist=VERSION):
    if wheel:
        with zipfile.ZipFile(tmp_path / f"lib-{wheel}-py3-none-any.whl", "w") as z:
            z.writestr(f"lib-{wheel}.dist-info/METADATA", f"Name: lib\nVersion: {wheel}\n\nVersion: 0\n")
    if sdist:
        with tarfile.open(tmp_path / f"lib-{sdist}.tar.gz", "w:gz") as t:
            for name in (f"lib-{sdist}/PKG-INFO", f"lib-{sdist}/lib.egg-info/PKG-INFO"):
                body = f"Name: lib\nVersion: {sdist}\n".encode()
                info = tarfile.TarInfo(name)
                info.size = len(body)
                t.addfile(info, io.BytesIO(body))
    return tmp_path


def test_matching_distributions_pass(tmp_path):
    assert cbv.main(["--dist", str(_dist(tmp_path)), "--version", VERSION]) == 0


@pytest.mark.parametrize(
    "kwargs, message",
    [
        ({"wheel": "0.0.post211"}, "is version 0.0.post211"),
        ({"sdist": "9999.0.0.dev0"}, "is version 9999.0.0.dev0"),
        ({"wheel": None}, "no wheel"),
        ({"sdist": None}, "no sdist"),
    ],
)
def test_wrong_or_missing_distributions_are_refused(tmp_path, capsys, kwargs, message):
    assert cbv.main(["--dist", str(_dist(tmp_path, **kwargs)), "--version", VERSION]) == 1
    assert message in capsys.readouterr().out


def test_empty_version_is_refused(tmp_path):
    assert cbv.main(["--dist", str(_dist(tmp_path)), "--version", ""]) == 1


@pytest.mark.parametrize("job", LIB_JOBS)
def test_every_library_is_checked_between_build_and_upload(job):
    steps = yaml.safe_load(RELEASE_WORKFLOW.read_text())["jobs"][job]["steps"]
    names = [s.get("name", "") for s in steps]
    check = names.index("Check the built version")
    upload = next(i for i, n in enumerate(names) if n.startswith("Upload to"))
    assert names.index("Build") < check < upload
    assert "if" not in steps[check] and "if" not in steps[names.index("Build")]


@pytest.mark.parametrize("job", LIB_JOBS)
def test_only_the_metadata_library_skips_the_stamp(job):
    spec = yaml.safe_load(RELEASE_WORKFLOW.read_text())["jobs"][job]
    exempt = [p["path"] for p in spec["strategy"]["matrix"]["project"] if p.get("version_from_metadata")]
    assert len(exempt) == 1
    (stamp,) = [s for s in spec["steps"] if s.get("name") == "Stamp version in build tree"]
    assert stamp["if"] == "${{ !matrix.project.version_from_metadata }}"
    assert "the sed matched nothing" in stamp["run"]
