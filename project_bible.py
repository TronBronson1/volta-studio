"""Auto-maintained Project Bible (.volta/MAP.md + .volta/HANDOVER.md) for Volta Studio."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import sandbox_git

_PY_SYM_RE = re.compile(r"^(?:def|class)\s+([A-Za-z_][A-Za-z0-9_]*)", re.MULTILINE)
_JS_FN_RE = re.compile(
    r"(?:^|[\s>;])(?:async\s+)?function\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*\(",
    re.MULTILINE,
)
_JS_CLS_RE = re.compile(r"(?:^|\s)class\s+([A-Za-z_$][A-Za-z0-9_$]*)\b", re.MULTILINE)
_JS_ARROW_RE = re.compile(
    r"^(?:const|let|var)\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*=\s*(?:async\s+)?(?:\([^)]*\)|[A-Za-z_$][A-Za-z0-9_$]*)\s*=>",
    re.MULTILINE,
)
_SKIP_DIRS = {".git", "_runs", ".volta", "screenshots"}


def _bible_dir() -> Path:
    d = sandbox_git.SANDBOX_DIR / ".volta"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _extract_symbols(path: Path) -> list[str]:
    ext = path.suffix.lower()
    if ext not in (".py", ".js", ".ts", ".jsx", ".tsx", ".html", ".htm"):
        return []
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return []

    raw: list[str] = []
    if ext == ".py":
        raw.extend(_PY_SYM_RE.findall(text))
    else:
        raw.extend(_JS_FN_RE.findall(text))
        raw.extend(_JS_CLS_RE.findall(text))
        raw.extend(_JS_ARROW_RE.findall(text))

    seen: set[str] = set()
    out: list[str] = []
    for sym in raw:
        if sym not in seen:
            seen.add(sym)
            out.append(sym)
        if len(out) >= 25:
            break
    return out


def refresh_map() -> dict[str, Any]:
    """Scan sandbox files, extract top-level symbols, and write .volta/MAP.md."""
    bible_dir = _bible_dir()
    root = sandbox_git.SANDBOX_DIR

    rows: list[tuple[str, int, str]] = []
    for p in sorted(root.rglob("*"), key=lambda x: x.as_posix().lower()):
        if not p.is_file():
            continue
        if any(part in _SKIP_DIRS for part in p.parts):
            continue
        if p.name == ".gitignore":
            continue
        rel = p.relative_to(root).as_posix()
        size = p.stat().st_size
        syms = _extract_symbols(p)
        sym_str = ", ".join(f"`{s}`" for s in syms) if syms else "—"
        rows.append((rel, size, sym_str))

    hist = sandbox_git.list_history(limit=1)
    head = hist.get("head") or "none"
    bootable = hist.get("latest_bootable") or "none"
    green = hist.get("latest_green") or "none"

    lines = [
        "# Sandbox Project Map (Auto-Generated)",
        f"- **HEAD:** `{head}` | **Bootable:** `{bootable}` | **Green:** `{green}`",
        "",
        "| File | Size | Symbols |",
        "| --- | ---: | --- |",
    ]
    if rows:
        for rel, size, sym_str in rows:
            lines.append(f"| `{rel}` | {size:,} B | {sym_str} |")
    else:
        lines.append("| *(empty workspace)* | 0 B | — |")

    content = "\n".join(lines) + "\n"
    (bible_dir / "MAP.md").write_text(content, encoding="utf-8")
    return {"path": ".volta/MAP.md", "file_count": len(rows), "content": content}


def write_handover(notes_md: str) -> dict[str, Any]:
    """Write .volta/HANDOVER.md and commit it to the sandbox Git repo."""
    bible_dir = _bible_dir()
    cleaned = (notes_md or "").strip()
    if cleaned and not cleaned.startswith("# "):
        content = f"# Project Handover\n\n{cleaned}\n"
    else:
        content = (cleaned + "\n") if cleaned else "# Project Handover\n\n*(empty)*\n"

    target = bible_dir / "HANDOVER.md"
    target.write_text(content, encoding="utf-8")
    sandbox_git.checkpoint("[bible] updated .volta/HANDOVER.md")
    return {"path": ".volta/HANDOVER.md", "bytes": len(content.encode("utf-8"))}


def read_bible() -> dict[str, Any]:
    """Refresh MAP.md and return both MAP.md and HANDOVER.md."""
    map_res = refresh_map()
    handover_path = _bible_dir() / "HANDOVER.md"
    handover_text = (
        handover_path.read_text(encoding="utf-8", errors="replace")
        if handover_path.exists()
        else ""
    )
    return {
        "map": map_res["content"],
        "handover": handover_text,
        "has_handover": bool(handover_text.strip()),
        "file_count": map_res["file_count"],
    }


def system_pointer() -> str:
    """Return a concise 2-line system pointer to .volta/MAP.md and .volta/HANDOVER.md."""
    bible_dir = _bible_dir()
    if not (bible_dir / "MAP.md").exists():
        refresh_map()
    has_handover = "yes" if (bible_dir / "HANDOVER.md").exists() else "no"
    return (
        "[Project Bible] .volta/MAP.md (auto-updated file & symbol index) and "
        f".volta/HANDOVER.md (latest milestone handover, present={has_handover}) live in the sandbox. "
        "Read them with sandbox_read before exploring or rewriting files."
    )
