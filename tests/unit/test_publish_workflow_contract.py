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

import json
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
  buildx) shift ;;
  *) exit 2 ;;
esac
case "$1" in
  imagetools) shift ;;
  *) exit 2 ;;
esac
case "$1" in
  inspect)
    shift
    ref="$1"
    f="$state/$(echo "$ref" | tr '/:' '__')"
    if [[ -n "${SHIM_INSPECT_ERROR:-}" ]]; then
      echo "unauthorized: authentication required" >&2
      exit 1
    fi
    if [[ -n "${SHIM_INSPECT_ERROR_TEXT:-}" ]]; then
      marker="$state/.error_emitted"
      if [[ "${SHIM_ERROR_ONCE:-}" == "1" && -f "$marker" ]]; then
        :
      else
        touch "$marker"
        echo "$SHIM_INSPECT_ERROR_TEXT" >&2
        exit 1
      fi
    fi
    if [[ -n "${SHIM_POST_VERIFY_ERROR:-}" ]]; then
      if grep -qx "$ref" "$state/.created_by_us" 2>/dev/null; then
        echo "network timeout" >&2
        exit 1
      fi
    fi
    if [[ -f "$f" ]]; then cat "$f"; else echo "ERROR: ${ref}: not found" >&2; exit 1; fi
    ;;
  create)
    shift
    src="${@: -1}"
    digest="${src##*@}"
    ref=""
    args=("$@")
    i=0
    while [[ $i -lt ${#args[@]} ]]; do
      if [[ "${args[$i]}" == "--tag" ]]; then
        ref="${args[$((i + 1))]}"
        i=$((i + 2))
      else
        i=$((i + 1))
      fi
    done
    printf '%s' "$digest" > "$state/$(echo "$ref" | tr '/:' '__')"
    echo "$ref" >> "$state/.created_by_us"
    ;;
  *) exit 2 ;;
esac
"""

GH_SHIM = """#!/usr/bin/env bash
set -euo pipefail
state="$SHIM_STATE/github"
mkdir -p "$state"
if [[ "$1" == "api" ]]; then
  path="$2"
  if [[ -n "${SHIM_GH_API_ERROR:-}" ]]; then
    echo "gh: HTTP 500" >&2
    exit 1
  fi
  case "$path" in
    */git/refs/tags/*)
      tag="${path##*/}"
      f="$state/tagref_$tag"
      if [[ -f "$f" ]]; then cat "$f"; else echo "gh: Not Found (HTTP 404)" >&2; exit 1; fi
      ;;
    */git/tags/*)
      sha="${path##*/}"
      f="$state/tagobj_$sha"
      if [[ -f "$f" ]]; then cat "$f"; else echo "gh: Not Found (HTTP 404)" >&2; exit 1; fi
      ;;
    *) echo "gh: unsupported api path $path" >&2; exit 2 ;;
  esac
elif [[ "$1" == "release" ]]; then
  shift
  case "$1" in
    view)
      tag="$2"
      f="$state/rel_$tag"
      if [[ -f "$f" ]]; then cat "$f"; else echo "gh: release not found" >&2; exit 1; fi
      ;;
    create)
      tag="$2"
      notes=""
      shift 2
      while [[ $# -gt 0 ]]; do
        case "$1" in
          --notes-file) notes="$2"; shift 2 ;;
          *) shift ;;
        esac
      done
      body="$(cat "$notes")"
      python3 - "$tag" "$body" "$state/rel_$tag" <<'PY'
import json, sys
tag, body, out = sys.argv[1], sys.argv[2], sys.argv[3]
json.dump({"tagName": tag, "isDraft": False, "isPrerelease": False, "body": body}, open(out, "w"))
PY
      ;;
    *) echo "unsupported gh invocation: $*" >&2; exit 2 ;;
  esac
else
  echo "unsupported gh invocation: $*" >&2
  exit 2
fi
"""


SKOPEO_SHIM = """#!/usr/bin/env bash
set -euo pipefail
state="$SHIM_STATE/registry"
mkdir -p "$state"
if [[ "$1" == "inspect" ]]; then
  src="${@: -1}"
  digest="${src##*@}"
  if [[ -n "${SHIM_SKOPEO_ERROR:-}" ]]; then echo "unauthorized" >&2; exit 1; fi
  printf '%s' "$digest"
