from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from perfpilot.audit import AUDIT_LIMITATION, AuditReference, AuditVerdict, audit_verdict, run_audit
from perfpilot.evidence.io import load_and_validate_bundle
from perfpilot.evidence.schema import Decision, RunStatus
from tests.test_ingest import REPOSITORY_ROOT, create_fixture_repository, fixture_job

pytestmark = pytest.mark.skipif(shutil.which("cmake") is None, reason="CMake is not installed")


def _commit(repository: Path, message: str) -> str:
    subprocess.run(["git", "-C", str(repository), "add", "-A"], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(repository),
            "-c",
            "user.name=PerfPilot Tests",
            "-c",
            "user.email=tests@perfpilot.invalid",
            "commit",
            "--quiet",
            "-m",
            message,
        ],
        check=True,
    )
    return subprocess.run(
        ["git", "-C", str(repository), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _apply_recorded_patch(repository: Path, index: int) -> None:
    recorded = REPOSITORY_ROOT / "fixtures/cmake-healthy/perfpilot-proposals.example.json"
    patch = json.loads(recorded.read_text(encoding="utf-8"))["candidates"][index]["patch"]
    subprocess.run(
        ["git", "-C", str(repository), "apply", "-"], input=patch.encode(), check=True
    )


def _reference(commit: str) -> AuditReference:
    return AuditReference("pb-test", commit, "https://example.invalid/fix", "fixture fix")


def test_audit_reproduces_a_real_human_style_fix(tmp_path: Path) -> None:
    repository, baseline = create_fixture_repository(tmp_path, "cmake-healthy")
    _apply_recorded_patch(repository, 0)
    fix = _commit(repository, "remove the volatile load")
    job = fixture_job(repository, baseline, healthy=True)

    result = run_audit(job, _reference(fix), tmp_path / "bundle")

    assert result.bundle.status is RunStatus.COMPLETED
    (candidate,) = result.bundle.candidates
    assert candidate.decision is Decision.ACCEPTED
    assert candidate.model.provider == "human-reference-audit"
    assert AUDIT_LIMITATION in result.bundle.limitations
    assert audit_verdict(result.bundle) is AuditVerdict.REPRODUCED
    load_and_validate_bundle(result.bundle_root)


def test_audit_refuses_a_change_with_no_effect(tmp_path: Path) -> None:
    repository, baseline = create_fixture_repository(tmp_path, "cmake-healthy")
    (repository / "NOTES.txt").write_text("claimed to be faster\n", encoding="utf-8")
    fix = _commit(repository, "no-op change")
    job = fixture_job(repository, baseline, healthy=True)

    result = run_audit(job, _reference(fix), tmp_path / "bundle")

    (candidate,) = result.bundle.candidates
    assert candidate.decision is Decision.REJECTED
    assert candidate.reason_codes == ("does_not_meet_minimum_effect",)
    assert audit_verdict(result.bundle) is AuditVerdict.DID_NOT_HOLD
    load_and_validate_bundle(result.bundle_root)


def test_audit_records_a_fix_that_does_not_build(tmp_path: Path) -> None:
    repository, baseline = create_fixture_repository(tmp_path, "cmake-healthy")
    _apply_recorded_patch(repository, 1)
    fix = _commit(repository, "broken fix")
    job = fixture_job(repository, baseline, healthy=True)

    result = run_audit(job, _reference(fix), tmp_path / "bundle")

    (candidate,) = result.bundle.candidates
    assert candidate.reason_codes == ("build_failed",)
    assert candidate.raw_timing_artifact_id is None
    assert audit_verdict(result.bundle) is AuditVerdict.BUILD_FAILED
    load_and_validate_bundle(result.bundle_root)


def test_audit_rejects_identical_commits(tmp_path: Path) -> None:
    repository, baseline = create_fixture_repository(tmp_path, "cmake-healthy")
    job = fixture_job(repository, baseline, healthy=True)
    with pytest.raises(ValueError, match="must differ"):
        run_audit(job, _reference(baseline), tmp_path / "bundle")
