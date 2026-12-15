"""Approval-wrapper contract tests (synthetic fixtures, no network).

The wrapper is the entrypoint that supplies an operator-held EXTERNAL
acceptance authority to the pinned validator. These tests pin its policy:
it must refuse to invent authority, must not modify the assessment, must
run the validator with ``require_approval=True``, and must fail closed on
non-admissible decisions.

All fixtures are modelled data; no provider receipt is produced here.
"""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
STANDARDS = Path(os.environ.get("STANDARDS_DIR", REPO / ".standards"))
WRAPPER = REPO / "scripts" / "validate_adoption_approval.py"

pytestmark = pytest.mark.skipif(
    not (STANDARDS / "contracts" / "validate_adoption.py").is_file(),
    reason="pinned ai-skills contracts checkout (.standards) is unavailable",
)

ASSESSED = "paulomac1000/local-home-devices-mcp"
SHA = "a" * 40
AUTHORITY = {
    "verifier_repository": "paulomac1000/ai-skills",
    "verifier_revision": "b54fc6b27ea80b36a70d5de73445970e17f55789",
    "claim_catalog_repository": "paulomac1000/ai-skills",
    "claim_catalog_revision": "b54fc6b27ea80b36a70d5de73445970e17f55789",
    "workflow_path": ".github/workflows/verifier.yml",
}


def _load_wrapper():
    spec = importlib.util.spec_from_file_location("approval_wrapper", WRAPPER)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader
    spec.loader.exec_module(module)
    return module


wrapper = _load_wrapper()


def _build(**overrides) -> dict[str, str]:
    values = {
        "verifier_repository": AUTHORITY["verifier_repository"],
        "verifier_revision": AUTHORITY["verifier_revision"],
        "claim_catalog_repository": AUTHORITY["claim_catalog_repository"],
        "claim_catalog_revision": AUTHORITY["claim_catalog_revision"],
        "workflow_path": AUTHORITY["workflow_path"],
        "assessed_repository": ASSESSED,
    }
    values.update(overrides)
    return wrapper.build_authority(**values)


@pytest.mark.parametrize(
    "field",
    [
        "verifier_repository",
        "verifier_revision",
        "claim_catalog_repository",
        "claim_catalog_revision",
        "workflow_path",
    ],
)
def test_missing_authority_field_is_refused(field: str) -> None:
    with pytest.raises(ValueError):
        _build(**{field: ""})


def test_short_revision_is_refused() -> None:
    with pytest.raises(ValueError):
        _build(verifier_revision="b54fc6b")


def test_claim_catalog_must_be_external() -> None:
    with pytest.raises(ValueError):
        _build(claim_catalog_repository=ASSESSED)


def test_verifier_repository_must_be_external() -> None:
    with pytest.raises(ValueError):
        _build(verifier_repository=ASSESSED)


def test_workflow_path_shape_is_enforced() -> None:
    with pytest.raises(ValueError):
        _build(workflow_path="verifier.yml")


def test_valid_modelled_authority_is_accepted() -> None:
    assert _build() == AUTHORITY


def _assessment(**overrides) -> dict:
    document = {
        "verification_mode": "provider-backed",
        "decision": {"status": "approve", "rationale": "modelled"},
        "repository": {"name": ASSESSED, "revision": SHA, "source_branch": "main"},
        "residual_risks": [],
    }
    document.update(overrides)
    return document