elif [[ "$1" == "copy" ]]; then
  src=""
  dest="${@: -1}"
  for arg in "$@"; do
    case "$arg" in
      docker://*@sha256:*) src="$arg" ;;
    esac
  done
  if [[ -z "$src" ]]; then echo "no source" >&2; exit 1; fi
  digest="${src##*@}"
  ref="${dest#docker://}"
  if [[ -n "${SHIM_SKOPEO_COPY_ERROR:-}" ]]; then echo "copy failed" >&2; exit 1; fi
  printf '%s' "$digest" > "$state/$(echo "$ref" | tr '/:' '__')"
  echo "$ref" >> "$state/.created_by_us"
  printf '%s\n' "$*" >> "$state/.copy_args"
else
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
    for name, body in (("docker", DOCKER_SHIM), ("gh", GH_SHIM), ("skopeo", SKOPEO_SHIM)):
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
        "QUARANTINE_REGISTRY": "quarantine.example",
        "QUARANTINE_REPOSITORY": "test/repo-quarantine",
        "MCP_QUARANTINE_REGISTRY": "quarantine.example",
        "MCP_QUARANTINE_REPOSITORY": "test/repo-quarantine",
        "EXPECTED_DIGEST": DIGEST,
        "REVISION": REVISION,
        "VERSION": "2.0.0",
        "RELEASE_TAG": "v2.0.0",
        "GITHUB_REPOSITORY": "owner/repo",
        "GITHUB_OUTPUT": "/dev/null",
        "QUARANTINE_AUTHFILE": "/dev/null",
        "PRODUCTION_AUTHFILE": "/dev/null",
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


class TestRegistryObservationStates:
    """F03: only a CONFIRMED absent reference may be created."""

    def test_inspection_error_aborts_without_writing(self, tmp_path):
        _seed_ref(tmp_path, f"ghcr.io/owner/repo:sha-{REVISION}", OTHER_DIGEST)
        result = _run_step(tmp_path, PROMOTE, _promote_env(SHIM_INSPECT_ERROR="1"))
        assert result.returncode == 1
        assert "REF_UNOBSERVABLE" in result.stderr
        # The pre-existing conflicting reference was NOT overwritten.
        ref = tmp_path / "state" / "registry" / ("ghcr.io_owner_repo_sha-" + REVISION)
        assert ref.read_text() == OTHER_DIGEST

    def test_post_write_verification_failure_aborts(self, tmp_path):
        result = _run_step(tmp_path, PROMOTE, _promote_env(SHIM_POST_VERIFY_ERROR="1"))
        assert result.returncode == 1
        assert "REF_UNVERIFIED" in result.stderr

    def test_confirmed_absent_still_creates(self, tmp_path):
        result = _run_step(tmp_path, PROMOTE, _promote_env())
        assert result.returncode == 0, result.stderr

    def test_confirmed_present_match_is_idempotent(self, tmp_path):
        _seed_ref(tmp_path, f"ghcr.io/owner/repo:sha-{REVISION}", DIGEST)
        _seed_ref(tmp_path, "ghcr.io/owner/repo:2.0.0", DIGEST)
        _seed_ref(tmp_path, "ghcr.io/owner/repo:latest", DIGEST)
        result = _run_step(tmp_path, PROMOTE, _promote_env())
        assert result.returncode == 0, result.stderr
        assert "idempotent" in result.stdout

    def test_multiline_contradictory_absence_never_writes(self, tmp_path):
        ref = f"ghcr.io/owner/repo:sha-{REVISION}"
        text = f"ERROR: {ref}: not found\nERROR: {ref}: unauthorized: authentication required"
        result = _run_step(
            tmp_path,
            PROMOTE,
            _promote_env(SHIM_INSPECT_ERROR_TEXT=text),
        )
        assert result.returncode == 1
        assert "REF_UNOBSERVABLE" in result.stderr
        registry = tmp_path / "state" / "registry"
        assert not registry.exists() or not [
            p for p in registry.iterdir() if not p.name.startswith(".")
        ], "forbidden outcomes must not initiate any registry mutation"
        assert not (registry / ".created_by_us").exists()

    def test_multiline_extra_warning_never_writes(self, tmp_path):
        ref = f"ghcr.io/owner/repo:sha-{REVISION}"
        text = f"ERROR: {ref}: not found\nlevel=warning: transient credential lookup"
        result = _run_step(tmp_path, PROMOTE, _promote_env(SHIM_INSPECT_ERROR_TEXT=text))
        assert result.returncode == 1
        assert "REF_UNOBSERVABLE" in result.stderr
        registry = tmp_path / "state" / "registry"
        assert not registry.exists() or not [
            p for p in registry.iterdir() if not p.name.startswith(".")
        ], "forbidden outcomes must not initiate any registry mutation"
        assert not (registry / ".created_by_us").exists()

    def test_qualified_manifest_unknown_absence_still_creates(self, tmp_path):
        ref = f"ghcr.io/owner/repo:sha-{REVISION}"
        result = _run_step(
            tmp_path,
            PROMOTE,
            _promote_env(
                SHIM_INSPECT_ERROR_TEXT=f"ERROR: {ref}: manifest unknown",
                SHIM_ERROR_ONCE="1",
            ),
        )
        assert result.returncode == 0, result.stderr
        registry = tmp_path / "state" / "registry"
        assert registry.joinpath("ghcr.io_owner_repo_sha-" + REVISION).is_file()

    def test_confirmed_conflict_still_fails(self, tmp_path):
        _seed_ref(tmp_path, f"ghcr.io/owner/repo:sha-{REVISION}", OTHER_DIGEST)
        result = _run_step(tmp_path, PROMOTE, _promote_env())
        assert result.returncode == 1
        assert "REF_CONFLICT" in result.stderr


