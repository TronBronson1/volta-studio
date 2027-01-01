const state = {
  nodes: [],
  activeNodeId: "local",
  models: [],
  skills: [],
  chats: [],
  activeChatId: null,
  messages: [],
  pendingImages: [],
  pendingFiles: [],
  chatWorkspaceDir: null,
  engineStatus: { state: "idle", model: null, model_caps: {} },
  abortController: null,
  htmlBlocks: [],
  thinkMode: "auto",
  contextUsedTokens: 0,
  contextMaxTokens: 32768,
  sessionNotes: "",
  isGenerating: false,
  isGoblinActive: false,
  gpuMaxTemp: 0,
  showMonster: localStorage.getItem("volta_show_monster") !== "false",
};

const $ = (id) => document.getElementById(id);

function escapeHtml(str) {
  return String(str)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;");
}

function renderMarkdown(text) {
  if (!text) return "";
  const blocks = [];
  let src = text.replace(/```(\w*)\n([\s\S]*?)```/g, (_, lang, code) => {
    const idx = blocks.length;
    const isHtml = ["html", "htm"].includes((lang || "").toLowerCase());
    let previewBtn = "";
    if (isHtml) {
      const htmlIdx = state.htmlBlocks.length;
      state.htmlBlocks.push(code);
      previewBtn = `<button class="code-toolbar-btn preview" onclick="openHtmlPreview(${htmlIdx})">▶ Preview</button>`;
    }
    blocks.push(
      `<pre><div class="code-toolbar">${previewBtn}<button class="code-toolbar-btn" onclick="copyCode(this)">Copy</button></div><code>${escapeHtml(code)}</code></pre>`
    );
    return `@@BLOCK_${idx}@@`;
  });

  src = escapeHtml(src);
  src = src.replace(/`([^`]+)`/g, "<code>$1</code>");
  src = src.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
  src = src.replace(/\n/g, "<br>");
  src = src.replace(/@@BLOCK_(\d+)@@/g, (_, idx) => blocks[Number(idx)]);
  return src;
}

window.copyCode = (btn) => {
  const pre = btn.closest("pre");
  const code = pre?.querySelector("code")?.textContent || "";
  navigator.clipboard.writeText(code);
  btn.textContent = "Copied!";
  setTimeout(() => (btn.textContent = "Copy"), 1200);
};

window.openHtmlPreview = (idx) => {
  const code = state.htmlBlocks[idx] || "";
  $("preview-title").textContent = "Sandboxed HTML/JS Live Preview";
  const frame = $("preview-iframe");
  frame.removeAttribute("src");
  frame.srcdoc = code;
  $("preview-modal").classList.remove("hidden");
};

window.copyMessageOutput = async (idx, btn) => {
  const m = state.messages[idx];
  if (!m) return;
  const sections = [];
  if (m.content && m.content.trim()) {
    sections.push(m.content.trim());
  }
  if (m.reasoning && m.reasoning.trim()) {
    sections.push(`## Thinking\n\n${m.reasoning.trim()}`);
  }
  if (m.toolCalls && m.toolCalls.length) {
    const tcBlocks = m.toolCalls.map((tc, i) => {
      const argsStr = JSON.stringify(tc.arguments ?? {}, null, 2);
      const resStr = tc.result !== undefined ? JSON.stringify(tc.result, null, 2) : "(pending)";
      return `### Tool ${i + 1}: ${tc.name}\n\`\`\`json\n${argsStr}\n\`\`\`\nResult:\n\`\`\`json\n${resStr}\n\`\`\``;
    });
    sections.push(`## Tool Calls\n\n${tcBlocks.join("\n\n")}`);
  }
  const fullText = sections.join("\n\n---\n\n") || "(empty output)";
  try {
    await navigator.clipboard.writeText(fullText);
  } catch {
    const ta = document.createElement("textarea");
    ta.value = fullText;
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    document.execCommand("copy");
    ta.remove();
  }
  if (btn) {
    const prev = btn.textContent;
    btn.textContent = "✓ Copied!";
    setTimeout(() => {
      btn.textContent = prev;
    }, 1500);
  }
};

window.openMessageInExplorer = async (idx) => {
  const m = state.messages[idx];
  let targetPath = "";
  if (m && m.toolCalls && m.toolCalls.length) {
    for (let i = m.toolCalls.length - 1; i >= 0; i--) {
      const tc = m.toolCalls[i];
      if (tc.result && typeof tc.result === "object" && tc.result.written) {
        targetPath = String(tc.result.written);
        break;
      }
    }
  }
  try {
    await api("/api/sandbox/open-explorer", {
      method: "POST",
      body: JSON.stringify({ path: targetPath || null }),
    });
  } catch (err) {
    alert(`Failed to open Explorer: ${err.message}`);
  }
};

window.openSandboxPreview = (url) => {
  $("preview-title").textContent = `Sandbox Preview: ${url}`;
  const frame = $("preview-iframe");
  frame.removeAttribute("srcdoc");
  frame.src = url;
  $("preview-modal").classList.remove("hidden");
};

$("btn-close-preview").addEventListener("click", () => {
  $("preview-modal").classList.add("hidden");
  $("preview-iframe").srcdoc = "";
  $("preview-iframe").removeAttribute("src");
});

async function api(path, opts = {}) {
  const res = await fetch(path, {
    headers: {
      "Content-Type": "application/json",
      "X-Volta-Node": state.activeNodeId || "local",
      ...(opts.headers || {}),
    },
    ...opts,
  });
  if (!res.ok) {
    const msg = await res.text();
    throw new Error(msg || res.statusText);
  }
  return res.json();
}

/* Navigation */
document.querySelectorAll(".nav-btn").forEach((btn) => {
  btn.addEventListener("click", () => {
    document.querySelectorAll(".nav-btn").forEach((b) => b.classList.remove("active"));
    document.querySelectorAll(".view").forEach((v) => v.classList.remove("active"));
    btn.classList.add("active");
    $(`view-${btn.dataset.view}`).classList.add("active");
    if (btn.dataset.view === "logs") {
      refreshLogs();
      refreshEngineInfo();
    }
    if (btn.dataset.view === "discover") refreshHfDownloads();
    if (btn.dataset.view === "benchmarks") {
      refreshBenchmarks();
      refreshNormyStudies();
    }
  });
});

/* GPU Telemetry */
async function pollGpu() {
  try {
    const data = await api("/api/gpu");
    const strip = $("gpu-strip");
    if (!data.gpus || !data.gpus.length) {
      strip.innerHTML = `<span class="muted">No NVIDIA GPU detected</span>`;
      return;
    }
    strip.innerHTML = data.gpus
      .map((g) => {
        const usedGb = ((g.vram_used_mb || 0) / 1024).toFixed(1);
        const totalGb = ((g.vram_total_mb || 1) / 1024).toFixed(1);
        const pct = Math.min(100, Math.round(((g.vram_used_mb || 0) / (g.vram_total_mb || 1)) * 100));
        return `
          <div class="gpu-card">
            <span class="gpu-name">GPU${g.index}: ${escapeHtml(g.name)}</span>
            <div class="vram-bar"><div class="vram-fill" style="width:${pct}%"></div></div>
            <span class="gpu-stat">${usedGb}/${totalGb} GB</span>
            <span class="gpu-stat">${g.temp_c ?? "?"}°C</span>
            <span class="gpu-stat">${g.power_w ? Math.round(g.power_w) + "W" : "—"}</span>
            <span class="gpu-stat">${g.util_pct ?? 0}%</span>
          </div>`;
      })
      .join("");
    state.gpuMaxTemp = Math.max(0, ...data.gpus.map((g) => g.temp_c || 0));
    updateMonsterMood();
  } catch {
    /* ignore */
  }
}

/* Engine Status */
async function pollStatus() {
  try {
    const st = await api("/api/status");
    state.engineStatus = st;
    const pill = $("engine-status-pill");
    const text = $("engine-status-text");
    const topUnload = $("btn-top-unload");
    const banner = $("ctrl-status-banner");

    pill.className = `status-pill ${st.state}`;
    if (st.state === "ready" && st.model) {
      text.textContent = `Ready: ${st.model.name}`;
      topUnload.classList.remove("hidden");
      banner.className = "ctrl-status-banner ready";
      banner.textContent = `Loaded: ${st.model.name}`;
    } else if (st.state === "loading" && st.model) {
      text.textContent = `Loading ${st.model.name}...`;
      topUnload.classList.remove("hidden");
      banner.className = "ctrl-status-banner loading";
      banner.textContent = `Loading ${st.model.name} onto V100S...`;
    } else if (st.state === "error") {
      text.textContent = `Error (see Logs)`;
      topUnload.classList.add("hidden");
      banner.className = "ctrl-status-banner error";
      banner.textContent = st.error || "Failed to load model. Check Logs tab.";
    } else {
      text.textContent = "Idle";
      topUnload.classList.add("hidden");
      banner.className = "ctrl-status-banner hidden";
      banner.textContent = "";
    }
    syncEffortCaps(st.model_caps || {});
    syncAutoUnloadBtn(st);
    if (st.params && st.params.ctx_size) {
      state.contextMaxTokens = Number(st.params.ctx_size);
    } else {
      state.contextMaxTokens = Number($("ctrl-ctx")?.value || 32768);
    }
    updateContextMeter();
    updateMonsterMood();
  } catch {
    /* ignore */
  }
}

