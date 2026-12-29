"""Behavioral qualification of the simplified single-repository quarantine path.

The harness executes the ACTUAL production scripts extracted verbatim from
.github/workflows/publish.yml (the archive-identity verification step and the
classify/transfer step), parameterized only by environment so a disposable
loopback registry can replace ghcr.io. Nothing here is a parallel
implementation of the admission or transfer logic.

Two layers:

* default suite (no Docker daemon): the real production admission path runs
  with a stub ``skopeo`` on PATH. It proves that conflicting, auth/transport
  and ambiguous diagnostics never invoke ``skopeo copy`` and never emit
  ``registry_digest``, while confirmed absence does transfer exactly once and
  present matching identity is an idempotent no-op. Format selection for both
  supported archive formats and the post-transfer readback failures are
  exercised through the same production script.
* opt-in ``real_system`` suite (``RUN_REAL_SYSTEM_TESTS=1``): representative
  OCI and Docker archives, plus the retained exact CI artifact when provisioned,
  are transferred by the production step into a disposable loopback registry
  using the previously qualified rehearsal isolation (unique owned container
  name, runtime-allocated loopback port, temporary HOME with an owned drop-in,
  unconditional owned cleanup). Source manifest/config identity, --preserve
  digests behavior, exact registry readback and idempotency are verified.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import tarfile
import time
import urllib.request
import uuid
from dataclasses import dataclass
from pathlib import Path

import pytest
import yaml

WORKFLOW = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "publish.yml"
pytestmark = pytest.mark.integration

REVISION = "abc1234567890abcdef1234567890abcdef12345"
QUARANTINE_REGISTRY = "ghcr.io"
QUARANTINE_REPOSITORY = "paulomac1000/local-home-devices-mcp-quarantine"
REF = f"{QUARANTINE_REGISTRY}/{QUARANTINE_REPOSITORY}:sha-{REVISION}"
REPO = f"{QUARANTINE_REGISTRY}/{QUARANTINE_REPOSITORY}"
TAG = f"sha-{REVISION}"

EXPRESSION_MAP = {
    "needs.validate.outputs.revision": "${REVISION}",
    "needs.validate.outputs.content_digest": "${CONTENT_DIGEST}",
    "needs.validate.outputs.ci_run_id": "${RUN_ID}",
    "needs.validate.outputs.artifact_id": "${ARTIFACT_ID}",
    "vars.MCP_QUARANTINE_REGISTRY": "${QUARANTINE_REGISTRY}",
    "vars.MCP_QUARANTINE_REPOSITORY": "${QUARANTINE_REPOSITORY}",
}


def _workflow() -> dict:
    return yaml.safe_load(WORKFLOW.read_text())


def _step_script(step_name: str) -> str:
    doc = _workflow()
    steps = doc["jobs"]["quarantine"]["steps"]
    step = next(s for s in steps if s.get("name") == step_name)
    return step["run"]


def _render(script: str) -> str:
    def replace(match: re.Match[str]) -> str:
        key = match.group(1).strip()
        assert key in EXPRESSION_MAP, f"unrendered workflow expression: {key}"
        return EXPRESSION_MAP[key]

    rendered = re.sub(r"\$\{\{\s*([^}]+?)\s*\}\}", replace, script)
    assert "${{" not in rendered, "unrendered workflow expression remains"
    return rendered


def _function_source() -> str:
    """Extract both ACTUAL classifier functions from the production step."""
    lines = _render(
        _step_script("Classify and transfer exact OCI archive into quarantine")
    ).splitlines()
    start = lines.index("is_absence_line() {")
    end = next(i for i, line in enumerate(lines[start:], start) if line.startswith("if current="))
    body = lines[start:end]
    assert any("reading manifest" in line for line in body), "classifier body not found"
    return "\n".join(body)


def _classify(
    tmp_path: Path, stderr: str, ref: str, *, present_digest: str | None = None
) -> tuple[int, str]:
    """Run the ACTUAL classifier functions with a stubbed skopeo."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    stub = bin_dir / "skopeo"
    stub.write_text(
        "#!/usr/bin/env bash\n"
        'if [ -n "${STUB_PRESENT:-}" ]; then printf \'%s\\n\' "$STUB_PRESENT"; exit 0; fi\n'
        "printf '%s\\n' \"$STUB_ERR\" >&2; exit 1\n",
        encoding="utf-8",
    )
    stub.chmod(0o755)
    script = (
        "set -euo pipefail\n" + _function_source() + '\nset +e\nremote_digest "$1"; echo "RC=$?"\n'
    )
    env = dict(os.environ)
    env["PATH"] = str(bin_dir) + os.pathsep + env["PATH"]
    env["STUB_ERR"] = stderr
    if present_digest:
        env["STUB_PRESENT"] = present_digest
    proc = subprocess.run(["bash", "-c", script, "_", ref], capture_output=True, text=True, env=env)
    m = re.search(r"RC=(\d+)", proc.stdout)
    assert m, proc.stdout + proc.stderr
    return int(m.group(1)), proc.stdout.replace("RC=" + m.group(1), "").strip()