NOTES = "Breaking hardening release.\n"
NOTES_SHA = "0" * 64


def _write_notes(tmp_path: Path, body: str = NOTES, sha: str = NOTES_SHA) -> None:
    (tmp_path / "release-notes.md").write_text(body)


def _seed_tagref(tmp_path: Path, tag: str, payload: dict) -> None:
    github = tmp_path / "state" / "github"
    github.mkdir(parents=True, exist_ok=True)
    (github / f"tagref_{tag}").write_text(json.dumps(payload))


def _seed_tagobj(tmp_path: Path, sha: str, payload: dict) -> None:
    github = tmp_path / "state" / "github"
    github.mkdir(parents=True, exist_ok=True)
    (github / f"tagobj_{sha}").write_text(json.dumps(payload))


def _seed_release(tmp_path: Path, tag: str, payload: dict) -> None:
    github = tmp_path / "state" / "github"
    github.mkdir(parents=True, exist_ok=True)
    (github / f"rel_{tag}").write_text(json.dumps(payload))


class TestReleaseCreation:
    def _release_env(self, **overrides) -> dict[str, str]:
        base = {
            "GH_REPO": "owner/repo",
            "RELEASE_TAG": "v2.0.0",
            "REVISION": REVISION,
            "VERSION": "2.0.0",
            "IMAGE_DIGEST": DIGEST,
            "IMAGE_NAME": "ghcr.io/owner/repo",
            "NOTES_SHA256": NOTES_SHA,
        }
        base.update(overrides)
        return base

    def test_lightweight_tag_creates_release_with_bound_notes(self, tmp_path):
        _write_notes(tmp_path)
        _seed_tagref(tmp_path, "v2.0.0", {"object": {"type": "commit", "sha": REVISION}})
        result = _run_step(tmp_path, RELEASE, self._release_env())
        assert result.returncode == 0, result.stderr
        body = json.loads((tmp_path / "state" / "github" / "rel_v2.0.0").read_text())["body"]
        assert NOTES.strip() in body
        assert REVISION in body
        assert DIGEST in body
        assert NOTES_SHA in body

    def test_annotated_tag_chain_dereferences_to_commit(self, tmp_path):
        _write_notes(tmp_path)
        _seed_tagref(tmp_path, "v2.0.0", {"object": {"type": "tag", "sha": "obj1"}})
        _seed_tagobj(tmp_path, "obj1", {"object": {"type": "tag", "sha": "obj2"}})
        _seed_tagobj(tmp_path, "obj2", {"object": {"type": "commit", "sha": REVISION}})
        result = _run_step(tmp_path, RELEASE, self._release_env())
        assert result.returncode == 0, result.stderr

    def test_annotated_tag_wrong_commit_conflicts(self, tmp_path):
        _write_notes(tmp_path)
        _seed_tagref(tmp_path, "v2.0.0", {"object": {"type": "tag", "sha": "obj1"}})
        _seed_tagobj(tmp_path, "obj1", {"object": {"type": "commit", "sha": "f" * 40}})
        result = _run_step(tmp_path, RELEASE, self._release_env())
        assert result.returncode == 1
        assert "TAG_CONFLICT" in result.stderr

    def test_missing_tag_refuses_release(self, tmp_path):
        _write_notes(tmp_path)
        result = _run_step(tmp_path, RELEASE, self._release_env())
        assert result.returncode == 1
        assert "TAG_MISSING" in result.stderr

    def test_unobservable_tag_refuses_mutation(self, tmp_path):
        _write_notes(tmp_path)
        result = _run_step(tmp_path, RELEASE, self._release_env(SHIM_GH_API_ERROR="1"))
        assert result.returncode == 1
        assert "TAG_UNOBSERVABLE" in result.stderr
        assert not (tmp_path / "state" / "github" / "rel_v2.0.0").exists()

    def test_existing_release_converges_and_must_be_published(self, tmp_path):
        _write_notes(tmp_path)
        _seed_tagref(tmp_path, "v2.0.0", {"object": {"type": "commit", "sha": REVISION}})
        _seed_release(
            tmp_path,
            "v2.0.0",
            {
                "tagName": "v2.0.0",
                "isDraft": False,
                "isPrerelease": False,
                "body": f"{NOTES}\n{REVISION} {DIGEST} {NOTES_SHA}",
            },
        )
        result = _run_step(tmp_path, RELEASE, self._release_env())
        assert result.returncode == 0, result.stderr
        assert "already exists" in result.stdout

    def test_draft_release_is_not_accepted(self, tmp_path):
        _write_notes(tmp_path)
        _seed_tagref(tmp_path, "v2.0.0", {"object": {"type": "commit", "sha": REVISION}})
        _seed_release(
            tmp_path,
            "v2.0.0",
            {
                "tagName": "v2.0.0",
                "isDraft": True,
                "isPrerelease": False,
                "body": f"{REVISION} {DIGEST} {NOTES_SHA}",
            },
        )
        result = _run_step(tmp_path, RELEASE, self._release_env())
        assert result.returncode != 0

    def test_sha_dispatch_creates_no_release(self, tmp_path):
        result = _run_step(tmp_path, RELEASE, self._release_env(RELEASE_TAG=""))
        assert result.returncode == 0, result.stderr
        assert not (tmp_path / "state" / "github" / "rel_v2.0.0").exists()


