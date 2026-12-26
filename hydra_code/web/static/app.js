import { escapeHtml, formatCost, formatNumber, renderDiffLines, renderMarkdown } from "./render.js";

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
    desc: "自动放行工作区文件编辑，高危/命令/敏感文件仍确认",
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
  monitorSnapshot: null,
  todoSnapshot: null,
  modelTests: {},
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
  $("composerHint").textContent = appState.running
    ? "任务执行中，如需审批或澄清请直接在上方卡片操作"
    : "Enter 发送 · Shift+Enter 换行 · @ 引用文件 · Ctrl+B 收起侧栏 · Ctrl+, 设置";
}

function updateScrollBottomButton() {
  const el = $("timeline");
  const btn = $("scrollBottomBtn");
  if (!el || !btn) return;
  const dist = el.scrollHeight - el.scrollTop - el.clientHeight;
  btn.classList.toggle("hidden", dist <= 120);
}

function scrollTimelineToBottom(smooth = false) {
  const el = $("timeline");
  if (smooth) {
    el.scrollTo({ top: el.scrollHeight, behavior: "smooth" });
  } else {
    el.scrollTop = el.scrollHeight;
  }
  updateScrollBottomButton();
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
  $("timeline").appendChild(node);
  scrollTimelineToBottom();
  return node;
}

function createAssistantCard({ streaming = false, roleLabel = "助手" } = {}) {
  const card = document.createElement("article");
  card.className = "msg msg-assistant";
  card.innerHTML = `
    <div class="msg-role">${escapeHtml(roleLabel)}</div>
    <details class="thinking-box hidden">
      <summary class="thinking-summary">思考过程</summary>
      <div class="thinking-body"></div>
    </details>
    <div class="md-body"></div>
    <div class="tool-pills hidden"></div>
    <div class="phase-note tool-prep hidden"></div>
  `;
  appendTimelineNode(card);
  return {
    el: card,
    thinkingBox: card.querySelector(".thinking-box"),
    thinkingSummary: card.querySelector(".thinking-summary"),
    thinkingBody: card.querySelector(".thinking-body"),
    mdBody: card.querySelector(".md-body"),
    toolPills: card.querySelector(".tool-pills"),
    toolPrep: card.querySelector(".tool-prep"),
    thinkingText: "",
    contentText: "",
    streaming,
    pillsByTool: [],
  };
}

function ensureAssistantCard(roleLabel = "助手") {
  if (!appState.currentAssistant) {
    appState.currentAssistant = createAssistantCard({ streaming: true, roleLabel });
  }
  return appState.currentAssistant;
}

function updateAssistantThinking(card, text, finished = false) {
  card.thinkingText = text;
  if (!text) return;
  card.thinkingBox.classList.remove("hidden");
  card.thinkingBody.textContent = text;
  card.thinkingSummary.textContent = finished
    ? `思考过程（已完成 · ${text.length} 字）`
    : `思考中...（${text.length} 字）`;
  if (!finished && !card.thinkingBox.open) {
    card.thinkingBox.open = true;
  }
}

function updateAssistantContent(card, text) {
  card.contentText = text;
  card.mdBody.innerHTML = renderMarkdown(text);
  scrollTimelineToBottom();
}

function addToolPill(card, role, toolName, target, state = "running") {
  card.toolPills.classList.remove("hidden");
  const pill = document.createElement("span");
  pill.className = `tool-pill ${state}`;
  const prefix = role ? `[${role}] ` : "";
  const icon = state === "ok" ? "✓ " : state === "fail" ? "✗ " : "⋯ ";
  const suffix = target ? ` ${target.slice(0, 48)}` : "";
  pill.textContent = `${icon}${prefix}${toolName}${suffix}`;
  card.toolPills.appendChild(pill);
  card.pillsByTool.push({ toolName, role, pill });
  scrollTimelineToBottom();
}