function updateContextMeter() {
  const maxCtx = Math.max(1, Number(state.contextMaxTokens || 32768));
  const used = Math.max(0, Number(state.contextUsedTokens || 0));
  const pct = Math.min(100, Math.round((used / maxCtx) * 100));
  const left = Math.max(0, maxCtx - used);
  const fill = $("ctx-meter-fill");
  const label = $("ctx-meter-label");
  if (!fill || !label) return;
  fill.style.width = `${pct}%`;
  fill.className = "ctx-meter-fill" + (pct >= 90 ? " danger" : pct >= 75 ? " warn" : "");
  label.textContent = `Ctx: ${used.toLocaleString()} / ${maxCtx.toLocaleString()} (${pct}% · ${left.toLocaleString()} left)`;
}

/* Think Mode & Effort */
const THINK_MODES = ["auto", "on", "off"];
const THINK_LABELS = { auto: "Think: Auto", on: "Think: ON", off: "Think: OFF" };

function syncThinkUi() {
  const btn = $("btn-think-mode");
  btn.textContent = THINK_LABELS[state.thinkMode];
  btn.className = `think-pill ${state.thinkMode}`;
  $("ctrl-effort").disabled = state.thinkMode === "off";
}

function syncEffortCaps(caps) {
  const levels = caps?.reasoning_effort_levels;
  const hint = $("effort-caps-hint");
  if (Array.isArray(levels) && levels.length) {
    hint.textContent = `Supported: ${levels.join(", ")}`;
  } else {
    hint.textContent = "";
  }
}

$("btn-think-mode").addEventListener("click", () => {
  const idx = (THINK_MODES.indexOf(state.thinkMode) + 1) % THINK_MODES.length;
  state.thinkMode = THINK_MODES[idx];
  syncThinkUi();
});

/* Skills & Tool Modes */
async function loadSkills() {
  const res = await api("/api/skills");
  state.skills = res.skills || [];
  $("skills-list").innerHTML = state.skills
    .map(
      (s) => `
      <label class="skill-item">
        <input type="checkbox" class="skill-cb" value="${escapeHtml(s.id)}" onchange="onSkillToggle('${escapeHtml(s.id)}', this.checked)" />
        <div>
          <div class="skill-name">${escapeHtml(s.name)}</div>
          <div class="skill-desc">${escapeHtml(s.description || "")}</div>
        </div>
      </label>`
    )
    .join("");
}

window.onSkillToggle = (skillId, checked) => {
  if (!checked) return;
  const skill = state.skills.find((s) => s.id === skillId);
  if (!skill) return;
  for (const cat of skill.tools || []) {
    const sel = $(`tool-mode-${cat}`);
    if (sel && sel.value === "off") {
      sel.value = "ask";
    }
  }
};

function getToolModes() {
  return {
    python: $("tool-mode-python").value,
    sandbox_files: $("tool-mode-sandbox_files").value,
    browser: $("tool-mode-browser").value,
  };
}

function getActiveSkills() {
  return Array.from(document.querySelectorAll(".skill-cb:checked")).map((cb) => cb.value);
}

/* Models */
async function loadModels() {
  const [modelsRes, cfg] = await Promise.all([api("/api/models"), api("/api/config")]);
  state.models = modelsRes.models || [];
  $("models-dir-label").textContent = (cfg.model_dirs || []).join(" | ");

  const options = state.models
    .filter((m) => !m.is_draft)
    .map((m) => `<option value="${escapeHtml(m.path)}">${escapeHtml(m.name)} (${m.size_gb} GB)</option>`)
    .join("");
  $("ctrl-model-select").innerHTML = options || `<option value="">No GGUF models found</option>`;
  $("bench-model-select").innerHTML = options;

  const draftOpts = state.models
    .filter((m) => m.is_draft)
    .map((m) => `<option value="${escapeHtml(m.path)}">${escapeHtml(m.name)} (${m.size_gb} GB)</option>`)
    .join("");
  $("ctrl-draft-model").innerHTML = `<option value="">(None)</option>` + draftOpts;

  const nonDraft = state.models.filter((m) => !m.is_draft);
  const preferred =
    nonDraft.find((m) => {
      const n = m.name.toLowerCase();
      return n.includes("qwen4") && n.includes("q4_k_m");
    }) ||
    nonDraft.find((m) => m.name.toLowerCase().includes("qwen4")) ||
    nonDraft.find((m) => m.name.toLowerCase().includes("muse-glimmer-1.5"));
  if (preferred) {
    $("ctrl-model-select").value = preferred.path;
    $("bench-model-select").value = preferred.path;
  }

  syncMmprojVisibility();
  renderModelsGrid();
}

function getSelectedModelObj() {
  const p = $("ctrl-model-select").value;
  return state.models.find((m) => m.path === p);
}

function syncMmprojVisibility() {
  const m = getSelectedModelObj();
  const row = $("mmproj-row");
  if (m && m.mmproj_path) {
    row.classList.remove("hidden");
  } else {
    row.classList.add("hidden");
    $("ctrl-mmproj").checked = false;
  }
}
$("ctrl-model-select").addEventListener("change", syncMmprojVisibility);

function renderModelsGrid() {
  const q = ($("model-search").value || "").toLowerCase();
  const filtered = state.models.filter((m) => m.name.toLowerCase().includes(q));
  $("models-grid").innerHTML = filtered
    .map(
      (m) => `
      <div class="model-card">
        <div class="model-title">${escapeHtml(m.name)}</div>
        <div class="badges">
          <span class="badge accent">${m.size_gb} GB</span>
          <span class="badge">${escapeHtml(m.quant)}</span>
          ${m.mmproj_path ? `<span class="badge">mmproj</span>` : ""}
        </div>
        <div class="muted">${escapeHtml(m.folder)}</div>
        <div class="model-actions">
          <button class="btn btn-primary btn-sm" onclick="quickLoadModel('${encodeURIComponent(m.path)}')">Load</button>
          <button class="btn btn-secondary btn-sm" onclick="quickBenchModel('${encodeURIComponent(m.path)}')">Benchmark</button>
        </div>
      </div>`
    )
    .join("");
}

$("model-search").addEventListener("input", renderModelsGrid);
$("btn-refresh-models").addEventListener("click", loadModels);

window.quickLoadModel = async (encodedPath) => {
  const path = decodeURIComponent(encodedPath);
  $("ctrl-model-select").value = path;
  syncMmprojVisibility();
  document.querySelector('[data-view="chat"]').click();
  await triggerLoad();
};

window.quickBenchModel = async (encodedPath) => {
  const path = decodeURIComponent(encodedPath);
  $("bench-model-select").value = path;
  document.querySelector('[data-view="benchmarks"]').click();
  await triggerBenchmark();
};

async function triggerLoad() {
  const m = getSelectedModelObj();
  if (!m) return;
  await api("/api/load", {
    method: "POST",
    body: JSON.stringify({
      model_path: m.path,
      ctx_size: Number($("ctrl-ctx").value),
      gpu_layers: Number($("ctrl-ngl").value),
      split_mode: $("ctrl-split-mode").value,
      cuda_visible_devices: $("ctrl-gpus").value.trim() || "0",
      flash_attn: $("ctrl-fa").checked,
      use_mmproj: $("ctrl-mmproj").checked,
      mmproj_path: m.mmproj_path,
      spec_type: $("ctrl-spec-type").value,
      draft_model_path: $("ctrl-draft-model").value || null,
      kv_cache_type: $("ctrl-kv-type").value,
      n_cpu_moe: Number($("ctrl-ncmoe").value || 0),
      parallel_slots: Number($("ctrl-parallel").value || 1),
      cache_reuse: Number($("ctrl-cache-reuse").value || 0),
      tensor_split: $("ctrl-tensor-split").value.trim(),
      spec_draft_n_max: Number($("ctrl-draft-n-max").value || 8),
      disable_cuda_graphs: $("ctrl-disable-graphs").checked,
    }),
  });
  pollStatus();
}

async function triggerUnload() {
  await api("/api/unload", { method: "POST" });
  pollStatus();
}

$("btn-load").addEventListener("click", triggerLoad);
$("btn-unload").addEventListener("click", triggerUnload);
$("btn-top-unload").addEventListener("click", triggerUnload);

function syncAutoUnloadBtn(st) {
  const btn = $("btn-auto-unload");
  if (!btn) return;
  const enabled = st.auto_unload_enabled !== false;
  const mins = st.auto_unload_minutes || 15;
  btn.className = `btn btn-sm auto-unload-btn ${enabled ? "on" : "off"}`;
  if (!enabled) {
    btn.textContent = "⏱ Auto-Unload OFF";
  } else if (st.state === "ready" && st.idle_seconds_left != null) {
    const mLeft = Math.ceil(st.idle_seconds_left / 60);
    btn.textContent = `⏱ ${mLeft}m`;
  } else {
    btn.textContent = `⏱ ${mins}m ON`;
  }
}

$("btn-auto-unload").addEventListener("click", async () => {
  const currentlyOn = $("btn-auto-unload").classList.contains("on");
  await api("/api/engine/auto-unload", {
    method: "POST",
    body: JSON.stringify({ enabled: !currentlyOn, minutes: 15 }),
  });
  pollStatus();
});

