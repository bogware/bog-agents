"""Release files are attached before a GitHub release is published.

The organisation enforces immutable releases: nothing can be attached to a
release once it is published. For months release-please published each release
and the upload step that followed was refused with a warning, so no release
carried its wheel, sdist or the standalone Windows zip.

Three settings have to hold together for that not to happen again. Each one
looks optional on its own, which is why they are pinned here.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[4]
CONFIG = REPO_ROOT / "release-please-config.json"
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "release.yml"

pytestmark = pytest.mark.skipif(
    not (CONFIG.is_file() and WORKFLOW.is_file()),
    reason="not running from a repository checkout",
)


def _publish_step() -> dict:
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    steps = workflow["jobs"]["github-release"]["steps"]
    scripted = [step for step in steps if "gh release" in step.get("run", "")]
    assert len(scripted) == 1, "expected one step that drives `gh release`"
    return scripted[0]


def test_release_please_creates_drafts_with_their_tags() -> None:
    config = json.loads(CONFIG.read_text(encoding="utf-8"))

    # A published release cannot take files; a draft without a tag hides the
    # previous release from release-please's next run.
    assert config.get("draft") is True
    assert config.get("force-tag-creation") is True


def test_files_are_attached_before_the_release_is_published() -> None:
    script = _publish_step()["run"]

    upload = script.index("gh release upload")
    publish = script.index("gh release edit")
    assert upload < publish
    assert "--draft=false" in script[publish:]


def test_a_failed_upload_fails_the_job() -> None:
    step = _publish_step()

    assert "set -euo pipefail" in step["run"]
    assert not step.get("continue-on-error", False)


def test_no_action_publishes_the_release_first() -> None:
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    steps = workflow["jobs"]["github-release"]["steps"]

    # `ncipollo/release-action` updated the release (publishing it) and only
    # then uploaded; its upload failures were warnings.
    assert not [
        step["uses"] for step in steps if "release-action" in step.get("uses", "")
    ]
