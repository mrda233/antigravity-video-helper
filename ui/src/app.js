/* global App, applyDocumentTheme, applyHostStyleVariables */

const app = new App({ name: "antigravity-video-helper", version: "0.1.0" }, {});
const $ = (id) => document.getElementById(id);

let state = {
  env: null,
  settings: { custom_ffmpeg: "", last_output_dir: "", aligner_python: "", aligner_model_path: "" },
  projects: [],
  active_project_id: "",
  active_project_path: "",
  active_project: null,
};

let selectedTrackId = "";
let selectedCueIndex = null;
let dirtyCues = new Map(); // cue.index -> patch object
let imageCache = new Map(); // path -> { ok, data_url, error }
let toastTimer = null;
let isGlobalSurface = false;

// ArcTime Player & Timeline State
let tlPxPerSec = 45;
let tlPlayheadSec = 0;
let tlDurationSec = 30;
let tlPeaksU8 = new Uint8Array(0);
let tlPeaksPerSec = 20;
let tlProxyCache = new Map(); // key -> { blobUrl, rawBytes, peaksU8, peaksPerSec, duration_sec, cache_id }
let tlLoadedKey = "";
let tlLoadingKey = "";
let tlRafId = null;
let tlVolume = 1.0;
let tlMuted = false;
let tlUseWebAudio = false;
let tlAudioCtx = null;
let tlAudioBuffer = null;
let tlAudioBufferKey = "";
let tlAudioSource = null;
let tlGainNode = null;
let tlWaPlaying = false;
let tlWaStartCtxTime = 0;
let tlWaStartOffset = 0;
let tlWaRate = 1.0;
let tlWorkingCues = null;
let tlWorkingTrackId = "";
let tlWorkingCuesSig = "";
let aiJobPollTimer = null;
let aiJobElapsedTimer = null;
let aiJobHideTimer = null;
let aiJobActiveId = "";
let aiJobClientStartMs = 0;
let aiJobRunning = false;
let tlPendingQueue = []; // [{ id, raw, text_ja, text_zh, speaker_hint, cue_type }]
let tlMode = "select"; // "select" | "spot" | "razor"
let tlRazorPreview = null; // { cue, splitSec, ratio, valid }
let tlEditingCueIndex = null;
let tlActiveBrushSpeaker = "";
let tlManualSpeakers = new Set(); // speakers added manually during session
let tlSpeakerStylesDirty = false;
let tlUndoStack = [];
let tlDirtyCount = 0;
let tlDragState = null;
let tlLastMouse = { x: 0, y: 0, inside: false };
const TL_MIN_CUE_DUR = 0.2;
const TL_MIN_SPOT_DUR = 0.15;
const TL_MAX_UNDO = 40;
const AUTO_SPEAKER_COLORS = [
  "#38BDF8",
  "#F472B6",
  "#FACC15",
  "#4ADE80",
  "#C084FC",
  "#FB923C",
  "#2DD4BF",
  "#F87171",
  "#A3E635",
  "#818CF8",
];

function showToast(msg, isError = false) {
  const el = $("toast");
  if (!el) return;
  el.textContent = String(msg || "");
  el.classList.toggle("err", !!isError);
  el.classList.add("show");
  if (toastTimer) clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.remove("show"), 3000);
}

async function copyTextSafe(text) {
  const value = String(text || "");
  if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
    try {
      await navigator.clipboard.writeText(value);
      return true;
    } catch {
      // Fallback below
    }
  }
  try {
    const ta = document.createElement("textarea");
    ta.value = value;
    ta.setAttribute("readonly", "");
    ta.style.position = "fixed";
    ta.style.left = "-9999px";
    ta.style.top = "-9999px";
    document.body.appendChild(ta);
    ta.select();
    const ok = document.execCommand("copy");
    document.body.removeChild(ta);
    return ok;
  } catch {
    return false;
  }
}

function showInfoTooltip(anchorEl, audioPath) {
  const tip = $("info-tooltip");
  if (!tip || !anchorEl) return;
  const pathText = String(audioPath || "").trim();
  tip.innerHTML = pathText
    ? `<div>${escapeHtml(pathText)}</div><div class="tip-hint">点击复制音频路径</div>`
    : `<div>未绑定音频</div><div class="tip-hint">点击可提示未绑定</div>`;
  tip.classList.add("show");
  const rect = anchorEl.getBoundingClientRect();
  const tipRect = tip.getBoundingClientRect();
  const vw = window.innerWidth;
  const vh = window.innerHeight;
  let left = rect.right + 8;
  let top = rect.top - Math.max(0, tipRect.height - rect.height);
  if (left + tipRect.width > vw - 8) left = Math.max(8, rect.left - tipRect.width - 8);
  if (top < 8) top = Math.min(vh - tipRect.height - 8, rect.bottom + 6);
  if (top + tipRect.height > vh - 8) top = Math.max(8, vh - tipRect.height - 8);
  tip.style.left = `${left}px`;
  tip.style.top = `${top}px`;
}

function hideInfoTooltip() {
  const tip = $("info-tooltip");
  if (tip) tip.classList.remove("show");
}

function applyTheme(ctx) {
  if (!ctx) return;
  if (ctx.theme) applyDocumentTheme(ctx.theme);
  if (ctx.styles && ctx.styles.variables) {
    applyHostStyleVariables(ctx.styles.variables);
  }
  const safeTop = (ctx.safeAreaInsets && Number(ctx.safeAreaInsets.top)) || 0;
  // In Antigravity global view, the host's top floating bar covers ~48px of the iframe top.
  const topInset = isGlobalSurface ? Math.max(52, safeTop) : safeTop;
  document.documentElement.style.setProperty("--host-top-inset", `${topInset}px`);
}

async function callAppTool(name, args = {}) {
  const res = await app.callServerTool({ name, arguments: args });
  if (res && res.isError) {
    const txt = (res.content && res.content[0] && res.content[0].text) || "Tool error";
    throw new Error(txt);
  }
  if (res && res.structuredContent) return res.structuredContent;
  const txt = res && res.content && res.content[0] && res.content[0].text;
  if (txt) {
    try {
      return JSON.parse(txt);
    } catch {
      return { ok: true, text: txt };
    }
  }
  return { ok: true };
}

function getActiveProject() {
  return state.active_project || null;
}

function getSelectedTrack() {
  const proj = getActiveProject();
  if (!proj || !Array.isArray(proj.tracks) || !proj.tracks.length) return null;
  const found = proj.tracks.find((t) => t.track_id === selectedTrackId);
  if (found) return found;
  selectedTrackId = proj.tracks[0].track_id;
  return proj.tracks[0];
}

function formatSec(sec) {
  if (sec === null || sec === undefined || Number.isNaN(Number(sec))) return "--:--";
  const total = Math.max(0, Math.floor(Number(sec)));
  const m = Math.floor(total / 60);
  const s = total % 60;
  return `${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
}

function formatSecTenths(sec) {
  if (sec === null || sec === undefined || !Number.isFinite(Number(sec))) return "00:00.0";
  const v = Math.max(0, Number(sec));
  const m = Math.floor(v / 60);
  const s = v - m * 60;
  return `${String(m).padStart(2, "0")}:${s < 10 ? "0" : ""}${s.toFixed(1)}`;
}

function formatSecPrecise(sec) {
  if (sec === null || sec === undefined || !Number.isFinite(Number(sec))) return "--:--.--";
  const v = Math.max(0, Number(sec));
  const m = Math.floor(v / 60);
  const s = v - m * 60;
  return `${String(m).padStart(2, "0")}:${s < 10 ? "0" : ""}${s.toFixed(2)}`;
}

function formatTimecodeMs(sec) {
  if (sec === null || sec === undefined || !Number.isFinite(Number(sec))) return "00:00:00.000";
  const totalMs = Math.max(0, Math.round(Number(sec) * 1000));
  const ms = totalMs % 1000;
  const totalSec = Math.floor(totalMs / 1000);
  const s = totalSec % 60;
  const totalMin = Math.floor(totalSec / 60);
  const m = totalMin % 60;
  const h = Math.floor(totalMin / 60);
  return `${String(h).padStart(2, "0")}:${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}.${String(ms).padStart(3, "0")}`;
}

function isTypingElement(el) {
  if (!el) return false;
  const tag = (el.tagName || "").toUpperCase();
  if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return true;
  return !!el.isContentEditable;
}

function b64ToUint8Array(b64) {
  if (!b64) return new Uint8Array(0);
  const bin = atob(b64);
  const bytes = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
  return bytes;
}

function cloneCues(cues) {
  return (cues || []).map((c) => ({ ...c }));
}

function cloneQueue(queue) {
  return (queue || []).map((q) => ({ ...q }));
}

function pickNextSpeakerColor(proj) {
  const styles = (proj && proj.speaker_styles) || {};
  const used = new Set(Object.values(styles).map((s) => String((s && s.primary_color) || "").toUpperCase()));
  for (const c of AUTO_SPEAKER_COLORS) {
    if (!used.has(c.toUpperCase())) return c;
  }
  const idx = Object.keys(styles).length % AUTO_SPEAKER_COLORS.length;
  return AUTO_SPEAKER_COLORS[idx];
}

function ensureSpeakerStyleLocal(proj, spkName, preferredColor = "") {
  const name = String(spkName || "").trim();
  if (!proj || !name) return "";
  if (!proj.speaker_styles) proj.speaker_styles = {};
  if (!proj.speaker_styles[name]) {
    proj.speaker_styles[name] = {
      primary_color: (preferredColor || pickNextSpeakerColor(proj)).toUpperCase(),
      outline_color: "#111111",
    };
    tlSpeakerStylesDirty = true;
  }
  tlManualSpeakers.add(name);
  return proj.speaker_styles[name].primary_color || "#38BDF8";
}

function extractSpeakerPrefix(line) {
  const s = String(line || "").trim();
  if (!s) return { speaker: "", text: "" };
  const m = s.match(/^([^：:\r\n]{1,20})[：:]\s*(.+)$/);
  if (!m) return { speaker: "", text: s };
  const head = m[1].trim();
  const body = m[2].trim();
  if (!head || /^(https?|ftp|中文|日文|译文|原文|se|注|note)$/i.test(head)) {
    return { speaker: "", text: s };
  }
  return { speaker: head, text: body };
}

function parseQueueText(rawText) {
  const lines = String(rawText || "")
    .replace(/\r\n/g, "\n")
    .split("\n")
    .map((l) => l.trim())
    .filter((l) => l.length > 0);
  const items = [];
  let i = 0;
  while (i < lines.length) {
    const line = lines[i];
    // Skip markdown headings
    if (/^#{1,6}\s+/.test(line)) {
      i += 1;
      continue;
    }
    // Format A markdown bullet: - **[mm:ss] Speaker**：text
    const mdMatch = line.match(/^-\s*\*\*(?:\[[^\]]+\]\s*)?([^*]+)\*\*[：:]\s*(.+)$/);
    if (mdMatch) {
      const spk = mdMatch[1].trim();
      const firstBody = mdMatch[2].trim();
      let zh = "";
      if (i + 1 < lines.length) {
        const nextZh = lines[i + 1].match(/^(?:中文|译文)[：:]\s*(.+)$/);
        if (nextZh) {
          zh = nextZh[1].trim();
          i += 1;
        }
      }
      items.push({
        id: `q_${Date.now()}_${Math.random().toString(36).slice(2, 7)}`,
        raw: zh ? `${spk}：${zh}` : `${spk}：${firstBody}`,
        text_ja: zh ? firstBody : "",
        text_zh: zh || firstBody,
        speaker_hint: spk,
        cue_type: "dialogue",
      });
      i += 1;
      continue;
    }
    // Paired "Speaker：Japanese" + next line "中文：Chinese"
    const pref = extractSpeakerPrefix(line);
    if (pref.speaker && i + 1 < lines.length) {
      const nextZh = lines[i + 1].match(/^(?:中文|译文)[：:]\s*(.+)$/);
      if (nextZh) {
        const zhBody = nextZh[1].trim();
        items.push({
          id: `q_${Date.now()}_${Math.random().toString(36).slice(2, 7)}`,
          raw: `${pref.speaker}：${zhBody}`,
          text_ja: pref.text,
          text_zh: zhBody,
          speaker_hint: pref.speaker,
          cue_type: "dialogue",
        });
        i += 2;
        continue;
      }
    }
    // Single line (keep raw so speaker-detect toggle decides whether to strip prefix)
    items.push({
      id: `q_${Date.now()}_${Math.random().toString(36).slice(2, 7)}`,
      raw: line,
      text_ja: "",
      text_zh: line,
      speaker_hint: pref.speaker,
      cue_type: "dialogue",
    });
    i += 1;
  }
  return items;
}

function computeCuesSignature(cues) {
  const arr = Array.isArray(cues) ? cues : [];
  if (!arr.length) return "0";
  const first = arr[0] || {};
  const last = arr[arr.length - 1] || {};
  return [
    arr.length,
    first.start_sec ?? "",
    first.end_sec ?? "",
    String(first.text_ja || ""),
    last.start_sec ?? "",
    last.end_sec ?? "",
    String(last.text_ja || ""),
  ].join("|");
}

function resetTrackWorkspaceState() {
  stopPreviewAudio();
  const audioEl = $("preview-audio");
  if (audioEl) {
    try {
      audioEl.removeAttribute("src");
      audioEl.load();
    } catch {}
  }
  tlLoadedKey = "";
  tlAudioBuffer = null;
  tlAudioBufferKey = "";
  selectedCueIndex = null;
  dirtyCues.clear();
  resetTimelineEdits(false);
  tlPlayheadSec = 0;
  tlPeaksU8 = new Uint8Array(0);
  tlManualSpeakers.clear();
  tlActiveBrushSpeaker = "";
}

function resetTimelineEdits(preserveQueue = false) {
  tlWorkingCues = null;
  tlWorkingTrackId = "";
  tlWorkingCuesSig = "";
  if (!preserveQueue) tlPendingQueue = [];
  tlUndoStack = [];
  tlDirtyCount = 0;
  tlSpeakerStylesDirty = false;
  tlRazorPreview = null;
  const rLine = $("tl-razor-line");
  if (rLine) rLine.style.display = "none";
  updateTimelineActionButtons();
}

function getWorkingCues(trk) {
  if (!trk) return [];
  const nextSig = computeCuesSignature(trk.cues);
  const sigChanged = tlDirtyCount === 0 && tlWorkingCuesSig !== nextSig;
  if (tlWorkingTrackId !== trk.track_id || !Array.isArray(tlWorkingCues) || sigChanged) {
    tlWorkingTrackId = trk.track_id;
    tlWorkingCuesSig = nextSig;
    const allCues = cloneCues(trk.cues || []);
    const timed = [];
    const untimedQueue = [];
    for (const c of allCues) {
      if (c.cue_type === "heading") {
        timed.push(c);
      } else if (c.start_sec != null && c.end_sec != null) {
        timed.push(c);
      } else {
        const raw = c.speaker
          ? `${c.speaker}：${c.text_zh || c.text_ja || ""}`
          : (c.text_zh || c.text_ja || "");
        untimedQueue.push({
          id: `q_cue_${c.index}_${Math.random().toString(36).slice(2, 6)}`,
          raw,
          text_ja: c.text_ja || "",
          text_zh: c.text_zh || c.text_ja || "",
          speaker_hint: c.speaker || "",
          cue_type: c.cue_type || "dialogue",
        });
      }
    }
    tlWorkingCues = timed;
    if (!tlPendingQueue.length && untimedQueue.length) {
      tlPendingQueue = untimedQueue;
    }
    tlUndoStack = [];
    tlDirtyCount = 0;
  }
  return tlWorkingCues;
}

function getOrderedTimelineCues(trk) {
  const all = getWorkingCues(trk);
  return all
    .filter((c) => c.cue_type !== "heading" && c.start_sec != null && c.end_sec != null)
    .sort((a, b) => Number(a.start_sec) - Number(b.start_sec) || Number(a.index) - Number(b.index));
}

function computeTimelineDuration(trk, proxyDur = 0) {
  const cues = getOrderedTimelineCues(trk);
  let maxEnd = 0;
  for (const c of cues) {
    if (Number(c.end_sec) > maxEnd) maxEnd = Number(c.end_sec);
  }
  const trkDur = trk && trk.duration_sec ? Number(trk.duration_sec) : 0;
  const audioEl = $("preview-audio");
  const mediaDur = audioEl && Number.isFinite(audioEl.duration) && audioEl.duration > 0 ? audioEl.duration : 0;
  return Math.max(10, proxyDur || 0, mediaDur, trkDur, maxEnd + 2);
}

function showTimelineTooltip(cue, clientX, clientY, spkColor) {
  const tip = $("tl-tooltip");
  if (!tip || !cue) return;
  const spk = cue.speaker || (cue.cue_type === "se" ? "[SE]" : cue.cue_type === "note" ? "[注]" : "旁白");
  const timeStr = `${formatSecPrecise(cue.start_sec)} - ${formatSecPrecise(cue.end_sec)}`;
  tip.innerHTML = `
    <div class="tl-tooltip-head">
      <span style="color:${escapeHtml(spkColor || "var(--accent)")};">${escapeHtml(spk)}</span>
      <span class="tl-tooltip-time">${escapeHtml(timeStr)}</span>
    </div>
    ${cue.text_ja ? `<div class="tl-tooltip-ja">${escapeHtml(cue.text_ja)}</div>` : ""}
    ${cue.text_zh ? `<div class="tl-tooltip-zh">${escapeHtml(cue.text_zh)}</div>` : ""}
  `;
  tip.classList.add("show");
  const rect = tip.getBoundingClientRect();
  const vw = window.innerWidth;
  const vh = window.innerHeight;
  let left = clientX + 12;
  let top = clientY - rect.height - 12;
  if (left + rect.width > vw - 8) left = Math.max(8, vw - rect.width - 8);
  if (top < 8) top = Math.min(vh - rect.height - 8, clientY + 14);
  tip.style.left = `${left}px`;
  tip.style.top = `${top}px`;
}

function hideTimelineTooltip() {
  const tip = $("tl-tooltip");
  if (tip) tip.classList.remove("show");
}

function basename(p) {
  if (!p) return "未绑定音频";
  const parts = String(p).replace(/\\/g, "/").split("/");
  return parts[parts.length - 1] || p;
}

async function loadImagePreview(path) {
  const key = String(path || "").trim();
  if (!key) return null;
  if (imageCache.has(key)) return imageCache.get(key);
  try {
    const res = await callAppTool("app_read_image_preview", { path: key });
    imageCache.set(key, res);
    return res;
  } catch (err) {
    const fail = { ok: false, error: err.message };
    imageCache.set(key, fail);
    return fail;
  }
}

function renderEnvBadge() {
  const verBadge = $("app-version-badge");
  const verStr = (state && (state.version || (state.env && state.env.version))) || "";
  if (verBadge && verStr) {
    verBadge.textContent = `v${String(verStr).replace(/^v/i, "")}`;
  }

  const badge = $("btn-env-badge");
  const txt = $("env-badge-text");
  const media = state.env && state.env.media_tools;
  if (media && media.ffmpeg_found) {
    badge.classList.add("ok");
    txt.textContent = "ffmpeg 就绪";
  } else {
    badge.classList.remove("ok");
    txt.textContent = "ffmpeg 未检测到";
  }

  const qwenBadge = $("env-qwen-badge");
  const qwenTxt = $("env-qwen-badge-text");
  if (qwenBadge && qwenTxt) {
    const qwen = state.env && state.env.qwen;
    if (qwen && qwen.ready) {
      qwenBadge.classList.add("ok");
      qwenTxt.textContent = "Qwen3 就绪";
      qwenBadge.title = `Python: ${qwen.python_path || ""}\n模型: ${qwen.model_path || ""}`;
    } else {
      qwenBadge.classList.remove("ok");
      qwenTxt.textContent = "Qwen3 未就绪";
      qwenBadge.title = (qwen && qwen.reason) || "未检测到 Qwen3 对齐环境（点击配置）";
    }
  }

  $("set-custom-ffmpeg").value = (state.settings && state.settings.custom_ffmpeg) || "";
  if ($("set-aligner-python")) {
    $("set-aligner-python").value = (state.settings && state.settings.aligner_python) || "";
  }
  if ($("set-aligner-model")) {
    $("set-aligner-model").value = (state.settings && state.settings.aligner_model_path) || "";
  }
  const qwenStatusEl = $("qwen-aligner-status");
  if (qwenStatusEl && state.env) {
    const qa = state.env.qwen_aligner || {};
    if (qa.ready) {
      qwenStatusEl.textContent = "已就绪";
      qwenStatusEl.style.color = "var(--ok)";
    } else {
      const missing = [];
      if (!qa.python_exists) missing.push("Python 路径");
      if (!qa.model_exists) missing.push("模型路径");
      qwenStatusEl.textContent = missing.length ? `缺失：${missing.join(" / ")}` : "未就绪";
      qwenStatusEl.style.color = "var(--warn)";
    }
  }
  if (media) {
    $("env-detail").textContent = media.ffmpeg_found
      ? `ffmpeg: ${media.ffmpeg_path} (${media.ffmpeg_version}) | ffprobe: ${media.ffprobe_found ? "已就绪" : "未找到"}`
      : "当前未检测到可用 ffmpeg（可在此填入自定义路径，或继续使用 Dry Run 预览命令）。";
  }

  const adList = $("adapters-list");
  adList.innerHTML = "";
  const adapters = (state.env && state.env.adapters) || {};
  const items = [
    ...(adapters.transcribers || []),
    ...(adapters.aligners || []),
  ];
  for (const item of items) {
    const div = document.createElement("div");
    div.className = "adapter-card";
    const isReady = item.implemented && (item.ready !== false);
    const statusText = isReady
      ? "已就绪"
      : item.implemented
        ? "未配置路径"
        : `预留占位 (${item.status || "planned"})`;
    div.innerHTML = `<strong>${escapeHtml(item.name)}</strong> · <span style="color:${isReady ? "var(--ok)" : "var(--warn)"}">${escapeHtml(statusText)}</span><div style="color:var(--muted);margin-top:2px;">${escapeHtml(item.description || "")}</div>`;
    adList.appendChild(div);
  }
}

function escapeHtml(str) {
  return String(str || "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function renderProjectSelect() {
  const sel = $("project-select");
  const outHint = $("project-output-hint");
  sel.innerHTML = "";
  if (!state.projects || !state.projects.length) {
    const opt = document.createElement("option");
    opt.value = "";
    opt.textContent = "暂无项目，请新建";
    sel.appendChild(opt);
    $("btn-del-project").disabled = true;
    if (outHint) {
      outHint.textContent = "";
      outHint.title = "";
    }
    return;
  }
  $("btn-del-project").disabled = false;
  for (const p of state.projects) {
    const opt = document.createElement("option");
    opt.value = p.project_id;
    opt.textContent = p.exists === false ? `${p.title} (文件缺失)` : p.title;
    if (p.project_id === state.active_project_id) opt.selected = true;
    sel.appendChild(opt);
  }
  if (outHint) {
    const proj = getActiveProject();
    const outDir = (proj && proj.output_dir) || "";
    outHint.textContent = outDir ? `输出：${outDir}` : "";
    outHint.title = outDir;
  }
}

function startInlineTrackEdit(el, projectId, trk, field) {
  if (!el || el.querySelector(".inline-edit-input")) return;
  const origValue = field === "title" ? String(trk.title || "") : String(trk.subtitle || "");
  const input = document.createElement("input");
  input.type = "text";
  input.className = "inline-edit-input";
  input.value = origValue;
  input.placeholder = field === "title" ? "输入段标题" : "输入简介（留空显示时长·条数）";
  ["click", "dblclick", "mousedown", "dragstart"].forEach((ev) => {
    input.addEventListener(ev, (e) => e.stopPropagation());
  });
  let done = false;
  const finish = async (save) => {
    if (done) return;
    done = true;
    if (!save) {
      renderAll();
      return;
    }
    const nextVal = input.value.trim();
    if (field === "title" && !nextVal) {
      showToast("段标题不能为空", true);
      renderAll();
      return;
    }
    if (nextVal === origValue.trim()) {
      renderAll();
      return;
    }
    try {
      const payload = { project_id: projectId, track_id: trk.track_id };
      payload[field] = nextVal;
      const res = await callAppTool("app_upsert_track", payload);
      state.active_project = res.project;
      selectedTrackId = trk.track_id;
      renderAll();
      showToast(field === "title" ? "已更新段标题" : "已更新片段简介");
    } catch (err) {
      showToast(err.message, true);
      renderAll();
    }
  };
  input.addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      e.preventDefault();
      finish(true);
    } else if (e.key === "Escape") {
      e.preventDefault();
      finish(false);
    }
  });
  input.addEventListener("blur", () => finish(true));
  el.innerHTML = "";
  el.appendChild(input);
  input.focus();
  input.select();
}

function renderTracks() {
  const proj = getActiveProject();
  const listEl = $("track-list");
  const editorEl = $("track-editor");
  listEl.innerHTML = "";

  if (!proj) {
    $("track-count").textContent = "0";
    listEl.innerHTML = '<div class="empty-state">请先新建或选择一个项目</div>';
    editorEl.style.display = "none";
    return;
  }

  const tracks = proj.tracks || [];
  $("track-count").textContent = String(tracks.length);

  if (!tracks.length) {
    listEl.innerHTML = '<div class="empty-state">暂无片段，点击右上角「+ 导入音频」</div>';
    editorEl.style.display = "none";
    return;
  }

  const STATUS_LABEL_MAP = {
    pending: "待导入",
    parsed: "已导入",
    aligned: "已对齐",
    rendered: "已渲染",
  };
  const current = getSelectedTrack();
  tracks.forEach((trk, idx) => {
    const card = document.createElement("div");
    card.className = "track-card" + (current && trk.track_id === current.track_id ? " selected" : "");
    card.dataset.trackId = trk.track_id;
    card.addEventListener("dragover", (e) => {
      e.preventDefault();
      card.classList.add("drag-over");
    });
    card.addEventListener("dragleave", (e) => {
      if (!card.contains(e.relatedTarget)) card.classList.remove("drag-over");
    });
    card.addEventListener("drop", () => {
      card.classList.remove("drag-over");
    });

    const thumb = document.createElement("div");
    thumb.className = "thumb-box";
    thumb.textContent = `#${idx + 1}`;
    if (trk.cover_image_path) {
      loadImagePreview(trk.cover_image_path).then((imgRes) => {
        if (imgRes && imgRes.ok && imgRes.data_url) {
          thumb.innerHTML = `<img src="${imgRes.data_url}" alt="cover" />`;
        }
      });
    }

    const statusLabel = STATUS_LABEL_MAP[trk.status] || trk.status || "待导入";
    const durText = formatSec(trk.duration_sec);
    const cueCount = (trk.cues || []).length;
    const miniMeta = `${durText} · ${cueCount}条`;
    const subText = String(trk.subtitle || "").trim();
    const meta = document.createElement("div");
    meta.className = "track-meta";
    meta.innerHTML = `
      <div class="track-title" title="${escapeHtml(trk.title)}（双击编辑）">#${idx + 1} ${escapeHtml(trk.title)}</div>
      <div class="track-sub" title="${escapeHtml(subText || miniMeta)}（双击编辑简介）">${escapeHtml(subText || miniMeta)}</div>
      <div class="track-actions">
        <span class="pill ${escapeHtml(trk.status)}">${escapeHtml(statusLabel)}</span>
        ${subText ? `<span class="track-meta-mini">${escapeHtml(miniMeta)}</span>` : ""}
        <button class="btn-info-icon" data-info-track="${escapeHtml(trk.track_id)}" type="button" title="音频信息">i</button>
        <button class="btn btn-sm" data-move="up" data-tid="${escapeHtml(trk.track_id)}" type="button" ${idx === 0 ? "disabled" : ""}>↑</button>
        <button class="btn btn-sm" data-move="down" data-tid="${escapeHtml(trk.track_id)}" type="button" ${idx === tracks.length - 1 ? "disabled" : ""}>↓</button>
        <button class="btn-track-del" data-del-track="${escapeHtml(trk.track_id)}" type="button" title="删除片段">×</button>
      </div>
    `;
    const titleEl = meta.querySelector(".track-title");
    if (titleEl) {
      titleEl.addEventListener("dblclick", (e) => {
        e.stopPropagation();
        startInlineTrackEdit(titleEl, proj.project_id, trk, "title");
      });
    }
    const subEl = meta.querySelector(".track-sub");
    if (subEl) {
      subEl.addEventListener("dblclick", (e) => {
        e.stopPropagation();
        startInlineTrackEdit(subEl, proj.project_id, trk, "subtitle");
      });
    }
    const infoBtn = meta.querySelector("[data-info-track]");
    if (infoBtn) {
      infoBtn.addEventListener("mouseenter", () => showInfoTooltip(infoBtn, trk.audio_path));
      infoBtn.addEventListener("mouseleave", hideInfoTooltip);
      infoBtn.addEventListener("click", async (e) => {
        e.stopPropagation();
        if (!trk.audio_path) {
          showToast("该片段尚未绑定音频", true);
          return;
        }
        const ok = await copyTextSafe(trk.audio_path);
        showToast(ok ? "已复制音频路径" : "复制失败，请手动复制", !ok);
      });
    }

    card.appendChild(thumb);
    card.appendChild(meta);
    card.addEventListener("click", (e) => {
      if (e.target.closest("button") || e.target.closest(".inline-edit-input")) return;
      if (selectedTrackId === trk.track_id) return;
      selectedTrackId = trk.track_id;
      selectedCueIndex = null;
      dirtyCues.clear();
      stopPreviewAudio();
      resetTimelineEdits();
      tlPlayheadSec = 0;
      tlPeaksU8 = new Uint8Array(0);
      listEl.querySelectorAll(".track-card.selected").forEach((el) => el.classList.remove("selected"));
      card.classList.add("selected");
      editorEl.style.display = "flex";
      $("ed-track-title").value = trk.title || "";
      $("ed-track-subtitle").value = trk.subtitle || "";
      $("ed-track-audio").value = trk.audio_path || "";
      $("ed-track-dur").value = trk.duration_sec != null ? String(trk.duration_sec) : "";
      $("ed-track-cover").value = trk.cover_image_path || "";
      $("imp-script-path").value = trk.script_path || "";
      renderCues();
      renderStyleAndPreview();
      if ($("tab-style").classList.contains("active")) {
        ensureTrackProxyAudio(false);
      }
    });
    listEl.appendChild(card);
  });

  if (current) {
    editorEl.style.display = "flex";
    $("ed-track-title").value = current.title || "";
    $("ed-track-subtitle").value = current.subtitle || "";
    $("ed-track-audio").value = current.audio_path || "";
    $("ed-track-dur").value = current.duration_sec != null ? String(current.duration_sec) : "";
    $("ed-track-cover").value = current.cover_image_path || "";
    $("imp-script-path").value = current.script_path || "";
  } else {
    editorEl.style.display = "none";
  }
}