RENDER = "Render release notes from the validated revision"
VERIFY_NOTES = "Verify transferred release notes integrity"


class TestReleaseNotesRendering:
    """F05: notes are rendered from the validated revision and transferred as data."""

    def _changelog(self, tmp_path: Path, body: str) -> None:
        (tmp_path / "CHANGELOG.md").write_text(body)

    def _run_render(self, tmp_path: Path, version: str = "2.0.0"):
        output = tmp_path / "gh_output"
        output.write_text("")
        result = _run_step(tmp_path, RENDER, {"VERSION": version, "GITHUB_OUTPUT": str(output)})
        return result, output

    def test_renders_only_the_release_section(self, tmp_path):
        self._changelog(
            tmp_path,
            "# Changelog\n\n## [2.0.0] - 2026-01-01\n\nBreaking hardening.\n\n"
            "## [1.5.0] - 2025-01-01\n\nOld notes.\n",
        )
        result, output = self._run_render(tmp_path)
        assert result.returncode == 0, result.stderr
        notes = (tmp_path / "release-notes.md").read_text()
        assert "Breaking hardening." in notes
        assert "Old notes." not in notes
        assert "notes_sha256=" in output.read_text()

    def test_ambiguous_sections_fail_closed(self, tmp_path):
        self._changelog(
            tmp_path,
            "## [2.0.0] - 2026-01-01\n\nfirst\n\n## [2.0.0] - 2026-02-01\n\nsecond\n",
        )
        result, _ = self._run_render(tmp_path)
        assert result.returncode != 0
        assert "ambiguous" in result.stderr.lower()

    def test_missing_section_uses_bounded_fallback(self, tmp_path):
        self._changelog(tmp_path, "# Changelog\n\n## [1.0.0] - 2025-01-01\n\nold\n")
        result, _ = self._run_render(tmp_path)
        assert result.returncode == 0, result.stderr
        notes = (tmp_path / "release-notes.md").read_text()
        assert notes.strip()
        assert "CHANGELOG.md" in notes

    def test_transfer_integrity_accepts_matching_digest(self, tmp_path):
        (tmp_path / "release-notes.md").write_text("notes body\n")
        digest = subprocess.run(
            ["sha256sum", "release-notes.md"], cwd=tmp_path, capture_output=True, text=True
        ).stdout.split()[0]
        result = _run_step(tmp_path, VERIFY_NOTES, {"EXPECTED_NOTES_SHA256": digest})
        assert result.returncode == 0, result.stderr

    def test_transfer_integrity_rejects_mismatch(self, tmp_path):
        (tmp_path / "release-notes.md").write_text("notes body\n")
        result = _run_step(tmp_path, VERIFY_NOTES, {"EXPECTED_NOTES_SHA256": "0" * 64})
        assert result.returncode != 0

    def test_transfer_integrity_rejects_empty_notes(self, tmp_path):
        (tmp_path / "release-notes.md").write_text("")
        digest = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
        result = _run_step(tmp_path, VERIFY_NOTES, {"EXPECTED_NOTES_SHA256": digest})
        assert result.returncode != 0


