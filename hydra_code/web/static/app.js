import {
  escapeHtml,
  formatCost,
  formatNumber,
  renderDiffLines,
  renderMarkdownBlock,
  splitMarkdownBlocks,
} from "./render.js";

const ROLE_DESCRIPTIONS = {
  fast: "轻量经济档：Auto 路由、快速问答、代码搜索与常规命令",
  pro: "均衡主力档：日常功能实现、重构与中等复杂度模块",
  sonnet: "强编码调试档：复杂实现、跨模块重构与返工升级",
  opus: "旗舰统筹档：高难度设计、Leader 默认统筹与并行整合",
};

const LEADER_STATUS_LABELS = {
  pending: "等待中",
  assigned: "已分配",
  running: "执行中",
  completed: "已完成",
  reviewed: "已通过",
  failed: "失败",
};

const PERMISSION_MODES = [
  {
    id: "plan",
    label: "规划模式",
    desc: "只读调研代码，先输出方案待确认后执行",
  },
  {
    id: "review",
    label: "请求审查",
    desc: "本地只读自动放行，修改与命令每次确认",
  },
  {
    id: "auto",
    label: "自动模式",
    desc: "自动放行常规编辑、命令与联网，高危操作与敏感文件仍确认",
  },
  {
    id: "turbo",
    label: "极速模式",
    desc: "全部工具免确认直接执行（请确认目录可信）",
  },
];

const COLLAB_MODES = [
  { id: "auto", label: "Auto", desc: "按任务复杂度自动分流" },
  { id: "leader", label: "Leader", desc: "旗舰统筹规划，经济模型执行" },
  { id: "parallel", label: "Parallel", desc: "按模块分批并发实现与整合" },
];

const SINGLE_MODEL_MODES = [
  { id: "fast", label: "Fast", desc: "轻量经济档单模型" },
  { id: "pro", label: "Pro", desc: "均衡主力档单模型" },
  { id: "sonnet", label: "Sonnet", desc: "强编码调试档单模型" },
  { id: "opus", label: "Opus", desc: "旗舰统筹档单模型" },
];

const STANDARD_REASONING_LEVELS = ["off", "low", "medium", "high", "xhigh", "max"];
const REASONING_LEVEL_LABELS = {
  default: "默认",
  off: "关闭",
  low: "低",
  medium: "中",
  high: "高",
  xhigh: "极高",
  max: "最大",
};
const PROTECTED_REQUEST_KEYS = new Set([
  "model", "messages", "tools", "tool_choice", "stream", "stream_options",
  "max_tokens", "max_completion_tokens", "n", "stop", "response_format",
]);
const DEFAULT_REASONING_PRESETS = [
  { id: "auto", label: "自动识别", description: "按协议类型、接口地址与模型名自动推断思考参数格式", field: "", values: {} },
  {
    id: "reasoning_effort",
    label: "reasoning_effort（顶层字段）",
    description: "适用于 OpenAI、Azure、DeepSeek 及 Gemini 兼容接口",
    field: "reasoning_effort",
    values: { off: "none", low: "low", medium: "medium", high: "high", xhigh: "xhigh", max: "max" },
  },
  {
    id: "enable_thinking",
    label: "enable_thinking（布尔开关）",
    description: "适用于 Qwen、vLLM 及常见中转站的 extra_body.enable_thinking 开关",
    field: "extra_body.enable_thinking",
    values: { off: false, low: true, medium: true, high: true, xhigh: true, max: true },
  },
  {
    id: "thinking_budget",
    label: "thinking_budget（开关 + 预算）",
    description: "适用于阿里云百炼、硅基流动等支持 enable_thinking 与 thinking_budget 的接口",
    field: "extra_body",
    values: {
      off: { enable_thinking: false },
      low: { enable_thinking: true, thinking_budget: 2048 },
      medium: { enable_thinking: true, thinking_budget: 8192 },
      high: { enable_thinking: true, thinking_budget: 16384 },
      xhigh: { enable_thinking: true, thinking_budget: 32768 },
      max: { enable_thinking: true, thinking_budget: 65536 },
    },
  },
  {
    id: "thinking_object",
    label: "thinking 对象（type + budget_tokens）",
    description: "适用于智谱 GLM、豆包及 Anthropic 兼容网关",
    field: "extra_body.thinking",
    values: {
      off: { type: "disabled" },
      low: { type: "enabled", budget_tokens: 2048 },
      medium: { type: "enabled", budget_tokens: 8192 },
      high: { type: "enabled", budget_tokens: 16384 },
      xhigh: { type: "enabled", budget_tokens: 32768 },
      max: { type: "enabled", budget_tokens: 65536 },
    },
  },
  { id: "none", label: "不支持思考（不发送参数）", description: "纯非思考模型，任何档位都不会附加思考参数", field: "", values: {} },
  { id: "custom", label: "完全自定义字段", description: "自定义顶层字段、点号嵌套路径或 extra_body 多键对象合并", field: "extra_body", values: {} },
];

const LAYOUT_STORAGE_KEY = "hydra-layout-v2";
const DEFAULT_LEFT_W = 260;
const MIN_LEFT_W = 200;
const MAX_LEFT_W = 420;
const MIN_MAIN_W = 400;
const DRAWER_BREAKPOINT = 820;

const appState = {
  config: null,
  session: null,
  sessions: [],
  corrupted: [],
  showAllSessions: false,
  credMode: "local",
  ws: null,
  wsRetries: 0,
  wsStopped: false,
  reconnectTimer: null,
  authFailed: false,
  running: false,
  currentAssistant: null,
  turnHadStreamContent: false,
  autoScrollSticky: true,
  lastScrollTop: 0,
  activeToolsRunning: 0,
  liveStreamChars: 0,
  browsingWorkspace: false,
  activeDraftSession: null,
  workingState: {
    el: null,
    textEl: null,
    elapsedEl: null,
    startedAt: 0,
    timer: null,
    waiting: false,
    lastLabel: "",
  },
  rafState: {
    pending: false,
    contentDirty: false,
    thinkingDirty: false,
    monitorDirty: false,
    usageDirty: false,
    scrollDirty: false,
    scrollCheckDirty: false,
  },
  monitorSnapshot: null,
  monitorCollapsed: false,
  monitorLogsOpen: false,
  monitorActive: false,
  monitorStartEpochMs: 0,
  monitorFrozenElapsed: 0,
  monitorTimerId: null,
  todoSnapshot: null,
  modelTests: {},
  thinkRolesExpanded: false,
  thinkRoleCustomEditing: {},
  reasoningMappingExpanded: false,
  layout: {
    leftWidth: DEFAULT_LEFT_W,
    leftCollapsed: false,
  },
  atState: {
    active: false,
    items: [],
    index: 0,
    startPos: -1,
    endPos: -1,
    timer: null,
  },
};

const $ = (id) => document.getElementById(id);

function showToast(message, kind = "info") {
  const container = $("toastContainer");
  const el = document.createElement("div");
  el.className = `toast ${kind}`;
  el.textContent = message;
  container.appendChild(el);
  window.setTimeout(() => el.remove(), kind === "error" ? 5000 : 3000);
}

function setTheme(theme) {
  const next = theme === "dark" ? "dark" : "light";
  document.documentElement.setAttribute("data-theme", next);
  try {
    localStorage.setItem("hydra-theme", next);
  } catch {
    // 忽略受限环境下的 localStorage 写入失败
  }
}

function initTheme() {
  let saved = "light";
  try {
    saved = localStorage.getItem("hydra-theme") || "light";
  } catch {
    saved = "light";
  }
  setTheme(saved);
}

function isDrawerViewport() {
  return window.innerWidth <= DRAWER_BREAKPOINT;
}

function clamp(val, min, max) {
  return Math.min(max, Math.max(min, val));
}

function loadLayout() {
  try {
    const raw = localStorage.getItem(LAYOUT_STORAGE_KEY);
    if (!raw) return;
    const parsed = JSON.parse(raw);
    if (!parsed || typeof parsed !== "object") return;
    if (Number.isFinite(parsed.leftWidth)) appState.layout.leftWidth = parsed.leftWidth;
    if (typeof parsed.leftCollapsed === "boolean") appState.layout.leftCollapsed = parsed.leftCollapsed;
  } catch {
    // 忽略损坏的本地布局缓存
  }
}

function saveLayout() {
  try {
    localStorage.setItem(LAYOUT_STORAGE_KEY, JSON.stringify(appState.layout));
  } catch {
    // 忽略写入失败
  }
}

function applyLayout() {
  const l = appState.layout;
  const maxAllowed = isDrawerViewport() ? MAX_LEFT_W : Math.min(MAX_LEFT_W, Math.max(MIN_LEFT_W, window.innerWidth - MIN_MAIN_W));
  l.leftWidth = clamp(Math.round(l.leftWidth), MIN_LEFT_W, maxAllowed);
  const root = $("workbench");
  root.style.setProperty("--left-w", `${l.leftWidth}px`);
  root.classList.toggle("left-collapsed", l.leftCollapsed);
  $("toggleLeftSidebarBtn").setAttribute("aria-expanded", String(!l.leftCollapsed));
  $("drawerBackdrop").classList.toggle("hidden", !(isDrawerViewport() && !l.leftCollapsed));
}

function toggleLeftSidebar() {
  appState.layout.leftCollapsed = !appState.layout.leftCollapsed;
  applyLayout();
  saveLayout();
}

function closeDrawers() {
  if (!isDrawerViewport()) return;
  appState.layout.leftCollapsed = true;
  applyLayout();
  saveLayout();
}

function initLayout() {
  loadLayout();
  if (isDrawerViewport()) {
    appState.layout.leftCollapsed = true;
  }
  applyLayout();

  const handle = $("leftResizer");
  const root = $("workbench");
  let dragging = false;
  let startX = 0;
  let startWidth = 0;

  handle.addEventListener("pointerdown", (ev) => {
    if (isDrawerViewport() || ev.button !== 0) return;
    dragging = true;
    startX = ev.clientX;
    startWidth = appState.layout.leftWidth;
    handle.setPointerCapture(ev.pointerId);
    handle.classList.add("active");
    root.classList.add("is-resizing");
  });

  handle.addEventListener("pointermove", (ev) => {
    if (!dragging) return;
    appState.layout.leftWidth = startWidth + (ev.clientX - startX);
    applyLayout();
  });

  const endDrag = (ev) => {
    if (!dragging) return;
    dragging = false;
    if (ev && handle.hasPointerCapture(ev.pointerId)) {
      handle.releasePointerCapture(ev.pointerId);
    }
    handle.classList.remove("active");
    root.classList.remove("is-resizing");
    saveLayout();
  };

  handle.addEventListener("pointerup", endDrag);
  handle.addEventListener("pointercancel", endDrag);

  handle.addEventListener("dblclick", () => {
    appState.layout.leftWidth = DEFAULT_LEFT_W;
    applyLayout();
    saveLayout();
  });

  handle.addEventListener("keydown", (ev) => {
    if (ev.key !== "ArrowLeft" && ev.key !== "ArrowRight") return;
    ev.preventDefault();
    appState.layout.leftWidth += ev.key === "ArrowRight" ? 16 : -16;
    applyLayout();
    saveLayout();
  });
}

function autoGrowPrompt() {
  const input = $("promptInput");
  if (!input) return;
  input.style.height = "auto";
  input.style.height = `${Math.min(220, Math.max(48, input.scrollHeight))}px`;
}

function formatCompactTokens(n) {
  const val = Number(n || 0);
  if (!Number.isFinite(val) || val <= 0) return "0 tokens";
  if (val >= 1000000) return `${(val / 1000000).toFixed(1)}M tokens`;
  if (val >= 1000) return `${(val / 1000).toFixed(1)}k tokens`;
  return `${val} tokens`;
}

async function apiFetch(path, options = {}) {
  const headers = { ...(options.headers || {}) };
  const init = {
    credentials: "same-origin",
    ...options,
    headers,
  };
  if (init.body && typeof init.body !== "string") {
    headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(init.body);
  }
  const resp = await fetch(path, init);
  if (resp.status === 401) {
    appState.authFailed = true;
    appState.wsStopped = true;
    $("authErrorBanner").classList.remove("hidden");
    throw new Error("会话鉴权已失效，请重新使用启动链接访问。");
  }
  const contentType = resp.headers.get("content-type") || "";
  const data = contentType.includes("application/json") ? await resp.json() : await resp.text();
  if (!resp.ok) {
    const detail = data && typeof data === "object" ? data.detail || JSON.stringify(data) : String(data);
    throw new Error(detail || `请求失败 (${resp.status})`);
  }
  return data;
}

function setConnStatus(status, label) {
  const dot = $("connDot");
  dot.classList.remove("online", "offline");
  if (status === "online") dot.classList.add("online");
  else if (status === "offline") dot.classList.add("offline");
  $("connText").textContent = label;
}

function setRunning(running) {
  appState.running = Boolean(running);
  $("sendBtn").classList.toggle("hidden", appState.running);
  $("stopBtn").classList.toggle("hidden", !appState.running);
  const pillBtn = $("workspacePillBtn");
  if (pillBtn) pillBtn.disabled = appState.running || appState.browsingWorkspace;
  const statsBtn = $("openStatsBtn");
  if (statsBtn) statsBtn.classList.toggle("is-live", appState.running);
  $("composerHint").textContent = appState.running
    ? "任务执行中，如需审批或澄清请直接在上方卡片操作"
    : "Enter 发送 · Shift+Enter 换行 · @ 引用文件 · Ctrl+B 收起侧栏 · Ctrl+, 设置";
}

let particleSvgSeq = 0;

function buildParticleOrbSvg() {
  particleSvgSeq += 1;
  const gid = `hydra-orb-grad-${particleSvgSeq}`;
  return `
    <svg class="particle-orb" viewBox="0 0 24 24" aria-hidden="true">
      <defs>
        <linearGradient id="${gid}" x1="0%" y1="0%" x2="100%" y2="100%">
          <stop offset="0%" stop-color="#D97757"/>
          <stop offset="38%" stop-color="#F0B35B"/>
          <stop offset="72%" stop-color="#E06B7D"/>
          <stop offset="100%" stop-color="#A774C9"/>
        </linearGradient>
      </defs>
      <g class="particle-ring-a">
        <circle class="particle-dot" cx="12" cy="3.2" r="1.5" fill="url(#${gid})"/>
        <circle class="particle-dot" cx="19.6" cy="7.6" r="1.35" fill="url(#${gid})"/>
        <circle class="particle-dot" cx="18.2" cy="17.8" r="1.6" fill="url(#${gid})"/>
        <circle class="particle-dot" cx="6.2" cy="18.2" r="1.3" fill="url(#${gid})"/>
      </g>
      <g class="particle-ring-b">
        <circle class="particle-dot" cx="4.4" cy="9.2" r="1.25" fill="#F0B35B"/>
        <circle class="particle-dot" cx="12" cy="20.6" r="1.2" fill="#E06B7D"/>
        <circle class="particle-dot" cx="19.4" cy="12.6" r="1.15" fill="#A774C9"/>
      </g>
      <circle class="particle-core" cx="12" cy="12" r="2.9" fill="url(#${gid})"/>
    </svg>
  `;
}

function updateWorkingElapsed() {
  const ws = appState.workingState;
  if (!ws.elapsedEl || !ws.startedAt) return;
  const secs = Math.max(0, Math.floor((Date.now() - ws.startedAt) / 1000));
  ws.elapsedEl.textContent = `${secs}s`;
}

function ensureWorkingIndicator(label, { waiting = false } = {}) {
  const ws = appState.workingState;
  const timeline = $("timeline");
  if (!timeline) return;
  const nextLabel = label || "";
  const nextWaiting = Boolean(waiting);
  if (
    ws.el
    && ws.el.parentElement === timeline
    && timeline.lastElementChild === ws.el
    && ws.lastLabel === nextLabel
    && ws.waiting === nextWaiting
  ) {
    return;
  }
  clearEmptyState();
  if (!ws.el) {
    const row = document.createElement("div");
    row.className = "working-status-row";
    row.setAttribute("role", "status");
    row.setAttribute("aria-live", "polite");
    row.innerHTML = `${buildParticleOrbSvg()}<span class="working-status-text"></span><span class="working-status-elapsed">0s</span>`;
    ws.el = row;
    ws.textEl = row.querySelector(".working-status-text");
    ws.elapsedEl = row.querySelector(".working-status-elapsed");
    ws.startedAt = Date.now();
    if (ws.timer) window.clearInterval(ws.timer);
    ws.timer = window.setInterval(updateWorkingElapsed, 1000);
  }
  ws.waiting = nextWaiting;
  ws.lastLabel = nextLabel;
  ws.el.classList.toggle("is-waiting", ws.waiting);
  if (nextLabel && ws.textEl) ws.textEl.textContent = nextLabel;
  updateWorkingElapsed();
  if (ws.el.parentElement !== timeline || timeline.lastElementChild !== ws.el) {
    timeline.appendChild(ws.el);
  }
  scheduleScrollBottom();
}