$("btn-preset-pc2").addEventListener("click", () => {
  $("ctrl-gpus").value = "0";
  $("ctrl-split-mode").value = "layer";
  $("ctrl-tensor-split").value = "";
  $("ctrl-kv-type").value = "q8_0";
  $("ctrl-parallel").value = "1";
  $("ctrl-cache-reuse").value = "256";
  $("ctrl-draft-n-max").value = "3";
  $("ctrl-fa").checked = true;
});

$("btn-preset-server").addEventListener("click", () => {
  $("ctrl-gpus").value = "0,1,2,3,4,5";
  $("ctrl-split-mode").value = "row";
  $("ctrl-tensor-split").value = "1,1,1,1,1,1";
  $("ctrl-kv-type").value = "q8_0";
  $("ctrl-parallel").value = "4";
  $("ctrl-cache-reuse").value = "256";
  $("ctrl-draft-n-max").value = "3";
  $("ctrl-fa").checked = true;
});

/* Vision Image Attachments */
function renderPendingImages() {
  const strip = $("pending-images");
  if (!state.pendingImages.length) {
    strip.classList.add("hidden");
    strip.innerHTML = "";
    return;
  }
  strip.classList.remove("hidden");
  strip.innerHTML = state.pendingImages
    .map(
      (dataUrl, i) => `
      <div class="pending-thumb">
        <img src="${dataUrl}" alt="attachment" />
        <button onclick="removePendingImage(${i})">✕</button>
      </div>`
    )
    .join("");
}

window.removePendingImage = (idx) => {
  state.pendingImages.splice(idx, 1);
  renderPendingImages();
};

function addImageFiles(files) {
  for (const file of files) {
    if (!file.type.startsWith("image/")) continue;
    const reader = new FileReader();
    reader.onload = () => {
      state.pendingImages.push(reader.result);
      renderPendingImages();
    };
    reader.readAsDataURL(file);
  }
}

$("btn-attach-img").addEventListener("click", () => $("image-file-input").click());
$("image-file-input").addEventListener("change", (e) => {
  addImageFiles(e.target.files);
  e.target.value = "";
});

/* Text / HTML / Code File Attachments */
function formatBytes(bytes) {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
}

function renderPendingFiles() {
  const strip = $("pending-files");
  if (!strip) return;
  if (!state.pendingFiles.length) {
    strip.classList.add("hidden");
    strip.innerHTML = "";
    return;
  }
  strip.classList.remove("hidden");
  strip.innerHTML = state.pendingFiles
    .map(
      (f, i) => `
      <span class="file-chip">
        <span>📄 ${escapeHtml(f.name)} (${formatBytes(f.bytes)})</span>
        <button class="file-chip-remove" onclick="removePendingFile(${i})" title="Remove">✕</button>
      </span>`
    )
    .join("");
}

window.removePendingFile = (idx) => {
  state.pendingFiles.splice(idx, 1);
  renderPendingFiles();
};

function addTextFiles(files) {
  for (const file of files) {
    if (file.type && file.type.startsWith("image/")) {
      addImageFiles([file]);
      continue;
    }
    const reader = new FileReader();
    reader.onload = () => {
      const content = String(reader.result || "");
      state.pendingFiles.push({
        name: file.name,
        content,
        bytes: new Blob([content]).size,
      });
      renderPendingFiles();
    };
    reader.readAsText(file);
  }
}

$("btn-attach-file")?.addEventListener("click", () => $("text-file-input")?.click());
$("text-file-input")?.addEventListener("change", (e) => {
  addTextFiles(e.target.files);
  e.target.value = "";
});

const composerEl = $("chat-composer");
if (composerEl) {
  composerEl.addEventListener("dragover", (e) => {
    e.preventDefault();
    composerEl.classList.add("drag-over");
  });
  composerEl.addEventListener("dragleave", () => {
    composerEl.classList.remove("drag-over");
  });
  composerEl.addEventListener("drop", (e) => {
    e.preventDefault();
    composerEl.classList.remove("drag-over");
    if (e.dataTransfer?.files?.length) {
      addTextFiles(e.dataTransfer.files);
    }
  });
}
$("chat-input").addEventListener("paste", (e) => {
  const items = e.clipboardData?.items || [];
  const files = [];
  for (const item of items) {
    if (item.type.startsWith("image/")) {
      const f = item.getAsFile();
      if (f) files.push(f);
    }
  }
  if (files.length) addImageFiles(files);
});

/* Tool Approval */
window.approveToolCall = async (callId, approved) => {
  await api("/api/tools/approve", {
    method: "POST",
    body: JSON.stringify({ call_id: callId, approved }),
  });
  for (const m of state.messages) {
    for (const tc of m.toolCalls || []) {
      if (tc.call_id === callId) {
        tc.requires_approval = false;
        tc.status = approved ? "Running..." : "Denied";
      }
    }
  }
  renderMessages();
};

/* Chat */
function isNearBottom(el, threshold = 80) {
  return el.scrollHeight - el.scrollTop - el.clientHeight < threshold;
}

function renderMessages(forceScrollBottom = false) {
  state.htmlBlocks = [];
  const container = $("chat-messages");
  const prevScrollTop = container.scrollTop;
  const shouldStick = forceScrollBottom || isNearBottom(container);

  let bodyHtml = "";
  if (!state.messages.length) {
    bodyHtml = `
      <div class="empty-state">
        <h2>Volta Studio v2.0</h2>
        <p>Select a GGUF model on the right and click <strong>Load Model</strong>. Paste or attach images for Vision, or enable Tools &amp; Skills in the Goblin Containment panel.</p>
      </div>`;
  } else {
    bodyHtml = state.messages
      .map((m, idx) => {
        const statsHtml = m.stats
          ? `<span class="msg-stats">${m.stats.tok_per_sec} tok/s · TTFT ${m.stats.ttft_ms}ms</span>`
          : "";
        const imagesHtml =
          m.images && m.images.length
            ? `<div class="msg-images">${m.images.map((src) => `<img src="${src}" />`).join("")}</div>`
            : "";
        const filesHtml =
          m.files && m.files.length
            ? `<div class="msg-files">${m.files
                .map(
                  (f) =>
                    `<span class="file-chip">📄 ${escapeHtml(f.name)} (${formatBytes(f.bytes || 0)})</span>`
                )
                .join("")}</div>`
            : "";
        const reasoningHtml = m.reasoning
          ? `<details class="reasoning-box"><summary>Thinking</summary><div>${renderMarkdown(m.reasoning)}</div></details>`
          : "";
        const toolsHtml =
          m.toolCalls && m.toolCalls.length
            ? `<div class="tool-cards">${m.toolCalls
                .map((tc) => {
                  const pending = tc.requires_approval;
                  const approveBtns = pending
                    ? `<div class="tool-approval-bar">
                        <button class="btn btn-primary btn-xs" onclick="approveToolCall('${tc.call_id}', true)">Approve</button>
                        <button class="btn btn-danger btn-xs" onclick="approveToolCall('${tc.call_id}', false)">Deny</button>
                       </div>`
                    : "";
                  const shotHtml = tc.image_url ? `<img class="tool-shot" src="${tc.image_url}" />` : "";
                  const previewBtn = tc.preview_url
                    ? `<div class="tool-approval-bar"><button class="btn btn-primary btn-xs" onclick="openSandboxPreview('${tc.preview_url}')">▶ Live Preview</button></div>`
                    : "";
                  const resultPre =
                    tc.result !== undefined
                      ? `<pre>${escapeHtml(JSON.stringify(tc.result, null, 2))}</pre>`
                      : "";
                  return `
                    <details class="tool-card ${pending ? "pending" : ""}" ${pending || tc.image_url || tc.preview_url ? "open" : ""}>
                      <summary>⚙ ${escapeHtml(tc.name)} ${tc.status ? `(${escapeHtml(tc.status)})` : ""}</summary>
                      <pre>${escapeHtml(JSON.stringify(tc.arguments, null, 2))}</pre>
                      ${approveBtns}
                      ${resultPre}
                      ${shotHtml}
                      ${previewBtn}
                    </details>`;
                })
                .join("")}</div>`
            : "";

        const harnessHtml =
          m.harnessEvents && m.harnessEvents.length
            ? `<div class="harness-events">${m.harnessEvents
                .map(
                  (he) =>
                    `<span class="harness-pill ${he.kind === "block_granted" ? "good" : ""}">🛡 ${escapeHtml(he.message)}</span>`
                )
                .join("")}</div>`
            : "";

        const footerHtml =
          m.role === "assistant"
            ? (() => {
                const s = m.stats || m.liveStats;
                const parts = [];
                if (s) {
                  parts.push(`<span class="tps-badge">⚡ ${s.tok_per_sec ?? 0} tok/s</span>`);
                  if (s.completion_tokens != null) parts.push(`<span>${s.completion_tokens} tok</span>`);
                  if (s.ttft_ms != null) parts.push(`<span>TTFT ${s.ttft_ms}ms</span>`);
                  if (s.prompt_tokens) parts.push(`<span>Prompt ${s.prompt_tokens} tok</span>`);
                  if (s.draft_n > 0) {
                    parts.push(
                      `<span>Draft: ${s.draft_accepted}/${s.draft_n} (${s.draft_accept_pct}% · ${s.draft_rejected} rejected)</span>`
                    );
                  }
                  if (s.harness && s.harness.dispatched > 0) {
                    const sup = s.harness.supervisor_interventions > 0 ? ` · 🛡 ${s.harness.supervisor_interventions}` : "";
                    parts.push(`<span>Calls: ${s.harness.dispatched}/${s.harness.allowance}${sup}</span>`);
                  }
                }
                return `
                  <div class="msg-footer">
                    <div class="msg-footer-stats">${parts.join("")}</div>
                    <div class="msg-footer-actions">
                      <button class="btn btn-secondary btn-xs" type="button" onclick="copyMessageOutput(${idx}, this)" title="Copy full output (reasoning, tools, and response)">📋 Copy</button>
                      <button class="btn btn-secondary btn-xs" type="button" onclick="openMessageInExplorer(${idx})" title="Open sandbox file or folder in Explorer">📂 Explorer</button>
                    </div>
                  </div>`;
              })()
            : "";

        return `
          <div class="msg ${m.role}">
            <div class="msg-role">
              <span>${m.role === "user" ? "You" : "Assistant"}</span>
              ${statsHtml}
            </div>
            ${filesHtml}
            ${imagesHtml}
            ${reasoningHtml}
            ${toolsHtml}
            ${harnessHtml}
            <div class="msg-body">${renderMarkdown(m.content || "")}</div>
            ${footerHtml}
          </div>`;
      })
      .join("");
  }

  const monsterHtml = state.showMonster
    ? `<div id="monster-footer" class="chat-monster-stage-wrap">
         <div id="monster-stage" class="monster-stage mood-idle" title="Click to swap monster"></div>
         <div class="chat-monster-caption">
           <span id="monster-name" class="monster-name"></span>
           <span id="monster-mood" class="monster-mood"></span>
         </div>
       </div>`
    : "";

  container.innerHTML = bodyHtml + monsterHtml;

  if (state.showMonster) {
    renderMonster();
    updateMonsterMood();
    $("monster-stage")?.addEventListener("click", () => {
      monsterIdx = (monsterIdx + 1) % MONSTERS.length;
      localStorage.setItem("volta_monster_idx", String(monsterIdx));
      renderMonster();
    });
  }

  if (shouldStick) {
    container.scrollTop = container.scrollHeight;
  } else {
    container.scrollTop = prevScrollTop;
  }
  syncScrollBottomBtn();
}