VALIDATE_QUARANTINE = "Validate isolated quarantine registry configuration"


class TestQuarantineIsolationGuard:
    """The quarantine namespace contract permits the fleet ghcr pattern only."""

    def _run(self, tmp_path, registry, repository, production="owner/repo"):
        return _run_step(
            tmp_path,
            VALIDATE_QUARANTINE,
            {
                "QUARANTINE_REGISTRY": registry,
                "QUARANTINE_REPOSITORY": repository,
                "PRODUCTION_REPOSITORY": production,
            },
        )

    def test_ghcr_with_quarantine_namespace_is_allowed(self, tmp_path):
        result = self._run(tmp_path, "ghcr.io", "owner/repo-quarantine")
        assert result.returncode == 0, result.stderr

    def test_ghcr_without_quarantine_suffix_is_rejected(self, tmp_path):
        result = self._run(tmp_path, "ghcr.io", "owner/repo")
        assert result.returncode != 0
        assert "QUARANTINE_INVALID" in result.stderr

    def test_same_repository_namespace_is_always_rejected(self, tmp_path):
        result = self._run(tmp_path, "quay.io", "owner/repo")
        assert result.returncode != 0

    def test_distinct_host_and_namespace_is_allowed(self, tmp_path):
        result = self._run(tmp_path, "quay.io", "sandbox/repo-quarantine")
        assert result.returncode == 0, result.stderr

    def test_empty_configuration_is_rejected(self, tmp_path):
        assert self._run(tmp_path, "", "owner/repo-quarantine").returncode != 0
        assert self._run(tmp_path, "ghcr.io", "").returncode != 0


class TestPromotionCredentialSides:
    """N4: quarantine->production uses the quarantine source credential;
    production->production (latest) uses production credentials on both sides."""

    def test_latest_copy_uses_production_authfile_on_both_sides(self, tmp_path):
        q = str(tmp_path / "quarantine-auth.json")
        p = str(tmp_path / "production-auth.json")
        result = _run_step(
            tmp_path, PROMOTE, _promote_env(QUARANTINE_AUTHFILE=q, PRODUCTION_AUTHFILE=p)
        )
        assert result.returncode == 0, result.stderr
        lines = (tmp_path / "state" / "registry" / ".copy_args").read_text().splitlines()
        latest = [line for line in lines if line.endswith(":latest")]
        assert len(latest) == 1, lines
        assert f"--src-authfile {p}" in latest[0]
        assert f"--dest-authfile {p}" in latest[0]

    def test_quarantine_to_production_copy_uses_quarantine_source_credential(self, tmp_path):
        q = str(tmp_path / "quarantine-auth.json")
        p = str(tmp_path / "production-auth.json")
        result = _run_step(
            tmp_path, PROMOTE, _promote_env(QUARANTINE_AUTHFILE=q, PRODUCTION_AUTHFILE=p)
        )
        assert result.returncode == 0, result.stderr
        lines = (tmp_path / "state" / "registry" / ".copy_args").read_text().splitlines()
        immutable = [line for line in lines if "sha-" in line]
        assert immutable
        assert f"--src-authfile {q}" in immutable[0]
        assert f"--dest-authfile {p}" in immutable[0]


class TestMaskedOutputWiring:
    """The publisher must never depend on a username-bearing job output."""

    def test_publisher_composes_source_ref_from_variables(self):
        import yaml as _yaml

        doc = _yaml.safe_load(WORKFLOW.read_text())
        publish_steps = doc["jobs"]["publish"]["steps"]
        joined = "\n".join(str(step) for step in publish_steps)
        assert "needs.validate.outputs.quarantine_ref" not in joined
        promote = next(step for step in publish_steps if step.get("id") == "promote")
        env = promote["env"]
        assert "QUARANTINE_REGISTRY" in env
        assert "QUARANTINE_REPOSITORY" in env
        assert (
            'source_ref="$QUARANTINE_REGISTRY/$QUARANTINE_REPOSITORY@$EXPECTED_DIGEST"'
            in promote["run"]
        )


