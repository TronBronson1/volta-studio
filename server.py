"""Volta Studio v2.0 — FastAPI backend for sm_70 llama.cpp with Vision, Skills & Contained Tools."""

from __future__ import annotations

import asyncio
import atexit
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from collections import deque
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

import project_bible
import sandbox_git
from engine_updater import EngineUpdater
from harness import RunController
from hf_manager import DownloadManager, list_hf_gguf_files, search_hf_models
from normy_bench import (
    PACKS as NORMY_PACKS,
    NormyRunner,
    get_study_detail,
    grade_study_row,
    list_all_studies,
    run_local_judge,
)
from tools_sandbox import (
    SANDBOX_DIR,
    TOOL_TO_CATEGORY,
    execute_tool,
    get_enabled_tools,
    safe_sandbox_path,
)

IS_FROZEN = getattr(sys, "frozen", False)
BASE_DIR = Path(sys.executable).resolve().parent if IS_FROZEN else Path(__file__).resolve().parent
RESOURCE_DIR = Path(getattr(sys, "_MEIPASS", BASE_DIR))

CONFIG_PATH = BASE_DIR / "config.json"
DATA_DIR = Path.home() / ".volta-studio"
CHATS_DIR = DATA_DIR / "chats"
NOTES_DIR = DATA_DIR / "notes"
BENCHMARKS_PATH = DATA_DIR / "benchmarks.json"
NODES_PATH = DATA_DIR / "nodes.json"
SKILLS_DIR = BASE_DIR / "skills"
STATIC_DIR = RESOURCE_DIR / "static"

DATA_DIR.mkdir(parents=True, exist_ok=True)
CHATS_DIR.mkdir(parents=True, exist_ok=True)
NOTES_DIR.mkdir(parents=True, exist_ok=True)
SKILLS_DIR.mkdir(parents=True, exist_ok=True)

# Seed starter skills on first frozen run
if not any(SKILLS_DIR.glob("*.json")) and (RESOURCE_DIR / "skills").exists():
    for src in (RESOURCE_DIR / "skills").glob("*.json"):
        shutil.copy2(src, SKILLS_DIR / src.name)


def _resolve_python_exe() -> str:
    if not IS_FROZEN:
        return sys.executable
    candidates = [
        BASE_DIR / ".venv" / "Scripts" / "python.exe",
        BASE_DIR.parent.parent / ".venv" / "Scripts" / "python.exe",
        Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Python" / "Python312" / "python.exe",
    ]
    for c in candidates:
        if c.exists():
            return str(c)
    return shutil.which("python") or sys.executable

_DEFAULT_VOLTA_ROOT = (
    BASE_DIR.parent.parent.parent
    if (IS_FROZEN and BASE_DIR.parent.name == "dist" and BASE_DIR.parent.parent.name == "volta-studio")
    else BASE_DIR.parent
)
DEFAULT_CONFIG: dict[str, Any] = {
    "llama_bin_dir": str(_DEFAULT_VOLTA_ROOT / "llama.cpp" / "build" / "bin"),
    "cuda_bin_dir": r"C:\Program Files\NVIDIA GPU Computing Toolkit\CUDA\v12.8\bin",
    "model_dirs": [r"C:\Users\Horta\.lmstudio\models"],
    "studio_port": 3000,
    "llama_port": 8081,
    "default_ctx_size": 32768,
    "default_gpu_layers": 999,
    "default_flash_attn": True,
    "default_cuda_visible_devices": "0",
    "auto_unload_enabled": True,
    "auto_unload_minutes": 15,
}

QUANT_RE = re.compile(
    r"[-_.]((?:IQ|Q)[0-9]+(?:_[A-Z0-9]+)*|F16|BF16|F32|MXFP4)(?=\.gguf$|$)",
    re.IGNORECASE,
)


def load_config() -> dict[str, Any]:
    if CONFIG_PATH.exists():
        with CONFIG_PATH.open("r", encoding="utf-8") as f:
            data = json.load(f)
        return {**DEFAULT_CONFIG, **data}
    return dict(DEFAULT_CONFIG)