function clearWorkingIndicator() {
  const ws = appState.workingState;
  if (ws.timer) {
    window.clearInterval(ws.timer);
    ws.timer = null;
  }
  if (ws.el) {
    ws.el.remove();
  }
  ws.el = null;
  ws.textEl = null;
  ws.elapsedEl = null;
  ws.startedAt = 0;
  ws.waiting = false;
  ws.lastLabel = "";
  appState.activeToolsRunning = 0;
}

function scheduleRafFlush() {
  if (appState.rafState.pending) return;
  appState.rafState.pending = true;
  window.requestAnimationFrame(flushRafFrame);
}

function scheduleScrollBottom() {
  if (!appState.autoScrollSticky) return;
  appState.rafState.scrollDirty = true;
  scheduleRafFlush();
}

function flushThinkingBuffer(card) {
  if (!card || !card.thinkingPending) return;
  const chunk = card.thinkingPending;
  card.thinkingPending = "";
  card.thinkingText += chunk;
  card.thinkingBox.classList.remove("hidden");
  if (!card.thinkingTextNode) {
    card.thinkingTextNode = document.createTextNode(card.thinkingText);
    card.thinkingBody.textContent = "";
    card.thinkingBody.appendChild(card.thinkingTextNode);
  } else {
    card.thinkingTextNode.appendData(chunk);
  }
  card.thinkingSummary.textContent = card.thinkingDone
    ? `思考过程（已完成 · ${card.thinkingText.length} 字）`
    : `思考中...（${card.thinkingText.length} 字）`;
  if (!card.thinkingDone && !card.thinkingBox.open) {
    card.thinkingBox.open = true;
  }
}

function patchMarkdownContainer(card, text) {
  const container = card.mdBody;
  if (!container) return;
  const nextBlocks = splitMarkdownBlocks(text);
  const prev = card.renderedBlocks || [];
  const nextRecords = [];
  const count = nextBlocks.length;

  for (let i = 0; i < count; i += 1) {
    const raw = nextBlocks[i];
    const existing = prev[i];
    if (existing && existing.raw === raw && existing.el.parentElement === container) {
      nextRecords.push(existing);
      continue;
    }
    const holder = document.createElement("div");
    holder.innerHTML = renderMarkdownBlock(raw);
    const newEl = holder.firstElementChild || document.createTextNode(raw);
    if (existing && existing.el.parentElement === container) {
      container.replaceChild(newEl, existing.el);
    } else {
      container.appendChild(newEl);
    }
    nextRecords.push({ raw, el: newEl });
  }
  for (let i = count; i < prev.length; i += 1) {
    if (prev[i].el.parentElement === container) {
      container.removeChild(prev[i].el);
    }
  }
  card.renderedBlocks = nextRecords;
  card.contentText = text;
}

function flushContentBuffer(card, force = false) {
  if (!card || !card.mdBody) return;
  if (!card.contentPending && !card.contentDirty) return;
  if (force) {
    if (card.contentPending) {
      card.contentDisplayed += card.contentPending;
      card.contentPending = "";
    }
    card.contentDirty = false;
    patchMarkdownContainer(card, card.contentDisplayed);
    if (appState.autoScrollSticky) {
      appState.rafState.scrollDirty = true;
    }
    return;
  }
  const len = card.contentPending.length;
  if (len > 0) {
    let take;
    if (len <= 8) take = Math.min(len, 3);
    else if (len <= 40) take = Math.max(4, Math.ceil(len * 0.18));
    else if (len <= 180) take = Math.ceil(len * 0.24);
    else take = Math.ceil(len * 0.35);
    // 避免切断 UTF-16 代理对导致出现孤立乱码字符
    const lastCode = card.contentPending.charCodeAt(take - 1);
    if (lastCode >= 0xD800 && lastCode <= 0xDBFF && take < len) {
      take += 1;
    }
    card.contentDisplayed += card.contentPending.slice(0, take);
    card.contentPending = card.contentPending.slice(take);
    patchMarkdownContainer(card, card.contentDisplayed);
    if (appState.autoScrollSticky) {
      appState.rafState.scrollDirty = true;
    }
  }
  if (card.contentPending.length > 0) {
    card.contentDirty = true;
    appState.rafState.contentDirty = true;
    scheduleRafFlush();
  } else {
    card.contentDirty = false;
  }
}

function flushAssistantCard(forceContent = false) {
  const card = appState.currentAssistant;
  if (!card) return;
  flushThinkingBuffer(card);
  if (forceContent) {
    flushContentBuffer(card, true);
  }
}

function refreshLiveUsagePill() {
  const s = appState.session;
  if (!s) return;
  const baseTokens = Number(s.stats?.total_tokens || 0);
  const estExtra = appState.running && appState.liveStreamChars > 0
    ? Math.ceil(appState.liveStreamChars / 3)
    : 0;
  const el = $("usagePillText");
  if (!el) return;
  if (estExtra > 0) {
    el.textContent = `~${formatCompactTokens(baseTokens + estExtra)}`;
  } else {
    el.textContent = formatCompactTokens(baseTokens);
  }
}

function flushRafFrame() {
  const rf = appState.rafState;
  rf.pending = false;

  const card = appState.currentAssistant;
  if (rf.thinkingDirty) {
    rf.thinkingDirty = false;
    if (card) flushThinkingBuffer(card);
  }
  if (rf.contentDirty) {
    rf.contentDirty = false;
    if (card) flushContentBuffer(card, false);
  }
  if (rf.monitorDirty) {
    rf.monitorDirty = false;
    renderBoardArea();
  }
  if (rf.usageDirty) {
    rf.usageDirty = false;
    refreshLiveUsagePill();
  }
  if (rf.scrollDirty) {
    rf.scrollDirty = false;
    const el = $("timeline");
    if (el && appState.autoScrollSticky) {
      el.scrollTop = el.scrollHeight;
      appState.lastScrollTop = el.scrollTop;
    }
    const btn = $("scrollBottomBtn");
    if (btn && appState.autoScrollSticky) {
      btn.classList.add("hidden");
    }
  }
  if (rf.scrollCheckDirty) {
    rf.scrollCheckDirty = false;
    updateScrollBottomButton();
  }
}

function updateScrollBottomButton() {
  const el = $("timeline");
  const btn = $("scrollBottomBtn");
  if (!el || !btn) return;
  const curTop = el.scrollTop;
  const dist = el.scrollHeight - curTop - el.clientHeight;
  if (dist <= 48) {
    appState.autoScrollSticky = true;
  } else if (curTop < appState.lastScrollTop - 4) {
    appState.autoScrollSticky = false;
  }
  appState.lastScrollTop = curTop;
  btn.classList.toggle("hidden", dist <= 120);
}

function scrollTimelineToBottom(smooth = false) {
  const el = $("timeline");
  if (!el) return;
  appState.autoScrollSticky = true;
  if (smooth) {
    el.scrollTo({ top: el.scrollHeight, behavior: "smooth" });
    $("scrollBottomBtn")?.classList.add("hidden");
  } else {
    el.scrollTop = el.scrollHeight;
    appState.lastScrollTop = el.scrollTop;
    $("scrollBottomBtn")?.classList.add("hidden");
  }
}

function clearEmptyState() {
  const empty = $("emptyState");
  if (empty) empty.remove();
}

function ensureEmptyStateIfNeeded() {
  const timeline = $("timeline");
  if (timeline.children.length > 0) return;
  const div = document.createElement("div");
  div.id = "emptyState";
  div.className = "empty-state";
  div.innerHTML = `<div class="empty-mark" aria-hidden="true"><svg viewBox="0 0 24 24" width="26" height="26" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3v18M3 12h18M6.2 6.2l11.6 11.6M17.8 6.2L6.2 17.8"/></svg></div><div class="empty-title">有什么可以一起构建的？</div><p class="empty-desc">输入编程任务即可开始协作，支持 <code>@文件名</code> 附加代码上下文。在输入框下方可随时切换权限模式与协作策略。</p>`;
  timeline.appendChild(div);
}

function appendTimelineNode(node) {
  clearEmptyState();
  const timeline = $("timeline");
  const wsEl = appState.workingState.el;
  if (wsEl && wsEl.parentElement === timeline) {
    timeline.insertBefore(node, wsEl);
  } else {
    timeline.appendChild(node);
  }
  scheduleScrollBottom();
  return node;
}

function createAssistantCard({ streaming = false, roleLabel = "hydra" } = {}) {
  const card = document.createElement("article");
  card.className = "msg msg-assistant";
  card.innerHTML = `
    <div class="msg-role">${escapeHtml(roleLabel)}</div>
    <div class="assistant-blocks"></div>
  `;
  appendTimelineNode(card);
  return {
    el: card,
    blocks: card.querySelector(".assistant-blocks"),
    thinkingBox: null,
    thinkingSummary: null,
    thinkingBody: null,
    thinkingTextNode: null,
    thinkingText: "",
    thinkingPending: "",
    thinkingDone: false,
    mdBody: null,
    contentText: "",
    contentDisplayed: "",
    contentPending: "",
    renderedBlocks: [],
    contentDirty: false,
    toolPills: null,
    lastBlockType: "",
    streaming,
    pillsByTool: [],
  };
}

function ensureThinkingBlock(card) {
  if (card.lastBlockType === "thinking" && card.thinkingBox) {
    return card.thinkingBox;
  }
  const box = document.createElement("details");
  box.className = "thinking-box";
  box.open = true;
  box.innerHTML = `<summary class="thinking-summary">思考中...</summary><div class="thinking-body"></div>`;
  card.blocks.appendChild(box);
  card.thinkingBox = box;
  card.thinkingSummary = box.querySelector(".thinking-summary");
  card.thinkingBody = box.querySelector(".thinking-body");
  card.thinkingTextNode = null;
  card.thinkingText = "";
  card.thinkingPending = "";
  card.thinkingDone = false;
  card.lastBlockType = "thinking";
  return box;
}

function ensureContentBlock(card) {
  if (card.lastBlockType === "content" && card.mdBody) {
    return card.mdBody;
  }
  if (card.contentDirty) flushContentBuffer(card, true);
  const body = document.createElement("div");
  body.className = "md-body";
  card.blocks.appendChild(body);
  card.mdBody = body;
  card.contentText = "";
  card.contentDisplayed = "";
  card.contentPending = "";
  card.renderedBlocks = [];
  card.contentDirty = false;
  card.lastBlockType = "content";
  return body;
}

function ensureToolPillsBlock(card) {
  if (card.lastBlockType === "tools" && card.toolPills) {
    return card.toolPills;
  }
  const wrap = document.createElement("div");
  wrap.className = "tool-pills";
  card.blocks.appendChild(wrap);
  card.toolPills = wrap;
  card.lastBlockType = "tools";
  return wrap;
}

function ensureAssistantCard(roleLabel = "hydra") {
  if (!appState.currentAssistant) {
    appState.currentAssistant = createAssistantCard({ streaming: true, roleLabel });
  }
  return appState.currentAssistant;
}

function finishActiveThinkingBlock(card) {
  if (!card || !card.thinkingBox) return;
  flushThinkingBuffer(card);
  card.thinkingDone = true;
  if (card.thinkingText) {
    card.thinkingSummary.textContent = `思考过程（已完成 · ${card.thinkingText.length} 字）`;
    card.thinkingBox.open = false;
  }
}

function updateAssistantThinking(card, text, finished = false) {
  if (!text) return;
  ensureThinkingBlock(card);
  card.thinkingText = text;
  card.thinkingPending = "";
  card.thinkingDone = Boolean(finished);
  card.thinkingTextNode = document.createTextNode(text);
  card.thinkingBody.textContent = "";
  card.thinkingBody.appendChild(card.thinkingTextNode);
  card.thinkingSummary.textContent = finished
    ? `思考过程（已完成 · ${text.length} 字）`
    : `思考中...（${text.length} 字）`;
  card.thinkingBox.open = !finished;
}

function updateAssistantContent(card, text) {
  ensureContentBlock(card);
  card.contentDisplayed = String(text ?? "");
  card.contentPending = "";
  card.contentDirty = false;
  patchMarkdownContainer(card, card.contentDisplayed);
  scheduleScrollBottom();
}

function addToolPill(card, role, toolName, target, state = "running") {
  const wrap = ensureToolPillsBlock(card);
  const pill = document.createElement("span");
  pill.className = `tool-pill ${state}`;
  const prefix = role ? `[${role}] ` : "";
  const suffix = target ? ` ${target.slice(0, 48)}` : "";
  if (state === "running") {
    pill.innerHTML = `<span class="particle-dot-mini" aria-hidden="true"></span><span>${escapeHtml(`${prefix}${toolName}${suffix}`)}</span>`;
  } else {
    const icon = state === "ok" ? "✓ " : "✗ ";
    pill.textContent = `${icon}${prefix}${toolName}${suffix}`;
  }
  wrap.appendChild(pill);
  card.pillsByTool.push({ toolName, role, pill });
  scheduleScrollBottom();
}

function markToolResult(card, role, toolName, success, summary) {
  for (let i = card.pillsByTool.length - 1; i >= 0; i -= 1) {
    const entry = card.pillsByTool[i];
    if (entry.toolName === toolName && entry.role === role && entry.pill.classList.contains("running")) {
      entry.pill.classList.remove("running");
      entry.pill.classList.add(success ? "ok" : "fail");
      const prefix = role ? `[${role}] ` : "";
      entry.pill.textContent = `${success ? "✓ " : "✗ "}${prefix}${toolName}${summary ? " · " + summary.slice(0, 60) : ""}`;
      scheduleScrollBottom();
      return;
    }
  }
  addToolPill(card, role, toolName, summary, success ? "ok" : "fail");
}

function renderUserMessage(content) {
  const card = document.createElement("article");
  card.className = "msg msg-user";
  card.innerHTML = `
    <div class="msg-role">用户</div>
    <div class="msg-user-text">${escapeHtml(content)}</div>
  `;
  appendTimelineNode(card);
}

function renderStoredMessages(messages) {
  clearWorkingIndicator();
  const timeline = $("timeline");
  timeline.innerHTML = "";
  appState.currentAssistant = null;

  if (!Array.isArray(messages) || !messages.length) {
    ensureEmptyStateIfNeeded();
    return;
  }

  for (const msg of messages) {
    if (!msg || typeof msg !== "object") continue;
    if (msg.role === "user") {
      renderUserMessage(msg.content || "");
    } else if (msg.role === "assistant") {
      const card = createAssistantCard({ streaming: false, roleLabel: "hydra" });
      if (msg.reasoning_content) {
        updateAssistantThinking(card, msg.reasoning_content, true);
        card.thinkingBox.open = false;
      }
      if (msg.content) {
        updateAssistantContent(card, msg.content);
      }
      if (Array.isArray(msg.tool_calls) && msg.tool_calls.length) {
        for (const tc of msg.tool_calls) {
          addToolPill(card, "", tc.name || "tool", "", "ok");
        }
      }
    }
  }
  scrollTimelineToBottom();
}

function getMonitorElapsedSeconds() {
  if (appState.monitorActive && appState.monitorStartEpochMs > 0) {
    return Math.max(0, Math.floor((Date.now() - appState.monitorStartEpochMs) / 1000));
  }
  return Math.max(0, Math.floor(Number(appState.monitorFrozenElapsed || 0)));
}

function updateMonitorElapsedDom() {
  const text = `${getMonitorElapsedSeconds()}s`;
  document.querySelectorAll("#monitorCard .monitor-elapsed-text").forEach((el) => {
    if (el.textContent !== text) el.textContent = text;
  });
}