function updateDirtyButton() {
  const btn = $("btn-save-cues");
  const n = dirtyCues.size;
  btn.textContent = `保存修改 (${n})`;
  btn.disabled = n === 0;
}

function renderCues() {
  const trk = getSelectedTrack();
  const listEl = $("cues-list");
  const spkSel = $("filter-speaker");
  listEl.innerHTML = "";

  if (!trk) {
    $("cue-count").textContent = "0";
    listEl.innerHTML = '<div class="empty-state">请先添加并选中一个片段</div>';
    spkSel.innerHTML = '<option value="">全部角色</option>';
    updateDirtyButton();
    return;
  }

  const cues = trk.cues || [];
  const prevSpk = spkSel.value;
  const speakers = Array.from(new Set(cues.map((c) => c.speaker).filter(Boolean)));
  spkSel.innerHTML = '<option value="">全部角色</option>';
  for (const s of speakers) {
    const opt = document.createElement("option");
    opt.value = s;
    opt.textContent = s;
    if (s === prevSpk) opt.selected = true;
    spkSel.appendChild(opt);
  }

  const filterSpk = spkSel.value;
  const kw = ($("filter-keyword").value || "").trim().toLowerCase();
  const filtered = cues.filter((c) => {
    if (filterSpk && c.speaker !== filterSpk) return false;
    if (kw) {
      const hay = `${c.speaker || ""} ${c.text_ja || ""} ${c.text_zh || ""}`.toLowerCase();
      if (!hay.includes(kw)) return false;
    }
    return true;
  });

  $("cue-count").textContent = `${filtered.length} / ${cues.length}`;

  if (!filtered.length) {
    listEl.innerHTML = '<div class="empty-state">暂无匹配字幕，请导入脚本或清空筛选</div>';
    updateDirtyButton();
    return;
  }

  // Render up to 250 rows smoothly (with notice if more)
  const slice = filtered.slice(0, 250);
  for (const c of slice) {
    const patch = dirtyCues.get(c.index) || {};
    const curStart = "start_sec" in patch ? patch.start_sec : c.start_sec;
    const curEnd = "end_sec" in patch ? patch.end_sec : c.end_sec;
    const curSpk = "speaker" in patch ? patch.speaker : c.speaker;
    const curJa = "text_ja" in patch ? patch.text_ja : c.text_ja;
    const curZh = "text_zh" in patch ? patch.text_zh : c.text_zh;

    const row = document.createElement("div");
    row.className = "cue-row" + (selectedCueIndex === c.index ? " selected-cue" : "");

    row.innerHTML = `
      <div class="cue-top">
        <span class="pill">#${c.index} ${escapeHtml(c.cue_type)}</span>
        <input class="input" data-field="start_sec" type="number" step="0.1" value="${curStart ?? ""}" placeholder="开始s" title="开始时间(秒)" />
        <input class="input" data-field="end_sec" type="number" step="0.1" value="${curEnd ?? ""}" placeholder="结束s" title="结束时间(秒)" />
        <input class="input" data-field="speaker" type="text" value="${escapeHtml(curSpk)}" placeholder="角色名" />
        <button class="btn btn-sm" data-preview-cue="${c.index}" type="button">预览</button>
      </div>
      <div class="cue-texts">
        <input class="input" data-field="text_ja" type="text" value="${escapeHtml(curJa)}" placeholder="日文原文" />
        <input class="input" data-field="text_zh" type="text" value="${escapeHtml(curZh)}" placeholder="中文译文" />
      </div>
    `;

    row.querySelectorAll("input[data-field]").forEach((inp) => {
      inp.addEventListener("input", () => {
        const field = inp.dataset.field;
        const existing = dirtyCues.get(c.index) || { index: c.index };
        if (field === "start_sec" || field === "end_sec") {
          existing[field] = inp.value === "" ? null : Number(inp.value);
        } else {
          existing[field] = inp.value;
        }
        dirtyCues.set(c.index, existing);
        updateDirtyButton();
      });
    });

    row.querySelector("[data-preview-cue]").addEventListener("click", () => {
      selectedCueIndex = c.index;
      if (c.start_sec != null && Number.isFinite(Number(c.start_sec))) {
        seekPlayhead(Number(c.start_sec) + 0.02, true);
      }
      switchTab("style");
      renderStyleAndPreview();
    });

    listEl.appendChild(row);
  }

  if (filtered.length > 250) {
    const more = document.createElement("div");
    more.className = "empty-state";
    more.textContent = `当前仅展示前 250 条（共 ${filtered.length} 条），请使用角色或关键字筛选定位其余条目。`;
    listEl.appendChild(more);
  }
  updateDirtyButton();
}

function setPlayerAudioStatus(msg, isErr = false) {
  const el = $("player-audio-status");
  if (!el) return;
  el.textContent = msg;
  el.style.color = isErr ? "var(--danger)" : "var(--muted)";
}

function updateVolumeUi() {
  const muteBtn = $("btn-player-mute");
  const volEl = $("player-volume");
  if (volEl) volEl.value = String(tlMuted ? 0 : tlVolume);
  if (muteBtn) muteBtn.textContent = tlMuted || tlVolume <= 0.001 ? "🔇" : tlVolume < 0.5 ? "🔉" : "🔊";
}

function applyAudioVolume() {
  const effectiveVol = tlMuted ? 0 : tlVolume;
  const audioEl = $("preview-audio");
  if (audioEl) {
    audioEl.muted = tlMuted;
    audioEl.volume = Math.max(0, Math.min(1, tlVolume));
  }
  if (tlGainNode && tlAudioCtx) {
    try {
      tlGainNode.gain.setValueAtTime(effectiveVol, tlAudioCtx.currentTime);
    } catch {}
  }
  updateVolumeUi();
}

function updateAudioEngineUi() {
  const btn = $("btn-audio-engine");
  if (!btn) return;
  btn.classList.toggle("active", tlUseWebAudio);
  btn.textContent = tlUseWebAudio ? "WebAudio 开" : "WebAudio";
}

function stopWebAudioSource() {
  if (tlAudioSource) {
    try {
      tlAudioSource.onended = null;
      tlAudioSource.stop();
      tlAudioSource.disconnect();
    } catch {}
    tlAudioSource = null;
  }
  tlWaPlaying = false;
}

async function ensureWebAudioDecoded(key) {
  if (tlAudioBuffer && tlAudioBufferKey === key) return tlAudioBuffer;
  const cached = tlProxyCache.get(key);
  if (!cached || !cached.rawBytes || !cached.rawBytes.byteLength) return null;
  const AudioCtx = window.AudioContext || window.webkitAudioContext;
  if (!AudioCtx) throw new Error("当前环境不支持 Web Audio API");
  if (!tlAudioCtx) tlAudioCtx = new AudioCtx();
  if (tlAudioCtx.state === "suspended") await tlAudioCtx.resume();
  const bufCopy = cached.rawBytes.slice().buffer;
  setPlayerAudioStatus("WebAudio 解码中...");
  tlAudioBuffer = await tlAudioCtx.decodeAudioData(bufCopy);
  tlAudioBufferKey = key;
  return tlAudioBuffer;
}

function stopPreviewAudio() {
  const audioEl = $("preview-audio");
  if (tlRafId) {
    cancelAnimationFrame(tlRafId);
    tlRafId = null;
  }
  if (tlWaPlaying && tlAudioCtx) {
    tlPlayheadSec = Math.min(
      tlDurationSec,
      Math.max(0, tlWaStartOffset + (tlAudioCtx.currentTime - tlWaStartCtxTime) * tlWaRate)
    );
  }
  stopWebAudioSource();
  if (audioEl) {
    try {
      audioEl.pause();
    } catch {}
  }
  const btn = $("btn-play-pause");
  if (btn) btn.textContent = "▶ 播放";
}

function updatePlayerTimeDisplay() {
  const el = $("player-time");
  if (el) el.textContent = formatTimecodeMs(tlPlayheadSec);
  const ph = $("tl-playhead");
  if (ph) ph.style.left = `${Math.max(0, tlPlayheadSec * tlPxPerSec)}px`;
}

