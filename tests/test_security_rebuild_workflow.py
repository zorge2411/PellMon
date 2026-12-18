"""Structure tests for the weekly security rebuild job in ci.yml."""

from pathlib import Path

import pytest

yaml = pytest.importorskip("yaml")

REPO_ROOT = Path(__file__).resolve().parent.parent
CI_PATH = REPO_ROOT / ".github" / "workflows" / "ci.yml"


@pytest.fixture(scope="module")
def ci():
    return yaml.safe_load(CI_PATH.read_text(encoding="utf-8"))


def _on(ci):
    # PyYAML parses the bare key `on` as boolean True
    return ci.get("on", ci.get(True))


def _build_step(job):
    steps = [s for s in job["steps"] if "docker/build-push-action" in s.get("uses", "")]
    assert len(steps) == 1
    return steps[0]


def test_push_and_pr_triggers_unchanged(ci):
    on = _on(ci)
    for trig in ("push", "pull_request"):
        assert on[trig]["branches"] == ["master", "python3-migration"]


def test_schedule_and_dispatch(ci):
    on = _on(ci)
    assert "workflow_dispatch" in on
    crons = [e["cron"] for e in on["schedule"]]
    assert crons == ["17 4 * * 1"]
    assert not crons[0].startswith("0 ")


def test_rebuild_job_gating(ci):
    job = ci["jobs"]["rebuild"]
    assert job["needs"] == "test"
    cond = job["if"]
    assert "schedule" in cond and "workflow_dispatch" in cond
    assert job["permissions"]["contents"] == "write"


def test_publish_job_unchanged(ci):
    job = ci["jobs"]["publish"]
    assert job["if"] == "github.event_name == 'push' && github.ref == 'refs/heads/master'"
    assert "schedule" not in job["if"]


def test_rebuild_build_step(ci):
    rebuild = _build_step(ci["jobs"]["rebuild"])
    publish = _build_step(ci["jobs"]["publish"])
    w = rebuild["with"]
    assert w["no-cache"] is True
    assert w["pull"] is True
    assert "cache-from" not in w
    assert w["platforms"] == publish["with"]["platforms"]
    assert w["platforms"].split(",") == ["linux/amd64", "linux/arm64", "linux/arm/v7"]
    norm = lambda t: t.replace("steps.final.", "steps.X.").replace("steps.bump.", "steps.X.").split()
    assert norm(w["tags"]) == norm(publish["with"]["tags"])


def test_rebuild_uses_patch_decide_and_check(ci):
    text = yaml.safe_dump(ci["jobs"]["rebuild"])
    assert "decide --type patch" in text
    assert "security_rebuild_check.sh" in text


def test_test_job_not_event_gated(ci):
    job = ci["jobs"]["test"]
    assert "github.event_name" not in str(job.get("if", ""))
    for step in job["steps"]:
        assert "github.event_name" not in str(step.get("if", ""))


def test_rebuild_only_from_master_ref(ci):
    cond = ci["jobs"]["rebuild"]["if"]
    assert "github.ref == 'refs/heads/master'" in cond
    # && must bind to the whole event clause, so parenthesise the OR
    assert "(github.event_name == 'schedule' || github.event_name == 'workflow_dispatch')" in cond


def test_publish_and_rebuild_share_concurrency_group(ci):
    pub = ci["jobs"]["publish"]["concurrency"]
    reb = ci["jobs"]["rebuild"]["concurrency"]
    assert pub == reb
    assert pub["cancel-in-progress"] is False
    assert pub["group"]