def save_config(cfg: dict[str, Any]) -> None:
    with CONFIG_PATH.open("w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)


_init_cfg = load_config()
if _init_cfg.get("workspace_dir"):
    try:
        sandbox_git.set_workspace_dir(_init_cfg["workspace_dir"])
    except Exception:
        pass


def load_skills() -> list[dict[str, Any]]:
    skills: list[dict[str, Any]] = []
    for p in sorted(SKILLS_DIR.glob("*.json")):
        try:
            with p.open("r", encoding="utf-8") as f:
                skills.append(json.load(f))
        except Exception:
            continue
    return skills


class EngineManager:
    """Manages the lifecycle, logs, and health of the child llama-server.exe process."""

    def __init__(self) -> None:
        self.process: subprocess.Popen[str] | None = None
        self.state: str = "idle"  # idle | loading | ready | error
        self.model: dict[str, Any] | None = None
        self.model_caps: dict[str, Any] = {}
        self.params: dict[str, Any] = {}
        self.error: str | None = None
        self.logs: deque[str] = deque(maxlen=300)
        self._lock = threading.Lock()
        self._health_task: asyncio.Task[None] | None = None
        cfg = load_config()
        self.auto_unload_enabled: bool = bool(cfg.get("auto_unload_enabled", True))
        self.auto_unload_minutes: int = int(cfg.get("auto_unload_minutes", 15))
        self.last_activity: float = time.time()

    def touch(self) -> None:
        self.last_activity = time.time()

    def idle_seconds_left(self) -> int | None:
        if not self.auto_unload_enabled or self.state != "ready":
            return None
        remaining = int(self.auto_unload_minutes * 60 - (time.time() - self.last_activity))
        return max(0, remaining)

    def _build_env(
        self,
        cfg: dict[str, Any],
        cuda_visible_devices: str | None = None,
        disable_cuda_graphs: bool = False,
    ) -> dict[str, str]:
        env = os.environ.copy()
        cuda_bin = cfg.get("cuda_bin_dir", "")
        if cuda_bin and Path(cuda_bin).exists():
            env["PATH"] = f"{cuda_bin}{os.pathsep}{env.get('PATH', '')}"
        devices = (
            cuda_visible_devices
            if cuda_visible_devices is not None
            else cfg.get("default_cuda_visible_devices", "0")
        )
        dev_str = str(devices).strip()
        if not dev_str or dev_str.lower() == "all":
            env.pop("CUDA_VISIBLE_DEVICES", None)
        else:
            env["CUDA_VISIBLE_DEVICES"] = dev_str
        if disable_cuda_graphs:
            env["GGML_CUDA_DISABLE_GRAPHS"] = "1"
        else:
            env.pop("GGML_CUDA_DISABLE_GRAPHS", None)
        return env

    def _stream_reader(self, proc: subprocess.Popen[str]) -> None:
        if proc.stdout is None:
            return
        try:
            for line in iter(proc.stdout.readline, ""):
                text = line.rstrip("\r\n")
                if text:
                    self.logs.append(text)
        except Exception:
            pass

    def stop(self) -> None:
        with self._lock:
            if self._health_task and not self._health_task.done():
                self._health_task.cancel()
            self._health_task = None
            if self.process is not None:
                if self.process.poll() is None:
                    self.logs.append("[Volta Studio] Stopping llama-server.exe...")
                    self.process.terminate()
                    try:
                        self.process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        self.process.kill()
                        self.process.wait(timeout=3)
                self.process = None
            self.state = "idle"
            self.model = None
            self.model_caps = {}
            self.params = {}
            self.error = None

    async def start(self, req: "LoadRequest", cfg: dict[str, Any]) -> None:
        self.stop()

        bin_dir = Path(cfg["llama_bin_dir"])
        server_exe = bin_dir / "llama-server.exe"
        if not server_exe.exists():
            raise HTTPException(status_code=500, detail=f"llama-server.exe not found at {server_exe}")

        model_path = Path(req.model_path)
        if not model_path.exists():
            raise HTTPException(status_code=404, detail=f"Model not found: {model_path}")

        llama_port = int(cfg["llama_port"])
        kv_type = (req.kv_cache_type or "q8_0").strip().lower()
        effective_fa = True if kv_type != "f16" else bool(req.flash_attn)
        cmd = [
            str(server_exe),
            "-m",
            str(model_path),
            "--host",
            "127.0.0.1",
            "--port",
            str(llama_port),
            "--ctx-size",
            str(req.ctx_size),
            "-np",
            str(max(1, req.parallel_slots)),
            "-ngl",
            str(req.gpu_layers),
            "--split-mode",
            req.split_mode,
            "-ctk",
            kv_type,
            "-ctv",
            kv_type,
            "--flash-attn",
            "on" if effective_fa else "off",
            "--jinja",
        ]

        if req.n_cpu_moe > 0:
            cmd.extend(["-ncmoe", str(req.n_cpu_moe)])
        if req.cache_reuse > 0:
            cmd.extend(["--cache-reuse", str(req.cache_reuse)])
        if req.tensor_split and req.tensor_split.strip():
            cmd.extend(["-ts", req.tensor_split.strip()])

        if req.use_mmproj and req.mmproj_path:
            mmproj_p = Path(req.mmproj_path)
            if mmproj_p.exists():
                cmd.extend(["--mmproj", str(mmproj_p)])

        if req.spec_type and req.spec_type != "none":
            cmd.extend(
                [
                    "--spec-type",
                    req.spec_type,
                    "--spec-draft-n-max",
                    str(max(1, req.spec_draft_n_max)),
                    "--spec-draft-p-min",
                    str(req.spec_draft_p_min),
                ]
            )
            if req.draft_model_path:
                draft_p = Path(req.draft_model_path)
                if draft_p.exists():
                    cmd.extend(["--spec-draft-model", str(draft_p), "--spec-draft-ngl", "99"])

        disable_graphs = bool(req.disable_cuda_graphs or req.n_cpu_moe > 0)
        with self._lock:
            self.logs.clear()
            self.logs.append(f"[Volta Studio] Launching: {' '.join(cmd)}")
            env = self._build_env(cfg, req.cuda_visible_devices, disable_cuda_graphs=disable_graphs)
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            self.process = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                env=env,
                cwd=str(bin_dir),
                creationflags=creationflags,
            )
            self.state = "loading"
            self.model = {
                "name": model_path.name,
                "path": str(model_path),
                "mmproj_path": req.mmproj_path if req.use_mmproj else None,
            }
            self.model_caps = {}
            self.params = {
                "ctx_size": req.ctx_size,
                "gpu_layers": req.gpu_layers,
                "split_mode": req.split_mode,
                "kv_cache_type": kv_type,
                "n_cpu_moe": req.n_cpu_moe,
                "parallel_slots": req.parallel_slots,
                "cache_reuse": req.cache_reuse,
                "tensor_split": req.tensor_split,
                "disable_cuda_graphs": disable_graphs,
                "spec_type": req.spec_type,
                "spec_draft_n_max": req.spec_draft_n_max,
                "flash_attn": effective_fa,
                "use_mmproj": req.use_mmproj,
                "cuda_visible_devices": env.get("CUDA_VISIBLE_DEVICES", "all"),
            }
            self.error = None
            self.touch()

            reader = threading.Thread(target=self._stream_reader, args=(self.process,), daemon=True)
            reader.start()
            self._health_task = asyncio.create_task(self._poll_health(llama_port, self.process))

    async def _poll_health(self, port: int, proc: subprocess.Popen[str]) -> None:
        url = f"http://127.0.0.1:{port}/health"
        async with httpx.AsyncClient(timeout=2.0) as client:
            while True:
                await asyncio.sleep(0.6)
                if self.process is not proc:
                    return
                exit_code = proc.poll()
                if exit_code is not None:
                    self.state = "error"
                    tail = " | ".join(list(self.logs)[-6:])
                    self.error = f"llama-server exited with code {exit_code}. {tail}"
                    return
                try:
                    resp = await client.get(url)
                    if resp.status_code == 200:
                        data = resp.json()
                        if data.get("status") == "ok":
                            self.state = "ready"
                            self.error = None
                            try:
                                props_resp = await client.get(f"http://127.0.0.1:{port}/props")
                                if props_resp.status_code == 200:
                                    props = props_resp.json()
                                    if isinstance(props.get("chat_template_caps"), dict):
                                        self.model_caps = props["chat_template_caps"]
                            except Exception:
                                pass
                            return
                except Exception:
                    pass


engine = EngineManager()
downloads = DownloadManager()
updater = EngineUpdater()
normy = NormyRunner(DATA_DIR / "normy_studies")
pending_approvals: dict[str, dict[str, Any]] = {}
atexit.register(engine.stop)


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    async def _idle_watchdog() -> None:
        while True:
            await asyncio.sleep(15)
            try:
                if (
                    engine.auto_unload_enabled
                    and engine.state == "ready"
                    and not normy.get_active().get("running")
                    and engine.idle_seconds_left() == 0
                ):
                    engine.logs.append("[Volta Studio] Idle timeout reached. Auto-unloading model...")
                    engine.stop()
            except Exception:
                pass

    watchdog = asyncio.create_task(_idle_watchdog())
    try:
        yield
    finally:
        watchdog.cancel()
        engine.stop()


app = FastAPI(title="Volta Studio", version="2.2.0", lifespan=lifespan)

DEFAULT_NODES: list[dict[str, Any]] = [
    {
        "id": "local",
        "name": "PC2 (This Rig — V100S)",
        "url": "local",
        "description": "Local Volta Studio instance",
    },
    {
        "id": "xeon-server",
        "name": "Xeon Server (6x V100S + 5060 Ti)",
        "url": "http://192.168.1.100:3000",
        "description": "Set LAN IP once Xeon server is online",
    },
    {
        "id": "pc1-3080",
        "name": "PC1 (RTX 3080 10GB)",
        "url": "http://192.168.1.101:3000",
        "description": "Set LAN IP for PC1",
    },
]

PROXY_PREFIXES = (
    "/api/gpu",
    "/api/models",
    "/api/status",
    "/api/load",
    "/api/unload",
    "/api/logs",
    "/api/chat/stream",
    "/api/bench",
    "/api/benchmarks",
    "/api/normy",
    "/api/engine",
    "/api/hf",
    "/api/config",
)