function stopMonitorTimer(finalElapsed = null) {
  if (appState.monitorTimerId) {
    window.clearInterval(appState.monitorTimerId);
    appState.monitorTimerId = null;
  }
  if (finalElapsed !== null && finalElapsed !== undefined && Number.isFinite(Number(finalElapsed))) {
    appState.monitorFrozenElapsed = Math.max(0, Math.floor(Number(finalElapsed)));
  } else if (appState.monitorActive && appState.monitorStartEpochMs > 0) {
    appState.monitorFrozenElapsed = getMonitorElapsedSeconds();
  }
  appState.monitorActive = false;
  updateMonitorElapsedDom();
}

function syncMonitorTimer(mon, isEnd = false) {
  if (!isEnd && mon && mon.active !== false && appState.running) {
    const serverElapsed = Math.max(0, Number(mon.elapsed || 0));
    const candidateStart = Date.now() - serverElapsed * 1000;
    // 仅在首次启动或偏差超过 2 秒时重新校准，避免高频事件引起跳秒抖动
    if (!appState.monitorActive || !appState.monitorStartEpochMs || Math.abs(candidateStart - appState.monitorStartEpochMs) > 2000) {
      appState.monitorStartEpochMs = candidateStart;
    }
    appState.monitorFrozenElapsed = Math.max(0, Math.floor((Date.now() - appState.monitorStartEpochMs) / 1000));
    appState.monitorActive = true;
    if (!appState.monitorTimerId) {
      appState.monitorTimerId = window.setInterval(updateMonitorElapsedDom, 1000);
    }
    updateMonitorElapsedDom();
    return;
  }
  stopMonitorTimer(mon?.elapsed);
}

function clearMonitorState({ resetCollapse = false } = {}) {
  stopMonitorTimer(0);
  appState.monitorSnapshot = null;
  appState.monitorStartEpochMs = 0;
  appState.monitorFrozenElapsed = 0;
  appState.monitorLogsOpen = false;
  if (resetCollapse) {
    appState.monitorCollapsed = false;
  }
}

function buildMonitorCompactSummary(mon) {
  const tasks = Array.isArray(mon.tasks) ? mon.tasks : [];
  if (mon.kind === "leader") {
    if (tasks.length) {
      const done = tasks.filter((t) => t.status === "completed" || t.status === "reviewed").length;
      const running = tasks.filter((t) => t.status === "running").length;
      const failed = tasks.filter((t) => t.status === "failed").length;
      const parts = [];
      if (running > 0) parts.push(`进行中 ${running}`);
      parts.push(`已完成 ${done}/${tasks.length}`);
      if (failed > 0) parts.push(`失败 ${failed}`);
      return parts.join(" · ");
    }
    return mon.phase || "";
  }
  if (tasks.length) {
    return `${tasks.length} 个模块`;
  }
  return "";
}

function renderBoardArea() {
  const area = $("boardArea");
  const monitorCard = $("monitorCard");
  const todoCard = $("todoCard");
  const mon = appState.monitorSnapshot;
  const todo = appState.todoSnapshot;

  if (!mon) {
    monitorCard.classList.add("hidden");
    monitorCard.classList.remove("is-collapsed");
    monitorCard.innerHTML = "";
    monitorCard.onclick = null;
  } else {
    monitorCard.classList.remove("hidden");
    const collapsed = Boolean(appState.monitorCollapsed);
    monitorCard.classList.toggle("is-collapsed", collapsed);
    const elapsedSec = getMonitorElapsedSeconds();
    const isLive = Boolean(appState.monitorActive && appState.running && mon.active !== false);
    const dotHtml = isLive ? `<span class="particle-dot-mini" aria-hidden="true"></span>` : "";
    const chevronSvg = `<svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M6 9l6 6 6-6"/></svg>`;
    const toggleBtnHtml = `<button type="button" class="monitor-toggle-btn" id="toggleMonitorBtn" title="${collapsed ? "展开协作看板" : "折叠为最简状态条"}" aria-label="${collapsed ? "展开协作看板" : "折叠协作看板"}" aria-expanded="${String(!collapsed)}">${chevronSvg}</button>`;
    const compactSummary = buildMonitorCompactSummary(mon);

    if (mon.kind === "leader") {
      const roundText = mon.current_round > 0
        ? (mon.max_rounds > 0 ? `第 ${mon.current_round}/${mon.max_rounds} 轮` : `第 ${mon.current_round} 轮`)
        : "启动中";
      const rows = (mon.tasks || [])
        .map((t) => {
          const st = LEADER_STATUS_LABELS[t.status] || t.status;
          const detail = t.detail ? ` - ${t.detail}` : "";
          return `<tr><td>${escapeHtml(t.desc)}</td><td><span class="chip chip-cyan">${escapeHtml(t.worker)}</span></td><td>${escapeHtml(st + detail)}</td></tr>`;
        })
        .join("");
      const logs = (mon.logs || []).map((l) => `<li>${escapeHtml(l)}</li>`).join("");
      monitorCard.innerHTML = `
        <div class="monitor-head">
          <div class="monitor-head-left">
            ${dotHtml}
            <span class="monitor-title">Leader · ${escapeHtml(mon.leader_role || "leader")}</span>
            ${collapsed && compactSummary ? `<span class="monitor-compact-summary" title="${escapeHtml(compactSummary)}">${escapeHtml(compactSummary)}</span>` : ""}
          </div>
          <div class="monitor-head-right">
            <span class="chip">${escapeHtml(roundText)} · <span class="monitor-elapsed-text">${elapsedSec}s</span></span>
            ${toggleBtnHtml}
          </div>
        </div>
        ${collapsed ? "" : `
          <div class="monitor-phase">${escapeHtml(mon.phase || "")}</div>
          ${rows ? `<table class="monitor-table"><thead><tr><th>任务</th><th>执行者</th><th>状态</th></tr></thead><tbody>${rows}</tbody></table>` : ""}
          ${logs ? `<details class="monitor-logs" ${appState.monitorLogsOpen ? "open" : ""}><summary>活动日志（${mon.logs.length} 条）</summary><ul>${logs}</ul></details>` : ""}
        `}
      `;
    } else {
      const rows = (mon.tasks || [])
        .map((t) => `<tr><td>${escapeHtml(t.name)}</td><td>${escapeHtml(t.status)}</td></tr>`)
        .join("");
      const logs = (mon.logs || []).map((l) => `<li>${escapeHtml(l)}</li>`).join("");
      monitorCard.innerHTML = `
        <div class="monitor-head">
          <div class="monitor-head-left">
            ${dotHtml}
            <span class="monitor-title">${escapeHtml(mon.title || "并行执行")}</span>
            ${collapsed && compactSummary ? `<span class="monitor-compact-summary">${escapeHtml(compactSummary)}</span>` : ""}
          </div>
          <div class="monitor-head-right">
            <span class="chip">${(mon.tasks || []).length} 个模块 · <span class="monitor-elapsed-text">${elapsedSec}s</span></span>
            ${toggleBtnHtml}
          </div>
        </div>
        ${collapsed ? "" : `
          ${rows ? `<table class="monitor-table"><thead><tr><th>模块</th><th>状态</th></tr></thead><tbody>${rows}</tbody></table>` : ""}
          ${logs ? `<details class="monitor-logs" ${appState.monitorLogsOpen ? "open" : ""}><summary>状态日志（${mon.logs.length} 条）</summary><ul>${logs}</ul></details>` : ""}
        `}
      `;
    }

    const toggleBtn = $("toggleMonitorBtn");
    if (toggleBtn) {
      toggleBtn.addEventListener("click", (ev) => {
        ev.stopPropagation();
        appState.monitorCollapsed = !appState.monitorCollapsed;
        renderBoardArea();
      });
    }
    const logsEl = monitorCard.querySelector(".monitor-logs");
    if (logsEl) {
      logsEl.addEventListener("toggle", () => {
        appState.monitorLogsOpen = logsEl.open;
      });
    }
    monitorCard.onclick = collapsed
      ? () => {
          appState.monitorCollapsed = false;
          renderBoardArea();
        }
      : null;
  }

  if (!todo || !Array.isArray(todo.items) || !todo.items.length) {
    todoCard.classList.add("hidden");
    todoCard.innerHTML = "";
  } else {
    todoCard.classList.remove("hidden");
    const icons = {
      completed: "✓",
      in_progress: "●",
      failed: "✗",
      pending: "○",
      skipped: "-",
    };
    const itemsHtml = todo.items
      .map((item) => {
        const icon = icons[item.status] || "○";
        return `<li class="todo-item ${escapeHtml(item.status)}">${icon} ${escapeHtml(item.content)}</li>`;
      })
      .join("");
    todoCard.innerHTML = `
      <div class="monitor-head">
        <span class="monitor-title">${escapeHtml(todo.title || "任务清单")}</span>
        <span class="chip chip-green">${todo.completed || 0}/${todo.total || 0}</span>
      </div>
      <ul class="todo-items">${itemsHtml}</ul>
    `;
  }

  area.classList.toggle("hidden", !mon && (!todo || !todo.items || !todo.items.length));
}

function sendWs(payload) {
  if (!appState.ws || appState.ws.readyState !== WebSocket.OPEN) {
    showToast("WebSocket 未连接，请稍后重试。", "error");
    return false;
  }
  appState.ws.send(JSON.stringify(payload));
  return true;
}

function closePopovers() {
  $("permMenu").classList.add("hidden");
  $("permMenuBtn").setAttribute("aria-expanded", "false");
  const thinkMenu = $("thinkMenu");
  if (thinkMenu) {
    thinkMenu.classList.add("hidden");
    $("thinkMenuBtn")?.setAttribute("aria-expanded", "false");
  }
  $("collabMenu").classList.add("hidden");
  $("collabMenuBtn").setAttribute("aria-expanded", "false");
}

function getReasoningPresets() {
  const presets = appState.config?.reasoning_presets;
  return Array.isArray(presets) && presets.length ? presets : DEFAULT_REASONING_PRESETS;
}

function getReasoningPresetSpec(id) {
  return getReasoningPresets().find((p) => p.id === id) || DEFAULT_REASONING_PRESETS[0];
}

function getReasoningLabel(level) {
  if (!level || String(level).toLowerCase() === "default") return REASONING_LEVEL_LABELS.default;
  return REASONING_LEVEL_LABELS[String(level).toLowerCase()] || String(level);
}

function inferReasoningPresetClient(provider, baseUrl, modelName) {
  const prov = String(provider || "").trim().toLowerCase();
  const url = String(baseUrl || "").trim().toLowerCase();
  const model = String(modelName || "").trim().toLowerCase();
  if (
    prov === "deepseek" ||
    prov === "azure" ||
    url.includes("api.deepseek.com") ||
    url.includes("api.openai.com") ||
    url.includes("generativelanguage.googleapis.com") ||
    model.startsWith("o1") || model.startsWith("o3") || model.startsWith("o4") || model.startsWith("gpt-5")
  ) {
    return "reasoning_effort";
  }
  if (url.includes("open.bigmodel.cn") || url.includes("volces.com") || url.includes("ark.cn-")) {
    return "thinking_object";
  }
  return "enable_thinking";
}

function formatReasoningValueInput(val) {
  if (val === undefined) return "";
  if (val === null) return "null";
  if (typeof val === "string") return val;
  try {
    return JSON.stringify(val);
  } catch {
    return String(val);
  }
}

function parseReasoningValueClient(raw) {
  if (raw === null || raw === undefined) return null;
  if (typeof raw !== "string") return raw;
  const text = raw.trim();
  if (!text) return null;
  try {
    return JSON.parse(text);
  } catch {
    return text;
  }
}

function setNestedPreview(target, parts, value) {
  let cursor = target;
  for (let i = 0; i < parts.length - 1; i += 1) {
    const key = parts[i];
    if (!cursor[key] || typeof cursor[key] !== "object" || Array.isArray(cursor[key])) {
      cursor[key] = {};
    }
    cursor = cursor[key];
  }
  cursor[parts[parts.length - 1]] = value;
}

function buildReasoningPreviewPayload(profile, level, provider, baseUrl, modelName) {
  const effectivePreset = profile.preset === "auto"
    ? inferReasoningPresetClient(provider, baseUrl, modelName)
    : profile.preset;
  if (effectivePreset === "none" || !level) return {};
  const spec = getReasoningPresetSpec(effectivePreset);
  const field = (profile.field || "").trim() || spec.field || "";
  if (!field) return {};

  const values = profile.values || {};
  let hasOverride = false;
  let value = null;
  if (Object.prototype.hasOwnProperty.call(values, level)) {
    hasOverride = true;
    value = values[level];
  } else {
    const hitKey = Object.keys(values).find((k) => k.toLowerCase() === level.toLowerCase());
    if (hitKey !== undefined) {
      hasOverride = true;
      value = values[hitKey];
    }
  }
  if (!hasOverride) {
    const presetVals = spec.values || {};
    if (Object.prototype.hasOwnProperty.call(presetVals, level.toLowerCase())) {
      value = presetVals[level.toLowerCase()];
    } else {
      const parsed = parseReasoningValueClient(level);
      if (effectivePreset === "thinking_budget" && field === "extra_body" && typeof parsed === "number" && Number.isInteger(parsed)) {
        value = { enable_thinking: true, thinking_budget: parsed };
      } else if (effectivePreset === "thinking_object" && field === "extra_body.thinking" && typeof parsed === "number" && Number.isInteger(parsed)) {
        value = { type: "enabled", budget_tokens: parsed };
      } else {
        value = parsed;
      }
    }
  }
  if (value === null || value === undefined) return {};

  const out = {};
  if (field === "extra_body") {
    if (!value || typeof value !== "object" || Array.isArray(value)) return {};
    const extra = {};
    for (const [k, v] of Object.entries(value)) {
      if (k && !PROTECTED_REQUEST_KEYS.has(k)) extra[k] = v;
    }
    if (Object.keys(extra).length) out.extra_body = extra;
    return out;
  }
  const parts = field.split(".").filter(Boolean);
  if (!parts.length || PROTECTED_REQUEST_KEYS.has(parts[0])) return {};
  setNestedPreview(out, parts, value);
  return out;
}

function sendReasoningSwitch(payload) {
  sendWs({ type: "mode_switch", ...payload });
}