# ---------------------------------------------------------------------------
# Default-suite tests: isolated classifier discriminator
# ---------------------------------------------------------------------------

ABSENCE_STDERR = [
    f'time="..." level=fatal msg="Error parsing image name \\"docker://{REF}\\": '
    f'reading manifest {TAG} in {REPO}: manifest unknown"',
    f'Error retrieving manifest for image "docker://{REF}": manifest unknown',
    f"ERROR: {REF}: not found",
    f"ERROR: {REF}: no such manifest",
    f'time="..." level=fatal msg="Error parsing image name \\"docker://{REF}\\": '
    f'reading manifest {TAG} in {REPO}: manifest unknown: manifest unknown"',
    f'Error retrieving manifest for image "docker://{REF}": manifest unknown: manifest unknown',
    f"ERROR: {REF}: not found: not found",
]
ABSENCE_IDS = [
    "skopeo-manifest-unknown",
    "skopeo-retrieving-manifest",
    "docker-not-found",
    "no-such-manifest",
    "skopeo-duplicated-manifest-unknown",
    "retrieving-duplicated-manifest-unknown",
    "docker-duplicated-not-found",
]


@pytest.mark.parametrize("stderr", ABSENCE_STDERR, ids=ABSENCE_IDS)
def test_confirmed_absence_only_for_exact_reference(tmp_path: Path, stderr: str) -> None:
    rc, out = _classify(tmp_path, stderr, REF)
    assert rc == 1 and out == "", (rc, out)


UNOBSERVABLE_STDERR = [
    'level=fatal msg="unauthorized: authentication required"',
    'error getting credentials - err: exec: "docker-credential-desktop": '
    "executable file not found in $PATH",
    'Get "https://ghcr.io/v2/": dial tcp: lookup ghcr.io: no such host',
    f"reading manifest {TAG} in ghcr.io/paulomac1000/other-repo: manifest unknown",
    f"reading manifest sha-abc1234 in {REPO}: manifest unknown",
    f"ERROR: {REF}-other: not found",
    f"reading manifest {TAG} in {REPO}: unauthorized",
    f"ERROR: {REF}: error getting credentials: executable file not found in $PATH",
    f"ERROR: {REF}: unauthorized: authentication required\nERROR: ghcr.io/other/repo: not found",
    f"reading manifest {TAG} in {REPO}: unauthorized\n"
    f"reading manifest {TAG} in ghcr.io/other/repo: manifest unknown",
    # Contradictory multiline: one authoritative absence line plus a further
    # line that contradicts it. The complete observation must be reconciled.
    f"reading manifest {TAG} in {REPO}: manifest unknown\n"
    f"reading manifest {TAG} in {REPO}: unauthorized",
    f"ERROR: {REF}: not found\nERROR: {REF}: unauthorized: authentication required",
    f"reading manifest {TAG} in {REPO}: manifest unknown\n"
    'level=warning msg="retrying credential lookup for ghcr.io"',
    f"reading manifest {TAG} in {REPO}: manifest unknown\n"
    'time="..." level=fatal msg="Error parsing image name : '
    'dial tcp: lookup ghcr.io: no such host"',
]
UNOBSERVABLE_IDS = [
    "auth",
    "credential-helper",
    "transport",
    "other-repo",
    "longer-tag",
    "wrong-ref",
    "contradictory",
    "helper-against-ref",
    "mixed-unauth-other-absent",
    "mixed-unauth-other-repo",
    "contradictory-multiline-same-ref-unauthorized",
    "contradictory-multiline-error-unauthorized",
    "extra-warning-line",
    "extra-transport-line",
]


@pytest.mark.parametrize("stderr", UNOBSERVABLE_STDERR, ids=UNOBSERVABLE_IDS)
def test_unobservable_never_authorizes_copy(tmp_path: Path, stderr: str) -> None:
    rc, out = _classify(tmp_path, stderr, REF)
    assert rc == 2, (rc, out)


def test_present_returns_manifest_digest(tmp_path: Path) -> None:
    rc, out = _classify(tmp_path, "", REF, present_digest="sha256:" + "a" * 64)
    assert rc == 0 and out == "sha256:" + "a" * 64


# ---------------------------------------------------------------------------
# Production admission-path harness with a stub skopeo
# ---------------------------------------------------------------------------

STUB_MANIFEST = "sha256:" + "a" * 64
STUB_OTHER_MANIFEST = "sha256:" + "b" * 64
STUB_CONFIG_RAW = (
    '{"architecture":"amd64","config":{"Env":["PATH=/usr/bin"]},'
    '"rootfs":{"type":"layers","diff_ids":[]}}'
)
STUB_OTHER_CONFIG_RAW = (
    '{"architecture":"amd64","config":{"Env":["PATH=/bin"]},'
    '"rootfs":{"type":"layers","diff_ids":[]}}'
)


def _config_fingerprint(raw: str) -> str:
    return "sha256:" + hashlib.sha256((raw + "\n").encode()).hexdigest()


