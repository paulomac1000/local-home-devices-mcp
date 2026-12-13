"""Executable contract tests for the release workflow (CR-05/CR-06).

The publish workflow's promotion and release steps are extracted from
`.github/workflows/publish.yml` and executed against shimmed `docker`/`gh`
binaries, so the identity, conflict and idempotency behavior is proven
without registry or GitHub access.

Covered:
- fresh promotion of immutable sha/version refs + governed latest alias
- an existing immutable ref at a DIFFERENT digest fails closed
- interrupted re-run converges (same digest = idempotent)
- GitHub Release creation embeds the exact revision and image digest
- an existing tag pointing at a different revision fails closed
"""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

import pytest

try:
    import yaml
except ModuleNotFoundError:  # pragma: no cover
    yaml = None

pytestmark = pytest.mark.unit

WORKFLOW = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "publish.yml"

DOCKER_SHIM = """#!/usr/bin/env bash
set -euo pipefail
state="$SHIM_STATE/registry"
mkdir -p "$state"
case "$1" in
  buildx)
    shift
    case "$1" in
      imagetools)
        shift
        case "$1" in
          inspect)
            ref="$2"
            f="$state/$(echo "$ref" | tr '/:' '__')"
            if [[ -f "$f" ]]; then cat "$f"; else exit 1; fi
            ;;
          create)
            ref=""
            for arg in "$@"; do
              if [[ "$arg" == "--tag" ]]; then next_is_tag=1; continue; fi
              if [[ "${next_is_tag:-0}" == "1" ]]; then ref="$arg"; next_is_tag=0; fi
            done
            src="${@: -1}"
            digest="${src##*@}"
            f="$state/$(echo "$ref" | tr '/:' '__')"
            printf '%s' "$digest" > "$f"
            ;;
          *) exit 2 ;;
        esac
        ;;
      *) exit 2 ;;
    esac
    ;;
  *) exit 2 ;;
esac
"""

GH_SHIM = """#!/usr/bin/env bash
set -euo pipefail
state="$SHIM_STATE/github"
mkdir -p "$state"
if [[ "$1" == "api" ]]; then
  tag="${2##*/}"
  f="$state/tag_$(echo "$tag" | tr '/:' '__')"
  if [[ -f "$f" ]]; then cat "$f"; else echo "gh: Not Found" >&2; exit 1; fi
elif [[ "$1" == "release" ]]; then
  shift
  case "$1" in
    view)
      tag="$2"
      f="$state/rel_$(echo "$tag" | tr '/:' '__')"
if [[ -f "$f" ]]; then
  case "${*: -1}" in
    .body) cat "$f" ;;
    *) cat "$f" ;;
  esac
else exit 1; fi
      ;;
    create)
      tag="$2"
      notes=""
      while [[ $# -gt 0 ]]; do
        case "$1" in
          --notes-file) notes="$2"; shift 2 ;;
          *) shift ;;
        esac
      done
      f="$state/rel_$(echo "$tag" | tr '/:' '__')"
      cp "$notes" "$f"
      ;;
    *) exit 2 ;;
  esac
else
  echo "unsupported gh invocation: $*" >&2
  exit 2
fi
"""


def _workflow_scripts() -> dict[str, str]:
    doc = yaml.safe_load(WORKFLOW.read_text())
    scripts = {}
    for job in doc["jobs"].values():
        for step in job.get("steps", []):
            if step.get("run"):
                scripts[step["name"]] = step["run"]
    return scripts


def _make_env(tmp_path: Path) -> dict[str, str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    for name, body in (("docker", DOCKER_SHIM), ("gh", GH_SHIM)):
        path = bin_dir / name
        path.write_text(body)
        path.chmod(path.stat().st_mode | stat.S_IEXEC)
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "SHIM_STATE": str(tmp_path / "state"),
    }
    return env


def _run_step(tmp_path: Path, name: str, env_extra: dict[str, str]) -> subprocess.CompletedProcess:
    scripts = _workflow_scripts()
    script = next(v for k, v in scripts.items() if k.startswith(name))
    env = {**_make_env(tmp_path), **env_extra}
    return subprocess.run(
        ["bash", "-c", script], capture_output=True, text=True, env=env, cwd=tmp_path
    )


PROMOTE = "Promote exact tested digest"
RELEASE = "Create or verify the GitHub Release"

DIGEST = "sha256:" + "a" * 64
OTHER_DIGEST = "sha256:" + "b" * 64
REVISION = "e" * 40


def _promote_env(**overrides) -> dict[str, str]:
    base = {
        "QUARANTINE_REF": "quarantine.example/test:sha-" + REVISION,
        "EXPECTED_DIGEST": DIGEST,
        "REVISION": REVISION,
        "VERSION": "2.0.0",
        "RELEASE_TAG": "v2.0.0",
        "GITHUB_REPOSITORY": "owner/repo",
        "GITHUB_OUTPUT": "/dev/null",
    }
    base.update(overrides)
    return base