function renderThinkPillAndMenu() {
  const btn = $("thinkMenuBtn");
  const menu = $("thinkMenu");
  const labelEl = $("thinkPillLabel");
  if (!btn || !menu || !labelEl) return;

  const rState = appState.session?.reasoning || {};
  const sessionEffort = rState.session_effort || "";
  const roleOverrides = rState.role_overrides || {};
  const overrideKeys = Object.keys(roleOverrides);
  const customLevels = Array.isArray(rState.custom_levels) ? rState.custom_levels : [];

  let pillText = "思考 · 默认";
  let isCustomActive = false;
  if (overrideKeys.length) {
    pillText = `思考 · 按角色 (${overrideKeys.length})`;
    isCustomActive = true;
    btn.title = overrideKeys
      .map((r) => `${r}: ${getReasoningLabel(roleOverrides[r])}`)
      .join(" | ");
  } else if (sessionEffort) {
    pillText = `思考 · ${getReasoningLabel(sessionEffort)}`;
    isCustomActive = true;
    btn.title = `当前会话统一思考强度：${getReasoningLabel(sessionEffort)}`;
  } else {
    btn.title = `跟随配置默认（全局：${getReasoningLabel(rState.global_default)}）`;
  }
  labelEl.textContent = pillText;
  btn.classList.toggle("think-active", isCustomActive);

  const quickLevels = ["default", ...STANDARD_REASONING_LEVELS];
  const quickChipsHtml = quickLevels
    .map((lvl) => {
      const active = lvl === "default" ? !sessionEffort : sessionEffort === lvl;
      return `<button type="button" class="think-chip ${active ? "active" : ""}" data-think-level="${escapeHtml(lvl)}">${escapeHtml(getReasoningLabel(lvl))}</button>`;
    })
    .join("");
  const customChipsHtml = customLevels
    .map((lvl) => {
      const active = sessionEffort === lvl;
      return `<button type="button" class="think-chip custom ${active ? "active" : ""}" data-think-level="${escapeHtml(lvl)}">${escapeHtml(lvl)}</button>`;
    })
    .join("");

  const rolesInfo = rState.roles || {};
  const rolesRowsHtml = (appState.config?.valid_roles || ["fast", "pro", "sonnet", "opus"])
    .map((role) => {
      const info = rolesInfo[role] || {};
      const currentOverride = roleOverrides[role] || "";
      const roleCustomLevels = Array.isArray(info.custom_levels) ? info.custom_levels : [];
      const modelHint = info.model_ref || info.model_name || "未绑定";
      const optionValues = ["", ...STANDARD_REASONING_LEVELS, ...roleCustomLevels];
      if (currentOverride && !optionValues.includes(currentOverride)) {
        optionValues.push(currentOverride);
      }
      const optionsHtml = optionValues
        .map((val) => {
          const text = val === ""
            ? `跟随统一/默认（当前：${info.supported === false ? "不支持" : getReasoningLabel(info.effective_effort)}）`
            : `${getReasoningLabel(val)}${STANDARD_REASONING_LEVELS.includes(val) ? ` (${val})` : ""}`;
          return `<option value="${escapeHtml(val)}" ${currentOverride === val ? "selected" : ""}>${escapeHtml(text)}</option>`;
        })
        .join("") + `<option value="__custom__">自定义强度...</option>`;
      const editingCustom = Boolean(appState.thinkRoleCustomEditing[role]);
      return `
        <div class="think-role-row">
          <div class="think-role-row-head">
            <strong>${escapeHtml(role)}</strong>
            <span class="think-role-model" title="${escapeHtml(modelHint)}">${escapeHtml(modelHint)}${info.supported === false ? " · 不支持思考" : ""}</span>
          </div>
          <select class="control control-xs" data-think-role-select="${escapeHtml(role)}">${optionsHtml}</select>
          ${editingCustom ? `
            <div class="think-role-custom-inline">
              <input type="text" class="control control-xs mono-input" data-think-role-custom-input="${escapeHtml(role)}" value="${escapeHtml(currentOverride)}" placeholder="如 minimal、12000 或 JSON">
              <button type="button" class="btn btn-xs btn-primary" data-think-role-custom-apply="${escapeHtml(role)}">应用</button>
            </div>
          ` : ""}
        </div>
      `;
    })
    .join("");

  const expanded = Boolean(appState.thinkRolesExpanded);
  const customInputVal = sessionEffort && !quickLevels.includes(sessionEffort) && !customLevels.includes(sessionEffort)
    ? sessionEffort
    : "";

  menu.innerHTML = `
    <div class="popover-group-label">会话思考强度</div>
    <div class="think-chip-grid">${quickChipsHtml}${customChipsHtml}</div>
    <div class="think-custom-row">
      <input type="text" class="control control-xs mono-input" id="thinkCustomInput" value="${escapeHtml(customInputVal)}" placeholder="自定义强度（如 minimal、12000）">
      <button type="button" class="btn btn-xs btn-primary" id="thinkCustomApplyBtn">应用</button>
    </div>
    <div class="popover-sep"></div>
    <button type="button" class="think-role-toggle" id="thinkRolesToggle" aria-expanded="${String(expanded)}">
      <span>按角色分别设定${overrideKeys.length ? ` (${overrideKeys.length})` : ""}</span>
      <span>${expanded ? "▾" : "▸"}</span>
    </button>
    <div class="think-roles-panel ${expanded ? "" : "hidden"}" id="thinkRolesPanel">${rolesRowsHtml}</div>
    <div class="popover-sep"></div>
    <div class="think-popover-foot">
      <button type="button" class="link-btn" id="thinkResetBtn">重置全部为默认</button>
    </div>
  `;

  menu.querySelectorAll("[data-think-level]").forEach((chip) => {
    chip.addEventListener("click", (ev) => {
      ev.stopPropagation();
      const lvl = chip.getAttribute("data-think-level");
      sendReasoningSwitch({ reasoning_effort: lvl === "default" ? null : lvl });
    });
  });

  const applyCustom = () => {
    const val = $("thinkCustomInput")?.value.trim();
    if (!val) {
      showToast("请输入自定义思考强度值。", "error");
      return;
    }
    sendReasoningSwitch({ reasoning_effort: val });
  };
  $("thinkCustomApplyBtn")?.addEventListener("click", (ev) => {
    ev.stopPropagation();
    applyCustom();
  });
  $("thinkCustomInput")?.addEventListener("keydown", (ev) => {
    if (ev.key === "Enter") {
      ev.preventDefault();
      ev.stopPropagation();
      applyCustom();
    }
  });

  $("thinkRolesToggle")?.addEventListener("click", (ev) => {
    ev.stopPropagation();
    appState.thinkRolesExpanded = !appState.thinkRolesExpanded;
    renderThinkPillAndMenu();
  });

  menu.querySelectorAll("[data-think-role-select]").forEach((sel) => {
    sel.addEventListener("click", (ev) => ev.stopPropagation());
    sel.addEventListener("change", (ev) => {
      ev.stopPropagation();
      const role = sel.getAttribute("data-think-role-select");
      if (sel.value === "__custom__") {
        appState.thinkRoleCustomEditing[role] = true;
        renderThinkPillAndMenu();
        menu.querySelector(`[data-think-role-custom-input="${role}"]`)?.focus();
        return;
      }
      delete appState.thinkRoleCustomEditing[role];
      sendReasoningSwitch({
        role_reasoning_efforts: { [role]: sel.value === "" ? "default" : sel.value },
      });
    });
  });

  menu.querySelectorAll("[data-think-role-custom-apply]").forEach((applyBtn) => {
    applyBtn.addEventListener("click", (ev) => {
      ev.stopPropagation();
      const role = applyBtn.getAttribute("data-think-role-custom-apply");
      const val = menu.querySelector(`[data-think-role-custom-input="${role}"]`)?.value.trim() || "";
      if (!val) {
        showToast("请输入该角色的自定义思考强度。", "error");
        return;
      }
      delete appState.thinkRoleCustomEditing[role];
      sendReasoningSwitch({ role_reasoning_efforts: { [role]: val } });
    });
  });

  $("thinkResetBtn")?.addEventListener("click", (ev) => {
    ev.stopPropagation();
    appState.thinkRoleCustomEditing = {};
    sendReasoningSwitch({ reset_reasoning: true });
  });
}

function renderPermPillAndMenu() {
  const current = appState.session?.permission_mode || "review";
  const meta = PERMISSION_MODES.find((p) => p.id === current) || PERMISSION_MODES[1];
  const btn = $("permMenuBtn");
  btn.classList.remove("perm-plan", "perm-review", "perm-auto", "perm-turbo");
  btn.classList.add(`perm-${meta.id}`);
  $("permPillLabel").textContent = meta.label;

  const composerCard = document.querySelector(".composer-card");
  if (composerCard) composerCard.classList.toggle("plan-active", meta.id === "plan");
  const promptInput = $("promptInput");
  if (promptInput) {
    promptInput.placeholder = meta.id === "plan"
      ? "描述需要规划的需求，我将先只读调研并给出执行方案..."
      : "输入任务或问题，@ 可引用工作区文件...";
  }

  const menu = $("permMenu");
  menu.innerHTML = PERMISSION_MODES.map((item) => {
    const selected = item.id === current;
    return `
      <button type="button" class="popover-item ${selected ? "selected" : ""}" data-perm-mode="${item.id}" role="menuitemradio" aria-checked="${selected}">
        <span class="popover-item-main">
          <span class="popover-item-title">${escapeHtml(item.label)}</span>
          <span class="popover-item-desc">${escapeHtml(item.desc)}</span>
        </span>
        ${selected ? `<span class="popover-check">✓</span>` : ""}
      </button>
    `;
  }).join("");

  menu.querySelectorAll("[data-perm-mode]").forEach((el) => {
    el.addEventListener("click", () => {
      const targetMode = el.getAttribute("data-perm-mode");
      closePopovers();
      if (appState.session) {
        appState.session.permission_mode = targetMode;
        renderPermPillAndMenu();
      }
      sendWs({ type: "mode_switch", permission_mode: targetMode });
    });
  });
}

function getCollabLabel(session) {
  const mode = session?.mode || "auto";
  if (mode === "leader") return `Leader · ${session?.leader_role || "opus"}`;
  const all = [...COLLAB_MODES, ...SINGLE_MODEL_MODES];
  const hit = all.find((m) => m.id === mode);
  return hit ? hit.label : mode;
}

function renderCollabPillAndMenu() {
  const s = appState.session;
  const curMode = s?.mode || "auto";
  const curLeader = s?.leader_role || "opus";
  const readySet = new Set(s?.available_roles || []);
  $("collabPillLabel").textContent = getCollabLabel(s);

  const collabHtml = COLLAB_MODES.map((item) => {
    const selected = item.id === curMode;
    let extra = "";
    if (item.id === "leader") {
      const chips = ["opus", "sonnet", "pro", "fast"]
        .map((r) => `<button type="button" class="role-chip-btn ${curLeader === r ? "active" : ""}" data-leader-chip="${r}">${r}</button>`)
        .join("");
      extra = `<div class="leader-subbar"><span class="leader-subbar-label">Leader 角色</span>${chips}</div>`;
    }
    return `
      <button type="button" class="popover-item ${selected ? "selected" : ""}" data-collab-mode="${item.id}" role="menuitemradio" aria-checked="${selected}">
        <span class="popover-item-main">
          <span class="popover-item-title">${escapeHtml(item.label)}</span>
          <span class="popover-item-desc">${escapeHtml(item.desc)}</span>
        </span>
        ${selected ? `<span class="popover-check">✓</span>` : ""}
      </button>
      ${extra}
    `;
  }).join("");

  const singleHtml = SINGLE_MODEL_MODES.map((item) => {
    const selected = item.id === curMode;
    const isReady = readySet.has(item.id);
    return `
      <button type="button" class="popover-item ${selected ? "selected" : ""}" data-collab-mode="${item.id}" role="menuitemradio" aria-checked="${selected}">
        <span class="popover-item-main">
          <span class="popover-item-title">
            <span class="ready-dot ${isReady ? "on" : ""}" title="${isReady ? "已配置可用" : "未配置"}"></span>
            ${escapeHtml(item.label)}
          </span>
          <span class="popover-item-desc">${escapeHtml(item.desc)}</span>
        </span>
        ${selected ? `<span class="popover-check">✓</span>` : ""}
      </button>
    `;
  }).join("");

  const menu = $("collabMenu");
  menu.innerHTML = `
    <div class="popover-group-label">多模型协作</div>
    ${collabHtml}
    <div class="popover-sep"></div>
    <div class="popover-group-label">单模型直连</div>
    ${singleHtml}
  `;

  menu.querySelectorAll("[data-collab-mode]").forEach((el) => {
    el.addEventListener("click", () => {
      const mode = el.getAttribute("data-collab-mode");
      closePopovers();
      if (appState.session) {
        appState.session.mode = mode;
        renderCollabPillAndMenu();
      }
      sendWs({ type: "mode_switch", mode, leader_role: curLeader });
    });
  });

  menu.querySelectorAll("[data-leader-chip]").forEach((el) => {
    el.addEventListener("click", (ev) => {
      ev.stopPropagation();
      const role = el.getAttribute("data-leader-chip");
      closePopovers();
      if (appState.session) {
        appState.session.mode = "leader";
        appState.session.leader_role = role;
        renderCollabPillAndMenu();
      }
      sendWs({ type: "mode_switch", mode: "leader", leader_role: role });
    });
  });
}

function renderApprovalCard(ev) {
  const isHigh = ev.risk_level === "high";
  const card = document.createElement("section");
  card.className = `interaction-card ${isHigh ? "high" : "standard"}`;
  const detailText = [
    `请求角色：${ev.role || "-"}`,
    `执行工具：${ev.tool_name || "-"}`,
    `工作目录：${ev.working_dir || "-"}`,
    ...(ev.details || []),
  ].join("\n");
  const previewHtml = Array.isArray(ev.preview) && ev.preview.length
    ? `<div class="diff-box">${renderDiffLines(ev.preview)}</div>`
    : "";
  const sessionLabel = ev.scope_label ? `本会话允许 ${escapeHtml(ev.scope_label)}` : "本会话允许此类";
  card.innerHTML = `
    <div class="interaction-head">
      <span>${isHigh ? "高危操作确认" : "工具执行确认"}</span>
      <span class="chip ${isHigh ? "chip-red" : "chip-yellow"}">${escapeHtml(ev.risk_level || "standard")}</span>
    </div>
    ${isHigh && ev.risk_reason ? `<div class="risk-banner">风险原因：${escapeHtml(ev.risk_reason)}</div>` : ""}
    <div class="detail-lines">${escapeHtml(detailText)}</div>
    ${previewHtml}
    <div class="card-actions">
      <button type="button" class="btn btn-sm ${isHigh ? "btn-danger" : "btn-primary"}" data-decision="once">${isHigh ? "确认执行" : "允许本次"}</button>
      ${!isHigh && ev.allow_session ? `<button type="button" class="btn btn-sm btn-warn" data-decision="session">${sessionLabel}</button>` : ""}
      <button type="button" class="btn btn-sm" data-decision="deny">拒绝</button>
    </div>
  `;
  card.querySelectorAll("[data-decision]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const raw = btn.getAttribute("data-decision");
      const decision = raw === "deny" ? false : raw;
      if (!sendWs({ type: "approval_response", request_id: ev.request_id, decision })) return;
      const labels = { once: "已允许本次执行", session: "已允许本会话此类操作", deny: "已拒绝执行" };
      card.querySelector(".card-actions").innerHTML = `<span class="interaction-resolved">${labels[raw] || "已处理"}</span>`;
      if (appState.running) ensureWorkingIndicator("已提交审批，继续执行...");
    });
  });
  appendTimelineNode(card);
}

function renderAskUserCard(ev) {
  const card = document.createElement("section");
  card.className = "interaction-card info";
  const options = Array.isArray(ev.options) ? ev.options : [];
  const optionsHtml = options.length
    ? `<div class="option-list">${options
        .map((opt) => `<button type="button" class="btn btn-sm" data-opt="${escapeHtml(opt)}">${escapeHtml(opt)}</button>`)
        .join("")}</div>`
    : "";
  const defaultHint = ev.default_assumption
    ? `<div class="popover-item-desc">默认方案：${escapeHtml(ev.default_assumption)}</div>`
    : "";
  card.innerHTML = `
    <div class="interaction-head">
      <span>需求确认（${escapeHtml(ev.role || "hydra")}）</span>
    </div>
    <div>${escapeHtml(ev.question || "")}</div>
    ${optionsHtml}
    ${defaultHint}
    <input type="text" class="control control-sm ask-input" placeholder="输入回复（留空则采用默认方案）">
    <div class="card-actions">
      <button type="button" class="btn btn-sm btn-primary ask-submit">提交回复</button>
      <button type="button" class="btn btn-sm ask-default">采用默认方案</button>
    </div>
  `;
  const resolve = (answer) => {
    if (!sendWs({ type: "ask_user_response", request_id: ev.request_id, answer })) return;
    card.querySelector(".card-actions").innerHTML = `<span class="interaction-resolved">已回复：${escapeHtml(answer || "采用默认方案")}</span>`;
    card.querySelector(".ask-input").disabled = true;
    card.querySelectorAll("[data-opt]").forEach((b) => { b.disabled = true; });
    if (appState.running) ensureWorkingIndicator("已提交回复，继续执行...");
  };
  card.querySelectorAll("[data-opt]").forEach((btn) => {
    btn.addEventListener("click", () => resolve(btn.getAttribute("data-opt")));
  });
  card.querySelector(".ask-submit").addEventListener("click", () => resolve(card.querySelector(".ask-input").value.trim()));
  card.querySelector(".ask-default").addEventListener("click", () => resolve(""));
  appendTimelineNode(card);
}