function syncScrollBottomBtn() {
  const container = $("chat-messages");
  const btn = $("btn-scroll-bottom");
  if (!container || !btn) return;
  if (isNearBottom(container, 120)) {
    btn.classList.add("hidden");
  } else {
    btn.classList.remove("hidden");
  }
}

$("chat-messages")?.addEventListener("scroll", syncScrollBottomBtn);
$("btn-scroll-bottom")?.addEventListener("click", () => {
  const container = $("chat-messages");
  if (container) {
    container.scrollTo({ top: container.scrollHeight, behavior: "smooth" });
  }
});

async function refreshChatList() {
  const res = await api("/api/chats");
  state.chats = res.chats || [];
  $("chat-list").innerHTML = state.chats
    .map(
      (c) => `
      <div class="chat-item ${c.id === state.activeChatId ? "active" : ""}" onclick="openChat('${c.id}')">
        <span class="chat-item-title">${escapeHtml(c.title)}</span>
        <button class="chat-del-btn" onclick="event.stopPropagation(); deleteChat('${c.id}')">✕</button>
      </div>`
    )
    .join("");
}

function normalizePath(p) {
  return String(p || "").trim().replace(/[\\/]+$/, "").toLowerCase();
}

window.openChat = async (id) => {
  const [chat, notesRes] = await Promise.all([
    api(`/api/chats/${id}`),
    api(`/api/chats/${id}/notes`).catch(() => ({ notes: "" })),
  ]);
  state.activeChatId = chat.id;
  state.chatWorkspaceDir = chat.workspace_dir || null;
  if (chat.max_tool_calls && $("ctrl-max-tool-calls")) {
    $("ctrl-max-tool-calls").value = chat.max_tool_calls;
  }
  state.messages = chat.messages || [];
  state.sessionNotes = notesRes.notes || "";
  const lastWithStats = [...state.messages].reverse().find((m) => m.stats && m.stats.total_tokens);
  state.contextUsedTokens = lastWithStats ? Number(lastWithStats.stats.total_tokens) : 0;
  updateContextMeter();
  renderMessages();
  refreshChatList();

  const activeWs = $("ctrl-workspace-dir")?.value?.trim() || "";
  if (state.chatWorkspaceDir && activeWs && normalizePath(state.chatWorkspaceDir) !== normalizePath(activeWs)) {
    if (
      confirm(
        `This chat belongs to:\n${state.chatWorkspaceDir}\n\nYour current Working Directory is:\n${activeWs}\n\nSwitch Working Directory to match this chat? (Cancel to stay in current folder)`
      )
    ) {
      const saved = await api("/api/workspace", {
        method: "POST",
        body: JSON.stringify({ path: state.chatWorkspaceDir }),
      });
      if ($("ctrl-workspace-dir")) $("ctrl-workspace-dir").value = saved.workspace_dir;
    }
  }
};

window.deleteChat = async (id) => {
  await api(`/api/chats/${id}`, { method: "DELETE" });
  if (state.activeChatId === id) {
    state.activeChatId = null;
    state.messages = [];
    renderMessages();
  }
  refreshChatList();
};

$("btn-new-chat").addEventListener("click", () => {
  state.activeChatId = null;
  state.chatWorkspaceDir = null;
  state.messages = [];
  state.sessionNotes = "";
  state.contextUsedTokens = 0;
  updateContextMeter();
  renderMessages();
  refreshChatList();
});

async function compactContext(isAuto = false) {
  if (state.engineStatus.state !== "ready") {
    if (!isAuto) alert("Load a model before compacting context.");
    return;
  }
  if (state.messages.length < 2) {
    if (!isAuto) alert("Need at least 2 messages to compact.");
    return;
  }
  const btn = $("btn-compact-ctx");
  const prevText = btn.textContent;
  btn.disabled = true;
  btn.textContent = "Compacting...";
  try {
    const res = await api("/api/chat/compact", {
      method: "POST",
      body: JSON.stringify({
        chat_id: state.activeChatId,
        messages: state.messages
          .filter((m) => m.role === "user" || m.role === "assistant")
          .map((m) => ({ role: m.role, content: m.content || "" })),
        existing_notes: state.sessionNotes || "",
        keep_recent: 4,
      }),
    });
    state.activeChatId = res.chat_id;
    state.sessionNotes = res.notes || "";
    state.messages = [
      {
        role: "assistant",
        content: `🗜 **Context compacted** (${res.compacted_count} earlier messages saved to Session Notes). Continuing with recent turns + memory notes.`,
      },
      ...(res.kept_messages || []),
    ];
    state.contextUsedTokens = Math.round((state.contextUsedTokens || 0) * 0.25);
    updateContextMeter();
    renderMessages();
    await saveCurrentChat();
  } catch (err) {
    if (!isAuto) alert(`Compaction failed: ${err.message}`);
  } finally {
    btn.disabled = false;
    btn.textContent = prevText;
  }
}

$("btn-compact-ctx").addEventListener("click", () => compactContext(false));
$("btn-open-notes").addEventListener("click", () => {
  $("notes-textarea").value = state.sessionNotes || "";
  $("notes-modal").classList.remove("hidden");
});
$("btn-close-notes").addEventListener("click", () => $("notes-modal").classList.add("hidden"));
$("btn-save-notes").addEventListener("click", async () => {
  state.sessionNotes = $("notes-textarea").value || "";
  if (state.activeChatId) {
    await api(`/api/chats/${encodeURIComponent(state.activeChatId)}/notes`, {
      method: "POST",
      body: JSON.stringify({ notes: state.sessionNotes }),
    });
  }
  $("notes-modal").classList.add("hidden");
});

/* Sandbox Checkpoints & Rollback */
async function loadCheckpoints() {
  const statusEl = $("checkpoints-status");
  const listEl = $("checkpoints-list");
  const diffEl = $("checkpoint-diff-pre");
  if (!listEl || !statusEl) return;
  diffEl?.classList.add("hidden");
  statusEl.textContent = "Loading sandbox git history...";
  try {
    const data = await api("/api/sandbox/history?limit=25");
    statusEl.textContent = `HEAD: ${data.head || "none"}  ·  Bootable: ${data.latest_bootable || "none"}  ·  Green: ${data.latest_green || "none"}`;
    const commits = data.commits || [];
    if (!commits.length) {
      listEl.innerHTML = `<p class="muted">No sandbox commits yet. Write or upload a file to start tracking.</p>`;
      return;
    }
    listEl.innerHTML = commits
      .map((c) => {
        const tags = (c.tags || [])
          .map((t) => `<span class="${t.startsWith("bootable-") ? "bootable-pill" : "green-pill"}">${escapeHtml(t)}</span>`)
          .join("");
        const ref = c.tags && c.tags.length ? c.tags[0] : c.sha;
        return `
          <div class="checkpoint-row">
            <div class="checkpoint-meta">
              <div class="checkpoint-title">
                <code>${escapeHtml(c.sha)}</code>
                ${tags}
                <span>${escapeHtml(c.message)}</span>
              </div>
              <div class="muted" style="font-size:11px;">${escapeHtml(c.date)}${c.stat ? ` · ${escapeHtml(c.stat)}` : ""}</div>
            </div>
            <div style="display:flex;gap:6px;flex-shrink:0;">
              <button class="btn btn-secondary btn-xs" onclick="viewCheckpointDiff('${escapeHtml(ref)}')">Diff</button>
              <button class="btn btn-primary btn-xs" onclick="restoreCheckpoint('${escapeHtml(ref)}')">↩ Restore</button>
            </div>
          </div>`;
      })
      .join("");
  } catch (err) {
    statusEl.textContent = `Failed to load checkpoints: ${err.message}`;
  }
}