function updateTimelineActionButtons() {
  const undoBtn = $("btn-tl-undo");
  const saveBtn = $("btn-tl-save");
  const delBtn = $("btn-tl-del-cue");
  if (undoBtn) {
    undoBtn.disabled = tlUndoStack.length === 0;
    undoBtn.textContent = tlUndoStack.length ? `撤销 (${tlUndoStack.length})` : "撤销";
  }
  if (saveBtn) {
    saveBtn.disabled = tlDirtyCount === 0 && !tlSpeakerStylesDirty;
    saveBtn.textContent = tlDirtyCount ? `保存时间轴 (${tlDirtyCount})` : "保存时间轴";
    saveBtn.classList.toggle("btn-save-dirty", tlDirtyCount > 0 || tlSpeakerStylesDirty);
    saveBtn.classList.toggle("btn-primary", tlDirtyCount === 0 && !tlSpeakerStylesDirty);
  }
  if (delBtn) {
    const trk = getSelectedTrack();
    const hasSel =
      selectedCueIndex !== null &&
      !!trk &&
      getWorkingCues(trk).some((c) => c.index === selectedCueIndex && c.cue_type !== "heading");
    delBtn.disabled = !hasSel;
  }
}

function computeSplitText(text, ratio) {
  const s = String(text || "");
  const len = s.length;
  if (len === 0) return { left: "", right: "" };
  if (len === 1) return { left: s, right: "" };
  const clampedRatio = Math.max(0, Math.min(1, Number(ratio) || 0.5));
  const target = Math.max(1, Math.min(len - 1, Math.round(len * clampedRatio)));
  const punct = "，。、！？!?,.;；… ";
  const win = 4;
  let bestIdx = -1;
  let bestDist = win + 1;
  const lo = Math.max(0, target - win);
  const hi = Math.min(len - 2, target + win);
  for (let i = lo; i <= hi; i++) {
    if (punct.indexOf(s[i]) >= 0) {
      const splitAfter = i + 1;
      if (splitAfter >= 1 && splitAfter <= len - 1) {
        const dist = Math.abs(splitAfter - target);
        if (dist < bestDist) {
          bestDist = dist;
          bestIdx = splitAfter;
        }
      }
    }
  }
  const idx = bestIdx >= 1 ? bestIdx : target;
  return { left: s.slice(0, idx), right: s.slice(idx) };
}

function formatSplitPreviewHtml(text, ratio) {
  const { left, right } = computeSplitText(text, ratio);
  return `<span class="preview-split-left">${escapeHtml(left)}</span><span class="preview-split-slash"> / </span><span class="preview-split-right">${escapeHtml(right)}</span>`;
}

function clearRazorPreview() {
  if (!tlRazorPreview) return;
  tlRazorPreview = null;
  const rLine = $("tl-razor-line");
  if (rLine) {
    rLine.style.display = "none";
    rLine.classList.remove("invalid");
  }
  drawTimelineCanvases();
  renderPreviewCanvasOnly();
}

function updateRazorLineAndPreview(cue, clientX) {
  const sc = $("tl-scroll");
  if (!sc || !cue) return;
  const rect = sc.getBoundingClientRect();
  const x = clientX - rect.left + sc.scrollLeft;
  const rawSec = Math.max(0, Math.min(tlDurationSec, x / tlPxPerSec));
  const s = Number(cue.start_sec);
  const e = Number(cue.end_sec);
  const dur = e - s;
  const valid = dur >= 0.4;
  const splitSec = valid
    ? Math.round(Math.max(s + 0.2, Math.min(e - 0.2, rawSec)) * 100) / 100
    : Math.round(((s + e) / 2) * 100) / 100;
  const ratio = dur > 0 ? (splitSec - s) / dur : 0.5;

  tlRazorPreview = { cue, splitSec, ratio, valid };
  const rLine = $("tl-razor-line");
  if (rLine) {
    rLine.style.left = `${splitSec * tlPxPerSec}px`;
    rLine.style.display = "block";
    rLine.classList.toggle("invalid", !valid);
  }
  drawTimelineCanvases();
  renderPreviewCanvasOnly();
}

function splitCueAtHover(cue, clientX) {
  const trk = getSelectedTrack();
  if (!trk || !cue || cue.cue_type === "heading") return;
  const s = Number(cue.start_sec);
  const e = Number(cue.end_sec);
  const dur = e - s;
  if (dur < 0.4) {
    showToast("该字幕过短，无法切片", true);
    return;
  }
  const sc = $("tl-scroll");
  let rawSec = (s + e) / 2;
  if (sc) {
    const rect = sc.getBoundingClientRect();
    const x = clientX - rect.left + sc.scrollLeft;
    rawSec = Math.max(0, Math.min(tlDurationSec, x / tlPxPerSec));
  }
  const splitSec = Math.round(Math.max(s + 0.2, Math.min(e - 0.2, rawSec)) * 100) / 100;
  const ratio = (splitSec - s) / dur;

  const cues = getWorkingCues(trk);
  const pos = cues.findIndex((c) => c.index === cue.index && c.cue_type !== "heading");
  if (pos < 0) return;

  pushTimelineUndoSnapshot();
  let maxIdx = 0;
  for (const c of cues) {
    if (Number(c.index) > maxIdx) maxIdx = Number(c.index);
  }
  const jaSplit = computeSplitText(cue.text_ja || "", ratio);
  const zhSplit = computeSplitText(cue.text_zh || "", ratio);

  const firstCue = {
    ...cue,
    start_sec: Math.round(s * 100) / 100,
    end_sec: splitSec,
    text_ja: jaSplit.left.trimEnd(),
    text_zh: zhSplit.left.trimEnd(),
    timestamp_source: "manual",
  };
  const secondCue = {
    ...cue,
    index: maxIdx + 1,
    start_sec: splitSec,
    end_sec: Math.round(e * 100) / 100,
    text_ja: jaSplit.right.trimStart(),
    text_zh: zhSplit.right.trimStart(),
    timestamp_source: "manual",
  };
  cues.splice(pos, 1, firstCue, secondCue);
  selectedCueIndex = secondCue.index;
  tlDirtyCount += 1;
  tlRazorPreview = null;
  const rLine = $("tl-razor-line");
  if (rLine) rLine.style.display = "none";
  renderTimelineBlocks();
  drawTimelineCanvases();
  renderPreviewCanvasOnly();
  updateTimelineActionButtons();
  showToast("已切分为 2 条字幕（Ctrl+Z 可撤销合并）");
}

function openCueEditModal(cue) {
  const proj = getActiveProject();
  if (!proj || !cue) return;
  tlEditingCueIndex = cue.index;
  const sel = $("ec-speaker");
  sel.innerHTML = "";
  const emptyOpt = document.createElement("option");
  emptyOpt.value = "";
  emptyOpt.textContent = "（无 / 旁白）";
  sel.appendChild(emptyOpt);
  const speakers = Array.from(
    new Set([
      ...Object.keys((proj && proj.speaker_styles) || {}),
      ...Array.from(tlManualSpeakers),
      ...(cue.speaker ? [cue.speaker] : []),
    ])
  );
  for (const spk of speakers) {
    const opt = document.createElement("option");
    opt.value = spk;
    opt.textContent = spk;
    if (spk === (cue.speaker || "")) opt.selected = true;
    sel.appendChild(opt);
  }
  $("ec-start").value = cue.start_sec != null ? String(Number(cue.start_sec)) : "0";
  $("ec-end").value = cue.end_sec != null ? String(Number(cue.end_sec)) : "0";
  $("ec-ja").value = cue.text_ja || "";
  $("ec-zh").value = cue.text_zh || "";
  hideTimelineTooltip();
  openModal("modal-edit-cue");
  setTimeout(() => $("ec-zh").focus(), 30);
}

function saveCueEditModal() {
  const proj = getActiveProject();
  const trk = getSelectedTrack();
  if (!proj || !trk || tlEditingCueIndex === null) return;
  const cues = getWorkingCues(trk);
  const target = cues.find((c) => c.index === tlEditingCueIndex && c.cue_type !== "heading");
  if (!target) {
    tlEditingCueIndex = null;
    closeAllModals();
    return;
  }
  const startVal = Number($("ec-start").value);
  const endVal = Number($("ec-end").value);
  if (!Number.isFinite(startVal) || !Number.isFinite(endVal) || startVal < 0 || endVal <= startVal) {
    showToast("请填写有效的起止时间（结束时间须大于开始时间）", true);
    return;
  }
  const spkVal = $("ec-speaker").value;
  const jaVal = $("ec-ja").value.trim();
  const zhVal = $("ec-zh").value.trim();

  pushTimelineUndoSnapshot();
  target.speaker = spkVal;
  target.start_sec = Math.round(startVal * 100) / 100;
  target.end_sec = Math.round(endVal * 100) / 100;
  target.text_ja = jaVal;
  target.text_zh = zhVal;
  target.timestamp_source = "manual";
  if (spkVal) ensureSpeakerStyleLocal(proj, spkVal);
  selectedCueIndex = target.index;
  tlDirtyCount += 1;
  tlEditingCueIndex = null;
  closeAllModals();
  renderBrushBar();
  renderSpeakerPalette();
  renderTimelineBlocks();
  drawTimelineCanvases();
  renderPreviewCanvasOnly();
  updateTimelineActionButtons();
  showToast("字幕已更新（Ctrl+Z 可撤销）");
}

function setTimelineMode(mode) {
  tlMode = mode === "spot" ? "spot" : mode === "razor" ? "razor" : "select";
  const btnSel = $("btn-mode-select");
  const btnSpot = $("btn-mode-spot");
  const btnRazor = $("btn-mode-razor");
  const sc = $("tl-scroll");
  if (btnSel) btnSel.classList.toggle("active", tlMode === "select");
  if (btnSpot) btnSpot.classList.toggle("active", tlMode === "spot");
  if (btnRazor) btnRazor.classList.toggle("active", tlMode === "razor");
  if (sc) {
    sc.classList.toggle("mode-spot", tlMode === "spot");
    sc.classList.toggle("mode-razor", tlMode === "razor");
  }
  if (tlMode !== "spot") {
    hideSpotGhost();
  } else if (tlLastMouse.inside) {
    updateSpotGhost(tlLastMouse.x, tlLastMouse.y);
  }
  if (tlMode !== "razor") {
    clearRazorPreview();
  } else {
    hideTimelineTooltip();
  }
  renderTimelineBlocks();
}

function updateSpotGhost(clientX, clientY) {
  const ghost = $("tl-spot-ghost");
  if (!ghost) return;
  if (tlMode !== "spot" || !tlPendingQueue.length || (tlDragState && tlDragState.mode === "spot")) {
    ghost.classList.remove("show");
    return;
  }
  const head = tlPendingQueue[0];
  const label = head.raw || head.text_zh || head.text_ja || "";
  ghost.textContent = `待拍: ${label}`;
  ghost.classList.add("show");
  const rect = ghost.getBoundingClientRect();
  const vw = window.innerWidth;
  let left = clientX + 10;
  let top = clientY - rect.height - 14;
  if (left + rect.width > vw - 8) left = Math.max(8, vw - rect.width - 8);
  if (top < 8) top = clientY + 16;
  ghost.style.left = `${left}px`;
  ghost.style.top = `${top}px`;
}

function hideSpotGhost() {
  const ghost = $("tl-spot-ghost");
  if (ghost) ghost.classList.remove("show");
}

function pushTimelineUndoSnapshot() {
  if (!Array.isArray(tlWorkingCues)) return;
  tlUndoStack.push({
    cues: cloneCues(tlWorkingCues),
    queue: cloneQueue(tlPendingQueue),
    dirtyCount: tlDirtyCount,
    selectedCueIndex,
  });
  if (tlUndoStack.length > TL_MAX_UNDO) tlUndoStack.shift();
}

function undoTimeline() {
  if (!tlUndoStack.length) return;
  const snap = tlUndoStack.pop();
  tlWorkingCues = snap.cues;
  tlPendingQueue = Array.isArray(snap.queue) ? snap.queue : tlPendingQueue;
  tlDirtyCount = snap.dirtyCount;
  selectedCueIndex = snap.selectedCueIndex;
  renderPendingQueue();
  renderBrushBar();
  renderTimelineBlocks();
  drawTimelineCanvases();
  renderPreviewCanvasOnly();
  updateTimelineActionButtons();
  if (tlMode === "spot" && tlLastMouse.inside) {
    updateSpotGhost(tlLastMouse.x, tlLastMouse.y);
  }
  showToast("已撤销上一步操作");
}

function deleteSelectedTimelineCue() {
  const trk = getSelectedTrack();
  if (!trk || selectedCueIndex === null) return;
  const cues = getWorkingCues(trk);
  const idxPos = cues.findIndex((c) => c.index === selectedCueIndex && c.cue_type !== "heading");
  if (idxPos < 0) return;
  pushTimelineUndoSnapshot();
  cues.splice(idxPos, 1);
  selectedCueIndex = null;
  tlDirtyCount += 1;
  hideTimelineTooltip();
  renderTimelineBlocks();
  drawTimelineCanvases();
  renderPreviewCanvasOnly();
  updateTimelineActionButtons();
  showToast("已删除选中字幕（可 Ctrl+Z 撤销）");
}

function renderPendingQueue() {
  const countEl = $("queue-count");
  const listEl = $("queue-list");
  if (countEl) countEl.textContent = String(tlPendingQueue.length);
  if (!listEl) return;
  listEl.innerHTML = "";
  if (!tlPendingQueue.length) {
    listEl.innerHTML = '<div class="empty-state" style="padding:14px 8px;font-size:11.5px;">待拍队列为空（已有时间戳的字幕直接显示在下方时间轴）</div>';
    return;
  }
  const slice = tlPendingQueue.slice(0, 120);
  slice.forEach((item, idx) => {
    const div = document.createElement("div");
    div.className = "queue-item" + (idx === 0 ? " is-next" : "");
    const headTag = idx === 0 ? '<span class="queue-next-badge">下一条待拍</span>' : `<span>#${idx + 1}</span>`;
    const spkHint = item.speaker_hint ? `<span>${escapeHtml(item.speaker_hint)}</span>` : "";
    const jaHtml = item.text_ja ? `<div class="queue-item-ja">${escapeHtml(item.text_ja)}</div>` : "";
    const zhText = item.raw || item.text_zh || item.text_ja || "";
    div.innerHTML = `
      <div class="queue-item-head">${headTag}${spkHint}</div>
      ${jaHtml}
      <div class="queue-item-zh">${escapeHtml(zhText)}</div>
    `;
    listEl.appendChild(div);
  });
  if (tlPendingQueue.length > 120) {
    const more = document.createElement("div");
    more.className = "empty-state";
    more.style.padding = "6px";
    more.textContent = `还有 ${tlPendingQueue.length - 120} 条待拍字幕...`;
    listEl.appendChild(more);
  }
}

function getBrushSpeakerList() {
  const proj = getActiveProject();
  const trk = getSelectedTrack();
  const styles = (proj && proj.speaker_styles) || {};
  const list = [];
  const seen = new Set();
  if (trk) {
    for (const c of getWorkingCues(trk)) {
      if (c.speaker && !seen.has(c.speaker)) {
        seen.add(c.speaker);
        list.push(c.speaker);
      }
    }
  }
  for (const spk of tlManualSpeakers) {
    if (styles[spk] && !seen.has(spk)) {
      seen.add(spk);
      list.push(spk);
    }
  }
  if (!list.length) {
    for (const spk of Object.keys(styles)) {
      if (!seen.has(spk)) {
        seen.add(spk);
        list.push(spk);
      }
    }
  }
  return list;
}

function selectBrushSpeaker(spk, applyToSelectedCue = false) {
  const proj = getActiveProject();
  const trk = getSelectedTrack();
  if (!proj || !spk) return;
  ensureSpeakerStyleLocal(proj, spk);
  tlActiveBrushSpeaker = spk;

  if (applyToSelectedCue && tlMode === "select" && trk && selectedCueIndex !== null) {
    const cues = getWorkingCues(trk);
    const target = cues.find((c) => c.index === selectedCueIndex && c.cue_type !== "heading");
    if (target && target.speaker !== spk) {
      pushTimelineUndoSnapshot();
      target.speaker = spk;
      tlDirtyCount += 1;
      renderTimelineBlocks();
      drawTimelineCanvases();
      renderPreviewCanvasOnly();
      updateTimelineActionButtons();
      showToast(`已将选中字幕角色切换为：${spk}`);
    }
  }
  renderBrushBar();
  renderSpeakerPalette();
}

function renderBrushBar() {
  const proj = getActiveProject();
  const styles = (proj && proj.speaker_styles) || {};
  const wrap = $("brush-pills");
  if (!wrap) return;
  wrap.innerHTML = "";
  const speakers = getBrushSpeakerList();
  if (!speakers.length) {
    wrap.innerHTML = '<span style="font-size:11px;color:var(--muted);">暂无角色，点击右侧 + 新建</span>';
    return;
  }
  if (!tlActiveBrushSpeaker || !speakers.includes(tlActiveBrushSpeaker)) {
    tlActiveBrushSpeaker = speakers[0];
  }
  speakers.forEach((spk, idx) => {
    const color = (styles[spk] && styles[spk].primary_color) || "#38BDF8";
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "brush-pill" + (tlActiveBrushSpeaker === spk ? " active" : "");
    btn.style.setProperty("--pill-color", color);
    btn.title = idx < 9 ? `快捷键 ${idx + 1} · ${spk}` : spk;
    btn.innerHTML = `
      ${idx < 9 ? `<span class="brush-key">${idx + 1}</span>` : ""}
      <span class="brush-dot"></span>
      <span>${escapeHtml(spk)}</span>
    `;
    btn.addEventListener("click", () => selectBrushSpeaker(spk, true));
    wrap.appendChild(btn);
  });
}

function commitSpottedCue(startSec, endSec) {
  const proj = getActiveProject();
  const trk = getSelectedTrack();
  if (!proj || !trk || !tlPendingQueue.length) return;

  const detectSpeaker = $("chk-detect-speaker") ? $("chk-detect-speaker").checked : true;
  const cues = getWorkingCues(trk);
  pushTimelineUndoSnapshot();

  const item = tlPendingQueue.shift();
  let speaker = tlActiveBrushSpeaker || "";
  let textJa = item.text_ja || "";
  let textZh = item.text_zh || "";

  if (detectSpeaker) {
    if (item.speaker_hint) {
      speaker = item.speaker_hint;
      // Strip prefix from textZh if still present
      const pZh = extractSpeakerPrefix(textZh);
      if (pZh.speaker === speaker) textZh = pZh.text;
      const pJa = extractSpeakerPrefix(textJa);
      if (pJa.speaker === speaker) textJa = pJa.text;
    } else {
      const pZh = extractSpeakerPrefix(textZh);
      if (pZh.speaker) {
        speaker = pZh.speaker;
        textZh = pZh.text;
      } else {
        const pJa = extractSpeakerPrefix(textJa);
        if (pJa.speaker) {
          speaker = pJa.speaker;
          textJa = pJa.text;
        }
      }
    }
  } else {
    // Do NOT strip prefix; keep raw line intact under active brush speaker
    if (!textJa && item.raw) {
      textZh = item.raw;
    }
    speaker = tlActiveBrushSpeaker || "";
  }

  if (speaker) {
    ensureSpeakerStyleLocal(proj, speaker);
  }

  let maxIdx = 0;
  for (const c of cues) {
    if (Number(c.index) > maxIdx) maxIdx = Number(c.index);
  }
  const newCue = {
    index: maxIdx + 1,
    cue_type: item.cue_type || "dialogue",
    speaker,
    text_ja: textJa,
    text_zh: textZh,
    start_sec: Math.round(startSec * 100) / 100,
    end_sec: Math.round(endSec * 100) / 100,
    timestamp_source: "manual",
  };
  cues.push(newCue);
  selectedCueIndex = newCue.index;
  tlDirtyCount += 1;

  renderPendingQueue();
  renderBrushBar();
  renderSpeakerPalette();
  renderTimelineBlocks();
  drawTimelineCanvases();
  renderPreviewCanvasOnly();
  updateTimelineActionButtons();
  if (tlMode === "spot" && tlLastMouse.inside) {
    updateSpotGhost(tlLastMouse.x, tlLastMouse.y);
  }
}

