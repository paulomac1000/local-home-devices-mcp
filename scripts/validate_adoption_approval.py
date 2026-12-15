#!/usr/bin/env python3
"""Run the pinned adoption validator under an operator-supplied EXTERNAL acceptance authority.

The stock CLI constructs ``GitHubEvidenceVerifier`` with
``acceptance_authority=None``, which the validator reports as
"candidate-local verification is diagnostic only". Formal approval therefore
requires a pinned external verifier and claim catalog.

IMPORTANT LIMITATION: this wrapper is an execution entrypoint, not a
qualified external verifier. Assigning operator-supplied coordinates to
``verifier.acceptance_authority`` does not establish their provenance,
independence, or that the referenced workflow exists. The pins must be
independently established (existing immutable repositories/workflow,
provider readback) and the decision must come from an independent reviewer;
the wrapper only refuses malformed or self-referential coordinate sets and
runs the unmodified validator.

- both repositories must be external to the assessed repository;
- both revisions must be full immutable SHAs;
- the assessment must already be ``provider-backed`` with
  ``decision.status: approve`` and no blocking residual risk;
- the pinned validator is executed unmodified with ``require_approval=True``;
- the verifier's ``verify_review`` still requires an APPROVED review bound to
  the assessed commit by an identity independent of ``prepared_by`` and the
  PR/commit/evidence producers.

Usage:
  python scripts/validate_adoption_approval.py assessment.yaml \\
    --standards-root /path/to/pinned/ai-skills \\
    --verifier-repository OWNER/REPO --verifier-revision <40-hex> \\
    --claim-catalog-repository OWNER/REPO --claim-catalog-revision <40-hex> \\
    --workflow-path .github/workflows/verifier.yml \\
    --repository-root /path/to/detached/assessed/checkout \\
    --skills-root /path/to/pinned/ai-skills/skills
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import yaml

FULL_SHA = re.compile(r"^[0-9a-f]{40}$")
WORKFLOW_PATH = re.compile(r"^[.]github/workflows/[A-Za-z0-9._/-]+[.]ya?ml$")
REPOSITORY = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
AUTHORITY_FIELDS = (
    "verifier_repository",
    "verifier_revision",
    "claim_catalog_repository",
    "claim_catalog_revision",
    "workflow_path",
)


def build_authority(
    *,
    verifier_repository: str,
    verifier_revision: str,
    claim_catalog_repository: str,
    claim_catalog_revision: str,
    workflow_path: str,
    assessed_repository: str,
) -> dict[str, str]:
    """Validate and return the immutable external acceptance coordinates."""
    values = {
        "verifier_repository": verifier_repository,
        "verifier_revision": verifier_revision,
        "claim_catalog_repository": claim_catalog_repository,
        "claim_catalog_revision": claim_catalog_revision,
        "workflow_path": workflow_path,
    }
    for field, value in values.items():
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{field} must be a non-empty string")
    for field in ("verifier_repository", "claim_catalog_repository"):
        if REPOSITORY.fullmatch(values[field]) is None:
            raise ValueError(f"{field} must be a canonical OWNER/REPO identifier")
        if assessed_repository and values[field].casefold() == assessed_repository.casefold():
            raise ValueError(f"{field} must be external to the assessed repository")
    for field in ("verifier_revision", "claim_catalog_revision"):
        if FULL_SHA.fullmatch(values[field]) is None:
            raise ValueError(f"{field} must be a full immutable commit SHA")
    if WORKFLOW_PATH.fullmatch(values["workflow_path"]) is None:
        raise ValueError("workflow_path must identify a GitHub workflow YAML file")
    return values


def _load_modules(standards_root: Path) -> tuple[Any, Any]:
    contracts = standards_root / "contracts"
    if not (contracts / "validate_adoption.py").is_file():
        raise ValueError(f"standards root does not contain pinned contracts: {standards_root}")
    sys.path.insert(0, str(contracts))
    import validate_adoption as validator

    import evidence as evidence_module

    return validator, evidence_module


def _assessment_gate_problems(assessment: Mapping[str, Any]) -> list[str]:
    """Fail-closed preconditions mirrored from the pinned standard."""
    problems: list[str] = []
    if assessment.get("verification_mode") != "provider-backed":
        problems.append("verification_mode must be provider-backed for approval")
    decision = assessment.get("decision")
    if not isinstance(decision, Mapping) or decision.get("status") != "approve":
        problems.append("decision.status must be approve for an acceptance gate")
    risks = assessment.get("residual_risks")
    if isinstance(risks, Sequence):
        for index, risk in enumerate(risks):
            if isinstance(risk, Mapping) and risk.get("blocking") is True:
                problems.append(f"residual_risks[{index}] is blocking; approval is not admissible")
    return problems


def run_approval_gate(
    assessment_path: Path,
    authority: Mapping[str, str],
    *,
    standards_root: Path,
    repository_root: Path,
    skills_root: Path,
    github_token_env: str = "GITHUB_TOKEN",
    token: str | None = None,
) -> tuple[int, list[str]]:
    """Execute the pinned validator under the supplied external authority."""
    validator, evidence_module = _load_modules(standards_root)
    try:
        assessment = validator._load_yaml(assessment_path)
    except (OSError, yaml.YAMLError) as exc:
        return 2, [f"assessment could not be read: {exc}"]
    if not isinstance(assessment, Mapping):
        return 2, ["assessment must be a mapping"]

    repository = assessment.get("repository")
    if not isinstance(repository, Mapping):
        return 2, ["assessment.repository must be a mapping with a name"]
    assessed_repository = str(repository.get("name") or "")
    # Re-validate coordinates against the assessed repository read from the file,
    # so a mismatched CLI value cannot silently pass.
    for field in ("verifier_repository", "claim_catalog_repository"):
        if (
            assessed_repository
            and str(authority.get(field, "")).casefold() == assessed_repository.casefold()
        ):
            return 2, [f"{field} must be external to the assessed repository"]

    problems = _assessment_gate_problems(assessment)
    if problems:
        return 1, problems

    effective_token = token if token is not None else os.environ.get(github_token_env, "")
    if not effective_token.strip():
        return 2, [f"{github_token_env} must hold a read-only GitHub token for provider evidence"]
    verifier = evidence_module.GitHubEvidenceVerifier(effective_token)
    verifier.acceptance_authority = dict(authority)

    catalog = validator._load_yaml(validator.DEFAULT_CATALOG)
    schema = validator._load_json(validator.DEFAULT_SCHEMA)
    findings = validator.validate_document(
        assessment,
        catalog,
        skills_root,
        require_approval=True,
        as_of=validator.date.today(),
        schema=schema,
        repository_root=repository_root,
        evidence_verifier=verifier,
    )
    rendered = [str(finding) for finding in findings]
    return (1 if rendered else 0), rendered


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("assessment", type=Path)
    parser.add_argument("--standards-root", type=Path, required=True)
    parser.add_argument("--verifier-repository", required=True)
    parser.add_argument("--verifier-revision", required=True)
    parser.add_argument("--claim-catalog-repository", required=True)
    parser.add_argument("--claim-catalog-revision", required=True)
    parser.add_argument("--workflow-path", required=True)
    parser.add_argument("--repository-root", type=Path, default=Path.cwd())
    parser.add_argument("--skills-root", type=Path, required=True)
    parser.add_argument("--github-token-env", default="GITHUB_TOKEN")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        validator, _ = _load_modules(args.standards_root)
        assessment = validator._load_yaml(args.assessment)
        repository = assessment.get("repository") if isinstance(assessment, Mapping) else None
        if not isinstance(repository, Mapping):
            raise ValueError("assessment.repository must be a mapping with a name")
        assessed_repository = str(repository.get("name") or "")
        authority = build_authority(
            verifier_repository=args.verifier_repository,
            verifier_revision=args.verifier_revision,
            claim_catalog_repository=args.claim_catalog_repository,
            claim_catalog_revision=args.claim_catalog_revision,
            workflow_path=args.workflow_path,
            assessed_repository=assessed_repository,
        )
    except (OSError, ValueError, yaml.YAMLError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(
        "NOTE: authority coordinates are operator-supplied; independence and workflow existence "
        "are not verified by this wrapper and must be established independently.",
        file=sys.stderr,
    )
    status, findings = run_approval_gate(
        args.assessment,
        authority,
        standards_root=args.standards_root,
        repository_root=args.repository_root,
        skills_root=args.skills_root,
        github_token_env=args.github_token_env,
    )
    for finding in findings:
        print(finding, file=sys.stderr)
    if status == 0:
        print("approval gate passed under the supplied external acceptance authority")
    return status


if __name__ == "__main__":
    raise SystemExit(main())
