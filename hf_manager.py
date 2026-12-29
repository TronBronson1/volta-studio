"""Hugging Face GGUF search and streaming download manager for Volta Studio v2.1."""

from __future__ import annotations

import asyncio
import re
import time
import uuid
from pathlib import Path
from typing import Any

import httpx

HF_API_BASE = "https://huggingface.co/api"
QUANT_RE = re.compile(
    r"[-_.]((?:IQ|Q)[0-9]+(?:_[A-Z0-9]+)*|F16|BF16|F32|MXFP4)(?=\.gguf$|$)",
    re.IGNORECASE,
)


def _headers(hf_token: str | None = None) -> dict[str, str]:
    headers = {"User-Agent": "VoltaStudio/2.1"}
    if hf_token:
        headers["Authorization"] = f"Bearer {hf_token}"
    return headers


async def search_hf_models(
    query: str, limit: int = 20, hf_token: str | None = None
) -> list[dict[str, Any]]:
    """Search Hugging Face for GGUF model repositories."""
    params = {
        "search": query.strip(),
        "filter": "gguf",
        "sort": "downloads",
        "direction": "-1",
        "limit": str(max(1, min(limit, 50))),
    }
    async with httpx.AsyncClient(timeout=15.0, headers=_headers(hf_token)) as client:
        resp = await client.get(f"{HF_API_BASE}/models", params=params)
        resp.raise_for_status()
        rows = resp.json()

    results: list[dict[str, Any]] = []
    for item in rows:
        repo_id = item.get("id") or item.get("modelId") or ""
        if not repo_id:
            continue
        results.append(
            {
                "repo_id": repo_id,
                "author": repo_id.split("/")[0] if "/" in repo_id else "",
                "downloads": item.get("downloads", 0),
                "likes": item.get("likes", 0),
                "last_modified": item.get("lastModified"),
            }
        )
    return results


async def list_hf_gguf_files(repo_id: str, hf_token: str | None = None) -> dict[str, Any]:
    """List GGUF files in a Hugging Face repository with V100S 32GB fit badges."""
    clean_repo = repo_id.strip().strip("/")
    async with httpx.AsyncClient(timeout=20.0, headers=_headers(hf_token)) as client:
        resp = await client.get(f"{HF_API_BASE}/models/{clean_repo}/tree/main?recursive=true")
        if resp.status_code != 200:
            resp = await client.get(f"{HF_API_BASE}/models/{clean_repo}/tree/main")
        resp.raise_for_status()
        entries = resp.json()

    models: list[dict[str, Any]] = []
    mmprojs: list[dict[str, Any]] = []

    for entry in entries:
        if entry.get("type") != "file":
            continue
        path = entry.get("path") or ""
        if not path.lower().endswith(".gguf"):
            continue
        size_bytes = int(entry.get("size") or (entry.get("lfs") or {}).get("size") or 0)
        size_gb = round(size_bytes / (1024**3), 2)
        name = Path(path).name
        quant_match = QUANT_RE.search(name)
        quant = quant_match.group(1).upper() if quant_match else "UNKNOWN"

        file_info = {
            "path": path,
            "filename": name,
            "size_bytes": size_bytes,
            "size_gb": size_gb,
            "quant": quant,
            "fits_v100s": size_gb <= 28.0,
        }
        if name.lower().startswith("mmproj"):
            mmprojs.append(file_info)
        else:
            models.append(file_info)

    models.sort(key=lambda m: (m["size_bytes"] == 0, m["size_bytes"]))
    return {"repo_id": clean_repo, "files": models, "mmprojs": mmprojs}


class DownloadManager:
    """Manages background streaming downloads from Hugging Face."""

    def __init__(self) -> None:
        self.jobs: dict[str, dict[str, Any]] = {}
        self.tasks: dict[str, asyncio.Task[None]] = {}
        self.cancel_flags: dict[str, bool] = {}

    def start_download(
        self,
        repo_id: str,
        filename: str,
        target_root_dir: str,
        hf_token: str | None = None,
    ) -> dict[str, Any]:
        clean_repo = repo_id.strip().strip("/")
        clean_file = filename.strip().lstrip("/")
        parts = clean_repo.split("/")
        owner = parts[0] if len(parts) > 1 else "huggingface"
        repo_name = parts[1] if len(parts) > 1 else parts[0]

        dest_path = (Path(target_root_dir) / owner / repo_name / Path(clean_file).name).resolve()
        dest_path.parent.mkdir(parents=True, exist_ok=True)

        job_id = uuid.uuid4().hex[:10]
        job = {
            "id": job_id,
            "repo_id": clean_repo,
            "filename": clean_file,
            "dest_path": str(dest_path),
            "status": "downloading",  # downloading | done | cancelled | error
            "bytes_downloaded": 0,
            "total_bytes": 0,
            "percent": 0.0,
            "speed_mbps": 0.0,
            "error": None,
            "created_at": time.time(),
        }
        self.jobs[job_id] = job
        self.cancel_flags[job_id] = False
        self.tasks[job_id] = asyncio.create_task(
            self._download_worker(job_id, clean_repo, clean_file, dest_path, hf_token)
        )
        return dict(job)

    async def _download_worker(
        self,
        job_id: str,
        repo_id: str,
        filename: str,
        dest_path: Path,
        hf_token: str | None,
    ) -> None:
        job = self.jobs[job_id]
        part_path = dest_path.with_suffix(dest_path.suffix + ".part")
        url = f"https://huggingface.co/{repo_id}/resolve/main/{filename}"

        try:
            async with httpx.AsyncClient(
                timeout=None, follow_redirects=True, headers=_headers(hf_token)
            ) as client:
                async with client.stream("GET", url) as resp:
                    resp.raise_for_status()
                    total = int(resp.headers.get("content-length") or 0)
                    job["total_bytes"] = total

                    t_last = time.perf_counter()
                    bytes_since = 0

                    with part_path.open("wb") as f:
                        async for chunk in resp.aiter_bytes(chunk_size=1024 * 1024):
                            if self.cancel_flags.get(job_id):
                                job["status"] = "cancelled"
                                break
                            f.write(chunk)
                            n = len(chunk)
                            job["bytes_downloaded"] += n
                            bytes_since += n

                            now = time.perf_counter()
                            dt = now - t_last
                            if dt >= 0.3:
                                job["speed_mbps"] = round((bytes_since / (1024 * 1024)) / dt, 2)
                                if total > 0:
                                    job["percent"] = round((job["bytes_downloaded"] / total) * 100, 1)
                                t_last = now
                                bytes_since = 0

            if job["status"] == "cancelled":
                part_path.unlink(missing_ok=True)
                return

            if dest_path.exists():
                dest_path.unlink()
            part_path.rename(dest_path)
            job["percent"] = 100.0
            job["speed_mbps"] = 0.0
            job["status"] = "done"
        except Exception as exc:
            job["status"] = "error"
            job["error"] = str(exc)
            part_path.unlink(missing_ok=True)

    def list_jobs(self) -> list[dict[str, Any]]:
        items = [dict(j) for j in self.jobs.values()]
        items.sort(key=lambda j: j["created_at"], reverse=True)
        return items

    def cancel_job(self, job_id: str) -> dict[str, Any]:
        if job_id not in self.jobs:
            raise KeyError(f"Download job not found: {job_id}")
        self.cancel_flags[job_id] = True
        return {"id": job_id, "cancelling": True}
