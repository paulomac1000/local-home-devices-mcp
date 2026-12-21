"""Contract tests for the canonical evidence producer pipeline (R4).

Covers the positive path and the mandated negative paths of the pinned
ai-skills evidence contracts (@ b54fc6b27ea80b36a70d5de73445970e17f55789):

- positive canonical report build from an execution record + claims plan;
- assessment schema requires provider_digest / report_path / report_digest;
- tampered result bytes and wrong report/provider digests are rejected;
- missing execution record, skipped-only selectors, and wrong-claim
  selectors are rejected by the producer;
- source/check/provider SHA mismatches are rejected by the producer;
- producer identity mismatch is rejected by the verifier's report check.

Provider network access is never used: run/job metadata comes from
--provider-metadata-file fixtures and verifier API reads are monkeypatched.
"""

from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
STANDARDS = Path(os.environ.get("STANDARDS_DIR", REPO / ".standards"))

pytestmark = pytest.mark.skipif(
    not (STANDARDS / "contracts" / "write_evidence_report.py").is_file(),
    reason="pinned ai-skills contracts checkout (.standards) is unavailable",
)
CLAIMS_PLAN = REPO / "evidence" / "claims-plan.yaml"
RUN = "424242"
JOB = 424243
ARTIFACT = 424244
HEAD = "a" * 40
WORKFLOW = {
    "id": 270090130,
    "path": ".github/workflows/ci.yml",
    "name": "CI",
    "event": "push",
}
METADATA_FIXTURE = {
    "run": {
        "id": int(RUN),
        "workflow_id": WORKFLOW["id"],
        "status": "completed",
        "conclusion": "success",
        "head_sha": HEAD,
        "actor": {"login": "workflow-actor", "id": 418982},
        "path": WORKFLOW["path"],
        "name": WORKFLOW["name"],
        "event": WORKFLOW["event"],
    },
    "job": {
        "id": JOB,
        "run_id": int(RUN),
        "status": "completed",
        "conclusion": "success",
        "name": "test",
        "check_run_url": f"https://github.com/paulomac1000/local-home-devices-mcp/check-runs/{JOB}",
    },
}

FIXTURE_TEST_FILE = "test_demo_fixture.py"
FIXTURE_TEST_SOURCE = "def test_positive():\n    assert True\n"

RUNNER = ["python", "-m", "pytest", FIXTURE_TEST_FILE, "--junitxml=pytest-results.xml", "-q"]


def _run(script: str, *args: str, cwd: Path | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(STANDARDS / "contracts" / script), *args],
        cwd=cwd,
        capture_output=True,
        text=True,
    )


def _write_execution_record(
    tmp: Path, *, junit_bytes: bytes | None = None, argv: list[str] | None = None
) -> Path:
    (tmp / FIXTURE_TEST_FILE).write_text(FIXTURE_TEST_SOURCE)
    if junit_bytes is not None:
        (tmp / "pytest-results.xml").write_bytes(junit_bytes)
        return _record_from_file(tmp, "pytest-results.xml", argv or RUNNER)
    out = tmp / "executions" / "test.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    result = _run(
        "run_evidence_command.py",
        "--execution-id",
        "test",
        "--result-file",
        "pytest-results.xml",
        "--output",
        str(out),
        "--",
        *(argv or RUNNER),
        cwd=tmp,
    )
    assert result.returncode == 0, result.stderr
    return out