class TestReleaseConcurrencyContract:
    """6.2: tag push and tag dispatch normalize to the same concurrency group;
    the stale rule rejects an older release tag after a newer one exists."""

    def test_concurrency_group_normalizes_tag_push_and_dispatch(self):
        import yaml as _yaml

        doc = _yaml.safe_load(WORKFLOW.read_text())
        group = doc["concurrency"]["group"]
        marker = (
            "${{ github.event_name == 'workflow_dispatch'"
            " && inputs.release_ref || github.ref_name }}"
        )
        assert group == "release-" + marker

    def test_release_tag_stale_rule_is_enforced_in_validate(self):
        """Reguła newest-release-tag chroni latest alias przed regresją."""
        validate_text = _workflow_scripts()["Resolve immutable release identity"]
        assert "RELEASE_TAG_STALE" in validate_text
        assert "newest_release_tag" in validate_text

    def test_stale_rule_lives_in_validate_and_promotion_is_pure_promotion(self):
        scripts = _workflow_scripts()
        promote = next(v for k, v in scripts.items() if k.startswith("Promote exact tested digest"))
        assert "RELEASE_TAG_STALE" not in promote
        validate_text = _workflow_scripts()["Resolve immutable release identity"]
        assert "RELEASE_TAG_STALE" in validate_text

    def test_dispatch_rejects_qualified_tag_form(self):
        """Codex P2: dispatch przyjmuje wyłącznie krótki tag lub pełny SHA.
        Kwalifikowana forma refs/tags/... jest konceptem push-event i jest
        odrzucana, aby klucz concurrency zgadzał się z tag push."""
        validate_text = _workflow_scripts()["Resolve immutable release identity"]
        assert "RELEASE_REF_QUALIFIED" in validate_text
        assert "refs/tags/*" in validate_text


class TestRegistryAbsenceClassification:
    """6.1: absence requires the client's authoritative top-level not-found
    diagnostic naming the full reference. Wrapped transport/credential
    failures classify as UNOBSERVABLE and abort without writing."""

    def _run_promote(self, tmp_path, error_text, *, sibling=False, dot_wildcard=False):
        if sibling:
            text = f"ERROR: ghcr.io/owner/repo:sha-{REVISION}X9: not found"
        elif dot_wildcard:
            text = f"ERROR: ghcrXio/owner/repo:sha-{REVISION}: not found"
        else:
            text = f"ERROR: ghcr.io/owner/repo:sha-{REVISION}: {error_text}"
        return _run_step(
            tmp_path,
            PROMOTE,
            _promote_env(
                SHIM_INSPECT_ERROR_TEXT=text,
                SHIM_ERROR_ONCE="1",
            ),
        )

    def test_authoritative_not_found_is_absent_and_creates(self, tmp_path):
        result = self._run_promote(tmp_path, "not found")
        assert result.returncode == 0, result.stderr
        registry = tmp_path / "state" / "registry"
        assert (registry / ("ghcr.io_owner_repo_sha-" + REVISION)).exists()

    def test_manifest_unknown_is_absent(self, tmp_path):
        result = self._run_promote(tmp_path, "manifest unknown")
        assert result.returncode == 0, result.stderr

    def test_wrapped_credential_helper_failure_is_unobservable(self, tmp_path):
        _seed_ref(tmp_path, f"ghcr.io/owner/repo:sha-{REVISION}", OTHER_DIGEST)
        result = self._run_promote(
            tmp_path,
            'failed to solve: Error:credential helper "docker-credential-ghcr" could not be found',
        )
        assert result.returncode == 1
        assert "REF_UNOBSERVABLE" in result.stderr
        ref = tmp_path / "state" / "registry" / ("ghcr.io_owner_repo_sha-" + REVISION)
        assert ref.read_text() == OTHER_DIGEST

    def test_wrapped_endpoint_timeout_with_ref_is_unobservable(self, tmp_path):
        result = self._run_promote(
            tmp_path,
            f"timeout: registry endpoint not found for ghcr.io/owner/repo:sha-{REVISION} after 20s",
        )
        assert result.returncode == 1
        assert "REF_UNOBSERVABLE" in result.stderr

    def test_sibling_ref_containing_ours_is_unobservable(self, tmp_path):
        """Dłuższy tag zawierający nasz ref jako prefiks (repo:sha-<REV>X)
        nie może zostać zaklasyfikowany jako nieobecność NASZEGO refu."""
        result = self._run_promote(tmp_path, None, sibling=True)
        assert result.returncode == 1
        assert "REF_UNOBSERVABLE" in result.stderr

    def test_dot_wildcard_error_does_not_match_literal_ref(self, tmp_path):
        """Nieescaped kropka rejestru hosta nie może działać jako wildcard:
        'ghcrXio/...' nie jest naszym refem 'ghcr.io/...'."""
        result = self._run_promote(
            tmp_path,
            "not found",
            dot_wildcard=True,
        )
        assert result.returncode == 1
        assert "REF_UNOBSERVABLE" in result.stderr

    def test_bare_structured_token_without_ref_is_unobservable(self, tmp_path):
        """CodeRabbit: NAME_UNKNOWN od klienta z ograniczonymi uprawnieniami
        nie dowodzi nieistnienia refa — bez nazwanego pełnego odniesienia
        brak interpretacji jako absence, wpis nie powstaje."""
        result = _run_step(
            tmp_path,
            PROMOTE,
            _promote_env(SHIM_INSPECT_ERROR_TEXT="ERROR: NAME_UNKNOWN"),
        )
        assert result.returncode == 1
        assert "REF_UNOBSERVABLE" in result.stderr
        registry = tmp_path / "state" / "registry"
        assert (
            not list(registry.glob("ghcr.io_owner_repo_sha-" + REVISION))
            if registry.exists()
            else True
        )