STUB_SKOPEO = r"""#!/usr/bin/env python3
import json, os, sys
from pathlib import Path

args = sys.argv[1:]
with open(os.environ["STUB_LOG"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps(args) + "\n")

def env(name, default=""):
    return os.environ.get(name, default)

if args and args[0] == "copy":
    Path(os.environ["STUB_COPY_STATE"]).write_text("copied", encoding="utf-8")
    sys.exit(0)

if not args or args[0] != "inspect":
    sys.stderr.write(f"stub skopeo: unsupported invocation {args!r}\n")
    sys.exit(99)

target = args[1]
is_config = "--config" in args
is_remote = target.startswith("docker://")
copied = Path(os.environ["STUB_COPY_STATE"]).exists()
source_config = env("STUB_SOURCE_CONFIG")
other_config = env("STUB_OTHER_CONFIG")

if not is_remote:
    if is_config:
        sys.stdout.write(source_config + "\n")
        sys.exit(0)
    if "--format" in args:
        sys.stdout.write(env("STUB_MANIFEST") + "\n")
        sys.exit(0)
    sys.exit(99)

if is_config:
    if copied:
        sys.stdout.write(env("STUB_POST_CONFIG", source_config) + "\n")
        sys.exit(0)
    mode = env("STUB_REMOTE_MODE")
    if mode == "present_same":
        sys.stdout.write(source_config + "\n")
        sys.exit(0)
    if mode == "present_diff_config":
        sys.stdout.write(other_config + "\n")
        sys.exit(0)
    sys.exit(99)

# digest readback
if copied:
    sys.stdout.write(env("STUB_POST_MANIFEST", env("STUB_MANIFEST")) + "\n")
    sys.exit(0)
mode = env("STUB_REMOTE_MODE")
if mode == "absent":
    sys.stderr.write(env("STUB_ERR") + "\n")
    sys.exit(1)
if mode == "present_same":
    sys.stdout.write(env("STUB_MANIFEST") + "\n")
    sys.exit(0)
if mode == "present_diff_manifest":
    sys.stdout.write(env("STUB_OTHER_MANIFEST") + "\n")
    sys.exit(0)
if mode == "present_diff_config":
    sys.stdout.write(env("STUB_MANIFEST") + "\n")
    sys.exit(0)
sys.stderr.write(f"stub skopeo: unknown mode {mode!r}\n")
sys.exit(99)
"""


@dataclass
class StepOutcome:
    returncode: int
    stdout: str
    stderr: str
    outputs: dict[str, str]
    invocations: list[list[str]]


def _make_archive(tmp_path: Path, name: str, members: dict[str, bytes]) -> tuple[Path, str]:
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as tf:
        for member_name, payload in members.items():
            info = tarfile.TarInfo(member_name)
            info.size = len(payload)
            tf.addfile(info, io.BytesIO(payload))
    archive = tmp_path / f"{name}.tar.gz"
    archive.write_bytes(gzip.compress(raw.getvalue(), mtime=0))
    return archive, "sha256:" + hashlib.sha256(archive.read_bytes()).hexdigest()


def _stub_archive(tmp_path: Path, kind: str) -> tuple[Path, str]:
    if kind == "oci-archive":
        index = json.dumps(
            {
                "schemaVersion": 2,
                "mediaType": "application/vnd.oci.image.index.v1+json",
                "manifests": [
                    {
                        "mediaType": "application/vnd.oci.image.manifest.v1+json",
                        "digest": STUB_MANIFEST,
                        "size": 123,
                    }
                ],
            }
        ).encode()
        return _make_archive(
            tmp_path,
            "oci",
            {
                "oci-layout": b'{"imageLayoutVersion":"1.0.0"}',
                "index.json": index,
                "blobs/sha256/" + "c" * 64: b"{}",
            },
        )
    if kind == "docker-archive":
        manifest = json.dumps(
            [{"Config": "config.json", "RepoTags": [], "Layers": ["layer.tar"]}]
        ).encode()
        return _make_archive(
            tmp_path,
            "docker",
            {"manifest.json": manifest, "repositories": b"{}"},
        )
    return _make_archive(tmp_path, "unknown", {"random.txt": b"nope"})


