"""Autonomous Git version control & disaster recovery for Volta Studio's sandbox."""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path
from typing import Any

DEFAULT_SANDBOX_DIR = (Path.home() / ".volta-studio" / "sandbox").resolve()
SANDBOX_DIR = DEFAULT_SANDBOX_DIR
SANDBOX_DIR.mkdir(parents=True, exist_ok=True)


def get_workspace_dir() -> Path:
    return SANDBOX_DIR


def set_workspace_dir(path: str | Path | None = None) -> Path:
    global SANDBOX_DIR
    if path is None or not str(path).strip():
        target = DEFAULT_SANDBOX_DIR
    else:
        target = Path(str(path).strip()).expanduser().resolve()
    target.mkdir(parents=True, exist_ok=True)
    SANDBOX_DIR = target
    return SANDBOX_DIR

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


def _sorted_tags(prefix: str) -> list[str]:
    ensure_git_repo()
    proc = _run_git(["tag", "-l", f"{prefix}-*"], check=False)
    if proc.returncode != 0:
        return []
    tags = [t.strip() for t in proc.stdout.splitlines() if t.strip()]

    def _tag_num(t: str) -> tuple[int, str]:
        m = re.match(rf"^{re.escape(prefix)}-(\d+)$", t)
        return (int(m.group(1)) if m else 0, t)

    tags.sort(key=_tag_num)
    return tags


def get_latest_green_tag() -> str | None:
    tags = _sorted_tags("green")
    return tags[-1] if tags else None


def get_latest_bootable_tag() -> str | None:
    tags = _sorted_tags("bootable")
    return tags[-1] if tags else None


def has_changes_since_bootable() -> bool:
    """Return True if HEAD differs from the latest bootable-* tag (or no bootable tag exists)."""
    head = _head_short_sha()
    if not head:
        return False
    latest = get_latest_bootable_tag()
    if not latest:
        return True
    tag_p = _run_git(["rev-parse", "--short", latest], check=False)
    if tag_p.returncode != 0:
        return True
    return tag_p.stdout.strip() != head


def _tag_head(prefix: str, commit_prefix: str, reason: str) -> dict[str, Any]:
    ensure_git_repo()
    checkpoint(f"[{commit_prefix}] {reason}")
    head_sha = _head_short_sha()
    if not head_sha:
        return {"tag": None, "sha": None, "message": reason}

    existing_proc = _run_git(["tag", "--points-at", "HEAD", f"{prefix}-*"], check=False)
    existing_tags = [t.strip() for t in existing_proc.stdout.splitlines() if t.strip()]
    if existing_tags:
        existing_tags.sort()
        return {"tag": existing_tags[-1], "sha": head_sha, "message": reason, "reused": True}

    tags = _sorted_tags(prefix)
    max_n = 0
    for t in tags:
        m = re.match(rf"^{re.escape(prefix)}-(\d+)$", t)
        if m:
            max_n = max(max_n, int(m.group(1)))
    next_tag = f"{prefix}-{max_n + 1}"
    _run_git(["tag", next_tag])
    return {"tag": next_tag, "sha": head_sha, "message": reason, "reused": False}


def mark_known_good(reason: str = "verified run") -> dict[str, Any]:
    """Commit any dirty state and tag HEAD as the next green-<n> known-good checkpoint."""
    return _tag_head("green", "green", reason)


def mark_bootable(reason: str = "run_python exit 0") -> dict[str, Any]:
    """Commit any dirty state and tag HEAD as the next bootable-<n> checkpoint."""
    return _tag_head("bootable", "bootable", reason)


def list_history(limit: int = 25) -> dict[str, Any]:
    """Return recent sandbox commits, green/bootable tags, and HEAD."""
    ensure_git_repo()
    head_sha = _head_short_sha()
    green_tags = _sorted_tags("green")
    bootable_tags = _sorted_tags("bootable")
    latest_green = green_tags[-1] if green_tags else None
    latest_bootable = bootable_tags[-1] if bootable_tags else None
    if not head_sha:
        return {
            "head": None,
            "latest_green": None,
            "latest_bootable": None,
            "green_tags": [],
            "bootable_tags": [],
            "commits": [],
        }

    tag_map: dict[str, list[str]] = {}
    for t in green_tags + bootable_tags:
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
        "latest_bootable": latest_bootable,
        "green_tags": green_tags,
        "bootable_tags": bootable_tags,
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


def clean_workspace() -> dict[str, Any]:
    """Backup current sandbox state to Git and clear files for a fresh run."""
    import shutil

    ensure_git_repo()
    checkpoint("[pre-clean] backup before cleaning sandbox")
    removed = 0
    for item in list(SANDBOX_DIR.iterdir()):
        if item.name in (".git", "_runs", ".gitignore"):
            continue
        if item.is_dir():
            shutil.rmtree(item, ignore_errors=True)
            removed += 1
        else:
            item.unlink(missing_ok=True)
            removed += 1
    _ensure_gitignore()
    res = checkpoint("[clean] fresh workspace")
    return {"cleaned_entries": removed, "sha": res.get("sha")}


def get_compaction_summary(limit: int = 10) -> str:
    """Return a compact machine-measured state + git history section for Auto-Compact notes."""
    import json as _json

    hist = list_history(limit=limit)
    if not hist["commits"]:
        return ""
    ls_p = _run_git(["ls-files"], check=False)
    tracked = [f for f in ls_p.stdout.splitlines() if f.strip() and f.strip() != ".gitignore"] if ls_p.returncode == 0 else []
    state_obj = {
        "head": hist["head"],
        "latest_green": hist.get("latest_green"),
        "latest_bootable": hist.get("latest_bootable"),
        "tracked_file_count": len(tracked),
        "tracked_files": tracked[:15],
    }
    lines = [
        "## Sandbox Git History (Ground Truth)",
        "```json",
        _json.dumps(state_obj, indent=2),
        "```",
    ]
    for c in hist["commits"]:
        tag_str = f" `[{', '.join(c['tags'])}]`" if c["tags"] else ""
        stat_str = f" ({c['stat']})" if c["stat"] else ""
        lines.append(f"- `{c['sha']}`{tag_str} {c['message']}{stat_str}")
    return "\n".join(lines)
