"""Privacy gate contract tests (synthetic canaries only).

Every canary is synthetic; no real credential, device name or address is
used. Assertions check only rule names — matched values are never echoed.
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
GATE = REPO / "scripts" / "privacy_gate.py"


def _load_gate():
    spec = importlib.util.spec_from_file_location("privacy_gate", GATE)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader
    spec.loader.exec_module(module)
    return module


gate = _load_gate()


def _run_gate(
    tmp_path: Path, content: str, *, name: str = "evidence.txt", extra: list[str] | None = None
):
    target = tmp_path / name
    target.write_text(content, encoding="utf-8")
    command = [sys.executable, str(GATE), "--paths", str(target), *(extra or [])]
    return subprocess.run(command, capture_output=True, text=True)


@pytest.mark.parametrize(
    "content,rule",
    [
        ('{"password": "synthetic-hunter2-value"}', "credential-quoted"),
        ('{"token": "synthetic-unquoted-value"}'.replace('"', ""), "credential-unquoted"),
        ("api_key=syntheticunquotedvalue123", "credential-unquoted"),
        ("Authorization: Bearer synthetic.bearer.token.value", "bearer-authorization"),
        ("token: &quot;synthetic-xml-encoded-secret&quot;", "credential-quoted"),
        ("api_key: &#115;ynthetic-encoded-value", "credential-unquoted"),
        ("client connected from 192.168.44.77", "private-ipv4"),
        ("client connected from 10.44.0.9", "private-ipv4"),
        ("nic AA:BB:CC:DD:EE:FF", "mac-address"),
    ],
    ids=[
        "quoted",
        "unquoted-json",
        "unquoted-assignment",
        "bearer",
        "xml-quoted",
        "xml-encoded",
        "private-192",
        "private-10",
        "mac",
    ],
)
def test_red_cases_are_detected(tmp_path: Path, content: str, rule: str) -> None:
    result = _run_gate(tmp_path, content)
    assert result.returncode == 1, result.stdout
    assert rule in result.stdout
    # values are never printed
    assert "synthetic-hunter2-value" not in result.stdout
    assert "192.168.44.77" not in result.stdout


@pytest.mark.parametrize(
    "content",
    [
        "MCP_AUTH_READ_TOKEN: ${{ secrets.MCP_AUTH_READ_TOKEN }}",
        "loopback probe at 127.0.0.1:9102 succeeded",
        "token_count: 3",
        "tests.integration.test_real_tools::TestIntegrationMQTT",
        "mcp.architecture.boundaries",
    ],
    ids=["secrets-ref", "loopback", "token-count", "junit-identity", "rule-id"],
)
def test_green_cases_are_clean(tmp_path: Path, content: str) -> None:
    result = _run_gate(tmp_path, content)
    assert result.returncode == 0, result.stdout


def test_denylist_flags_local_identifiers(tmp_path: Path) -> None:
    denylist = tmp_path / "deny.txt"
    denylist.write_text("synthetic-lamp-9000\n", encoding="utf-8")
    result = _run_gate(
        tmp_path,
        "device: synthetic-lamp-9000",
        extra=["--denylist-file", str(denylist)],
    )
    assert result.returncode == 1
    assert "denylist-local-identifier" in result.stdout


def test_denylist_entry_absent_from_public_text_is_clean(tmp_path: Path) -> None:
    denylist = tmp_path / "deny.txt"
    denylist.write_text("synthetic-lamp-9000\n", encoding="utf-8")
    result = _run_gate(
        tmp_path,
        "device: dev_mock_light",
        extra=["--denylist-file", str(denylist)],
    )
    assert result.returncode == 0, result.stdout


def test_binary_file_requires_explicit_allowlist(tmp_path: Path) -> None:
    target = tmp_path / "blob.bin"
    target.write_bytes(b"\x00\x01\x02synthetic")
    refused = subprocess.run(
        [sys.executable, str(GATE), "--paths", str(target)],
        capture_output=True,
        text=True,
    )
    assert refused.returncode == 1
    assert "binary file requires explicit --allow-binary" in refused.stdout
    allowed = subprocess.run(
        [sys.executable, str(GATE), "--paths", str(target), "--allow-binary", str(target)],
        capture_output=True,
        text=True,
    )
    assert allowed.returncode == 0, allowed.stdout
    assert "provenance-allowlisted" in allowed.stdout


def test_root_scan_covers_nested_files(tmp_path: Path) -> None:
    nested = tmp_path / "evidence" / "executions"
    nested.mkdir(parents=True)
    (nested / "test.json").write_text('{"token": "synthetic-nested-secret"}', encoding="utf-8")
    result = subprocess.run(
        [sys.executable, str(GATE), "--roots", str(tmp_path / "evidence")],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1
    assert "credential-quoted" in result.stdout


def test_gate_is_a_single_implementation() -> None:
    """The CI workflows must invoke the shared script, not inline copies."""
    findings = gate.scan_text
    del findings  # ensure module loaded for the assertion below
    ci = (REPO / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert ci.count("scripts/privacy_gate.py") >= 4
    assert "PRIVACY GATE FAILED" not in ci


def test_staged_mode_excludes_source_and_test_canaries(tmp_path: Path) -> None:
    """Source/test trees hold synthetic canaries; staged mode must skip them
    while still flagging data files."""
    import subprocess

    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "evidence").mkdir()
    (repo / "tests" / "canary.py").write_text('token = "synthetic-canary-value"', encoding="utf-8")
    (repo / "evidence" / "report.json").write_text(
        '{"token": "synthetic-populated-value"}', encoding="utf-8"
    )
    for command in (
        ["git", "init", "-q"],
        ["git", "add", "-A"],
    ):
        subprocess.run(command, cwd=repo, check=True)
    result = subprocess.run(
        [sys.executable, str(GATE), "--staged"],
        cwd=repo,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1
    assert "evidence/report.json" in result.stdout
    assert "tests/canary.py" not in result.stdout


def test_repeated_allow_binary_flags_accumulate(tmp_path: Path) -> None:
    """Two --allow-binary flags must accumulate, not overwrite each other."""
    first = tmp_path / "a.bin"
    second = tmp_path / "b.bin"
    first.write_bytes(b"\x00binary-a")
    second.write_bytes(b"\x00binary-b")
    result = subprocess.run(
        [
            sys.executable,
            str(GATE),
            "--paths",
            str(first),
            str(second),
            "--allow-binary",
            str(first),
            "--allow-binary",
            str(second),
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout
    assert "2 binary files provenance-allowlisted" in result.stdout


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


def test_staged_mode_scans_indexed_blob_not_worktree(tmp_path: Path) -> None:
    """A clean worktree must not mask a sensitive staged blob."""
    repo = tmp_path / "repo"
    (repo / "evidence").mkdir(parents=True)
    target = repo / "evidence" / "report.json"
    target.write_text('{"token": "synthetic-staged-secret"}', encoding="utf-8")
    _git(repo, "init", "-q")
    _git(repo, "add", "-A")
    # worktree now edited to look clean; the staged blob still carries the value
    target.write_text('{"token": "redacted"}', encoding="utf-8")
    result = subprocess.run(
        [sys.executable, str(GATE), "--staged"],
        cwd=repo,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1, result.stdout
    assert "evidence/report.json" in result.stdout


def test_quoted_credential_with_whitespace_is_detected(tmp_path: Path) -> None:
    result = _run_gate(tmp_path, '{"password": "synthetic value with spaces"}')
    assert result.returncode == 1
    assert "credential-quoted" in result.stdout


def test_multibyte_character_at_chunk_boundary_is_text(tmp_path: Path) -> None:
    """A UTF-8 character split at the old 8192-byte boundary must not be
    classified as binary (and must still be scanned)."""
    target = tmp_path / "boundary.json"
    payload = b"a" * 8191 + "é".encode() + b' {"token": "synthetic-boundary-secret"}'
    target.write_bytes(payload)
    result = subprocess.run(
        [sys.executable, str(GATE), "--paths", str(target)],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1
    assert "credential-quoted" in result.stdout
    assert "binary file" not in result.stdout


def test_staged_mode_preserves_non_ascii_filenames(tmp_path: Path) -> None:
    """Git quotes non-ASCII names by default; -z mode must still scan them."""
    repo = tmp_path / "repo"
    (repo / "evidence").mkdir(parents=True)
    target = repo / "evidence" / "ünïcode-report.json"
    target.write_text('{"token": "synthetic-unicode-secret"}', encoding="utf-8")
    for command in (["git", "init", "-q"], ["git", "add", "-A"]):
        subprocess.run(command, cwd=repo, check=True)
    result = subprocess.run(
        [sys.executable, str(GATE), "--staged"],
        cwd=repo,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1, result.stdout
    assert "credential-quoted" in result.stdout


def test_staged_mode_preserves_raw_filename_bytes(tmp_path: Path) -> None:
    """A staged filename with invalid UTF-8 bytes must still be scanned."""
    repo = tmp_path / "repo"
    (repo / "evidence").mkdir(parents=True)
    raw_name = b"evidence/bad\xffname.json"
    target = repo / os.fsdecode(raw_name)
    target.write_text('{"token": "synthetic-raw-name-secret"}', encoding="utf-8")
    for command in (["git", "init", "-q"], ["git", "add", "-A"]):
        subprocess.run(command, cwd=repo, check=True)
    result = subprocess.run(
        [sys.executable, str(GATE), "--staged"],
        cwd=repo,
        capture_output=True,
        text=True,
        errors="replace",
    )
    assert result.returncode == 1, result.stdout
    assert "credential-quoted" in result.stdout


def test_modes_cannot_be_mixed(tmp_path: Path) -> None:
    """Mixing --staged with --paths/--roots must fail closed instead of
    silently scanning worktree content for indexed files."""
    repo = tmp_path / "repo"
    (repo / "evidence").mkdir(parents=True)
    target = repo / "evidence" / "report.json"
    target.write_text('{"token": "synthetic-staged-secret"}', encoding="utf-8")
    for command in (["git", "init", "-q"], ["git", "add", "-A"]):
        subprocess.run(command, cwd=repo, check=True)
    target.write_text('{"token": "redacted"}', encoding="utf-8")
    mixed = subprocess.run(
        [sys.executable, str(GATE), "--staged", "--roots", str(repo / "evidence")],
        cwd=repo,
        capture_output=True,
        text=True,
    )
    assert mixed.returncode == 2
    assert "cannot be combined" in mixed.stdout
    # staged-only still detects the indexed secret (GREEN control)
    staged_only = subprocess.run(
        [sys.executable, str(GATE), "--staged"],
        cwd=repo,
        capture_output=True,
        text=True,
    )
    assert staged_only.returncode == 1