class TestShaDispatchCannotReachProduction:
    """F4: a SHA-dispatched run validates and drives the qualified quarantine
    writer only. Production promotion, attestation and the GitHub Release
    require a v* release tag; the production job is gated on release_tag."""

    def test_publish_job_is_gated_on_release_tag(self):
        import yaml as _yaml

        doc = _yaml.safe_load(WORKFLOW.read_text())
        publish = doc["jobs"]["publish"]
        assert publish.get("if") == "needs.validate.outputs.release_tag != ''", (
            "publish job must be skipped when no release tag is present "
            "(SHA dispatch must not promote, attest or release)"
        )

    def test_promote_and_attest_live_only_in_the_gated_job(self):
        import yaml as _yaml

        doc = _yaml.safe_load(WORKFLOW.read_text())
        for job_name, job in doc["jobs"].items():
            text = str(job.get("steps", []))
            if "Promote exact tested digest" in text or "attest@" in text:
                assert job_name == "publish", (
                    f"production promotion/attestation found in job {job_name}"
                )

    def test_readonly_verification_job_is_not_release_gated(self):
        """The quarantine read-only verification job still runs for a SHA
        dispatch (pre-publication R6 rehearsal needs it)."""
        import yaml as _yaml

        doc = _yaml.safe_load(WORKFLOW.read_text())
        verify = doc["jobs"]["verify-quarantine"]
        assert "release_tag" not in str(verify.get("if", "")), (
            "read-only verification must stay available for SHA dispatches"
        )