function renderLoopCard(ev) {
  const card = document.createElement("section");
  card.className = "interaction-card standard";
  card.innerHTML = `
    <div class="interaction-head">
      <span>检测到疑似循环或停滞</span>
      <span class="chip chip-yellow">${escapeHtml(ev.role || "")} · 第 ${escapeHtml(String(ev.step || 0))} 轮</span>
    </div>
    <div class="detail-lines">${escapeHtml(ev.reason || "")}${ev.stats_summary ? "\n" + escapeHtml(ev.stats_summary) : ""}</div>
    <input type="text" class="control control-sm loop-input" placeholder="可选：输入补充指示后点击“按指示继续”">
    <div class="card-actions">
      <button type="button" class="btn btn-sm btn-primary" data-action="continue">继续执行</button>
      <button type="button" class="btn btn-sm" data-action="guide">按指示继续</button>
      <button type="button" class="btn btn-sm btn-warn" data-action="finish">立即总结收尾</button>
      <button type="button" class="btn btn-sm btn-danger" data-action="abort">中止任务</button>
    </div>
  `;
  card.querySelectorAll("[data-action]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const action = btn.getAttribute("data-action");
      const text = card.querySelector(".loop-input").value.trim();
      if (action === "guide" && !text) {
        showToast("请先输入补充指示内容。", "error");
        return;
      }
      if (!sendWs({ type: "loop_response", request_id: ev.request_id, action, text })) return;
      const labels = { continue: "继续执行", guide: "已发送补充指示", finish: "要求总结收尾", abort: "已中止" };
      card.querySelector(".card-actions").innerHTML = `<span class="interaction-resolved">已选择：${labels[action] || action}</span>`;
      card.querySelector(".loop-input").disabled = true;
      if (appState.running) ensureWorkingIndicator("已提交响应，继续执行...");
    });
  });
  appendTimelineNode(card);
}

function renderPlanConfirmCard(ev) {
  const card = document.createElement("section");
  card.className = "interaction-card info";
  card.innerHTML = `
    <div class="interaction-head"><span>执行计划确认</span></div>
    <div class="popover-item-desc">请审阅上方方案，选择立即执行、提交修改意见继续规划，或取消。</div>
    <input type="text" class="control control-sm plan-input" placeholder="如需修订方案，请输入修改意见">
    <div class="card-actions">
      <button type="button" class="btn btn-sm btn-primary" data-action="execute">立即执行</button>
      <button type="button" class="btn btn-sm" data-action="revise">提交修改意见</button>
      <button type="button" class="btn btn-sm" data-action="cancel">取消</button>
    </div>
  `;
  card.querySelectorAll("[data-action]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const action = btn.getAttribute("data-action");
      const text = card.querySelector(".plan-input").value.trim();
      if (action === "revise" && !text) {
        showToast("请先输入修改意见。", "error");
        return;
      }
      if (!sendWs({ type: "plan_response", request_id: ev.request_id, action, text })) return;
      const labels = { execute: "已批准执行方案", revise: "已提交修订意见", cancel: "已取消执行" };
      card.querySelector(".card-actions").innerHTML = `<span class="interaction-resolved">${labels[action] || action}</span>`;
      card.querySelector(".plan-input").disabled = true;
      if (appState.running) ensureWorkingIndicator("已提交响应，继续执行...");
    });
  });
  appendTimelineNode(card);
}

function handleWsEvent(ev) {
  if (!ev || typeof ev !== "object") return;
  switch (ev.type) {
    case "connected":
    case "state_update":
      if (ev.state) {
        applySessionState(ev.state, { renderMessages: ev.type === "connected" && !appState.running });
      }
      break;
    case "turn_start": {
      setRunning(true);
      appState.liveStreamChars = 0;
      appState.activeDraftSession = {
        session_id: ev.session_id || appState.session?.session_id || "draft",
        preview: ev.preview || "新对话",
        mode: ev.mode || appState.session?.mode || "auto",
        working_dir: ev.working_dir || appState.session?.working_dir || "",
        updated_at: new Date().toISOString(),
        message_count: Math.max(1, (appState.session?.messages?.length || 0) + 1),
      };
      if (appState.session) {
        if (ev.working_dir) appState.session.working_dir = ev.working_dir;
        if (typeof ev.git_branch === "string") appState.session.git_branch = ev.git_branch;
        updateWorkspaceBadges();
      }
      renderSessions();
      ensureWorkingIndicator("正在分析请求...");
      break;
    }
    case "stats_update": {
      appState.liveStreamChars = 0;
      if (appState.session) {
        if (ev.stats) appState.session.stats = ev.stats;
        if (ev.turn_stats) appState.session.turn_stats = ev.turn_stats;
        if (ev.checkpoint_count !== undefined && ev.checkpoint_count !== null) {
          appState.session.checkpoint_count = ev.checkpoint_count;
        }
        if (ev.work_history) appState.session.work_history = ev.work_history;
        if (ev.working_dir) appState.session.working_dir = ev.working_dir;
        if (typeof ev.git_branch === "string") appState.session.git_branch = ev.git_branch;
        if (Array.isArray(ev.instruction_files)) appState.session.instruction_files = ev.instruction_files;
        updateWorkspaceBadges();
        const statsTab = $("tab-stats");
        if (statsTab && !statsTab.classList.contains("hidden") && !$("settingsModal").classList.contains("hidden")) {
          renderStats();
        }
      }
      break;
    }
    case "turn_header": {
      flushAssistantCard(true);
      appState.currentAssistant = null;
      appState.turnHadStreamContent = false;
      appState.activeToolsRunning = 0;
      const div = document.createElement("div");
      div.className = "turn-divider";
      div.textContent = ev.title || "执行回合";
      appendTimelineNode(div);
      ensureWorkingIndicator(`已进入 ${ev.title || "执行回合"}...`);
      break;
    }
    case "stream_start": {
      const card = ensureAssistantCard(appState.session?.mode_label || "hydra");
      card.streaming = true;
      break;
    }
    case "thinking_delta": {
      const delta = ev.delta || "";
      if (!delta) break;
      const card = ensureAssistantCard();
      ensureThinkingBlock(card);
      card.thinkingPending += delta;
      appState.liveStreamChars += delta.length;
      const totalLen = card.thinkingText.length + card.thinkingPending.length;
      appState.rafState.thinkingDirty = true;
      appState.rafState.usageDirty = true;
      scheduleRafFlush();
      ensureWorkingIndicator(`正在深度思考...（${totalLen} 字）`);
      break;
    }
    case "content_delta": {
      const delta = ev.delta || "";
      if (!delta) break;
      const card = ensureAssistantCard();
      if (card.lastBlockType === "thinking") {
        finishActiveThinkingBlock(card);
      }
      ensureContentBlock(card);
      card.contentPending += delta;
      card.contentDirty = true;
      appState.turnHadStreamContent = true;
      appState.liveStreamChars += delta.length;
      appState.rafState.contentDirty = true;
      appState.rafState.usageDirty = true;
      scheduleRafFlush();
      scheduleScrollBottom();
      ensureWorkingIndicator("正在生成回复...");
      break;
    }
    case "tool_preparing": {
      appState.liveStreamChars += 32;
      appState.rafState.usageDirty = true;
      scheduleRafFlush();
      ensureWorkingIndicator(`正在准备调用 ${ev.tool_name || "tool"}（已接收 ${ev.args_chars || 0} 字）`);
      break;
    }
    case "stream_end": {
      const card = appState.currentAssistant;
      if (card) {
        card.streaming = false;
        finishActiveThinkingBlock(card);
        flushContentBuffer(card, true);
      }
      break;
    }
    case "thinking": {
      const note = document.createElement("div");
      note.className = "phase-note";
      note.textContent = ev.text || "";
      appendTimelineNode(note);
      if (ev.text) ensureWorkingIndicator(ev.text);
      break;
    }
    case "phase": {
      const note = document.createElement("div");
      note.className = "phase-note";
      note.textContent = `${ev.phase || ""}${ev.description ? " · " + ev.description : ""}`;
      appendTimelineNode(note);
      ensureWorkingIndicator(note.textContent || "处理中...");
      break;
    }
    case "tool_start": {
      const card = ensureAssistantCard();
      finishActiveThinkingBlock(card);
      flushContentBuffer(card, true);
      addToolPill(card, ev.role || "", ev.tool_name || "tool", ev.target || "", "running");
      appState.activeToolsRunning += 1;
      const toolLabel = appState.activeToolsRunning > 1
        ? `正在并行执行 ${appState.activeToolsRunning} 个工具...`
        : `正在执行 ${ev.tool_name || "tool"}...`;
      ensureWorkingIndicator(toolLabel);
      break;
    }
    case "tool_result": {
      const card = ensureAssistantCard();
      markToolResult(card, ev.role || "", ev.tool_name || "tool", Boolean(ev.success), ev.summary || "");
      appState.activeToolsRunning = Math.max(0, appState.activeToolsRunning - 1);
      const nextLabel = appState.activeToolsRunning > 0
        ? `正在并行执行 ${appState.activeToolsRunning} 个工具...`
        : "正在分析工具结果...";
      ensureWorkingIndicator(nextLabel);
      break;
    }
    case "monitor_start":
    case "monitor_update":
      appState.monitorSnapshot = ev.monitor || null;
      syncMonitorTimer(ev.monitor, false);
      appState.rafState.monitorDirty = true;
      scheduleRafFlush();
      if (ev.monitor?.phase) {
        ensureWorkingIndicator(ev.monitor.phase);
      }
      break;
    case "monitor_end":
      appState.monitorSnapshot = ev.monitor || appState.monitorSnapshot;
      syncMonitorTimer(appState.monitorSnapshot, true);
      renderBoardArea();
      break;
    case "todo_update":
      appState.todoSnapshot = ev;
      renderBoardArea();
      break;
    case "plan_ready": {
      flushAssistantCard(true);
      const card = createAssistantCard({ streaming: false, roleLabel: "规划方案 (/plan)" });
      updateAssistantContent(card, ev.plan_text || "");
      appState.currentAssistant = null;
      appState.turnHadStreamContent = true;
      break;
    }
    case "plan_cancelled":
    case "cancelled": {
      flushAssistantCard(true);
      clearWorkingIndicator();
      stopMonitorTimer();
      const note = document.createElement("div");
      note.className = "notice-muted";
      note.textContent = ev.message || "已取消";
      appendTimelineNode(note);
      break;
    }
    case "approval_request":
      flushAssistantCard(true);
      appState.currentAssistant = null;
      renderApprovalCard(ev);
      ensureWorkingIndicator("等待你的确认...", { waiting: true });
      break;
    case "ask_user_request":
      flushAssistantCard(true);
      appState.currentAssistant = null;
      renderAskUserCard(ev);
      ensureWorkingIndicator("等待你的回复...", { waiting: true });
      break;
    case "loop_intervention_request":
      flushAssistantCard(true);
      appState.currentAssistant = null;
      renderLoopCard(ev);
      ensureWorkingIndicator("等待你的处理决定...", { waiting: true });
      break;
    case "plan_confirm_request":
      flushAssistantCard(true);
      appState.currentAssistant = null;
      renderPlanConfirmCard(ev);
      ensureWorkingIndicator("等待你确认执行计划...", { waiting: true });
      break;
    case "turn_footer": {
      flushAssistantCard(true);
      const parts = [`耗时 ${Number(ev.elapsed || 0).toFixed(1)}s`];
      if (ev.stats) {
        if (ev.stats.total_calls) parts.push(`调用 ${ev.stats.total_calls} 次`);
        if (ev.stats.tokens_summary) parts.push(`Tokens: ${ev.stats.tokens_summary}`);
        if (ev.stats.cost) parts.push(`费用 ${ev.stats.cost}`);
      }
      if (ev.extra) parts.push(ev.extra);
      const foot = document.createElement("div");
      foot.className = "turn-footer";
      foot.textContent = parts.join(" | ");
      appendTimelineNode(foot);
      break;
    }
    case "error": {
      flushAssistantCard(true);
      const errEl = document.createElement("div");
      errEl.className = "notice-error";
      errEl.textContent = ev.message || "发生未知错误";
      appendTimelineNode(errEl);
      break;
    }
    case "turn_complete": {
      flushAssistantCard(true);
      clearWorkingIndicator();
      stopMonitorTimer();
      if (ev.response && !appState.turnHadStreamContent) {
        const card = ensureAssistantCard(ev.mode || "hydra");
        updateAssistantContent(card, ev.response);
      }
      if (ev.save_error) {
        showToast(`会话保存失败：${ev.save_error}`, "error");
      }
      appState.currentAssistant = null;
      appState.turnHadStreamContent = false;
      appState.liveStreamChars = 0;
      setRunning(false);
      if (appState.session) {
        appState.session.stats = ev.stats || appState.session.stats;
        appState.session.turn_stats = ev.turn_stats || appState.session.turn_stats;
        appState.session.memory = ev.memory || appState.session.memory;
        appState.session.checkpoint_count = ev.checkpoint_count ?? appState.session.checkpoint_count;
        appState.session.work_history = ev.work_history || appState.session.work_history;
        updateWorkspaceBadges();
        renderStats();
      }
      loadSessions();
      break;
    }
    default:
      break;
  }
}

function connectWebSocket() {
  if (appState.wsStopped || appState.authFailed) return;
  if (appState.reconnectTimer) {
    window.clearTimeout(appState.reconnectTimer);
    appState.reconnectTimer = null;
  }
  const proto = location.protocol === "https:" ? "wss:" : "ws:";
  const ws = new WebSocket(`${proto}//${location.host}/ws/session`);
  appState.ws = ws;
  setConnStatus("connecting", "连接中...");

  ws.addEventListener("open", () => {
    appState.wsRetries = 0;
    setConnStatus("online", "已连接");
  });

  ws.addEventListener("message", (event) => {
    try {
      handleWsEvent(JSON.parse(event.data));
    } catch {
      // 忽略异常帧
    }
  });

  ws.addEventListener("close", (event) => {
    if (event.code === 4401 || event.code === 4403) {
      appState.wsStopped = true;
      appState.authFailed = event.code === 4401;
      setConnStatus("offline", "鉴权失败");
      if (event.code === 4401) $("authErrorBanner").classList.remove("hidden");
      return;
    }
    setConnStatus("offline", "已断开");
    clearWorkingIndicator();
    stopMonitorTimer();
    setRunning(false);
    if (!appState.wsStopped) {
      const delay = Math.min(10000, 1000 * 2 ** appState.wsRetries);
      appState.wsRetries += 1;
      appState.reconnectTimer = window.setTimeout(connectWebSocket, delay);
    }
  });
}

function formatWorkspaceDisplay(fullPath) {
  const raw = String(fullPath || "").trim();
  if (!raw) return "未选择目录";
  const normalized = raw.replace(/[\\/]+$/, "");
  if (!normalized) return raw;
  const sep = raw.includes("\\") ? "\\" : "/";
  const parts = normalized.split(/[\\/]+/).filter(Boolean);
  if (parts.length <= 2) return normalized;
  return `…${sep}${parts.slice(-2).join(sep)}`;
}

function updateWorkspaceBadges() {
  const s = appState.session;
  if (!s) return;
  const pathEl = $("workspacePath");
  if (pathEl) {
    pathEl.textContent = formatWorkspaceDisplay(s.working_dir);
    pathEl.title = s.working_dir;
  }
  const pillBtn = $("workspacePillBtn");
  if (pillBtn) {
    pillBtn.title = `${s.working_dir}\n点击打开系统资源管理器切换工作目录`;
    pillBtn.disabled = appState.running || appState.browsingWorkspace;
  }
  const chips = [];
  if (s.git_branch) chips.push(`<span class="chip chip-cyan">git:${escapeHtml(s.git_branch)}</span>`);
  for (const file of s.instruction_files || []) {
    chips.push(`<span class="chip chip-green">${escapeHtml(file)}</span>`);
  }
  $("workspaceMeta").innerHTML = chips.join("");
  $("checkpointBadge").textContent = String(s.checkpoint_count || 0);
  refreshLiveUsagePill();

  const noRoles = !Array.isArray(s.available_roles) || s.available_roles.length === 0;
  $("setupBanner").classList.toggle("hidden", !noRoles);
  $("settingsDot").classList.toggle("hidden", !noRoles);

  renderPermPillAndMenu();
  renderThinkPillAndMenu();
  renderCollabPillAndMenu();
}

function applySessionState(state, { renderMessages = false } = {}) {
  appState.session = state;
  updateWorkspaceBadges();
  setRunning(Boolean(state.running));
  if (renderMessages) {
    renderStoredMessages(state.messages || []);
  }
  renderStats();
}