def _seed_ref(tmp_path: Path, ref: str, digest: str) -> None:
    registry = tmp_path / "state" / "registry"
    registry.mkdir(parents=True, exist_ok=True)
    (registry / ref.replace("/", "_").replace(":", "_")).write_text(digest)


class TestPromotionIdentity:
    def test_fresh_promotion_creates_immutable_refs_and_latest(self, tmp_path):
        result = _run_step(tmp_path, PROMOTE, _promote_env())
        assert result.returncode == 0, result.stderr
        registry = tmp_path / "state" / "registry"
        names = {p.name for p in registry.iterdir()}
        assert "ghcr.io_owner_repo_sha-" + REVISION in names
        assert "ghcr.io_owner_repo_2.0.0" in names
        assert "ghcr.io_owner_repo_latest" in names

    def test_conflicting_immutable_ref_fails_closed(self, tmp_path):
        _seed_ref(tmp_path, f"ghcr.io/owner/repo:sha-{REVISION}", OTHER_DIGEST)
        result = _run_step(tmp_path, PROMOTE, _promote_env())
        assert result.returncode == 1
        assert "REF_CONFLICT" in result.stderr

    def test_conflicting_version_ref_fails_closed(self, tmp_path):
        _seed_ref(tmp_path, "ghcr.io/owner/repo:sha-" + REVISION, DIGEST)
        _seed_ref(tmp_path, "ghcr.io/owner/repo:2.0.0", OTHER_DIGEST)
        result = _run_step(tmp_path, PROMOTE, _promote_env())
        assert result.returncode == 1
        assert "REF_CONFLICT" in result.stderr

    def test_interrupted_rerun_converges(self, tmp_path):
        first = _run_step(tmp_path, PROMOTE, _promote_env())
        assert first.returncode == 0, first.stderr
        second = _run_step(tmp_path, PROMOTE, _promote_env())
        assert second.returncode == 0, second.stderr
        assert "idempotent" in second.stdout

    def test_latest_moves_to_verified_digest(self, tmp_path):
        _seed_ref(tmp_path, "ghcr.io/owner/repo:latest", OTHER_DIGEST)
        result = _run_step(tmp_path, PROMOTE, _promote_env())
        assert result.returncode == 0, result.stderr
        latest = tmp_path / "state" / "registry" / "ghcr.io_owner_repo_latest"
        assert latest.read_text() == DIGEST

    def test_sha_dispatched_run_skips_version_and_release_refs(self, tmp_path):
        result = _run_step(tmp_path, PROMOTE, _promote_env(RELEASE_TAG=""))
        assert result.returncode == 0, result.stderr
        registry = tmp_path / "state" / "registry"
        names = {p.name for p in registry.iterdir()}
        assert "ghcr.io_owner_repo_sha-" + REVISION in names
        assert "ghcr.io_owner_repo_latest" not in names


class TestReleaseCreation:
    def _release_env(self, **overrides) -> dict[str, str]:
        base = {
            "GH_REPO": "owner/repo",
            "RELEASE_TAG": "v2.0.0",
            "REVISION": REVISION,
            "VERSION": "2.0.0",
            "IMAGE_DIGEST": DIGEST,
            "IMAGE_NAME": "ghcr.io/owner/repo",
        }
        base.update(overrides)
        return base

    def _changelog(self, tmp_path: Path) -> None:
        (tmp_path / "CHANGELOG.md").write_text(
            "# Changelog\n\n## [2.0.0] - 2026-01-01\n\nBreaking hardening release.\n\n"
            "## [1.5.0] - 2025-01-01\n\nOld notes.\n"
        )

    def test_release_created_with_exact_identities(self, tmp_path):
        self._changelog(tmp_path)
        result = _run_step(tmp_path, RELEASE, self._release_env())
        assert result.returncode == 0, result.stderr
        body = (tmp_path / "state" / "github" / "rel_v2.0.0").read_text()
        assert "Breaking hardening release." in body
        assert REVISION in body
        assert DIGEST in body
        assert "Old notes." not in body

    def test_existing_release_is_idempotent(self, tmp_path):
        self._changelog(tmp_path)
        assert _run_step(tmp_path, RELEASE, self._release_env()).returncode == 0
        second = _run_step(tmp_path, RELEASE, self._release_env())
        assert second.returncode == 0, second.stderr
        assert "already exists" in second.stdout

    def test_conflicting_tag_target_fails_closed(self, tmp_path):
        self._changelog(tmp_path)
        github = tmp_path / "state" / "github"
        github.mkdir(parents=True, exist_ok=True)
        (github / "tag_v2.0.0").write_text("f" * 40)
        result = _run_step(tmp_path, RELEASE, self._release_env())
        assert result.returncode == 1
        assert "TAG_CONFLICT" in result.stderr

    def test_sha_dispatch_creates_no_release(self, tmp_path):
        result = _run_step(tmp_path, RELEASE, self._release_env(RELEASE_TAG=""))
        assert result.returncode == 0, result.stderr
        assert not (tmp_path / "state" / "github" / "rel_v2.0.0").exists()