function seekPlayhead(sec, scrollIntoView = false) {
  const clamped = Math.max(0, Math.min(tlDurationSec, Number(sec) || 0));
  tlPlayheadSec = clamped;
  const audioEl = $("preview-audio");
  if (!tlUseWebAudio && audioEl && audioEl.src && audioEl.readyState >= 1) {
    try {
      audioEl.currentTime = clamped;
    } catch {}
  } else if (tlWaPlaying && tlAudioCtx && tlAudioBuffer) {
    // Restart WebAudio buffer source from new offset seamlessly
    startWebAudioAt(clamped);
  }
  updatePlayerTimeDisplay();
  renderPreviewCanvasOnly();
  if (scrollIntoView) {
    const sc = $("tl-scroll");
    if (sc) {
      const targetX = clamped * tlPxPerSec;
      const viewW = sc.clientWidth || 600;
      if (targetX < sc.scrollLeft + 24 || targetX > sc.scrollLeft + viewW - 24) {
        sc.scrollLeft = Math.max(0, targetX - viewW * 0.3);
        drawTimelineCanvases();
      }
    }
  }
}

function startWebAudioAt(offsetSec) {
  if (!tlAudioCtx || !tlAudioBuffer) return;
  stopWebAudioSource();
  const rate = Number($("player-rate").value || 1);
  const clamped = Math.max(0, Math.min(tlAudioBuffer.duration, Number(offsetSec) || 0));
  const src = tlAudioCtx.createBufferSource();
  src.buffer = tlAudioBuffer;
  src.playbackRate.value = rate;
  if (!tlGainNode) {
    tlGainNode = tlAudioCtx.createGain();
    tlGainNode.connect(tlAudioCtx.destination);
  }
  tlGainNode.gain.setValueAtTime(tlMuted ? 0 : tlVolume, tlAudioCtx.currentTime);
  src.connect(tlGainNode);
  src.onended = () => {
    if (tlAudioSource === src && tlWaPlaying) {
      tlWaPlaying = false;
      tlAudioSource = null;
      tlPlayheadSec = tlDurationSec;
      updatePlayerTimeDisplay();
      const btn = $("btn-play-pause");
      if (btn) btn.textContent = "▶ 播放";
    }
  };
  tlWaRate = rate;
  tlWaStartOffset = clamped;
  tlWaStartCtxTime = tlAudioCtx.currentTime;
  tlAudioSource = src;
  tlWaPlaying = true;
  src.start(0, clamped);
}

function startPlayheadRaf() {
  if (tlRafId) cancelAnimationFrame(tlRafId);
  const step = () => {
    if (tlUseWebAudio) {
      if (!tlWaPlaying || !tlAudioCtx) {
        tlRafId = null;
        const btn = $("btn-play-pause");
        if (btn) btn.textContent = "▶ 播放";
        return;
      }
      tlPlayheadSec = Math.min(
        tlDurationSec,
        Math.max(0, tlWaStartOffset + (tlAudioCtx.currentTime - tlWaStartCtxTime) * tlWaRate)
      );
    } else {
      const audioEl = $("preview-audio");
      if (!audioEl || audioEl.paused || audioEl.ended) {
        tlRafId = null;
        const btn = $("btn-play-pause");
        if (btn) btn.textContent = "▶ 播放";
        return;
      }
      tlPlayheadSec = audioEl.currentTime;
    }
    updatePlayerTimeDisplay();
    renderPreviewCanvasOnly();
    const sc = $("tl-scroll");
    if (sc) {
      const x = tlPlayheadSec * tlPxPerSec;
      const viewW = sc.clientWidth || 600;
      if (x > sc.scrollLeft + viewW * 0.85) {
        sc.scrollLeft = Math.max(0, x - viewW * 0.18);
        drawTimelineCanvases();
      } else if (x < sc.scrollLeft) {
        sc.scrollLeft = Math.max(0, x - 20);
        drawTimelineCanvases();
      }
    }
    tlRafId = requestAnimationFrame(step);
  };
  tlRafId = requestAnimationFrame(step);
}

async function ensureTrackProxyAudio(forceReload = false) {
  const proj = getActiveProject();
  const trk = getSelectedTrack();
  const audioEl = $("preview-audio");
  if (!proj || !trk || !trk.audio_path) {
    tlPeaksU8 = new Uint8Array(0);
    tlPeaksPerSec = 20;
    tlLoadedKey = "";
    if (audioEl) {
      audioEl.pause();
      audioEl.removeAttribute("src");
      audioEl.load();
    }
    setPlayerAudioStatus(trk ? "该片段未绑定音频" : "请先选中一个片段");
    tlDurationSec = computeTimelineDuration(trk, 0);
    renderTimeline();
    return false;
  }

  const key = `${proj.project_id}|${trk.track_id}|${trk.audio_path}`;
  if (!forceReload && tlProxyCache.has(key)) {
    const cached = tlProxyCache.get(key);
    tlPeaksU8 = cached.peaksU8 || new Uint8Array(0);
    tlPeaksPerSec = cached.peaksPerSec || 20;
    tlDurationSec = computeTimelineDuration(trk, cached.duration_sec);
    if (tlLoadedKey !== key && audioEl) {
      audioEl.src = cached.blobUrl;
      audioEl.muted = tlMuted;
      audioEl.volume = tlVolume;
      audioEl.playbackRate = Number($("player-rate").value || 1);
      audioEl.load();
      tlLoadedKey = key;
    }
    setPlayerAudioStatus(tlUseWebAudio ? "已就绪 (WebAudio)" : "代理音频已就绪");
    renderTimeline();
    return true;
  }

  if (tlLoadingKey === key) return false;
  tlLoadingKey = key;
  setPlayerAudioStatus("正在准备预览音频与高密波形...");
  try {
    const prep = await callAppTool("app_prepare_audio_preview", {
      project_id: proj.project_id,
      track_id: trk.track_id,
    });
    if (tlLoadingKey !== key) return false;
    const totalChunks = Number(prep.total_chunks || 1);
    const parts = [];
    let totalLen = 0;
    for (let i = 0; i < totalChunks; i++) {
      setPlayerAudioStatus(`加载音频分片 ${i + 1}/${totalChunks}...`);
      const ch = await callAppTool("app_get_audio_preview_chunk", {
        project_id: proj.project_id,
        cache_id: prep.cache_id,
        chunk_index: i,
        chunk_size: prep.chunk_size,
      });
      if (tlLoadingKey !== key) return false;
      const arr = b64ToUint8Array(ch.base64);
      parts.push(arr);
      totalLen += arr.byteLength;
    }
    const rawBytes = new Uint8Array(totalLen);
    let offset = 0;
    for (const p of parts) {
      rawBytes.set(p, offset);
      offset += p.byteLength;
    }
    const blob = new Blob([rawBytes], { type: "audio/mpeg" });
    const old = tlProxyCache.get(key);
    if (old && old.blobUrl) URL.revokeObjectURL(old.blobUrl);
    const blobUrl = URL.createObjectURL(blob);
    const peaksU8 = prep.peaks_b64 ? b64ToUint8Array(prep.peaks_b64) : new Uint8Array(0);
    const peaksPerSec = Number(prep.peaks_per_sec || 20);
    const entry = {
      blobUrl,
      rawBytes,
      peaksU8,
      peaksPerSec,
      duration_sec: Number(prep.duration_sec || 0),
      cache_id: prep.cache_id,
    };
    tlProxyCache.set(key, entry);
    if (tlAudioBufferKey === key) {
      tlAudioBuffer = null;
      tlAudioBufferKey = "";
    }
    tlPeaksU8 = entry.peaksU8;
    tlPeaksPerSec = entry.peaksPerSec;
    tlDurationSec = computeTimelineDuration(trk, entry.duration_sec);
    if (audioEl) {
      audioEl.src = blobUrl;
      audioEl.muted = tlMuted;
      audioEl.volume = tlVolume;
      audioEl.playbackRate = Number($("player-rate").value || 1);
      audioEl.load();
      tlLoadedKey = key;
    }
    setPlayerAudioStatus(`已就绪 (${(prep.size_bytes / 1024).toFixed(0)} KB${prep.cached ? " · 缓存" : ""})`);
    renderTimeline();
    return true;
  } catch (err) {
    setPlayerAudioStatus(`音频未就绪：${err.message}`, true);
    tlDurationSec = computeTimelineDuration(trk, 0);
    renderTimeline();
    return false;
  } finally {
    if (tlLoadingKey === key) tlLoadingKey = "";
  }
}

async function togglePlayPause() {
  const audioEl = $("preview-audio");
  if (!audioEl) return;
  if (tlWaPlaying || (!tlUseWebAudio && !audioEl.paused)) {
    stopPreviewAudio();
    return;
  }
  const proj = getActiveProject();
  const trk = getSelectedTrack();
  if (!proj || !trk || !trk.audio_path) {
    showToast("该片段尚未绑定音频文件", true);
    return;
  }
  const key = `${proj.project_id}|${trk.track_id}|${trk.audio_path}`;
  if (!tlProxyCache.has(key) || (!tlUseWebAudio && !audioEl.src)) {
    const ok = await ensureTrackProxyAudio(false);
    if (!ok) return;
  }
  if (tlUseWebAudio) {
    try {
      const buf = await ensureWebAudioDecoded(key);
      if (!buf) {
        setPlayerAudioStatus("WebAudio 无可用音频数据", true);
        return;
      }
      startWebAudioAt(tlPlayheadSec);
      $("btn-play-pause").textContent = "⏸ 暂停";
      setPlayerAudioStatus("播放中 (WebAudio)");
      startPlayheadRaf();
    } catch (err) {
      setPlayerAudioStatus(`WebAudio 播放失败：${err.message}`, true);
      showToast(`WebAudio 播放失败：${err.message}`, true);
    }
    return;
  }
  try {
    audioEl.muted = tlMuted;
    audioEl.volume = tlVolume;
    audioEl.playbackRate = Number($("player-rate").value || 1);
    if (Math.abs((audioEl.currentTime || 0) - tlPlayheadSec) > 0.08) {
      audioEl.currentTime = Math.min(tlPlayheadSec, Number.isFinite(audioEl.duration) ? audioEl.duration : tlPlayheadSec);
    }
    await audioEl.play();
    $("btn-play-pause").textContent = "⏸ 暂停";
    startPlayheadRaf();
  } catch (err) {
    const msg = `播放器异常：${err.message}（可点 WebAudio 回退）`;
    setPlayerAudioStatus(msg, true);
    showToast(msg, true);
  }
}

function drawTimelineCanvases() {
  const sc = $("tl-scroll");
  const rulerCanvas = $("tl-ruler-canvas");
  const waveCanvas = $("tl-wave-canvas");
  if (!sc || !rulerCanvas || !waveCanvas) return;

  const viewW = Math.max(200, Math.min(8192, sc.clientWidth || 600));
  const dpr = Math.min(2, window.devicePixelRatio || 1);
  const scrollLeft = sc.scrollLeft || 0;

  // 1. Dark Pro Ruler (26px)
  const rulerH = 26;
  if (rulerCanvas.width !== Math.round(viewW * dpr) || rulerCanvas.height !== Math.round(rulerH * dpr)) {
    rulerCanvas.width = Math.round(viewW * dpr);
    rulerCanvas.height = Math.round(rulerH * dpr);
  }
  const rctx = rulerCanvas.getContext("2d");
  if (rctx) {
    rctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    rctx.clearRect(0, 0, viewW, rulerH);

    let majorStep = 5;
    if (tlPxPerSec >= 80) majorStep = 1;
    else if (tlPxPerSec >= 40) majorStep = 2;
    else if (tlPxPerSec >= 20) majorStep = 5;
    else majorStep = 10;
    const minorStep = majorStep >= 5 ? 1 : majorStep / 2;

    const startSec = Math.max(0, Math.floor(scrollLeft / tlPxPerSec / minorStep) * minorStep);
    const endSec = Math.min(tlDurationSec, (scrollLeft + viewW) / tlPxPerSec + majorStep);

    rctx.strokeStyle = "#4b5563";
    rctx.fillStyle = "#94a3b8";
    rctx.font = "10px ui-monospace, SFMono-Regular, Consolas, monospace";
    rctx.textBaseline = "top";

    for (let t = startSec; t <= endSec + 0.0001; t += minorStep) {
      const tRound = Math.round(t * 100) / 100;
      const x = Math.round(tRound * tlPxPerSec - scrollLeft) + 0.5;
      if (x < -20 || x > viewW + 20) continue;
      const isMajor = Math.abs(tRound % majorStep) < 0.001 || Math.abs((tRound % majorStep) - majorStep) < 0.001;
      rctx.beginPath();
      rctx.moveTo(x, isMajor ? 12 : 19);
      rctx.lineTo(x, rulerH);
      rctx.stroke();
      if (isMajor) {
        rctx.fillText(formatSec(tRound), x + 3, 2);
      }
    }
  }

  // 2. High-Density Symmetric Waveform (86px, viewport-only redraw)
  const waveH = 86;
  if (waveCanvas.width !== Math.round(viewW * dpr) || waveCanvas.height !== Math.round(waveH * dpr)) {
    waveCanvas.width = Math.round(viewW * dpr);
    waveCanvas.height = Math.round(waveH * dpr);
  }
  const wctx = waveCanvas.getContext("2d");
  if (wctx) {
    wctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    wctx.clearRect(0, 0, viewW, waveH);
    const midY = waveH / 2;

    // Highlight band for active selection or drag-spotting range
    let hlStart = null;
    let hlEnd = null;
    let hlColor = "#38bdf8";
    if (tlDragState && tlDragState.mode === "spot") {
      hlStart = Math.min(tlDragState.anchorSec, tlDragState.curSec);
      hlEnd = Math.max(tlDragState.anchorSec, tlDragState.curSec);
      hlColor = "#38bdf8";
    } else {
      const trk = getSelectedTrack();
      if (trk && selectedCueIndex !== null) {
        const selCue = getWorkingCues(trk).find((c) => c.index === selectedCueIndex && c.cue_type !== "heading");
        if (selCue && selCue.start_sec != null && selCue.end_sec != null) {
          hlStart = Number(selCue.start_sec);
          hlEnd = Number(selCue.end_sec);
          const proj = getActiveProject();
          const styles = (proj && proj.speaker_styles) || {};
          hlColor = (selCue.speaker && styles[selCue.speaker] && styles[selCue.speaker].primary_color) || "#38bdf8";
        }
      }
    }
    if (hlStart !== null && hlEnd !== null && hlEnd > hlStart) {
      const x1 = hlStart * tlPxPerSec - scrollLeft;
      const x2 = hlEnd * tlPxPerSec - scrollLeft;
      if (x2 >= 0 && x1 <= viewW) {
        const rx = Math.max(0, x1);
        const rw = Math.min(viewW, x2) - rx;
        wctx.fillStyle = hlColor;
        wctx.globalAlpha = 0.22;
        wctx.fillRect(rx, 0, Math.max(1, rw), waveH);
        wctx.globalAlpha = 0.75;
        wctx.strokeStyle = hlColor;
        wctx.lineWidth = 1;
        if (x1 >= 0 && x1 <= viewW) {
          wctx.beginPath();
          wctx.moveTo(Math.round(x1) + 0.5, 0);
          wctx.lineTo(Math.round(x1) + 0.5, waveH);
          wctx.stroke();
        }
        if (x2 >= 0 && x2 <= viewW) {
          wctx.beginPath();
          wctx.moveTo(Math.round(x2) + 0.5, 0);
          wctx.lineTo(Math.round(x2) + 0.5, waveH);
          wctx.stroke();
        }
        wctx.globalAlpha = 1;
      }
    }

    // Center baseline
    wctx.strokeStyle = "rgba(148, 163, 184, 0.22)";
    wctx.lineWidth = 1;
    wctx.beginPath();
    wctx.moveTo(0, midY + 0.5);
    wctx.lineTo(viewW, midY + 0.5);
    wctx.stroke();

    // Symmetric fine-grained peaks (uint8 0..255 @ 20Hz)
    if (tlPeaksU8 && tlPeaksU8.length && tlPeaksPerSec > 0) {
      const nPeaks = tlPeaksU8.length;
      const maxHalfH = (waveH - 10) / 2;
      wctx.fillStyle = "#38bdf8";
      wctx.globalAlpha = 0.85;
      for (let px = 0; px < viewW; px += 1) {
        const t0 = (scrollLeft + px) / tlPxPerSec;
        const t1 = (scrollLeft + px + 1) / tlPxPerSec;
        const i0 = Math.floor(t0 * tlPeaksPerSec);
        if (i0 >= nPeaks) break;
        if (i0 < 0) continue;
        const i1 = Math.min(nPeaks - 1, Math.max(i0, Math.floor(t1 * tlPeaksPerSec)));
        let maxU8 = 0;
        for (let k = i0; k <= i1; k++) {
          if (tlPeaksU8[k] > maxU8) maxU8 = tlPeaksU8[k];
        }
        const amp = maxU8 / 255.0;
        const halfH = amp < 0.015 ? 0.5 : Math.max(1, amp * maxHalfH);
        wctx.fillRect(px, midY - halfH, 1, halfH * 2);
      }
      wctx.globalAlpha = 1;
    }

    // Razor vertical cut guide line on waveform canvas
    if (tlMode === "razor" && tlRazorPreview) {
      const rx = tlRazorPreview.splitSec * tlPxPerSec - scrollLeft;
      if (rx >= -2 && rx <= viewW + 2) {
        wctx.save();
        wctx.strokeStyle = tlRazorPreview.valid ? "#22d3ee" : "#f87171";
        wctx.lineWidth = 1.5;
        wctx.setLineDash([4, 3]);
        wctx.beginPath();
        wctx.moveTo(Math.round(rx) + 0.5, 0);
        wctx.lineTo(Math.round(rx) + 0.5, waveH);
        wctx.stroke();
        wctx.restore();
      }
    }
  }
}