function renderConfig() {
  const cfg = appState.config;
  if (!cfg) return;
  const backend = cfg.credential_backend || {};
  const backendLabel = backend.backend === "keyring"
    ? "系统凭据库 (keyring)"
    : backend.backend === "dpapi"
      ? "Windows DPAPI 加密文件"
      : "仅环境变量 (env:)";
  $("credentialBackendInfo").textContent = `当前凭据后端：${backendLabel} · 配置：${cfg.config_path}`;

  const models = cfg.models || [];
  const listEl = $("modelList");
  if (!models.length) {
    listEl.innerHTML = `<div class="backend-pill">暂无模型，请在下方表单添加模型与密钥。</div>`;
  } else {
    listEl.innerHTML = models
      .map((m) => {
        const secret = m.secret || {};
        const keyBadge = secret.configured
          ? `<span class="chip chip-green">${escapeHtml(secret.source)} · ${escapeHtml(secret.hint)}</span>`
          : `<span class="chip chip-yellow">未配置密钥</span>`;
        const testRes = appState.modelTests[m.name];
        const testHtml = testRes
          ? `<div class="model-test-result ${testRes.ok ? "ok" : "fail"}">${
              testRes.loading
                ? "正在测试连通性..."
                : testRes.ok
                  ? `连通正常（${testRes.latency_ms}ms）${testRes.reply_preview ? " · " + escapeHtml(testRes.reply_preview) : ""}`
                  : `测试失败：${escapeHtml(testRes.error)}`
            }</div>`
          : "";
        const thinkChipLabel = m.reasoning_preset === "none"
          ? "不支持思考"
          : `思考:${m.reasoning_preset === "auto" ? `auto→${m.inferred_preset}` : m.reasoning_preset}${m.reasoning_effort ? ` (${getReasoningLabel(m.reasoning_effort)})` : ""}`;
        return `
          <div class="model-card" data-model="${escapeHtml(m.name)}">
            <div class="model-head">
              <span class="model-title">${escapeHtml(m.name)}</span>
              ${keyBadge}
            </div>
            <div class="model-meta">${escapeHtml(m.provider)} · ${escapeHtml(m.model_name)}</div>
            <div class="model-meta">${escapeHtml(m.base_url)}</div>
            <div><span class="chip">${escapeHtml(thinkChipLabel)}</span></div>
            ${m.description ? `<div class="role-desc">${escapeHtml(m.description)}</div>` : ""}
            <div class="model-actions">
              <button type="button" class="btn btn-xs" data-test-model="${escapeHtml(m.name)}">测试连通</button>
              <button type="button" class="btn btn-xs" data-edit-model="${escapeHtml(m.name)}">编辑</button>
              <button type="button" class="btn btn-xs btn-danger" data-delete-model="${escapeHtml(m.name)}">删除</button>
            </div>
            ${testHtml}
          </div>
        `;
      })
      .join("");
    listEl.querySelectorAll("[data-test-model]").forEach((btn) => {
      btn.addEventListener("click", () => testModel(btn.getAttribute("data-test-model")));
    });
    listEl.querySelectorAll("[data-edit-model]").forEach((btn) => {
      btn.addEventListener("click", () => fillModelForm(btn.getAttribute("data-edit-model")));
    });
    listEl.querySelectorAll("[data-delete-model]").forEach((btn) => {
      btn.addEventListener("click", () => deleteModel(btn.getAttribute("data-delete-model")));
    });
  }

  const presetSelect = $("mReasoningPreset");
  if (presetSelect) {
    const prevPreset = presetSelect.value;
    presetSelect.innerHTML = getReasoningPresets()
      .map((p) => `<option value="${escapeHtml(p.id)}">${escapeHtml(p.label)}</option>`)
      .join("");
    presetSelect.value = prevPreset || "auto";
  }
  syncReasoningFormUI();

  const rolesWrap = $("rolesFields");
  const modelOptions = [`<option value="">（未绑定）</option>`]
    .concat(models.map((m) => `<option value="${escapeHtml(m.name)}">${escapeHtml(m.name)} (${escapeHtml(m.model_name)})</option>`))
    .join("");
  rolesWrap.innerHTML = (cfg.valid_roles || ["fast", "pro", "sonnet", "opus"])
    .map((role) => {
      const info = (cfg.roles || {})[role] || {};
      const badge = info.configured
        ? `<span class="chip chip-green">已就绪</span>`
        : `<span class="chip">未就绪</span>`;
      return `
        <div class="role-item" data-role-card="${escapeHtml(role)}">
          <div class="role-item-head"><strong>${escapeHtml(role)}</strong>${badge}</div>
          <div class="role-desc">${escapeHtml(ROLE_DESCRIPTIONS[role] || "")}</div>
          <select class="control control-sm" data-role-select="${escapeHtml(role)}">${modelOptions}</select>
          <div class="role-think-wrap">
            <span class="role-think-label">角色默认思考强度</span>
            <select class="control control-sm" data-role-think-select="${escapeHtml(role)}"></select>
            <div class="role-think-hint hidden" data-role-think-hint="${escapeHtml(role)}">该模型已设为不支持思考，不发送思考参数</div>
          </div>
        </div>
      `;
    })
    .join("");

  const populateRoleThinkSelect = (role, modelName, currentVal) => {
    const thinkSel = rolesWrap.querySelector(`[data-role-think-select="${role}"]`);
    const hintEl = rolesWrap.querySelector(`[data-role-think-hint="${role}"]`);
    if (!thinkSel) return;
    const model = models.find((m) => m.name === modelName);
    const customLevels = model && Array.isArray(model.custom_levels) ? model.custom_levels : [];
    const unsupported = model
      ? (model.reasoning_preset === "none")
      : false;
    const opts = [{ value: "", label: "跟随模型/全局默认" }]
      .concat(STANDARD_REASONING_LEVELS.map((l) => ({ value: l, label: `${getReasoningLabel(l)} (${l})` })))
      .concat(customLevels.map((l) => ({ value: l, label: `${l}（自定义）` })));
    if (currentVal && !opts.some((o) => o.value === currentVal)) {
      opts.push({ value: currentVal, label: `${currentVal}（自定义）` });
    }
    thinkSel.innerHTML = opts
      .map((o) => `<option value="${escapeHtml(o.value)}">${escapeHtml(o.label)}</option>`)
      .join("");
    thinkSel.value = currentVal || "";
    if (hintEl) hintEl.classList.toggle("hidden", !unsupported);
  };

  rolesWrap.querySelectorAll("[data-role-select]").forEach((sel) => {
    const role = sel.getAttribute("data-role-select");
    const info = (cfg.roles || {})[role] || {};
    sel.value = info.use_model || "";
    populateRoleThinkSelect(role, sel.value, info.reasoning_effort || "");
    sel.addEventListener("change", () => {
      const thinkSel = rolesWrap.querySelector(`[data-role-think-select="${role}"]`);
      populateRoleThinkSelect(role, sel.value, thinkSel ? thinkSel.value : "");
    });
  });

  const s = cfg.settings || {};
  $("sDefaultMode").value = s.default_work_mode || "auto";
  $("sMaxTokens").value = s.max_tokens ?? 4096;
  $("sTemperature").value = s.temperature ?? 0;
  $("sMaxTurns").value = s.max_turns ?? 0;
  $("sTimeout").value = s.request_timeout ?? "";
  $("sSingleModel").checked = Boolean(s.single_model_mode);
  $("sAutoCompact").checked = s.auto_compact !== false;
  if ($("sVerifyAfterEdit")) $("sVerifyAfterEdit").checked = s.verify_after_edit !== false;
  $("sAutoApprove").checked = Boolean(s.auto_approve);
  const globalThinkSel = $("sDefaultReasoning");
  if (globalThinkSel) {
    const allCustom = Array.from(new Set(models.flatMap((m) => m.custom_levels || [])));
    const curVal = s.default_reasoning_effort || "";
    const opts = [{ value: "", label: "不全局指定（继承模型/角色）" }]
      .concat(STANDARD_REASONING_LEVELS.map((l) => ({ value: l, label: `${getReasoningLabel(l)} (${l})` })))
      .concat(allCustom.map((l) => ({ value: l, label: `${l}（自定义）` })));
    if (curVal && !opts.some((o) => o.value === curVal)) {
      opts.push({ value: curVal, label: `${curVal}（自定义）` });
    }
    globalThinkSel.innerHTML = opts
      .map((o) => `<option value="${escapeHtml(o.value)}">${escapeHtml(o.label)}</option>`)
      .join("");
    globalThinkSel.value = curVal;
  }
}

function renderStats() {
  const s = appState.session;
  if (!s) return;
  const st = s.stats || {};
  const cost = formatCost(st.estimated_cost);
  $("statsSummaryCard").innerHTML = `
    <div class="stat-title">会话累计统计</div>
    <div class="stat-grid">
      <div class="stat-metric"><div class="stat-label">调用次数</div><div class="stat-val">${formatNumber(st.total_calls)}</div></div>
      <div class="stat-metric"><div class="stat-label">总 Tokens</div><div class="stat-val">${formatNumber(st.total_tokens)}</div></div>
      <div class="stat-metric"><div class="stat-label">输入 / 输出</div><div class="stat-val">${formatNumber(st.prompt_tokens)} / ${formatNumber(st.completion_tokens)}</div></div>
      <div class="stat-metric"><div class="stat-label">缓存命中</div><div class="stat-val">${formatNumber(st.cached_tokens)}</div></div>
    </div>
    ${cost ? `<div class="form-note">估算费用：${escapeHtml(cost)}${st.has_estimated ? "（含估算）" : ""}</div>` : ""}
  `;

  const byRoleEntries = Object.entries(st.by_role || {});
  $("statsByRoleCard").innerHTML = `
    <div class="stat-title">分角色用量</div>
    ${
      byRoleEntries.length
        ? `<table class="monitor-table"><thead><tr><th>角色</th><th>次数</th><th>Tokens</th></tr></thead><tbody>${byRoleEntries
            .map(([role, info]) => `<tr><td>${escapeHtml(role)}</td><td>${formatNumber(info.calls)}</td><td>${formatNumber(info.total_tokens)}</td></tr>`)
            .join("")}</tbody></table>`
        : `<div class="popover-item-desc">暂无调用记录</div>`
    }
  `;

  const mem = s.memory || {};
  $("memoryCard").innerHTML = `
    <div class="stat-title">会话记忆</div>
    <div class="stat-grid">
      <div class="stat-metric"><div class="stat-label">记忆消息</div><div class="stat-val">${formatNumber(mem.message_count)}</div></div>
      <div class="stat-metric"><div class="stat-label">摘要 / 决策</div><div class="stat-val">${formatNumber(mem.summary_count)} / ${formatNumber(mem.key_decisions)}</div></div>
    </div>
  `;

  const wh = s.work_history || {};
  const listSection = (label, arr) =>
    arr && arr.length ? `<div class="stat-label" style="margin-top:8px">${label}</div><ul class="stat-list">${arr.map((f) => `<li>${escapeHtml(f)}</li>`).join("")}</ul>` : "";
  const body =
    listSection("新建文件", wh.files_created) +
    listSection("修改文件", wh.files_modified) +
    listSection("删除文件", wh.files_deleted);
  $("workHistoryCard").innerHTML = `<div class="stat-title">本会话文件变更</div>${body || `<div class="popover-item-desc">暂无变更记录</div>`}`;
}

function renderSessions() {
  const notice = $("corruptedNotice");
  if (appState.corrupted.length) {
    notice.classList.remove("hidden");
    notice.textContent = `已跳过 ${appState.corrupted.length} 个损坏会话文件：${appState.corrupted.join(", ")}`;
  } else {
    notice.classList.add("hidden");
  }

  const listEl = $("sessionList");
  const currentId = appState.session?.session_id;
  const draft = appState.activeDraftSession;
  const currentDir = String(appState.session?.working_dir || "").toLowerCase();
  const displaySessions = [];
  const seenIds = new Set();

  if (draft && draft.session_id) {
    const draftDir = String(draft.working_dir || "").toLowerCase();
    const matchesScope = appState.showAllSessions || !currentDir || !draftDir || draftDir === currentDir;
    if (matchesScope) {
      displaySessions.push({ ...draft, _isLive: appState.running });
      seenIds.add(draft.session_id);
    }
  }
  for (const item of appState.sessions) {
    if (!item || seenIds.has(item.session_id)) continue;
    displaySessions.push({
      ...item,
      _isLive: appState.running && item.session_id === currentId,
    });
    seenIds.add(item.session_id);
  }

  if (!displaySessions.length) {
    listEl.innerHTML = `<div class="popover-item-desc">暂无已保存会话</div>`;
    return;
  }
  listEl.innerHTML = displaySessions
    .map((item) => {
      const active = item.session_id === currentId ? "active" : "";
      const runningCls = item._isLive ? "is-running" : "";
      const timeText = item._isLive ? "进行中" : (item.updated_at || "").slice(5, 16).replace("T", " ");
      const label = item.preview || item.session_id;
      const previewInner = item._isLive
        ? `<span class="particle-dot-mini" aria-hidden="true"></span><span class="session-preview-text">${escapeHtml(label)}</span>`
        : escapeHtml(label);
      return `
        <button type="button" class="session-item ${active} ${runningCls}" data-resume-id="${escapeHtml(item.session_id)}">
          <div class="session-preview">${previewInner}</div>
          <div class="session-meta">
            <span>${escapeHtml(item.mode || "")} · ${item.message_count || 0} 条</span>
            <span>${escapeHtml(timeText)}</span>
          </div>
        </button>
      `;
    })
    .join("");
  listEl.querySelectorAll("[data-resume-id]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const targetId = btn.getAttribute("data-resume-id");
      if (targetId === currentId && appState.running) return;
      resumeSession(targetId);
    });
  });
}

function setCredMode(mode) {
  appState.credMode = mode === "env" ? "env" : "local";
  $("credModeGroup").querySelectorAll(".seg-btn").forEach((b) => {
    const active = b.getAttribute("data-cred-mode") === appState.credMode;
    b.classList.toggle("active", active);
    b.setAttribute("aria-selected", String(active));
  });
  $("credLocalRow").classList.toggle("hidden", appState.credMode !== "local");
  $("credEnvRow").classList.toggle("hidden", appState.credMode !== "env");
}

function syncProviderUI() {
  $("mApiVersionWrap").classList.toggle("hidden", $("mProvider").value !== "azure");
  syncReasoningFormUI();
}

function addCustomReasoningRow(name = "", value = "") {
  const wrap = $("mReasoningCustomRows");
  if (!wrap) return;
  const row = document.createElement("div");
  row.className = "reasoning-custom-row";
  row.innerHTML = `
    <input type="text" class="control control-xs" data-custom-lvl-name value="${escapeHtml(name)}" placeholder="档位名如 minimal">
    <input type="text" class="control control-xs" data-custom-lvl-val value="${escapeHtml(value)}" placeholder="值或 JSON，如 12000">
    <button type="button" class="btn btn-xs btn-danger" data-remove-custom-lvl>删除</button>
  `;
  row.querySelector("[data-remove-custom-lvl]").addEventListener("click", () => {
    row.remove();
    syncReasoningFormUI();
  });
  row.querySelectorAll("input").forEach((inp) => {
    inp.addEventListener("input", () => syncReasoningFormUI());
  });
  wrap.appendChild(row);
}

function renderReasoningStdRows(valuesMap = {}) {
  const wrap = $("mReasoningStdRows");
  if (!wrap) return;
  wrap.innerHTML = STANDARD_REASONING_LEVELS.map((lvl) => {
    const has = Object.prototype.hasOwnProperty.call(valuesMap, lvl);
    const val = has ? formatReasoningValueInput(valuesMap[lvl]) : "";
    return `
      <div class="reasoning-row">
        <span class="reasoning-row-key">${escapeHtml(lvl)}</span>
        <input type="text" class="control control-xs" data-std-lvl="${escapeHtml(lvl)}" value="${escapeHtml(val)}" placeholder="留空沿用预设">
      </div>
    `;
  }).join("");
  wrap.querySelectorAll("[data-std-lvl]").forEach((inp) => {
    inp.addEventListener("input", () => syncReasoningFormUI());
  });
}