window.viewCheckpointDiff = async (ref) => {
  const diffEl = $("checkpoint-diff-pre");
  if (!diffEl) return;
  diffEl.classList.remove("hidden");
  diffEl.textContent = `Loading diff vs ${ref}...`;
  try {
    const res = await api(`/api/sandbox/diff?ref=${encodeURIComponent(ref)}`);
    diffEl.textContent = res.diff || "(no differences)";
  } catch (err) {
    diffEl.textContent = `Diff error: ${err.message}`;
  }
};

window.restoreCheckpoint = async (ref) => {
  if (!confirm(`Restore sandbox files to ${ref}? (A pre-rollback safety backup commit will be created first.)`)) {
    return;
  }
  try {
    await api("/api/sandbox/rollback", {
      method: "POST",
      body: JSON.stringify({ ref }),
    });
    await loadCheckpoints();
  } catch (err) {
    alert(`Rollback failed: ${err.message}`);
  }
};

$("btn-open-checkpoints")?.addEventListener("click", async () => {
  $("checkpoints-modal")?.classList.remove("hidden");
  await loadCheckpoints();
});
$("btn-close-checkpoints")?.addEventListener("click", () => {
  $("checkpoints-modal")?.classList.add("hidden");
});
$("btn-refresh-checkpoints")?.addEventListener("click", loadCheckpoints);
$("btn-save-checkpoint")?.addEventListener("click", async () => {
  const reason = prompt("Checkpoint label:", "manual checkpoint");
  if (reason === null) return;
  await api("/api/sandbox/checkpoint", {
    method: "POST",
    body: JSON.stringify({ reason: reason.trim() || "manual checkpoint", mark_green: false }),
  });
  await loadCheckpoints();
});
$("btn-mark-green")?.addEventListener("click", async () => {
  await api("/api/sandbox/checkpoint", {
    method: "POST",
    body: JSON.stringify({ reason: "verified known-good", mark_green: true }),
  });
  await loadCheckpoints();
});
$("btn-clean-sandbox")?.addEventListener("click", async () => {
  if (!confirm("Backup current sandbox files to Git and clear the workspace for a fresh run?")) return;
  await api("/api/sandbox/clean", { method: "POST" });
  await loadCheckpoints();
});

/* Project Bible (.volta/MAP.md + .volta/HANDOVER.md) */
async function loadBible() {
  const mapEl = $("bible-map-pre");
  const ta = $("bible-handover-textarea");
  if (!mapEl || !ta) return;
  mapEl.textContent = "Scanning sandbox...";
  try {
    const data = await api("/api/sandbox/bible");
    mapEl.textContent = data.map || "(empty)";
    ta.value = data.handover || "";
  } catch (err) {
    mapEl.textContent = `Failed to load Project Bible: ${err.message}`;
  }
}

$("btn-open-bible")?.addEventListener("click", async () => {
  $("bible-modal")?.classList.remove("hidden");
  await loadBible();
});
$("btn-close-bible")?.addEventListener("click", () => {
  $("bible-modal")?.classList.add("hidden");
});
$("btn-refresh-bible")?.addEventListener("click", loadBible);
$("btn-save-bible")?.addEventListener("click", async () => {
  const ta = $("bible-handover-textarea");
  if (!ta) return;
  await api("/api/sandbox/bible/handover", {
    method: "POST",
    body: JSON.stringify({ handover: ta.value || "" }),
  });
  await loadBible();
});

$("btn-export-chat-json")?.addEventListener("click", () => {
  const payload = {
    id: state.activeChatId || "live",
    title: (state.messages.find((m) => m.role === "user")?.content || "Volta Session").slice(0, 60),
    exported_at: new Date().toISOString(),
    model: state.engineStatus?.model?.name || $("ctrl-model-select")?.value || null,
    session_notes: state.sessionNotes || "",
    messages: state.messages,
  };
  const blob = new Blob([JSON.stringify(payload, null, 2)], { type: "application/json" });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = `volta_session_${state.activeChatId || "live"}.json`;
  a.click();
  URL.revokeObjectURL(url);
});

async function saveCurrentChat() {
  if (!state.messages.length) return;
  const firstUser = state.messages.find((m) => m.role === "user")?.content || "New Chat";
  const title = firstUser.slice(0, 40).replace(/\n/g, " ");
  const saved = await api("/api/chats", {
    method: "POST",
    body: JSON.stringify({
      id: state.activeChatId,
      title,
      model_name: state.engineStatus.model?.name || null,
      workspace_dir: $("ctrl-workspace-dir")?.value?.trim() || null,
      max_tool_calls: Number($("ctrl-max-tool-calls")?.value || 40),
      messages: state.messages,
    }),
  });
  state.activeChatId = saved.id;
  state.chatWorkspaceDir = saved.workspace_dir || state.chatWorkspaceDir;
  refreshChatList();
}

async function sendMessage() {
  const input = $("chat-input");
  const text = input.value.trim();
  const images = [...state.pendingImages];
  const rawFiles = [...state.pendingFiles];
  if (!text && !images.length && !rawFiles.length) return;
  if (state.engineStatus.state !== "ready") {
    alert("Model is not ready yet. Click 'Load Model' and wait for status 'Ready'.");
    return;
  }

  const activeWs = $("ctrl-workspace-dir")?.value?.trim() || "";
  if (state.chatWorkspaceDir && activeWs && normalizePath(state.chatWorkspaceDir) !== normalizePath(activeWs)) {
    if (
      !confirm(
        `Workspace mismatch!\nChat workspace: ${state.chatWorkspaceDir}\nActive workspace: ${activeWs}\n\nClick OK to switch to the chat's workspace before sending, or Cancel to abort.`
      )
    ) {
      return;
    }
    const savedWs = await api("/api/workspace", {
      method: "POST",
      body: JSON.stringify({ path: state.chatWorkspaceDir }),
    });
    if ($("ctrl-workspace-dir")) $("ctrl-workspace-dir").value = savedWs.workspace_dir;
  }

  input.value = "";
  state.pendingImages = [];
  state.pendingFiles = [];
  renderPendingImages();
  renderPendingFiles();

  const uploadedFiles = [];
  for (const f of rawFiles) {
    try {
      const up = await api("/api/sandbox/upload", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ filename: f.name, content: f.content }),
      });
      uploadedFiles.push({
        name: up.name || f.name,
        path: up.path || f.name,
        bytes: up.bytes ?? f.bytes,
        content: f.content,
      });
    } catch (err) {
      uploadedFiles.push({
        name: f.name,
        path: f.name,
        bytes: f.bytes,
        content: f.content,
      });
    }
  }

  state.messages.push({ role: "user", content: text, images, files: uploadedFiles });
  const assistantMsg = { role: "assistant", content: "", reasoning: "", toolCalls: [], harnessEvents: [], stats: null };
  state.messages.push(assistantMsg);
  renderMessages(true);

  state.isGenerating = true;
  state.isGoblinActive = false;
  updateMonsterMood();
  state.abortController = new AbortController();
  $("btn-send").classList.add("hidden");
  $("btn-stop").classList.remove("hidden");

  try {
    const res = await fetch("/api/chat/stream", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Volta-Node": state.activeNodeId || "local",
      },
      signal: state.abortController.signal,
      body: JSON.stringify({
        messages: state.messages.slice(0, -1).map((m) => ({
          role: m.role,
          content: m.content,
          images: m.images || null,
          files: m.files || null,
        })),
        temperature: Number($("ctrl-temp").value),
        max_tokens: Number($("ctrl-max-tokens").value),
        system_prompt: $("ctrl-system").value,
        session_notes: state.sessionNotes || null,
        think_mode: state.thinkMode,
        reasoning_effort: $("ctrl-effort").value,
        tool_modes: getToolModes(),
        active_skills: getActiveSkills(),
        max_tool_calls: Number($("ctrl-max-tool-calls")?.value || 40),
      }),
    });

    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";
    const tReqStart = performance.now();
    let tFirst = null;
    let liveChunks = 0;

    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      const lines = buffer.split("\n\n");
      buffer = lines.pop() || "";

      for (const block of lines) {
        if (!block.startsWith("data: ")) continue;
        const payload = block.slice(6).trim();
        if (payload === "[DONE]") continue;
        const evt = JSON.parse(payload);
        if (evt.type === "delta") {
          assistantMsg.content += evt.content || "";
          assistantMsg.reasoning += evt.reasoning || "";
          if (tFirst === null) tFirst = performance.now();
          liveChunks += 1;
          const elapsedS = Math.max((performance.now() - tFirst) / 1000, 0.05);
          assistantMsg.liveStats = {
            tok_per_sec: (liveChunks / elapsedS).toFixed(1),
            completion_tokens: liveChunks,
            ttft_ms: Math.round(tFirst - tReqStart),
          };
          renderMessages();
        } else if (evt.type === "tool_call") {
          state.isGoblinActive = true;
          updateMonsterMood();
          assistantMsg.toolCalls.push({
            call_id: evt.call_id,
            name: evt.name,
            arguments: evt.arguments,
            requires_approval: evt.requires_approval,
            status: evt.requires_approval ? "Waiting for approval" : "Running...",
          });
          renderMessages();
        } else if (evt.type === "tool_result") {
          state.isGoblinActive = false;
          updateMonsterMood();
          const tc = assistantMsg.toolCalls.find((t) => t.call_id === evt.call_id);
          if (tc) {
            tc.requires_approval = false;
            tc.status = evt.result?.error ? "Error" : evt.result?.denied ? "Denied" : "Done";
            tc.result = evt.result;
            tc.image_url = evt.image_url;
            tc.preview_url = evt.preview_url;
          }
          renderMessages();
        } else if (evt.type === "harness") {
          assistantMsg.harnessEvents.push({ kind: evt.kind, message: evt.message });
          renderMessages();
        } else if (evt.type === "stats") {
          delete assistantMsg.liveStats;
          assistantMsg.stats = evt.stats;
          if (evt.stats?.total_tokens) {
            state.contextUsedTokens = Number(evt.stats.total_tokens);
          }
          if (evt.stats?.ctx_size) {
            state.contextMaxTokens = Number(evt.stats.ctx_size);
          }
          updateContextMeter();
          renderMessages();
        } else if (evt.type === "error") {
          assistantMsg.content += `\n\n**Error:** ${evt.error}`;
          renderMessages();
        }
      }
    }
  } catch (err) {
    if (err.name !== "AbortError") {
      assistantMsg.content += `\n\n**Stream error:** ${err.message}`;
      renderMessages();
    }
  } finally {
    state.isGenerating = false;
    state.isGoblinActive = false;
    updateMonsterMood();
    state.abortController = null;
    $("btn-send").classList.remove("hidden");
    $("btn-stop").classList.add("hidden");
    await saveCurrentChat();
    if (
      $("ctrl-auto-compact")?.checked &&
      state.contextMaxTokens > 0 &&
      state.contextUsedTokens / state.contextMaxTokens >= 0.8 &&
      state.messages.length >= 6
    ) {
      await compactContext(true);
    }
  }
}