def _run_production_steps(
    tmp_path: Path,
    archive: Path,
    content_digest: str,
    *,
    revision: str = REVISION,
    extra_env: dict[str, str] | None = None,
    path_prepend: Path | None = None,
    run_identity_step: bool = True,
) -> StepOutcome:
    """Execute the ACTUAL verify + quarantine steps from publish.yml."""
    runner_temp = tmp_path / "runner"
    candidate = runner_temp / "candidate"
    candidate.mkdir(parents=True, exist_ok=True)
    shutil.copy2(archive, candidate / "image.tar.gz")
    (candidate / "image-metadata.txt").write_text(f"revision={REVISION}\n", encoding="utf-8")
    gh_output = tmp_path / "github_output.txt"
    gh_output.write_text("", encoding="utf-8")

    env = dict(os.environ)
    env.update(
        {
            "RUNNER_TEMP": str(runner_temp),
            "REVISION": revision,
            "CONTENT_DIGEST": content_digest,
            "RUN_ID": "9001",
            "ARTIFACT_ID": "42",
            "GITHUB_RUN_ID": "9001",
            "GITHUB_OUTPUT": str(gh_output),
            "QUARANTINE_REGISTRY": QUARANTINE_REGISTRY,
            "QUARANTINE_REPOSITORY": QUARANTINE_REPOSITORY,
        }
    )
    if path_prepend is not None:
        env["PATH"] = str(path_prepend) + os.pathsep + env["PATH"]
    if extra_env:
        env.update(extra_env)

    if run_identity_step:
        identity = _render(_step_script("Verify exact tested archive and source identity"))
        ident = subprocess.run(["bash", "-c", identity], capture_output=True, text=True, env=env)
        if ident.returncode != 0:
            return StepOutcome(ident.returncode, ident.stdout, ident.stderr, {}, [])

    script = _render(_step_script("Classify and transfer exact OCI archive into quarantine"))
    proc = subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=env)
    outputs: dict[str, str] = {}
    for line in gh_output.read_text().splitlines():
        key, _, value = line.partition("=")
        outputs[key] = value
    log = tmp_path / "stub_invocations.jsonl"
    invocations: list[list[str]] = []
    if log.exists():
        invocations = [json.loads(line) for line in log.read_text().splitlines() if line]
    return StepOutcome(proc.returncode, proc.stdout, proc.stderr, outputs, invocations)


