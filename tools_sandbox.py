"""Contained tool execution sandbox for Volta Studio v2.0."""

from __future__ import annotations

import ipaddress
import json
import socket
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import project_bible
import sandbox_git

BASE_DIR = (
    Path(sys.executable).resolve().parent
    if getattr(sys, "frozen", False)
    else Path(__file__).resolve().parent
)
SANDBOX_DIR = (Path.home() / ".volta-studio" / "sandbox").resolve()
SANDBOX_DIR.mkdir(parents=True, exist_ok=True)

TOOL_CATEGORIES: dict[str, list[str]] = {
    "python": ["run_python"],
    "sandbox_files": [
        "sandbox_list",
        "sandbox_read",
        "sandbox_write",
        "sandbox_history",
        "sandbox_diff",
        "sandbox_rollback",
    ],
    "browser": ["browse_url", "screenshot_url"],
}

TOOL_TO_CATEGORY: dict[str, str] = {
    tool: cat for cat, tools in TOOL_CATEGORIES.items() for tool in tools
}

TOOL_SCHEMAS: dict[str, dict[str, Any]] = {
    "run_python": {
        "type": "function",
        "function": {
            "name": "run_python",
            "description": "Execute a Python script inside the isolated workspace directory (default 15s timeout, up to 120s for Playwright/soak tests).",
            "parameters": {
                "type": "object",
                "properties": {
                    "code": {"type": "string", "description": "Python source code to execute."},
                    "timeout": {
                        "type": "integer",
                        "description": "Optional timeout in seconds (default 15, max 120).",
                    },
                },
                "required": ["code"],
            },
        },
    },
    "sandbox_list": {
        "type": "function",
        "function": {
            "name": "sandbox_list",
            "description": "List files and folders inside the Volta Studio sandbox directory.",
            "parameters": {
                "type": "object",
                "properties": {
                    "subdir": {
                        "type": "string",
                        "description": "Optional relative subdirectory inside sandbox (default '').",
                    }
                },
            },
        },
    },
    "sandbox_read": {
        "type": "function",
        "function": {
            "name": "sandbox_read",
            "description": "Read a UTF-8 text file inside the sandbox directory.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Relative path inside sandbox."}
                },
                "required": ["path"],
            },
        },
    },
    "sandbox_write": {
        "type": "function",
        "function": {
            "name": "sandbox_write",
            "description": "Write a UTF-8 text file (such as HTML/JS games or scripts) inside the sandbox directory.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Relative path inside sandbox (e.g., 'game.html')."},
                    "content": {"type": "string", "description": "File contents to write."},
                },
                "required": ["path", "content"],
            },
        },
    },
    "sandbox_history": {
        "type": "function",
        "function": {
            "name": "sandbox_history",
            "description": "List recent automatic Git checkpoints and green-* known-good tags in the sandbox.",
            "parameters": {
                "type": "object",
                "properties": {
                    "limit": {"type": "integer", "description": "Max commits to show (default 15)."}
                },
            },
        },
    },
    "sandbox_diff": {
        "type": "function",
        "function": {
            "name": "sandbox_diff",
            "description": "Show git diff between a checkpoint/tag (e.g. 'green-1' or 'HEAD~1') and current HEAD.",
            "parameters": {
                "type": "object",
                "properties": {
                    "ref": {"type": "string", "description": "Git ref or tag (default 'HEAD~1')."},
                    "path": {"type": "string", "description": "Optional relative file path."},
                },
            },
        },
    },
    "sandbox_rollback": {
        "type": "function",
        "function": {
            "name": "sandbox_rollback",
            "description": "Restore the sandbox to a previous checkpoint or green-* tag (creates a safety backup first).",
            "parameters": {
                "type": "object",
                "properties": {
                    "ref": {"type": "string", "description": "Git commit SHA or tag (e.g., 'green-1')."}
                },
                "required": ["ref"],
            },
        },
    },
    "browse_url": {
        "type": "function",
        "function": {
            "name": "browse_url",
            "description": "Open a public http/https URL in headless Chromium and extract page title and readable text.",
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "Public http:// or https:// URL to read."}
                },
                "required": ["url"],
            },
        },
    },
    "screenshot_url": {
        "type": "function",
        "function": {
            "name": "screenshot_url",
            "description": "Open a public http/https URL in headless Chromium and save a 1280x720 screenshot.",
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "Public http:// or https:// URL to capture."}
                },
                "required": ["url"],
            },
        },
    },
}