$("btn-send").addEventListener("click", sendMessage);
$("btn-stop").addEventListener("click", () => state.abortController?.abort());
$("chat-input").addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.shiftKey) {
    e.preventDefault();
    sendMessage();
  }
});

/* Benchmarks */
async function refreshBenchmarks() {
  const res = await api("/api/benchmarks");
  const rows = res.benchmarks || [];
  $("bench-tbody").innerHTML = rows
    .map(
      (b) => `
      <tr>
        <td><strong>${escapeHtml(b.model_name)}</strong></td>
        <td>${b.size_gb} GB</td>
        <td>${b.flash_attn ? "ON" : "OFF"}</td>
        <td><strong>${b.pp_tps ?? "—"}</strong> tok/s</td>
        <td><strong>${b.tg_tps ?? "—"}</strong> tok/s</td>
      </tr>`
    )
    .join("");
}

async function triggerBenchmark() {
  const modelPath = $("bench-model-select").value;
  if (!modelPath) return;
  const st = $("bench-status");
  st.textContent = "Unloading active server and running llama-bench.exe on V100S (takes ~25s)...";
  st.classList.remove("hidden");
  $("btn-run-bench").disabled = true;
  try {
    await api("/api/bench", {
      method: "POST",
      body: JSON.stringify({ model_path: modelPath, gpu_layers: 99, flash_attn: true }),
    });
    await refreshBenchmarks();
    st.textContent = "Benchmark complete!";
  } catch (err) {
    st.textContent = `Benchmark failed: ${err.message}`;
  } finally {
    $("btn-run-bench").disabled = false;
  }
}
$("btn-run-bench").addEventListener("click", triggerBenchmark);

/* Normy Bench */
document.querySelectorAll(".bench-subtab").forEach((btn) => {
  btn.addEventListener("click", () => {
    document.querySelectorAll(".bench-subtab").forEach((b) => b.classList.remove("active"));
    document.querySelectorAll(".bench-subpanel").forEach((p) => p.classList.remove("active"));
    btn.classList.add("active");
    $(`bench-sub-${btn.dataset.sub}`).classList.add("active");
    if (btn.dataset.sub === "normy") {
      loadNormyPacks();
      refreshNormyStudies();
    }
  });
});

async function loadNormyPacks() {
  const sel = $("normy-pack-select");
  if (sel.options.length) return;
  try {
    const res = await api("/api/normy/packs");
    sel.innerHTML = (res.packs || [])
      .map((p) => `<option value="${escapeHtml(p.id)}">${escapeHtml(p.name)}</option>`)
      .join("");
    state.gpuMaxTemp = Math.max(0, ...data.gpus.map((g) => g.temp_c || 0));
    updateMonsterMood();
  } catch {
    /* ignore */
  }
}

async function refreshNormyStudies() {
  try {
    const res = await api("/api/normy/studies");
    const rows = res.studies || [];
    $("normy-tbody").innerHTML = rows
      .map((s) => {
        const srcBadge =
          s.source === "volta"
            ? `<span class="badge accent">Volta</span>`
            : `<span class="badge">Legacy</span>`;
        return `
          <tr>
            <td>${srcBadge}</td>
            <td><strong>${escapeHtml(s.name)}</strong><div class="muted">${escapeHtml(s.model)}</div></td>
            <td>${escapeHtml(s.suite)}</td>
            <td><strong>${s.passed} / ${s.graded}</strong> <span class="muted">(${s.total} total)</span></td>
            <td>${s.pending > 0 ? `<span class="badge warn">${s.pending}</span>` : "0"}</td>
            <td><button class="btn btn-secondary btn-xs" onclick="inspectNormyStudy('${escapeHtml(s.id)}')">Inspect</button></td>
          </tr>`;
      })
      .join("");
    state.gpuMaxTemp = Math.max(0, ...data.gpus.map((g) => g.temp_c || 0));
    updateMonsterMood();
  } catch {
    /* ignore */
  }
}

async function pollNormyActive() {
  try {
    const act = await api("/api/normy/active");
    const banner = $("normy-active-banner");
    const runBtn = $("btn-run-normy");
    const stopBtn = $("btn-stop-normy");
    if (act.running) {
      banner.classList.remove("hidden");
      banner.textContent = `Running ${act.name} — ${act.completed}/${act.total} cases (current: ${act.current_case})...`;
      runBtn.disabled = true;
      stopBtn.classList.remove("hidden");
      setTimeout(pollNormyActive, 1500);
    } else {
      banner.classList.add("hidden");
      runBtn.disabled = false;
      stopBtn.classList.add("hidden");
      refreshNormyStudies();
    }
  } catch {
    /* ignore */
  }
}

$("btn-run-normy").addEventListener("click", async () => {
  try {
    await api("/api/normy/run", {
      method: "POST",
      body: JSON.stringify({
        pack_id: $("normy-pack-select").value || "hard-mode",
        think_mode: $("normy-think-select").value || "auto",
      }),
    });
    pollNormyActive();
  } catch (err) {
    alert(`Cannot start Normy study: ${err.message}`);
  }
});

$("btn-stop-normy").addEventListener("click", async () => {
  await api("/api/normy/stop", { method: "POST" });
});

let activeInspectStudyId = null;

