"""Referee audit: judge a known human fix with the unchanged A/A and A/B verifier.

AUDIT MODE IS NOT A BLINDED AGENT EVALUATION. The candidate here is the merged human
fix taken from the PerfBench answer key. No model proposes anything. The only question
answered is whether the human's change, built at its own commit, beats its parent commit
on this machine under the same calibration, statistics, and acceptance rule that agent
candidates face.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, replace
from enum import StrEnum
from pathlib import Path

from perfpilot.benchmark import run_existing_benchmark
from perfpilot.evidence.schema import (
    CalibrationDecision,
    CandidateResult,
    Decision,
    EvidenceBundle,
    JobSpec,
    ModelProvenance,
    RunStatus,
)
from perfpilot.ingest.pipeline import BaselineResult, run_baseline, write_manifest
from perfpilot.verify.performance import run_aa_calibration, run_performance_verification

AUDIT_CANDIDATE_ID = "candidate-001"
AUDIT_LIMITATION = (
    "AUDIT MODE: the candidate is the merged human fix from the PerfBench answer key, "
    "built at its own commit. This is not a blinded agent evaluation."
)


class AuditVerdict(StrEnum):
    REPRODUCED = "reproduced"
    DID_NOT_HOLD = "did not hold"
    INCONCLUSIVE = "inconclusive"
    AA_TOO_NOISY = "A/A too noisy"
    BUILD_FAILED = "build failed"
    TESTS_FAILED = "tests failed"


@dataclass(frozen=True)
class AuditReference:
    case_id: str
    candidate_commit: str
    reference_url: str
    title: str


def _with_audit_limitation(result: BaselineResult) -> BaselineResult:
    limitations = result.bundle.limitations
    if AUDIT_LIMITATION in limitations:
        return result
    bundle = result.bundle.model_copy(update={"limitations": (*limitations, AUDIT_LIMITATION)})
    bundle = type(bundle).model_validate(bundle.model_dump(mode="json"))
    write_manifest(result.bundle_root, bundle)
    return replace(result, bundle=bundle)


def _reference_candidate(
    baseline: BaselineResult, job: JobSpec, reference: AuditReference
) -> BaselineResult:
    """Check out, build, and test the human fix commit in its own worktree."""
    executor = baseline.executor
    store = baseline.store
    source = baseline.source_root
    candidate_root = baseline.bundle_root / "workspace" / "candidates" / AUDIT_CANDIDATE_ID
    candidate_root.parent.mkdir(parents=True, exist_ok=False)

    present = executor.run(
        "audit.candidate-present",
        "Check whether the reference fix commit is already in the clone",
        ("git", "cat-file", "-e", f"{reference.candidate_commit}^{{commit}}"),
        cwd=source,
    )
    if not present.succeeded:
        executor.run(
            "audit.candidate-fetch",
            "Fetch the reference fix commit by its exact SHA",
            ("git", "fetch", "--quiet", "origin", reference.candidate_commit),
            cwd=source,
        )
    diff = executor.run(
        "audit.reference-diff",
        "Record the full human change between baseline and fix commits",
        ("git", "diff", "--binary", job.repository.commit, reference.candidate_commit),
        cwd=source,
    )
    request = {
        "kind": "referee_audit",
        "blinded": False,
        "case_id": reference.case_id,
        "baseline_commit": job.repository.commit,
        "candidate_commit": reference.candidate_commit,
        "reference_url": reference.reference_url,
        "title": reference.title,
    }
    request_bytes = (json.dumps(request, indent=2, sort_keys=True) + "\n").encode()
    request_artifact = store.write(
        "audit.reference",
        request_bytes,
        suffix=".json",
        media_type="application/json",
        description="Answer-key reference that defines this audit candidate (not blinded)",
    )
    candidate = CandidateResult(
        candidate_id=AUDIT_CANDIDATE_ID,
        hotspot_id="audit-reference-fix",
        title=f"Human reference fix: {reference.title}",
        rationale=f"Merged upstream change {reference.reference_url}, judged as an audit.",
        risk="Audit of a known public fix; no generated code is involved.",
        patch_artifact_id=diff.record.stdout_artifact_id,
        context_artifact_id=request_artifact.artifact_id,
        model=ModelProvenance(
            provider="human-reference-audit",
            model="none",
            prompt_sha256=hashlib.sha256(request_bytes).hexdigest(),
            prompt_artifact_id=request_artifact.artifact_id,
            response_artifact_id=diff.record.stdout_artifact_id,
        ),
        decision=Decision.INCONCLUSIVE,
        reason_codes=("audit_candidate_pending",),
        test_command_ids=(),
    )

    def finish(decision: Decision, reason: str, tests: tuple[str, ...] = ()) -> BaselineResult:
        updated = candidate.model_copy(
            update={"decision": decision, "reason_codes": (reason,), "test_command_ids": tests}
        )
        bundle = baseline.bundle.model_copy(
            update={
                "candidates": (updated,),
                "artifacts": store.artifacts,
                "commands": tuple(executor.records),
            }
        )
        bundle = type(bundle).model_validate(bundle.model_dump(mode="json"))
        write_manifest(baseline.bundle_root, bundle)
        return replace(baseline, bundle=bundle)

    if not diff.succeeded:
        return finish(Decision.REJECTED, "candidate_commit_unavailable")
    worktree = executor.run(
        "audit.candidate-worktree",
        "Create a detached worktree at the reference fix commit",
        ("git", "worktree", "add", "--detach", str(candidate_root), reference.candidate_commit),
        cwd=source,
    )
    if not worktree.succeeded:
        return finish(Decision.REJECTED, "worktree_creation_failed")
    identity = executor.run(
        "audit.candidate-identity",
        "Verify the checked-out candidate commit identity",
        ("git", "rev-parse", "HEAD"),
        cwd=candidate_root,
    )
    if identity.stdout.decode("utf-8", errors="replace").strip() != reference.candidate_commit:
        return finish(Decision.REJECTED, "candidate_identity_mismatch")
    for step, argv in (("configure", job.recipe.configure), ("build", job.recipe.build)):
        outcome = executor.run(
            f"{AUDIT_CANDIDATE_ID}.{step}",
            f"Cleanly {step} the reference fix commit",
            argv,
            cwd=candidate_root,
        )
        if not outcome.succeeded:
            return finish(Decision.REJECTED, f"{step}_failed")
    tests = executor.run(
        f"{AUDIT_CANDIDATE_ID}.test",
        "Run the configured tests on the reference fix commit",
        job.recipe.test,
        cwd=candidate_root,
    )
    if not tests.succeeded:
        reason = "tests_timed_out" if tests.record.timed_out else "tests_failed"
        return finish(Decision.REJECTED, reason, (tests.record.command_id,))
    # This exact reason code is what the unchanged performance verifier looks for.
    return finish(
        Decision.INCONCLUSIVE,
        "correctness_gate_passed_pending_performance_verification",
        (tests.record.command_id,),
    )


def run_audit(job: JobSpec, reference: AuditReference, bundle_root: Path) -> BaselineResult:
    """Baseline build/test, A/A, reference build/test, then the unchanged paired A/B.

    The order matches the agent pipeline: calibration happens before any candidate exists.
    Configure/build failures raise ``BaselinePipelineError`` after writing the bundle, as in
    the agent pipeline.
    """
    if reference.candidate_commit == job.repository.commit:
        raise ValueError("audit candidate commit must differ from the baseline commit")
    baseline = _with_audit_limitation(run_baseline(job, bundle_root))
    if baseline.bundle.status is RunStatus.BASELINE_FAILED:
        return baseline
    benchmarked = run_existing_benchmark(baseline, job)
    calibrated = run_aa_calibration(benchmarked, job)
    if calibrated.bundle.status is RunStatus.CALIBRATION_INCONCLUSIVE:
        return calibrated
    with_candidate = _reference_candidate(calibrated, job, reference)
    (candidate,) = with_candidate.bundle.candidates
    if candidate.decision is Decision.REJECTED:
        return with_candidate
    return run_performance_verification(with_candidate, job)


def audit_verdict(bundle: EvidenceBundle) -> AuditVerdict:
    """Map a finished audit bundle onto the pre-registered verdict vocabulary."""
    if bundle.status is RunStatus.BASELINE_FAILED:
        return AuditVerdict.TESTS_FAILED
    if bundle.status is RunStatus.FAILED:
        return AuditVerdict.BUILD_FAILED
    if (
        bundle.calibration is not None
        and bundle.calibration.decision is CalibrationDecision.EXCESSIVE_NOISE
    ):
        return AuditVerdict.AA_TOO_NOISY
    if not bundle.candidates:
        raise ValueError(f"audit bundle has no verdict yet (status {bundle.status})")
    (candidate,) = bundle.candidates
    reason = candidate.reason_codes[0]
    if candidate.decision is Decision.ACCEPTED:
        return AuditVerdict.REPRODUCED
    if reason in {"tests_failed", "tests_timed_out"}:
        return AuditVerdict.TESTS_FAILED
    if candidate.decision is Decision.REJECTED and reason == "does_not_meet_minimum_effect":
        return AuditVerdict.DID_NOT_HOLD
    if candidate.decision is Decision.REJECTED:
        return AuditVerdict.BUILD_FAILED
    return AuditVerdict.INCONCLUSIVE