def get_enabled_tools(tool_modes: dict[str, str]) -> list[dict[str, Any]]:
    """Return OpenAI tool definitions for all categories not set to 'off'."""
    enabled: list[dict[str, Any]] = []
    for cat, mode in tool_modes.items():
        if mode in ("ask", "auto"):
            for tool_name in TOOL_CATEGORIES.get(cat, []):
                enabled.append(TOOL_SCHEMAS[tool_name])
    return enabled


def safe_sandbox_path(rel_path: str) -> Path:
    """Resolve a relative path strictly inside the active workspace, blocking traversal and absolute paths."""
    root = sandbox_git.get_workspace_dir()
    cleaned = (rel_path or "").strip().lstrip("/\\")
    p = Path(cleaned)
    if p.is_absolute() or ".." in p.parts:
        raise ValueError(f"Path must stay inside sandbox: {rel_path}")
    resolved = (root / p).resolve()
    try:
        resolved.relative_to(root)
    except ValueError as exc:
        raise ValueError(f"Path escapes sandbox jail: {rel_path}") from exc
    return resolved


def validate_public_url(url: str) -> str:
    """Allow only public http/https URLs; block localhost, file://, and private/LAN IPs."""
    parsed = urlparse((url or "").strip())
    if parsed.scheme.lower() not in ("http", "https"):
        raise ValueError(f"Blocked URL scheme '{parsed.scheme}'. Only http/https allowed.")
    host = (parsed.hostname or "").strip().lower()
    if not host or host in ("localhost", "localhost.localdomain"):
        raise ValueError(f"Blocked local hostname: {host}")

    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror as exc:
        raise ValueError(f"Could not resolve host '{host}': {exc}") from exc

    for info in infos:
        raw_ip = info[4][0].split("%")[0]
        ip = ipaddress.ip_address(raw_ip)
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            raise ValueError(f"Blocked private/local IP address {raw_ip} for host '{host}'")

    return parsed.geturl()


def _run_python_sync(code: str, python_exe: str, timeout: int = 15) -> dict[str, Any]:
    root = sandbox_git.get_workspace_dir()
    sandbox_git.checkpoint("[pre-run] before run_python")
    runs_dir = root / "_runs"
    runs_dir.mkdir(parents=True, exist_ok=True)
    script_path = runs_dir / f"run_{uuid.uuid4().hex[:10]}.py"
    script_path.write_text(code, encoding="utf-8")
    clamped_timeout = max(5, min(int(timeout or 15), 120))
    no_win = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    t0 = time.perf_counter()
    try:
        proc = subprocess.run(
            [python_exe, "-I", str(script_path)],
            cwd=str(root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=clamped_timeout,
            creationflags=no_win,
        )
        duration_ms = round((time.perf_counter() - t0) * 1000)
        sandbox_git.checkpoint("[post-run] run_python modified files")
        project_bible.refresh_map()
        head_sha = sandbox_git.list_history(limit=1).get("head")
        output = (proc.stdout or "") + (f"\n[stderr]\n{proc.stderr}" if proc.stderr else "")
        res: dict[str, Any] = {
            "exit_code": proc.returncode,
            "duration_ms": duration_ms,
            "git_head": head_sha,
            "output": output[:8000] or "(no output)",
        }
        if proc.returncode == 0:
            if sandbox_git.has_changes_since_bootable():
                b = sandbox_git.mark_bootable("run_python passed")
                if b.get("tag"):
                    res["bootable_tag"] = b["tag"]
        else:
            latest = sandbox_git.get_latest_green_tag() or sandbox_git.get_latest_bootable_tag()
            if latest:
                res["regression_hint"] = (
                    f"Last known-good/bootable build is {latest}. Use sandbox_diff or sandbox_rollback to inspect/recover."
                )
        return res
    except subprocess.TimeoutExpired:
        duration_ms = round((time.perf_counter() - t0) * 1000)
        return {
            "error": f"Execution timed out after {clamped_timeout} seconds.",
            "duration_ms": duration_ms,
            "git_head": sandbox_git.list_history(limit=1).get("head"),
        }
    finally:
        try:
            script_path.unlink(missing_ok=True)
        except Exception:
            pass


def _sandbox_list_sync(subdir: str = "") -> dict[str, Any]:
    root = sandbox_git.get_workspace_dir()
    target = safe_sandbox_path(subdir) if subdir.strip() else root
    if not target.exists() or not target.is_dir():
        raise ValueError(f"Directory not found: {subdir}")
    entries: list[dict[str, Any]] = []
    for item in sorted(target.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower())):
        if item.name in ("_runs", ".git"):
            continue
        rel = item.relative_to(root).as_posix()
        entries.append(
            {
                "name": item.name,
                "path": rel,
                "type": "dir" if item.is_dir() else "file",
                "size_bytes": item.stat().st_size if item.is_file() else None,
            }
        )
    return {"entries": entries}