function renderTimelineBlocks() {
  const proj = getActiveProject();
  const trk = getSelectedTrack();
  const layer = $("tl-cues-layer");
  const inner = $("tl-inner");
  const sc = $("tl-scroll");
  if (!layer || !inner || !sc) return;

  const totalW = Math.max(sc.clientWidth || 600, Math.ceil(tlDurationSec * tlPxPerSec));
  inner.style.width = `${totalW}px`;
  layer.innerHTML = "";

  if (!trk) {
    updateTimelineActionButtons();
    return;
  }
  const styles = (proj && proj.speaker_styles) || {};
  const ordered = getOrderedTimelineCues(trk);

  for (let i = 0; i < ordered.length; i++) {
    const cue = ordered[i];
    const s = Number(cue.start_sec);
    const e = Number(cue.end_sec);
    const left = s * tlPxPerSec;
    const width = Math.max(10, (e - s) * tlPxPerSec);
    const spkColor =
      (cue.speaker && styles[cue.speaker] && styles[cue.speaker].primary_color) ||
      (cue.cue_type === "se" ? "#10b981" : cue.cue_type === "note" ? "#f59e0b" : "#38bdf8");

    const block = document.createElement("div");
    const razorDisabled = tlMode === "razor" && e - s < 0.4;
    block.className =
      "tl-cue-block" +
      (selectedCueIndex === cue.index ? " selected" : "") +
      (razorDisabled ? " razor-disabled" : "");
    block.dataset.cueIndex = String(cue.index);
    block.style.left = `${left}px`;
    block.style.width = `${width}px`;
    block.style.setProperty("--cue-color", spkColor);
    const mainTxt = cue.text_zh || cue.text_ja || "";
    const subTxt = cue.text_zh && cue.text_ja ? cue.text_ja : "";
    block.innerHTML = `
      <div class="tl-handle tl-handle-l" data-edge="left"></div>
      <div class="tl-cue-txt">${escapeHtml(mainTxt)}</div>
      ${subTxt ? `<div class="tl-cue-subtxt">${escapeHtml(subTxt)}</div>` : ""}
      <div class="tl-handle tl-handle-r" data-edge="right"></div>
    `;

    block.addEventListener("mouseenter", (ev) => {
      if (tlDragState) return;
      if (tlMode === "select") showTimelineTooltip(cue, ev.clientX, ev.clientY, spkColor);
      else if (tlMode === "razor") updateRazorLineAndPreview(cue, ev.clientX);
    });
    block.addEventListener("mousemove", (ev) => {
      if (tlDragState) return;
      if (tlMode === "select") showTimelineTooltip(cue, ev.clientX, ev.clientY, spkColor);
      else if (tlMode === "razor") updateRazorLineAndPreview(cue, ev.clientX);
    });
    block.addEventListener("mouseleave", () => {
      hideTimelineTooltip();
      if (tlMode === "razor") clearRazorPreview();
    });

    block.addEventListener("dblclick", (ev) => {
      if (tlMode !== "select") return;
      ev.stopPropagation();
      ev.preventDefault();
      openCueEditModal(cue);
    });

    block.addEventListener("mousedown", (ev) => {
      if (ev.button !== 0) return;
      if (tlMode === "spot") return; // Let spot handler on track handle drag-spotting
      if (tlMode === "razor") {
        ev.stopPropagation();
        ev.preventDefault();
        splitCueAtHover(cue, ev.clientX);
        return;
      }
      ev.stopPropagation();
      ev.preventDefault();
      hideTimelineTooltip();

      selectedCueIndex = cue.index;
      layer.querySelectorAll(".tl-cue-block.selected").forEach((el) => el.classList.remove("selected"));
      block.classList.add("selected");
      updateTimelineActionButtons();
      drawTimelineCanvases();

      const edge = ev.target && ev.target.dataset && ev.target.dataset.edge;
      const mode = edge === "left" ? "left" : edge === "right" ? "right" : "move";
      const prevCue = i > 0 ? ordered[i - 1] : null;
      const nextCue = i < ordered.length - 1 ? ordered[i + 1] : null;
      const minStart = prevCue ? Number(prevCue.end_sec) : 0;
      const maxEnd = nextCue ? Number(nextCue.start_sec) : tlDurationSec;

      tlDragState = {
        mode,
        cue,
        block,
        startX: ev.clientX,
        origStart: s,
        origEnd: e,
        minStart,
        maxEnd,
        moved: false,
      };
    });

    layer.appendChild(block);
  }
  updateTimelineActionButtons();
}

function renderTimeline() {
  const trk = getSelectedTrack();
  tlDurationSec = computeTimelineDuration(trk, 0);
  if (tlPlayheadSec > tlDurationSec) tlPlayheadSec = tlDurationSec;
  renderTimelineBlocks();
  drawTimelineCanvases();
  updatePlayerTimeDisplay();
}

function renderSpeakerPalette() {
  const proj = getActiveProject();
  const trk = getSelectedTrack();
  const styles = (proj && proj.speaker_styles) || {};
  const onlyCurrent = $("cfg-only-track-speakers") ? $("cfg-only-track-speakers").checked : true;

  const palEl = $("speaker-palette");
  palEl.innerHTML = "";
  let spkEntries = Object.entries(styles);
  if (onlyCurrent && trk) {
    const trkSpeakers = new Set(getWorkingCues(trk).map((c) => c.speaker).filter(Boolean));
    for (const m of tlManualSpeakers) trkSpeakers.add(m);
    spkEntries = spkEntries.filter(([spk]) => trkSpeakers.has(spk));
  }

  if (!spkEntries.length) {
    palEl.innerHTML = `<div class="empty-state" style="padding:10px 6px;">${
      onlyCurrent ? "当前片段暂无角色（可点 + 新增或取消勾选）" : "导入字幕后将自动生成角色色板"
    }</div>`;
    return;
  }

  for (const [spk, st] of spkEntries) {
    const chip = document.createElement("div");
    chip.className = "spk-chip";
    const color = (st && st.primary_color) || "#FFFFFF";
    chip.innerHTML = `
      <span style="font-weight:600;color:${escapeHtml(color)};overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${escapeHtml(spk)}</span>
      <div style="display:flex;align-items:center;gap:4px;">
        <span style="font-size:10px;color:var(--muted);">${escapeHtml(color)}</span>
        <input type="color" data-spk-color="${escapeHtml(spk)}" value="${escapeHtml(color)}" />
      </div>
    `;
    chip.querySelector("input[type=color]").addEventListener("input", (e) => {
      if (!proj.speaker_styles[spk]) proj.speaker_styles[spk] = {};
      proj.speaker_styles[spk].primary_color = e.target.value.toUpperCase();
      tlSpeakerStylesDirty = true;
      renderBrushBar();
      renderPreviewCanvasOnly();
      renderTimelineBlocks();
      drawTimelineCanvases();
      updateTimelineActionButtons();
    });
    palEl.appendChild(chip);
  }
}

const ASS_FONT_METRIC_SCALE = 0.78;
const _WRAP_BREAK_PUNCT = new Set("。！？，、；：…!?., ".split(""));
const _WRAP_NO_START_PUNCT = new Set("。！？，、；：”’）」』】".split(""));

function clampEvenDim(val, def) {
  let n = Math.round(Number(val));
  if (!Number.isFinite(n) || n <= 0) n = def;
  n = Math.max(320, Math.min(3840, n));
  return Math.floor(n / 2) * 2;
}

function computeAutoCanvasSize(imgW, imgH) {
  const w0 = Math.max(1, Number(imgW) || 1920);
  const h0 = Math.max(1, Number(imgH) || 1080);
  const ratio = w0 / h0;
  let tw, th;
  if (ratio >= 1.0) {
    th = 1080;
    tw = th * ratio;
    if (tw > 1920) {
      tw = 1920;
      th = tw / ratio;
    }
  } else {
    tw = 1080;
    th = tw / ratio;
    if (th > 1920) {
      th = 1920;
      tw = th * ratio;
    }
  }
  return { width: clampEvenDim(tw, 1920), height: clampEvenDim(th, 1080) };
}

function _estCharWidthAss(ch, fontSize, bold) {
  const code = ch.charCodeAt(0);
  let w = code < 128 || (code >= 0xff61 && code <= 0xff9f) ? 0.44 * fontSize : 0.78 * fontSize;
  if (bold) w *= 1.04;
  return w;
}

function wrapAssPreviewText(text, fontSize, maxWidthPx, bold) {
  if (!text) return "";
  const fs = Math.max(12, Number(fontSize) || 12);
  const usableW = Math.max(320, Math.floor((Number(maxWidthPx) || 1800) * 0.94));
  return String(text)
    .split(/\r?\n/)
    .map((seg) => {
      if (!seg) return seg;
      const widths = Array.from(seg, (ch) => _estCharWidthAss(ch, fs, bold));
      const totalW = widths.reduce((a, b) => a + b, 0);
      if (totalW <= usableW) return seg;
      const nLines = Math.max(2, Math.ceil(totalW / usableW));
      const targetW = Math.min(usableW, (totalW / nLines) * 1.08);
      const parts = [];
      let pos = 0;
      const len = seg.length;
      while (pos < len) {
        let remW = 0;
        for (let i = pos; i < len; i++) remW += widths[i];
        if (remW <= usableW) {
          parts.push(pos > 0 ? seg.slice(pos).trimEnd() : seg.slice(pos));
          break;
        }
        let acc = 0;
        let bestPunct = -1;
        let hardIdx = pos + 1;
        for (let i = pos; i < len; i++) {
          const wi = widths[i];
          if (i > pos && acc + wi > usableW) break;
          acc += wi;
          hardIdx = i + 1;
          if (acc >= 0.65 * targetW && acc <= usableW && _WRAP_BREAK_PUNCT.has(seg[i])) {
            const nxt = i + 1;
            if (nxt >= len || !_WRAP_NO_START_PUNCT.has(seg[nxt])) bestPunct = nxt;
          }
        }
        let cut = bestPunct !== -1 ? bestPunct : hardIdx;
        while (cut > pos + 1 && cut < len && _WRAP_NO_START_PUNCT.has(seg[cut])) cut--;
        if (cut <= pos) cut = Math.min(len, pos + 1);
        parts.push(seg.slice(pos, cut).trimEnd());
        pos = cut;
        while (pos < len && seg[pos] === " ") pos++;
      }
      return parts.filter(Boolean).join("\n");
    })
    .join("\n");
}

function renderStyleAndPreview() {
  const proj = getActiveProject();
  const cfg = (proj && proj.video_config) || {};

  const cw = clampEvenDim(cfg.width, 1920);
  const ch = clampEvenDim(cfg.height, 1080);
  const cMode = cfg.canvas_mode || "auto";
  const presetKey = `${cw}x${ch}`;
  const presetEl = $("cfg-canvas-preset");
  if (presetEl) {
    if (cMode === "auto") {
      presetEl.value = "auto";
    } else if (cMode === "preset" && ["1920x1080", "1440x1080", "1080x1080", "1080x1920"].includes(presetKey)) {
      presetEl.value = presetKey;
    } else {
      presetEl.value = "custom";
    }
  }
  if ($("cfg-width")) $("cfg-width").value = cw;
  if ($("cfg-height")) $("cfg-height").value = ch;
  if ($("cfg-fit-mode")) $("cfg-fit-mode").value = cfg.fit_mode || "contain";

  $("cfg-bilingual").checked = cfg.bilingual !== false;
  $("cfg-show-heading").checked = cfg.show_track_heading !== false;
  $("cfg-fs-zh").value = cfg.font_size_zh ?? 56;
  $("cfg-fs-ja").value = cfg.font_size_ja ?? 34;
  $("cfg-fs-head").value = cfg.heading_font_size ?? 48;
  $("cfg-head-dur").value = cfg.heading_duration_sec ?? 4.0;
  $("cfg-font-zh").value = cfg.font_zh || "Microsoft YaHei";
  $("cfg-font-ja").value = cfg.font_ja || "Yu Gothic UI";
  $("cfg-margin-v").value = cfg.margin_v_zh ?? 44;
  $("cfg-margin-lr").value = cfg.margin_l ?? 60;
  $("cfg-outline-w").value = cfg.outline_width ?? 2.8;
  $("cfg-head-margin-v").value = cfg.heading_margin_v ?? 42;
  const fpsEl = $("cfg-fps");
  if (fpsEl) fpsEl.value = String(cfg.fps ?? 15);

  const trk = getSelectedTrack();
  if (trk) getWorkingCues(trk); // ensures untimed cues hydrate queue if needed
  renderPendingQueue();
  renderBrushBar();
  renderSpeakerPalette();
  renderTimeline();
  renderPreviewCanvasOnly();
}

function renderPreviewCanvasOnly() {
  const proj = getActiveProject();
  const trk = getSelectedTrack();
  const styles = (proj && proj.speaker_styles) || {};
  const bilingual = $("cfg-bilingual").checked;
  const showHeading = $("cfg-show-heading").checked;
  const canvasW = clampEvenDim($("cfg-width") && $("cfg-width").value, 1920);
  const canvasH = clampEvenDim($("cfg-height") && $("cfg-height").value, 1080);
  const fitMode = ($("cfg-fit-mode") && $("cfg-fit-mode").value) || "contain";
  const fsZh = Number($("cfg-fs-zh").value || 56);
  const fsJa = Number($("cfg-fs-ja").value || 34);
  const fsHead = Number($("cfg-fs-head").value || 48);
  const headDur = Number($("cfg-head-dur").value || 4.0);
  const fontZh = ($("cfg-font-zh") && $("cfg-font-zh").value.trim()) || "Microsoft YaHei";
  const fontJa = ($("cfg-font-ja") && $("cfg-font-ja").value.trim()) || "Yu Gothic UI";
  const marginV = Number(($("cfg-margin-v") && $("cfg-margin-v").value) || 44);
  const marginLR = Number(($("cfg-margin-lr") && $("cfg-margin-lr").value) || 60);
  const outlineW = Number(($("cfg-outline-w") && $("cfg-outline-w").value) ?? 2.8);
  const headMarginV = Number(($("cfg-head-margin-v") && $("cfg-head-margin-v").value) || 42);

  // 1:1 virtual canvas scaled uniformly to fit preview-stage
  const stage = $("preview-stage");
  const vStage = $("preview-virtual-stage");
  if (stage) {
    stage.style.aspectRatio = `${canvasW} / ${canvasH}`;
  }
  if (stage && vStage) {
    vStage.style.width = `${canvasW}px`;
    vStage.style.height = `${canvasH}px`;
    const sw = stage.clientWidth || 1;
    const sh = stage.clientHeight || 1;
    const scale = Math.min(sw / canvasW, sh / canvasH);
    vStage.style.transform = `translate(-50%, -50%) scale(${scale})`;
  }

  const imgEl = $("preview-bg-img");
  const blurEl = $("preview-bg-blur");
  const phEl = $("preview-placeholder");
  const coverPath = (trk && trk.cover_image_path) || "";
  if (imgEl) {
    imgEl.style.objectFit = fitMode === "cover" ? "cover" : "contain";
  }
  if (coverPath) {
    if (imgEl.dataset.loadedPath !== coverPath) {
      imgEl.dataset.loadedPath = coverPath;
      loadImagePreview(coverPath).then((res) => {
        if (imgEl.dataset.loadedPath !== coverPath) return;
        if (res && res.ok && res.data_url) {
          imgEl.src = res.data_url;
          imgEl.style.display = "block";
          if (blurEl) {
            blurEl.src = res.data_url;
            blurEl.style.display = fitMode === "blur" ? "block" : "none";
          }
          phEl.style.display = "none";
        } else {
          imgEl.style.display = "none";
          if (blurEl) blurEl.style.display = "none";
          phEl.style.display = "flex";
          phEl.textContent = (res && res.error) || "封面图加载失败";
        }
      });
    } else if (blurEl) {
      blurEl.style.display = fitMode === "blur" && imgEl.style.display === "block" ? "block" : "none";
    }
  } else {
    imgEl.dataset.loadedPath = "";
    imgEl.style.display = "none";
    if (blurEl) {
      blurEl.src = "";
      blurEl.style.display = "none";
    }
    phEl.style.display = "flex";
    phEl.textContent = "未设置封面图（将显示纯黑底）";
  }

  const headEl = $("preview-heading");
  const headingVisible = showHeading && trk && trk.title && tlPlayheadSec <= headDur;
  headEl.style.display = headingVisible ? "block" : "none";
  headEl.style.fontSize = `${fsHead * ASS_FONT_METRIC_SCALE}px`;
  headEl.style.top = `${headMarginV}px`;
  headEl.style.left = `${marginLR}px`;
  headEl.style.right = `${marginLR}px`;
  headEl.style.fontFamily = `"${fontZh}", sans-serif`;
  headEl.textContent = trk ? trk.title : "";

  const subBoxEl = $("preview-sub-box");
  if (subBoxEl) {
    subBoxEl.style.bottom = `${marginV}px`;
    subBoxEl.style.left = `${marginLR}px`;
    subBoxEl.style.right = `${marginLR}px`;
    subBoxEl.style.lineHeight = "1.25";
  }

  const timedCues = trk ? getOrderedTimelineCues(trk) : [];
  const razorActive = tlMode === "razor" && tlRazorPreview && tlRazorPreview.cue;
  let cue = null;
  if (razorActive) {
    cue = tlRazorPreview.cue;
  } else if (timedCues.length) {
    cue =
      timedCues.find((c) => tlPlayheadSec >= Number(c.start_sec) && tlPlayheadSec <= Number(c.end_sec)) || null;
  }

  const jaEl = $("preview-sub-ja");
  const zhEl = $("preview-sub-zh");
  const outlinePx = Math.max(0, outlineW);
  const makeStrokeShadow = (blur, alpha) =>
    outlinePx > 0.05
      ? `${-outlinePx}px ${-outlinePx}px 0 #111, ${outlinePx}px ${-outlinePx}px 0 #111, ${-outlinePx}px ${outlinePx}px 0 #111, ${outlinePx}px ${outlinePx}px 0 #111, 0 2px ${blur}px rgba(0,0,0,${alpha})`
      : `0 2px ${blur}px rgba(0,0,0,${alpha})`;
  if (jaEl) {
    jaEl.style.fontFamily = `"${fontJa}", sans-serif`;
    jaEl.style.textShadow = makeStrokeShadow(5, 0.9);
  }
  if (zhEl) {
    zhEl.style.fontFamily = `"${fontZh}", sans-serif`;
    zhEl.style.textShadow = makeStrokeShadow(6, 0.95);
  }
  const maxWrapW = Math.max(320, canvasW - marginLR * 2);
  if (!timedCues.length && !razorActive) {
    jaEl.style.display = bilingual ? "block" : "none";
    jaEl.style.fontSize = `${fsJa * ASS_FONT_METRIC_SCALE}px`;
    jaEl.style.color = "#FFFFFF";
    jaEl.textContent = wrapAssPreviewText("メリークリスマス！瑛里華！", fsJa, maxWrapW, false);
    zhEl.style.display = "block";
    zhEl.style.fontSize = `${fsZh * ASS_FONT_METRIC_SCALE}px`;
    zhEl.style.color = "#FFFFFF";
    zhEl.textContent = wrapAssPreviewText(
      "圣诞快乐！瑛里华！（导入并对齐字幕后将随播放头实时同步）",
      fsZh,
      maxWrapW,
      true
    );
    return;
  }

  if (!cue) {
    jaEl.style.display = "none";
    zhEl.style.display = "none";
    return;
  }

  const jaText = cue.text_ja || "";
  const zhText = cue.text_zh || cue.text_ja || "";
  const spkColor =
    (cue.speaker && styles[cue.speaker] && styles[cue.speaker].primary_color) ||
    (cue.cue_type === "se" ? "#A7F3D0" : cue.cue_type === "note" ? "#FDE68A" : "#FFFFFF");

  if (razorActive && tlRazorPreview.valid) {
    jaEl.style.display = bilingual && jaText ? "block" : "none";
    jaEl.style.fontSize = `${fsJa * ASS_FONT_METRIC_SCALE}px`;
    jaEl.style.color = "#FFFFFF";
    jaEl.innerHTML = jaText ? formatSplitPreviewHtml(jaText, tlRazorPreview.ratio) : "";

    zhEl.style.display = zhText ? "block" : "none";
    zhEl.style.fontSize = `${fsZh * ASS_FONT_METRIC_SCALE}px`;
    zhEl.style.color = "#FFFFFF";
    zhEl.innerHTML = zhText ? formatSplitPreviewHtml(zhText, tlRazorPreview.ratio) : "";
    return;
  }

  jaEl.style.display = bilingual && jaText ? "block" : "none";
  jaEl.style.fontSize = `${fsJa * ASS_FONT_METRIC_SCALE}px`;
  jaEl.style.color = spkColor;
  jaEl.textContent = wrapAssPreviewText(jaText, fsJa, maxWrapW, false);

  zhEl.style.display = zhText ? "block" : "none";
  zhEl.style.fontSize = `${fsZh * ASS_FONT_METRIC_SCALE}px`;
  zhEl.style.color = spkColor;
  zhEl.textContent = wrapAssPreviewText(zhText, fsZh, maxWrapW, true);
}