class TestSimplifiedSingleRepoPublication:
    """Operator-accepted retirement of the separate writer repository:
    single-repository quarantine stage using the short-lived job GITHUB_TOKEN,
    with no broad PAT, no cross-repo dispatch and SR-04 release-tag gating."""

    def test_no_cross_repo_writer_dispatch_or_broad_pat(self):
        import yaml as _yaml

        doc = _yaml.safe_load(WORKFLOW.read_text())
        text = WORKFLOW.read_text()
        assert "orchestrate" not in doc["jobs"]
        assert "MCP_WRITER_TOKEN" not in text
        assert "CANDIDATE_READ_TOKEN" not in text
        assert "MCP_QUARANTINE_TOKEN" not in text
        assert "actions/workflows/" not in text
        assert "dispatches" not in text

    def test_quarantine_uses_short_lived_github_token_with_packages_write(self):
        import yaml as _yaml

        doc = _yaml.safe_load(WORKFLOW.read_text())
        q = doc["jobs"]["quarantine"]
        assert q["permissions"]["packages"] == "write"
        assert q["permissions"]["contents"] == "read"
        steps = str(q["steps"])
        assert "secrets.GITHUB_TOKEN" in steps
        assert "skopeo copy" in steps and "oci-archive:" in steps
        assert "docker load" not in steps
        assert "REF_UNOBSERVABLE" in steps and "REF_CONFLICT" in steps

    def test_sha_dispatch_cannot_reach_production(self):
        import yaml as _yaml

        doc = _yaml.safe_load(WORKFLOW.read_text())
        assert doc["jobs"]["publish"]["if"] == "needs.validate.outputs.release_tag != ''"
        assert doc["jobs"]["verify-quarantine"]["permissions"] == {}

    def test_publish_job_never_executes_candidate_code(self):
        import yaml as _yaml

        doc = _yaml.safe_load(WORKFLOW.read_text())
        pub = str(doc["jobs"]["publish"]["steps"])
        assert "actions/checkout" not in pub
        assert "docker load" not in pub
        assert "docker run" not in pub
        assert "skopeo copy" in pub

    def test_quarantine_downloads_from_validated_ci_run(self):
        import yaml as _yaml

        doc = _yaml.safe_load(WORKFLOW.read_text())
        q = doc["jobs"]["quarantine"]
        dl = next(s for s in q["steps"] if "download-artifact" in str(s.get("uses")))
        assert dl["with"]["run-id"] == "${{ needs.validate.outputs.ci_run_id }}"
        assert dl["with"]["github-token"] == "${{ github.token }}"
        assert q["permissions"]["actions"] == "read"

    def test_archive_checksum_and_manifest_digest_are_distinct(self):
        import yaml as _yaml

        doc = _yaml.safe_load(WORKFLOW.read_text())
        run = next(
            s["run"] for s in doc["jobs"]["quarantine"]["steps"] if s.get("id") == "quarantine"
        )
        assert 'expected_manifest="$(skopeo inspect "$source_transport"' in run
        assert "CONTENT_DIGEST" in run
        assert "REF_CONFLICT" in run and "REF_UNOBSERVABLE" in run
        assert "docker load" not in run
        assert "--preserve-digests" in run
        assert "ARCHIVE_FORMAT_UNRECOGNIZED" in run

    def test_quarantine_reconciles_complete_observation_before_absence(self):
        import yaml as _yaml

        doc = _yaml.safe_load(WORKFLOW.read_text())
        run = next(
            s["run"] for s in doc["jobs"]["quarantine"]["steps"] if s.get("id") == "quarantine"
        )
        assert "is_absence_line()" in run
        assert "confirmed=0" in run and "break" in run
        assert "Reconcile the COMPLETE observation before authorizing absence" in run

    def test_quarantine_qualifies_single_image_identity_before_registry_io(self):
        import yaml as _yaml

        doc = _yaml.safe_load(WORKFLOW.read_text())
        run = next(
            s["run"] for s in doc["jobs"]["quarantine"]["steps"] if s.get("id") == "quarantine"
        )
        assert "ARCHIVE_IDENTITY_AMBIGUOUS" in run
        assert "index.json carries" in run and "manifest.json entries" in run
        assert run.index("ARCHIVE_IDENTITY_AMBIGUOUS") < run.index("skopeo copy")

    def test_quarantine_reads_registry_config_and_manifest_identity(self):
        import yaml as _yaml

        doc = _yaml.safe_load(WORKFLOW.read_text())
        run = next(
            s["run"] for s in doc["jobs"]["quarantine"]["steps"] if s.get("id") == "quarantine"
        )
        assert 'config_fingerprint "docker://${quarantine_ref}"' in run
        assert "registry_config=$current_config" in run
        assert "registry_config=$pushed_config" in run
        assert 'test "$pushed_config" = "$expected_config"' in run

    def test_quarantine_is_idempotent_only_on_matching_manifest_and_config(self):
        import yaml as _yaml

        doc = _yaml.safe_load(WORKFLOW.read_text())
        run = next(
            s["run"] for s in doc["jobs"]["quarantine"]["steps"] if s.get("id") == "quarantine"
        )
        assert "idempotent:" in run
        assert run.index('current_config="$(config_fingerprint') < run.index('echo "idempotent:')

    def test_simplified_credential_rejects_non_ghcr_registry(self):
        import yaml as _yaml

        doc = _yaml.safe_load(WORKFLOW.read_text())
        text = str(doc["jobs"]["quarantine"]["steps"])
        assert "QUARANTINE_REGISTRY_UNSUPPORTED" in text
        assert "'registry': 'ghcr.io'" in text
