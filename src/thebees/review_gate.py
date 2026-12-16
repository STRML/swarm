"""Fail-closed PR review-gate markers written by `thebees verdicts` and `thebees run --mark-gate-sha`.

Markers live at `${REVIEW_GATE_MARKER_DIR:-/tmp/claude/pr-review-markers}/<40-hex-sha>`.
Presence of a non-empty file proves a verified thebees panel (or gated one-shot review) passed on
that exact commit SHA. Workers (`THEBEES_AGENT` set) can never stamp a merge-gate marker.
"""
from __future__ import annotations

import contextlib
import datetime
import os
import re
import tempfile

from thebees import store

DEFAULT_MARKER_DIR = "/tmp/claude/pr-review-markers"
FULL_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
GATE_PASS_RE = re.compile(r"^REVIEW-GATE:\s*PASS\s+([0-9a-f]{40})\s*$", re.M)
GATE_BLOCK_RE = re.compile(r"^REVIEW-GATE:\s*BLOCK\b", re.M)
NO_FINDINGS_RE = re.compile(r"^\s*\*{0,2}NO FINDINGS\*{0,2}\.?\s*$", re.M)
BLOCKING_HEADING_RE = re.compile(r"^(?:#{1,4}\s*)?\*{0,2}P[01]\*{0,2}\b", re.M)


def marker_dir() -> str:
    return os.environ.get("REVIEW_GATE_MARKER_DIR") or DEFAULT_MARKER_DIR


def _clean_token(value: str) -> str:
    return re.sub(r"[\s\x00-\x1f\x7f]+", "_", str(value or "").strip())


def write_marker(sha: str, detail: str) -> str | None:
    """Atomically write a non-empty merge-gate pass marker for a full 40-hex commit SHA.

    Returns the marker path on success, or None if refused (invalid SHA, worker context, or symlink).
    """
    if store.worker_agent_env():
        return None
    if not isinstance(sha, str) or not FULL_SHA_RE.fullmatch(sha):
        return None
    mdir = marker_dir()
    os.makedirs(mdir, exist_ok=True)
    dst = os.path.join(mdir, sha)
    if os.path.islink(dst):
        return None
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    line = f"thebees {detail.strip()} at={stamp}\n"
    fd, tmp = tempfile.mkstemp(dir=mdir, prefix=f".{sha}.")
    try:
        os.fchmod(fd, 0o644)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(line)
        if os.path.islink(dst):
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            return None
        os.replace(tmp, dst)
        return dst
    except OSError:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        return None


def mark_from_verdicts(result: dict) -> str | None:
    """Write a PR review-gate marker if `collect_verdicts` returned a non-vacuous PASS on a 40-hex SHA."""
    if store.worker_agent_env():
        return None
    if not isinstance(result, dict) or result.get("exit_code") != 0:
        return None
    target = result.get("target") or ""
    if not FULL_SHA_RE.fullmatch(target):
        return None
    passing = [
        row for row in (result.get("rows") or [])
        if row.get("status") == "PASS" and row.get("target") == target
    ]
    if not passing:
        return None
    room = _clean_token(result.get("room") or "unknown")
    verifiers = ",".join(dict.fromkeys(_clean_token(r.get("verifier") or "") for r in passing if r.get("verifier")))
    lenses = ",".join(dict.fromkeys(_clean_token(r.get("lens") or "") for r in passing if r.get("lens")))
    models = ",".join(dict.fromkeys(_clean_token(r.get("model") or r.get("harness") or "") for r in passing if r.get("model") or r.get("harness")))
    parts = [f"panel room={room} sha={target}"]
    if verifiers:
        parts.append(f"verifiers={verifiers}")
    if lenses:
        parts.append(f"lenses={lenses}")
    if models:
        parts.append(f"models={models}")
    return write_marker(target, " ".join(parts))


def output_passes_gate(output: str, sha: str) -> bool:
    """Fail-closed check for `thebees run --mark-gate-sha <sha>` output."""
    if not output or not FULL_SHA_RE.fullmatch(sha):
        return False
    if GATE_BLOCK_RE.search(output):
        return False
    pass_shas = GATE_PASS_RE.findall(output)
    if pass_shas:
        return sha in pass_shas
    if NO_FINDINGS_RE.search(output) and not BLOCKING_HEADING_RE.search(output):
        return True
    return False
