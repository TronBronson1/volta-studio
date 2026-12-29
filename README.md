# Volta Studio v2.2

A lightweight, self-hosted desktop control room for running modern GGUF LLMs on **NVIDIA Volta (`sm_70`)** GPUs (like the **Tesla V100 / V100S 32GB**) using a self-compiled **CUDA 12.8 `llama.cpp`** backend.

## Features
- **Native `sm_70` Speed + Flash Attention:** Built for CUDA 12.8 so Volta Tensor Cores run at full HBM2 bandwidth without driver-revert headaches.
- **Live GPU Telemetry:** Real-time VRAM, temperature, power draw, and utilization via `nvidia-smi` (multi-GPU ready).
- **Streaming Chat + Vision + Think/Effort:** Markdown/code blocks, collapsible Thinking blocks, per-request **Think Mode** (`Auto` / `ON` / `OFF`) and **Effort** selector, plus image paste/upload for `mmproj` models.
- **Goblin Containment (Tools & Skills):**
  - **Leash Mode (`Off` / `Ask` / `Auto`)** with inline Approve/Deny cards.
  - **Python Sandbox** (`10s` timeout), **Sandbox Files** (strict path jail), and **Playwright Browser** (blocks `file://`, `localhost`, and private LAN IPs).
  - **Sandboxed HTML/JS Live Preview** iframe for instant mini-app/game previews.
- **Discover (Hugging Face):** Search GGUF repos, check `Fits V100S 32GB` badges, and stream downloads with progress/cancel.
- **One-Click `llama.cpp` Updater:** Pulls upstream `llama.cpp` and runs an incremental `sm_70` rebuild.
- **Multi-Rig Node Switcher:** Control multiple LAN rigs (e.g. a 6× V100S server + workstation) from one UI, with `CUDA_VISIBLE_DEVICES` and `Layer` / `Row` split controls.

## Standalone `.exe` Usage
1. Copy `config.example.json` to `config.json` (or edit the existing `config.json`) next to `VoltaStudio.exe` with your `llama.cpp\build\bin` and GGUF model paths.
2. Double-click `VoltaStudio.exe` (or `Volta Studio.lnk`) to launch the desktop app window.
3. For headless server nodes (like a multi-GPU Xeon rig), run:
   ```powershell
   .\VoltaStudio.exe --headless --port 3000
   ```

## Building the `.exe` from Source
```powershell
powershell -ExecutionPolicy Bypass -File ".\build-exe.ps1"
```
Output is written to `dist\VoltaStudio\VoltaStudio.exe`.