function markToolResult(card, role, toolName, success, summary) {
  for (let i = card.pillsByTool.length - 1; i >= 0; i -= 1) {
    const entry = card.pillsByTool[i];
    if (entry.toolName === toolName && entry.role === role && entry.pill.classList.contains("running")) {
      entry.pill.classList.remove("running");
      entry.pill.classList.add(success ? "ok" : "fail");
      const prefix = role ? `[${role}] ` : "";
      entry.pill.textContent = `${success ? "✓ " : "✗ "}${prefix}${toolName}${summary ? " · " + summary.slice(0, 60) : ""}`;
      scrollTimelineToBottom();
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
      const card = createAssistantCard({ streaming: false, roleLabel: "助手" });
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

function renderBoardArea() {
  const area = $("boardArea");
  const monitorCard = $("monitorCard");
  const todoCard = $("todoCard");
  const mon = appState.monitorSnapshot;
  const todo = appState.todoSnapshot;

  if (!mon) {
    monitorCard.classList.add("hidden");
    monitorCard.innerHTML = "";
  } else {
    monitorCard.classList.remove("hidden");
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
          <span class="monitor-title">Leader 协作 · ${escapeHtml(mon.leader_role || "leader")}</span>
          <span class="chip">${escapeHtml(roundText)} · ${escapeHtml(String(mon.elapsed || 0))}s</span>
        </div>
        <div class="monitor-phase">${escapeHtml(mon.phase || "")}</div>
        ${rows ? `<table class="monitor-table"><thead><tr><th>任务</th><th>执行者</th><th>状态</th></tr></thead><tbody>${rows}</tbody></table>` : ""}
        ${logs ? `<details class="monitor-logs"><summary>活动日志（${mon.logs.length} 条）</summary><ul>${logs}</ul></details>` : ""}
      `;
    } else {
      const rows = (mon.tasks || [])
        .map((t) => `<tr><td>${escapeHtml(t.name)}</td><td>${escapeHtml(t.status)}</td></tr>`)
        .join("");
      const logs = (mon.logs || []).map((l) => `<li>${escapeHtml(l)}</li>`).join("");
      monitorCard.innerHTML = `
        <div class="monitor-head">
          <span class="monitor-title">${escapeHtml(mon.title || "并行执行")}</span>
          <span class="chip">${(mon.tasks || []).length} 个模块</span>
        </div>
        ${rows ? `<table class="monitor-table"><thead><tr><th>模块</th><th>状态</th></tr></thead><tbody>${rows}</tbody></table>` : ""}
        ${logs ? `<details class="monitor-logs"><summary>状态日志（${mon.logs.length} 条）</summary><ul>${logs}</ul></details>` : ""}
      `;
    }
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
  $("collabMenu").classList.add("hidden");
  $("collabMenuBtn").setAttribute("aria-expanded", "false");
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
      <span>需求确认（${escapeHtml(ev.role || "assistant")}）</span>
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
    case "turn_header": {
      appState.currentAssistant = null;
      appState.turnHadStreamContent = false;
      const div = document.createElement("div");
      div.className = "turn-divider";
      div.textContent = ev.title || "执行回合";
      appendTimelineNode(div);
      break;
    }
    case "stream_start": {
      appState.currentAssistant = createAssistantCard({ streaming: true, roleLabel: appState.session?.mode_label || "助手" });
      break;
    }
    case "thinking_delta": {
      const card = ensureAssistantCard();
      updateAssistantThinking(card, card.thinkingText + (ev.delta || ""), false);
      scrollTimelineToBottom();
      break;
    }
    case "content_delta": {
      const card = ensureAssistantCard();
      if (card.thinkingText && card.thinkingBox.open) {
        updateAssistantThinking(card, card.thinkingText, true);
        card.thinkingBox.open = false;
      }
      appState.turnHadStreamContent = true;
      updateAssistantContent(card, card.contentText + (ev.delta || ""));
      break;
    }
    case "tool_preparing": {
      const card = ensureAssistantCard();
      card.toolPrep.classList.remove("hidden");
      card.toolPrep.textContent = `准备调用工具：${ev.tool_name}（参数已接收 ${ev.args_chars || 0} 字）`;
      scrollTimelineToBottom();
      break;
    }
    case "stream_end": {
      if (appState.currentAssistant) {
        const card = appState.currentAssistant;
        card.streaming = false;
        card.toolPrep.classList.add("hidden");
        if (card.thinkingText) {
          updateAssistantThinking(card, card.thinkingText, true);
          card.thinkingBox.open = false;
        }
      }
      break;
    }
    case "thinking": {
      const note = document.createElement("div");
      note.className = "phase-note";
      note.textContent = ev.text || "";
      appendTimelineNode(note);
      break;
    }
    case "phase": {
      const note = document.createElement("div");
      note.className = "phase-note";
      note.textContent = `${ev.phase || ""}${ev.description ? " · " + ev.description : ""}`;
      appendTimelineNode(note);
      break;
    }
    case "tool_start": {
      const card = ensureAssistantCard();
      addToolPill(card, ev.role || "", ev.tool_name || "tool", ev.target || "", "running");
      break;
    }
    case "tool_result": {
      const card = ensureAssistantCard();
      markToolResult(card, ev.role || "", ev.tool_name || "tool", Boolean(ev.success), ev.summary || "");
      break;
    }
    case "monitor_start":
    case "monitor_update":
      appState.monitorSnapshot = ev.monitor || null;
      renderBoardArea();
      break;
    case "monitor_end":
      appState.monitorSnapshot = ev.monitor || appState.monitorSnapshot;
      renderBoardArea();
      break;
    case "todo_update":
      appState.todoSnapshot = ev;
      renderBoardArea();
      break;
    case "plan_ready": {
      const card = createAssistantCard({ streaming: false, roleLabel: "规划方案 (/plan)" });
      updateAssistantContent(card, ev.plan_text || "");
      appState.currentAssistant = null;
      appState.turnHadStreamContent = true;
      break;
    }
    case "plan_cancelled":
    case "cancelled": {
      const note = document.createElement("div");
      note.className = "notice-muted";
      note.textContent = ev.message || "已取消";
      appendTimelineNode(note);
      break;
    }
    case "approval_request":
      renderApprovalCard(ev);
      break;
    case "ask_user_request":
      renderAskUserCard(ev);
      break;
    case "loop_intervention_request":
      renderLoopCard(ev);
      break;
    case "plan_confirm_request":
      renderPlanConfirmCard(ev);
      break;
    case "turn_footer": {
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
      const errEl = document.createElement("div");
      errEl.className = "notice-error";
      errEl.textContent = ev.message || "发生未知错误";
      appendTimelineNode(errEl);
      break;
    }
    case "turn_complete": {
      if (ev.response && !appState.turnHadStreamContent) {
        const card = ensureAssistantCard(ev.mode || "助手");
        updateAssistantContent(card, ev.response);
      }
      if (ev.save_error) {
        showToast(`会话保存失败：${ev.save_error}`, "error");
      }
      appState.currentAssistant = null;
      appState.turnHadStreamContent = false;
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
    setRunning(false);
    if (!appState.wsStopped) {
      const delay = Math.min(10000, 1000 * 2 ** appState.wsRetries);
      appState.wsRetries += 1;
      appState.reconnectTimer = window.setTimeout(connectWebSocket, delay);
    }
  });
}

function updateWorkspaceBadges() {
  const s = appState.session;
  if (!s) return;
  $("workspacePath").textContent = s.working_dir;
  $("workspacePath").title = s.working_dir;
  const chips = [];
  if (s.git_branch) chips.push(`<span class="chip chip-cyan">git:${escapeHtml(s.git_branch)}</span>`);
  for (const file of s.instruction_files || []) {
    chips.push(`<span class="chip chip-green">${escapeHtml(file)}</span>`);
  }
  $("workspaceMeta").innerHTML = chips.join("");
  $("checkpointBadge").textContent = String(s.checkpoint_count || 0);
  $("usagePillText").textContent = formatCompactTokens(s.stats?.total_tokens || 0);

  const noRoles = !Array.isArray(s.available_roles) || s.available_roles.length === 0;
  $("setupBanner").classList.toggle("hidden", !noRoles);
  $("settingsDot").classList.toggle("hidden", !noRoles);

  renderPermPillAndMenu();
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
        return `
          <div class="model-card" data-model="${escapeHtml(m.name)}">
            <div class="model-head">
              <span class="model-title">${escapeHtml(m.name)}</span>
              ${keyBadge}
            </div>
            <div class="model-meta">${escapeHtml(m.provider)} · ${escapeHtml(m.model_name)}</div>
            <div class="model-meta">${escapeHtml(m.base_url)}</div>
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
        <div class="role-item">
          <div class="role-item-head"><strong>${escapeHtml(role)}</strong>${badge}</div>
          <div class="role-desc">${escapeHtml(ROLE_DESCRIPTIONS[role] || "")}</div>
          <select class="control control-sm" data-role-select="${escapeHtml(role)}">${modelOptions}</select>
        </div>
      `;
    })
    .join("");
  rolesWrap.querySelectorAll("[data-role-select]").forEach((sel) => {
    const role = sel.getAttribute("data-role-select");
    sel.value = ((cfg.roles || {})[role] || {}).use_model || "";
  });

  const s = cfg.settings || {};
  $("sDefaultMode").value = s.default_work_mode || "auto";
  $("sMaxTokens").value = s.max_tokens ?? 4096;
  $("sTemperature").value = s.temperature ?? 0;
  $("sMaxTurns").value = s.max_turns ?? 0;
  $("sTimeout").value = s.request_timeout ?? "";
  $("sSingleModel").checked = Boolean(s.single_model_mode);
  $("sAutoCompact").checked = s.auto_compact !== false;
  $("sAutoApprove").checked = Boolean(s.auto_approve);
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
  if (!appState.sessions.length) {
    listEl.innerHTML = `<div class="popover-item-desc">暂无已保存会话</div>`;
    return;
  }
  const currentId = appState.session?.session_id;
  listEl.innerHTML = appState.sessions
    .map((item) => {
      const active = item.session_id === currentId ? "active" : "";
      const timeText = (item.updated_at || "").slice(5, 16).replace("T", " ");
      const label = item.preview || item.session_id;
      return `
        <button type="button" class="session-item ${active}" data-resume-id="${escapeHtml(item.session_id)}">
          <div class="session-preview">${escapeHtml(label)}</div>
          <div class="session-meta">
            <span>${escapeHtml(item.mode || "")} · ${item.message_count || 0} 条</span>
            <span>${escapeHtml(timeText)}</span>
          </div>
        </button>
      `;
    })
    .join("");
  listEl.querySelectorAll("[data-resume-id]").forEach((btn) => {
    btn.addEventListener("click", () => resumeSession(btn.getAttribute("data-resume-id")));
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

  const isEnv = model.secret?.source === "env";
  setCredMode(isEnv ? "env" : "local");
  $("mApiKeyRef").value = isEnv ? model.secret.ref : "";
  $("clearKeyWrap").classList.toggle("hidden", !model.secret?.configured);
  $("modelFormTitle").textContent = `编辑模型：${model.name}`;
  $("cancelEditModelBtn").classList.remove("hidden");
  syncProviderUI();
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
  document.querySelectorAll("[data-role-select]").forEach((sel) => {
    roles[sel.getAttribute("data-role-select")] = sel.value || "";
  });
  try {
    const res = await apiFetch("/api/roles", { method: "PUT", body: { roles } });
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
    auto_approve: $("sAutoApprove").checked,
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
    appState.monitorSnapshot = null;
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
    appState.monitorSnapshot = null;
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

async function switchWorkspace(ev) {
  ev.preventDefault();
  const dir = $("workspaceInput").value.trim();
  if (!dir) return;
  try {
    const res = await apiFetch("/api/workspace", { method: "PUT", body: { working_dir: dir } });
    $("workspaceModal").classList.add("hidden");
    appState.monitorSnapshot = null;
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
  appState.monitorSnapshot = null;
  renderBoardArea();
  renderUserMessage(isPlan ? `[规划] ${text}` : text);
  input.value = "";
  autoGrowPrompt();
  setRunning(true);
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

  $("timeline").addEventListener("scroll", updateScrollBottomButton);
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
  $("modelForm").addEventListener("submit", handleModelSubmit);
  $("cancelEditModelBtn").addEventListener("click", resetModelForm);
  $("rolesForm").addEventListener("submit", handleRolesSubmit);
  $("settingsForm").addEventListener("submit", handleSettingsSubmit);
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