def _record_from_file(tmp: Path, result_name: str, argv: list[str]) -> Path:
    """Build a canonical execution record from an existing junit file."""
    import hashlib
    import json as _json
    import xml.etree.ElementTree as _ET

    payload = (tmp / result_name).read_bytes()
    root = _ET.fromstring(payload)
    cases = []
    for element in root.iter():
        if element.tag.rsplit("}", 1)[-1] == "testcase":
            cn = element.attrib.get("classname", "")
            nm = element.attrib.get("name", "")
            cases.append({"identity": f"{cn}::{nm}" if cn else nm, "status": "passed"})
    record = {
        "format": "ai-skills-execution-record",
        "execution_id": "test",
        "argv": argv,
        "working_directory": ".",
        "command_digest": "sha256:"
        + hashlib.sha256(
            _json.dumps(
                {"argv": argv, "working_directory": "."},
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode()
        ).hexdigest(),
        "exit_status": 0,
        "results": [
            {
                "path": result_name,
                "format": "junit",
                "digest": "sha256:" + hashlib.sha256(payload).hexdigest(),
                "test_cases": cases,
                "summary": {
                    "tests": len(cases),
                    "passed": len(cases),
                    "skipped": 0,
                    "failures": 0,
                    "errors": 0,
                },
            }
        ],
    }
    out = tmp / "executions" / "test.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(_json.dumps(record, sort_keys=True, separators=(",", ":")))
    return out


def _plan_claim(selectors: list[str], subject: str = "mcp.test.rule") -> list[dict]:
    return [
        {
            "kind": "rule",
            "subject": subject,
            "execution_id": "test",
            "selectors": selectors,
            "result_files": ["pytest-results.xml"],
        }
    ]


def _write_plan(tmp: Path, claims: list[dict]) -> Path:
    plan = {"format": "ai-skills-claim-plan", "profiles": {"lhd-rules": claims}}
    path = tmp / "claims-plan.yaml"
    path.write_text(yaml.safe_dump(plan, sort_keys=False))
    return path


def _write_metadata(tmp: Path, **overrides) -> Path:
    document = copy.deepcopy(METADATA_FIXTURE)
    for dotted, value in overrides.items():
        section, key = dotted.split(".", 1)
        document[section][key] = value
    path = tmp / "provider-metadata.json"
    path.write_text(json.dumps(document))
    return path


def _report_args(
    tmp: Path, record: Path, plan: Path, metadata: Path, *, source: str = HEAD, tested: str = HEAD
) -> list[str]:
    return [
        "--repository",
        "paulomac1000/local-home-devices-mcp",
        "--source-head-sha",
        source,
        "--tested-checkout-sha",
        tested,
        "--run-id",
        RUN,
        "--workflow-path",
        WORKFLOW["path"],
        "--workflow-name",
        WORKFLOW["name"],
        "--event",
        WORKFLOW["event"],
        "--job-name",
        "test",
        "--lane",
        "test",
        "--claims-plan",
        str(plan),
        "--claims-profile",
        "lhd-rules",
        "--execution-record",
        str(record),
        "--provider-metadata-file",
        str(metadata),
        "--output",
        str(tmp / "report.json"),
    ]


def _write_report(
    tmp: Path,
    record: Path,
    plan: Path,
    metadata: Path,
    *,
    source: str = HEAD,
    tested: str = HEAD,
    expect_ok: bool = True,
) -> dict:
    result = _run(
        "write_evidence_report.py",
        *_report_args(tmp, record, plan, metadata, source=source, tested=tested),
        cwd=tmp,
    )
    if expect_ok:
        assert result.returncode == 0, result.stderr
        return json.loads((tmp / "report.json").read_text())
    return {"__returncode__": result.returncode, "__stderr__": result.stderr}


def test_positive_report_build(tmp_path: Path) -> None:
    record = _write_execution_record(tmp_path)
    plan = _write_plan(tmp_path, _plan_claim(["test_demo_fixture::test_positive"]))
    report = _write_report(tmp_path, record, plan, _write_metadata(tmp_path))
    assert report["format"] == "ai-skills-evidence-report"
    assert report["evidence_role"] == "diagnostic"
    assert report["claims"][0]["subject"] == "mcp.test.rule"
    assert report["claims"][0]["result_bindings"][0]["test_cases"] == [
        {"identity": "test_demo_fixture::test_positive", "status": "passed"}
    ]
    assert report["producer"] == {"provider": "github", "login": "workflow-actor", "id": 418982}


def test_repo_claims_plan_format_and_catalog_scope() -> None:
    plan = yaml.safe_load(CLAIMS_PLAN.read_text())
    catalog = yaml.safe_load((STANDARDS / "contracts" / "rule-catalog.yaml").read_text())
    catalog_rules = {rule["id"] for rule in catalog["skills"]["mcp-server-architect"]["rules"]}
    claims = plan["profiles"]["lhd-rules"]
    rule_claims = {claim["subject"] for claim in claims if claim["kind"] == "rule"}
    assert plan["format"] == "ai-skills-claim-plan"
    assert rule_claims <= catalog_rules, rule_claims - catalog_rules
    # compatibility + transport claims: exactly one combination claim and the
    # full 2x4 transport check matrix, bound to real MCP transport tests
    compat = [claim for claim in claims if claim["kind"] == "compatibility"]
    transport = [claim for claim in claims if claim["kind"] == "transport"]
    assert len(compat) == 1 and compat[0]["subject"] == "linux|x64|python|3.13|python-compatibility"
    assert {claim["subject"] for claim in transport} == {
        f"{transport}:{field}"
        for transport in ("stdio", "streamable_http")
        for field in ("capability_listing", "representative_read", "failure_path", "write_boundary")
    }
    real_transport_tests = {
        "tests.compliance.test_real_transports::test_stdio_subprocess_full_lifecycle",
        "tests.compliance.test_real_transports::test_stdio_failure_path_official_client",
        "tests.compliance.test_real_transports::test_streamable_http_real_server_and_auth_boundaries",
    }
    for claim in transport:
        assert set(claim["selectors"]) <= real_transport_tests, claim["subject"]
    stdio_failure = next(c for c in transport if c["subject"] == "stdio:failure_path")
    assert stdio_failure["selectors"] == [
        "tests.compliance.test_real_transports::test_stdio_failure_path_official_client"
    ]
    # artifact claims carry the exact wheel/image content binding and probe
    # commands, so verify_artifact can match content_digest/commands_digest
    artifacts = {claim["subject"]: claim for claim in claims if claim["kind"] == "artifact"}
    wheel = artifacts.get("local_home_devices_mcp-2.1.0-py3-none-any.whl")
    image = artifacts.get("local-home-devices-mcp exact container image archive")
    assert wheel is not None and image is not None
    assert wheel["content_path"] == "evidence/dist/local_home_devices_mcp-2.1.0-py3-none-any.whl"
    assert image["content_path"] == "evidence/image.tar.gz"
    assert wheel["execution_id"] == "wheel" and image["execution_id"] == "container"
    assert wheel["commands"] == [
        "python -m pytest tests/compliance/test_exact_wheel_smoke.py"
        " --junitxml=wheel-artifact-junit.xml -q",
    ]
    assert image["commands"] == [
        "python -m pytest tests/compliance/test_exact_container_probes.py"
        " --junitxml=container-probes-junit.xml -q",
    ]


def test_missing_execution_record_is_rejected(tmp_path: Path) -> None:
    plan = _write_plan(tmp_path, _plan_claim(["test_demo_fixture::test_positive"]))
    metadata = _write_metadata(tmp_path)
    args = _report_args(tmp_path, tmp_path / "executions" / "absent.json", plan, metadata)
    result = _run("write_evidence_report.py", *args, cwd=tmp_path)
    assert result.returncode != 0


@pytest.mark.parametrize(
    "selectors,needle",
    [
        (["test_demo_fixture::test_skipped"], "matched no passed test case"),
        (["test_demo_fixture::test_does_not_exist"], "matched no passed test case"),
    ],
)
def test_bad_selectors_are_rejected(tmp_path: Path, selectors: list[str], needle: str) -> None:
    record = _write_execution_record(tmp_path)
    plan = _write_plan(tmp_path, _plan_claim(selectors))
    metadata = _write_metadata(tmp_path)
    result = _run(
        "write_evidence_report.py", *_report_args(tmp_path, record, plan, metadata), cwd=tmp_path
    )
    assert result.returncode != 0
    assert needle in result.stderr


def test_source_checkout_sha_mismatch_is_rejected(tmp_path: Path) -> None:
    record = _write_execution_record(tmp_path)
    plan = _write_plan(tmp_path, _plan_claim(["test_demo_fixture::test_positive"]))
    metadata = _write_metadata(tmp_path)
    failed = _write_report(tmp_path, record, plan, metadata, tested="b" * 40, expect_ok=False)
    assert "tested_checkout_sha" in failed["__stderr__"]


def test_provider_run_head_sha_mismatch_is_rejected(tmp_path: Path) -> None:
    record = _write_execution_record(tmp_path)
    plan = _write_plan(tmp_path, _plan_claim(["test_demo_fixture::test_positive"]))
    metadata = _write_metadata(tmp_path, **{"run.head_sha": "c" * 40})
    failed = _write_report(tmp_path, record, plan, metadata, expect_ok=False)
    assert "head_sha must equal source_head_sha" in failed["__stderr__"]


def _canonical_report_bytes(report: dict) -> bytes:
    return (
        json.dumps(report, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
    ).encode()


def _report_digest(report: dict) -> str:
    import hashlib

    return "sha256:" + hashlib.sha256(_canonical_report_bytes(report)).hexdigest()


def _evidence_zip(report_bytes: bytes, junit_bytes: bytes) -> bytes:
    import io
    import zipfile

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("report.json", report_bytes)
        archive.writestr("pytest-results.xml", junit_bytes)
    return buffer.getvalue()


def _pinned_verifier_with(
    monkeypatch: pytest.MonkeyPatch,
    tmp: Path,
    payload: bytes,
    *,
    artifact_digest: str = "sha256:" + "0" * 64,
    run_actor: dict | None = None,
    run_head: str = HEAD,
) -> object:
    sys.path.insert(0, str(STANDARDS / "contracts"))
    import evidence as evidence_module

    verifier = evidence_module.GitHubEvidenceVerifier("token")
    run = dict(METADATA_FIXTURE["run"])
    run["head_sha"] = run_head
    if run_actor is not None:
        run["actor"] = run_actor
    job = dict(METADATA_FIXTURE["job"])
    artifact = {
        "name": "test-evidence-424242",
        "workflow_run": {"id": int(RUN), "head_sha": run_head},
        "expired": False,
        "digest": artifact_digest,
    }
    monkeypatch.setattr(
        verifier,
        "_cache",
        {
            f"/repos/paulomac1000/local-home-devices-mcp/actions/runs/{RUN}": run,
            f"/repos/paulomac1000/local-home-devices-mcp/actions/jobs/{JOB}": job,
            f"/repos/paulomac1000/local-home-devices-mcp/actions/artifacts/{ARTIFACT}": artifact,
        },
    )
    monkeypatch.setattr(
        verifier, "_download_artifact_bytes", lambda repository, artifact_id: payload
    )
    return verifier


def _positive_fixture(tmp_path: Path) -> tuple[dict, bytes, str, str]:
    """Real run → record → report; returns (report, zip payload, report_digest, provider_digest)."""
    import hashlib

    record = _write_execution_record(tmp_path)
    plan = _write_plan(tmp_path, _plan_claim(["test_demo_fixture::test_positive"]))
    report = _write_report(tmp_path, record, plan, _write_metadata(tmp_path))
    report_bytes = _canonical_report_bytes(report)
    report_digest = _report_digest(report)
    junit_bytes = (tmp_path / "pytest-results.xml").read_bytes()
    payload = _evidence_zip(report_bytes, junit_bytes)
    provider_digest = "sha256:" + hashlib.sha256(payload).hexdigest()
    return report, payload, report_digest, provider_digest


def _evidence_reference(
    report: dict,
    report_digest: str = "sha256:" + "0" * 64,
    provider_digest: str = "sha256:" + "0" * 64,
) -> dict:
    return {
        "provider": "github-actions",
        "repository": "paulomac1000/local-home-devices-mcp",
        "run_id": int(RUN),
        "job_id": JOB,
        "check_run_id": JOB,
        "revision": HEAD,
        "workflow_id": WORKFLOW["id"],
        "workflow_path": WORKFLOW["path"],
        "workflow_name": WORKFLOW["name"],
        "event": WORKFLOW["event"],
        "job_name": "test",
        "lane": "test",
        "artifact_id": ARTIFACT,
        "artifact_name": "test-evidence-424242",
        "provider_digest": provider_digest,
        "report_path": "report.json",
        "report_digest": report_digest,
        "_expected_claim": {
            "kind": "rule",
            "subject": "mcp.test.rule",
            "result": "passed",
            "command_digest": report["claims"][0]["command_digest"],
        },
    }


def test_verifier_accepts_consistent_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    report, payload, report_digest, provider_digest = _positive_fixture(tmp_path)
    verifier = _pinned_verifier_with(
        monkeypatch, tmp_path, payload, artifact_digest=provider_digest
    )
    errors = list(
        verifier.verify_action(_evidence_reference(report, report_digest, provider_digest), HEAD)
    )
    assert errors == [], errors


def test_verifier_rejects_tampered_result_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    report, payload, report_digest, provider_digest = _positive_fixture(tmp_path)
    payload = payload.replace(b"test_positive", b"test_tampered")
    verifier = _pinned_verifier_with(
        monkeypatch, tmp_path, payload, artifact_digest=provider_digest
    )
    errors = list(
        verifier.verify_action(_evidence_reference(report, report_digest, provider_digest), HEAD)
    )
    assert any(
        "invalid ZIP entry" in error or "result digest does not match" in error for error in errors
    ), errors


def test_verifier_rejects_wrong_report_digest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    report, payload, _, provider_digest = _positive_fixture(tmp_path)
    verifier = _pinned_verifier_with(monkeypatch, tmp_path, payload)
    errors = list(
        verifier.verify_action(
            _evidence_reference(report, "sha256:" + "9" * 64, provider_digest), HEAD
        )
    )
    assert any("report bytes do not match" in error for error in errors), errors


def test_verifier_rejects_wrong_provider_digest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    report, payload, report_digest, provider_digest = _positive_fixture(tmp_path)
    verifier = _pinned_verifier_with(
        monkeypatch, tmp_path, payload, artifact_digest="sha256:" + "3" * 64
    )
    errors = list(
        verifier.verify_action(_evidence_reference(report, report_digest, provider_digest), HEAD)
    )
    assert any("provider digest does not match" in error for error in errors), errors


def test_verifier_rejects_producer_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    report, payload, report_digest, provider_digest = _positive_fixture(tmp_path)
    verifier = _pinned_verifier_with(
        monkeypatch,
        tmp_path,
        payload,
        run_actor={"login": "someone-else", "id": 999999},
    )
    errors = list(
        verifier.verify_action(_evidence_reference(report, report_digest, provider_digest), HEAD)
    )
    assert any("producer does not match" in error for error in errors), errors


def test_verifier_rejects_provider_run_revision_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ocena na HEAD z runem na innej rewizji (provider drift) musi być odrzucona."""
    report, payload, report_digest, provider_digest = _positive_fixture(tmp_path)
    verifier = _pinned_verifier_with(monkeypatch, tmp_path, payload, run_head="d" * 40)
    errors = list(
        verifier.verify_action(_evidence_reference(report, report_digest, provider_digest), HEAD)
    )
    assert any("head_sha does not match" in error for error in errors), errors


def test_assessment_schema_requires_report_binding() -> None:
    """provider-backed assessment evidence without provider_digest/report_path/
    report_digest must fail schema validation."""
    sys.path.insert(0, str(STANDARDS / "contracts"))
    from validate_adoption import _evidence_reference

    findings: list = []
    evidence = {
        "provider": "github-actions",
        "repository": "paulomac1000/local-home-devices-mcp",
        "run_id": 1,
        "job_id": 1,
        "check_run_id": 1,
        "revision": "a" * 40,
        "workflow_id": 1,
        "workflow_path": WORKFLOW["path"],
        "workflow_name": WORKFLOW["name"],
        "event": WORKFLOW["event"],
        "job_name": "test",
        "lane": "test",
        "artifact_id": 1,
        "artifact_name": "artifact",
    }
    result = _evidence_reference(
        evidence,
        "loc",
        findings,
        repository="paulomac1000/local-home-devices-mcp",
        revision="a" * 40,
    )
    assert isinstance(result, dict)
    locations = {finding.location for finding in findings}
    assert "loc.provider_digest" in locations
    assert "loc.report_path" in locations
    assert "loc.report_digest" in locations


def test_stdio_failure_claim_rejects_http_only_execution(tmp_path: Path) -> None:
    """A record whose only passed case is the HTTP boundary test must NOT
    satisfy the stdio:failure_path claim — even though HTTP tests pass."""
    http_only = (
        b'<testsuite name="t" tests="1">'
        b'<testcase classname="tests.compliance.test_real_transports" '
        b'name="test_streamable_http_real_server_and_auth_boundaries" />'
        b"</testsuite>"
    )
    record = _write_execution_record(tmp_path, junit_bytes=http_only)
    plan = _write_plan(
        tmp_path,
        [
            {
                "kind": "transport",
                "subject": "stdio:failure_path",
                "execution_id": "test",
                "selectors": [
                    "tests.compliance.test_real_transports::test_stdio_failure_path_official_client"
                ],
                "result_files": ["pytest-results.xml"],
            }
        ],
    )
    metadata = _write_metadata(tmp_path)
    result = _run(
        "write_evidence_report.py", *_report_args(tmp_path, record, plan, metadata), cwd=tmp_path
    )
    assert result.returncode != 0
    assert "matched no passed test case" in result.stderr


def test_stdio_failure_claim_accepts_real_stdio_failure_case(tmp_path: Path) -> None:
    stdio_failure = (
        b'<testsuite name="t" tests="1">'
        b'<testcase classname="tests.compliance.test_real_transports" '
        b'name="test_stdio_failure_path_official_client" />'
        b"</testsuite>"
    )
    record = _write_execution_record(tmp_path, junit_bytes=stdio_failure)
    plan = _write_plan(
        tmp_path,
        [
            {
                "kind": "transport",
                "subject": "stdio:failure_path",
                "execution_id": "test",
                "selectors": [
                    "tests.compliance.test_real_transports::test_stdio_failure_path_official_client"
                ],
                "result_files": ["pytest-results.xml"],
            }
        ],
    )
    metadata = _write_metadata(tmp_path)
    report = _write_report(tmp_path, record, plan, metadata)
    bindings = report["claims"][0]["result_bindings"]
    assert bindings[0]["test_cases"] == [
        {
            "identity": (
                "tests.compliance.test_real_transports::test_stdio_failure_path_official_client"
            ),
            "status": "passed",
        }
    ]