def _sandbox_read_sync(path: str) -> dict[str, Any]:
    root = sandbox_git.get_workspace_dir()
    target = safe_sandbox_path(path)
    if not target.exists() or not target.is_file():
        raise ValueError(f"File not found: {path}")
    content = target.read_text(encoding="utf-8", errors="replace")
    return {"path": target.relative_to(root).as_posix(), "content": content[:16000]}


def _sandbox_write_sync(path: str, content: str) -> dict[str, Any]:
    if not path.strip():
        raise ValueError("Path cannot be empty.")
    root = sandbox_git.get_workspace_dir()
    target = safe_sandbox_path(path)
    rel = target.relative_to(root).as_posix()
    sandbox_git.pre_modify_checkpoint(rel, content)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(req_content := content, encoding="utf-8")
    if not rel.startswith(".volta/"):
        project_bible.refresh_map()
    post = sandbox_git.post_modify_commit(rel, source="sandbox_write")
    res: dict[str, Any] = {
        "written": rel,
        "bytes": len(content.encode("utf-8")),
        "git_commit": post.get("sha"),
    }
    if target.suffix.lower() in (".html", ".htm"):
        res["preview_url"] = f"/api/sandbox-file/{rel}"
    return res


async def _browse_url_async(url: str) -> dict[str, Any]:
    from playwright.async_api import async_playwright

    safe_url = validate_public_url(url)
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            await page.route(
                "**/*",
                lambda route: route.continue_()
                if route.request.url.startswith(("http://", "https://"))
                else route.abort(),
            )
            await page.goto(safe_url, wait_until="domcontentloaded", timeout=15000)
            title = await page.title()
            text = await page.evaluate("() => document.body ? document.body.innerText : ''")
            return {
                "title": title,
                "url": page.url,
                "text": (text or "").strip()[:10000],
            }
        finally:
            await browser.close()


async def _screenshot_url_async(url: str) -> dict[str, Any]:
    from playwright.async_api import async_playwright

    safe_url = validate_public_url(url)
    shots_dir = sandbox_git.get_workspace_dir() / "screenshots"
    shots_dir.mkdir(parents=True, exist_ok=True)
    filename = f"shot_{uuid.uuid4().hex[:10]}.png"
    out_path = shots_dir / filename

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        try:
            page = await browser.new_page(viewport={"width": 1280, "height": 720})
            await page.route(
                "**/*",
                lambda route: route.continue_()
                if route.request.url.startswith(("http://", "https://"))
                else route.abort(),
            )
            await page.goto(safe_url, wait_until="domcontentloaded", timeout=15000)
            title = await page.title()
            await page.screenshot(path=str(out_path))
            return {
                "title": title,
                "url": page.url,
                "image_url": f"/api/sandbox-file/screenshots/{filename}",
            }
        finally:
            await browser.close()


async def execute_tool(name: str, args: dict[str, Any], python_exe: str) -> dict[str, Any]:
    """Dispatch a single contained tool call and return a JSON-serializable result dict."""
    try:
        if name == "run_python":
            return _run_python_sync(
                str(args.get("code", "")),
                python_exe,
                timeout=int(args.get("timeout", 15)),
            )
        if name == "sandbox_list":
            return _sandbox_list_sync(str(args.get("subdir", "")))
        if name == "sandbox_read":
            return _sandbox_read_sync(str(args.get("path", "")))
        if name == "sandbox_write":
            return _sandbox_write_sync(str(args.get("path", "")), str(args.get("content", "")))
        if name == "sandbox_history":
            return sandbox_git.list_history(limit=int(args.get("limit", 15)))
        if name == "sandbox_diff":
            return sandbox_git.diff_ref(str(args.get("ref", "HEAD~1")), args.get("path"))
        if name == "sandbox_rollback":
            return sandbox_git.rollback(str(args.get("ref", "")))
        if name == "browse_url":
            return await _browse_url_async(str(args.get("url", "")))
        if name == "screenshot_url":
            return await _screenshot_url_async(str(args.get("url", "")))
        return {"error": f"Unknown tool: {name}"}
    except Exception as exc:
        return {"error": str(exc)}