function renderAll() {
  renderEnvBadge();
  renderProjectSelect();
  renderTracks();
  renderCues();
  renderStyleAndPreview();
}

function switchTab(tabName) {
  document.querySelectorAll(".tab-btn").forEach((b) => {
    b.classList.toggle("active", b.dataset.tab === tabName);
  });
  document.querySelectorAll(".tab-pane").forEach((p) => {
    p.classList.toggle("active", p.id === `tab-${tabName}`);
  });
  if (tabName === "style") {
    requestAnimationFrame(() => {
      renderTimeline();
      renderPreviewCanvasOnly();
    });
    ensureTrackProxyAudio(false);
  } else {
    stopPreviewAudio();
    hideTimelineTooltip();
    hideSpotGhost();
    clearRazorPreview();
  }
}

function openModal(id) {
  $(id).classList.add("open");
}
function closeAllModals() {
  document.querySelectorAll(".modal-backdrop.open").forEach((m) => m.classList.remove("open"));
}

async function refreshState(projectId = "") {
  const res = await callAppTool("app_get_state", projectId ? { project_id: projectId } : {});
  state = { ...state, ...res };
  renderAll();
}

function formatCommandsOutput(res) {
  const lines = [];
  if (res.ass_path) lines.push(`# ASS: ${res.ass_path}`);
  if (res.mode === "single_track" && Array.isArray(res.command)) {
    lines.push("# 单段渲染命令:");
    lines.push(res.command.map((a) => (/\s/.test(a) ? `"${a}"` : a)).join(" "));
  } else if (res.mode === "multi_track") {
    for (const seg of res.segments || []) {
      lines.push(`# 片段 [${seg.track_id}]:`);
      if (Array.isArray(seg.command)) {
        lines.push(seg.command.map((a) => (/\s/.test(a) ? `"${a}"` : a)).join(" "));
      }
    }
    if (res.concat) {
      lines.push("\n# Concat 清单:");
      lines.push(res.concat.manifest_content || res.concat.manifest_path || "");
      if (Array.isArray(res.concat.command)) {
        lines.push("# 整期拼接命令:");
        lines.push(res.concat.command.map((a) => (/\s/.test(a) ? `"${a}"` : a)).join(" "));
      }
    }
  } else {
    lines.push(JSON.stringify(res, null, 2));
  }
  if (res.error) lines.push(`\n[ERROR] ${res.error}`);
  return lines.join("\n");
}

