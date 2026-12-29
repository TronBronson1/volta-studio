"""Standalone entry point for Volta Studio (supports --headless and --port)."""

from __future__ import annotations

import argparse
import os
import subprocess
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path

import uvicorn

from server import app, load_config


def _is_server_running(port: int) -> bool:
    health_url = f"http://127.0.0.1:{port}/api/status"
    try:
        with urllib.request.urlopen(health_url, timeout=1.0) as resp:
            return resp.status == 200
    except Exception:
        return False


def _launch_browser(url: str) -> None:
    edge = Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Microsoft" / "Edge" / "Application" / "msedge.exe"
    chrome = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Google" / "Chrome" / "Application" / "chrome.exe"

    try:
        if edge.exists():
            subprocess.Popen([str(edge), f"--app={url}"])
        elif chrome.exists():
            subprocess.Popen([str(chrome), f"--app={url}"])
        else:
            webbrowser.open(url)
    except Exception:
        webbrowser.open(url)


def _open_app_window(port: int) -> None:
    url = f"http://localhost:{port}"
    for _ in range(40):
        time.sleep(0.3)
        if _is_server_running(port):
            break
    _launch_browser(url)


def main() -> None:
    cfg = load_config()
    parser = argparse.ArgumentParser(description="Volta Studio Control Room")
    parser.add_argument("--headless", action="store_true", help="Run server without opening a browser window")
    parser.add_argument("--port", type=int, default=int(cfg.get("studio_port", 3000)), help="Port to listen on")
    args = parser.parse_args()

    if _is_server_running(args.port):
        if not args.headless:
            _launch_browser(f"http://localhost:{args.port}")
        print(f"Volta Studio is already running on port {args.port}. Opened app window.")
        return

    if not args.headless:
        threading.Thread(target=_open_app_window, args=(args.port,), daemon=True).start()

    try:
        uvicorn.run(app, host="0.0.0.0", port=args.port, log_level="info")
    except Exception as exc:
        print(f"Volta Studio failed to start: {exc}")
        raise


if __name__ == "__main__":
    main()