function collectReasoningValuesFromForm() {
  const values = {};
  document.querySelectorAll("#mReasoningStdRows [data-std-lvl]").forEach((inp) => {
    const lvl = inp.getAttribute("data-std-lvl");
    const raw = inp.value.trim();
    if (!raw) return;
    values[lvl] = raw.toLowerCase() === "null" ? null : parseReasoningValueClient(raw);
  });
  document.querySelectorAll("#mReasoningCustomRows .reasoning-custom-row").forEach((row) => {
    const name = row.querySelector("[data-custom-lvl-name]")?.value.trim() || "";
    const raw = row.querySelector("[data-custom-lvl-val]")?.value.trim() || "";
    if (!name || name.toLowerCase() === "default" || !raw) return;
    values[name] = raw.toLowerCase() === "null" ? null : parseReasoningValueClient(raw);
  });
  return values;
}

function syncReasoningFormUI() {
  const presetEl = $("mReasoningPreset");
  if (!presetEl) return;
  const preset = presetEl.value || "auto";
  const provider = $("mProvider")?.value || "openai";
  const baseUrl = $("mBaseUrl")?.value || "";
  const modelName = $("mModelName")?.value || "";
  const inferred = inferReasoningPresetClient(provider, baseUrl, modelName);
  const effPreset = preset === "auto" ? inferred : preset;
  const spec = getReasoningPresetSpec(effPreset);

  const hintEl = $("mReasoningAutoHint");
  if (hintEl) {
    hintEl.textContent = preset === "auto"
      ? `自动识别 → ${inferred}`
      : (preset === "none" ? "不发送思考参数" : spec.label.split("（")[0]);
  }
  const descEl = $("mReasoningPresetDesc");
  if (descEl) {
    const isDashscope = baseUrl.toLowerCase().includes("dashscope");
    let desc = getReasoningPresetSpec(preset).description || "";
    if (preset === "auto" && isDashscope) {
      desc += "（检测到百炼端点：如需思考预算控制，可切换为 thinking_budget 预设）";
    }
    descEl.textContent = desc;
  }

  const isNone = preset === "none";
  const toggleBtn = $("mReasoningAdvancedToggle");
  const panel = $("mReasoningMappingPanel");
  const toggleLabel = $("mReasoningAdvancedLabel");
  if (preset === "custom") {
    appState.reasoningMappingExpanded = true;
  }
  if (toggleBtn) toggleBtn.classList.toggle("hidden", isNone);
  if (panel) panel.classList.toggle("hidden", isNone || !appState.reasoningMappingExpanded);
  if (toggleLabel) {
    toggleLabel.textContent = appState.reasoningMappingExpanded
      ? "收起自定义字段与档位映射 ▾"
      : "展开自定义字段与档位映射 ▸";
  }

  const fieldInput = $("mReasoningField");
  if (fieldInput && !fieldInput.value.trim()) {
    fieldInput.placeholder = spec.field ? `预设默认：${spec.field}` : "如 reasoning_effort 或 extra_body";
  }

  document.querySelectorAll("#mReasoningStdRows [data-std-lvl]").forEach((inp) => {
    const lvl = inp.getAttribute("data-std-lvl");
    const defVal = spec.values && Object.prototype.hasOwnProperty.call(spec.values, lvl)
      ? formatReasoningValueInput(spec.values[lvl])
      : "";
    inp.placeholder = defVal ? `默认：${defVal}` : "留空不发送";
  });

  const valuesMap = collectReasoningValuesFromForm();
  const customNames = Object.keys(valuesMap).filter(
    (k) => !STANDARD_REASONING_LEVELS.includes(k.toLowerCase()) && k.toLowerCase() !== "default"
  );

  const effortSel = $("mReasoningEffort");
  if (effortSel) {
    const cur = effortSel.value;
    const opts = [{ value: "", label: "跟随角色/全局默认" }]
      .concat(STANDARD_REASONING_LEVELS.map((l) => ({ value: l, label: `${getReasoningLabel(l)} (${l})` })))
      .concat(customNames.map((l) => ({ value: l, label: `${l}（自定义）` })));
    if (cur && !opts.some((o) => o.value === cur)) {
      opts.push({ value: cur, label: `${cur}（自定义）` });
    }
    effortSel.innerHTML = opts
      .map((o) => `<option value="${escapeHtml(o.value)}">${escapeHtml(o.label)}</option>`)
      .join("");
    effortSel.value = cur;
  }

  const previewSel = $("mReasoningPreviewLevel");
  if (previewSel) {
    const prevLvl = previewSel.value || "high";
    const lvlList = [...STANDARD_REASONING_LEVELS, ...customNames];
    previewSel.innerHTML = lvlList
      .map((l) => `<option value="${escapeHtml(l)}">${escapeHtml(l)}</option>`)
      .join("");
    previewSel.value = lvlList.includes(prevLvl) ? prevLvl : "high";
  }

  const previewEl = $("mReasoningPreview");
  const previewBar = $("mReasoningPreviewBar");
  if (previewBar) previewBar.classList.toggle("hidden", isNone);
  if (previewEl && !isNone) {
    const previewLvl = previewSel ? previewSel.value : "high";
    const payload = buildReasoningPreviewPayload(
      {
        preset,
        field: fieldInput ? fieldInput.value.trim() : "",
        values: valuesMap,
      },
      previewLvl,
      provider,
      baseUrl,
      modelName
    );
    previewEl.textContent = Object.keys(payload).length
      ? JSON.stringify(payload, null, 2)
      : "{}（该档位不发送思考参数）";
  }
}

function resetModelForm() {
  $("modelForm").reset();
  $("editingModelName").value = "";
  $("mName").disabled = false;
  $("mCurrency").value = "USD";
  $("modelFormTitle").textContent = "新增模型";
  $("cancelEditModelBtn").classList.add("hidden");
  $("clearKeyWrap").classList.add("hidden");
  $("mClearApiKey").checked = false;
  if ($("mReasoningPreset")) $("mReasoningPreset").value = "auto";
  if ($("mReasoningEffort")) $("mReasoningEffort").value = "";
  if ($("mReasoningField")) $("mReasoningField").value = "";
  if ($("mReasoningCustomRows")) $("mReasoningCustomRows").innerHTML = "";
  appState.reasoningMappingExpanded = false;
  renderReasoningStdRows({});
  setCredMode("local");
  syncProviderUI();
}

function fillModelForm(name) {
  const model = (appState.config?.models || []).find((m) => m.name === name);
  if (!model) return;
  $("editingModelName").value = model.name;
  $("mName").value = model.name;
  $("mName").disabled = true;
  $("mProvider").value = model.provider || "openai";
  $("mBaseUrl").value = model.base_url || "";
  $("mModelName").value = model.model_name || "";
  $("mApiVersion").value = model.api_version || "";
  $("mDescription").value = model.description || "";
  $("mMaxTokens").value = model.max_tokens ?? "";
  $("mContextWindow").value = model.context_window ?? "";
  $("mTimeout").value = model.request_timeout ?? "";
  $("mCurrency").value = model.currency || "USD";
  $("mInputPrice").value = model.input_price_per_1m ?? "";
  $("mOutputPrice").value = model.output_price_per_1m ?? "";
  $("mCachedPrice").value = model.cached_price_per_1m ?? "";
  $("mApiKey").value = "";
  $("mClearApiKey").checked = false;

  const rValues = model.reasoning_values && typeof model.reasoning_values === "object"
    ? model.reasoning_values
    : {};
  if ($("mReasoningPreset")) $("mReasoningPreset").value = model.reasoning_preset || "auto";
  if ($("mReasoningField")) $("mReasoningField").value = model.reasoning_field || "";
  renderReasoningStdRows(rValues);
  const customWrap = $("mReasoningCustomRows");
  if (customWrap) {
    customWrap.innerHTML = "";
    for (const [k, v] of Object.entries(rValues)) {
      if (!STANDARD_REASONING_LEVELS.includes(k.toLowerCase()) && k.toLowerCase() !== "default") {
        addCustomReasoningRow(k, formatReasoningValueInput(v));
      }
    }
  }
  const hasCustomConfig = Boolean(model.reasoning_field) || Object.keys(rValues).length > 0 || model.reasoning_preset === "custom";
  appState.reasoningMappingExpanded = hasCustomConfig;

  const isEnv = model.secret?.source === "env";
  setCredMode(isEnv ? "env" : "local");
  $("mApiKeyRef").value = isEnv ? model.secret.ref : "";
  $("clearKeyWrap").classList.toggle("hidden", !model.secret?.configured);
  $("modelFormTitle").textContent = `编辑模型：${model.name}`;
  $("cancelEditModelBtn").classList.remove("hidden");
  syncProviderUI();
  if ($("mReasoningEffort")) $("mReasoningEffort").value = model.reasoning_effort || "";
  $("modelForm").scrollIntoView({ behavior: "smooth", block: "nearest" });
}

function optionalNumber(id, parseFn = Number) {
  const raw = $(id).value.trim();
  if (!raw) return null;
  const val = parseFn(raw);
  return Number.isFinite(val) ? val : null;
}

async function handleModelSubmit(ev) {
  ev.preventDefault();
  const editing = $("editingModelName").value.trim();
  const payload = {
    provider: $("mProvider").value,
    base_url: $("mBaseUrl").value.trim(),
    model_name: $("mModelName").value.trim(),
    description: $("mDescription").value.trim() || null,
    api_version: $("mProvider").value === "azure" ? ($("mApiVersion").value.trim() || null) : null,
    max_tokens: optionalNumber("mMaxTokens", (v) => parseInt(v, 10)),
    context_window: optionalNumber("mContextWindow", (v) => parseInt(v, 10)),
    request_timeout: optionalNumber("mTimeout", parseFloat),
    currency: $("mCurrency").value.trim() || "USD",
    input_price_per_1m: optionalNumber("mInputPrice", parseFloat),
    output_price_per_1m: optionalNumber("mOutputPrice", parseFloat),
    cached_price_per_1m: optionalNumber("mCachedPrice", parseFloat),
    reasoning_preset: $("mReasoningPreset")?.value || "auto",
    reasoning_effort: $("mReasoningEffort")?.value || null,
    reasoning_field: $("mReasoningField")?.value.trim() || null,
    reasoning_values: collectReasoningValuesFromForm(),
  };

  if (editing && $("mClearApiKey").checked) {
    payload.clear_api_key = true;
  } else if (appState.credMode === "local") {
    const rawKey = $("mApiKey").value.trim();
    if (rawKey) payload.api_key = rawKey;
  } else {
    const rawRef = $("mApiKeyRef").value.trim();
    if (rawRef || editing) payload.api_key_ref = rawRef;
  }

  try {
    const res = editing
      ? await apiFetch(`/api/models/${encodeURIComponent(editing)}`, { method: "PUT", body: payload })
      : await apiFetch("/api/models", { method: "POST", body: { name: $("mName").value.trim(), ...payload } });
    appState.config = res.config;
    renderConfig();
    resetModelForm();
    await refreshState();
    showToast(editing ? `已更新模型 ${editing}` : "已新增模型", "success");
  } catch (err) {
    showToast(err.message, "error");
  }
}

async function testModel(name) {
  appState.modelTests[name] = { loading: true };
  renderConfig();
  try {
    const res = await apiFetch(`/api/models/${encodeURIComponent(name)}/test`, { method: "POST" });
    appState.modelTests[name] = res;
    renderConfig();
  } catch (err) {
    appState.modelTests[name] = { ok: false, error: err.message };
    renderConfig();
  }
}

async function deleteModel(name) {
  if (!window.confirm(`确定删除模型「${name}」吗？引用该模型的角色将被解绑。`)) return;
  try {
    const res = await apiFetch(`/api/models/${encodeURIComponent(name)}`, { method: "DELETE" });
    appState.config = res.config;
    delete appState.modelTests[name];
    renderConfig();
    await refreshState();
    showToast(`已删除模型 ${name}`, "success");
  } catch (err) {
    showToast(err.message, "error");
  }
}

async function handleRolesSubmit(ev) {
  ev.preventDefault();
  const roles = {};
  const role_reasoning_efforts = {};
  document.querySelectorAll("[data-role-select]").forEach((sel) => {
    const role = sel.getAttribute("data-role-select");
    roles[role] = sel.value || "";
  });
  document.querySelectorAll("[data-role-think-select]").forEach((sel) => {
    const role = sel.getAttribute("data-role-think-select");
    role_reasoning_efforts[role] = sel.value || "default";
  });
  try {
    const res = await apiFetch("/api/roles", {
      method: "PUT",
      body: { roles, role_reasoning_efforts },
    });
    appState.config = res.config;
    renderConfig();
    await refreshState();
    showToast("角色映射已保存", "success");
  } catch (err) {
    showToast(err.message, "error");
  }
}

async function handleSettingsSubmit(ev) {
  ev.preventDefault();
  const payload = {
    default_work_mode: $("sDefaultMode").value,
    single_model_mode: $("sSingleModel").checked,
    max_tokens: optionalNumber("sMaxTokens", (v) => parseInt(v, 10)) || 4096,
    temperature: optionalNumber("sTemperature", parseFloat) ?? 0,
    max_turns: optionalNumber("sMaxTurns", (v) => parseInt(v, 10)) ?? 0,
    request_timeout: optionalNumber("sTimeout", parseFloat),
    auto_compact: $("sAutoCompact").checked,
    verify_after_edit: $("sVerifyAfterEdit") ? $("sVerifyAfterEdit").checked : true,
    auto_approve: $("sAutoApprove").checked,
    default_reasoning_effort: $("sDefaultReasoning")?.value || "default",
  };
  try {
    const res = await apiFetch("/api/settings", { method: "PUT", body: payload });
    appState.config = res.config;
    renderConfig();
    applySessionState(res.state);
    showToast("全局设置已保存", "success");
  } catch (err) {
    showToast(err.message, "error");
  }
}

async function refreshState() {
  try {
    const state = await apiFetch("/api/state");
    applySessionState(state);
  } catch {
    // 错误已在 apiFetch 处理
  }
}

async function loadSessions() {
  try {
    const res = await apiFetch(`/api/sessions?all=${appState.showAllSessions ? "true" : "false"}&limit=30`);
    appState.sessions = res.sessions || [];
    appState.corrupted = res.corrupted || [];
    if (!appState.running && appState.activeDraftSession) {
      const draftId = appState.activeDraftSession.session_id;
      if (appState.sessions.some((s) => s.session_id === draftId) || appState.session?.session_id !== draftId) {
        appState.activeDraftSession = null;
      }
    }
    renderSessions();
  } catch (err) {
    showToast(err.message, "error");
  }
}

async function resumeSession(sessionId) {
  try {
    const res = await apiFetch(`/api/sessions/${encodeURIComponent(sessionId)}/resume`, {
      method: "POST",
      body: { include_all: appState.showAllSessions },
    });
    appState.activeDraftSession = null;
    appState.liveStreamChars = 0;
    clearMonitorState({ resetCollapse: true });
    appState.todoSnapshot = null;
    renderBoardArea();
    applySessionState(res.state, { renderMessages: true });
    closeDrawers();
    await loadSessions();
    showToast(res.message || "已恢复会话", "success");
  } catch (err) {
    showToast(err.message, "error");
  }
}

async function newSession() {
  try {
    const res = await apiFetch("/api/session/new", { method: "POST" });
    appState.activeDraftSession = null;
    appState.liveStreamChars = 0;
    clearMonitorState({ resetCollapse: true });
    appState.todoSnapshot = null;
    renderBoardArea();
    applySessionState(res.state, { renderMessages: true });
    closeDrawers();
    await loadSessions();
    showToast("已开启新会话", "success");
  } catch (err) {
    showToast(err.message, "error");
  }
}

async function openDiffModal() {
  $("undoLogs").classList.add("hidden");
  $("undoLogs").textContent = "";
  $("diffModal").classList.remove("hidden");
  try {
    const data = await apiFetch("/api/diff");
    $("checkpointBadge").textContent = String(data.checkpoint_count || 0);
    const hasChanges = Array.isArray(data.files) && data.files.length > 0;
    $("undoBtn").disabled = !data.checkpoint_count;
    $("undoForceBtn").disabled = !data.checkpoint_count;
    if (!hasChanges) {
      $("diffContent").innerHTML = `<div class="popover-item-desc">当前检查点数：${data.checkpoint_count || 0}，暂无可展示的文本 Diff。</div>`;
      return;
    }
    $("diffContent").innerHTML = data.files
      .map(
        (f) => `
        <div class="diff-file-card">
          <div class="diff-file-head">
            <span>${escapeHtml(f.path)}</span>
            <span class="chip">${escapeHtml(f.status)}</span>
          </div>
          <div class="diff-box">${renderDiffLines(f.diff_lines)}</div>
        </div>
      `
      )
      .join("");
  } catch (err) {
    $("diffContent").innerHTML = `<div class="notice-error">${escapeHtml(err.message)}</div>`;
  }
}

