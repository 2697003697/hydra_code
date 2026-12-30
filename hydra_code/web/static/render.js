export function escapeHtml(raw) {
  return String(raw ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

export function renderSessionItem(item, { active = false, live = false, draft = false } = {}) {
  const label = escapeHtml(item.preview || item.session_id);
  const time = live ? "进行中" : (item.updated_at || "").slice(5, 16).replace("T", " ");
  const count = draft ? "未保存" : `${Number(item.message_count) || 0} 条`;
  const classes = `session-item${active ? " active" : ""}${live ? " is-running" : ""}`;
  const summary = `
    <span class="session-preview">
      ${live ? '<span class="particle-dot-mini" aria-hidden="true"></span>' : ""}
      <span class="session-preview-text">${label}</span>
    </span>
    <span class="session-meta">
      <span>${escapeHtml(item.mode || "")} · ${count}</span>
      <span>${escapeHtml(time)}</span>
    </span>`;
  if (draft) {
    return `<div class="${classes} is-draft" aria-current="true">${summary}</div>`;
  }

  const pinLabel = item.pinned ? "取消置顶" : "置顶会话";
  const deleteLabel = live ? "请先停止任务再删除会话" : "删除会话";
  return `
    <div class="${classes}" data-session-id="${escapeHtml(item.session_id)}">
      <button type="button" class="session-resume" data-session-action="resume"
        title="${label}" ${active ? 'aria-current="true"' : ""}>${summary}</button>
      <div class="session-actions">
        <button type="button" class="icon-btn session-pin" data-session-action="pin"
          title="${pinLabel}" aria-label="${pinLabel}「${label}」" aria-pressed="${Boolean(item.pinned)}">
          <svg aria-hidden="true" viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
            <path d="M8 3h8m-1 0v6l4 4v2H5v-2l4-4V3M12 15v6"/>
          </svg>
        </button>
        <button type="button" class="icon-btn session-delete" data-session-action="delete"
          title="${deleteLabel}" aria-label="${deleteLabel}「${label}」" ${live ? "disabled" : ""}>
          <svg aria-hidden="true" viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
            <path d="M3 6h18M9 6V3h6v3M5 6l1 14a1 1 0 0 0 1 1h10a1 1 0 0 0 1-1l1-14M10 10v7m4-7v7"/>
          </svg>
        </button>
      </div>
    </div>`;
}

export function renderModelTestResult(result) {
  // 连通性测试只在用户点击后执行，已保存的模型首次加载时没有结果。
  if (!result) return "";
  if (result.loading) {
    return '<div class="model-test-result loading">正在测试连通性...</div>';
  }
  if (!result.ok) {
    return `<div class="model-test-result fail">测试失败：${escapeHtml(result.error)}</div>`;
  }
  const preview = result.reply_preview ? ` · ${escapeHtml(result.reply_preview)}` : "";
  return `<div class="model-test-result ok">连通正常（${escapeHtml(result.latency_ms)}ms）${preview}</div>`;
}

function safeHref(escapedUrl) {
  const trimmed = String(escapedUrl || "").trim();
  if (/^https?:\/\//i.test(trimmed) && !trimmed.includes("\u0000")) {
    const normalized = trimmed.replace(/`/g, "%60");
    // 传入文本已完成 HTML 转义，仅在防御性发现原始危险字符时再次转义，避免 & 变成 &amp;amp;
    return /["'<>]/.test(normalized) ? escapeHtml(normalized) : normalized;
  }
  return "";
}

function extractCodeSpans(escaped, codeSpans) {
  let out = "";
  let i = 0;
  while (i < escaped.length) {
    if (escaped[i] === "`" && !isEscapedAt(escaped, i)) {
      let tickLen = 1;
      while (i + tickLen < escaped.length && escaped[i + tickLen] === "`") {
        tickLen += 1;
      }
      const lineEnd = escaped.indexOf("\n", i + tickLen);
      const searchEnd = lineEnd === -1 ? escaped.length : lineEnd;
      let j = i + tickLen;
      let closePos = -1;
      while (j < searchEnd) {
        if (escaped[j] === "`") {
          let runLen = 1;
          while (j + runLen < searchEnd && escaped[j + runLen] === "`") {
            runLen += 1;
          }
          if (runLen === tickLen) {
            closePos = j;
            break;
          }
          j += runLen;
          continue;
        }
        j += 1;
      }
      if (closePos !== -1) {
        const idx = codeSpans.length;
        codeSpans.push({
          html: `<code>${escaped.slice(i + tickLen, closePos)}</code>`,
          raw: escaped.slice(i, closePos + tickLen),
        });
        out += `\u0000CODE${idx}\u0000`;
        i = closePos + tickLen;
        continue;
      }
      out += escaped.slice(i, i + tickLen);
      i += tickLen;
      continue;
    }
    out += escaped[i];
    i += 1;
  }
  return out;
}

function replaceLinks(text, restoreEscaped, linkOpenTags) {
  let out = "";
  let i = 0;
  while (i < text.length) {
    if (text[i] === "[") {
      let closeBracket = -1;
      for (let j = i + 1; j < text.length; j += 1) {
        const ch = text[j];
        if (ch === "\n") break;
        if (ch === "[") {
          closeBracket = -1;
          break;
        }
        if (ch === "]") {
          closeBracket = j;
          break;
        }
      }
      if (closeBracket > i + 1 && text[closeBracket + 1] === "(") {
        let parenDepth = 0;
        let urlEnd = -1;
        for (let k = closeBracket + 2; k < text.length; k += 1) {
          const ch = text[k];
          if (/\s/.test(ch)) break;
          if (ch === "(") {
            parenDepth += 1;
            continue;
          }
          if (ch === ")") {
            if (parenDepth === 0) {
              urlEnd = k;
              break;
            }
            parenDepth -= 1;
          }
        }
        if (urlEnd > closeBracket + 2) {
          const label = text.slice(i + 1, closeBracket);
          const rawUrl = text.slice(closeBracket + 2, urlEnd);
          const restoredUrl = restoreEscaped(rawUrl);
          const href = safeHref(restoredUrl);
          if (!href) {
            // 仅拦危险协议，普通文本如 arr[0](x) 原样保留
            if (/^(?:javascript|vbscript|data):/i.test(restoredUrl.trim())) {
              out += label;
            } else {
              out += text.slice(i, urlEnd + 1);
            }
          } else {
            const idx = linkOpenTags.length;
            linkOpenTags.push(`<a href="${href}" target="_blank" rel="noopener noreferrer">`);
            out += `\u0000LINK${idx}\u0000${label}</a>`;
          }
          i = urlEnd + 1;
          continue;
        }
      }
    }
    out += text[i];
    i += 1;
  }
  return out;
}

function formatInline(escaped) {
  const codeSpans = [];
  const escapedChars = [];
  const linkOpenTags = [];
  let text = extractCodeSpans(escaped, codeSpans);

  const restoreEscaped = (s) =>
    s.replace(/\u0000(ESC|CODE)(\d+)\u0000/g, (_, kind, i) => {
      const idx = Number(i);
      if (kind === "CODE") return codeSpans[idx]?.raw || "";
      return escapedChars[idx] || "";
    });

  // 仅转义行内语法字符，避免误伤 Windows 路径里的反斜杠与点号/下划线
  text = text.replace(/\\([\\`*~\[\]()])/g, (_, ch) => {
    const idx = escapedChars.length;
    escapedChars.push(ch);
    return `\u0000ESC${idx}\u0000`;
  });

  text = replaceLinks(text, restoreEscaped, linkOpenTags);
  text = text.replace(/\*\*([^\s*\n](?:[^*\n]*[^\s*\n])?)\*\*/g, "<strong>$1</strong>");
  text = text.replace(/~~([^\s~\n](?:[^~\n]*[^\s~\n])?)~~/g, "<del>$1</del>");
  text = text.replace(/(^|[^*])\*([^\s*\n](?:[^*\n]*[^\s*\n])?)\*/g, "$1<em>$2</em>");

  return text.replace(/\u0000(CODE|ESC|LINK)(\d+)\u0000/g, (_, kind, i) => {
    const idx = Number(i);
    if (kind === "CODE") return codeSpans[idx]?.html || "";
    if (kind === "LINK") return linkOpenTags[idx] || "";
    return escapedChars[idx] || "";
  });
}

function isEscapedAt(text, idx) {
  let backslashes = 0;
  for (let i = idx - 1; i >= 0 && text[i] === "\\"; i -= 1) {
    backslashes += 1;
  }
  return backslashes % 2 === 1;
}

function splitTableCells(line) {
  let s = String(line ?? "").trim();
  if (s.startsWith("|")) s = s.slice(1);
  if (s.endsWith("|") && !isEscapedAt(s, s.length - 1)) s = s.slice(0, -1);

  const cells = [];
  let cur = "";
  let codeTickLen = 0;
  for (let i = 0; i < s.length; i += 1) {
    const ch = s[i];
    if (ch === "`") {
      if (codeTickLen === 0) {
        if (!isEscapedAt(s, i)) {
          let runLen = 1;
          while (i + runLen < s.length && s[i + runLen] === "`") runLen += 1;
          codeTickLen = runLen;
          cur += s.slice(i, i + runLen);
          i += runLen - 1;
          continue;
        }
      } else {
        // 代码跨度内反斜杠按字面处理，闭合反引号不检查转义
        let runLen = 1;
        while (i + runLen < s.length && s[i + runLen] === "`") runLen += 1;
        cur += s.slice(i, i + runLen);
        if (runLen === codeTickLen) {
          codeTickLen = 0;
        }
        i += runLen - 1;
        continue;
      }
    }
    if (ch === "|" && codeTickLen === 0) {
      if (isEscapedAt(s, i)) {
        cur = cur.slice(0, -1) + "|";
        continue;
      }
      cells.push(cur.trim());
      cur = "";
      continue;
    }
    cur += ch;
  }
  cells.push(cur.trim());
  return cells;
}

function isTableSeparatorLine(line) {
  const s = String(line ?? "").trim();
  if (!s || !s.includes("|")) return false;
  const cells = splitTableCells(s);
  if (!cells.length) return false;
  return cells.every((cell) => /^:?-{1,}:?$/.test(cell));
}

function parseTableAlignments(sepLine) {
  return splitTableCells(sepLine).map((cell) => {
    const c = cell.trim();
    const left = c.startsWith(":");
    const right = c.endsWith(":");
    if (left && right) return "center";
    if (right) return "right";
    if (left) return "left";
    return "";
  });
}

function renderTableBlock(lines) {
  const headerCells = splitTableCells(lines[0]);
  const aligns = parseTableAlignments(lines[1]);
  const colCount = Math.max(headerCells.length, aligns.length);
  const alignAttr = (idx) => (aligns[idx] ? ` style="text-align:${aligns[idx]}"` : "");

  const ths = [];
  for (let i = 0; i < colCount; i += 1) {
    ths.push(`<th${alignAttr(i)}>${formatInline(escapeHtml(headerCells[i] ?? ""))}</th>`);
  }

  const trs = [];
  for (let r = 2; r < lines.length; r += 1) {
    const rowCells = splitTableCells(lines[r]);
    const tds = [];
    for (let i = 0; i < colCount; i += 1) {
      tds.push(`<td${alignAttr(i)}>${formatInline(escapeHtml(rowCells[i] ?? ""))}</td>`);
    }
    trs.push(`<tr>${tds.join("")}</tr>`);
  }

  return `<div class="table-wrap"><table class="md-table"><thead><tr>${ths.join("")}</tr></thead><tbody>${trs.join("")}</tbody></table></div>`;
}

const FENCE_BACKTICK_OPEN_RE = /^\s*(`{3,})([^`\n]*)$/;
const FENCE_TILDE_OPEN_RE = /^\s*(~{3,})([^\n]*)$/;
const HEADING_RE = /^\s{0,3}(#{1,6})\s+(.*)$/;
const HR_RE = /^\s*([-*_])\1{2,}\s*$/;
const QUOTE_RE = /^\s*>\s?(.*)$/;
const UL_RE = /^\s*[-*+]\s+(.*)$/;
const OL_RE = /^\s*\d+\.\s+(.*)$/;

function matchFenceOpen(line) {
  const m = line.match(FENCE_BACKTICK_OPEN_RE) || line.match(FENCE_TILDE_OPEN_RE);
  if (!m) return null;
  const marker = m[1];
  const info = (m[2] || "").trim();
  return {
    fenceChar: marker[0],
    fenceLen: marker.length,
    info,
    lang: info ? info.split(/\s+/)[0] : "",
  };
}

function isBlockStarter(lines, idx) {
  const line = lines[idx];
  if (matchFenceOpen(line)) return true;
  if (HEADING_RE.test(line)) return true;
  if (HR_RE.test(line)) return true;
  if (QUOTE_RE.test(line)) return true;
  if (UL_RE.test(line) || OL_RE.test(line)) return true;
  if (line.includes("|") && idx + 1 < lines.length && isTableSeparatorLine(lines[idx + 1])) return true;
  return false;
}

export function splitMarkdownBlocks(source) {
  const raw = String(source ?? "").replace(/\r\n?/g, "\n");
  if (!raw.trim()) return [];

  const lines = raw.split("\n");
  const blocks = [];
  let i = 0;

  while (i < lines.length) {
    const line = lines[i];
    if (!line.trim()) {
      i += 1;
      continue;
    }

    const fence = matchFenceOpen(line);
    if (fence) {
      const closeRe = new RegExp(`^\\s*${fence.fenceChar}{${fence.fenceLen},}\\s*$`);
      const chunk = [line];
      i += 1;
      // 兼容流式尚未闭合的围栏代码块，避免闭合前退化为普通段落
      while (i < lines.length) {
        chunk.push(lines[i]);
        if (closeRe.test(lines[i])) {
          i += 1;
          break;
        }
        i += 1;
      }
      blocks.push(chunk.join("\n"));
      continue;
    }

    if (HEADING_RE.test(line) || HR_RE.test(line)) {
      blocks.push(line);
      i += 1;
      continue;
    }

    if (line.includes("|") && i + 1 < lines.length && isTableSeparatorLine(lines[i + 1])) {
      const chunk = [line, lines[i + 1]];
      i += 2;
      while (
        i < lines.length
        && lines[i].trim()
        && lines[i].includes("|")
        && !matchFenceOpen(lines[i])
        && !HEADING_RE.test(lines[i])
      ) {
        chunk.push(lines[i]);
        i += 1;
      }
      blocks.push(chunk.join("\n"));
      continue;
    }

    if (QUOTE_RE.test(line)) {
      const chunk = [];
      while (i < lines.length && QUOTE_RE.test(lines[i])) {
        chunk.push(lines[i]);
        i += 1;
      }
      blocks.push(chunk.join("\n"));
      continue;
    }

    const isUl = UL_RE.test(line);
    const isOl = OL_RE.test(line);
    if (isUl || isOl) {
      const sameListRe = isUl ? UL_RE : OL_RE;
      const chunk = [];
      while (i < lines.length) {
        const cur = lines[i];
        if (sameListRe.test(cur)) {
          chunk.push(cur);
          i += 1;
          continue;
        }
        if (chunk.length && cur.trim() && /^\s{2,}/.test(cur)) {
          chunk.push(cur);
          i += 1;
          continue;
        }
        break;
      }
      blocks.push(chunk.join("\n"));
      continue;
    }

    const chunk = [line];
    i += 1;
    while (i < lines.length && lines[i].trim() && !isBlockStarter(lines, i)) {
      chunk.push(lines[i]);
      i += 1;
    }
    blocks.push(chunk.join("\n"));
  }

  return blocks;
}

function renderListItem(text) {
  const taskMatch = text.match(/^\[([ xX])\]\s+(.*)$/);
  if (taskMatch) {
    const checked = taskMatch[1].toLowerCase() === "x";
    return `<li><input type="checkbox" class="task-check" disabled${checked ? " checked" : ""}>${formatInline(escapeHtml(taskMatch[2]))}</li>`;
  }
  return `<li>${formatInline(escapeHtml(text))}</li>`;
}

export function renderMarkdownBlock(blockText) {
  const raw = String(blockText ?? "");
  if (!raw.trim()) return "";
  const lines = raw.split("\n");

  const fence = matchFenceOpen(lines[0]);
  if (fence) {
    const closeRe = new RegExp(`^\\s*${fence.fenceChar}{${fence.fenceLen},}\\s*$`);
    const bodyLines = lines.slice(1);
    if (bodyLines.length && closeRe.test(bodyLines[bodyLines.length - 1])) {
      bodyLines.pop();
    }
    const safeLang = escapeHtml(fence.info || "code");
    const safeCode = escapeHtml(bodyLines.join("\n"));
    return `<div class="code-block"><div class="code-head"><span>${safeLang}</span><button type="button" class="copy-code-btn" data-copy-code="1">复制</button></div><pre><code>${safeCode}</code></pre></div>`;
  }

  if (lines.length === 1) {
    const heading = lines[0].match(HEADING_RE);
    if (heading) {
      const level = heading[1].length;
      return `<h${level}>${formatInline(escapeHtml(heading[2]))}</h${level}>`;
    }
    if (HR_RE.test(lines[0])) {
      return "<hr>";
    }
  }

  if (lines.length >= 2 && lines[0].includes("|") && isTableSeparatorLine(lines[1])) {
    return renderTableBlock(lines);
  }

  if (lines.every((l) => QUOTE_RE.test(l))) {
    const inner = lines.map((l) => formatInline(escapeHtml(l.match(QUOTE_RE)[1]))).join("<br>");
    return `<blockquote>${inner}</blockquote>`;
  }

  const isUl = UL_RE.test(lines[0]);
  const isOl = OL_RE.test(lines[0]);
  if (isUl || isOl) {
    const itemRe = isUl ? UL_RE : OL_RE;
    const tag = isUl ? "ul" : "ol";
    const items = [];
    for (const l of lines) {
      const m = l.match(itemRe);
      if (m) {
        items.push(renderListItem(m[1]));
      } else if (items.length) {
        const prev = items.pop().slice(0, -5);
        items.push(`${prev}<br>${formatInline(escapeHtml(l.trim()))}</li>`);
      }
    }
    return `<${tag}>${items.join("")}</${tag}>`;
  }

  return `<p>${lines.map((l) => formatInline(escapeHtml(l))).join("<br>")}</p>`;
}

export function renderMarkdown(source) {
  return splitMarkdownBlocks(source).map(renderMarkdownBlock).join("");
}

export function renderDiffLines(lines) {
  if (!Array.isArray(lines) || !lines.length) {
    return `<div class="diff-line diff-dim">（无文本差异）</div>`;
  }
  return lines
    .map((entry) => {
      if (entry && typeof entry === "object") {
        const style = entry.style || "dim";
        const cls = ["green", "red", "cyan", "dim"].includes(style) ? `diff-${style}` : "diff-dim";
        return `<div class="diff-line ${cls}">${escapeHtml(entry.text || "")}</div>`;
      }
      const text = String(entry ?? "");
      let cls = "diff-dim";
      if (text.startsWith("+++") || text.startsWith("---")) cls = "diff-dim";
      else if (text.startsWith("+")) cls = "diff-green";
      else if (text.startsWith("-")) cls = "diff-red";
      else if (text.startsWith("@@")) cls = "diff-cyan";
      return `<div class="diff-line ${cls}">${escapeHtml(text)}</div>`;
    })
    .join("");
}

export function formatNumber(n) {
  const num = Number(n || 0);
  return Number.isFinite(num) ? num.toLocaleString("zh-CN") : "0";
}

export function formatCost(costMap) {
  if (!costMap || typeof costMap !== "object") return "";
  const entries = Object.entries(costMap);
  if (!entries.length) return "";
  return entries
    .sort(([a], [b]) => a.localeCompare(b))
    .map(([cur, val]) => `${cur} ${Number(val || 0).toFixed(4)}`)
    .join(" + ");
}

const LOG_CATEGORY_LABELS = {
  routing: "路由",
  llm: "模型",
  leader: "Leader",
  worker: "Worker",
  tool: "工具",
  system: "系统",
};

const LOG_LEVEL_LABELS = {
  debug: "DBG",
  info: "INF",
  warn: "WRN",
  error: "ERR",
};

export function formatLogTimestamp(ts) {
  const numeric = Number(ts);
  const date = Number.isFinite(numeric) && numeric > 0
    ? new Date(numeric < 1e12 ? numeric * 1000 : numeric)
    : new Date();
  const hh = String(date.getHours()).padStart(2, "0");
  const mm = String(date.getMinutes()).padStart(2, "0");
  const ss = String(date.getSeconds()).padStart(2, "0");
  const ms = String(date.getMilliseconds()).padStart(3, "0");
  return `${hh}:${mm}:${ss}.${ms}`;
}

export function filterLogEntries(entries, { level = "all", category = "all", query = "" } = {}) {
  if (!Array.isArray(entries) || !entries.length) return [];
  const normLevel = String(level || "all").toLowerCase();
  const normCat = String(category || "all").toLowerCase();
  const needle = String(query || "").trim().toLowerCase();
  return entries.filter((entry) => {
    if (!entry || typeof entry !== "object") return false;
    const entryLevel = String(entry.level || "info").toLowerCase();
    const entryCat = String(entry.category || "system").toLowerCase();
    if (normLevel !== "all" && entryLevel !== normLevel) return false;
    if (normCat !== "all" && entryCat !== normCat) return false;
    if (needle) {
      const haystack = [
        entry.message,
        entry.detail,
        entry.role,
        entry.task_id,
        entryCat,
        LOG_CATEGORY_LABELS[entryCat] || "",
      ]
        .join(" ")
        .toLowerCase();
      if (!haystack.includes(needle)) return false;
    }
    return true;
  });
}

export function renderLogEntry(entry) {
  const item = entry && typeof entry === "object" ? entry : {};
  const level = ["debug", "info", "warn", "error"].includes(String(item.level || "").toLowerCase())
    ? String(item.level).toLowerCase()
    : "info";
  const category = String(item.category || "system").toLowerCase();
  const catLabel = LOG_CATEGORY_LABELS[category] || category;
  const roleHtml = item.role
    ? `<span class="log-tag log-tag-role">${escapeHtml(item.role)}</span>`
    : "";
  const taskHtml = item.task_id
    ? `<span class="log-tag log-tag-task">${escapeHtml(item.task_id)}</span>`
    : "";
  const detailText = String(item.detail || "").trim();
  const detailHtml = detailText
    ? `<details class="log-detail"${level === "error" ? " open" : ""}><summary>详情</summary><pre>${escapeHtml(detailText)}</pre></details>`
    : "";
  return `<div class="log-entry log-${level}" data-log-id="${escapeHtml(item.id ?? "")}">
    <div class="log-meta">
      <span class="log-time">${escapeHtml(formatLogTimestamp(item.ts))}</span>
      <span class="log-level-tag">${LOG_LEVEL_LABELS[level]}</span>
      <span class="log-tag log-tag-cat">${escapeHtml(catLabel)}</span>
      ${roleHtml}
      ${taskHtml}
    </div>
    <div class="log-msg">${escapeHtml(item.message || "")}</div>
    ${detailHtml}
  </div>`;
}

export function formatLogsAsText(entries) {
  if (!Array.isArray(entries) || !entries.length) return "";
  return entries
    .map((entry) => {
      const item = entry && typeof entry === "object" ? entry : {};
      const level = String(item.level || "info").toUpperCase();
      const cat = String(item.category || "system");
      const scope = [item.role, item.task_id].filter(Boolean).join("/");
      const head = `[${formatLogTimestamp(item.ts)}] [${level}] [${cat}${scope ? `:${scope}` : ""}] ${item.message || ""}`;
      const detail = String(item.detail || "").trim();
      return detail ? `${head}\n  ${detail.replace(/\n/g, "\n  ")}` : head;
    })
    .join("\n");
}
