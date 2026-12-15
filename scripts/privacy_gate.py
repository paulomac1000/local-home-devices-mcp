#!/usr/bin/env python3
"""Fail-closed privacy gate for public evidence material.

One shared implementation used before every public evidence upload and for
the local staged-diff check. Scans only text-like files; binary files are
reported as provenance-checked (never read as text with errors="replace",
which would be a false assurance) and must be allowlisted explicitly.

Detected classes (values are never printed):
- private RFC1918 IPv4 addresses (loopback excluded);
- MAC addresses;
- credential assignments (quoted, unquoted, XML-entity-encoded);
- bearer authorization values;
- entries from the optional denylist file (local identifiers, device names).

Usage:
  python scripts/privacy_gate.py --paths a.xml b.json
  python scripts/privacy_gate.py --roots evidence
  python scripts/privacy_gate.py --staged            # local pre-push check
                                                     # (source/test canaries excluded)
  python scripts/privacy_gate.py --paths x --allow-binary x.bin
"""

from __future__ import annotations

import argparse
import codecs
import html
import os
import re
import subprocess
from pathlib import Path

PRIVATE_IPV4 = re.compile(
    r"(?<![\d.])(?!127\.0\.0\.1\b)"
    r"(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}"
    r"|192\.168\.\d{1,3}\.\d{1,3}"
    r"|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3})"
    r"(?![\d.])"
)
MAC = re.compile(r"(?<![0-9A-Fa-f:])(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}(?![0-9A-Fa-f:])")
CRED_QUOTED = re.compile(
    r"(?i)(?:token|secret|password|passwd|api[_-]?key|access[_-]?key|bearer)"
    r"[\"']?\s*[:=]\s*[\"'][^\"']{4,}[\"']"
)
CRED_UNQUOTED = re.compile(
    r"(?i)(?:token|secret|password|passwd|api[_-]?key|access[_-]?key)"
    r"\s*[:=]\s*(?![\"'])(?P<value>[^\s,;}\]&<>\"]{6,})"
)
BEARER = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{8,}")

# Synthetic canaries and scanner patterns legitimately live in source and
# test trees; the staged (pre-push) mode excludes them and still scans all
# data/documentation paths for leaked values.
STAGED_EXCLUDES = ("tests/", "scripts/", ".github/workflows/")

RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("private-ipv4", PRIVATE_IPV4),
    ("mac-address", MAC),
    ("credential-quoted", CRED_QUOTED),
    ("credential-unquoted", CRED_UNQUOTED),
    ("bearer-authorization", BEARER),
)


def _text_like(path: Path) -> bool:
    """Classify by streaming the whole file through an incremental UTF-8
    decoder, so a multibyte character split at a chunk boundary is not
    mistaken for binary content."""
    decoder = codecs.getincrementaldecoder("utf-8")("strict")
    try:
        with path.open("rb") as source:
            while chunk := source.read(65536):
                if b"\x00" in chunk:
                    return False
                decoder.decode(chunk)
        decoder.decode(b"", final=True)
    except (OSError, UnicodeDecodeError):
        return False
    return True


def _display(path: object) -> str:
    """Render a path safely even when it carries non-UTF-8 surrogate bytes."""
    return str(path).encode("utf-8", "backslashreplace").decode("utf-8")


def _denylist(denylist_file: str | None) -> list[str]:
    if not denylist_file:
        return []
    entries = []
    for line in Path(denylist_file).read_text(encoding="utf-8").splitlines():
        entry = line.strip()
        if entry and not entry.startswith("#"):
            entries.append(entry.casefold())
    return entries


def scan_text(text: str, denylist: list[str]) -> set[str]:
    """Return matched rule names (and 'denylist' for local identifiers)."""
    hits: set[str] = set()
    decoded = html.unescape(text)
    for name, pattern in RULES:
        if pattern.search(decoded):
            hits.add(name)
    folded = decoded.casefold()
    if any(entry in folded for entry in denylist):
        hits.add("denylist-local-identifier")
    return hits


def _staged_content(relative: str) -> str | None:
    """Return the staged blob text (what would be committed), not the worktree."""
    result = subprocess.run(
        ["git", "show", f":{relative}"],
        capture_output=True,
    )
    if result.returncode != 0:
        return None
    try:
        return result.stdout.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        return ""


def _iter_paths(args: argparse.Namespace) -> list[Path]:
    paths: list[Path] = []
    for raw in args.paths or []:
        paths.append(Path(raw))
    for root in args.roots or []:
        paths.extend(sorted(p for p in Path(root).rglob("*") if p.is_file()))
    if args.staged:
        listing = subprocess.run(
            ["git", "diff", "--cached", "--name-only", "-z", "--diff-filter=ACMR"],
            capture_output=True,
            check=True,
        )
        staged = [os.fsdecode(entry) for entry in listing.stdout.split(b"\0") if entry.strip()]
        paths.extend(Path(line) for line in staged if not line.startswith(STAGED_EXCLUDES))
    return paths


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--paths", nargs="*", default=[])
    parser.add_argument("--roots", nargs="*", default=[])
    parser.add_argument("--staged", action="store_true")
    parser.add_argument("--allow-binary", nargs="*", action="extend", default=[])
    parser.add_argument("--denylist-file", default=None)
    args = parser.parse_args(argv)

    allow_binary = {str(Path(p)) for p in args.allow_binary}
    denylist = _denylist(args.denylist_file)
    failures: list[str] = []
    skipped_binary: list[str] = []
    scanned = 0
    if args.staged and (args.paths or args.roots):
        print(
            "PRIVACY GATE FAILED:\n  --staged cannot be combined with --paths/--roots: "
            "mixing would read worktree content instead of the indexed blob",
        )
        return 2
    staged_mode = bool(args.staged)
    for path in _iter_paths(args):
        staged_text = None
        if staged_mode and not (args.paths or args.roots):
            staged_text = _staged_content(str(path))
            if staged_text is None:
                continue
            if staged_text == "":
                if str(path) not in allow_binary:
                    failures.append(
                        f"{_display(path)}: binary file requires explicit --allow-binary"
                    )
                else:
                    skipped_binary.append(str(path))
                continue
            hits = scan_text(staged_text, denylist)
            scanned += 1
            for name in sorted(hits):
                failures.append(f"{_display(path)}: {name} (value redacted)")
            continue
        if not path.is_file():
            continue
        if not _text_like(path):
            if str(path) not in allow_binary:
                failures.append(f"{_display(path)}: binary file requires explicit --allow-binary")
            else:
                skipped_binary.append(str(path))
            continue
        hits = scan_text(path.read_text(encoding="utf-8", errors="strict"), denylist)
        scanned += 1
        for name in sorted(hits):
            failures.append(f"{_display(path)}: {name} (value redacted)")

    if failures:
        print("PRIVACY GATE FAILED:")
        for line in failures:
            print(f"  {line}")
        return 1
    print(
        f"privacy gate ok ({scanned} text files scanned, "
        f"{len(skipped_binary)} binary files provenance-allowlisted)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
