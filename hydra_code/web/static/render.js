export function escapeHtml(raw) {
  return String(raw ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function safeHref(url) {
  const trimmed = String(url || "").trim();
  if (/^https?:\/\//i.test(trimmed)) {
    return escapeHtml(trimmed);
  }
  return "";
}

function formatInline(escaped) {
  const codeSpans = [];
  let text = escaped.replace(/`([^`\n]+)`/g, (_, code) => {
    const idx = codeSpans.length;
    codeSpans.push(`<code>${code}</code>`);
    return `\u0000CODE${idx}\u0000`;
  });

  text = text.replace(/\[([^\]]+)\]\(([^)\s]+)\)/g, (_, label, url) => {
    const href = safeHref(url);
    if (!href) return label;
    return `<a href="${href}" target="_blank" rel="noopener noreferrer">${label}</a>`;
  });
  text = text.replace(/\*\*([^*\n]+)\*\*/g, "<strong>$1</strong>");
  text = text.replace(/~~([^~\n]+)~~/g, "<del>$1</del>");
  text = text.replace(/(^|[^*])\*([^*\n]+)\*/g, "$1<em>$2</em>");

  return text.replace(/\u0000CODE(\d+)\u0000/g, (_, i) => codeSpans[Number(i)] || "");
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
  let inCode = false;
  for (let i = 0; i < s.length; i += 1) {
    const ch = s[i];
    if (ch === "\\" && i + 1 < s.length && s[i + 1] === "|" && !inCode) {
      cur += "|";
      i += 1;
      continue;
    }
    if (ch === "`" && !isEscapedAt(s, i)) {
      inCode = !inCode;
      cur += ch;
      continue;
    }
    if (ch === "|" && !inCode) {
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

const FENCE_OPEN_RE = /^\s*(`{3,}|~{3,})([a-zA-Z0-9_+-]*)\s*$/;
const HEADING_RE = /^\s{0,3}(#{1,6})\s+(.*)$/;
const HR_RE = /^\s*([-*_])\1{2,}\s*$/;
const QUOTE_RE = /^\s*>\s?(.*)$/;
const UL_RE = /^\s*[-*+]\s+(.*)$/;
const OL_RE = /^\s*\d+\.\s+(.*)$/;

function isBlockStarter(lines, idx) {
  const line = lines[idx];
  if (FENCE_OPEN_RE.test(line)) return true;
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

    const fenceMatch = line.match(FENCE_OPEN_RE);
    if (fenceMatch) {
      const marker = fenceMatch[1];
      const fenceChar = marker[0];
      const fenceLen = marker.length;
      const closeRe = new RegExp(`^\\s*${fenceChar}{${fenceLen},}\\s*$`);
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
        && !FENCE_OPEN_RE.test(lines[i])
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

  const fenceMatch = lines[0].match(FENCE_OPEN_RE);
  if (fenceMatch) {
    const marker = fenceMatch[1];
    const fenceChar = marker[0];
    const closeRe = new RegExp(`^\\s*${fenceChar}{${marker.length},}\\s*$`);
    const bodyLines = lines.slice(1);
    if (bodyLines.length && closeRe.test(bodyLines[bodyLines.length - 1])) {
      bodyLines.pop();
    }
    const safeLang = escapeHtml(fenceMatch[2] || "code");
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