async function runUndo(force = false) {
  try {
    const res = await apiFetch("/api/undo", { method: "POST", body: { steps: 1, force } });
    $("undoLogs").classList.remove("hidden");
    $("undoLogs").textContent = (res.logs || []).join("\n") || (res.ok ? "回滚完成。" : "回滚未执行。");
    $("checkpointBadge").textContent = String(res.checkpoint_count || 0);
    await refreshState();
    showToast(res.ok ? "回滚已完成" : "回滚未完全成功，请查看日志", res.ok ? "success" : "error");
  } catch (err) {
    showToast(err.message, "error");
  }
}

async function runCompact() {
  try {
    const res = await apiFetch("/api/compact", { method: "POST", body: { focus: "" } });
    applySessionState(res.state);
    showToast(res.message || "已完成压缩", res.ok ? "success" : "info");
  } catch (err) {
    showToast(err.message, "error");
  }
}

async function browseWorkspaceDirectory({ apply = true } = {}) {
  if (appState.running) {
    showToast("任务执行中，请先完成或停止当前任务再切换目录。", "error");
    return;
  }
  if (appState.browsingWorkspace) return;
  appState.browsingWorkspace = true;
  const pillBtn = $("workspacePillBtn");
  const modalBrowseBtn = $("modalBrowseWorkspaceBtn");
  if (pillBtn) {
    pillBtn.disabled = true;
    pillBtn.classList.add("is-browsing");
  }
  if (modalBrowseBtn) modalBrowseBtn.disabled = true;
  try {
    const res = await apiFetch("/api/workspace/browse", {
      method: "POST",
      body: { apply },
    });
    if (!res.supported) {
      showToast(res.error || "当前环境不支持打开系统文件夹选择器，请手动输入路径。", "info");
      $("workspaceInput").value = appState.session?.working_dir || "";
      $("workspaceModal").classList.remove("hidden");
      return;
    }
    if (res.cancelled || !res.path) return;
    if (apply && res.state) {
      appState.activeDraftSession = null;
      appState.liveStreamChars = 0;
      clearMonitorState({ resetCollapse: true });
      appState.todoSnapshot = null;
      renderBoardArea();
      applySessionState(res.state, { renderMessages: true });
      await loadSessions();
      showToast("已切换工作目录", "success");
    } else {
      $("workspaceInput").value = res.path;
    }
  } catch (err) {
    showToast(err.message, "error");
  } finally {
    appState.browsingWorkspace = false;
    if (pillBtn) {
      pillBtn.disabled = appState.running;
      pillBtn.classList.remove("is-browsing");
    }
    if (modalBrowseBtn) modalBrowseBtn.disabled = false;
  }
}

async function switchWorkspace(ev) {
  ev.preventDefault();
  const dir = $("workspaceInput").value.trim();
  if (!dir) return;
  try {
    const res = await apiFetch("/api/workspace", { method: "PUT", body: { working_dir: dir } });
    $("workspaceModal").classList.add("hidden");
    appState.activeDraftSession = null;
    appState.liveStreamChars = 0;
    clearMonitorState({ resetCollapse: true });
    appState.todoSnapshot = null;
    renderBoardArea();
    applySessionState(res.state, { renderMessages: true });
    await loadSessions();
    showToast("已切换工作目录", "success");
  } catch (err) {
    showToast(err.message, "error");
  }
}

function submitPrompt() {
  const input = $("promptInput");
  const text = input.value.trim();
  if (!text) return;
  if (appState.running) {
    showToast("当前已有任务正在执行，请先等待或停止。", "error");
    return;
  }
  const isPlan = appState.session?.permission_mode === "plan";
  const type = isPlan ? "plan_request" : "user_message";
  if (!sendWs({ type, content: text })) return;
  closePopovers();
  hideAtPopup();
  clearMonitorState({ resetCollapse: false });
  appState.liveStreamChars = 0;
  appState.activeToolsRunning = 0;
  appState.autoScrollSticky = true;
  renderBoardArea();
  renderUserMessage(isPlan ? `[规划] ${text}` : text);
  input.value = "";
  autoGrowPrompt();
  appState.activeDraftSession = {
    session_id: appState.session?.session_id || "draft",
    preview: (isPlan ? `[规划] ${text}` : text).slice(0, 60),
    mode: appState.session?.mode || "auto",
    working_dir: appState.session?.working_dir || "",
    updated_at: new Date().toISOString(),
    message_count: Math.max(1, (appState.session?.messages?.length || 0) + 1),
  };
  setRunning(true);
  renderSessions();
  ensureWorkingIndicator("正在连接模型并分析请求...");
}

function switchSettingsTab(tabName) {
  document.querySelectorAll(".settings-tab").forEach((t) => {
    t.classList.toggle("active", t.getAttribute("data-tab") === tabName);
  });
  ["models", "roles", "globals", "stats"].forEach((name) => {
    $(`tab-${name}`).classList.toggle("hidden", name !== tabName);
  });
  if (tabName === "stats") renderStats();
}

function openSettingsModal(tabName = "models") {
  closePopovers();
  closeDrawers();
  switchSettingsTab(tabName);
  $("settingsModal").classList.remove("hidden");
}

function hideAtPopup() {
  appState.atState.active = false;
  appState.atState.items = [];
  $("atPopup").classList.add("hidden");
  $("atPopup").innerHTML = "";
}

function renderAtPopup() {
  const popup = $("atPopup");
  if (!appState.atState.active || !appState.atState.items.length) {
    hideAtPopup();
    return;
  }
  popup.classList.remove("hidden");
  popup.innerHTML = appState.atState.items
    .map(
      (file, idx) =>
        `<div class="at-item ${idx === appState.atState.index ? "active" : ""}" data-at-idx="${idx}">${escapeHtml(file)}</div>`
    )
    .join("");
  popup.querySelectorAll("[data-at-idx]").forEach((el) => {
    el.addEventListener("mousedown", (e) => {
      e.preventDefault();
      acceptAtItem(Number(el.getAttribute("data-at-idx")));
    });
  });
}

function acceptAtItem(idx) {
  const file = appState.atState.items[idx];
  if (!file) return;
  const input = $("promptInput");
  const val = input.value;
  const before = val.slice(0, appState.atState.startPos);
  const after = val.slice(appState.atState.endPos);
  const insert = `@${file} `;
  input.value = `${before}${insert}${after}`;
  const cursor = before.length + insert.length;
  input.setSelectionRange(cursor, cursor);
  hideAtPopup();
  autoGrowPrompt();
  input.focus();
}

function handlePromptInputForAt() {
  const input = $("promptInput");
  const pos = input.selectionStart || 0;
  const textBefore = input.value.slice(0, pos);
  const match = textBefore.match(/(^|\s)@([^\s@]*)$/);
  if (!match) {
    hideAtPopup();
    return;
  }
  const prefix = match[2];
  appState.atState.startPos = pos - prefix.length - 1;
  appState.atState.endPos = pos;
  if (appState.atState.timer) window.clearTimeout(appState.atState.timer);
  appState.atState.timer = window.setTimeout(async () => {
    try {
      const res = await apiFetch(`/api/files?prefix=${encodeURIComponent(prefix)}&limit=20`);
      const files = res.files || [];
      if (!files.length) {
        hideAtPopup();
        return;
      }
      appState.atState.active = true;
      appState.atState.items = files;
      appState.atState.index = 0;
      renderAtPopup();
    } catch {
      hideAtPopup();
    }
  }, 150);
}

function bindEvents() {
  $("themeToggleBtn").addEventListener("click", () => {
    const cur = document.documentElement.getAttribute("data-theme") || "light";
    setTheme(cur === "dark" ? "light" : "dark");
  });

  $("toggleLeftSidebarBtn").addEventListener("click", toggleLeftSidebar);
  $("drawerBackdrop").addEventListener("click", closeDrawers);
  $("openSettingsBtn").addEventListener("click", () => openSettingsModal("models"));
  $("goConfigBtn").addEventListener("click", () => openSettingsModal("models"));
  $("openStatsBtn").addEventListener("click", () => openSettingsModal("stats"));

  document.querySelectorAll(".settings-tab").forEach((btn) => {
    btn.addEventListener("click", () => switchSettingsTab(btn.getAttribute("data-tab")));
  });

  $("sessionScopeGroup").querySelectorAll(".seg-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      const showAll = btn.getAttribute("data-scope") === "all";
      appState.showAllSessions = showAll;
      $("sessionScopeGroup").querySelectorAll(".seg-btn").forEach((b) => {
        const active = (b.getAttribute("data-scope") === "all") === showAll;
        b.classList.toggle("active", active);
        b.setAttribute("aria-selected", String(active));
      });
      loadSessions();
    });
  });

  $("credModeGroup").querySelectorAll(".seg-btn").forEach((btn) => {
    btn.addEventListener("click", () => setCredMode(btn.getAttribute("data-cred-mode")));
  });

  $("permMenuBtn").addEventListener("click", (ev) => {
    ev.stopPropagation();
    const menu = $("permMenu");
    const willOpen = menu.classList.contains("hidden");
    closePopovers();
    if (willOpen) {
      menu.classList.remove("hidden");
      $("permMenuBtn").setAttribute("aria-expanded", "true");
    }
  });

  $("thinkMenuBtn")?.addEventListener("click", (ev) => {
    ev.stopPropagation();
    const menu = $("thinkMenu");
    if (!menu) return;
    const willOpen = menu.classList.contains("hidden");
    closePopovers();
    if (willOpen) {
      renderThinkPillAndMenu();
      menu.classList.remove("hidden");
      $("thinkMenuBtn").setAttribute("aria-expanded", "true");
    }
  });

  $("collabMenuBtn").addEventListener("click", (ev) => {
    ev.stopPropagation();
    const menu = $("collabMenu");
    const willOpen = menu.classList.contains("hidden");
    closePopovers();
    if (willOpen) {
      menu.classList.remove("hidden");
      $("collabMenuBtn").setAttribute("aria-expanded", "true");
    }
  });

  document.addEventListener("click", (ev) => {
    if (!ev.target.closest(".pill-wrap")) {
      closePopovers();
    }
  });

  $("timeline").addEventListener("scroll", () => {
    appState.rafState.scrollCheckDirty = true;
    scheduleRafFlush();
  }, { passive: true });
  $("scrollBottomBtn").addEventListener("click", () => scrollTimelineToBottom(true));

  window.addEventListener("resize", applyLayout);
  document.addEventListener("keydown", (ev) => {
    if ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === "b" && !ev.shiftKey) {
      ev.preventDefault();
      toggleLeftSidebar();
      return;
    }
    if ((ev.ctrlKey || ev.metaKey) && ev.key === ",") {
      ev.preventDefault();
      openSettingsModal("models");
      return;
    }
    if (ev.key === "Escape") {
      closePopovers();
      let closedModal = false;
      document.querySelectorAll(".modal-backdrop:not(.hidden)").forEach((m) => {
        m.classList.add("hidden");
        closedModal = true;
      });
      if (!closedModal && isDrawerViewport()) closeDrawers();
    }
  });

  document.querySelectorAll(".modal-backdrop").forEach((backdrop) => {
    backdrop.addEventListener("click", (ev) => {
      if (ev.target === backdrop) backdrop.classList.add("hidden");
    });
  });

  $("newSessionBtn").addEventListener("click", newSession);
  $("openDiffBtn").addEventListener("click", openDiffModal);
  $("undoBtn").addEventListener("click", () => runUndo(false));
  $("undoForceBtn").addEventListener("click", () => runUndo(true));
  $("compactBtn").addEventListener("click", runCompact);

  $("workspacePillBtn").addEventListener("click", () => browseWorkspaceDirectory({ apply: true }));
  $("modalBrowseWorkspaceBtn").addEventListener("click", () => browseWorkspaceDirectory({ apply: false }));
  $("openWorkspaceBtn").addEventListener("click", () => {
    $("workspaceInput").value = appState.session?.working_dir || "";
    $("workspaceModal").classList.remove("hidden");
  });
  $("workspaceForm").addEventListener("submit", switchWorkspace);

  document.querySelectorAll("[data-close-modal]").forEach((btn) => {
    btn.addEventListener("click", () => $(btn.getAttribute("data-close-modal")).classList.add("hidden"));
  });

  $("sendBtn").addEventListener("click", submitPrompt);
  $("stopBtn").addEventListener("click", () => sendWs({ type: "cancel" }));

  const input = $("promptInput");
  input.addEventListener("input", () => {
    autoGrowPrompt();
    handlePromptInputForAt();
  });
  input.addEventListener("keydown", (ev) => {
    if (appState.atState.active) {
      if (ev.key === "ArrowDown") {
        ev.preventDefault();
        appState.atState.index = (appState.atState.index + 1) % appState.atState.items.length;
        renderAtPopup();
        return;
      }
      if (ev.key === "ArrowUp") {
        ev.preventDefault();
        appState.atState.index = (appState.atState.index - 1 + appState.atState.items.length) % appState.atState.items.length;
        renderAtPopup();
        return;
      }
      if (ev.key === "Tab" || (ev.key === "Enter" && !ev.shiftKey)) {
        ev.preventDefault();
        acceptAtItem(appState.atState.index);
        return;
      }
      if (ev.key === "Escape") {
        ev.preventDefault();
        hideAtPopup();
        return;
      }
    }
    if (ev.key === "Enter" && !ev.shiftKey && !ev.isComposing) {
      ev.preventDefault();
      submitPrompt();
    }
  });

  $("timeline").addEventListener("click", async (ev) => {
    const btn = ev.target.closest("[data-copy-code]");
    if (!btn) return;
    const code = btn.closest(".code-block")?.querySelector("pre code")?.textContent || "";
    try {
      await navigator.clipboard.writeText(code);
      btn.textContent = "已复制";
      window.setTimeout(() => { btn.textContent = "复制"; }, 1200);
    } catch {
      showToast("复制失败，请手动选中复制。", "error");
    }
  });

  $("mProvider").addEventListener("change", syncProviderUI);
  $("mBaseUrl").addEventListener("input", syncReasoningFormUI);
  $("mModelName").addEventListener("input", syncReasoningFormUI);
  $("mReasoningPreset")?.addEventListener("change", syncReasoningFormUI);
  $("mReasoningField")?.addEventListener("input", syncReasoningFormUI);
  $("mReasoningPreviewLevel")?.addEventListener("change", syncReasoningFormUI);
  $("mReasoningAdvancedToggle")?.addEventListener("click", () => {
    appState.reasoningMappingExpanded = !appState.reasoningMappingExpanded;
    syncReasoningFormUI();
  });
  $("addCustomReasoningRowBtn")?.addEventListener("click", () => {
    addCustomReasoningRow("", "");
    syncReasoningFormUI();
  });
  renderReasoningStdRows({});
  $("modelForm").addEventListener("submit", handleModelSubmit);
  $("cancelEditModelBtn").addEventListener("click", resetModelForm);
  $("rolesForm").addEventListener("submit", handleRolesSubmit);
  $("settingsForm").addEventListener("submit", handleSettingsSubmit);
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) {
      updateMonitorElapsedDom();
      if (appState.currentAssistant?.contentPending) {
        appState.rafState.contentDirty = true;
        scheduleRafFlush();
      }
    }
  });
}

async function bootstrap() {
  initTheme();
  initLayout();
  if (location.search.includes("token=")) {
    history.replaceState(null, "", location.pathname + location.hash);
  }
  bindEvents();
  autoGrowPrompt();
  try {
    const [config, state] = await Promise.all([apiFetch("/api/config"), apiFetch("/api/state")]);
    appState.config = config;
    renderConfig();
    applySessionState(state, { renderMessages: true });
    await loadSessions();
    connectWebSocket();
  } catch (err) {
    showToast(err.message, "error");
    setConnStatus("offline", "未就绪");
  }
}

bootstrap();
