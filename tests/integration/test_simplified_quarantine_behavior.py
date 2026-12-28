"""Behavioral discriminators for the simplified single-repository quarantine path.

Exercises the ACTUAL classifier and identity-preserving transfer logic extracted
from .github/workflows/publish.yml against controlled skopeo diagnostics and a
disposable loopback registry. Proves that forbidden/ambiguous outcomes never
reach `skopeo copy`, and that the tested manifest/config identity survives
transfer with --preserve-digests.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

WORKFLOW = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "publish.yml"
pytestmark = pytest.mark.integration


def _classifier_source() -> str:
    doc = yaml.safe_load(WORKFLOW.read_text())
    run = next(s["run"] for s in doc["jobs"]["quarantine"]["steps"] if s.get("id") == "quarantine")
    lines = run.splitlines()
    start = lines.index("remote_digest() {")
    end = lines.index("}", start)
    body = lines[start : end + 1]
    assert any("reading manifest" in line for line in body), "classifier body not found"
    return "\n".join(body)


def _classify(
    tmp_path: Path, stderr: str, ref: str, *, present_digest: str | None = None
) -> tuple[int, str]:
    """Run the ACTUAL remote_digest function with a stubbed skopeo."""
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
        "set -euo pipefail\n"
        'rep="${1%:*}"; tag="${1##*:}"\n'
        'repo_name="$rep"; tag_name="$tag"\n'
        + _classifier_source()
        + '\nset +e\nremote_digest "$1"; echo "RC=$?"\n'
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


REF = "ghcr.io/paulomac1000/local-home-devices-mcp-quarantine:sha-abc123"
REPO = "ghcr.io/paulomac1000/local-home-devices-mcp-quarantine"
TAG = "sha-abc123"


@pytest.mark.parametrize(
    "stderr",
    [
        f'time="..." level=fatal msg="Error parsing image name \\"docker://{REF}\\": '
        f'reading manifest {TAG} in {REPO}: manifest unknown"',
        f'Error retrieving manifest for image "docker://{REF}": manifest unknown',
        f"ERROR: {REF}: not found",
        f"ERROR: {REF}: no such manifest",
    ],
    ids=[
        "skopeo-manifest-unknown",
        "skopeo-retrieving-manifest",
        "docker-not-found",
        "no-such-manifest",
    ],
)
def test_confirmed_absence_only_for_exact_reference(tmp_path: Path, stderr: str) -> None:
    rc, out = _classify(tmp_path, stderr, REF)
    assert rc == 1 and out == "", (rc, out)


@pytest.mark.parametrize(
    "stderr",
    [
        'level=fatal msg="unauthorized: authentication required"',
        'error getting credentials - err: exec: "docker-credential-desktop": '
        "executable file not found in $PATH",
        'Get "https://ghcr.io/v2/": dial tcp: lookup ghcr.io: no such host',
        f"reading manifest {TAG} in ghcr.io/paulomac1000/other-repo: manifest unknown",
        f"reading manifest sha-abc1234 in {REPO}: manifest unknown",
        f"ERROR: {REF}-other: not found",
        f"reading manifest {TAG} in {REPO}: unauthorized",
    ],
    ids=[
        "auth",
        "credential-helper",
        "transport",
        "other-repo",
        "longer-tag",
        "wrong-ref",
        "contradictory",
    ],
)
def test_unobservable_never_authorizes_copy(tmp_path: Path, stderr: str) -> None:
    rc, out = _classify(tmp_path, stderr, REF)
    assert rc == 2, (rc, out)


def test_present_returns_manifest_digest(tmp_path: Path) -> None:
    rc, out = _classify(tmp_path, "", REF, present_digest="sha256:" + "a" * 64)
    assert rc == 0 and out == "sha256:" + "a" * 64


@pytest.mark.real_system
@pytest.mark.skipif(
    os.getenv("RUN_REAL_SYSTEM_TESTS") != "1"
    or shutil.which("skopeo") is None
    or shutil.which("docker") is None,
    reason="opt-in RUN_REAL_SYSTEM_TESTS=1 with docker and skopeo is required",
)
def test_identity_preserving_transfer_on_disposable_registry(tmp_path: Path) -> None:
    """Build a tiny OCI archive, verify its manifest digest, transfer it with
    --preserve-digests to a disposable loopback registry and read the exact
    manifest digest back. Proves the tested identity survives transfer."""
    import time

    build = tmp_path / "img"
    build.mkdir()
    (build / "hello.txt").write_text("hello\n", encoding="utf-8")
    (build / "Dockerfile").write_text(
        'FROM scratch\nCOPY hello.txt /hello.txt\nLABEL behavior.test="1"\n',
        encoding="utf-8",
    )
    subprocess.run(
        ["docker", "build", "-q", "-t", "behavior-fixture:local", str(build)],
        capture_output=True,
        text=True,
        check=True,
    )
    raw = tmp_path / "image.tar"
    save = subprocess.run(
        ["docker", "save", "-o", str(raw), "behavior-fixture:local"],
        capture_output=True,
        text=True,
    )
    assert save.returncode == 0, save.stderr[-500:]
    import gzip

    archive = tmp_path / "image.tar.gz"
    archive.write_bytes(gzip.compress(raw.read_bytes(), mtime=0))
    # Convert the Docker-save archive into a real OCI layout for the transport.
    oci_dir = tmp_path / "oci"
    subprocess.run(
        ["skopeo", "copy", "docker-archive:" + str(archive), "oci:" + str(oci_dir)],
        capture_output=True,
        text=True,
        check=True,
    )
    oci_archive = tmp_path / "oci.tar"
    subprocess.run(
        ["tar", "-cf", str(oci_archive), "-C", str(oci_dir), "."],
        capture_output=True,
        text=True,
        check=True,
    )

    expected_manifest = subprocess.run(
        ["skopeo", "inspect", "oci-archive:" + str(oci_archive), "--format", "{{.Digest}}"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert re.fullmatch(r"sha256:[0-9a-f]{64}", expected_manifest), expected_manifest
    content_digest = "sha256:" + hashlib.sha256(oci_archive.read_bytes()).hexdigest()
    assert content_digest != expected_manifest, (
        "archive checksum and manifest digest are distinct identities"
    )

    name = "skopeo-behavior-test"
    subprocess.run(["docker", "rm", "-f", name], capture_output=True)
    port = 15998
    run = subprocess.run(
        ["docker", "run", "-d", "--name", name, "-p", f"127.0.0.1:{port}:5000", "registry:2"],
        capture_output=True,
        text=True,
    )
    assert run.returncode == 0, run.stderr
    try:
        for _ in range(30):
            probe = subprocess.run(
                [
                    "skopeo",
                    "inspect",
                    "--tls-verify=false",
                    f"docker://127.0.0.1:{port}/v2/",
                    "--raw",
                ],
                capture_output=True,
            )
            if probe.returncode == 0 or b"404" in probe.stderr:
                break
            time.sleep(0.5)
        dest = f"docker://127.0.0.1:{port}/synthetic-quarantine:sha-abc123"
        subprocess.run(
            [
                "skopeo",
                "copy",
                "--all",
                "--preserve-digests",
                "--dest-tls-verify=false",
                "oci-archive:" + str(oci_archive),
                dest,
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        pushed = subprocess.run(
            ["skopeo", "inspect", "--tls-verify=false", dest, "--format", "{{.Digest}}"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        assert pushed == expected_manifest, (pushed, expected_manifest)
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)
        subprocess.run(["docker", "rmi", "behavior-fixture:local"], capture_output=True)
