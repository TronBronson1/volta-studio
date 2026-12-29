"""Autonomous Git version control & disaster recovery for Volta Studio's sandbox."""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path
from typing import Any

SANDBOX_DIR = (Path.home() / ".volta-studio" / "sandbox").resolve()
SANDBOX_DIR.mkdir(parents=True, exist_ok=True)

_REF_RE = re.compile(r"^[a-zA-Z0-9._~^/-]+$")
_NO_WINDOW = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
_GITIGNORE_CONTENT = "_runs/\nscreenshots/\n"


def _run_git(args: list[str], check: bool = True) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(SANDBOX_DIR),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=_NO_WINDOW,
    )
    if check and proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(f"git {' '.join(args)} failed: {err}")
    return proc


def _validate_ref(ref: str) -> str:
    cleaned = (ref or "").strip()
    if not cleaned or cleaned.startswith("-") or ".." in cleaned or not _REF_RE.match(cleaned):
        raise ValueError(f"Invalid git ref: {ref!r}")
    return cleaned


def _head_short_sha() -> str | None:
    proc = _run_git(["rev-parse", "--short", "HEAD"], check=False)
    if proc.returncode != 0:
        return None
    return proc.stdout.strip() or None


def _ensure_gitignore() -> None:
    gi = SANDBOX_DIR / ".gitignore"
    if not gi.exists():
        gi.write_text(_GITIGNORE_CONTENT, encoding="utf-8")
        return
    existing = gi.read_text(encoding="utf-8", errors="replace")
    lines = {line.strip() for line in existing.splitlines() if line.strip()}
    missing = [entry for entry in ("_runs/", "screenshots/") if entry not in lines]
    if missing:
        prefix = "" if not existing or existing.endswith("\n") else "\n"
        gi.write_text(existing + prefix + "\n".join(missing) + "\n", encoding="utf-8")


def ensure_git_repo() -> bool:
    """Initialize a local git repo inside SANDBOX_DIR if missing; returns True if newly initialized."""
    SANDBOX_DIR.mkdir(parents=True, exist_ok=True)
    git_dir = SANDBOX_DIR / ".git"
    newly_created = not git_dir.exists()
    if newly_created:
        _run_git(["init", "-b", "main"])
        _run_git(["config", "user.name", "Volta Harness"])
        _run_git(["config", "user.email", "harness@volta.local"])
    _ensure_gitignore()
    if newly_created or _head_short_sha() is None:
        _run_git(["add", "-A"])
        status = _run_git(["status", "--porcelain"]).stdout.strip()
        if status:
            _run_git(["commit", "-m", "chore: initial sandbox snapshot"])
    return newly_created


def checkpoint(reason: str) -> dict[str, Any]:
    """Commit any pending sandbox changes with the given message."""
    ensure_git_repo()
    _run_git(["add", "-A"])
    status = _run_git(["status", "--porcelain"]).stdout.strip()
    if not status:
        return {"committed": False, "sha": _head_short_sha(), "message": reason}
    msg = (reason or "chore: sandbox checkpoint").strip()
    _run_git(["commit", "-m", msg])
    return {"committed": True, "sha": _head_short_sha(), "message": msg}


def pre_modify_checkpoint(rel_path: str, new_content: str) -> dict[str, Any]:
    """Create a safety commit before overwriting an existing file with different content."""
    ensure_git_repo()
    target = (SANDBOX_DIR / rel_path).resolve()
    if target.exists() and target.is_file():
        try:
            old_content = target.read_text(encoding="utf-8", errors="replace")
        except Exception:
            old_content = None
        if old_content is not None and old_content == new_content:
            return {"committed": False, "sha": _head_short_sha(), "unchanged": True}
        return checkpoint(f"[pre-edit] before modifying {rel_path}")
    return {"committed": False, "sha": _head_short_sha()}


def post_modify_commit(rel_path: str, source: str = "agent") -> dict[str, Any]:
    """Commit changes immediately after a file modification."""
    return checkpoint(f"[edit] {source} updated {rel_path}")


def _sorted_green_tags() -> list[str]:
    ensure_git_repo()
    proc = _run_git(["tag", "-l", "green-*"], check=False)
    if proc.returncode != 0:
        return []
    tags = [t.strip() for t in proc.stdout.splitlines() if t.strip()]

    def _tag_num(t: str) -> tuple[int, str]:
        m = re.match(r"^green-(\d+)$", t)
        return (int(m.group(1)) if m else 0, t)

    tags.sort(key=_tag_num)
    return tags


def get_latest_green_tag() -> str | None:
    tags = _sorted_green_tags()
    return tags[-1] if tags else None


def mark_known_good(reason: str = "verified run") -> dict[str, Any]:
    """Commit any dirty state and tag HEAD as the next green-<n> known-good checkpoint."""
    ensure_git_repo()
    checkpoint(f"[green] {reason}")
    head_sha = _head_short_sha()
    if not head_sha:
        return {"tag": None, "sha": None, "message": reason}

    existing_proc = _run_git(["tag", "--points-at", "HEAD", "green-*"], check=False)
    existing_tags = [t.strip() for t in existing_proc.stdout.splitlines() if t.strip()]
    if existing_tags:
        existing_tags.sort()
        return {"tag": existing_tags[-1], "sha": head_sha, "message": reason, "reused": True}

    tags = _sorted_green_tags()
    max_n = 0
    for t in tags:
        m = re.match(r"^green-(\d+)$", t)
        if m:
            max_n = max(max_n, int(m.group(1)))
    next_tag = f"green-{max_n + 1}"
    _run_git(["tag", next_tag])
    return {"tag": next_tag, "sha": head_sha, "message": reason, "reused": False}


