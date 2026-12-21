from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

from scripts.lock_wheelhouse import lock_lines

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2]


def test_hash_lock_is_generated_from_pip_report() -> None:
    report = {
        "install": [
            {
                "metadata": {"name": "local-home-devices-mcp", "version": "2.0.0"},
                "download_info": {"archive_info": {"hashes": {"sha256": "a" * 64}}},
            },
            {
                "metadata": {"name": "AnyIO", "version": "4.14.2"},
                "download_info": {"archive_info": {"hashes": {"sha256": "b" * 64}}},
            },
        ]
    }
    assert lock_lines(report) == [f"AnyIO==4.14.2 --hash=sha256:{'b' * 64}"]


def test_hash_lock_rejects_unverifiable_dependency() -> None:
    report = {
        "install": [
            {
                "metadata": {"name": "AnyIO", "version": "4.14.2"},
                "download_info": {"archive_info": {}},
            }
        ]
    }
    with pytest.raises(ValueError, match="no SHA-256"):
        lock_lines(report)


def test_container_installs_only_from_hash_locked_wheelhouse() -> None:
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "--no-index" in dockerfile
    assert "--find-links=/tmp/wheelhouse" in dockerfile
    assert "--require-hashes" in dockerfile
    assert "--no-deps /tmp/package/*.whl" in dockerfile

    workflow = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    assert "scripts/lock_wheelhouse.py" in workflow
    assert "pip download --require-hashes" in workflow
    assert "wheelhouse/" in workflow


def test_major_version_matches_breaking_contract() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert project["project"]["version"] == "2.1.0"


def test_release_uses_quarantine_digest_and_non_executing_publisher() -> None:
    workflow = (ROOT / ".github/workflows/publish.yml").read_text(encoding="utf-8")
    validate, publisher = workflow.split("\n  publish:\n", 1)
    assert "environment: release" in publisher
    # Releases are cut from the main tip; a stale re-dispatch must refuse
    # before any promotion (prevents regression of the governed latest alias).
    assert "RELEASE_TAG_STALE" in validate
    assert "MCP_QUARANTINE_REGISTRY" in validate
    # Fleet-sanctioned quarantine isolation contract: ghcr.io is permitted as
    # the quarantine host ONLY with a distinct *-quarantine namespace; any
    # host must differ from the production namespace. The enforceable guard
    # (not just a comment) must be present.
    assert "QUARANTINE_INVALID: ghcr.io quarantine must use a distinct" in validate
    assert 'test "${QUARANTINE_REPOSITORY,,}" != "${PRODUCTION_REPOSITORY,,}"' in validate
    assert "docker load" in validate
    # The quarantined image is smoke-tested under read-only authority in a
    # dedicated job that cannot touch production credentials.
    assert "Smoke-test the exact quarantined image (read-only authority)" in validate
    assert "verify-quarantine" in validate
    assert "needs: [validate, orchestrate, verify-quarantine]" in publisher
    # Promotion preserves the tested manifest digest through per-side
    # credentials (no same-host docker-login overwrite, no candidate bytes).
    # The quarantine ref embeds the quarantine username (a registered secret);
    # job outputs containing secret values are dropped by Actions, so the
    # publisher must compose the ref from variables instead of consuming a
    # masked step output (release-channel regression).
    assert "needs.validate.outputs.quarantine_ref" not in publisher
    assert "vars.MCP_QUARANTINE_REPOSITORY" in publisher
    assert "skopeo copy --all --preserve-digests" in publisher
    assert "--src-authfile" in publisher
    assert "--dest-authfile" in publisher
    assert "docker load" not in publisher
    assert "docker run" not in publisher
    assert "actions/checkout" not in publisher
    assert "docker build " not in publisher
