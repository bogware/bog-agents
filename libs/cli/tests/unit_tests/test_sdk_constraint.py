"""The CLI's declared SDK dependency admits the SDK it is released with.

The CLI and the SDK are released together at one version. The CLI calls SDK
functions in the release that adds them, so an older SDK left in place by
`pip install -U bog-agents-cli` breaks at agent creation. release-please
rewrites the floor on every release; these tests fail the release PR when that
stops working or produces a constraint nothing can satisfy.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest
from packaging.requirements import Requirement
from packaging.version import Version

_CLI_ROOT = Path(__file__).resolve().parents[2]
_CLI_PYPROJECT = _CLI_ROOT / "pyproject.toml"
_SDK_PYPROJECT = _CLI_ROOT.parent / "bog-agents" / "pyproject.toml"

pytestmark = pytest.mark.skipif(
    not _SDK_PYPROJECT.is_file(),
    reason="needs the monorepo checkout, not an installed package",
)


def _project(path: Path) -> dict:
    return tomllib.loads(path.read_text(encoding="utf-8"))["project"]


def _sdk_requirement() -> Requirement:
    requirements = [
        Requirement(line) for line in _project(_CLI_PYPROJECT)["dependencies"]
    ]
    return next(req for req in requirements if req.name == "bog-agents")


def _floor(requirement: Requirement) -> Version:
    return next(
        Version(spec.version) for spec in requirement.specifier if spec.operator == ">="
    )


def test_the_constraint_admits_the_sdk_in_this_tree() -> None:
    sdk_version = Version(_project(_SDK_PYPROJECT)["version"])
    requirement = _sdk_requirement()

    assert sdk_version in requirement.specifier, (
        f"bog-agents-cli requires {requirement.specifier}, which excludes the SDK {sdk_version} it ships with. "
        "If this is the 1.0.0 release, raise the upper bound in libs/cli/pyproject.toml."
    )


def test_the_floor_is_the_version_being_released() -> None:
    sdk_version = Version(_project(_SDK_PYPROJECT)["version"])
    cli_version = Version(_project(_CLI_PYPROJECT)["version"])

    assert cli_version == sdk_version, (
        "the CLI and the SDK are one release group and carry one version"
    )
    assert _floor(_sdk_requirement()) == sdk_version, (
        "the CLI's minimum SDK version must be the version it is released with; "
        "release-please rewrites it through the marker on that line"
    )


def test_the_release_marker_is_on_the_dependency_line() -> None:
    lines = [
        line
        for line in _CLI_PYPROJECT.read_text(encoding="utf-8").splitlines()
        if line.strip().startswith('"bog-agents>=')
    ]

    assert len(lines) == 1
    assert lines[0].rstrip().endswith("# x-release-please-version")


def test_the_marker_rewrites_only_the_floor() -> None:
    """release-please's generic updater replaces the first version on a marked line."""
    import re

    version = re.compile(r"\d+\.\d+\.\d+(-[\w.]+)?(\+[-\w.]+)?")
    line = next(
        line
        for line in _CLI_PYPROJECT.read_text(encoding="utf-8").splitlines()
        if line.strip().startswith('"bog-agents>=')
    )

    rewritten = version.sub("0.9.99", line, count=1)

    requirement = Requirement(rewritten.split('"')[1])
    assert _floor(requirement) == Version("0.9.99")
    assert Version("0.9.99") in requirement.specifier
    assert Version("1.0.0") not in requirement.specifier