def load_nodes() -> list[dict[str, Any]]:
    if NODES_PATH.exists():
        try:
            with NODES_PATH.open("r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, list) and data:
                return data
        except Exception:
            pass
    save_nodes(DEFAULT_NODES)
    return list(DEFAULT_NODES)


def save_nodes(nodes: list[dict[str, Any]]) -> None:
    with NODES_PATH.open("w", encoding="utf-8") as f:
        json.dump(nodes, f, indent=2)


@app.middleware("http")
async def node_proxy_middleware(request: Request, call_next: Any) -> Response:
    node_id = (request.headers.get("x-volta-node") or "").strip()
    path = request.url.path
    if not node_id or node_id == "local" or not any(path.startswith(p) for p in PROXY_PREFIXES):
        return await call_next(request)

    nodes = {n["id"]: n for n in load_nodes()}
    target = nodes.get(node_id)
    if not target or target.get("url") == "local":
        return await call_next(request)

    base_url = str(target["url"]).rstrip("/")
    query = f"?{request.url.query}" if request.url.query else ""
    dest_url = f"{base_url}{path}{query}"

    fwd_headers = {
        k: v
        for k, v in request.headers.items()
        if k.lower() not in ("host", "x-volta-node", "content-length")
    }
    body = await request.body()

    if path == "/api/chat/stream":
        client = httpx.AsyncClient(timeout=None)
        try:
            req = client.build_request(
                request.method, dest_url, headers=fwd_headers, content=body
            )
            resp = await client.send(req, stream=True)
        except Exception as exc:
            await client.aclose()
            return JSONResponse(status_code=502, content={"detail": f"Remote rig unreachable: {exc}"})

        async def stream_gen() -> AsyncIterator[bytes]:
            try:
                async for chunk in resp.aiter_bytes():
                    yield chunk
            finally:
                await resp.aclose()
                await client.aclose()

        return StreamingResponse(
            stream_gen(),
            status_code=resp.status_code,
            media_type="text/event-stream",
        )

    try:
        async with httpx.AsyncClient(timeout=300.0) as client:
            resp = await client.request(
                request.method, dest_url, headers=fwd_headers, content=body
            )
        return Response(
            content=resp.content,
            status_code=resp.status_code,
            media_type=resp.headers.get("content-type", "application/json"),
        )
    except Exception as exc:
        return JSONResponse(status_code=502, content={"detail": f"Remote rig unreachable: {exc}"})


class AutoUnloadUpdate(BaseModel):
    enabled: bool
    minutes: int = 15


class LoadRequest(BaseModel):
    model_path: str
    ctx_size: int = 32768
    gpu_layers: int = 999
    split_mode: str = "layer"
    flash_attn: bool = True
    use_mmproj: bool = False
    mmproj_path: str | None = None
    cuda_visible_devices: str | None = None
    spec_type: str = "none"
    draft_model_path: str | None = None
    kv_cache_type: str = "q8_0"
    n_cpu_moe: int = 0
    disable_cuda_graphs: bool = False
    cache_reuse: int = 256
    parallel_slots: int = 1
    tensor_split: str = ""
    spec_draft_n_max: int = 3
    spec_draft_p_min: float = 0.0


class NodeUpsertRequest(BaseModel):
    id: str | None = None
    name: str
    url: str
    description: str = ""


class ConfigUpdate(BaseModel):
    model_dirs: list[str] | None = None
    default_ctx_size: int | None = None
    default_gpu_layers: int | None = None
    default_flash_attn: bool | None = None
    default_cuda_visible_devices: str | None = None


class ChatMessage(BaseModel):
    role: str
    content: str
    images: list[str] | None = None
    files: list[dict[str, Any]] | None = None
    reasoning: str | None = None
    stats: dict[str, Any] | None = None


class SandboxUploadRequest(BaseModel):
    filename: str
    content: str


class SandboxCheckpointRequest(BaseModel):
    reason: str = "manual checkpoint"
    mark_green: bool = False


class SandboxRollbackRequest(BaseModel):
    ref: str


class SandboxOpenExplorerRequest(BaseModel):
    path: str | None = None


class BibleHandoverRequest(BaseModel):
    handover: str = ""


class WorkspaceUpdateRequest(BaseModel):
    path: str | None = None


class ChatStreamRequest(BaseModel):
    messages: list[ChatMessage]
    temperature: float = 0.7
    max_tokens: int = 2048
    system_prompt: str | None = None
    session_notes: str | None = None
    think_mode: str = "auto"
    reasoning_effort: str = "default"
    tool_modes: dict[str, str] = Field(default_factory=dict)
    active_skills: list[str] = Field(default_factory=list)
    max_tool_calls: int = 40


class CompactRequest(BaseModel):
    chat_id: str | None = None
    messages: list[ChatMessage]
    existing_notes: str = ""
    keep_recent: int = 4


class NotesSaveRequest(BaseModel):
    notes: str = ""


class ToolApproveRequest(BaseModel):
    call_id: str
    approved: bool


class ChatSaveRequest(BaseModel):
    id: str | None = None
    title: str = "New Chat"
    model_name: str | None = None
    workspace_dir: str | None = None
    last_git_head: str | None = None
    max_tool_calls: int | None = None
    messages: list[dict[str, Any]] = Field(default_factory=list)


class BenchRequest(BaseModel):
    model_path: str
    gpu_layers: int = 99
    flash_attn: bool = True
    prompt_tokens: int = 512
    gen_tokens: int = 128


class HfDownloadRequest(BaseModel):
    repo_id: str
    filename: str


class NormyRunRequest(BaseModel):
    pack_id: str = "hard-mode"
    think_mode: str = "auto"
    name: str | None = None


class NormyGradeRequest(BaseModel):
    row_index: int
    grade: int
    note: str = ""


class NormyJudgeEvalRequest(BaseModel):
    prompt: str
    rubric: str
    reference: str = ""
    near: str = ""
    answer: str


class NormyJudgeStudyRequest(BaseModel):
    row_index: int | None = None
    judge_node_id: str = "local"
    only_pending: bool = True


def _parse_float(val: str) -> float | None:
    v = val.strip()
    if not v or v.lower() in {"[n/a]", "n/a", "[not supported]"}:
        return None
    try:
        return float(v)
    except ValueError:
        return None


@app.get("/api/gpu")
def get_gpu_telemetry() -> dict[str, Any]:
    cmd = [
        "nvidia-smi",
        "--query-gpu=index,name,driver_version,temperature.gpu,power.draw,power.limit,memory.used,memory.total,utilization.gpu",
        "--format=csv,noheader,nounits",
    ]
    try:
        out = subprocess.check_output(cmd, text=True, stderr=subprocess.STDOUT, timeout=5)
    except Exception as exc:
        return {"gpus": [], "error": str(exc)}

    gpus: list[dict[str, Any]] = []
    for line in out.strip().splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 9:
            continue
        gpus.append(
            {
                "index": int(parts[0]),
                "name": parts[1],
                "driver_version": parts[2],
                "temp_c": _parse_float(parts[3]),
                "power_w": _parse_float(parts[4]),
                "power_limit_w": _parse_float(parts[5]),
                "vram_used_mb": _parse_float(parts[6]),
                "vram_total_mb": _parse_float(parts[7]),
                "util_pct": _parse_float(parts[8]),
            }
        )
    return {"gpus": gpus}


@app.get("/api/models")
def list_models() -> dict[str, Any]:
    cfg = load_config()
    models: list[dict[str, Any]] = []
    seen: set[str] = set()

    for raw_dir in cfg.get("model_dirs", []):
        root = Path(raw_dir)
        if not root.exists():
            continue
        dir_ggufs = list(root.rglob("*.gguf"))
        mmproj_by_parent: dict[Path, list[Path]] = {}
        for p in dir_ggufs:
            if p.name.lower().startswith("mmproj"):
                mmproj_by_parent.setdefault(p.parent, []).append(p)

        for p in dir_ggufs:
            if p.name.lower().startswith("mmproj"):
                continue
            resolved = str(p.resolve())
            if resolved in seen:
                continue
            seen.add(resolved)

            stat = p.stat()
            quant_match = QUANT_RE.search(p.name)
            quant = quant_match.group(1).upper() if quant_match else "UNKNOWN"
            siblings = mmproj_by_parent.get(p.parent, [])
            mmproj_path = str(siblings[0]) if siblings else None

            try:
                rel = str(p.relative_to(root))
            except ValueError:
                rel = p.name

            models.append(
                {
                    "name": p.stem,
                    "filename": p.name,
                    "relative_path": rel,
                    "path": str(p),
                    "folder": p.parent.name,
                    "size_gb": round(stat.st_size / (1024**3), 2),
                    "quant": quant,
                    "mmproj_path": mmproj_path,
                    "is_draft": ("dflash" in p.name.lower() or "draft" in p.name.lower()),
                }
            )

    models.sort(key=lambda m: m["name"].lower())
    return {"models": models}


@app.get("/api/config")
def get_config() -> dict[str, Any]:
    return load_config()


@app.post("/api/config")
def update_config(update: ConfigUpdate) -> dict[str, Any]:
    cfg = load_config()
    if update.model_dirs is not None:
        cfg["model_dirs"] = [d.strip() for d in update.model_dirs if d.strip()]
    if update.default_ctx_size is not None:
        cfg["default_ctx_size"] = update.default_ctx_size
    if update.default_gpu_layers is not None:
        cfg["default_gpu_layers"] = update.default_gpu_layers
    if update.default_flash_attn is not None:
        cfg["default_flash_attn"] = update.default_flash_attn
    if update.default_cuda_visible_devices is not None:
        cfg["default_cuda_visible_devices"] = update.default_cuda_visible_devices
    save_config(cfg)
    return cfg


@app.get("/api/status")
def get_status() -> dict[str, Any]:
    cfg = load_config()
    return {
        "state": engine.state,
        "model": engine.model,
        "model_caps": engine.model_caps,
        "params": engine.params,
        "error": engine.error,
        "llama_port": cfg["llama_port"],
        "auto_unload_enabled": engine.auto_unload_enabled,
        "auto_unload_minutes": engine.auto_unload_minutes,
        "idle_seconds_left": engine.idle_seconds_left(),
    }


@app.post("/api/engine/auto-unload")
def set_auto_unload(req: AutoUnloadUpdate) -> dict[str, Any]:
    engine.auto_unload_enabled = bool(req.enabled)
    engine.auto_unload_minutes = max(1, int(req.minutes))
    engine.touch()
    cfg = load_config()
    cfg["auto_unload_enabled"] = engine.auto_unload_enabled
    cfg["auto_unload_minutes"] = engine.auto_unload_minutes
    save_config(cfg)
    return {
        "auto_unload_enabled": engine.auto_unload_enabled,
        "auto_unload_minutes": engine.auto_unload_minutes,
        "idle_seconds_left": engine.idle_seconds_left(),
    }


@app.post("/api/load")
async def load_model(req: LoadRequest) -> dict[str, Any]:
    cfg = load_config()
    await engine.start(req, cfg)
    return {"status": "loading", "model": engine.model}


@app.post("/api/unload")
def unload_model() -> dict[str, Any]:
    engine.stop()
    return {"status": "idle"}


@app.get("/api/logs")
def get_logs() -> dict[str, Any]:
    return {"lines": list(engine.logs)}


@app.get("/api/skills")
def get_skills() -> dict[str, Any]:
    return {"skills": load_skills()}


@app.get("/api/sandbox")
def get_sandbox_files() -> dict[str, Any]:
    root = sandbox_git.get_workspace_dir()
    items: list[dict[str, Any]] = []
    for p in sorted(root.rglob("*")):
        if "_runs" in p.parts or ".git" in p.parts:
            continue
        if p.is_file():
            rel = p.relative_to(root).as_posix()
            items.append(
                {
                    "path": rel,
                    "size_bytes": p.stat().st_size,
                    "url": f"/api/sandbox-file/{rel}",
                }
            )
    return {"files": items}


@app.get("/api/sandbox-file/{file_path:path}")
def get_sandbox_file(file_path: str) -> FileResponse:
    try:
        target = safe_sandbox_path(file_path)
    except ValueError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    if not target.exists() or not target.is_file():
        raise HTTPException(status_code=404, detail="Sandbox file not found")
    return FileResponse(str(target))


@app.post("/api/sandbox/upload")
def upload_sandbox_file(req: SandboxUploadRequest) -> dict[str, Any]:
    raw_name = Path(req.filename.strip()).name or "attached.txt"
    try:
        target = safe_sandbox_path(raw_name)
    except ValueError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    root = sandbox_git.get_workspace_dir()
    rel = target.relative_to(root).as_posix()
    sandbox_git.pre_modify_checkpoint(rel, req.content)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(req.content, encoding="utf-8")
    if not rel.startswith(".volta/"):
        project_bible.refresh_map()
    post = sandbox_git.post_modify_commit(rel, source="user_upload")
    preview_url = f"/api/sandbox-file/{rel}" if target.suffix.lower() in (".html", ".htm") else None
    return {
        "name": raw_name,
        "path": rel,
        "bytes": len(req.content.encode("utf-8")),
        "preview_url": preview_url,
        "git_commit": post.get("sha"),
    }


@app.get("/api/sandbox/history")
def get_sandbox_history(limit: int = 25) -> dict[str, Any]:
    return sandbox_git.list_history(limit=limit)


@app.post("/api/sandbox/checkpoint")
def create_sandbox_checkpoint(req: SandboxCheckpointRequest) -> dict[str, Any]:
    if req.mark_green:
        return sandbox_git.mark_known_good(req.reason)
    return sandbox_git.checkpoint(req.reason)


@app.post("/api/sandbox/rollback")
def rollback_sandbox(req: SandboxRollbackRequest) -> dict[str, Any]:
    try:
        return sandbox_git.rollback(req.ref)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/sandbox/clean")
def clean_sandbox() -> dict[str, Any]:
    return sandbox_git.clean_workspace()


@app.get("/api/sandbox/diff")
def diff_sandbox(ref: str = "HEAD~1", path: str | None = None) -> dict[str, Any]:
    try:
        return sandbox_git.diff_ref(ref, path)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/sandbox/open-explorer")
def open_sandbox_explorer(req: SandboxOpenExplorerRequest) -> dict[str, Any]:
    target = sandbox_git.get_workspace_dir()
    if req.path and req.path.strip():
        try:
            candidate = safe_sandbox_path(req.path.strip())
        except ValueError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        if candidate.exists():
            target = candidate
    if sys.platform == "win32":
        if target.is_file():
            subprocess.Popen(["explorer", "/select,", str(target)])
        else:
            subprocess.Popen(["explorer", str(target)])
    return {"opened": str(target)}


@app.get("/api/workspace")
def get_workspace() -> dict[str, Any]:
    return {
        "workspace_dir": str(sandbox_git.get_workspace_dir()),
        "default_dir": str(sandbox_git.DEFAULT_SANDBOX_DIR),
    }


@app.post("/api/workspace")
def set_workspace(req: WorkspaceUpdateRequest) -> dict[str, Any]:
    try:
        target = sandbox_git.set_workspace_dir(req.path)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    cfg = load_config()
    cfg["workspace_dir"] = str(target)
    save_config(cfg)
    project_bible.refresh_map()
    return {"workspace_dir": str(target)}


@app.post("/api/workspace/browse")
def browse_workspace() -> dict[str, Any]:
    if sys.platform != "win32":
        return {"path": None}
    current = str(sandbox_git.get_workspace_dir()).replace("'", "''")
    ps_cmd = (
        "Add-Type -AssemblyName System.Windows.Forms; "
        "$f = New-Object System.Windows.Forms.FolderBrowserDialog; "
        "$f.Description = 'Select Volta Studio Working Directory'; "
        f"$f.SelectedPath = '{current}'; "
        "if ($f.ShowDialog() -eq 'OK') { Write-Output $f.SelectedPath }"
    )
    proc = subprocess.run(
        ["powershell", "-NoProfile", "-STA", "-Command", ps_cmd],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    selected = (proc.stdout or "").strip() or None
    return {"path": selected}


@app.get("/api/sandbox/bible")
def get_sandbox_bible() -> dict[str, Any]:
    return project_bible.read_bible()


@app.post("/api/sandbox/bible/refresh")
def refresh_sandbox_bible() -> dict[str, Any]:
    return project_bible.refresh_map()


@app.post("/api/sandbox/bible/handover")
def save_sandbox_handover(req: BibleHandoverRequest) -> dict[str, Any]:
    return project_bible.write_handover(req.handover)


@app.post("/api/tools/approve")
def approve_tool(req: ToolApproveRequest) -> dict[str, Any]:
    entry = pending_approvals.get(req.call_id)
    if not entry:
        raise HTTPException(status_code=404, detail="Pending tool call not found or already resolved")
    entry["approved"] = req.approved
    entry["event"].set()
    return {"call_id": req.call_id, "approved": req.approved}


def _format_openai_message(m: ChatMessage) -> dict[str, Any]:
    text = m.content or ""
    if m.files:
        file_blocks: list[str] = []
        for f in m.files:
            fname = str(f.get("name") or "file.txt")
            fpath = str(f.get("path") or fname)
            fcontent = str(f.get("content") or "")
            file_blocks.append(
                f"[Attached File: {fname} | Saved in sandbox at: {fpath}]\n```\n{fcontent}\n```"
            )
        joined = "\n\n".join(file_blocks)
        text = f"{text}\n\n{joined}".strip() if text else joined

    if m.images:
        parts: list[dict[str, Any]] = [{"type": "text", "text": text or " "}]
        for img in m.images:
            parts.append({"type": "image_url", "image_url": {"url": img}})
        return {"role": m.role, "content": parts}
    return {"role": m.role, "content": text}


@app.post("/api/chat/stream")
async def chat_stream(req: ChatStreamRequest) -> StreamingResponse:
    if engine.state != "ready":
        raise HTTPException(status_code=400, detail="No model is currently ready. Load a model first.")
    engine.touch()

    cfg = load_config()
    llama_url = f"http://127.0.0.1:{cfg['llama_port']}/v1/chat/completions"

    skill_prompts: list[str] = []
    if req.active_skills:
        skill_map = {s["id"]: s for s in load_skills() if "id" in s}
        for sid in req.active_skills:
            if sid in skill_map and skill_map[sid].get("prompt"):
                skill_prompts.append(f"[{skill_map[sid]['name']}] {skill_map[sid]['prompt']}")

    system_parts = []
    if req.system_prompt and req.system_prompt.strip():
        system_parts.append(req.system_prompt.strip())
    if req.session_notes and req.session_notes.strip():
        system_parts.append(f"[Session Memory Notes — Prior Compacted Context]\n{req.session_notes.strip()}")
    if skill_prompts:
        system_parts.append("\n".join(skill_prompts))
    if req.tool_modes.get("sandbox_files", "off") != "off":
        hist = sandbox_git.list_history(limit=1)
        if hist.get("head"):
            system_parts.append(
                f"[Sandbox Git Safety Net] HEAD={hist['head']}, latest_green={hist.get('latest_green') or 'none'}. "
                "Pre-edit checkpoints are automatic; use sandbox_history, sandbox_diff, or sandbox_rollback if needed."
            )
        system_parts.append(project_bible.system_pointer())

    messages: list[dict[str, Any]] = []
    if system_parts:
        messages.append({"role": "system", "content": "\n\n".join(system_parts)})
    for m in req.messages:
        messages.append(_format_openai_message(m))

    tools = get_enabled_tools(req.tool_modes)

    async def event_generator() -> AsyncIterator[str]:
        t_start = time.perf_counter()
        t_first_token: float | None = None
        total_completion_tokens = 0
        cumulative_prompt_tokens = 0
        last_prompt_tokens = 0
        last_total_tokens = 0
        rounds_telemetry: list[dict[str, Any]] = []
        final_timings: dict[str, Any] | None = None
        controller = RunController(hard_cap=req.max_tool_calls)
        budget_exhausted_report = False

        try:
            async with httpx.AsyncClient(timeout=None) as client:
                for _round in range(controller.hard_cap):
                    t_round = time.perf_counter()
                    payload: dict[str, Any] = {
                        "messages": messages,
                        "temperature": req.temperature,
                        "max_tokens": req.max_tokens,
                        "stream": True,
                        "stream_options": {"include_usage": True},
                    }
                    if tools:
                        payload["tools"] = tools
                    if req.think_mode == "off":
                        payload["reasoning_effort"] = "none"
                    else:
                        if req.think_mode == "on":
                            payload["chat_template_kwargs"] = {"enable_thinking": True}
                        if req.reasoning_effort and req.reasoning_effort != "default":
                            payload["reasoning_effort"] = req.reasoning_effort

                    assistant_content = ""
                    tool_calls_acc: dict[int, dict[str, Any]] = {}
                    round_tokens = 0
                    round_usage: dict[str, Any] | None = None
                    runaway_aborted = False

                    async with client.stream("POST", llama_url, json=payload) as resp:
                        if resp.status_code != 200:
                            body = await resp.aread()
                            err_msg = body.decode("utf-8", errors="replace")
                            yield f"data: {json.dumps({'type': 'error', 'error': err_msg})}\n\n"
                            return

                        async for raw_line in resp.aiter_lines():
                            if not raw_line or not raw_line.startswith("data: "):
                                continue
                            data_str = raw_line[6:].strip()
                            if data_str == "[DONE]":
                                break
                            try:
                                chunk = json.loads(data_str)
                            except json.JSONDecodeError:
                                continue

                            if chunk.get("usage"):
                                round_usage = chunk["usage"]
                            if chunk.get("timings"):
                                final_timings = chunk["timings"]

                            choices = chunk.get("choices") or []
                            if not choices:
                                continue
                            delta = choices[0].get("delta") or {}

                            content = delta.get("content") or ""
                            reasoning = delta.get("reasoning_content") or ""
                            if content or reasoning:
                                if t_first_token is None:
                                    t_first_token = time.perf_counter()
                                round_tokens += 1
                                assistant_content += content
                                yield f"data: {json.dumps({'type': 'delta', 'content': content, 'reasoning': reasoning})}\n\n"
                                if round_tokens >= controller.max_turn_tokens and not tool_calls_acc:
                                    runaway_aborted = True
                                    yield f"data: {json.dumps({'type': 'harness', 'kind': 'runaway_turn', 'message': f'Interrupted runaway turn ({round_tokens} tokens without a tool call).'})}\n\n"
                                    break

                            for tc in delta.get("tool_calls") or []:
                                idx = tc.get("index", 0)
                                entry = tool_calls_acc.setdefault(
                                    idx,
                                    {
                                        "id": tc.get("id") or f"call_{uuid.uuid4().hex[:8]}",
                                        "type": "function",
                                        "function": {"name": "", "arguments": ""},
                                    },
                                )
                                if tc.get("id"):
                                    entry["id"] = tc["id"]
                                fn = tc.get("function") or {}
                                if fn.get("name"):
                                    entry["function"]["name"] += fn["name"]
                                if fn.get("arguments"):
                                    entry["function"]["arguments"] += fn["arguments"]

                    round_comp = (round_usage or {}).get("completion_tokens") or round_tokens
                    total_completion_tokens += round_comp
                    round_prompt = int((round_usage or {}).get("prompt_tokens") or 0)
                    cumulative_prompt_tokens += round_prompt
                    if round_usage:
                        if round_usage.get("prompt_tokens") is not None:
                            last_prompt_tokens = int(round_usage["prompt_tokens"])
                        if round_usage.get("total_tokens") is not None:
                            last_total_tokens = int(round_usage["total_tokens"])
                    rounds_telemetry.append(
                        {
                            "round": _round + 1,
                            "prompt_tokens": round_prompt,
                            "completion_tokens": round_comp,
                            "duration_ms": round((time.perf_counter() - t_round) * 1000),
                        }
                    )

                    if runaway_aborted or not tool_calls_acc:
                        break

                    ordered_calls = [tool_calls_acc[k] for k in sorted(tool_calls_acc)]
                    messages.append(
                        {
                            "role": "assistant",
                            "content": assistant_content or "",
                            "tool_calls": ordered_calls,
                        }
                    )

                    stop_loop = False
                    for tc in ordered_calls:
                        if not controller.can_dispatch_more():
                            allowed, b_evt = controller.check_block_boundary()
                            if b_evt:
                                yield f"data: {json.dumps({'type': 'harness', 'kind': b_evt['kind'], 'message': b_evt['message']})}\n\n"
                                if b_evt.get("system_injection"):
                                    messages.append({"role": "system", "content": b_evt["system_injection"]})
                            if not allowed:
                                stop_loop = True
                                budget_exhausted_report = True
                                break

                        call_id = tc["id"]
                        fn_name = tc["function"]["name"]
                        raw_args = tc["function"]["arguments"]
                        try:
                            parsed_args = json.loads(raw_args) if raw_args else {}
                        except json.JSONDecodeError:
                            parsed_args = {"_raw": raw_args}

                        cat = TOOL_TO_CATEGORY.get(fn_name, "")
                        mode = req.tool_modes.get(cat, "off")
                        requires_approval = mode == "ask"

                        yield f"data: {json.dumps({'type': 'tool_call', 'call_id': call_id, 'name': fn_name, 'arguments': parsed_args, 'requires_approval': requires_approval})}\n\n"

                        if mode == "off":
                            result: dict[str, Any] = {"error": f"Tool '{fn_name}' is turned off."}
                        elif requires_approval:
                            evt = asyncio.Event()
                            pending_approvals[call_id] = {"event": evt, "approved": False}
                            try:
                                await asyncio.wait_for(evt.wait(), timeout=120.0)
                                approved = pending_approvals[call_id]["approved"]
                            except asyncio.TimeoutError:
                                approved = False
                            finally:
                                pending_approvals.pop(call_id, None)

                            if approved:
                                result = await execute_tool(fn_name, parsed_args, _resolve_python_exe())
                            else:
                                result = {"denied": True, "reason": "User denied or approval timed out."}
                        else:
                            result = await execute_tool(fn_name, parsed_args, _resolve_python_exe())

                        yield f"data: {json.dumps({'type': 'tool_result', 'call_id': call_id, 'name': fn_name, 'result': result, 'image_url': result.get('image_url'), 'preview_url': result.get('preview_url')})}\n\n"

                        messages.append(
                            {
                                "role": "tool",
                                "tool_call_id": call_id,
                                "content": json.dumps(result),
                            }
                        )

                        directive = controller.record_tool_result(fn_name, parsed_args, result)
                        if directive:
                            yield f"data: {json.dumps({'type': 'harness', 'kind': directive['kind'], 'message': directive['message']})}\n\n"
                            messages.append({"role": "system", "content": directive["system_injection"]})

                    if stop_loop:
                        break
                    if controller.dispatched >= controller.allowance:
                        allowed, b_evt = controller.check_block_boundary()
                        if b_evt:
                            yield f"data: {json.dumps({'type': 'harness', 'kind': b_evt['kind'], 'message': b_evt['message']})}\n\n"
                            if b_evt.get("system_injection"):
                                messages.append({"role": "system", "content": b_evt["system_injection"]})
                        if not allowed:
                            budget_exhausted_report = True
                            break

                if budget_exhausted_report:
                    t_round = time.perf_counter()
                    messages.append(
                        {
                            "role": "system",
                            "content": "[HARNESS] Tool call budget reached. Do not call any tools. Write a concise final report summarizing what changed, test results, and what remains.",
                        }
                    )
                    rep_payload: dict[str, Any] = {
                        "messages": messages,
                        "temperature": req.temperature,
                        "max_tokens": min(req.max_tokens, 2048),
                        "stream": True,
                        "stream_options": {"include_usage": True},
                    }
                    if req.think_mode == "off":
                        rep_payload["reasoning_effort"] = "none"
                    else:
                        if req.think_mode == "on":
                            rep_payload["chat_template_kwargs"] = {"enable_thinking": True}
                        if req.reasoning_effort and req.reasoning_effort != "default":
                            rep_payload["reasoning_effort"] = req.reasoning_effort

                    rep_tokens = 0
                    rep_usage: dict[str, Any] | None = None
                    async with client.stream("POST", llama_url, json=rep_payload) as resp:
                        if resp.status_code == 200:
                            async for raw_line in resp.aiter_lines():
                                if not raw_line or not raw_line.startswith("data: "):
                                    continue
                                data_str = raw_line[6:].strip()
                                if data_str == "[DONE]":
                                    break
                                try:
                                    chunk = json.loads(data_str)
                                except json.JSONDecodeError:
                                    continue
                                if chunk.get("usage"):
                                    rep_usage = chunk["usage"]
                                if chunk.get("timings"):
                                    final_timings = chunk["timings"]
                                choices = chunk.get("choices") or []
                                if not choices:
                                    continue
                                delta = choices[0].get("delta") or {}
                                content = delta.get("content") or ""
                                reasoning = delta.get("reasoning_content") or ""
                                if content or reasoning:
                                    rep_tokens += 1
                                    yield f"data: {json.dumps({'type': 'delta', 'content': content, 'reasoning': reasoning})}\n\n"
                    rep_comp = (rep_usage or {}).get("completion_tokens") or rep_tokens
                    total_completion_tokens += rep_comp
                    rep_prompt = int((rep_usage or {}).get("prompt_tokens") or 0)
                    cumulative_prompt_tokens += rep_prompt
                    if rep_usage:
                        if rep_usage.get("prompt_tokens") is not None:
                            last_prompt_tokens = int(rep_usage["prompt_tokens"])
                        if rep_usage.get("total_tokens") is not None:
                            last_total_tokens = int(rep_usage["total_tokens"])
                    rounds_telemetry.append(
                        {
                            "round": len(rounds_telemetry) + 1,
                            "final_report": True,
                            "prompt_tokens": rep_prompt,
                            "completion_tokens": rep_comp,
                            "duration_ms": round((time.perf_counter() - t_round) * 1000),
                        }
                    )

            t_end = time.perf_counter()
            ttft_ms = round(((t_first_token or t_end) - t_start) * 1000)
            gen_elapsed = max(t_end - (t_first_token or t_start), 1e-6)
            if final_timings and final_timings.get("predicted_per_second"):
                tok_per_sec = round(float(final_timings["predicted_per_second"]), 2)
            else:
                tok_per_sec = round(total_completion_tokens / gen_elapsed, 2) if total_completion_tokens else 0.0

            stats = {
                "tok_per_sec": tok_per_sec,
                "ttft_ms": ttft_ms,
                "completion_tokens": total_completion_tokens,
                "prompt_tokens": last_prompt_tokens,
                "cumulative_prompt_tokens": cumulative_prompt_tokens,
                "total_tokens": last_total_tokens or (last_prompt_tokens + total_completion_tokens),
                "ctx_size": engine.params.get("ctx_size"),
                "rounds": rounds_telemetry,
                "harness": controller.summary_dict(),
            }
            if final_timings and final_timings.get("draft_n"):
                draft_n = int(final_timings["draft_n"])
                draft_acc = int(final_timings.get("draft_n_accepted") or 0)
                stats["draft_n"] = draft_n
                stats["draft_accepted"] = draft_acc
                stats["draft_rejected"] = max(0, draft_n - draft_acc)
                stats["draft_accept_pct"] = round((draft_acc / draft_n) * 100, 1)
            yield f"data: {json.dumps({'type': 'stats', 'stats': stats})}\n\n"
            yield "data: [DONE]\n\n"
        except Exception as exc:
            yield f"data: {json.dumps({'type': 'error', 'error': str(exc)})}\n\n"

    return StreamingResponse(event_generator(), media_type="text/event-stream")


@app.get("/api/chats")
def list_chats() -> dict[str, Any]:
    items: list[dict[str, Any]] = []
    for p in CHATS_DIR.glob("*.json"):
        try:
            with p.open("r", encoding="utf-8") as f:
                data = json.load(f)
            items.append(
                {
                    "id": data.get("id", p.stem),
                    "title": data.get("title", "Untitled"),
                    "model_name": data.get("model_name"),
                    "updated_at": data.get("updated_at", p.stat().st_mtime),
                    "message_count": len(data.get("messages", [])),
                }
            )
        except Exception:
            continue
    items.sort(key=lambda c: c["updated_at"], reverse=True)
    return {"chats": items}


@app.get("/api/chats/{chat_id}")
def get_chat(chat_id: str) -> dict[str, Any]:
    safe_id = re.sub(r"[^a-zA-Z0-9_-]", "", chat_id)
    path = CHATS_DIR / f"{safe_id}.json"
    if not path.exists():
        raise HTTPException(status_code=404, detail="Chat not found")
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


@app.post("/api/chats")
def save_chat(req: ChatSaveRequest) -> dict[str, Any]:
    chat_id = re.sub(r"[^a-zA-Z0-9_-]", "", req.id or "") or uuid.uuid4().hex[:12]
    ws_dir = (req.workspace_dir or "").strip() or str(sandbox_git.get_workspace_dir())
    git_head = (req.last_git_head or "").strip() or sandbox_git.list_history(limit=1).get("head")
    payload = {
        "id": chat_id,
        "title": req.title.strip() or "New Chat",
        "model_name": req.model_name,
        "workspace_dir": ws_dir,
        "last_git_head": git_head,
        "max_tool_calls": req.max_tool_calls,
        "updated_at": time.time(),
        "messages": req.messages,
    }
    path = CHATS_DIR / f"{chat_id}.json"
    with path.open("w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2)
    return payload


@app.delete("/api/chats/{chat_id}")
def delete_chat(chat_id: str) -> dict[str, Any]:
    safe_id = re.sub(r"[^a-zA-Z0-9_-]", "", chat_id)
    path = CHATS_DIR / f"{safe_id}.json"
    if path.exists():
        path.unlink()
    notes_path = NOTES_DIR / f"{safe_id}.md"
    if notes_path.exists():
        notes_path.unlink()
    return {"deleted": safe_id}


@app.get("/api/chats/{chat_id}/notes")
def get_chat_notes(chat_id: str) -> dict[str, Any]:
    safe_id = re.sub(r"[^a-zA-Z0-9_-]", "", chat_id)
    path = NOTES_DIR / f"{safe_id}.md"
    notes = path.read_text(encoding="utf-8") if path.exists() else ""
    return {"chat_id": safe_id, "notes": notes}


@app.post("/api/chats/{chat_id}/notes")
def save_chat_notes(chat_id: str, req: NotesSaveRequest) -> dict[str, Any]:
    safe_id = re.sub(r"[^a-zA-Z0-9_-]", "", chat_id)
    if not safe_id:
        raise HTTPException(status_code=400, detail="Invalid chat_id")
    path = NOTES_DIR / f"{safe_id}.md"
    path.write_text(req.notes or "", encoding="utf-8")
    return {"chat_id": safe_id, "notes": req.notes}


@app.post("/api/chat/compact")
async def compact_chat(req: CompactRequest) -> dict[str, Any]:
    if engine.state != "ready":
        raise HTTPException(status_code=400, detail="Load a model before compacting context.")
    engine.touch()
    if len(req.messages) <= 1:
        raise HTTPException(status_code=400, detail="Need at least 2 messages to compact.")

    keep = max(1, min(req.keep_recent, len(req.messages) - 1))
    older = req.messages[:-keep]
    recent = req.messages[-keep:]

    transcript_lines = []
    for m in older:
        content = (m.content or "").strip()
        if content:
            transcript_lines.append(f"{m.role.upper()}: {content[:4000]}")
    transcript = "\n\n".join(transcript_lines)

    cfg = load_config()
    llama_url = f"http://127.0.0.1:{cfg['llama_port']}/v1/chat/completions"
    compact_prompt = (
        "You are compressing an ongoing conversation so it can continue cleanly within a context window.\n"
        "Merge the existing session notes (if any) with the older conversation messages below into crisp, "
        "dense Markdown notes using these sections:\n"
        "## Goal\n## Done & Owed\n## Gotchas & Constraints\n## Seen, Not Fixed\n"
        "Preserve exact file paths, symbol names, numbers, errors, and user preferences. Omit filler.\n\n"
        f"EXISTING SESSION NOTES:\n{req.existing_notes.strip() or '(none)'}\n\n"
        f"OLDER MESSAGES TO COMPACT:\n{transcript}"
    )

    payload = {
        "messages": [{"role": "user", "content": compact_prompt}],
        "temperature": 0.2,
        "max_tokens": 1024,
        "stream": False,
        "reasoning_effort": "none",
    }
    async with httpx.AsyncClient(timeout=120.0) as client:
        resp = await client.post(llama_url, json=payload)
        resp.raise_for_status()
        data = resp.json()

    notes = (((data.get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip()
    git_summary = sandbox_git.get_compaction_summary(limit=10)
    if git_summary:
        notes = f"{notes}\n\n{git_summary}".strip()
    project_bible.write_handover(notes)
    chat_id = re.sub(r"[^a-zA-Z0-9_-]", "", req.chat_id or "") or uuid.uuid4().hex[:12]
    notes_path = NOTES_DIR / f"{chat_id}.md"
    notes_path.write_text(notes, encoding="utf-8")

    return {
        "chat_id": chat_id,
        "notes": notes,
        "kept_messages": [m.model_dump() for m in recent],
        "compacted_count": len(older),
    }


def _read_benchmarks() -> list[dict[str, Any]]:
    if not BENCHMARKS_PATH.exists():
        return []
    try:
        with BENCHMARKS_PATH.open("r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return []


@app.get("/api/benchmarks")
def get_benchmarks() -> dict[str, Any]:
    return {"benchmarks": _read_benchmarks()}


@app.get("/api/normy/packs")
def normy_packs() -> dict[str, Any]:
    return {
        "packs": [
            {"id": p["id"], "name": p["name"], "description": p["description"], "count": len(p["cases"])}
            for p in NORMY_PACKS.values()
        ]
    }


@app.post("/api/normy/run")
async def normy_run(req: NormyRunRequest) -> dict[str, Any]:
    if engine.state != "ready" or not engine.model:
        raise HTTPException(status_code=400, detail="Load a model in Volta Studio first before running Normy Bench.")
    engine.touch()
    cfg = load_config()
    try:
        active = normy.start(
            pack_id=req.pack_id,
            llama_port=int(cfg["llama_port"]),
            model_name=engine.model["name"],
            think_mode=req.think_mode,
            name=req.name,
        )
        return {"study": active}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/normy/stop")
def normy_stop() -> dict[str, Any]:
    return normy.stop()


@app.get("/api/normy/active")
def normy_active() -> dict[str, Any]:
    return normy.get_active()


@app.get("/api/normy/studies")
def normy_studies() -> dict[str, Any]:
    return {"studies": list_all_studies(normy.studies_dir)}


@app.get("/api/normy/studies/{study_id}")
def normy_study_detail(study_id: str) -> dict[str, Any]:
    study = get_study_detail(normy.studies_dir, study_id)
    if not study:
        raise HTTPException(status_code=404, detail="Study not found")
    return {"study": study}


@app.post("/api/normy/studies/{study_id}/grade")
def normy_study_grade(study_id: str, req: NormyGradeRequest) -> dict[str, Any]:
    try:
        row = grade_study_row(normy.studies_dir, study_id, req.row_index, req.grade, req.note)
        return {"row": row}
    except FileNotFoundError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except (ValueError, IndexError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/normy/judge-eval")
async def normy_judge_eval(req: NormyJudgeEvalRequest) -> dict[str, Any]:
    if engine.state != "ready" or not engine.model:
        raise HTTPException(status_code=400, detail="No model is currently ready on this rig to act as Judge.")
    engine.touch()
    cfg = load_config()
    try:
        return await run_local_judge(
            llama_port=int(cfg["llama_port"]),
            judge_model=engine.model["name"],
            prompt=req.prompt,
            rubric=req.rubric,
            reference=req.reference,
            near=req.near,
            answer=req.answer,
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Judge evaluation failed: {exc}") from exc


@app.post("/api/normy/studies/{study_id}/judge")
async def normy_judge_study(study_id: str, req: NormyJudgeStudyRequest) -> dict[str, Any]:
    study = get_study_detail(normy.studies_dir, study_id)
    if not study:
        raise HTTPException(status_code=404, detail="Study not found")
    if study.get("source") != "volta":
        raise HTTPException(status_code=403, detail="Legacy studies are read-only.")

    rows = study.get("rows") or []
    if req.row_index is not None:
        if req.row_index < 0 or req.row_index >= len(rows):
            raise HTTPException(status_code=400, detail="Row index out of range.")
        target_indices = [req.row_index]
    else:
        target_indices = [
            i
            for i, r in enumerate(rows)
            if r.get("rubric") and (not req.only_pending or r.get("grade") is None)
        ]

    if not target_indices:
        return {"graded_count": 0, "results": []}

    judge_url: str | None = None
    if req.judge_node_id and req.judge_node_id != "local":
        nodes = {n["id"]: n for n in load_nodes()}
        target_node = nodes.get(req.judge_node_id)
        if not target_node or target_node.get("url") == "local":
            raise HTTPException(status_code=404, detail=f"Judge rig '{req.judge_node_id}' not found.")
        judge_url = f"{str(target_node['url']).rstrip('/')}/api/normy/judge-eval"

    cfg = load_config()
    results: list[dict[str, Any]] = []

    for idx in target_indices:
        r = rows[idx]
        rubric = r.get("rubric") or ""
        if not rubric:
            continue
        ans = (r.get("responses") or [{}])[-1].get("answer") or ""
        if not ans:
            continue

        if judge_url is None:
            if engine.state != "ready" or not engine.model:
                raise HTTPException(status_code=400, detail="Load a Judge model locally (or pick an online remote rig).")
            verdict = await run_local_judge(
                llama_port=int(cfg["llama_port"]),
                judge_model=engine.model["name"],
                prompt=r.get("prompt") or "",
                rubric=rubric,
                reference=r.get("reference") or "",
                near=r.get("near") or "",
                answer=ans,
            )
        else:
            async with httpx.AsyncClient(timeout=180.0) as client:
                resp = await client.post(
                    judge_url,
                    json={
                        "prompt": r.get("prompt") or "",
                        "rubric": rubric,
                        "reference": r.get("reference") or "",
                        "near": r.get("near") or "",
                        "answer": ans,
                    },
                )
                if resp.status_code != 200:
                    raise HTTPException(status_code=resp.status_code, detail=resp.text)
                verdict = resp.json()

        grade_study_row(
            normy.studies_dir,
            study_id,
            idx,
            verdict["grade"],
            verdict["note"],
            judged_by=verdict.get("judge_model"),
            auto_review=True,
        )
        results.append({"row_index": idx, "caseId": r.get("caseId"), **verdict})

    return {"graded_count": len(results), "results": results}


@app.get("/api/hf/search")
async def hf_search(q: str = "", limit: int = 20) -> dict[str, Any]:
    try:
        repos = await search_hf_models(q, limit=limit)
        return {"repos": repos}
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Hugging Face search failed: {exc}") from exc


@app.get("/api/hf/files")
async def hf_files(repo_id: str) -> dict[str, Any]:
    try:
        return await list_hf_gguf_files(repo_id)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Failed to list repo files: {exc}") from exc


@app.post("/api/hf/download")
async def hf_download(req: HfDownloadRequest) -> dict[str, Any]:
    cfg = load_config()
    target_dirs = cfg.get("model_dirs") or [r"C:\Users\Horta\.lmstudio\models"]
    job = downloads.start_download(req.repo_id, req.filename, target_dirs[0])
    return {"job": job}


@app.get("/api/hf/downloads")
def hf_downloads() -> dict[str, Any]:
    return {"jobs": downloads.list_jobs()}


@app.post("/api/hf/downloads/{job_id}/cancel")
def hf_cancel_download(job_id: str) -> dict[str, Any]:
    try:
        return downloads.cancel_job(job_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.get("/api/engine/info")
def engine_info() -> dict[str, Any]:
    return updater.get_info()


@app.post("/api/engine/update")
def engine_update() -> dict[str, Any]:
    return updater.start_update(on_before_build_callback=engine.stop)


@app.get("/api/engine/update-logs")
def engine_update_logs() -> dict[str, Any]:
    return updater.get_logs()


async def _probe_node(node: dict[str, Any]) -> dict[str, Any]:
    info = dict(node)
    if info.get("url") == "local":
        gpu_res = get_gpu_telemetry()
        gpus = gpu_res.get("gpus") or []
        info["online"] = True
        info["gpu_summary"] = (
            f"{len(gpus)}x {gpus[0]['name']}" if gpus else "No NVIDIA GPU"
        )
        return info

    url = str(info.get("url", "")).rstrip("/")
    try:
        async with httpx.AsyncClient(timeout=1.2) as client:
            resp = await client.get(f"{url}/api/gpu")
            if resp.status_code == 200:
                gpus = resp.json().get("gpus") or []
                info["online"] = True
                info["gpu_summary"] = (
                    f"{len(gpus)}x {gpus[0]['name']}" if gpus else "Online (0 GPUs)"
                )
                return info
    except Exception:
        pass
    info["online"] = False
    info["gpu_summary"] = "Offline"
    return info


@app.get("/api/nodes")
async def get_nodes() -> dict[str, Any]:
    nodes = load_nodes()
    probed = await asyncio.gather(*(_probe_node(n) for n in nodes))
    return {"nodes": list(probed)}


@app.post("/api/nodes")
def upsert_node(req: NodeUpsertRequest) -> dict[str, Any]:
    nodes = load_nodes()
    node_id = re.sub(r"[^a-zA-Z0-9_-]", "", req.id or "") or uuid.uuid4().hex[:8]
    entry = {
        "id": node_id,
        "name": req.name.strip() or node_id,
        "url": req.url.strip(),
        "description": req.description.strip(),
    }
    for i, n in enumerate(nodes):
        if n["id"] == node_id:
            nodes[i] = entry
            save_nodes(nodes)
            return {"node": entry}
    nodes.append(entry)
    save_nodes(nodes)
    return {"node": entry}


@app.delete("/api/nodes/{node_id}")
def delete_node(node_id: str) -> dict[str, Any]:
    if node_id == "local":
        raise HTTPException(status_code=400, detail="Cannot delete local node")
    nodes = [n for n in load_nodes() if n["id"] != node_id]
    save_nodes(nodes)
    return {"deleted": node_id}


@app.post("/api/bench")
def run_benchmark(req: BenchRequest) -> dict[str, Any]:
    cfg = load_config()
    engine.stop()

    bin_dir = Path(cfg["llama_bin_dir"])
    bench_exe = bin_dir / "llama-bench.exe"
    if not bench_exe.exists():
        raise HTTPException(status_code=500, detail=f"llama-bench.exe not found at {bench_exe}")

    model_path = Path(req.model_path)
    if not model_path.exists():
        raise HTTPException(status_code=404, detail=f"Model not found: {model_path}")

    cmd = [
        str(bench_exe),
        "-m",
        str(model_path),
        "-ngl",
        str(req.gpu_layers),
        "-fa",
        "1" if req.flash_attn else "0",
        "-p",
        str(req.prompt_tokens),
        "-n",
        str(req.gen_tokens),
        "-o",
        "json",
    ]

    env = engine._build_env(cfg)
    try:
        raw = subprocess.check_output(
            cmd,
            text=True,
            stderr=subprocess.PIPE,
            env=env,
            cwd=str(bin_dir),
            timeout=300,
        )
    except subprocess.CalledProcessError as exc:
        raise HTTPException(status_code=500, detail=f"llama-bench failed: {exc.stderr or exc.output}")

    rows = json.loads(raw)
    pp_tps = None
    tg_tps = None
    model_type = model_path.stem
    size_gb = round(model_path.stat().st_size / (1024**3), 2)

    for row in rows:
        model_type = row.get("model_type") or model_type
        if row.get("n_prompt", 0) > 0 and row.get("n_gen", 0) == 0:
            pp_tps = round(float(row.get("avg_ts", 0.0)), 2)
        elif row.get("n_gen", 0) > 0 and row.get("n_prompt", 0) == 0:
            tg_tps = round(float(row.get("avg_ts", 0.0)), 2)

    entry = {
        "id": uuid.uuid4().hex[:10],
        "timestamp": time.time(),
        "model_name": model_path.name,
        "model_path": str(model_path),
        "model_type": model_type,
        "size_gb": size_gb,
        "flash_attn": req.flash_attn,
        "gpu_layers": req.gpu_layers,
        "pp_tps": pp_tps,
        "tg_tps": tg_tps,
    }

    history = _read_benchmarks()
    history.insert(0, entry)
    with BENCHMARKS_PATH.open("w", encoding="utf-8") as f:
        json.dump(history, f, indent=2)

    return {"benchmark": entry}


if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/")
def serve_index() -> FileResponse:
    index_file = STATIC_DIR / "index.html"
    if not index_file.exists():
        raise HTTPException(status_code=404, detail="static/index.html not found")
    return FileResponse(str(index_file))