def list_history(limit: int = 25) -> dict[str, Any]:
    """Return recent sandbox commits, green tags, and HEAD."""
    ensure_git_repo()
    head_sha = _head_short_sha()
    green_tags = _sorted_green_tags()
    latest_green = green_tags[-1] if green_tags else None
    if not head_sha:
        return {"head": None, "latest_green": None, "green_tags": [], "commits": []}

    tag_map: dict[str, list[str]] = {}
    for t in green_tags:
        sha_p = _run_git(["rev-parse", "--short", t], check=False)
        if sha_p.returncode == 0:
            s = sha_p.stdout.strip()
            tag_map.setdefault(s, []).append(t)

    fmt = "%h%x1f%ci%x1f%s"
    log_p = _run_git(["log", f"-n{max(1, min(limit, 100))}", f"--pretty=format:{fmt}"], check=False)
    commits: list[dict[str, Any]] = []
    if log_p.returncode == 0 and log_p.stdout.strip():
        for line in log_p.stdout.splitlines():
            parts = line.split("\x1f", 2)
            if len(parts) != 3:
                continue
            sha, date_str, msg = parts
            stat_p = _run_git(["show", "--shortstat", "--format=", sha], check=False)
            stat = " ".join(stat_p.stdout.split()) if stat_p.returncode == 0 else ""
            commits.append(
                {
                    "sha": sha,
                    "date": date_str[:19],
                    "message": msg,
                    "tags": tag_map.get(sha, []),
                    "stat": stat,
                }
            )
    return {
        "head": head_sha,
        "latest_green": latest_green,
        "green_tags": green_tags,
        "commits": commits,
    }


def diff_ref(ref: str = "HEAD~1", file_path: str | None = None) -> dict[str, Any]:
    """Return git diff between <ref> and HEAD (optionally scoped to file_path)."""
    ensure_git_repo()
    safe_ref = _validate_ref(ref)
    verify = _run_git(["rev-parse", "--verify", f"{safe_ref}^{{commit}}"], check=False)
    if verify.returncode != 0:
        raise ValueError(f"Git ref not found: {safe_ref}")
    cmd = ["diff", safe_ref, "HEAD"]
    if file_path and file_path.strip():
        cmd.extend(["--", file_path.strip().lstrip("/\\")])
    proc = _run_git(cmd, check=False)
    diff_text = (proc.stdout or "").strip()
    if len(diff_text) > 12000:
        diff_text = diff_text[:12000] + "\n... [diff truncated at 12,000 chars]"
    return {"ref": safe_ref, "diff": diff_text or "(no differences)"}


def rollback(ref: str) -> dict[str, Any]:
    """Safely restore sandbox files to <ref> without rewriting history."""
    ensure_git_repo()
    safe_ref = _validate_ref(ref)
    verify = _run_git(["rev-parse", "--verify", f"{safe_ref}^{{commit}}"], check=False)
    if verify.returncode != 0:
        raise ValueError(f"Git ref not found: {safe_ref}")

    checkpoint(f"[pre-rollback] safety backup before restoring {safe_ref}")

    head_files_p = _run_git(["ls-tree", "-r", "--name-only", "HEAD"])
    ref_files_p = _run_git(["ls-tree", "-r", "--name-only", safe_ref])
    head_files = {f.strip() for f in head_files_p.stdout.splitlines() if f.strip()}
    ref_files = {f.strip() for f in ref_files_p.stdout.splitlines() if f.strip()}

    for extra in sorted(head_files - ref_files):
        if extra == ".gitignore":
            continue
        p = (SANDBOX_DIR / extra).resolve()
        if p.exists() and p.is_file():
            p.unlink()

    _run_git(["checkout", safe_ref, "--", "."])
    _ensure_gitignore()
    _run_git(["add", "-A"])
    status = _run_git(["status", "--porcelain"]).stdout.strip()
    if status:
        _run_git(["commit", "-m", f"[rollback] restored {safe_ref}"])

    return {
        "restored_ref": safe_ref,
        "sha": _head_short_sha(),
        "message": f"[rollback] restored {safe_ref}",
    }


def get_compaction_summary(limit: int = 10) -> str:
    """Return a compact Markdown summary of sandbox git history for Auto-Compact notes."""
    hist = list_history(limit=limit)
    if not hist["commits"]:
        return ""
    lines = [
        "## Sandbox Git History (Ground Truth)",
        f"- **HEAD:** `{hist['head']}` | **Latest Known-Good:** `{hist['latest_green'] or 'none'}`",
    ]
    for c in hist["commits"]:
        tag_str = f" `[{', '.join(c['tags'])}]`" if c["tags"] else ""
        stat_str = f" ({c['stat']})" if c["stat"] else ""
        lines.append(f"- `{c['sha']}`{tag_str} {c['message']}{stat_str}")
    return "\n".join(lines)
