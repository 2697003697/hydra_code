import {
  escapeHtml,
  filterLogEntries,
  formatCost,
  formatLogsAsText,
  formatNumber,
  renderDiffLines,
  renderLogEntry,
  renderMarkdownBlock,
  renderModelTestResult,
  renderSessionItem,
  splitMarkdownBlocks,
} from "./render.js";
import {
  matchAtMention,
  modelCredentialFields,
  needsFallbackFinalResponse,
  pairStoredToolResults,
  parseStoredUserMessage,
  resolveStoredToolCall,
} from "./projection.js";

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
    desc: "自动放行常规编辑、常用测试/构建命令与联网，未知命令、高危操作与敏感文件仍确认",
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
const SESSION_TOKEN_STORAGE_KEY = "hydra-web-session-token";
const DEFAULT_LEFT_W = 260;
const MIN_LEFT_W = 200;
const MAX_LEFT_W = 420;
const DEFAULT_RIGHT_W = 360;
const MIN_RIGHT_W = 260;
const MAX_RIGHT_W = 560;
const MIN_MAIN_W = 400;
const DRAWER_BREAKPOINT = 820;
const RIGHT_DRAWER_BREAKPOINT = 1024;
const MAX_LOG_ENTRIES = 500;

const appState = {
  config: null,
  session: null,
  sessions: [],
  sessionsRequestSeq: 0,
  pendingSessionChanges: new Set(),
  corrupted: [],
  showAllSessions: false,
  credMode: "local",
  sessionToken: "",
  ws: null,
  wsConnectSeq: 0,
  wsRetries: 0,
  wsStopped: false,
  wsStateVersion: 0,
  forceNextThinkMenuRefresh: false,
  reconnectTimer: null,
  authFailed: false,
  running: false,
  ownsActiveTurn: false,
  turnCancelled: false,
  turnEmittedError: false,
  awaitingTurnStart: false,
  pendingSubmit: null,
  stopping: false,
  pendingTurnFooter: null,
  turnStreamedTexts: [],
  renderedSessionKey: "",
  undoInFlight: false,
  compacting: false,
  modalStack: [],
  wasDrawerViewport: false,
  wasRightDrawerViewport: false,
  currentAssistant: null,
  turnHadStreamContent: false,
  autoScrollSticky: true,
  lastScrollTop: 0,
  activeToolsRunning: 0,
  runningToolPills: [],
  liveStreamChars: 0,
  browsingWorkspace: false,
  activeDraftSession: null,
  logs: [],
  logFilter: { level: "all", category: "all", query: "" },
  logAutoScroll: true,
  logUnreadErrors: 0,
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
    logsDirty: false,
    usageDirty: false,
    scrollDirty: false,
    scrollCheckDirty: false,
  },
  monitorSnapshot: null,
  monitorCollapsed: false,
  monitorUserExpanded: false,
  monitorLogsOpen: false,
  monitorActive: false,
  monitorStartEpochMs: 0,
  monitorFrozenElapsed: 0,
  monitorTimerId: null,
  todoSnapshot: null,
  todoCollapsed: false,
  modelTests: Object.create(null),
  thinkRolesExpanded: false,
  thinkRoleCustomEditing: {},
  reasoningMappingExpanded: false,
  layout: {
    leftWidth: DEFAULT_LEFT_W,
    leftCollapsed: false,
    rightWidth: DEFAULT_RIGHT_W,
    rightOpen: window.innerWidth >= 1280,
  },
  atState: {
    active: false,
    items: [],
    index: 0,
    startPos: -1,
    endPos: -1,
    timer: null,
    seq: 0,
    abortController: null,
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

function isRightDrawerViewport() {
  return window.innerWidth <= RIGHT_DRAWER_BREAKPOINT;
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
    if (Number.isFinite(parsed.rightWidth)) appState.layout.rightWidth = parsed.rightWidth;
    if (typeof parsed.rightOpen === "boolean") appState.layout.rightOpen = parsed.rightOpen;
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
  const nowDrawer = isDrawerViewport();
  const nowRightDrawer = isRightDrawerViewport();
  if (nowDrawer && !appState.wasDrawerViewport) {
    l.leftCollapsed = true;
  }
  if (nowRightDrawer && !appState.wasRightDrawerViewport) {
    l.rightOpen = false;
  }
  appState.wasDrawerViewport = nowDrawer;
  appState.wasRightDrawerViewport = nowRightDrawer;
  const leftUsed = (!nowDrawer && !l.leftCollapsed) ? l.leftWidth : 0;
  const rightUsed = (!nowRightDrawer && l.rightOpen) ? l.rightWidth : 0;
  const maxLeftAllowed = nowDrawer ? MAX_LEFT_W : Math.min(MAX_LEFT_W, Math.max(MIN_LEFT_W, window.innerWidth - MIN_MAIN_W - rightUsed));
  const maxRightAllowed = nowRightDrawer ? MAX_RIGHT_W : Math.min(MAX_RIGHT_W, Math.max(MIN_RIGHT_W, window.innerWidth - MIN_MAIN_W - leftUsed));
  l.leftWidth = clamp(Math.round(l.leftWidth), MIN_LEFT_W, maxLeftAllowed);
  l.rightWidth = clamp(Math.round(l.rightWidth), MIN_RIGHT_W, maxRightAllowed);
  const root = $("workbench");
  root.style.setProperty("--left-w", `${l.leftWidth}px`);
  root.style.setProperty("--right-w", `${l.rightWidth}px`);
  root.classList.toggle("left-collapsed", l.leftCollapsed);
  root.classList.toggle("right-collapsed", !l.rightOpen);
  $("toggleLeftSidebarBtn").setAttribute("aria-expanded", String(!l.leftCollapsed));
  const logBtn = $("toggleLogPanelBtn");
  if (logBtn) {
    logBtn.setAttribute("aria-expanded", String(l.rightOpen));
    logBtn.classList.toggle("active", l.rightOpen);
  }
  const hasDrawerOpen = (nowDrawer && !l.leftCollapsed) || (nowRightDrawer && l.rightOpen);
  $("drawerBackdrop").classList.toggle("hidden", !hasDrawerOpen);
}

function toggleLeftSidebar() {
  appState.layout.leftCollapsed = !appState.layout.leftCollapsed;
  applyLayout();
  saveLayout();
}

function toggleLogPanel(forceOpen = undefined) {
  const next = typeof forceOpen === "boolean" ? forceOpen : !appState.layout.rightOpen;
  appState.layout.rightOpen = next;
  if (next) {
    appState.logUnreadErrors = 0;
    updateLogBadges();
  }
  applyLayout();
  saveLayout();
  if (next) {
    renderLogPanel({ forceScroll: appState.logAutoScroll });
  }
}

function closeDrawers() {
  let changed = false;
  if (isDrawerViewport() && !appState.layout.leftCollapsed) {
    appState.layout.leftCollapsed = true;
    changed = true;
  }
  if (isRightDrawerViewport() && appState.layout.rightOpen) {
    appState.layout.rightOpen = false;
    changed = true;
  }
  if (!changed) return;
  applyLayout();
  saveLayout();
}

function initLayout() {
  loadLayout();
  appState.wasDrawerViewport = isDrawerViewport();
  appState.wasRightDrawerViewport = isRightDrawerViewport();
  if (appState.wasDrawerViewport) {
    appState.layout.leftCollapsed = true;
  }
  if (appState.wasRightDrawerViewport) {
    appState.layout.rightOpen = false;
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

  const rightHandle = $("rightResizer");
  if (rightHandle) {
    let rDragging = false;
    let rStartX = 0;
    let rStartWidth = 0;

    rightHandle.addEventListener("pointerdown", (ev) => {
      if (isRightDrawerViewport() || ev.button !== 0) return;
      rDragging = true;
      rStartX = ev.clientX;
      rStartWidth = appState.layout.rightWidth;
      rightHandle.setPointerCapture(ev.pointerId);
      rightHandle.classList.add("active");
      root.classList.add("is-resizing");
    });

    rightHandle.addEventListener("pointermove", (ev) => {
      if (!rDragging) return;
      appState.layout.rightWidth = rStartWidth - (ev.clientX - rStartX);
      applyLayout();
    });

    const rEndDrag = (ev) => {
      if (!rDragging) return;
      rDragging = false;
      if (ev && rightHandle.hasPointerCapture(ev.pointerId)) {
        rightHandle.releasePointerCapture(ev.pointerId);
      }
      rightHandle.classList.remove("active");
      root.classList.remove("is-resizing");
      saveLayout();
    };

    rightHandle.addEventListener("pointerup", rEndDrag);
    rightHandle.addEventListener("pointercancel", rEndDrag);

    rightHandle.addEventListener("dblclick", () => {
      appState.layout.rightWidth = DEFAULT_RIGHT_W;
      applyLayout();
      saveLayout();
    });

    rightHandle.addEventListener("keydown", (ev) => {
      if (ev.key !== "ArrowLeft" && ev.key !== "ArrowRight") return;
      ev.preventDefault();
      appState.layout.rightWidth += ev.key === "ArrowLeft" ? 16 : -16;
      applyLayout();
      saveLayout();
    });
  }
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

function getSessionToken() {
  if (appState.sessionToken) return appState.sessionToken;
  try {
    const saved = sessionStorage.getItem(SESSION_TOKEN_STORAGE_KEY) || "";
    if (saved) appState.sessionToken = saved;
    return saved;
  } catch {
    return "";
  }
}

function setSessionToken(token) {
  const clean = String(token || "").trim();
  appState.sessionToken = clean;
  try {
    if (clean) sessionStorage.setItem(SESSION_TOKEN_STORAGE_KEY, clean);
    else sessionStorage.removeItem(SESSION_TOKEN_STORAGE_KEY);
  } catch {
    // 忽略受限环境下的 sessionStorage 写入失败
  }
}

function clearSessionToken() {
  setSessionToken("");
}

function extractBootstrapTokenFromUrl() {
  let token = "";
  const rawHash = location.hash.startsWith("#") ? location.hash.slice(1) : location.hash;
  if (rawHash) {
    const hashParams = new URLSearchParams(rawHash);
    token = (hashParams.get("token") || "").trim();
  }
  if (!token && location.search) {
    const searchParams = new URLSearchParams(location.search);
    token = (searchParams.get("token") || "").trim();
  }
  if (token || location.hash.includes("token=") || location.search.includes("token=")) {
    history.replaceState(null, "", location.pathname);
  }
  return token;
}

async function apiFetch(path, options = {}) {
  const { timeoutMs = 15000, signal: externalSignal, skipAuth = false, ...restOptions } = options;
  const headers = { ...(restOptions.headers || {}) };
  if (!skipAuth) {
    const token = getSessionToken();
    if (token && !headers.Authorization) {
      headers.Authorization = `Bearer ${token}`;
    }
  }
  const init = {
    credentials: "omit",
    ...restOptions,
    headers,
  };
  if (init.body && typeof init.body !== "string") {
    headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(init.body);
  }
  const hasTimeout = Number.isFinite(timeoutMs) && timeoutMs > 0;
  let controller = null;
  let timer = null;
  let timedOut = false;
  let abortListener = null;
  if (hasTimeout || externalSignal) {
    controller = new AbortController();
    init.signal = controller.signal;
    if (externalSignal) {
      if (externalSignal.aborted) {
        controller.abort(externalSignal.reason);
      } else {
        abortListener = () => controller.abort(externalSignal.reason);
        externalSignal.addEventListener("abort", abortListener, { once: true });
      }
    }
    if (hasTimeout) {
      timer = window.setTimeout(() => {
        timedOut = true;
        controller.abort();
      }, timeoutMs);
    }
  }
  let resp;
  let data;
  try {
    resp = await fetch(path, init);
    if (resp.status === 401) {
      clearSessionToken();
      appState.authFailed = true;
      appState.wsStopped = true;
      $("authErrorBanner").classList.remove("hidden");
      throw new Error("会话鉴权已失效，请重新使用启动链接访问。");
    }
    const contentType = resp.headers.get("content-type") || "";
    data = contentType.includes("application/json") ? await resp.json() : await resp.text();
  } catch (err) {
    if (timedOut) {
      throw new Error(`请求超时（${Math.round(timeoutMs / 1000)}s）：${path}`);
    }
    throw err;
  } finally {
    if (timer) window.clearTimeout(timer);
    if (externalSignal && abortListener) {
      externalSignal.removeEventListener("abort", abortListener);
    }
  }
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
  const stopBtn = $("stopBtn");
  stopBtn.classList.toggle("hidden", !appState.running);
  if (!appState.running) {
    appState.stopping = false;
    stopBtn.disabled = false;
    const label = stopBtn.querySelector("span");
    if (label) label.textContent = "停止";
  }
  const pillBtn = $("workspacePillBtn");
  if (pillBtn) pillBtn.disabled = appState.running || appState.browsingWorkspace;
  const compactBtn = $("compactBtn");
  if (compactBtn) compactBtn.disabled = appState.running || appState.compacting;
  const statsBtn = $("openStatsBtn");
  if (statsBtn) statsBtn.classList.toggle("is-live", appState.running);
  $("logLiveDot")?.classList.toggle("is-live", appState.running);
  $("logPanelLiveDot")?.classList.toggle("is-live", appState.running);
  $("composerHint").textContent = appState.running
    ? (appState.ownsActiveTurn
        ? "任务执行中，如需审批或澄清请直接在上方卡片操作"
        : "另一标签页正在执行任务，可点击停止中止或等待完成")
    : "Enter 发送 · Shift+Enter 换行 · @ 引用文件 · Ctrl+B 收起侧栏 · Ctrl+, 设置 · Alt+L 日志";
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

function recordStreamedText(text) {
  const clean = String(text || "").trim();
  if (!clean) return;
  const list = appState.turnStreamedTexts;
  if (list[list.length - 1] !== clean) {
    list.push(clean);
  }
}

function flushAssistantCard(forceContent = false) {
  const card = appState.currentAssistant;
  if (!card) return;
  flushThinkingBuffer(card);
  if (forceContent) {
    finishActiveThinkingBlock(card);
    flushContentBuffer(card, true);
    if (card.contentDisplayed) {
      recordStreamedText(card.contentDisplayed);
    }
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
  if (rf.logsDirty) {
    rf.logsDirty = false;
    renderLogPanel();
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
  } else {
    card.thinkingSummary.textContent = "思考过程（已结束）";
  }
  card.thinkingBox.open = false;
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

function formatToolPillLabel(icon, role, toolName, target, summary) {
  const prefix = role ? `[${role}] ` : "";
  const shortTarget = target ? ` ${target.slice(0, 48)}` : "";
  const shortSummary = summary ? ` · ${summary.slice(0, 60)}` : "";
  return `${icon}${prefix}${toolName}${shortTarget}${shortSummary}`;
}

function addToolPill(card, role, toolName, target, state = "running", { callId = "", summary = "" } = {}) {
  const wrap = ensureToolPillsBlock(card);
  const pill = document.createElement("span");
  pill.className = `tool-pill ${state}`;
  const cleanTarget = String(target || "");
  const cleanSummary = String(summary || "");
  const prefix = role ? `[${role}] ` : "";
  const titleParts = [`${prefix}${toolName}`];
  if (cleanTarget) titleParts.push(cleanTarget);
  if (cleanSummary) titleParts.push(cleanSummary);
  pill.title = titleParts.join(" — ");

  if (state === "running") {
    const label = formatToolPillLabel("", role, toolName, cleanTarget, "");
    pill.innerHTML = `<span class="particle-dot-mini" aria-hidden="true"></span><span>${escapeHtml(label)}</span>`;
  } else {
    const icon = state === "ok" ? "✓ " : state === "fail" ? "✗ " : "• ";
    pill.textContent = formatToolPillLabel(icon, role, toolName, cleanTarget, state === "fail" ? cleanSummary : "");
  }
  wrap.appendChild(pill);
  card.pillsByTool.push({ callId, toolName, role, target: cleanTarget, pill });
  if (state === "running") {
    appState.runningToolPills.push({ callId, toolName, role, target: cleanTarget, pill });
  }
  scheduleScrollBottom();
}

function markToolResult(role, toolName, success, summary, callId = "") {
  let matchedIdx = -1;
  if (callId) {
    matchedIdx = appState.runningToolPills.findIndex(
      (entry) => entry.callId === callId && entry.pill.isConnected && entry.pill.classList.contains("running")
    );
  }
  // 无 call_id 时按 FIFO 配对，避免并发同名工具用 LIFO 错位
  if (matchedIdx === -1) {
    matchedIdx = appState.runningToolPills.findIndex(
      (entry) => entry.toolName === toolName && entry.role === role && entry.pill.isConnected && entry.pill.classList.contains("running")
    );
  }
  if (matchedIdx !== -1) {
    const [entry] = appState.runningToolPills.splice(matchedIdx, 1);
    entry.pill.classList.remove("running");
    entry.pill.classList.add(success ? "ok" : "fail");
    const keptTarget = entry.target || "";
    const icon = success ? "✓ " : "✗ ";
    const shownSummary = success ? "" : String(summary || "");
    entry.pill.textContent = formatToolPillLabel(icon, role, toolName, keptTarget, shownSummary);
    const prefix = role ? `[${role}] ` : "";
    const titleParts = [`${prefix}${toolName}`];
    if (keptTarget) titleParts.push(keptTarget);
    if (summary) titleParts.push(String(summary));
    entry.pill.title = titleParts.join(" — ");
    scheduleScrollBottom();
    return;
  }
  const card = ensureAssistantCard();
  addToolPill(card, role, toolName, "", success ? "ok" : "fail", { callId, summary });
}

function finalizeRunningToolPills(reason = "已中止") {
  const pills = new Set();
  for (const entry of appState.runningToolPills) {
    if (entry?.pill) pills.add(entry.pill);
  }
  document.querySelectorAll("#timeline .tool-pill.running").forEach((pill) => pills.add(pill));
  pills.forEach((pill) => {
    if (!pill.classList.contains("running")) return;
    const label = pill.textContent.trim();
    pill.classList.remove("running");
    pill.classList.add("fail");
    pill.textContent = `✗ ${label}${reason ? " · " + reason : ""}`;
  });
  appState.runningToolPills = [];
  appState.activeToolsRunning = 0;
}

function expirePendingInteractionCards(label = "已取消") {
  document.querySelectorAll('#timeline .interaction-card[data-pending="true"]').forEach((card) => {
    delete card.dataset.pending;
    card.querySelectorAll("input, textarea, select, button").forEach((el) => {
      el.disabled = true;
    });
    const actions = card.querySelector(".card-actions");
    if (actions) {
      actions.innerHTML = `<span class="interaction-resolved">${escapeHtml(label)}</span>`;
    }
  });
}

function markTodoInProgressFailed() {
  if (!Array.isArray(appState.todoSnapshot?.items)) return false;
  let todoChanged = false;
  const nextItems = appState.todoSnapshot.items.map((item) => {
    if (item.status === "in_progress") {
      todoChanged = true;
      return { ...item, status: "failed" };
    }
    return item;
  });
  if (todoChanged) {
    appState.todoSnapshot = { ...appState.todoSnapshot, items: nextItems };
  }
  return todoChanged;
}

function buildAttachmentsDetailsHtml(attachments) {
  if (!Array.isArray(attachments) || !attachments.length) return "";
  const itemsHtml = attachments
    .map((att) => {
      const icon = att.kind === "directory" ? "目录" : "文件";
      return `
        <details class="attached-file-item">
          <summary>[${icon}] ${escapeHtml(att.path || "未命名")}</summary>
          <pre class="attached-file-preview">${escapeHtml(att.content || "")}</pre>
        </details>
      `;
    })
    .join("");
  return `
    <details class="attached-files-box">
      <summary>已附加上下文（${attachments.length} 项）</summary>
      <div class="attached-file-list">${itemsHtml}</div>
    </details>
  `;
}

function renderUserMessage(content, { attachments = [] } = {}) {
  const card = document.createElement("article");
  card.className = "msg msg-user";
  card.innerHTML = `
    <div class="msg-role">用户</div>
    <div class="msg-user-text">${escapeHtml(content)}</div>
    ${buildAttachmentsDetailsHtml(attachments)}
  `;
  return appendTimelineNode(card);
}

function renderPlanExecMessage(parsed) {
  const card = document.createElement("article");
  card.className = "plan-exec-card";
  const planHtml = splitMarkdownBlocks(parsed.planText || "")
    .map((block) => renderMarkdownBlock(block))
    .join("");
  card.innerHTML = `
    <div class="plan-exec-head">已批准规划方案并开始执行</div>
    ${parsed.requirement ? `<div class="plan-exec-req">${escapeHtml(parsed.requirement)}</div>` : ""}
    ${planHtml ? `<details class="plan-exec-details"><summary>查看已批准方案</summary><div class="md-body">${planHtml}</div></details>` : ""}
    ${buildAttachmentsDetailsHtml(parsed.attachments)}
  `;
  return appendTimelineNode(card);
}

function computeSessionKey(state) {
  if (!state) return "";
  if (typeof state.session_key === "string" && state.session_key) {
    return state.session_key;
  }
  const msgs = Array.isArray(state.messages) ? state.messages : [];
  const last = msgs.length ? msgs[msgs.length - 1] : null;
  const lastLen = last ? String(last.content || "").length : 0;
  let totalLen = 0;
  for (const m of msgs) {
    if (m && typeof m === "object") totalLen += String(m.content || "").length;
  }
  return `${state.session_id || ""}:${msgs.length}:${lastLen}:${totalLen}`;
}

function renderStoredMessages(messages) {
  clearWorkingIndicator();
  const timeline = $("timeline");
  timeline.innerHTML = "";
  appState.currentAssistant = null;
  appState.runningToolPills = [];
  appState.pendingTurnFooter = null;
  appState.turnStreamedTexts = [];

  if (!Array.isArray(messages) || !messages.length) {
    ensureEmptyStateIfNeeded();
    return;
  }

  const toolResultMap = pairStoredToolResults(messages);
  for (const msg of messages) {
    if (!msg || typeof msg !== "object") continue;
    if (msg.role === "user") {
      const parsed = parseStoredUserMessage(msg.content || "");
      if (parsed.kind === "plan_exec") {
        renderPlanExecMessage(parsed);
      } else {
        renderUserMessage(parsed.text, { attachments: parsed.attachments });
      }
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
          const resolved = resolveStoredToolCall(tc, toolResultMap);
          addToolPill(card, "", resolved.name, resolved.target, resolved.status, {
            callId: tc?.id || "",
            summary: resolved.summary,
          });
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
    appState.monitorUserExpanded = false;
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

function updateLogBadges() {
  const counts = { all: appState.logs.length, error: 0, warn: 0, info: 0, debug: 0 };
  for (const item of appState.logs) {
    const lvl = String(item?.level || "info").toLowerCase();
    if (lvl in counts) counts[lvl] += 1;
  }
  document.querySelectorAll("[data-level-count]").forEach((el) => {
    const key = el.getAttribute("data-level-count");
    if (key in counts) el.textContent = String(counts[key]);
  });
  const summaryEl = $("logSummaryCount");
  if (summaryEl) {
    summaryEl.textContent = `${counts.all} 条`;
  }
  const errorBadge = $("logErrorBadge");
  if (errorBadge) {
    const unread = appState.layout.rightOpen ? 0 : appState.logUnreadErrors;
    errorBadge.textContent = String(unread);
    errorBadge.classList.toggle("hidden", unread <= 0);
  }
}

function appendLogEntry(entry) {
  if (!entry || typeof entry !== "object") return;
  appState.logs.push(entry);
  if (appState.logs.length > MAX_LOG_ENTRIES) {
    appState.logs.splice(0, appState.logs.length - MAX_LOG_ENTRIES);
  }
  if (String(entry.level || "").toLowerCase() === "error" && !appState.layout.rightOpen) {
    appState.logUnreadErrors += 1;
  }
  updateLogBadges();
  if (appState.layout.rightOpen) {
    appState.rafState.logsDirty = true;
    scheduleRafFlush();
  }
}

function renderLogPanel({ forceScroll = false } = {}) {
  updateLogBadges();
  const listEl = $("logList");
  if (!listEl) return;
  const openIds = new Set();
  listEl.querySelectorAll(".log-detail[open]").forEach((det) => {
    const id = det.closest(".log-entry")?.getAttribute("data-log-id");
    if (id) openIds.add(id);
  });
  const filtered = filterLogEntries(appState.logs, appState.logFilter);
  if (!filtered.length) {
    listEl.innerHTML = `<div class="log-empty">${
      appState.logs.length ? "当前筛选条件下无匹配日志。" : "暂无运行日志。发起对话后将实时记录路由、模型调用、委派及报错详情。"
    }</div>`;
    $("logJumpBottomBtn")?.classList.add("hidden");
    return;
  }
  listEl.innerHTML = filtered.map(renderLogEntry).join("");
  if (openIds.size) {
    listEl.querySelectorAll(".log-entry").forEach((el) => {
      const id = el.getAttribute("data-log-id");
      if (id && openIds.has(id)) {
        const det = el.querySelector(".log-detail");
        if (det) det.open = true;
      }
    });
  }
  if (forceScroll || appState.logAutoScroll) {
    listEl.scrollTop = listEl.scrollHeight;
    $("logJumpBottomBtn")?.classList.add("hidden");
  }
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
          const fullText = st + detail;
          const cls = t.status === "failed" ? ' class="monitor-status-failed"' : "";
          return `<tr><td>${escapeHtml(t.desc)}</td><td><span class="chip chip-cyan">${escapeHtml(t.worker)}</span></td><td${cls} title="${escapeHtml(fullText)}">${escapeHtml(fullText)}</td></tr>`;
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
            <button type="button" class="monitor-log-link" data-open-log-panel="1" title="在实时日志看板查看完整记录">实时日志</button>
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

    const logLinkBtn = monitorCard.querySelector("[data-open-log-panel]");
    if (logLinkBtn) {
      logLinkBtn.addEventListener("click", (ev) => {
        ev.stopPropagation();
        toggleLogPanel(true);
      });
    }
    const toggleBtn = $("toggleMonitorBtn");
    if (toggleBtn) {
      toggleBtn.addEventListener("click", (ev) => {
        ev.stopPropagation();
        appState.monitorCollapsed = !appState.monitorCollapsed;
        appState.monitorUserExpanded = !appState.monitorCollapsed;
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
          appState.monitorUserExpanded = true;
          renderBoardArea();
        }
      : null;
  }

  if (!todo || !Array.isArray(todo.items) || !todo.items.length) {
    todoCard.classList.add("hidden");
    todoCard.classList.remove("is-collapsed");
    todoCard.innerHTML = "";
    todoCard.onclick = null;
  } else {
    todoCard.classList.remove("hidden");
    const collapsed = Boolean(appState.todoCollapsed);
    todoCard.classList.toggle("is-collapsed", collapsed);
    const chevronSvg = `<svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M6 9l6 6 6-6"/></svg>`;
    const toggleBtnHtml = `<button type="button" class="monitor-toggle-btn" id="toggleTodoBtn" title="${collapsed ? "展开任务清单" : "折叠任务清单"}" aria-label="${collapsed ? "展开任务清单" : "折叠任务清单"}" aria-expanded="${String(!collapsed)}">${chevronSvg}</button>`;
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
        <div class="monitor-head-left">
          <span class="monitor-title">${escapeHtml(todo.title || "任务清单")}</span>
        </div>
        <div class="monitor-head-right">
          <span class="chip chip-green">${todo.completed || 0}/${todo.total || 0}</span>
          ${toggleBtnHtml}
        </div>
      </div>
      ${collapsed ? "" : `<ul class="todo-items">${itemsHtml}</ul>`}
    `;
    const toggleTodoBtn = $("toggleTodoBtn");
    if (toggleTodoBtn) {
      toggleTodoBtn.addEventListener("click", (ev) => {
        ev.stopPropagation();
        appState.todoCollapsed = !appState.todoCollapsed;
        renderBoardArea();
      });
    }
    todoCard.onclick = collapsed
      ? () => {
          appState.todoCollapsed = false;
          renderBoardArea();
        }
      : null;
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
    model.startsWith("o1") || model.startsWith("o3") || model.startsWith("o4") || model.startsWith("gpt-5") || model.startsWith("gpt-6")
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
  appState.forceNextThinkMenuRefresh = true;
  sendWs({ type: "mode_switch", ...payload });
}

function renderThinkPillAndMenu({ forceMenu = false } = {}) {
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

  // 菜单展开且用户在输入或操作下拉框时，不因后台状态刷新重建节点
  const shouldForce = forceMenu || appState.forceNextThinkMenuRefresh;
  appState.forceNextThinkMenuRefresh = false;
  if (
    !shouldForce
    && !menu.classList.contains("hidden")
    && menu.contains(document.activeElement)
    && /^(INPUT|SELECT|TEXTAREA)$/.test(document.activeElement.tagName)
  ) {
    return;
  }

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
    if (ev.isComposing || ev.keyCode === 229) return;
    if (ev.key === "Enter") {
      ev.preventDefault();
      ev.stopPropagation();
      applyCustom();
    }
  });

  $("thinkRolesToggle")?.addEventListener("click", (ev) => {
    ev.stopPropagation();
    appState.thinkRolesExpanded = !appState.thinkRolesExpanded;
    renderThinkPillAndMenu({ forceMenu: true });
  });

  menu.querySelectorAll("[data-think-role-select]").forEach((sel) => {
    sel.addEventListener("click", (ev) => ev.stopPropagation());
    sel.addEventListener("change", (ev) => {
      ev.stopPropagation();
      const role = sel.getAttribute("data-think-role-select");
      if (sel.value === "__custom__") {
        appState.thinkRoleCustomEditing[role] = true;
        renderThinkPillAndMenu({ forceMenu: true });
        menu.querySelector(`[data-think-role-custom-input="${role}"]`)?.focus();
        return;
      }
      delete appState.thinkRoleCustomEditing[role];
      sendReasoningSwitch({
        role_reasoning_efforts: { [role]: sel.value === "" ? "default" : sel.value },
      });
    });
  });

  menu.querySelectorAll("[data-think-role-custom-input]").forEach((inp) => {
    inp.addEventListener("click", (ev) => ev.stopPropagation());
    inp.addEventListener("keydown", (ev) => {
      if (ev.isComposing || ev.keyCode === 229) return;
      if (ev.key === "Enter") {
        ev.preventDefault();
        ev.stopPropagation();
        const role = inp.getAttribute("data-think-role-custom-input");
        menu.querySelector(`[data-think-role-custom-apply="${role}"]`)?.click();
      }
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
      sendWs({ type: "mode_switch", mode, leader_role: curLeader });
    });
  });

  menu.querySelectorAll("[data-leader-chip]").forEach((el) => {
    el.addEventListener("click", (ev) => {
      ev.stopPropagation();
      const role = el.getAttribute("data-leader-chip");
      closePopovers();
      sendWs({ type: "mode_switch", mode: "leader", leader_role: role });
    });
  });
}

function renderApprovalCard(ev) {
  const isHigh = ev.risk_level === "high";
  const card = document.createElement("section");
  card.className = `interaction-card ${isHigh ? "high" : "standard"}`;
  card.dataset.pending = "true";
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
      delete card.dataset.pending;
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
  card.dataset.pending = "true";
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
    delete card.dataset.pending;
    card.querySelector(".card-actions").innerHTML = `<span class="interaction-resolved">已回复：${escapeHtml(answer || "采用默认方案")}</span>`;
    card.querySelector(".ask-input").disabled = true;
    card.querySelectorAll("[data-opt]").forEach((b) => { b.disabled = true; });
    if (appState.running) ensureWorkingIndicator("已提交回复，继续执行...");
  };
  card.querySelectorAll("[data-opt]").forEach((btn) => {
    btn.addEventListener("click", () => resolve(btn.getAttribute("data-opt")));
  });
  const askInput = card.querySelector(".ask-input");
  askInput.addEventListener("keydown", (ev) => {
    if (ev.isComposing || ev.keyCode === 229) return;
    if (ev.key === "Enter") {
      ev.preventDefault();
      resolve(askInput.value.trim());
    }
  });
  card.querySelector(".ask-submit").addEventListener("click", () => resolve(askInput.value.trim()));
  card.querySelector(".ask-default").addEventListener("click", () => resolve(""));
  appendTimelineNode(card);
}

function renderLoopCard(ev) {
  const card = document.createElement("section");
  card.className = "interaction-card standard";
  card.dataset.pending = "true";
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
      delete card.dataset.pending;
      const labels = { continue: "继续执行", guide: "已发送补充指示", finish: "要求总结收尾", abort: "已中止" };
      card.querySelector(".card-actions").innerHTML = `<span class="interaction-resolved">已选择：${labels[action] || action}</span>`;
      card.querySelector(".loop-input").disabled = true;
      if (appState.running) ensureWorkingIndicator("已提交响应，继续执行...");
    });
  });
  const loopInput = card.querySelector(".loop-input");
  loopInput.addEventListener("keydown", (ev) => {
    if (ev.isComposing || ev.keyCode === 229) return;
    if (ev.key === "Enter") {
      ev.preventDefault();
      card.querySelector('[data-action="guide"]')?.click();
    }
  });
  appendTimelineNode(card);
}

function renderPlanConfirmCard(ev) {
  const card = document.createElement("section");
  card.className = "interaction-card info";
  card.dataset.pending = "true";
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
      delete card.dataset.pending;
      const labels = { execute: "已批准执行方案", revise: "已提交修订意见", cancel: "已取消执行" };
      card.querySelector(".card-actions").innerHTML = `<span class="interaction-resolved">${labels[action] || action}</span>`;
      card.querySelector(".plan-input").disabled = true;
      if (appState.running) ensureWorkingIndicator("已提交响应，继续执行...");
    });
  });
  const planInput = card.querySelector(".plan-input");
  planInput.addEventListener("keydown", (ev) => {
    if (ev.isComposing || ev.keyCode === 229) return;
    if (ev.key === "Enter") {
      ev.preventDefault();
      card.querySelector('[data-action="revise"]')?.click();
    }
  });
  appendTimelineNode(card);
}

function renderFooterNode(ev) {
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
  return foot;
}

function handleWsEvent(ev) {
  if (!ev || typeof ev !== "object") return;
  switch (ev.type) {
    case "sessions_changed":
      if (!appState.pendingSessionChanges.has(ev.session_id)) loadSessions();
      break;
    case "log_entry":
      appendLogEntry(ev.entry);
      break;
    case "logs_cleared":
      appState.logs = [];
      appState.logUnreadErrors = 0;
      renderLogPanel();
      break;
    case "connected":
    case "state_update":
      if (ev.state) {
        appState.wsStateVersion += 1;
        let shouldRender = false;
        const nextKey = computeSessionKey(ev.state);
        const timelineEmpty = !$("timeline").children.length;
        if (ev.type === "connected" && !appState.running && !appState.awaitingTurnStart) {
          shouldRender = timelineEmpty || nextKey !== appState.renderedSessionKey;
        } else if (
          ev.type === "state_update"
          && ev.reason !== "mode_switch"
          && !appState.ownsActiveTurn
          && !appState.awaitingTurnStart
          && !ev.state.running
        ) {
          shouldRender = nextKey !== appState.renderedSessionKey;
        }
        const prevSession = appState.session;
        const sessionOrDirChanged = Boolean(
          prevSession
          && (
            (ev.state.session_id && ev.state.session_id !== prevSession.session_id)
            || (ev.state.working_dir && ev.state.working_dir !== prevSession.working_dir)
          )
        );
        if (shouldRender && sessionOrDirChanged) {
          resetSessionView();
        }
        applySessionState(ev.state, { renderMessages: shouldRender });
        if (ev.type === "connected" ? appState.wsStateVersion > 1 : shouldRender) {
          loadSessions();
        }
      }
      break;
    case "turn_start": {
      appState.ownsActiveTurn = true;
      appState.turnCancelled = false;
      appState.turnEmittedError = false;
      appState.awaitingTurnStart = false;
      appState.pendingSubmit = null;
      appState.stopping = false;
      appState.pendingTurnFooter = null;
      appState.turnStreamedTexts = [];
      setRunning(true);
      const stopBtn = $("stopBtn");
      stopBtn.disabled = false;
      const stopLabel = stopBtn.querySelector("span");
      if (stopLabel) stopLabel.textContent = "停止";
      appState.liveStreamChars = 0;
      appState.runningToolPills = [];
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
        updateWorkspaceBadges({ refreshMenus: false });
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
        updateWorkspaceBadges({ refreshMenus: false });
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
      appState.turnEmittedError = false;
      appState.pendingTurnFooter = null;
      appState.turnStreamedTexts = [];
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
        if (card.contentDisplayed) {
          recordStreamedText(card.contentDisplayed);
        }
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
      addToolPill(card, ev.role || "", ev.tool_name || "tool", ev.target || "", "running", {
        callId: ev.call_id || "",
      });
      appState.activeToolsRunning += 1;
      const toolLabel = appState.activeToolsRunning > 1
        ? `正在并行执行 ${appState.activeToolsRunning} 个工具...`
        : `正在执行 ${ev.tool_name || "tool"}...`;
      ensureWorkingIndicator(toolLabel);
      break;
    }
    case "tool_result": {
      markToolResult(
        ev.role || "",
        ev.tool_name || "tool",
        Boolean(ev.success),
        ev.summary || "",
        ev.call_id || "",
      );
      appState.activeToolsRunning = Math.max(0, appState.activeToolsRunning - 1);
      const nextLabel = appState.activeToolsRunning > 0
        ? `正在并行执行 ${appState.activeToolsRunning} 个工具...`
        : "正在分析工具结果...";
      ensureWorkingIndicator(nextLabel);
      break;
    }
    case "monitor_start":
      appState.monitorUserExpanded = false;
      appState.monitorCollapsed = false;
      appState.monitorSnapshot = ev.monitor || null;
      syncMonitorTimer(ev.monitor, false);
      appState.rafState.monitorDirty = true;
      scheduleRafFlush();
      if (ev.monitor?.phase) {
        ensureWorkingIndicator(ev.monitor.phase);
      }
      break;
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
      if (!appState.monitorUserExpanded) {
        appState.monitorCollapsed = true;
      }
      renderBoardArea();
      break;
    case "todo_update":
      appState.todoSnapshot = ev;
      renderBoardArea();
      break;
    case "plan_ready": {
      const planText = ev.plan_text || "";
      let card = appState.currentAssistant;
      if (card) {
        flushAssistantCard(true);
        const roleEl = card.el.querySelector(".msg-role");
        if (roleEl) roleEl.textContent = "规划方案 (/plan)";
        if (card.mdBody) {
          card.contentDisplayed = String(planText);
          card.contentPending = "";
          card.contentDirty = false;
          patchMarkdownContainer(card, card.contentDisplayed);
          scheduleScrollBottom();
        } else {
          updateAssistantContent(card, planText);
        }
      } else {
        card = createAssistantCard({ streaming: false, roleLabel: "规划方案 (/plan)" });
        updateAssistantContent(card, planText);
      }
      recordStreamedText(planText);
      appState.currentAssistant = null;
      appState.turnHadStreamContent = true;
      break;
    }
    case "plan_cancelled":
    case "cancelled": {
      appState.turnCancelled = true;
      flushAssistantCard(true);
      clearWorkingIndicator();
      stopMonitorTimer();
      finalizeRunningToolPills("已取消");
      expirePendingInteractionCards("已取消");
      appState.pendingTurnFooter = null;
      appState.turnStreamedTexts = [];
      const todoChanged = markTodoInProgressFailed();
      let monitorChanged = false;
      if (appState.monitorSnapshot && appState.monitorSnapshot.active !== false) {
        appState.monitorSnapshot = { ...appState.monitorSnapshot, active: false };
        monitorChanged = true;
      }
      if (todoChanged || monitorChanged) {
        renderBoardArea();
      }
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
      appState.pendingTurnFooter = ev;
      break;
    }
    case "error": {
      if (appState.awaitingTurnStart) {
        const pending = appState.pendingSubmit;
        appState.awaitingTurnStart = false;
        appState.pendingSubmit = null;
        if (pending?.userCardEl && pending.userCardEl.parentElement) {
          pending.userCardEl.remove();
        }
        const input = $("promptInput");
        if (pending?.text && input && !input.value.trim()) {
          input.value = pending.text;
          autoGrowPrompt();
        }
        appState.activeDraftSession = null;
        appState.ownsActiveTurn = false;
        appState.turnCancelled = false;
        const passivelyRunning = Boolean(appState.session?.running) || /已有任务正在执行/.test(ev.message || "");
        if (passivelyRunning && appState.session) {
          appState.session.running = true;
        }
        clearWorkingIndicator();
        setRunning(passivelyRunning);
        ensureEmptyStateIfNeeded();
        renderSessions();
        showToast(ev.message || "消息发送被拒绝，请稍后重试。", "error");
        break;
      }
      flushAssistantCard(true);
      const errEl = document.createElement("div");
      errEl.className = "notice-error";
      errEl.textContent = ev.message || "发生未知错误";
      appendTimelineNode(errEl);
      appState.turnEmittedError = true;
      break;
    }
    case "turn_complete": {
      flushAssistantCard(true);
      clearWorkingIndicator();
      stopMonitorTimer();
      finalizeRunningToolPills("未返回结果");
      expirePendingInteractionCards("回合已结束");
      if (appState.monitorSnapshot && appState.monitorSnapshot.active !== false) {
        appState.monitorSnapshot = { ...appState.monitorSnapshot, active: false };
        renderBoardArea();
      }
      if (!appState.turnCancelled && needsFallbackFinalResponse(appState.turnStreamedTexts, ev.response)) {
        const card = ensureAssistantCard(ev.mode || "hydra");
        updateAssistantContent(card, ev.response);
        recordStreamedText(ev.response);
      }
      if (ev.error && !appState.turnEmittedError && !appState.turnCancelled) {
        const errEl = document.createElement("div");
        errEl.className = "notice-error";
        errEl.textContent = ev.error;
        appendTimelineNode(errEl);
      }
      if (appState.pendingTurnFooter) {
        appendTimelineNode(renderFooterNode(appState.pendingTurnFooter));
        appState.pendingTurnFooter = null;
      }
      if (ev.save_error) {
        showToast(`会话保存失败：${ev.save_error}`, "error");
      }
      if (ev.session_key) {
        appState.renderedSessionKey = ev.session_key;
      }
      appState.ownsActiveTurn = false;
      appState.turnCancelled = false;
      appState.turnEmittedError = false;
      appState.awaitingTurnStart = false;
      appState.pendingSubmit = null;
      appState.currentAssistant = null;
      appState.turnHadStreamContent = false;
      appState.turnStreamedTexts = [];
      appState.liveStreamChars = 0;
      setRunning(false);
      appState.activeDraftSession = null;
      if (appState.session) {
        appState.session.stats = ev.stats || appState.session.stats;
        appState.session.turn_stats = ev.turn_stats || appState.session.turn_stats;
        appState.session.memory = ev.memory || appState.session.memory;
        appState.session.checkpoint_count = ev.checkpoint_count ?? appState.session.checkpoint_count;
        appState.session.work_history = ev.work_history || appState.session.work_history;
        updateWorkspaceBadges({ refreshMenus: false });
        renderStats();
      }
      loadSessions();
      break;
    }
    default:
      break;
  }
}

async function connectWebSocket() {
  if (appState.wsStopped || appState.authFailed) return;
  if (appState.reconnectTimer) {
    window.clearTimeout(appState.reconnectTimer);
    appState.reconnectTimer = null;
  }
  const seq = ++appState.wsConnectSeq;
  setConnStatus("connecting", "连接中...");
  let ticket = "";
  try {
    const ticketRes = await apiFetch("/api/auth/ws-ticket", { method: "POST" });
    ticket = String(ticketRes?.ticket || "");
  } catch {
    if (seq !== appState.wsConnectSeq || appState.wsStopped || appState.authFailed) return;
    setConnStatus("offline", "已断开");
    const delay = Math.min(10000, 1000 * 2 ** appState.wsRetries);
    appState.wsRetries += 1;
    appState.reconnectTimer = window.setTimeout(connectWebSocket, delay);
    return;
  }
  if (seq !== appState.wsConnectSeq || appState.wsStopped || appState.authFailed || !ticket) return;
  const proto = location.protocol === "https:" ? "wss:" : "ws:";
  const ws = new WebSocket(`${proto}//${location.host}/ws/session?ticket=${encodeURIComponent(ticket)}`);
  appState.ws = ws;

  ws.addEventListener("open", () => {
    appState.wsRetries = 0;
    setConnStatus("online", "已连接");
  });

  ws.addEventListener("message", (event) => {
    let payload;
    try {
      payload = JSON.parse(event.data);
    } catch {
      return;
    }
    try {
      handleWsEvent(payload);
    } catch (err) {
      console.error("[hydra-ws] 事件处理异常", payload?.type, err);
      showToast(`界面事件处理异常：${err?.message || "未知错误"}`, "error");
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
    flushAssistantCard(true);
    clearWorkingIndicator();
    stopMonitorTimer();
    finalizeRunningToolPills("连接已断开");
    expirePendingInteractionCards("连接已断开");
    appState.ownsActiveTurn = false;
    appState.turnCancelled = false;
    appState.awaitingTurnStart = false;
    appState.pendingSubmit = null;
    appState.pendingTurnFooter = null;
    appState.turnStreamedTexts = [];
    let boardDirty = markTodoInProgressFailed();
    if (appState.monitorSnapshot && appState.monitorSnapshot.active !== false) {
      const prevMon = appState.monitorSnapshot;
      const nextTasks = prevMon.kind === "leader" && Array.isArray(prevMon.tasks)
        ? prevMon.tasks.map((t) => (
            t.status === "running" || t.status === "pending" || t.status === "assigned"
              ? { ...t, status: "failed", detail: "连接断开" }
              : t
          ))
        : prevMon.tasks;
      appState.monitorSnapshot = {
        ...prevMon,
        active: false,
        tasks: nextTasks,
      };
      boardDirty = true;
    }
    if (boardDirty) {
      renderBoardArea();
    }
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

function updateWorkspaceBadges({ refreshMenus = true } = {}) {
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

  if (refreshMenus) {
    renderPermPillAndMenu();
    renderThinkPillAndMenu();
    renderCollabPillAndMenu();
  }
}

function resetSessionView() {
  closeModal("diffModal");
  closeModal("deleteSessionModal");
  hideAtPopup();
  appState.activeDraftSession = null;
  appState.liveStreamChars = 0;
  appState.turnCancelled = false;
  appState.turnEmittedError = false;
  appState.pendingTurnFooter = null;
  appState.turnStreamedTexts = [];
  clearMonitorState({ resetCollapse: true });
  appState.todoSnapshot = null;
  appState.todoCollapsed = false;
  appState.runningToolPills = [];
  renderBoardArea();
}

function applySessionState(state, { renderMessages = false } = {}) {
  const listChanged = appState.session?.session_id !== state.session_id || appState.running !== Boolean(state.running);
  appState.session = state;
  updateWorkspaceBadges();
  setRunning(Boolean(state.running));
  if (listChanged) renderSessions();
  if (renderMessages) {
    renderStoredMessages(state.messages || []);
    appState.renderedSessionKey = computeSessionKey(state);
  }
  renderStats();
}

function renderModelList() {
  const cfg = appState.config;
  const listEl = $("modelList");
  if (!cfg || !listEl) return;
  const models = cfg.models || [];
  if (!models.length) {
    listEl.innerHTML = `<div class="backend-pill">暂无模型，请在下方表单添加模型与密钥。</div>`;
    return;
  }
  listEl.innerHTML = models
    .map((m) => {
      const secret = m.secret || {};
      const keyBadge = secret.configured
        ? `<span class="chip chip-green">${escapeHtml(secret.source)} · ${escapeHtml(secret.hint)}</span>`
        : `<span class="chip chip-yellow">未配置密钥</span>`;
      const testRes = appState.modelTests[m.name];
      const isTesting = Boolean(testRes?.loading);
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
            <button type="button" class="btn btn-xs" data-test-model="${escapeHtml(m.name)}" ${isTesting ? "disabled" : ""}>${isTesting ? "测试中..." : "测试连通"}</button>
            <button type="button" class="btn btn-xs" data-edit-model="${escapeHtml(m.name)}">编辑</button>
            <button type="button" class="btn btn-xs btn-danger" data-delete-model="${escapeHtml(m.name)}">删除</button>
          </div>
          ${renderModelTestResult(testRes)}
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
  renderModelList();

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
  const rows = [];
  const seenIds = new Set();

  if (draft && draft.session_id) {
    const draftDir = String(draft.working_dir || "").toLowerCase();
    const matchesScope = appState.showAllSessions || !currentDir || !draftDir || draftDir === currentDir;
    const saved = appState.sessions.some((s) => s && s.session_id === draft.session_id);
    if (matchesScope && !saved) {
      rows.push(renderSessionItem(draft, { active: true, live: appState.running, draft: true }));
      seenIds.add(draft.session_id);
    }
  }
  for (const item of appState.sessions) {
    if (!item || seenIds.has(item.session_id)) continue;
    const active = item.session_id === currentId;
    const live = appState.running && active;
    const row = renderSessionItem(item, { active, live });
    if (live) rows.unshift(row);
    else rows.push(row);
    seenIds.add(item.session_id);
  }

  const focused = document.activeElement;
  const focusedRow = focused?.closest(".session-item");
  const focusedIndex = focusedRow ? Array.from(listEl.children).indexOf(focusedRow) : -1;
  const action = focused?.dataset.sessionAction;
  listEl.innerHTML = rows.join("") || '<div class="popover-item-desc">暂无已保存会话</div>';
  if (focusedIndex >= 0 && action) {
    const row = Array.from(listEl.children).find((el) => el.dataset.sessionId === focusedRow.dataset.sessionId);
    const next = row?.querySelector(`[data-session-action="${action}"]`);
    const neighbor = listEl.children[Math.min(focusedIndex, listEl.children.length - 1)];
    (next || neighbor?.querySelector(".session-resume") || $("newSessionBtn")).focus();
  }
}

function handleSessionClick(ev) {
  const button = ev.target.closest("[data-session-action]");
  if (!button || button.disabled) return;
  const id = button.closest("[data-session-id]").dataset.sessionId;
  const item = appState.sessions.find((s) => s.session_id === id);
  if (!item || appState.pendingSessionChanges.has(id)) return;
  switch (button.dataset.sessionAction) {
    case "resume":
      if (id !== appState.session?.session_id || !appState.running) resumeSession(id);
      break;
    case "pin":
      updateSessionHistory(id, "pin", !item.pinned);
      break;
    case "delete":
      $("deleteSessionPreview").textContent = item.preview || id;
      $("deleteSessionDetails").textContent = [
        (item.updated_at || "").replace("T", " "), item.working_dir,
      ].filter(Boolean).join(" · ");
      $("deleteSessionWarning").textContent = id === appState.session?.session_id
        ? "删除后将开启新会话。当前会话的历史记录和检查点将无法恢复。"
        : "这条历史记录将从本机永久删除，无法恢复。";
      $("confirmDeleteSessionBtn").dataset.sessionId = id;
      openModal("deleteSessionModal", { focusSelector: "#cancelDeleteSessionBtn" });
      break;
  }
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

function syncProviderUI(preferredEffort = undefined) {
  $("mApiVersionWrap").classList.toggle("hidden", $("mProvider").value !== "azure");
  syncReasoningFormUI(preferredEffort);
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

function syncReasoningFormUI(preferredEffort = undefined) {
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
    const cur = preferredEffort !== undefined ? String(preferredEffort || "") : effortSel.value;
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
  if ($("mAllowInsecureHttp")) $("mAllowInsecureHttp").checked = false;
  if ($("mReasoningPreset")) $("mReasoningPreset").value = "auto";
  if ($("mReasoningEffort")) $("mReasoningEffort").value = "";
  if ($("mReasoningField")) $("mReasoningField").value = "";
  if ($("mReasoningCustomRows")) $("mReasoningCustomRows").innerHTML = "";
  appState.reasoningMappingExpanded = false;
  renderReasoningStdRows({});
  setCredMode("local");
  syncProviderUI("");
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
  if ($("mAllowInsecureHttp")) $("mAllowInsecureHttp").checked = Boolean(model.allow_insecure_http);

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
  syncProviderUI(model.reasoning_effort || "");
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
    allow_insecure_http: Boolean($("mAllowInsecureHttp")?.checked),
  };

  Object.assign(payload, modelCredentialFields({
    model: editing ? appState.config?.models?.find((m) => m.name === editing) : null,
    mode: appState.credMode,
    clear: $("mClearApiKey").checked,
    key: $("mApiKey").value,
    ref: $("mApiKeyRef").value,
  }));

  const submitBtn = $("saveModelBtn");
  if (submitBtn?.disabled) return;
  if (submitBtn) submitBtn.disabled = true;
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
  } finally {
    if (submitBtn) submitBtn.disabled = false;
  }
}

async function testModel(name) {
  appState.modelTests[name] = { loading: true };
  renderModelList();
  try {
    const res = await apiFetch(`/api/models/${encodeURIComponent(name)}/test`, {
      method: "POST",
      timeoutMs: 120000,
    });
    appState.modelTests[name] = res;
    renderModelList();
  } catch (err) {
    appState.modelTests[name] = { ok: false, error: err.message };
    renderModelList();
  }
}

async function deleteModel(name) {
  if (!window.confirm(`确定删除模型「${name}」吗？引用该模型的角色将被解绑。`)) return;
  try {
    const res = await apiFetch(`/api/models/${encodeURIComponent(name)}`, { method: "DELETE" });
    appState.config = res.config;
    delete appState.modelTests[name];
    renderConfig();
    if ($("editingModelName").value.trim() === name) resetModelForm();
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
  const submitBtn = ev.target.querySelector('button[type="submit"]');
  if (submitBtn?.disabled) return;
  if (submitBtn) submitBtn.disabled = true;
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
  } finally {
    if (submitBtn) submitBtn.disabled = false;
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
    default_reasoning_effort: $("sDefaultReasoning")?.value || "default",
  };
  const nextAutoApprove = $("sAutoApprove").checked;
  const prevAutoApprove = Boolean(appState.config?.settings?.auto_approve);
  if (nextAutoApprove !== prevAutoApprove) {
    payload.auto_approve = nextAutoApprove;
  }
  const submitBtn = ev.target.querySelector('button[type="submit"]');
  if (submitBtn?.disabled) return;
  if (submitBtn) submitBtn.disabled = true;
  try {
    const res = await apiFetch("/api/settings", { method: "PUT", body: payload });
    appState.config = res.config;
    renderConfig();
    applySessionState(res.state);
    showToast("全局设置已保存", "success");
  } catch (err) {
    showToast(err.message, "error");
  } finally {
    if (submitBtn) submitBtn.disabled = false;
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
  const seq = ++appState.sessionsRequestSeq;
  try {
    const res = await apiFetch(`/api/sessions?all=${appState.showAllSessions}&limit=0`);
    if (seq !== appState.sessionsRequestSeq) return;
    appState.sessions = res.sessions || [];
    appState.corrupted = res.corrupted || [];
    if (!appState.running && appState.activeDraftSession) {
      appState.activeDraftSession = null;
    }
    const deleteId = $("confirmDeleteSessionBtn").dataset.sessionId;
    if (deleteId && !appState.sessions.some((item) => item.session_id === deleteId)) {
      closeModal("deleteSessionModal");
    }
    renderSessions();
  } catch (err) {
    if (seq === appState.sessionsRequestSeq) showToast(err.message, "error");
  }
}

async function updateSessionHistory(id, action, pinned) {
  if (!id || appState.pendingSessionChanges.has(id)) return;
  const deleting = action === "delete";
  const path = `/api/sessions/${encodeURIComponent(id)}${deleting ? "" : "/pin"}`;
  appState.pendingSessionChanges.add(id);
  try {
    const res = await apiFetch(`${path}?include_all=${appState.showAllSessions}`, deleting
      ? { method: "DELETE" }
      : { method: "PUT", body: { pinned } });
    if (res.state && appState.session?.session_id === id) {
      resetSessionView();
      applySessionState(res.state, { renderMessages: true });
    }
    showToast(deleting ? "已删除会话" : (res.pinned ? "已置顶会话" : "已取消置顶"), "success");
  } catch (err) {
    showToast(err.message, "error");
  } finally {
    await loadSessions();
    appState.pendingSessionChanges.delete(id);
  }
}

async function resumeSession(sessionId) {
  try {
    const res = await apiFetch(`/api/sessions/${encodeURIComponent(sessionId)}/resume`, {
      method: "POST",
      body: { include_all: appState.showAllSessions },
    });
    resetSessionView();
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
    resetSessionView();
    applySessionState(res.state, { renderMessages: true });
    closeDrawers();
    await loadSessions();
    showToast("已开启新会话", "success");
  } catch (err) {
    showToast(err.message, "error");
  }
}

async function refreshDiffModalContent({ preserveLogs = false } = {}) {
  if (!preserveLogs) {
    $("undoLogs").classList.add("hidden");
    $("undoLogs").textContent = "";
  }
  $("undoForceConfirmBar")?.classList.add("hidden");
  try {
    const data = await apiFetch("/api/diff");
    const count = Number(data.checkpoint_count || 0);
    $("checkpointBadge").textContent = String(count);
    const hasChanges = Array.isArray(data.files) && data.files.length > 0;
    $("undoBtn").disabled = !count || appState.undoInFlight;
    $("undoForceBtn").disabled = !count || appState.undoInFlight;
    if (!hasChanges) {
      $("diffContent").innerHTML = `<div class="popover-item-desc">当前检查点数：${count}，暂无可展示的文本 Diff。</div>`;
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

async function openDiffModal() {
  openModal("diffModal");
  await refreshDiffModalContent({ preserveLogs: false });
}

async function runUndo(force = false) {
  if (appState.undoInFlight) return;
  appState.undoInFlight = true;
  $("undoBtn").disabled = true;
  $("undoForceBtn").disabled = true;
  $("undoForceConfirmBar")?.classList.add("hidden");
  try {
    const res = await apiFetch("/api/undo", { method: "POST", body: { steps: 1, force } });
    $("undoLogs").classList.remove("hidden");
    $("undoLogs").textContent = (res.logs || []).join("\n") || (res.ok ? "回滚完成。" : "回滚未执行。");
    $("checkpointBadge").textContent = String(res.checkpoint_count || 0);
    await refreshState();
    showToast(res.ok ? "回滚已完成" : "回滚未完全成功，请查看日志", res.ok ? "success" : "error");
  } catch (err) {
    showToast(err.message, "error");
  } finally {
    appState.undoInFlight = false;
    await refreshDiffModalContent({ preserveLogs: true });
  }
}

async function runCompact() {
  if (appState.compacting || appState.running) return;
  appState.compacting = true;
  const compactBtn = $("compactBtn");
  const labelEl = compactBtn?.querySelector(".btn-label");
  if (compactBtn) compactBtn.disabled = true;
  if (labelEl) labelEl.textContent = "压缩中...";
  try {
    const res = await apiFetch("/api/compact", {
      method: "POST",
      body: { focus: "" },
      timeoutMs: 120000,
    });
    applySessionState(res.state, { renderMessages: Boolean(res.ok) });
    if (res.ok) {
      await loadSessions();
    }
    showToast(res.message || "已完成压缩", res.ok ? "success" : "info");
  } catch (err) {
    showToast(err.message, "error");
  } finally {
    appState.compacting = false;
    if (compactBtn) compactBtn.disabled = appState.running;
    if (labelEl) labelEl.textContent = "压缩对话";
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
      timeoutMs: 0,
    });
    if (!res.supported) {
      showToast(res.error || "当前环境不支持打开系统文件夹选择器，请手动输入路径。", "info");
      $("workspaceInput").value = appState.session?.working_dir || "";
      openModal("workspaceModal", { focusSelector: "#workspaceInput" });
      return;
    }
    if (res.cancelled || !res.path) return;
    if (apply && res.state) {
      resetSessionView();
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
    closeModal("workspaceModal");
    resetSessionView();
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
  appState.monitorUserExpanded = false;
  appState.pendingTurnFooter = null;
  appState.turnStreamedTexts = [];
  appState.todoSnapshot = null;
  appState.todoCollapsed = false;
  appState.liveStreamChars = 0;
  appState.activeToolsRunning = 0;
  appState.runningToolPills = [];
  appState.autoScrollSticky = true;
  renderBoardArea();
  const userCardEl = renderUserMessage(isPlan ? `[规划] ${text}` : text);
  appState.ownsActiveTurn = true;
  appState.turnCancelled = false;
  appState.turnEmittedError = false;
  appState.awaitingTurnStart = true;
  appState.pendingSubmit = { text, userCardEl };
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

const MODAL_FOCUSABLE_SELECTOR = 'a[href], button:not([disabled]), input:not([disabled]):not([type="hidden"]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';

function getModalFocusable(modalEl) {
  return Array.from(modalEl.querySelectorAll(MODAL_FOCUSABLE_SELECTOR)).filter(
    (el) => !el.closest(".hidden") && el.offsetParent !== null
  );
}

function openModal(id, { focusSelector = "" } = {}) {
  const modal = $(id);
  if (!modal) return;
  hideAtPopup();
  const triggerEl = document.activeElement instanceof HTMLElement ? document.activeElement : null;
  const alreadyIdx = appState.modalStack.findIndex((item) => item.id === id);
  if (alreadyIdx === -1) {
    appState.modalStack.push({ id, triggerEl });
  }
  modal.classList.remove("hidden");
  const target = (focusSelector && modal.querySelector(focusSelector)) || getModalFocusable(modal)[0];
  if (target && typeof target.focus === "function") {
    target.focus();
  }
}

function closeModal(id) {
  const modal = $(id);
  if (!modal || modal.classList.contains("hidden")) return;
  modal.classList.add("hidden");
  if (id === "diffModal") {
    $("undoForceConfirmBar")?.classList.add("hidden");
  }
  if (id === "deleteSessionModal") {
    delete $("confirmDeleteSessionBtn").dataset.sessionId;
  }
  const idx = appState.modalStack.findIndex((item) => item.id === id);
  let triggerEl = null;
  if (idx !== -1) {
    triggerEl = appState.modalStack[idx].triggerEl;
    appState.modalStack.splice(idx, 1);
  }
  if (triggerEl && triggerEl.isConnected && typeof triggerEl.focus === "function") {
    triggerEl.focus();
  }
}

function switchSettingsTab(tabName) {
  document.querySelectorAll(".settings-tab").forEach((t) => {
    const active = t.getAttribute("data-tab") === tabName;
    t.classList.toggle("active", active);
    t.setAttribute("aria-selected", String(active));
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
  openModal("settingsModal", { focusSelector: `.settings-tab[data-tab="${tabName}"]` });
}

function hideAtPopup() {
  if (appState.atState.timer) {
    window.clearTimeout(appState.atState.timer);
    appState.atState.timer = null;
  }
  if (appState.atState.abortController) {
    appState.atState.abortController.abort();
    appState.atState.abortController = null;
  }
  appState.atState.seq += 1;
  appState.atState.active = false;
  appState.atState.items = [];
  $("atPopup").classList.add("hidden");
  $("atPopup").innerHTML = "";
}

function keepAtActiveItemVisible(popup) {
  const activeEl = popup.querySelector(".at-item.active");
  if (!activeEl) return;
  const itemTop = activeEl.offsetTop;
  const itemBottom = itemTop + activeEl.offsetHeight;
  if (itemTop < popup.scrollTop) {
    popup.scrollTop = itemTop;
  } else if (itemBottom > popup.scrollTop + popup.clientHeight) {
    popup.scrollTop = itemBottom - popup.clientHeight;
  }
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
  keepAtActiveItemVisible(popup);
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
  const match = matchAtMention(input.value, input.selectionStart || 0);
  if (!match) {
    hideAtPopup();
    return;
  }
  const { startPos, endPos, prefix } = match;
  appState.atState.startPos = startPos;
  appState.atState.endPos = endPos;
  if (appState.atState.timer) {
    window.clearTimeout(appState.atState.timer);
    appState.atState.timer = null;
  }
  if (appState.atState.abortController) {
    appState.atState.abortController.abort();
    appState.atState.abortController = null;
  }
  const reqSeq = ++appState.atState.seq;
  appState.atState.timer = window.setTimeout(async () => {
    appState.atState.timer = null;
    const ctrl = new AbortController();
    appState.atState.abortController = ctrl;
    try {
      const res = await apiFetch(`/api/files?prefix=${encodeURIComponent(prefix)}&limit=20`, {
        signal: ctrl.signal,
        timeoutMs: 8000,
      });
      if (reqSeq !== appState.atState.seq) return;
      const latest = matchAtMention(input.value, input.selectionStart || 0);
      if (!latest || latest.prefix !== prefix || latest.startPos !== startPos) {
        hideAtPopup();
        return;
      }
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
      if (reqSeq === appState.atState.seq) {
        hideAtPopup();
      }
    } finally {
      if (appState.atState.abortController === ctrl) {
        appState.atState.abortController = null;
      }
    }
  }, 150);
}

function bindEvents() {
  $("themeToggleBtn").addEventListener("click", () => {
    const cur = document.documentElement.getAttribute("data-theme") || "light";
    setTheme(cur === "dark" ? "light" : "dark");
  });

  $("toggleLeftSidebarBtn").addEventListener("click", toggleLeftSidebar);
  $("toggleLogPanelBtn")?.addEventListener("click", () => toggleLogPanel());
  $("closeLogPanelBtn")?.addEventListener("click", () => toggleLogPanel(false));
  $("logAutoScrollBtn")?.addEventListener("click", () => {
    appState.logAutoScroll = !appState.logAutoScroll;
    const btn = $("logAutoScrollBtn");
    btn.classList.toggle("active", appState.logAutoScroll);
    btn.setAttribute("aria-pressed", String(appState.logAutoScroll));
    if (appState.logAutoScroll) {
      const listEl = $("logList");
      if (listEl) listEl.scrollTop = listEl.scrollHeight;
      $("logJumpBottomBtn")?.classList.add("hidden");
    }
  });
  $("logJumpBottomBtn")?.addEventListener("click", () => {
    const listEl = $("logList");
    if (listEl) listEl.scrollTop = listEl.scrollHeight;
    appState.logAutoScroll = true;
    $("logAutoScrollBtn")?.classList.add("active");
    $("logAutoScrollBtn")?.setAttribute("aria-pressed", "true");
    $("logJumpBottomBtn")?.classList.add("hidden");
  });
  $("logList")?.addEventListener("scroll", () => {
    const listEl = $("logList");
    if (!listEl) return;
    const dist = listEl.scrollHeight - listEl.scrollTop - listEl.clientHeight;
    const atBottom = dist <= 32;
    if (!atBottom && appState.logAutoScroll) {
      appState.logAutoScroll = false;
      $("logAutoScrollBtn")?.classList.remove("active");
      $("logAutoScrollBtn")?.setAttribute("aria-pressed", "false");
    }
    $("logJumpBottomBtn")?.classList.toggle("hidden", atBottom);
  }, { passive: true });
  $("copyLogsBtn")?.addEventListener("click", async () => {
    const filtered = filterLogEntries(appState.logs, appState.logFilter);
    const text = formatLogsAsText(filtered);
    if (!text) {
      showToast("当前没有可复制的日志。", "info");
      return;
    }
    try {
      await navigator.clipboard.writeText(text);
      showToast(`已复制 ${filtered.length} 条日志`, "success");
    } catch {
      showToast("复制失败，请手动选中复制。", "error");
    }
  });
  $("clearLogsBtn")?.addEventListener("click", async () => {
    try {
      await apiFetch("/api/logs", { method: "DELETE" });
      appState.logs = [];
      appState.logUnreadErrors = 0;
      renderLogPanel();
      showToast("已清空运行日志", "success");
    } catch (err) {
      showToast(err.message, "error");
    }
  });
  $("logLevelGroup")?.querySelectorAll("[data-log-level]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const level = btn.getAttribute("data-log-level") || "all";
      appState.logFilter.level = level;
      $("logLevelGroup").querySelectorAll("[data-log-level]").forEach((b) => {
        const active = b.getAttribute("data-log-level") === level;
        b.classList.toggle("active", active);
        b.setAttribute("aria-selected", String(active));
      });
      renderLogPanel({ forceScroll: appState.logAutoScroll });
    });
  });
  $("logCategoryFilter")?.addEventListener("change", (ev) => {
    appState.logFilter.category = ev.target.value || "all";
    renderLogPanel({ forceScroll: appState.logAutoScroll });
  });
  $("logSearchInput")?.addEventListener("input", (ev) => {
    appState.logFilter.query = ev.target.value || "";
    renderLogPanel({ forceScroll: appState.logAutoScroll });
  });
  $("drawerBackdrop").addEventListener("click", closeDrawers);
  $("openSettingsBtn").addEventListener("click", () => openSettingsModal("models"));
  $("goConfigBtn").addEventListener("click", () => openSettingsModal("models"));
  $("openStatsBtn").addEventListener("click", () => openSettingsModal("stats"));

  const settingsTabs = Array.from(document.querySelectorAll(".settings-tab"));
  settingsTabs.forEach((btn, idx) => {
    btn.addEventListener("click", () => switchSettingsTab(btn.getAttribute("data-tab")));
    btn.addEventListener("keydown", (ev) => {
      if (!["ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight"].includes(ev.key)) return;
      ev.preventDefault();
      const delta = (ev.key === "ArrowDown" || ev.key === "ArrowRight") ? 1 : -1;
      const nextBtn = settingsTabs[(idx + delta + settingsTabs.length) % settingsTabs.length];
      if (!nextBtn) return;
      switchSettingsTab(nextBtn.getAttribute("data-tab"));
      nextBtn.focus();
    });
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
      renderThinkPillAndMenu({ forceMenu: true });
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
    if (!ev.target.closest(".composer-card-wrap")) {
      hideAtPopup();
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
    if (ev.altKey && ev.key.toLowerCase() === "l" && !ev.ctrlKey && !ev.metaKey) {
      ev.preventDefault();
      toggleLogPanel();
      return;
    }
    if ((ev.ctrlKey || ev.metaKey) && ev.key === ",") {
      ev.preventDefault();
      openSettingsModal("models");
      return;
    }
    if (ev.key === "Tab" && appState.modalStack.length) {
      const top = appState.modalStack[appState.modalStack.length - 1];
      const modal = $(top.id);
      if (modal && !modal.classList.contains("hidden")) {
        const focusable = getModalFocusable(modal);
        if (focusable.length) {
          const first = focusable[0];
          const last = focusable[focusable.length - 1];
          if (!modal.contains(document.activeElement)) {
            ev.preventDefault();
            (ev.shiftKey ? last : first).focus();
            return;
          }
          if (ev.shiftKey && document.activeElement === first) {
            ev.preventDefault();
            last.focus();
            return;
          }
          if (!ev.shiftKey && document.activeElement === last) {
            ev.preventDefault();
            first.focus();
            return;
          }
        }
      }
    }
    if (ev.key === "Escape") {
      closePopovers();
      if (appState.modalStack.length) {
        const top = appState.modalStack[appState.modalStack.length - 1];
        closeModal(top.id);
        return;
      }
      let closedModal = false;
      document.querySelectorAll(".modal-backdrop:not(.hidden)").forEach((m) => {
        closeModal(m.id);
        closedModal = true;
      });
      if (!closedModal && (isDrawerViewport() || isRightDrawerViewport())) closeDrawers();
    }
  });

  document.querySelectorAll(".modal-backdrop").forEach((backdrop) => {
    backdrop.addEventListener("click", (ev) => {
      if (ev.target === backdrop) closeModal(backdrop.id);
    });
  });

  $("newSessionBtn").addEventListener("click", newSession);
  $("sessionList").addEventListener("click", handleSessionClick);
  $("confirmDeleteSessionBtn").addEventListener("click", (ev) => {
    const id = ev.currentTarget.dataset.sessionId;
    closeModal("deleteSessionModal");
    updateSessionHistory(id, "delete");
  });
  $("openDiffBtn").addEventListener("click", openDiffModal);
  $("undoBtn").addEventListener("click", () => runUndo(false));
  $("undoForceBtn").addEventListener("click", () => {
    if (appState.undoInFlight) return;
    $("undoForceConfirmBar")?.classList.remove("hidden");
    $("confirmUndoForceBtn")?.focus();
  });
  $("confirmUndoForceBtn")?.addEventListener("click", () => runUndo(true));
  $("cancelUndoForceBtn")?.addEventListener("click", () => {
    $("undoForceConfirmBar")?.classList.add("hidden");
    $("undoForceBtn")?.focus();
  });
  $("compactBtn").addEventListener("click", runCompact);

  $("workspacePillBtn").addEventListener("click", () => browseWorkspaceDirectory({ apply: true }));
  $("modalBrowseWorkspaceBtn").addEventListener("click", () => browseWorkspaceDirectory({ apply: false }));
  $("openWorkspaceBtn").addEventListener("click", () => {
    $("workspaceInput").value = appState.session?.working_dir || "";
    openModal("workspaceModal", { focusSelector: "#workspaceInput" });
  });
  $("workspaceForm").addEventListener("submit", switchWorkspace);

  document.querySelectorAll("[data-close-modal]").forEach((btn) => {
    btn.addEventListener("click", () => closeModal(btn.getAttribute("data-close-modal")));
  });

  $("sendBtn").addEventListener("click", submitPrompt);
  $("stopBtn").addEventListener("click", () => {
    if (appState.stopping) return;
    if (!sendWs({ type: "cancel" })) return;
    appState.stopping = true;
    const stopBtn = $("stopBtn");
    stopBtn.disabled = true;
    const label = stopBtn.querySelector("span");
    if (label) label.textContent = "停止中...";
  });

  const input = $("promptInput");
  input.addEventListener("input", () => {
    autoGrowPrompt();
    handlePromptInputForAt();
  });
  input.addEventListener("click", () => {
    if (!matchAtMention(input.value, input.selectionStart || 0)) {
      hideAtPopup();
    }
  });
  input.addEventListener("blur", () => {
    hideAtPopup();
  });
  input.addEventListener("keyup", (ev) => {
    if (["ArrowLeft", "ArrowRight", "Home", "End"].includes(ev.key)) {
      if (!matchAtMention(input.value, input.selectionStart || 0)) {
        hideAtPopup();
      }
    }
  });
  input.addEventListener("keydown", (ev) => {
    if (ev.isComposing || ev.keyCode === 229) return;
    if (
      ev.key === "Escape"
      && (appState.atState.active || appState.atState.timer || appState.atState.abortController)
    ) {
      ev.preventDefault();
      ev.stopPropagation();
      hideAtPopup();
      return;
    }
    if (appState.atState.active) {
      if (ev.key === "ArrowDown") {
        ev.preventDefault();
        ev.stopPropagation();
        appState.atState.index = (appState.atState.index + 1) % appState.atState.items.length;
        renderAtPopup();
        return;
      }
      if (ev.key === "ArrowUp") {
        ev.preventDefault();
        ev.stopPropagation();
        appState.atState.index = (appState.atState.index - 1 + appState.atState.items.length) % appState.atState.items.length;
        renderAtPopup();
        return;
      }
      if (ev.key === "Tab" || (ev.key === "Enter" && !ev.shiftKey)) {
        ev.preventDefault();
        ev.stopPropagation();
        acceptAtItem(appState.atState.index);
        return;
      }
    }
    if (ev.key === "Enter" && !ev.shiftKey) {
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

  $("mProvider").addEventListener("change", () => syncProviderUI());
  $("mBaseUrl").addEventListener("input", () => syncReasoningFormUI());
  $("mModelName").addEventListener("input", () => syncReasoningFormUI());
  $("mReasoningPreset")?.addEventListener("change", () => syncReasoningFormUI());
  $("mReasoningField")?.addEventListener("input", () => syncReasoningFormUI());
  $("mReasoningPreviewLevel")?.addEventListener("change", () => syncReasoningFormUI());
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
  bindEvents();
  autoGrowPrompt();
  const bootstrapToken = extractBootstrapTokenFromUrl();
  if (bootstrapToken) {
    try {
      const authRes = await apiFetch("/api/auth/bootstrap", {
        method: "POST",
        body: { token: bootstrapToken },
        skipAuth: true,
      });
      if (!authRes?.session_token) {
        throw new Error("未返回有效会话令牌。");
      }
      setSessionToken(authRes.session_token);
    } catch (err) {
      clearSessionToken();
      appState.authFailed = true;
      appState.wsStopped = true;
      $("authErrorBanner").classList.remove("hidden");
      showToast(err?.message || "引导令牌无效或已过期。", "error");
      return;
    }
  } else if (!getSessionToken()) {
    appState.authFailed = true;
    appState.wsStopped = true;
    $("authErrorBanner").classList.remove("hidden");
    return;
  }
  connectWebSocket();
  loadSessions();
  const wsVerBefore = appState.wsStateVersion;
  const [configRes, stateRes, logsRes] = await Promise.allSettled([
    apiFetch("/api/config"),
    apiFetch("/api/state"),
    apiFetch("/api/logs?limit=500"),
  ]);
  if (logsRes.status === "fulfilled" && Array.isArray(logsRes.value?.logs)) {
    const existingIds = new Set(appState.logs.map((item) => item?.id).filter((id) => id !== undefined));
    const merged = [...logsRes.value.logs.filter((item) => !existingIds.has(item?.id)), ...appState.logs];
    appState.logs = merged.slice(-MAX_LOG_ENTRIES);
    renderLogPanel({ forceScroll: true });
  }
  if (configRes.status === "fulfilled") {
    appState.config = configRes.value;
    renderConfig();
  } else {
    showToast(`配置加载失败：${configRes.reason?.message || "未知错误"}`, "error");
  }
  if (stateRes.status === "fulfilled") {
    if (appState.wsStateVersion === wsVerBefore) {
      const nextState = stateRes.value;
      const nextKey = computeSessionKey(nextState);
      const shouldRender = !appState.running && !appState.awaitingTurnStart
        && (!$("timeline").children.length || nextKey !== appState.renderedSessionKey);
      applySessionState(nextState, { renderMessages: shouldRender });
    }
  } else {
    showToast(`会话状态加载失败：${stateRes.reason?.message || "未知错误"}`, "error");
  }
}

bootstrap();