function bindEvents() {
  // Tabs
  document.querySelectorAll(".tab-btn").forEach((btn) => {
    btn.addEventListener("click", () => switchTab(btn.dataset.tab));
  });

  // Modals & Esc
  document.querySelectorAll("[data-close-modal]").forEach((btn) => {
    btn.addEventListener("click", () => $(btn.dataset.closeModal).classList.remove("open"));
  });
  window.addEventListener("keydown", (e) => {
    if (e.key === "Escape") closeAllModals();
  });

  $("btn-new-project").addEventListener("click", () => {
    $("np-outdir").value = (state.settings && state.settings.last_output_dir) || "";
    openModal("modal-new-project");
  });
  $("btn-env-badge").addEventListener("click", () => openModal("modal-settings"));
  if ($("env-qwen-badge")) {
    $("env-qwen-badge").addEventListener("click", () => openModal("modal-settings"));
  }
  $("btn-refresh").addEventListener("click", async () => {
    imageCache.clear();
    await refreshState(state.active_project_id);
    showToast("状态已刷新");
  });

  $("project-select").addEventListener("change", async (e) => {
    const pid = e.target.value;
    if (!pid) return;
    try {
      const res = await callAppTool("app_select_project", { project_id: pid });
      state = { ...state, ...res };
      selectedTrackId = "";
      resetTrackWorkspaceState();
      renderAll();
    } catch (err) {
      showToast(err.message, true);
    }
  });

  $("btn-confirm-new-project").addEventListener("click", async () => {
    const title = $("np-title").value.trim();
    const output_dir = $("np-outdir").value.trim();
    if (!title) return showToast("请输入项目名称", true);
    try {
      const res = await callAppTool("app_create_project", { title, output_dir });
      state = { ...state, ...res };
      selectedTrackId = "";
      resetTrackWorkspaceState();
      $("np-title").value = "";
      $("np-outdir").value = (state.settings && state.settings.last_output_dir) || "";
      closeAllModals();
      renderAll();
      showToast(`已创建项目：${title}`);
    } catch (err) {
      showToast(err.message, true);
    }
  });

  $("btn-del-project").addEventListener("click", async () => {
    if (!state.active_project_id) return;
    try {
      const res = await callAppTool("app_delete_project", { project_id: state.active_project_id });
      state = { ...state, ...res };
      selectedTrackId = "";
      resetTrackWorkspaceState();
      renderAll();
      showToast("已从列表移除该项目");
    } catch (err) {
      showToast(err.message, true);
    }
  });

  $("btn-save-settings").addEventListener("click", async () => {
    try {
      const res = await callAppTool("app_save_settings", {
        custom_ffmpeg: $("set-custom-ffmpeg").value.trim(),
        aligner_python: $("set-aligner-python") ? $("set-aligner-python").value.trim() : "",
        aligner_model_path: $("set-aligner-model") ? $("set-aligner-model").value.trim() : "",
      });
      state.settings = res.settings;
      state.env = res.env;
      renderEnvBadge();
      showToast("设置已保存并完成检测");
    } catch (err) {
      showToast(err.message, true);
    }
  });

  $("btn-browse-aligner-py").addEventListener("click", async () => {
    try {
      const res = await callAppTool("app_pick_file", {
        kind: "exe",
        initial_dir: $("set-aligner-python").value.trim(),
      });
      if (!res.cancelled && res.path) {
        $("set-aligner-python").value = res.path;
      }
    } catch (err) {
      showToast(err.message, true);
    }
  });

  $("btn-browse-aligner-model").addEventListener("click", async () => {
    try {
      const res = await callAppTool("app_pick_file", {
        kind: "dir",
        initial_dir: $("set-aligner-model").value.trim(),
      });
      if (!res.cancelled && res.path) {
        $("set-aligner-model").value = res.path;
      }
    } catch (err) {
      showToast(err.message, true);
    }
  });

  // Tracks & Smart Import
  const AUDIO_EXT_SET = new Set([".wav", ".mp3", ".flac", ".m4a", ".ogg", ".aac"]);
  const IMAGE_EXT_SET = new Set([".png", ".jpg", ".jpeg", ".webp"]);
  const SCRIPT_EXT_SET = new Set([".md", ".txt"]);
  const MAX_DROPPED_IMAGE_BYTES = 8 * 1024 * 1024;
  const MAX_DROPPED_SCRIPT_BYTES = 2 * 1024 * 1024;

  function fileExt(name) {
    const s = String(name || "");
    const idx = s.lastIndexOf(".");
    return idx >= 0 ? s.slice(idx).toLowerCase() : "";
  }

  function extractDroppedPaths(dt) {
    const paths = [];
    if (!dt) return paths;
    const files = dt.files ? Array.from(dt.files) : [];
    for (const f of files) {
      if (f && typeof f.path === "string" && f.path.trim()) {
        paths.push(f.path.trim());
      }
    }
    if (paths.length) return paths;
    const uriList = (dt.getData && (dt.getData("text/uri-list") || dt.getData("text/plain"))) || "";
    for (const line of uriList.split(/\r?\n/)) {
      const trimmed = line.trim();
      if (!trimmed || trimmed.startsWith("#")) continue;
      if (trimmed.toLowerCase().startsWith("file:///")) {
        let p = decodeURIComponent(trimmed.slice(8));
        if (/^[a-zA-Z]:/.test(p)) p = p.replace(/\//g, "\\");
        paths.push(p);
      }
    }
    return paths;
  }

  function readFileAsDataURL(file) {
    return new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => resolve(String(reader.result || ""));
      reader.onerror = () => reject(new Error("读取图片失败"));
      reader.readAsDataURL(file);
    });
  }

  function readFileAsText(file) {
    return new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => resolve(String(reader.result || ""));
      reader.onerror = () => reject(new Error("读取文本失败"));
      reader.readAsText(file, "utf-8");
    });
  }

  async function pickAndImportAudio() {
    const proj = getActiveProject();
    if (!proj) return showToast("请先新建或选择一个项目", true);
    try {
      const res = await callAppTool("app_pick_and_import_audio", {
        project_id: proj.project_id,
      });
      if (res.cancelled) return;
      state.active_project = res.project;
      if (res.settings) state.settings = res.settings;
      if (res.added_track_ids && res.added_track_ids.length) {
        selectedTrackId = res.added_track_ids[0];
      }
      renderAll();
      showToast(`已导入 ${res.added_count} 条音频片段`);
    } catch (err) {
      showToast(err.message, true);
    }
  }

  $("btn-import-audio").addEventListener("click", pickAndImportAudio);

  $("btn-browse-outdir").addEventListener("click", async () => {
    try {
      const res = await callAppTool("app_pick_file", {
        kind: "dir",
        initial_dir: $("np-outdir").value.trim(),
      });
      if (res.settings) state.settings = res.settings;
      if (!res.cancelled && res.path) {
        $("np-outdir").value = res.path;
      }
    } catch (err) {
      showToast(err.message, true);
    }
  });

  $("btn-browse-audio").addEventListener("click", async () => {
    const proj = getActiveProject();
    const trk = getSelectedTrack();
    if (!proj || !trk) return showToast("请先选中一个片段", true);
    try {
      const res = await callAppTool("app_pick_file", { kind: "audio" });
      if (res.settings) state.settings = res.settings;
      if (res.cancelled || !res.path) return;
      $("ed-track-audio").value = res.path;
      const up = await callAppTool("app_upsert_track", {
        project_id: proj.project_id,
        track_id: trk.track_id,
        audio_path: res.path,
      });
      state.active_project = up.project;
      renderAll();
      showToast("音频路径已更新并自动探测时长");
    } catch (err) {
      showToast(err.message, true);
    }
  });

  $("btn-browse-cover").addEventListener("click", async () => {
    const proj = getActiveProject();
    const trk = getSelectedTrack();
    if (!proj || !trk) return showToast("请先选中一个片段", true);
    try {
      const res = await callAppTool("app_pick_file", { kind: "image" });
      if (res.settings) state.settings = res.settings;
      if (res.cancelled || !res.path) return;
      imageCache.delete(res.path);
      $("ed-track-cover").value = res.path;
      const up = await callAppTool("app_upsert_track", {
        project_id: proj.project_id,
        track_id: trk.track_id,
        cover_image_path: res.path,
      });
      state.active_project = up.project;
      renderAll();
      showToast("封面图已绑定并刷新缩略图");
    } catch (err) {
      showToast(err.message, true);
    }
  });

  $("btn-browse-script").addEventListener("click", async () => {
    const proj = getActiveProject();
    const trk = getSelectedTrack();
    if (!proj || !trk) return showToast("请先选中一个片段", true);
    try {
      const pick = await callAppTool("app_pick_file", { kind: "script" });
      if (pick.settings) state.settings = pick.settings;
      if (pick.cancelled || !pick.path) return;
      $("imp-script-path").value = pick.path;
      const imp = await callAppTool("app_import_script", {
        project_id: proj.project_id,
        track_id: trk.track_id,
        script_path: pick.path,
      });
      state.active_project = imp.project;
      dirtyCues.clear();
      resetTimelineEdits();
      renderAll();
      showToast(`导入成功：${imp.stats.dialogue_count} 条台词，${imp.stats.speaker_count} 个角色`);
    } catch (err) {
      showToast(err.message, true);
    }
  });

  // Smart Drag & Drop on left sidebar
  const sidebarZone = $("sidebar-drop-zone");
  let sidebarDragDepth = 0;
  sidebarZone.addEventListener("dragenter", (e) => {
    e.preventDefault();
    sidebarDragDepth += 1;
    sidebarZone.classList.add("drop-active");
  });
  sidebarZone.addEventListener("dragover", (e) => {
    e.preventDefault();
    if (e.dataTransfer) e.dataTransfer.dropEffect = "copy";
    sidebarZone.querySelectorAll(".track-card.drag-over").forEach((el) => el.classList.remove("drag-over"));
    const elAtPoint = document.elementFromPoint(e.clientX, e.clientY);
    const card = (e.target.closest && e.target.closest(".track-card")) || (elAtPoint && elAtPoint.closest && elAtPoint.closest(".track-card"));
    if (card) card.classList.add("drag-over");
  });
  sidebarZone.addEventListener("dragleave", () => {
    sidebarDragDepth = Math.max(0, sidebarDragDepth - 1);
    if (sidebarDragDepth === 0) {
      sidebarZone.classList.remove("drop-active");
      sidebarZone.querySelectorAll(".track-card.drag-over").forEach((el) => el.classList.remove("drag-over"));
    }
  });
  sidebarZone.addEventListener("drop", async (e) => {
    e.preventDefault();
    sidebarDragDepth = 0;
    sidebarZone.classList.remove("drop-active");
    const elAtPoint = document.elementFromPoint(e.clientX, e.clientY);
    const hoveredCard =
      (e.target.closest && e.target.closest(".track-card")) ||
      (elAtPoint && elAtPoint.closest && elAtPoint.closest(".track-card"));
    const targetTid = (hoveredCard && hoveredCard.dataset.trackId) || selectedTrackId;
    sidebarZone.querySelectorAll(".track-card.drag-over").forEach((el) => el.classList.remove("drag-over"));

    const proj = getActiveProject();
    if (!proj) return showToast("请先新建或选择一个项目", true);

    const files = e.dataTransfer && e.dataTransfer.files ? Array.from(e.dataTransfer.files) : [];
    const droppedPaths = extractDroppedPaths(e.dataTransfer);
    const audioPaths = droppedPaths.filter((p) => AUDIO_EXT_SET.has(fileExt(p)));
    const imagePaths = droppedPaths.filter((p) => IMAGE_EXT_SET.has(fileExt(p)));
    const audioFiles = files.filter((f) => AUDIO_EXT_SET.has(fileExt(f.name)));
    const imageFiles = files.filter((f) => IMAGE_EXT_SET.has(fileExt(f.name)));
    const scriptFiles = files.filter((f) => SCRIPT_EXT_SET.has(fileExt(f.name)));

    // 1. Audio: NEVER read bytes with FileReader
    if (audioPaths.length) {
      try {
        const res = await callAppTool("app_import_audio_paths", {
          project_id: proj.project_id,
          audio_paths: audioPaths,
        });
        state.active_project = res.project;
        if (res.settings) state.settings = res.settings;
        if (res.added_track_ids && res.added_track_ids.length) selectedTrackId = res.added_track_ids[0];
        renderAll();
        showToast(`已拖入并导入 ${res.added_count} 条音频片段`);
      } catch (err) {
        showToast(err.message, true);
      }
      return;
    }
    if (audioFiles.length) {
      showToast("受沙盒限制无法直读音频路径，已为你打开原生多选框");
      await pickAndImportAudio();
      return;
    }

    // 2. Cover image
    if (imagePaths.length || imageFiles.length) {
      if (!targetTid) return showToast("请先选中一个片段再拖入封面图", true);
      try {
        if (imagePaths.length) {
          const imgPath = imagePaths[0];
          imageCache.delete(imgPath);
          const up = await callAppTool("app_upsert_track", {
            project_id: proj.project_id,
            track_id: targetTid,
            cover_image_path: imgPath,
          });
          state.active_project = up.project;
          selectedTrackId = targetTid;
          renderAll();
          showToast("封面图已绑定并刷新缩略图");
        } else {
          const f = imageFiles[0];
          if (f.size > MAX_DROPPED_IMAGE_BYTES) {
            return showToast("封面图超过 8 MB，请点击「浏览」按钮选择本地路径", true);
          }
          const dataUrl = await readFileAsDataURL(f);
          const res = await callAppTool("app_save_dropped_asset", {
            project_id: proj.project_id,
            track_id: targetTid,
            kind: "image",
            filename: f.name,
            content_base64: dataUrl,
          });
          imageCache.delete(res.path);
          state.active_project = res.project;
          selectedTrackId = targetTid;
          renderAll();
          showToast("封面图已落盘并绑定");
        }
      } catch (err) {
        showToast(err.message, true);
      }
      return;
    }

    // 3. Script dropped on sidebar
    if (scriptFiles.length) {
      if (!targetTid) return showToast("请先选中一个片段再拖入脚本", true);
      const f = scriptFiles[0];
      if (f.size > MAX_DROPPED_SCRIPT_BYTES) {
        return showToast("脚本文本超过 2 MB，请点击「选择文件」导入", true);
      }
      try {
        const text = await readFileAsText(f);
        const res = await callAppTool("app_import_script", {
          project_id: proj.project_id,
          track_id: targetTid,
          script_text: text,
        });
        state.active_project = res.project;
        selectedTrackId = targetTid;
        dirtyCues.clear();
        resetTimelineEdits(false);
        renderAll();
        showToast(`脚本导入成功：${res.stats.dialogue_count} 条台词`);
      } catch (err) {
        showToast(err.message, true);
      }
    }
  });

  // Smart Drag & Drop on Script Card
  const scriptDropCard = $("script-drop-card");
  scriptDropCard.addEventListener("dragover", (e) => {
    e.preventDefault();
    scriptDropCard.classList.add("drop-active");
  });
  scriptDropCard.addEventListener("dragleave", () => {
    scriptDropCard.classList.remove("drop-active");
  });
  scriptDropCard.addEventListener("drop", async (e) => {
    e.preventDefault();
    scriptDropCard.classList.remove("drop-active");
    const proj = getActiveProject();
    const trk = getSelectedTrack();
    if (!proj || !trk) return showToast("请先选中一个片段", true);
    const files = e.dataTransfer && e.dataTransfer.files ? Array.from(e.dataTransfer.files) : [];
    const scriptFile = files.find((f) => SCRIPT_EXT_SET.has(fileExt(f.name)));
    if (!scriptFile) return showToast("请拖入 .md 或 .txt 脚本文本文件", true);
    if (scriptFile.size > MAX_DROPPED_SCRIPT_BYTES) {
      return showToast("脚本文本超过 2 MB，请点击「选择文件」导入", true);
    }
    try {
      const text = await readFileAsText(scriptFile);
      const res = await callAppTool("app_import_script", {
        project_id: proj.project_id,
        track_id: trk.track_id,
        script_text: text,
      });
      state.active_project = res.project;
      dirtyCues.clear();
      resetTimelineEdits(false);
      renderAll();
      showToast(`已拖入解析：${res.stats.dialogue_count} 条台词`);
    } catch (err) {
      showToast(err.message, true);
    }
  });

  $("btn-add-track").addEventListener("click", async () => {
    const proj = getActiveProject();
    if (!proj) return showToast("请先新建或选择一个项目", true);
    try {
      const res = await callAppTool("app_upsert_track", {
        project_id: proj.project_id,
        title: `片段 ${(proj.tracks || []).length + 1}`,
      });
      state.active_project = res.project;
      selectedTrackId = res.track_id;
      renderAll();
      showToast("已添加新片段");
    } catch (err) {
      showToast(err.message, true);
    }
  });

  $("track-list").addEventListener("scroll", hideInfoTooltip);

  $("track-list").addEventListener("click", async (e) => {
    const proj = getActiveProject();
    if (!proj) return;
    const moveBtn = e.target.closest("[data-move]");
    if (moveBtn) {
      try {
        const res = await callAppTool("app_reorder_tracks", {
          project_id: proj.project_id,
          track_id: moveBtn.dataset.tid,
          direction: moveBtn.dataset.move,
        });
        state.active_project = res.project;
        renderAll();
      } catch (err) {
        showToast(err.message, true);
      }
      return;
    }
    const delBtn = e.target.closest("[data-del-track]");
    if (delBtn) {
      try {
        const res = await callAppTool("app_delete_track", {
          project_id: proj.project_id,
          track_id: delBtn.dataset.delTrack,
        });
        state.active_project = res.project;
        if (selectedTrackId === delBtn.dataset.delTrack) selectedTrackId = "";
        resetTrackWorkspaceState();
        renderAll();
        if ($("tab-style").classList.contains("active") && getSelectedTrack()) {
          ensureTrackProxyAudio(false);
        }
        showToast("已删除片段");
      } catch (err) {
        showToast(err.message, true);
      }
    }
  });

  $("btn-save-track").addEventListener("click", async () => {
    const proj = getActiveProject();
    const trk = getSelectedTrack();
    if (!proj || !trk) return;
    const coverPath = $("ed-track-cover").value.trim();
    imageCache.delete(coverPath);
    try {
      const durRaw = $("ed-track-dur").value.trim();
      const res = await callAppTool("app_upsert_track", {
        project_id: proj.project_id,
        track_id: trk.track_id,
        title: $("ed-track-title").value.trim(),
        subtitle: $("ed-track-subtitle").value.trim(),
        audio_path: $("ed-track-audio").value.trim(),
        cover_image_path: coverPath,
        duration_sec: durRaw === "" ? null : Number(durRaw),
      });
      state.active_project = res.project;
      renderAll();
      showToast("片段信息已保存");
    } catch (err) {
      showToast(err.message, true);
    }
  });

  // Import & Align
  $("btn-toggle-paste").addEventListener("click", () => {
    const box = $("paste-box");
    box.style.display = box.style.display === "none" ? "block" : "none";
  });

  $("btn-import-path").addEventListener("click", async () => {
    const proj = getActiveProject();
    const trk = getSelectedTrack();
    if (!proj || !trk) return showToast("请先选中一个片段", true);
    const sp = $("imp-script-path").value.trim();
    if (!sp) return showToast("请填写文本文件路径", true);
    try {
      const res = await callAppTool("app_import_script", {
        project_id: proj.project_id,
        track_id: trk.track_id,
        script_path: sp,
      });
      state.active_project = res.project;
      dirtyCues.clear();
      resetTimelineEdits();
      renderAll();
      showToast(`导入成功：${res.stats.dialogue_count} 条台词，${res.stats.speaker_count} 个角色`);
    } catch (err) {
      showToast(err.message, true);
    }
  });

  $("btn-import-paste").addEventListener("click", async () => {
    const proj = getActiveProject();
    const trk = getSelectedTrack();
    if (!proj || !trk) return showToast("请先选中一个片段", true);
    const txt = $("imp-script-text").value;
    if (!txt.trim()) return showToast("请先粘贴文本内容", true);
    try {
      const res = await callAppTool("app_import_script", {
        project_id: proj.project_id,
        track_id: trk.track_id,
        script_text: txt,
      });
      state.active_project = res.project;
      dirtyCues.clear();
      resetTimelineEdits();
      $("paste-box").style.display = "none";
      renderAll();
      showToast(`解析成功：${res.stats.dialogue_count} 条台词`);
    } catch (err) {
      showToast(err.message, true);
    }
  });

  $("btn-align-track").addEventListener("click", async () => {
    const proj = getActiveProject();
    const trk = getSelectedTrack();
    if (!proj || !trk) return showToast("请先选中一个片段", true);
    try {
      const res = await callAppTool("app_align_track", {
        project_id: proj.project_id,
        track_id: trk.track_id,
      });
      state.active_project = res.project;
      dirtyCues.clear();
      resetTimelineEdits();
      renderAll();
      showToast(`对齐完成：${res.aligned_count} 条时间轴已更新`);
    } catch (err) {
      showToast(err.message, true);
    }
  });

  function formatElapsedMmSs(sec) {
    const s = Math.max(0, Math.floor(Number(sec) || 0));
    const m = Math.floor(s / 60);
    const r = s % 60;
    return `${String(m).padStart(2, "0")}:${String(r).padStart(2, "0")}`;
  }

  function setAiJobButtonsDisabled(disabled) {
    document.querySelectorAll("[data-ai-job-btn]").forEach((btn) => {
      btn.disabled = !!disabled;
    });
    const btnMain = $("btn-align-qwen");
    const btnTl = $("btn-tl-align-qwen");
    if (btnMain) btnMain.textContent = disabled ? "AI 任务运行中..." : "AI 精准打轴 (Qwen3)";
    if (btnTl) btnTl.textContent = disabled ? "运行中..." : "AI 打轴";
  }

  function renderAiJobBar(job) {
    const bar = $("ai-job-bar");
    if (!bar) return;
    if (!job || job.status === "idle") {
      bar.style.display = "none";
      bar.classList.remove("is-done", "is-error");
      return;
    }
    bar.style.display = "flex";
    bar.classList.toggle("is-done", job.status === "done");
    bar.classList.toggle("is-error", job.status === "error");

    const labelEl = $("ai-job-label");
    if (labelEl) labelEl.textContent = job.label || "本地模型运行中";
    const msgEl = $("ai-job-msg");
    if (msgEl) msgEl.textContent = job.message || job.error || "处理中...";

    const progEl = $("ai-job-progress");
    const fillEl = $("ai-job-progress-fill");
    const pctEl = $("ai-job-pct");
    const isIndet = !!job.indeterminate && job.status === "running";
    const pct = Math.max(0, Math.min(100, Number(job.percent) || 0));
    if (progEl) progEl.classList.toggle("indeterminate", isIndet);
    if (fillEl) fillEl.style.width = `${isIndet ? 38 : pct}%`;
    if (pctEl) pctEl.textContent = isIndet || job.status === "error" ? "" : `${pct}%`;

    const elapEl = $("ai-job-elapsed");
    if (elapEl) elapEl.textContent = `已用 ${formatElapsedMmSs(job.elapsed_sec)}`;
  }

  function stopAiJobPolling() {
    if (aiJobPollTimer) {
      clearTimeout(aiJobPollTimer);
      aiJobPollTimer = null;
    }
    if (aiJobElapsedTimer) {
      clearInterval(aiJobElapsedTimer);
      aiJobElapsedTimer = null;
    }
  }

  function startAiJobPolling(jobId, onDone) {
    stopAiJobPolling();
    if (aiJobHideTimer) {
      clearTimeout(aiJobHideTimer);
      aiJobHideTimer = null;
    }
    aiJobActiveId = jobId || "";
    aiJobRunning = true;
    aiJobClientStartMs = Date.now();
    setAiJobButtonsDisabled(true);

    aiJobElapsedTimer = setInterval(() => {
      if (!aiJobRunning) return;
      const elapEl = $("ai-job-elapsed");
      if (elapEl) elapEl.textContent = `已用 ${formatElapsedMmSs((Date.now() - aiJobClientStartMs) / 1000)}`;
    }, 500);

    const pollOnce = async () => {
      try {
        const res = await callAppTool("app_get_ai_job_status", aiJobActiveId ? { job_id: aiJobActiveId } : {});
        if (!res || res.status === "idle") {
          aiJobRunning = false;
          stopAiJobPolling();
          setAiJobButtonsDisabled(false);
          renderAiJobBar(null);
          return;
        }
        if (typeof res.elapsed_sec === "number" && res.status === "running") {
          aiJobClientStartMs = Date.now() - res.elapsed_sec * 1000;
        }
        renderAiJobBar(res);

        if (res.status === "running") {
          aiJobPollTimer = setTimeout(pollOnce, 1200);
          return;
        }

        aiJobRunning = false;
        stopAiJobPolling();
        setAiJobButtonsDisabled(false);

        if (res.status === "done") {
          if (res.project) {
            state.active_project = res.project;
            dirtyCues.clear();
            resetTimelineEdits(false);
            renderAll();
          }
          const summary = res.message || `${res.label || "本地模型任务"}完成`;
          setPlayerAudioStatus(summary);
          showToast(summary);
          if (typeof onDone === "function") onDone(res);
          aiJobHideTimer = setTimeout(() => {
            if (!aiJobRunning) renderAiJobBar(null);
          }, 1500);
          return;
        }

        // status === "error"
        const errMsg = res.error || res.message || "本地模型任务失败";
        setPlayerAudioStatus(`AI 任务失败：${errMsg}`, true);
        showToast(errMsg, true);
        renderAiJobBar(null);
      } catch (err) {
        if (aiJobRunning) {
          aiJobPollTimer = setTimeout(pollOnce, 1500);
        }
      }
    };

    pollOnce();
  }

  async function checkActiveAiJobOnInit() {
    try {
      const res = await callAppTool("app_get_ai_job_status", {});
      if (res && res.status === "running" && res.job_id) {
        renderAiJobBar(res);
        startAiJobPolling(res.job_id);
      }
    } catch {}
  }

  async function runQwenAlign() {
    if (aiJobRunning) return showToast("本地模型正在运行中，请等待完成", true);
    const proj = getActiveProject();
    const trk = getSelectedTrack();
    if (!proj || !trk) return showToast("请先选中一个片段", true);
    if (!trk.audio_path) return showToast("请先为该片段绑定音频文件", true);
    if (!trk.cues || !trk.cues.length) return showToast("请先导入字幕文本后再执行 AI 打轴", true);

    setAiJobButtonsDisabled(true);
    setPlayerAudioStatus("正在启动 Qwen3-ForcedAligner 本地 GPU 对齐...");
    try {
      const res = await callAppTool("app_align_track_qwen", {
        project_id: proj.project_id,
        track_id: trk.track_id,
        language: "Japanese",
      });
      if (res && res.job_id) {
        renderAiJobBar(res);
        startAiJobPolling(res.job_id);
      } else {
        setAiJobButtonsDisabled(false);
        showToast("未能启动本地模型任务", true);
      }
    } catch (err) {
      setAiJobButtonsDisabled(false);
      setPlayerAudioStatus(`AI 打轴失败：${err.message}`, true);
      showToast(err.message, true);
    }
  }

  $("btn-align-qwen").addEventListener("click", runQwenAlign);
  $("btn-tl-align-qwen").addEventListener("click", runQwenAlign);
  // Expose init resume hook
  window.__checkActiveAiJobOnInit = checkActiveAiJobOnInit;

  $("filter-speaker").addEventListener("change", renderCues);
  $("filter-keyword").addEventListener("input", renderCues);

  $("btn-save-cues").addEventListener("click", async () => {
    const proj = getActiveProject();
    const trk = getSelectedTrack();
    if (!proj || !trk || !dirtyCues.size) return;
    try {
      const res = await callAppTool("app_update_cues", {
        project_id: proj.project_id,
        track_id: trk.track_id,
        updates: Array.from(dirtyCues.values()),
      });
      state.active_project = res.project;
      dirtyCues.clear();
      resetTimelineEdits();
      renderAll();
      showToast("字幕修改已保存");
    } catch (err) {
      showToast(err.message, true);
    }
  });

  // Style & live preview + ArcTime Three-Zone Studio interactions
  document.querySelectorAll(".subtab-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      const target = btn.dataset.subtab;
      document.querySelectorAll(".subtab-btn").forEach((b) => b.classList.toggle("active", b.dataset.subtab === target));
      document.querySelectorAll(".subtab-pane").forEach((p) => p.classList.toggle("active", p.id === `subtab-${target}`));
    });
  });

  function ingestQueueInput(fromBlur = false) {
    const ta = $("queue-input");
    if (!ta) return;
    const raw = ta.value;
    if (!raw.trim()) {
      if (!fromBlur) showToast("请先在输入框粘贴台词文本", true);
      return;
    }
    const items = parseQueueText(raw);
    if (!items.length) {
      if (!fromBlur) showToast("未解析出有效台词行", true);
      return;
    }
    tlPendingQueue = tlPendingQueue.concat(items);
    ta.value = "";
    renderPendingQueue();
    if (!fromBlur) {
      showToast(`已加入 ${items.length} 条待拍字幕`);
    }
  }

  $("btn-queue-parse").addEventListener("click", () => ingestQueueInput(false));
  $("queue-input").addEventListener("blur", () => {
    if ($("queue-input").value.trim()) ingestQueueInput(true);
  });
  $("btn-queue-clear").addEventListener("click", () => {
    if (!tlPendingQueue.length) return;
    tlPendingQueue = [];
    hideSpotGhost();
    renderPendingQueue();
    showToast("已清空待拍队列");
  });

  // Add speaker modal (shared by brush bar '+' and palette '+ 新增')
  function openAddSpeakerModal() {
    const proj = getActiveProject();
    if (!proj) return showToast("请先新建或选择一个项目", true);
    const nextColor = pickNextSpeakerColor(proj);
    $("new-spk-name").value = "";
    $("new-spk-color").value = nextColor;
    $("new-spk-color-hex").textContent = nextColor.toUpperCase();
    openModal("modal-add-speaker");
    setTimeout(() => $("new-spk-name").focus(), 30);
  }
  $("btn-brush-add-spk").addEventListener("click", openAddSpeakerModal);
  $("btn-palette-add-spk").addEventListener("click", openAddSpeakerModal);
  $("new-spk-color").addEventListener("input", (e) => {
    $("new-spk-color-hex").textContent = e.target.value.toUpperCase();
  });
  $("btn-confirm-add-speaker").addEventListener("click", () => {
    const proj = getActiveProject();
    if (!proj) return;
    const name = $("new-spk-name").value.trim();
    const color = ($("new-spk-color").value || "#38BDF8").toUpperCase();
    if (!name) return showToast("请输入角色名称", true);
    if (!proj.speaker_styles) proj.speaker_styles = {};
    proj.speaker_styles[name] = {
      ...(proj.speaker_styles[name] || { outline_color: "#111111" }),
      primary_color: color,
    };
    tlManualSpeakers.add(name);
    tlSpeakerStylesDirty = true;
    tlActiveBrushSpeaker = name;
    closeAllModals();
    renderBrushBar();
    renderSpeakerPalette();
    renderTimelineBlocks();
    renderPreviewCanvasOnly();
    updateTimelineActionButtons();
    showToast(`已添加角色画笔：${name}`);
  });

  if ($("cfg-canvas-preset")) {
    $("cfg-canvas-preset").addEventListener("change", () => {
      const val = $("cfg-canvas-preset").value;
      if (val === "auto") {
        const imgEl = $("preview-bg-img");
        if (imgEl && imgEl.naturalWidth > 0 && imgEl.naturalHeight > 0) {
          const sz = computeAutoCanvasSize(imgEl.naturalWidth, imgEl.naturalHeight);
          $("cfg-width").value = sz.width;
          $("cfg-height").value = sz.height;
        }
      } else if (val.includes("x")) {
        const [pw, ph] = val.split("x").map(Number);
        if (pw > 0 && ph > 0) {
          $("cfg-width").value = clampEvenDim(pw, 1920);
          $("cfg-height").value = clampEvenDim(ph, 1080);
        }
      }
      renderPreviewCanvasOnly();
    });
  }
  if ($("btn-fit-cover")) {
    $("btn-fit-cover").addEventListener("click", () => {
      const imgEl = $("preview-bg-img");
      if (!imgEl || !(imgEl.naturalWidth > 0 && imgEl.naturalHeight > 0)) {
        return showToast("当前片段尚未加载封面图", true);
      }
      const sz = computeAutoCanvasSize(imgEl.naturalWidth, imgEl.naturalHeight);
      $("cfg-width").value = sz.width;
      $("cfg-height").value = sz.height;
      if ($("cfg-canvas-preset")) $("cfg-canvas-preset").value = "auto";
      renderPreviewCanvasOnly();
      showToast(`已按封面适配画布：${sz.width}×${sz.height}`);
    });
  }
  ["cfg-width", "cfg-height"].forEach((id) => {
    const el = $(id);
    if (!el) return;
    el.addEventListener("input", () => {
      if ($("cfg-canvas-preset")) $("cfg-canvas-preset").value = "custom";
      renderPreviewCanvasOnly();
    });
    el.addEventListener("change", () => {
      el.value = clampEvenDim(el.value, id === "cfg-width" ? 1920 : 1080);
      if ($("cfg-canvas-preset")) $("cfg-canvas-preset").value = "custom";
      renderPreviewCanvasOnly();
    });
  });
  [
    "cfg-fit-mode",
    "cfg-bilingual",
    "cfg-show-heading",
    "cfg-fs-zh",
    "cfg-fs-ja",
    "cfg-fs-head",
    "cfg-head-dur",
    "cfg-font-zh",
    "cfg-font-ja",
    "cfg-margin-v",
    "cfg-margin-lr",
    "cfg-outline-w",
    "cfg-head-margin-v",
  ].forEach((id) => {
    const el = $(id);
    if (!el) return;
    el.addEventListener("input", renderPreviewCanvasOnly);
    el.addEventListener("change", renderPreviewCanvasOnly);
  });
  $("cfg-only-track-speakers").addEventListener("change", renderSpeakerPalette);
  if (typeof ResizeObserver !== "undefined" && $("preview-stage")) {
    const ro = new ResizeObserver(() => renderPreviewCanvasOnly());
    ro.observe($("preview-stage"));
  }
  window.addEventListener("resize", () => {
    renderPreviewCanvasOnly();
    drawTimelineCanvases();
  });

  $("btn-mode-select").addEventListener("click", () => setTimelineMode("select"));
  $("btn-mode-spot").addEventListener("click", () => {
    setTimelineMode("spot");
    if (!tlPendingQueue.length) {
      showToast("待拍队列为空，请先在右上角「待拍文稿」粘贴并拆分台词");
    }
  });
  $("btn-mode-razor").addEventListener("click", () => {
    setTimelineMode("razor");
    showToast("切片模式：悬停字幕块预览切分，左键点击落刀");
  });

  $("btn-confirm-edit-cue").addEventListener("click", saveCueEditModal);
  $("modal-edit-cue").addEventListener("keydown", (e) => {
    if ((e.ctrlKey || e.metaKey) && e.key === "Enter") {
      e.preventDefault();
      saveCueEditModal();
    }
  });

  $("btn-prev-cue").addEventListener("click", () => {
    const trk = getSelectedTrack();
    if (!trk) return;
    const ordered = getOrderedTimelineCues(trk);
    if (!ordered.length) return;
    let target = null;
    for (let i = ordered.length - 1; i >= 0; i--) {
      if (Number(ordered[i].start_sec) < tlPlayheadSec - 0.15) {
        target = ordered[i];
        break;
      }
    }
    if (!target) target = ordered[0];
    selectedCueIndex = target.index;
    renderTimelineBlocks();
    drawTimelineCanvases();
    seekPlayhead(Number(target.start_sec) + 0.01, true);
  });

  $("btn-next-cue").addEventListener("click", () => {
    const trk = getSelectedTrack();
    if (!trk) return;
    const ordered = getOrderedTimelineCues(trk);
    if (!ordered.length) return;
    const target = ordered.find((c) => Number(c.start_sec) > tlPlayheadSec + 0.05) || ordered[ordered.length - 1];
    selectedCueIndex = target.index;
    renderTimelineBlocks();
    drawTimelineCanvases();
    seekPlayhead(Number(target.start_sec) + 0.01, true);
  });

  $("btn-play-pause").addEventListener("click", togglePlayPause);
  $("btn-reload-proxy").addEventListener("click", () => ensureTrackProxyAudio(true));
  $("btn-player-mute").addEventListener("click", () => {
    tlMuted = !tlMuted;
    applyAudioVolume();
  });
  $("player-volume").addEventListener("input", (e) => {
    tlVolume = Math.max(0, Math.min(1, Number(e.target.value)));
    if (tlVolume > 0 && tlMuted) tlMuted = false;
    applyAudioVolume();
  });
  $("btn-audio-engine").addEventListener("click", () => {
    const wasPlaying = tlWaPlaying || ($("preview-audio") && !$("preview-audio").paused);
    stopPreviewAudio();
    tlUseWebAudio = !tlUseWebAudio;
    updateAudioEngineUi();
    setPlayerAudioStatus(tlUseWebAudio ? "已切换为 WebAudio 播放引擎" : "已切换为默认 <audio> 引擎");
    showToast(tlUseWebAudio ? "已切换为 WebAudio API 回退播放" : "已切换回默认 <audio> 播放");
    if (wasPlaying) togglePlayPause();
  });
  $("player-rate").addEventListener("change", (e) => {
    const rate = Number(e.target.value || 1);
    const audioEl = $("preview-audio");
    if (audioEl) audioEl.playbackRate = rate;
    if (tlWaPlaying && tlAudioSource && tlAudioCtx) {
      tlPlayheadSec = Math.min(
        tlDurationSec,
        Math.max(0, tlWaStartOffset + (tlAudioCtx.currentTime - tlWaStartCtxTime) * tlWaRate)
      );
      startWebAudioAt(tlPlayheadSec);
    }
  });
  $("preview-audio").addEventListener("error", () => {
    const audioEl = $("preview-audio");
    const err = audioEl && audioEl.error;
    const code = err ? err.code : "unknown";
    const msg = `音频解码/播放错误 (code=${code})，可点击「WebAudio」切换回退播放`;
    setPlayerAudioStatus(msg, true);
    showToast(msg, true);
  });
  $("preview-audio").addEventListener("ended", () => {
    stopPreviewAudio();
    tlPlayheadSec = tlDurationSec;
    updatePlayerTimeDisplay();
  });
  $("preview-audio").addEventListener("loadedmetadata", () => {
    const trk = getSelectedTrack();
    tlDurationSec = computeTimelineDuration(trk, 0);
    renderTimeline();
  });
  updateVolumeUi();
  updateAudioEngineUi();

  function applyZoom(newZoom, anchorClientX = null) {
    const clamped = Math.max(15, Math.min(120, Math.round(newZoom)));
    const sc = $("tl-scroll");
    let anchorSec = tlPlayheadSec;
    let offsetInView = 0;
    if (sc && anchorClientX !== null) {
      const rect = sc.getBoundingClientRect();
      offsetInView = anchorClientX - rect.left;
      anchorSec = (sc.scrollLeft + offsetInView) / tlPxPerSec;
    }
    tlPxPerSec = clamped;
    $("tl-zoom").value = String(clamped);
    $("tl-zoom-label").textContent = `${clamped}px/s`;
    renderTimeline();
    if (sc && anchorClientX !== null) {
      sc.scrollLeft = Math.max(0, anchorSec * tlPxPerSec - offsetInView);
      drawTimelineCanvases();
    }
  }

  $("tl-zoom").addEventListener("input", (e) => applyZoom(Number(e.target.value)));
  $("tl-scroll").addEventListener("scroll", () => {
    hideTimelineTooltip();
    clearRazorPreview();
    drawTimelineCanvases();
  });
  $("tl-scroll").addEventListener(
    "wheel",
    (e) => {
      if (!e.ctrlKey) return;
      e.preventDefault();
      const delta = e.deltaY < 0 ? 8 : -8;
      applyZoom(tlPxPerSec + delta, e.clientX);
    },
    { passive: false }
  );

  // Spot mode ghost follow over timeline
  $("tl-scroll").addEventListener("mouseenter", (e) => {
    tlLastMouse = { x: e.clientX, y: e.clientY, inside: true };
    if (tlMode === "spot") updateSpotGhost(e.clientX, e.clientY);
  });
  $("tl-scroll").addEventListener("mousemove", (e) => {
    tlLastMouse = { x: e.clientX, y: e.clientY, inside: true };
    if (tlMode === "spot") updateSpotGhost(e.clientX, e.clientY);
  });
  $("tl-scroll").addEventListener("mouseleave", () => {
    tlLastMouse.inside = false;
    hideSpotGhost();
    clearRazorPreview();
  });

  // Ruler scrub & click-to-seek
  function clientXToSec(clientX) {
    const sc = $("tl-scroll");
    if (!sc) return 0;
    const rect = sc.getBoundingClientRect();
    const x = clientX - rect.left + sc.scrollLeft;
    return Math.max(0, Math.min(tlDurationSec, x / tlPxPerSec));
  }

  $("tl-ruler-hit").addEventListener("mousedown", (e) => {
    if (e.button !== 0) return;
    e.preventDefault();
    seekPlayhead(clientXToSec(e.clientX), false);
    tlDragState = { mode: "scrub" };
  });

  // Drag-spotting start on subtitle track or waveform track
  function startSpotDrag(e) {
    if (e.button !== 0) return;
    if (tlMode !== "spot") return;
    const trk = getSelectedTrack();
    if (!trk) return;
    if (!tlPendingQueue.length) {
      showToast("待拍队列为空，请先在右上角「待拍文稿」拆分台词");
      return;
    }
    e.preventDefault();
    e.stopPropagation();
    hideSpotGhost();
    hideTimelineTooltip();
    const anchorSec = clientXToSec(e.clientX);
    tlDragState = {
      mode: "spot",
      anchorSec,
      curSec: anchorSec,
    };
    const prev = $("tl-drag-preview");
    if (prev) {
      const head = tlPendingQueue[0];
      prev.textContent = head.raw || head.text_zh || head.text_ja || "";
      prev.style.left = `${anchorSec * tlPxPerSec}px`;
      prev.style.width = "2px";
      prev.style.display = "block";
    }
    drawTimelineCanvases();
  }
  $("tl-cues-layer").addEventListener("mousedown", startSpotDrag);
  $("tl-wave-hit").addEventListener("mousedown", startSpotDrag);

  function cancelSpotDrag() {
    if (tlDragState && tlDragState.mode === "spot") {
      tlDragState = null;
      const prev = $("tl-drag-preview");
      if (prev) prev.style.display = "none";
      drawTimelineCanvases();
      if (tlLastMouse.inside) updateSpotGhost(tlLastMouse.x, tlLastMouse.y);
      return true;
    }
    return false;
  }

  // Global mousemove / mouseup for timeline dragging, spotting & ruler scrubbing
  window.addEventListener("mousemove", (e) => {
    if (!tlDragState) return;
    if (tlDragState.mode === "scrub") {
      seekPlayhead(clientXToSec(e.clientX), false);
      return;
    }
    if (tlDragState.mode === "spot") {
      tlDragState.curSec = clientXToSec(e.clientX);
      const s = Math.min(tlDragState.anchorSec, tlDragState.curSec);
      const en = Math.max(tlDragState.anchorSec, tlDragState.curSec);
      const prev = $("tl-drag-preview");
      if (prev) {
        prev.style.left = `${s * tlPxPerSec}px`;
        prev.style.width = `${Math.max(2, (en - s) * tlPxPerSec)}px`;
        prev.style.display = "block";
      }
      drawTimelineCanvases();
      return;
    }
    const dx = e.clientX - tlDragState.startX;
    if (!tlDragState.moved && Math.abs(dx) < 3) return;
    if (!tlDragState.moved) {
      pushTimelineUndoSnapshot();
      tlDragState.moved = true;
    }
    const dt = dx / tlPxPerSec;
    const { mode, cue, block, origStart, origEnd, minStart, maxEnd } = tlDragState;
    let newStart = origStart;
    let newEnd = origEnd;
    if (mode === "move") {
      const dur = origEnd - origStart;
      newStart = Math.max(minStart, Math.min(maxEnd - dur, origStart + dt));
      newEnd = newStart + dur;
    } else if (mode === "left") {
      newStart = Math.max(minStart, Math.min(origEnd - TL_MIN_CUE_DUR, origStart + dt));
    } else if (mode === "right") {
      newEnd = Math.min(maxEnd, Math.max(origStart + TL_MIN_CUE_DUR, origEnd + dt));
    }
    cue.start_sec = Math.round(newStart * 100) / 100;
    cue.end_sec = Math.round(newEnd * 100) / 100;
    cue.timestamp_source = "manual";
    block.style.left = `${cue.start_sec * tlPxPerSec}px`;
    block.style.width = `${Math.max(10, (cue.end_sec - cue.start_sec) * tlPxPerSec)}px`;
    drawTimelineCanvases();
    renderPreviewCanvasOnly();
  });

  window.addEventListener("mouseup", () => {
    if (!tlDragState) return;
    const st = tlDragState;
    tlDragState = null;
    if (st.mode === "scrub") return;
    if (st.mode === "spot") {
      const prev = $("tl-drag-preview");
      if (prev) prev.style.display = "none";
      const s = Math.min(st.anchorSec, st.curSec);
      const en = Math.max(st.anchorSec, st.curSec);
      if (en - s >= TL_MIN_SPOT_DUR) {
        commitSpottedCue(s, en);
      } else {
        drawTimelineCanvases();
        if (tlMode === "spot" && tlLastMouse.inside) updateSpotGhost(tlLastMouse.x, tlLastMouse.y);
      }
      return;
    }
    if (st.moved) {
      tlDirtyCount += 1;
      updateTimelineActionButtons();
      drawTimelineCanvases();
      renderPreviewCanvasOnly();
    } else if (st.cue) {
      // Pure click on cue block: if paused, jump playhead into cue to preview it
      const audioEl = $("preview-audio");
      if (!audioEl || audioEl.paused) {
        seekPlayhead(Number(st.cue.start_sec) + 0.02, false);
      }
    }
  });

  $("btn-tl-undo").addEventListener("click", undoTimeline);
  $("btn-tl-del-cue").addEventListener("click", deleteSelectedTimelineCue);
  $("btn-tl-save").addEventListener("click", async () => {
    const proj = getActiveProject();
    const trk = getSelectedTrack();
    if (!proj || !trk || (!tlDirtyCount && !tlSpeakerStylesDirty) || !Array.isArray(tlWorkingCues)) return;
    try {
      if (tlSpeakerStylesDirty && proj.speaker_styles) {
        const cfgRes = await callAppTool("app_update_config", {
          project_id: proj.project_id,
          speaker_styles: proj.speaker_styles,
        });
        if (cfgRes && cfgRes.project) state.active_project = cfgRes.project;
      }
      const res = await callAppTool("app_update_cues", {
        project_id: proj.project_id,
        track_id: trk.track_id,
        cues: tlWorkingCues,
      });
      state.active_project = res.project;
      dirtyCues.clear();
      resetTimelineEdits(true); // preserve remaining pending queue
      renderCues();
      renderStyleAndPreview();
      showToast("时间轴修改已保存并同步");
    } catch (err) {
      showToast(err.message, true);
    }
  });

  // Global keyboard shortcuts for ArcTime timeline (Space / Delete / Ctrl+Z / Esc / 1-9)
  window.addEventListener("keydown", (e) => {
    if (!$("tab-style").classList.contains("active")) return;
    if (e.key === "Escape") {
      if (cancelSpotDrag()) {
        e.preventDefault();
        return;
      }
    }
    if (document.querySelector(".modal-backdrop.open")) return;
    if (isTypingElement(document.activeElement)) return;
    if (e.code === "Space" || e.key === " ") {
      e.preventDefault();
      togglePlayPause();
    } else if (e.key === "Delete") {
      if (selectedCueIndex !== null) {
        e.preventDefault();
        deleteSelectedTimelineCue();
      }
    } else if ((e.ctrlKey || e.metaKey) && !e.shiftKey && e.key.toLowerCase() === "z") {
      if (tlUndoStack.length) {
        e.preventDefault();
        undoTimeline();
      }
    } else if (!e.ctrlKey && !e.metaKey && !e.altKey && e.key.toLowerCase() === "v") {
      e.preventDefault();
      setTimelineMode("select");
    } else if (!e.ctrlKey && !e.metaKey && !e.altKey && e.key.toLowerCase() === "b") {
      e.preventDefault();
      setTimelineMode("spot");
    } else if (!e.ctrlKey && !e.metaKey && !e.altKey && e.key.toLowerCase() === "c") {
      e.preventDefault();
      setTimelineMode("razor");
    } else if (!e.ctrlKey && !e.metaKey && !e.altKey && e.key >= "1" && e.key <= "9") {
      const idx = Number(e.key) - 1;
      const speakers = getBrushSpeakerList();
      if (idx < speakers.length) {
        e.preventDefault();
        selectBrushSpeaker(speakers[idx], false);
      }
    }
  });

  $("btn-save-style").addEventListener("click", async () => {
    const proj = getActiveProject();
    if (!proj) return;
    try {
      const presetVal = ($("cfg-canvas-preset") && $("cfg-canvas-preset").value) || "auto";
      const canvasMode = presetVal === "auto" ? "auto" : presetVal === "custom" ? "custom" : "preset";
      const res = await callAppTool("app_update_config", {
        project_id: proj.project_id,
        video_config: {
          width: clampEvenDim($("cfg-width") && $("cfg-width").value, 1920),
          height: clampEvenDim($("cfg-height") && $("cfg-height").value, 1080),
          canvas_mode: canvasMode,
          fit_mode: ($("cfg-fit-mode") && $("cfg-fit-mode").value) || "contain",
          bilingual: $("cfg-bilingual").checked,
          show_track_heading: $("cfg-show-heading").checked,
          font_size_zh: Number($("cfg-fs-zh").value || 56),
          font_size_ja: Number($("cfg-fs-ja").value || 34),
          heading_font_size: Number($("cfg-fs-head").value || 48),
          heading_duration_sec: Number($("cfg-head-dur").value || 4.0),
          font_zh: ($("cfg-font-zh").value || "Microsoft YaHei").trim(),
          font_ja: ($("cfg-font-ja").value || "Yu Gothic UI").trim(),
          margin_v_zh: Number($("cfg-margin-v").value || 44),
          margin_l: Number($("cfg-margin-lr").value || 60),
          margin_r: Number($("cfg-margin-lr").value || 60),
          outline_width: Number($("cfg-outline-w").value ?? 2.8),
          heading_margin_v: Number($("cfg-head-margin-v").value || 42),
        },
        speaker_styles: proj.speaker_styles,
      });
      state.active_project = res.project;
      tlSpeakerStylesDirty = false;
      renderAll();
      showToast("样式与角色配色已保存");
    } catch (err) {
      showToast(err.message, true);
    }
  });

  // Export & Render
  $("btn-export-ass").addEventListener("click", async () => {
    const proj = getActiveProject();
    const trk = getSelectedTrack();
    if (!proj || !trk) return showToast("请先选中一个片段", true);
    try {
      const res = await callAppTool("app_export_ass", {
        project_id: proj.project_id,
        track_id: trk.track_id,
      });
      $("export-status").textContent = `已导出 ASS：${res.ass_path} (${res.bytes} bytes)`;
      $("cmd-output").value = formatCommandsOutput(res);
      showToast("ASS 字幕导出成功");
    } catch (err) {
      showToast(err.message, true);
    }
  });

  async function runRender(single, dryRun) {
    const proj = getActiveProject();
    if (!proj) return showToast("请先选择项目", true);
    const trk = single ? getSelectedTrack() : null;
    if (single && !trk) return showToast("请先选中一个片段", true);
    try {
      $("export-status").textContent = dryRun ? "正在生成 Dry Run 命令..." : "正在启动后台 MP4 渲染...";
      const args = { project_id: proj.project_id, dry_run: dryRun };
      if (single) args.track_id = trk.track_id;
      const res = await callAppTool("app_render_video", args);
      if (res && res.status === "running" && res.job_id) {
        renderAiJobBar(res);
        startAiJobPolling(res.job_id, (doneRes) => {
          const stats = (doneRes && doneRes.stats) || {};
          if (doneRes && doneRes.project) state.active_project = doneRes.project;
          $("cmd-output").value = formatCommandsOutput(stats);
          const outPath = stats.output_path || (stats.concat && stats.concat.output_path) || "";
          $("export-status").textContent = `渲染完成：${outPath}`;
          renderTracks();
        });
        return;
      }
      if (res.project) state.active_project = res.project;
      $("cmd-output").value = formatCommandsOutput(res);
      $("export-status").textContent = res.ok
        ? dryRun
          ? "Dry Run 命令已生成（未执行 ffmpeg）"
          : `渲染完成：${res.output_path || (res.concat && res.concat.output_path) || ""}`
        : `渲染未完成：${res.error || "请检查输入文件与 ffmpeg"}`;
      renderTracks();
      showToast(res.ok ? (dryRun ? "Dry Run 命令已就绪" : "渲染成功") : res.error || "渲染失败", !res.ok);
    } catch (err) {
      $("export-status").textContent = `错误：${err.message}`;
      showToast(err.message, true);
    }
  }

  $("btn-render-single").addEventListener("click", () => runRender(true, false));
  $("btn-render-full").addEventListener("click", () => runRender(false, false));
  $("btn-dry-run-single").addEventListener("click", () => runRender(true, true));
  $("btn-dry-run-full").addEventListener("click", () => runRender(false, true));

  const fpsSel = $("cfg-fps");
  if (fpsSel) {
    fpsSel.addEventListener("change", async () => {
      const proj = getActiveProject();
      if (!proj) return;
      const fpsVal = Number(fpsSel.value) || 15;
      try {
        const res = await callAppTool("app_update_config", {
          project_id: proj.project_id,
          video_config: { fps: fpsVal },
        });
        if (res && res.project) state.active_project = res.project;
        showToast(`导出帧率已设为 ${fpsVal} fps`);
      } catch (err) {
        showToast(err.message, true);
      }
    });
  }

  $("btn-copy-cmd").addEventListener("click", async () => {
    const txt = $("cmd-output").value;
    if (!txt) return;
    try {
      await navigator.clipboard.writeText(txt);
      showToast("命令已复制到剪贴板");
    } catch {
      $("cmd-output").select();
      document.execCommand("copy");
      showToast("已选中并复制命令");
    }
  });
}

app.ontoolresult = (result) => {
  const sc = result && result.structuredContent;
  const pid = (sc && sc.active_project_id) || "";
  refreshState(pid).catch((err) => showToast(err.message, true));
};

app.onhostcontextchanged = (ctx) => {
  applyTheme(ctx);
};

async function init() {
  bindEvents();
  await app.connect();
  const caps = typeof app.getHostCapabilities === "function" ? app.getHostCapabilities() : null;
  isGlobalSurface = !(caps && (caps.message || caps.updateModelContext));
  applyTheme(app.getHostContext());
  try {
    await refreshState();
    if (typeof window.__checkActiveAiJobOnInit === "function") {
      await window.__checkActiveAiJobOnInit();
    }
  } catch (err) {
    showToast(`初始化失败: ${err.message}`, true);
  }
}

init();
