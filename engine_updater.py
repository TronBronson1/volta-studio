"""One-click Volta (sm_70 / CUDA 12.8) llama.cpp updater for Volta Studio v2.1."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import threading
from collections import deque
from pathlib import Path
from typing import Any, Callable

if getattr(sys, "frozen", False):
    _EXE_DIR = Path(sys.executable).resolve().parent
    VOLTA_ROOT = _EXE_DIR.parent.parent.parent if (_EXE_DIR.parent.name == "dist" and _EXE_DIR.parent.parent.name == "volta-studio") else _EXE_DIR.parent
else:
    VOLTA_ROOT = Path(__file__).resolve().parent.parent

LLAMA_REPO_DIR = VOLTA_ROOT / "llama.cpp"
NVML_INCLUDE_DIR = (
    VOLTA_ROOT / "nvml" / "cuda_nvml_dev-windows-x86_64-12.8.90-archive" / "include"
)
GIT_EXE = shutil.which("git") or r"C:\Program Files\Git\cmd\git.exe"
CMAKE_BIN = r"C:\Program Files\CMake\bin"
CUDA_BIN = r"C:\Program Files\NVIDIA GPU Computing Toolkit\CUDA\v12.8\bin"
VS_VCVARS64 = r"C:\Program Files (x86)\Microsoft Visual Studio\2022\BuildTools\VC\Auxiliary\Build\vcvars64.bat"


def _find_ninja_dir() -> str:
    ninja = shutil.which("ninja")
    if ninja:
        return str(Path(ninja).parent)
    winget_pkgs = Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "WinGet" / "Packages"
    if winget_pkgs.exists():
        found = next(winget_pkgs.rglob("ninja.exe"), None)
        if found:
            return str(found.parent)
    return ""


class EngineUpdater:
    """Handles git pull + incremental sm_70 CMake rebuild of llama.cpp."""

    def __init__(self) -> None:
        self.state: str = "idle"  # idle | updating | done | error
        self.error: str | None = None
        self.logs: deque[str] = deque(maxlen=400)
        self._lock = threading.Lock()

    def get_info(self) -> dict[str, Any]:
        commit = "unknown"
        date = ""
        subject = ""
        if LLAMA_REPO_DIR.exists() and Path(GIT_EXE).exists():
            try:
                commit = subprocess.check_output(
                    [GIT_EXE, "-C", str(LLAMA_REPO_DIR), "rev-parse", "--short", "HEAD"],
                    text=True,
                    timeout=5,
                ).strip()
                meta = subprocess.check_output(
                    [GIT_EXE, "-C", str(LLAMA_REPO_DIR), "log", "-1", "--format=%ci|%s"],
                    text=True,
                    timeout=5,
                ).strip()
                if "|" in meta:
                    date, subject = meta.split("|", 1)
            except Exception as exc:
                subject = f"git info error: {exc}"

        return {
            "commit": commit,
            "date": date,
            "subject": subject,
            "state": self.state,
            "error": self.error,
            "arch": "sm_70",
            "cuda": "12.8",
        }

    def get_logs(self) -> dict[str, Any]:
        return {"state": self.state, "error": self.error, "lines": list(self.logs)}

    def start_update(self, on_before_build_callback: Callable[[], None] | None = None) -> dict[str, Any]:
        with self._lock:
            if self.state == "updating":
                return {"status": "already_updating"}
            self.state = "updating"
            self.error = None
            self.logs.clear()

        thread = threading.Thread(
            target=self._run_update, args=(on_before_build_callback,), daemon=True
        )
        thread.start()
        return {"status": "started"}

    def _run_update(self, on_before_build_callback: Callable[[], None] | None) -> None:
        try:
            if on_before_build_callback:
                self.logs.append("[Updater] Stopping active llama-server.exe before rebuild...")
                on_before_build_callback()

            self.logs.append(f"[Updater] Pulling latest llama.cpp in {LLAMA_REPO_DIR} ...")
            pull_proc = subprocess.Popen(
                [GIT_EXE, "-C", str(LLAMA_REPO_DIR), "pull", "--ff-only"],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            assert pull_proc.stdout is not None
            for line in iter(pull_proc.stdout.readline, ""):
                text = line.rstrip("\r\n")
                if text:
                    self.logs.append(text)
            if pull_proc.wait() != 0:
                raise RuntimeError("git pull --ff-only failed (see build logs).")

            self.logs.append("[Updater] Running incremental sm_70 CMake build...")
            env = os.environ.copy()
            ninja_dir = _find_ninja_dir()
            path_parts = [p for p in [CMAKE_BIN, ninja_dir, CUDA_BIN] if p and Path(p).exists()]
            env["PATH"] = f"{os.pathsep.join(path_parts)}{os.pathsep}{env.get('PATH', '')}"
            if NVML_INCLUDE_DIR.exists():
                env["INCLUDE"] = f"{NVML_INCLUDE_DIR}{os.pathsep}{env.get('INCLUDE', '')}"

            cmd_line = (
                f'call "{VS_VCVARS64}" && cd /d "{LLAMA_REPO_DIR}" '
                f'&& cmake --build build --target llama-server llama-bench llama-cli -j'
            )
            build_proc = subprocess.Popen(
                ["cmd.exe", "/c", cmd_line],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
            )
            assert build_proc.stdout is not None
            for line in iter(build_proc.stdout.readline, ""):
                text = line.rstrip("\r\n")
                if text:
                    self.logs.append(text)

            rc = build_proc.wait()
            if rc != 0:
                raise RuntimeError(f"CMake build failed with exit code {rc}.")

            self.logs.append("[Updater] sm_70 rebuild complete!")
            self.state = "done"
        except Exception as exc:
            self.error = str(exc)
            self.logs.append(f"[Updater ERROR] {exc}")
            self.state = "error"