window.inspectNormyStudy = async (studyId) => {
  activeInspectStudyId = studyId;
  const res = await api(`/api/normy/studies/${encodeURIComponent(studyId)}`);
  const study = res.study;
  $("normy-modal-title").textContent = `${study.name || study.model} (${study.suite || ""})`;
  const canGrade = study.source === "volta";

  const judgeCtrls = $("normy-judge-controls");
  if (canGrade) {
    judgeCtrls.classList.remove("hidden");
    const jSel = $("normy-judge-node");
    jSel.innerHTML = (state.nodes || [])
      .map((n) => `<option value="${escapeHtml(n.id)}">Judge: ${escapeHtml(n.name)}</option>`)
      .join("");
  } else {
    judgeCtrls.classList.add("hidden");
  }

  $("normy-modal-body").innerHTML = (study.rows || [])
    .map((r, idx) => {
      const g = r.grade;
      const gradeBadge =
        g === 3
          ? `<span class="badge good">PASS (3)</span>`
          : g === 0 || g === 1 || g === 2
          ? `<span class="badge warn">Grade ${g}</span>`
          : `<span class="badge">${escapeHtml(r.status || "Pending")}</span>`;
      const ans = (r.responses && r.responses.length ? r.responses[r.responses.length - 1].answer : "") || "";
      const checkJson = r.check || r.trace ? JSON.stringify(r.check || { trace: r.trace }, null, 2) : "";
      const rubricHtml = r.rubric
        ? `<div class="muted" style="margin-top:6px;"><strong>Rubric:</strong> ${escapeHtml(r.rubric)}</div>`
        : "";
      const judgedHtml = r.judgedBy
        ? `<div class="muted" style="margin-top:4px;color:var(--accent);"><strong>Judged by:</strong> ${escapeHtml(r.judgedBy)}</div>`
        : "";
      const judgeBtn =
        canGrade && r.rubric
          ? `<button class="btn btn-primary btn-xs" onclick="judgeNormyRow('${escapeHtml(study.id)}', ${idx})">⚖ Judge</button>`
          : "";
      const gradeBar = canGrade
        ? `<div class="normy-grade-bar">
             <span class="muted">Grade:</span>
             ${[0, 1, 2, 3].map((v) => `<button class="btn btn-secondary btn-xs" onclick="submitNormyGrade('${escapeHtml(study.id)}', ${idx}, ${v})">${v}</button>`).join("")}
             ${judgeBtn}
             <input id="normy-note-${idx}" type="text" placeholder="Optional review note..." value="${escapeHtml(r.note || "")}" style="flex:1;padding:3px 7px;font-size:12px;" />
           </div>`
        : "";

      return `
        <details class="normy-case-card">
          <summary>
            <span>${escapeHtml(r.caseId || `Case ${idx + 1}`)} · ${escapeHtml(r.group || "")}</span>
            <span>${gradeBadge} <span class="muted">${r.elapsedMs ? (r.elapsedMs / 1000).toFixed(1) + "s" : ""}</span></span>
          </summary>
          <div class="muted" style="margin-top:8px;"><strong>Prompt:</strong></div>
          <pre>${escapeHtml(r.prompt || "")}</pre>
          <div class="muted"><strong>Model Answer:</strong></div>
          <pre>${escapeHtml(ans)}</pre>
          ${checkJson ? `<div class="muted"><strong>Grader / Trace:</strong></div><pre>${escapeHtml(checkJson)}</pre>` : ""}
          ${rubricHtml}
          ${judgedHtml}
          ${gradeBar}
        </details>`;
    })
    .join("");
  $("normy-modal").classList.remove("hidden");
};

window.judgeNormyRow = async (studyId, rowIndex) => {
  const judgeNodeId = $("normy-judge-node")?.value || "local";
  const btn = $("btn-normy-judge");
  btn.disabled = true;
  btn.textContent = "Judging...";
  try {
    await api(`/api/normy/studies/${encodeURIComponent(studyId)}/judge`, {
      method: "POST",
      body: JSON.stringify({ row_index: rowIndex, judge_node_id: judgeNodeId, only_pending: false }),
    });
    await window.inspectNormyStudy(studyId);
    await refreshNormyStudies();
  } catch (err) {
    alert(`Judge failed: ${err.message}`);
  } finally {
    btn.disabled = false;
    btn.textContent = "⚖ Auto-Grade Pending";
  }
};

$("btn-normy-judge").addEventListener("click", async () => {
  if (!activeInspectStudyId) return;
  const judgeNodeId = $("normy-judge-node")?.value || "local";
  const btn = $("btn-normy-judge");
  btn.disabled = true;
  btn.textContent = "Judging pending...";
  try {
    await api(`/api/normy/studies/${encodeURIComponent(activeInspectStudyId)}/judge`, {
      method: "POST",
      body: JSON.stringify({ judge_node_id: judgeNodeId, only_pending: true }),
    });
    await window.inspectNormyStudy(activeInspectStudyId);
    await refreshNormyStudies();
  } catch (err) {
    alert(`Auto-grade failed: ${err.message}`);
  } finally {
    btn.disabled = false;
    btn.textContent = "⚖ Auto-Grade Pending";
  }
});

window.submitNormyGrade = async (studyId, rowIndex, grade) => {
  const note = $(`normy-note-${rowIndex}`)?.value || "";
  await api(`/api/normy/studies/${encodeURIComponent(studyId)}/grade`, {
    method: "POST",
    body: JSON.stringify({ row_index: rowIndex, grade, note }),
  });
  await window.inspectNormyStudy(studyId);
  await refreshNormyStudies();
};

$("btn-close-normy").addEventListener("click", () => $("normy-modal").classList.add("hidden"));

/* Logs & Engine Updater */
async function refreshLogs() {
  const res = await api("/api/logs");
  const pre = $("logs-output");
  pre.textContent = (res.lines || []).join("\n") || "(No logs yet)";
  pre.scrollTop = pre.scrollHeight;
}
$("btn-refresh-logs").addEventListener("click", refreshLogs);

async function refreshEngineInfo() {
  try {
    const info = await api("/api/engine/info");
    $("engine-commit-info").textContent = `Commit ${info.commit} (${info.date || "unknown"}) — ${info.subject || ""}`;
    const btn = $("btn-update-engine");
    if (info.state === "updating") {
      btn.disabled = true;
      btn.textContent = "Rebuilding sm_70...";
      $("engine-update-logs-wrap").classList.remove("hidden");
      refreshUpdateLogs();
    } else {
      btn.disabled = false;
      btn.textContent = "Pull & Rebuild llama.cpp (sm_70)";
    }
  } catch {
    /* ignore */
  }
}

async function refreshUpdateLogs() {
  const res = await api("/api/engine/update-logs");
  const pre = $("engine-update-logs");
  pre.textContent = (res.lines || []).join("\n") || "(Waiting for build output...)";
  pre.scrollTop = pre.scrollHeight;
  if (res.state === "updating") {
    setTimeout(refreshUpdateLogs, 1500);
  } else {
    refreshEngineInfo();
  }
}

$("btn-update-engine").addEventListener("click", async () => {
  $("engine-update-logs-wrap").classList.remove("hidden");
  await api("/api/engine/update", { method: "POST" });
  refreshEngineInfo();
  refreshUpdateLogs();
});

/* Discover (Hugging Face) */
let selectedHfRepo = null;
let knownDoneDownloads = new Set();

async function searchHf(query) {
  const q = (query ?? $("hf-search-input").value).trim();
  $("hf-repo-list").innerHTML = `<div class="muted">Searching Hugging Face...</div>`;
  try {
    const res = await api(`/api/hf/search?q=${encodeURIComponent(q)}&limit=20`);
    const repos = res.repos || [];
    if (!repos.length) {
      $("hf-repo-list").innerHTML = `<div class="muted">No GGUF repositories found.</div>`;
      return;
    }
    $("hf-repo-list").innerHTML = repos
      .map(
        (r) => `
        <div class="hf-repo-card ${r.repo_id === selectedHfRepo ? "active" : ""}" onclick="selectHfRepo('${escapeHtml(r.repo_id)}')">
          <div><strong>${escapeHtml(r.repo_id)}</strong></div>
          <div class="badges">
            <span class="badge">⬇ ${Number(r.downloads || 0).toLocaleString()}</span>
            <span class="badge">♥ ${Number(r.likes || 0).toLocaleString()}</span>
          </div>
        </div>`
      )
      .join("");
  } catch (err) {
    $("hf-repo-list").innerHTML = `<div class="muted">Search error: ${escapeHtml(err.message)}</div>`;
  }
}

window.selectHfRepo = async (repoId) => {
  selectedHfRepo = repoId;
  $("hf-files-title").textContent = repoId;
  $("hf-file-list").innerHTML = `<div class="muted">Loading GGUF files...</div>`;
  try {
    const res = await api(`/api/hf/files?repo_id=${encodeURIComponent(repoId)}`);
    const allFiles = [...(res.files || []), ...(res.mmprojs || [])];
    if (!allFiles.length) {
      $("hf-file-list").innerHTML = `<div class="muted">No .gguf files found in this repo.</div>`;
      return;
    }
    $("hf-file-list").innerHTML = allFiles
      .map((f) => {
        const fitBadge = f.fits_v100s
          ? `<span class="badge good">Fits V100S 32GB</span>`
          : `<span class="badge warn">Partial Offload</span>`;
        return `
          <div class="hf-file-card">
            <div>
              <div><strong>${escapeHtml(f.filename)}</strong></div>
              <div class="badges" style="margin-top:4px;">
                <span class="badge accent">${f.size_gb} GB</span>
                <span class="badge">${escapeHtml(f.quant)}</span>
                ${fitBadge}
              </div>
            </div>
            <button class="btn btn-primary btn-sm" onclick="startHfDownload('${escapeHtml(repoId)}', '${escapeHtml(f.path)}')">Download</button>
          </div>`;
      })
      .join("");
  } catch (err) {
    $("hf-file-list").innerHTML = `<div class="muted">Error: ${escapeHtml(err.message)}</div>`;
  }
};

window.startHfDownload = async (repoId, filename) => {
  await api("/api/hf/download", {
    method: "POST",
    body: JSON.stringify({ repo_id: repoId, filename }),
  });
  refreshHfDownloads();
};

window.cancelHfDownload = async (jobId) => {
  await api(`/api/hf/downloads/${jobId}/cancel`, { method: "POST" });
  refreshHfDownloads();
};