def _prepare_stub(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    bin_dir = tmp_path / "stub-bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    stub = bin_dir / "skopeo"
    stub.write_text(STUB_SKOPEO, encoding="utf-8")
    stub.chmod(0o755)
    env = {
        "STUB_LOG": str(tmp_path / "stub_invocations.jsonl"),
        "STUB_COPY_STATE": str(tmp_path / "stub_copied.marker"),
        "STUB_MANIFEST": STUB_MANIFEST,
        "STUB_OTHER_MANIFEST": STUB_OTHER_MANIFEST,
        "STUB_SOURCE_CONFIG": STUB_CONFIG_RAW,
        "STUB_OTHER_CONFIG": STUB_OTHER_CONFIG_RAW,
    }
    return bin_dir, env


def _copies(invocations: list[list[str]]) -> list[list[str]]:
    return [args for args in invocations if args and args[0] == "copy"]


@pytest.mark.parametrize(
    ("kind", "expected_transport"),
    [("oci-archive", "oci-archive:"), ("docker-archive", "docker-archive:")],
)
@pytest.mark.parametrize("stderr", ABSENCE_STDERR, ids=ABSENCE_IDS)
def test_production_path_confirmed_absence_transfers_once(
    tmp_path: Path, kind: str, expected_transport: str, stderr: str
) -> None:
    archive, digest = _stub_archive(tmp_path, kind)
    bin_dir, env = _prepare_stub(tmp_path)
    env.update({"STUB_REMOTE_MODE": "absent", "STUB_ERR": stderr})
    outcome = _run_production_steps(tmp_path, archive, digest, extra_env=env, path_prepend=bin_dir)
    assert outcome.returncode == 0, outcome.stdout + outcome.stderr
    copies = _copies(outcome.invocations)
    assert len(copies) == 1, outcome.invocations
    copy_args = copies[0]
    assert "--preserve-digests" in copy_args and "--all" in copy_args
    assert any(arg.startswith(expected_transport) for arg in copy_args), copy_args
    assert outcome.outputs["registry_digest"] == STUB_MANIFEST
    assert outcome.outputs["registry_config"] == _config_fingerprint(STUB_CONFIG_RAW)


@pytest.mark.parametrize("stderr", UNOBSERVABLE_STDERR, ids=UNOBSERVABLE_IDS)
def test_production_path_unobservable_never_mutates_registry(tmp_path: Path, stderr: str) -> None:
    archive, digest = _stub_archive(tmp_path, "oci-archive")
    bin_dir, env = _prepare_stub(tmp_path)
    env.update({"STUB_REMOTE_MODE": "absent", "STUB_ERR": stderr})
    outcome = _run_production_steps(tmp_path, archive, digest, extra_env=env, path_prepend=bin_dir)
    assert outcome.returncode != 0
    assert _copies(outcome.invocations) == [], outcome.invocations
    assert "REF_UNOBSERVABLE" in outcome.stderr
    assert "registry_digest" not in outcome.outputs
    assert not (tmp_path / "stub_copied.marker").exists()


def test_production_path_conflicting_manifest_never_mutates(tmp_path: Path) -> None:
    archive, digest = _stub_archive(tmp_path, "oci-archive")
    bin_dir, env = _prepare_stub(tmp_path)
    env["STUB_REMOTE_MODE"] = "present_diff_manifest"
    outcome = _run_production_steps(tmp_path, archive, digest, extra_env=env, path_prepend=bin_dir)
    assert outcome.returncode != 0
    assert _copies(outcome.invocations) == []
    assert "REF_CONFLICT" in outcome.stderr
    assert "registry_digest" not in outcome.outputs


def test_production_path_conflicting_config_never_mutates(tmp_path: Path) -> None:
    archive, digest = _stub_archive(tmp_path, "oci-archive")
    bin_dir, env = _prepare_stub(tmp_path)
    env["STUB_REMOTE_MODE"] = "present_diff_config"
    outcome = _run_production_steps(tmp_path, archive, digest, extra_env=env, path_prepend=bin_dir)
    assert outcome.returncode != 0
    assert _copies(outcome.invocations) == []
    assert "REF_CONFLICT" in outcome.stderr
    assert "config" in outcome.stderr


def test_production_path_idempotent_identity_is_noop(tmp_path: Path) -> None:
    archive, digest = _stub_archive(tmp_path, "oci-archive")
    bin_dir, env = _prepare_stub(tmp_path)
    env["STUB_REMOTE_MODE"] = "present_same"
    outcome = _run_production_steps(tmp_path, archive, digest, extra_env=env, path_prepend=bin_dir)
    assert outcome.returncode == 0, outcome.stdout + outcome.stderr
    assert _copies(outcome.invocations) == []
    assert "idempotent:" in outcome.stdout
    assert outcome.outputs["registry_digest"] == STUB_MANIFEST
    assert outcome.outputs["registry_config"] == _config_fingerprint(STUB_CONFIG_RAW)


def test_production_path_post_copy_manifest_mismatch_fails(tmp_path: Path) -> None:
    archive, digest = _stub_archive(tmp_path, "oci-archive")
    bin_dir, env = _prepare_stub(tmp_path)
    env.update(
        {
            "STUB_REMOTE_MODE": "absent",
            "STUB_ERR": ABSENCE_STDERR[0],
            "STUB_POST_MANIFEST": STUB_OTHER_MANIFEST,
        }
    )
    outcome = _run_production_steps(tmp_path, archive, digest, extra_env=env, path_prepend=bin_dir)
    assert outcome.returncode != 0
    assert "REF_CONFLICT" in outcome.stderr
    assert "registry_digest" not in outcome.outputs


def test_production_path_post_copy_config_mismatch_fails(tmp_path: Path) -> None:
    archive, digest = _stub_archive(tmp_path, "oci-archive")
    bin_dir, env = _prepare_stub(tmp_path)
    env.update(
        {
            "STUB_REMOTE_MODE": "absent",
            "STUB_ERR": ABSENCE_STDERR[0],
            "STUB_POST_CONFIG": STUB_OTHER_CONFIG_RAW,
        }
    )
    outcome = _run_production_steps(tmp_path, archive, digest, extra_env=env, path_prepend=bin_dir)
    assert outcome.returncode != 0
    assert "REF_CONFLICT" in outcome.stderr
    assert "config" in outcome.stderr


def test_production_path_rejects_unrecognized_archive_before_registry_io(
    tmp_path: Path,
) -> None:
    archive, digest = _stub_archive(tmp_path, "unknown")
    bin_dir, env = _prepare_stub(tmp_path)
    env["STUB_REMOTE_MODE"] = "absent"
    outcome = _run_production_steps(tmp_path, archive, digest, extra_env=env, path_prepend=bin_dir)
    assert outcome.returncode != 0
    assert "ARCHIVE_FORMAT_UNRECOGNIZED" in outcome.stderr
    assert _copies(outcome.invocations) == []


@pytest.mark.parametrize(
    ("second_manifest", "nested_index"),
    [(True, False), (False, True)],
    ids=["two-manifests", "nested-index"],
)
def test_production_path_rejects_ambiguous_oci_index_before_registry_io(
    tmp_path: Path, second_manifest: bool, nested_index: bool
) -> None:
    oci_dir = tmp_path / "amb"
    _write_minimal_image(oci_dir, second_manifest=second_manifest, nested_index=nested_index)
    raw = tmp_path / "amb.tar"
    with tarfile.open(raw, "w") as tf:
        tf.add(oci_dir / "blobs", arcname="blobs")
        tf.add(oci_dir / "index.json", arcname="index.json")
        tf.add(oci_dir / "oci-layout", arcname="oci-layout")
    archive = tmp_path / "amb.tar.gz"
    archive.write_bytes(gzip.compress(raw.read_bytes(), mtime=0))
    digest = "sha256:" + hashlib.sha256(archive.read_bytes()).hexdigest()
    bin_dir, env = _prepare_stub(tmp_path)
    env.update({"STUB_REMOTE_MODE": "absent", "STUB_ERR": ABSENCE_STDERR[0]})
    outcome = _run_production_steps(tmp_path, archive, digest, extra_env=env, path_prepend=bin_dir)
    assert outcome.returncode != 0
    assert "ARCHIVE_IDENTITY_AMBIGUOUS" in outcome.stderr
    assert _copies(outcome.invocations) == []


def test_production_path_rejects_content_digest_mismatch(tmp_path: Path) -> None:
    archive, _ = _stub_archive(tmp_path, "oci-archive")
    bin_dir, env = _prepare_stub(tmp_path)
    env["STUB_REMOTE_MODE"] = "absent"
    outcome = _run_production_steps(
        tmp_path,
        archive,
        "sha256:" + "0" * 64,
        extra_env=env,
        path_prepend=bin_dir,
    )
    assert outcome.returncode != 0
    assert _copies(outcome.invocations) == []


# ---------------------------------------------------------------------------
# Opt-in real_system suite: production transfer through a disposable registry
# ---------------------------------------------------------------------------


def _docker_available() -> bool:
    return shutil.which("docker") is not None and (
        subprocess.run(["docker", "info"], capture_output=True).returncode == 0
    )


REAL_SYSTEM_READY = (
    os.getenv("RUN_REAL_SYSTEM_TESTS") == "1"
    and shutil.which("skopeo") is not None
    and _docker_available()
)


@dataclass
class DisposableRegistry:
    container: str
    port: int
    home: Path
    dropin: Path
    suffix: str

    @property
    def registry(self) -> str:
        return f"127.0.0.1:{self.port}"

    def cleanup(self) -> None:
        """Unconditional cleanup of ONLY this session's owned resources."""
        subprocess.run(["docker", "rm", "-f", self.container], capture_output=True)
        if self.dropin.exists():
            self.dropin.unlink()


class _OwnedRegistry:
    """Temporary-HOME loopback registry with unique owned name/port/drop-in.

    Mirrors the previously qualified rehearsal isolation: a runtime-allocated
    loopback port, a session-unique container name, an owned drop-in inside a
    TEMPORARY HOME (never the operator's registry configuration), and an
    unconditional cleanup that removes only the session's own resources.
    """

    def __init__(self, tmp_path: Path) -> None:
        self.suffix = uuid.uuid4().hex[:12]
        self.home = tmp_path / f"home-{self.suffix}"
        self.conf_dir = self.home / ".config" / "containers" / "registries.conf.d"
        self.conf_dir.mkdir(parents=True)
        self.container = f"lhd-quarantine-rehearsal-{self.suffix}"
        self.dropin = self.conf_dir / f"zz-rehearsal-{self.suffix}.conf"
        self._state: DisposableRegistry | None = None

    def __enter__(self) -> DisposableRegistry:
        run = subprocess.run(
            [
                "docker",
                "run",
                "-d",
                "--name",
                self.container,
                "-p",
                "127.0.0.1::5000",
                "registry:2",
            ],
            capture_output=True,
            text=True,
            timeout=300,
        )
        assert run.returncode == 0, run.stderr[:400]
        try:
            listing = subprocess.run(
                ["docker", "port", self.container, "5000"],
                capture_output=True,
                text=True,
            ).stdout
            ports = [
                int(line.rpartition(":")[2])
                for line in listing.splitlines()
                if line.rpartition(":")[0].strip() in ("127.0.0.1", "localhost")
            ]
            assert ports, f"no loopback binding: {listing!r}"
            port = ports[0]
            self.dropin.write_text(
                f'[[registry]]\nlocation = "127.0.0.1:{port}"\ninsecure = true\n',
                encoding="utf-8",
            )
            deadline = time.monotonic() + 30
            last_error = ""
            while time.monotonic() < deadline:
                try:
                    with urllib.request.urlopen(
                        f"http://127.0.0.1:{port}/v2/", timeout=2
                    ) as response:
                        if response.status == 200:
                            break
                except Exception as exc:  # pragma: no cover - readiness loop
                    last_error = repr(exc)
                time.sleep(0.25)
            else:
                raise AssertionError(f"registry not ready on {port}: {last_error}")
            self._state = DisposableRegistry(
                self.container, port, self.home, self.dropin, self.suffix
            )
            return self._state
        except BaseException:
            self._cleanup()
            raise

    def _cleanup(self) -> None:
        subprocess.run(["docker", "rm", "-f", self.container], capture_output=True)
        if self.dropin.exists():
            self.dropin.unlink()

    def __exit__(self, *exc: object) -> None:
        self._cleanup()


def _write_minimal_image(
    directory: Path, *, second_manifest: bool = False, nested_index: bool = False
) -> tuple[str, str]:
    """Write a minimal valid single-image OCI layout (no Docker daemon)."""
    blobs = directory / "blobs" / "sha256"
    blobs.mkdir(parents=True)
    layer = io.BytesIO()
    with tarfile.open(fileobj=layer, mode="w") as tf:
        payload = b"hello\n"
        info = tarfile.TarInfo("hello.txt")
        info.size = len(payload)
        tf.addfile(info, io.BytesIO(payload))
    layer_bytes = layer.getvalue()
    layer_gz = gzip.compress(layer_bytes, mtime=0)
    layer_sha = hashlib.sha256(layer_gz).hexdigest()
    config = json.dumps(
        {
            "architecture": "amd64",
            "os": "linux",
            "config": {"Env": ["PATH=/usr/bin"]},
            "rootfs": {
                "type": "layers",
                "diff_ids": ["sha256:" + hashlib.sha256(layer_bytes).hexdigest()],
            },
            "history": [],
        },
        separators=(",", ":"),
    ).encode()
    config_sha = hashlib.sha256(config).hexdigest()
    manifest = json.dumps(
        {
            "schemaVersion": 2,
            "mediaType": "application/vnd.oci.image.manifest.v1+json",
            "config": {
                "mediaType": "application/vnd.oci.image.config.v1+json",
                "digest": "sha256:" + config_sha,
                "size": len(config),
            },
            "layers": [
                {
                    "mediaType": "application/vnd.oci.image.layer.v1.tar+gzip",
                    "digest": "sha256:" + layer_sha,
                    "size": len(layer_gz),
                }
            ],
        },
        separators=(",", ":"),
    ).encode()
    manifest_sha = hashlib.sha256(manifest).hexdigest()
    descriptors = [
        {
            "mediaType": "application/vnd.oci.image.manifest.v1+json",
            "digest": "sha256:" + manifest_sha,
            "size": len(manifest),
        }
    ]
    if second_manifest:
        descriptors.append(descriptors[0])
    if nested_index:
        descriptors = [
            {
                "mediaType": "application/vnd.oci.image.index.v1+json",
                "digest": "sha256:" + "d" * 64,
                "size": 1,
            }
        ]
    index = json.dumps(
        {
            "schemaVersion": 2,
            "mediaType": "application/vnd.oci.image.index.v1+json",
            "manifests": descriptors,
        },
        separators=(",", ":"),
    ).encode()
    (blobs / config_sha).write_bytes(config)
    (blobs / layer_sha).write_bytes(layer_gz)
    (blobs / manifest_sha).write_bytes(manifest)
    (directory / "index.json").write_bytes(index)
    (directory / "oci-layout").write_text('{"imageLayoutVersion":"1.0.0"}', encoding="utf-8")
    return manifest_sha, config_sha


def _real_archive_fixture(tmp_path: Path, fmt: str, suffix: str) -> tuple[Path, str]:
    """Create a representative single-image archive of the requested format.

    The fixture production is independent of the qualification: the production
    step under test receives the archive as-is and must itself detect the
    format, select the transport, transfer, and verify identity.
    """
    oci_dir = tmp_path / f"oci-{suffix}"
    _write_minimal_image(oci_dir)
    if fmt == "oci-archive":
        raw = tmp_path / f"oci-{suffix}.tar"
        with tarfile.open(raw, "w") as tf:
            tf.add(oci_dir / "blobs", arcname="blobs")
            tf.add(oci_dir / "index.json", arcname="index.json")
            tf.add(oci_dir / "oci-layout", arcname="oci-layout")
    elif fmt == "docker-archive":
        raw = tmp_path / f"docker-{suffix}.tar"
        subprocess.run(
            ["skopeo", "copy", f"oci:{oci_dir}", f"docker-archive:{raw}"],
            capture_output=True,
            text=True,
            check=True,
        )
    else:
        raise AssertionError(fmt)
    archive = tmp_path / f"image-{suffix}.tar.gz"
    archive.write_bytes(gzip.compress(raw.read_bytes(), mtime=0))
    return archive, "sha256:" + hashlib.sha256(archive.read_bytes()).hexdigest()


def _skopeo_wrapper(tmp_path: Path) -> Path:
    real = shutil.which("skopeo")
    assert real, "skopeo must be installed for the real_system suite"
    bin_dir = tmp_path / "wrap-bin"
    bin_dir.mkdir()
    wrapper = bin_dir / "skopeo"
    wrapper.write_text(
        "#!/usr/bin/env bash\n"
        f'printf \'%s\\n\' "$*" >> "{tmp_path / "skopeo_invocations.log"}"\n'
        f'exec "{real}" "$@"\n',
        encoding="utf-8",
    )
    wrapper.chmod(0o755)
    return bin_dir


def _copy_count(tmp_path: Path) -> int:
    log = tmp_path / "skopeo_invocations.log"
    if not log.exists():
        return 0
    return sum(1 for line in log.read_text().splitlines() if line.startswith("copy "))


def _qualify_archive_transfer(
    tmp_path: Path,
    archive: Path,
    content_digest: str,
    fmt: str,
    revision: str = REVISION,
) -> DisposableRegistry:
    """Run the ACTUAL production step twice against a disposable registry.

    First run must transfer with the production-selected source transport and
    record source manifest/config identity; the second run must observe the
    exact same identity and be an idempotent no-op (no second copy).
    """
    with _OwnedRegistry(tmp_path) as registry:
        wrapper_dir = _skopeo_wrapper(tmp_path)
        env_home = {
            "HOME": str(registry.home),
            "QUARANTINE_REGISTRY": registry.registry,
            "QUARANTINE_REPOSITORY": "synthetic-quarantine",
        }
        destination_ref = f"{registry.registry}/synthetic-quarantine:sha-{revision}"
        first = _run_production_steps(
            tmp_path,
            archive,
            content_digest,
            revision=revision,
            extra_env=env_home,
            path_prepend=wrapper_dir,
        )
        assert first.returncode == 0, first.stdout + first.stderr
        assert _copy_count(tmp_path) == 1
        source_manifest = subprocess.run(
            ["skopeo", "inspect", f"{fmt}:{archive}", "--format", "{{.Digest}}"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        source_raw = subprocess.run(
            ["skopeo", "inspect", f"{fmt}:{archive}", "--raw"],
            capture_output=True,
            text=True,
            check=True,
            env={**os.environ, "HOME": str(registry.home)},
        ).stdout
        source_config_digest = json.loads(source_raw)["config"]["digest"]
        assert first.outputs["registry_digest"] == source_manifest
        assert first.outputs["registry_config"] == _config_fingerprint_for_skopeo(
            fmt, archive, registry.home
        )
        # Exact registry readback: manifest digest, config digest (from the
        # registry's raw manifest) and the config content fingerprint.
        readback_manifest = subprocess.run(
            [
                "skopeo",
                "inspect",
                "--format",
                "{{.Digest}}",
                f"docker://{destination_ref}",
            ],
            capture_output=True,
            text=True,
            check=True,
            env={**os.environ, "HOME": str(registry.home)},
        ).stdout.strip()
        assert readback_manifest == source_manifest
        readback_raw = subprocess.run(
            ["skopeo", "inspect", "--raw", f"docker://{destination_ref}"],
            capture_output=True,
            text=True,
            check=True,
            env={**os.environ, "HOME": str(registry.home)},
        ).stdout
        assert json.loads(readback_raw)["config"]["digest"] == source_config_digest
        readback_config = subprocess.run(
            ["skopeo", "inspect", "--config", f"docker://{destination_ref}"],
            capture_output=True,
            text=True,
            check=True,
            env={**os.environ, "HOME": str(registry.home)},
        ).stdout
        assert (
            "sha256:" + hashlib.sha256(readback_config.encode()).hexdigest()
            == first.outputs["registry_config"]
        )
        # The production-selected source transport matches the actual format.
        invocations = (tmp_path / "skopeo_invocations.log").read_text().splitlines()
        copy_line = next(line for line in invocations if line.startswith("copy "))
        assert f"{fmt}:" in copy_line and "--preserve-digests" in copy_line, copy_line
        assert "runner/candidate/image.tar.gz" in copy_line

        # Idempotency: second execution is a read-only no-op.
        second = _run_production_steps(
            tmp_path,
            archive,
            content_digest,
            revision=revision,
            extra_env=env_home,
            path_prepend=wrapper_dir,
        )
        assert second.returncode == 0, second.stdout + second.stderr
        assert _copy_count(tmp_path) == 1, "idempotent run must not copy again"
        assert "idempotent:" in second.stdout
        assert second.outputs["registry_digest"] == source_manifest
        assert second.outputs["registry_config"] == first.outputs["registry_config"]
        return registry


def _config_fingerprint_for_skopeo(fmt: str, archive: Path, home: Path) -> str:
    raw = subprocess.run(
        ["skopeo", "inspect", "--config", f"{fmt}:{archive}"],
        capture_output=True,
        text=True,
        check=True,
        env={**os.environ, "HOME": str(home)},
    ).stdout
    return "sha256:" + hashlib.sha256(raw.encode()).hexdigest()


@pytest.mark.real_system
@pytest.mark.skipif(
    not REAL_SYSTEM_READY,
    reason="opt-in RUN_REAL_SYSTEM_TESTS=1 with docker daemon and skopeo is required",
)
@pytest.mark.parametrize("fmt", ["oci-archive", "docker-archive"])
def test_production_path_transfer_qualifies_archive_format(tmp_path: Path, fmt: str) -> None:
    archive, digest = _real_archive_fixture(tmp_path, fmt, fmt.replace("-", ""))
    _qualify_archive_transfer(tmp_path, archive, digest, fmt)


@pytest.mark.real_system
@pytest.mark.skipif(
    not REAL_SYSTEM_READY,
    reason="opt-in RUN_REAL_SYSTEM_TESTS=1 with docker daemon and skopeo is required",
)
def test_production_path_transfer_qualifies_exact_ci_artifact(tmp_path: Path) -> None:
    """Qualify the retained exact CI artifact through the same production path.

    Set LHD_EXACT_CI_ARTIFACT to the extracted image.tar.gz path and
    LHD_EXACT_CI_ARTIFACT_SHA256 to its expected sha256 (hex) to enable.
    """
    artifact = os.getenv("LHD_EXACT_CI_ARTIFACT", "").strip()
    if not artifact:
        pytest.skip("LHD_EXACT_CI_ARTIFACT is not provisioned")
    archive_path = Path(artifact)
    assert archive_path.is_file(), archive_path
    expected = os.getenv("LHD_EXACT_CI_ARTIFACT_SHA256", "").strip().lower()
    observed = hashlib.sha256(archive_path.read_bytes()).hexdigest()
    if expected:
        assert observed == expected, (observed, expected)

    # Detect the retained archive's actual format with the same production rule.
    listing = subprocess.run(
        ["tar", "-tzf", str(archive_path)], capture_output=True, text=True, check=True
    ).stdout.splitlines()
    if any(line.startswith("blobs/sha256/") for line in listing):
        fmt = "oci-archive"
    elif "manifest.json" in listing:
        fmt = "docker-archive"
    else:
        pytest.fail("retained exact CI artifact has an unrecognized format")
    _qualify_archive_transfer(tmp_path, archive_path, f"sha256:{observed}", fmt)