@pytest.mark.parametrize(
    "document,needle",
    [
        (_assessment(verification_mode="structural-attestation"), "provider-backed"),
        (_assessment(decision={"status": "request-changes", "rationale": "m"}), "approve"),
        (
            _assessment(
                residual_risks=[{"risk": "r", "owner": "o", "mitigation": "m", "blocking": True}]
            ),
            "blocking",
        ),
    ],
)
def test_non_admissible_assessment_is_refused_before_provider_calls(
    tmp_path: Path, document: dict, needle: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "assessment.yaml"
    import yaml

    path.write_text(yaml.safe_dump(document))
    status, findings = wrapper.run_approval_gate(
        path,
        AUTHORITY,
        standards_root=STANDARDS,
        repository_root=tmp_path,
        skills_root=STANDARDS / "skills",
        token="synthetic-token",
    )
    assert status != 0
    assert any(needle in finding for finding in findings), findings


def test_missing_token_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "assessment.yaml"
    import yaml

    path.write_text(yaml.safe_dump(_assessment()))
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    status, findings = wrapper.run_approval_gate(
        path,
        AUTHORITY,
        standards_root=STANDARDS,
        repository_root=tmp_path,
        skills_root=STANDARDS / "skills",
    )
    assert status == 2
    assert any("GITHUB_TOKEN" in finding for finding in findings)


def test_wrapper_supplies_authority_and_requires_approval_without_mutating_assessment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Plumbing contract: authority injected, require_approval=True, assessment untouched."""
    import copy
    import json

    import yaml

    document = _assessment()
    path = tmp_path / "assessment.yaml"
    path.write_text(yaml.safe_dump(document))
    original = copy.deepcopy(document)

    captured: dict = {}

    class _FakeVerifier:
        def __init__(self, token: str) -> None:
            self.token = token
            self.acceptance_authority = None

    def _fake_validate(assessment, catalog, skills_root, **kwargs):
        captured["assessment"] = copy.deepcopy(assessment)
        captured["require_approval"] = kwargs.get("require_approval")
        captured["verifier_authority"] = dict(
            kwargs["evidence_verifier"].acceptance_authority or {}
        )
        return []

    (tmp_path / "catalog.yaml").write_text("{}")
    (tmp_path / "schema.json").write_text("{}")
    monkeypatch.setattr(
        wrapper,
        "_load_modules",
        lambda root: (
            type(
                "V",
                (),
                {
                    "_load_yaml": staticmethod(lambda p: yaml.safe_load(Path(p).read_text())),
                    "validate_document": staticmethod(_fake_validate),
                    "DEFAULT_CATALOG": tmp_path / "catalog.yaml",
                    "DEFAULT_SCHEMA": tmp_path / "schema.json",
                    "_load_json": staticmethod(lambda p: {}),
                    "date": __import__("datetime").date,
                },
            )(),
            type("E", (), {"GitHubEvidenceVerifier": _FakeVerifier})(),
        ),
    )

    status, findings = wrapper.run_approval_gate(
        path,
        AUTHORITY,
        standards_root=tmp_path,
        repository_root=tmp_path,
        skills_root=tmp_path,
        token="synthetic-token",
    )
    assert status == 0, findings
    assert captured["require_approval"] is True
    assert captured["verifier_authority"] == AUTHORITY
    assert json.dumps(captured["assessment"], sort_keys=True) == json.dumps(
        original, sort_keys=True
    ), "the wrapper must not mutate the assessed document"


def test_non_mapping_repository_is_reported_not_crashing(tmp_path: Path) -> None:
    path = tmp_path / "assessment.yaml"
    path.write_text("verification_mode: provider-backed\nrepository: bad\n")
    status, findings = wrapper.run_approval_gate(
        path,
        AUTHORITY,
        standards_root=STANDARDS,
        repository_root=tmp_path,
        skills_root=STANDARDS / "skills",
        token="synthetic-token",
    )
    assert status == 2
    assert any("repository" in finding for finding in findings), findings


def test_yaml_parse_error_is_reported_not_crashing(tmp_path: Path) -> None:
    path = tmp_path / "assessment.yaml"
    path.write_text("repository: [unterminated\n")
    status, findings = wrapper.run_approval_gate(
        path,
        AUTHORITY,
        standards_root=STANDARDS,
        repository_root=tmp_path,
        skills_root=STANDARDS / "skills",
        token="synthetic-token",
    )
    assert status == 2
    assert any("could not be read" in finding for finding in findings), findings