async function refreshHfDownloads() {
  try {
    const res = await api("/api/hf/downloads");
    const jobs = res.jobs || [];
    const panel = $("hf-downloads-panel");
    if (!jobs.length) {
      panel.classList.add("hidden");
      return;
    }
    panel.classList.remove("hidden");
    let anyActive = false;
    let newlyDone = false;
    for (const j of jobs) {
      if (j.status === "downloading") anyActive = true;
      if (j.status === "done" && !knownDoneDownloads.has(j.id)) {
        knownDoneDownloads.add(j.id);
        newlyDone = true;
      }
    }
    if (newlyDone) loadModels();

    $("hf-downloads-list").innerHTML = jobs
      .map(
        (j) => `
        <div class="dl-item">
          <div class="dl-row">
            <strong>${escapeHtml(j.filename)}</strong>
            <span class="muted">${j.status === "downloading" ? `${j.percent}% · ${j.speed_mbps} MB/s` : j.status.toUpperCase()}</span>
          </div>
          <div class="dl-bar"><div class="dl-fill" style="width:${j.percent || 0}%"></div></div>
          ${j.status === "downloading" ? `<div class="dl-row"><span class="muted">${escapeHtml(j.repo_id)}</span><button class="btn btn-danger btn-xs" onclick="cancelHfDownload('${j.id}')">Cancel</button></div>` : ""}
          ${j.error ? `<div class="muted" style="color:#fca5a5;">${escapeHtml(j.error)}</div>` : ""}
        </div>`
      )
      .join("");

    if (anyActive) {
      setTimeout(refreshHfDownloads, 1500);
    }
  } catch {
    /* ignore */
  }
}

$("btn-hf-search").addEventListener("click", () => searchHf());
$("hf-search-input").addEventListener("keydown", (e) => {
  if (e.key === "Enter") searchHf();
});
document.querySelectorAll(".hf-preset").forEach((btn) => {
  btn.addEventListener("click", () => {
    $("hf-search-input").value = btn.dataset.q;
    searchHf(btn.dataset.q);
  });
});

/* Multi-Rig Node Switcher */
async function loadNodes() {
  try {
    const res = await api("/api/nodes");
    state.nodes = res.nodes || [];
    const sel = $("node-select");
    const prev = state.activeNodeId;
    sel.innerHTML = state.nodes
      .map((n) => {
        const dot = n.online ? "●" : "○";
        return `<option value="${escapeHtml(n.id)}">${dot} ${escapeHtml(n.name)}</option>`;
      })
      .join("");
    if (state.nodes.some((n) => n.id === prev)) {
      sel.value = prev;
    } else {
      state.activeNodeId = "local";
      sel.value = "local";
    }
    renderNodesList();
  } catch {
    /* ignore */
  }
}

function renderNodesList() {
  const list = $("nodes-list");
  if (!list) return;
  list.innerHTML = state.nodes
    .map((n) => {
      const statusBadge = n.online
        ? `<span class="badge good">Online · ${escapeHtml(n.gpu_summary || "")}</span>`
        : `<span class="badge warn">Offline</span>`;
      const actions =
        n.id === "local"
          ? `<span class="muted">Primary</span>`
          : `<button class="btn btn-secondary btn-xs" onclick="editNode('${escapeHtml(n.id)}')">Edit</button>
             <button class="btn btn-danger btn-xs" onclick="deleteNode('${escapeHtml(n.id)}')">Delete</button>`;
      return `
        <div class="node-row">
          <div>
            <div><strong>${escapeHtml(n.name)}</strong> ${statusBadge}</div>
            <div class="muted">${escapeHtml(n.url)} ${n.description ? "· " + escapeHtml(n.description) : ""}</div>
          </div>
          <div style="display:flex;gap:6px;">${actions}</div>
        </div>`;
    })
    .join("");
}

window.editNode = (id) => {
  const n = state.nodes.find((x) => x.id === id);
  if (!n) return;
  $("node-form-id").value = n.id;
  $("node-form-name").value = n.name;
  $("node-form-url").value = n.url;
  $("node-form-desc").value = n.description || "";
};

window.deleteNode = async (id) => {
  await api(`/api/nodes/${encodeURIComponent(id)}`, { method: "DELETE" });
  if (state.activeNodeId === id) {
    state.activeNodeId = "local";
  }
  await loadNodes();
};

$("node-select").addEventListener("change", async (e) => {
  state.activeNodeId = e.target.value || "local";
  await Promise.all([pollGpu(), pollStatus(), loadModels(), refreshBenchmarks(), refreshEngineInfo()]);
});

$("btn-manage-nodes").addEventListener("click", async () => {
  $("nodes-modal").classList.remove("hidden");
  await loadNodes();
});
$("btn-close-nodes").addEventListener("click", () => $("nodes-modal").classList.add("hidden"));
$("btn-refresh-nodes").addEventListener("click", loadNodes);
$("btn-node-reset").addEventListener("click", () => {
  $("node-form-id").value = "";
  $("node-form").reset();
});
$("node-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  await api("/api/nodes", {
    method: "POST",
    body: JSON.stringify({
      id: $("node-form-id").value || null,
      name: $("node-form-name").value,
      url: $("node-form-url").value,
      description: $("node-form-desc").value,
    }),
  });
  $("node-form-id").value = "";
  $("node-form").reset();
  await loadNodes();
});

/* 64px Pixel-Art GUI Critters */
const MONSTERS = [
  { name: "Capybara", sprite: "/static/sprites/capybara.png" },
  { name: "Squirrel", sprite: "/static/sprites/squirrel.png" },
  { name: "Sparrow", sprite: "/static/sprites/bird.png" },
];

let monsterIdx = Number(localStorage.getItem("volta_monster_idx") || 0) % MONSTERS.length;

function renderMonster() {
  const stage = $("monster-stage");
  const nameEl = $("monster-name");
  if (!stage || !nameEl) return;
  const m = MONSTERS[monsterIdx];
  stage.innerHTML = `<div class="monster-sprite" style="background-image:url('${m.sprite}')"></div>`;
  nameEl.textContent = m.name;
}

function updateMonsterMood() {
  const stage = $("monster-stage");
  const moodEl = $("monster-mood");
  if (!stage || !moodEl) return;

  let cls = "mood-idle";
  let rowCls = "row-idle";
  let text = "Sleeping zZz";
  const st = state.engineStatus?.state || "idle";

  if (state.isGoblinActive) {
    cls = "mood-goblin";
    rowCls = "row-active";
    text = "Goblin Tool!";
  } else if (state.isGenerating) {
    cls = "mood-generating";
    rowCls = "row-active";
    text = "Cooking tok/s!";
  } else if (st === "error") {
    cls = "mood-error";
    rowCls = "row-idle";
    text = "Bonked (Error)";
  } else if (st === "loading") {
    cls = "mood-loading";
    rowCls = "row-active";
    text = "Loading VRAM...";
  } else if (state.gpuMaxTemp >= 80) {
    cls = "mood-hot";
    rowCls = "row-idle";
    text = `Toasty (${Math.round(state.gpuMaxTemp)}°C)`;
  } else if (st === "ready") {
    cls = "mood-ready";
    rowCls = "row-idle";
    text = "Ready & Vibing";
  }

  stage.className = `monster-stage ${cls} ${rowCls}`;
  moodEl.textContent = text;
}

function syncMonsterToggleBtn() {
  const btn = $("btn-toggle-monster");
  if (!btn) return;
  btn.className = `btn btn-sm auto-unload-btn ${state.showMonster ? "on" : "off"}`;
  btn.title = state.showMonster ? "Hide GUI Monster" : "Show GUI Monster";
}

$("btn-toggle-monster")?.addEventListener("click", () => {
  state.showMonster = !state.showMonster;
  localStorage.setItem("volta_show_monster", String(state.showMonster));
  syncMonsterToggleBtn();
  renderMessages();
});

/* Working Directory */
async function loadWorkspace() {
  const input = $("ctrl-workspace-dir");
  if (!input) return;
  try {
    const res = await api("/api/workspace");
    input.value = res.workspace_dir || "";
  } catch {}
}

$("btn-browse-workspace")?.addEventListener("click", async () => {
  const res = await api("/api/workspace/browse", { method: "POST" });
  if (res.path) {
    $("ctrl-workspace-dir").value = res.path;
    const saved = await api("/api/workspace", {
      method: "POST",
      body: JSON.stringify({ path: res.path }),
    });
    $("ctrl-workspace-dir").value = saved.workspace_dir;
    if (!state.activeChatId) state.chatWorkspaceDir = null;
  }
});

$("btn-set-workspace")?.addEventListener("click", async () => {
  const val = $("ctrl-workspace-dir")?.value?.trim() || "";
  try {
    const saved = await api("/api/workspace", {
      method: "POST",
      body: JSON.stringify({ path: val || null }),
    });
    $("ctrl-workspace-dir").value = saved.workspace_dir;
    if (!state.activeChatId) state.chatWorkspaceDir = null;
  } catch (err) {
    alert(`Failed to set working directory: ${err.message}`);
  }
});

$("btn-reset-workspace")?.addEventListener("click", async () => {
  const saved = await api("/api/workspace", {
    method: "POST",
    body: JSON.stringify({ path: null }),
  });
  $("ctrl-workspace-dir").value = saved.workspace_dir;
  if (!state.activeChatId) state.chatWorkspaceDir = null;
});

/* Boot */
(async function init() {
  syncMonsterToggleBtn();
  renderMessages(true);
  await loadNodes();
  await Promise.all([loadModels(), loadSkills(), loadWorkspace(), refreshChatList(), pollGpu(), pollStatus(), refreshBenchmarks()]);
  setInterval(pollGpu, 2000);
  setInterval(pollStatus, 1500);
  setInterval(() => {
    if ($("view-logs").classList.contains("active")) refreshLogs();
  }, 2000);
})();
