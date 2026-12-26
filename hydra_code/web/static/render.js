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
  text = text.replace(/(^|[^*])\*([^*\n]+)\*/g, "$1<em>$2</em>");

  return text.replace(/\u0000CODE(\d+)\u0000/g, (_, i) => codeSpans[Number(i)] || "");
}

export function renderMarkdown(source) {
  const raw = String(source ?? "").replace(/\r\n/g, "\n");
  if (!raw.trim()) return "";

  // 先提取围栏代码块避免行内正则破坏代码内容
  const blocks = [];
  const placeholderText = raw.replace(/```([a-zA-Z0-9_+-]*)\n?([\s\S]*?)```/g, (_, lang, code) => {
    const idx = blocks.length;
    const safeLang = escapeHtml(lang || "code");
    const safeCode = escapeHtml(code.replace(/\n$/, ""));
    blocks.push(
      `<div class="code-block"><div class="code-head"><span>${safeLang}</span><button type="button" class="copy-code-btn" data-copy-code="1">复制</button></div><pre><code>${safeCode}</code></pre></div>`
    );
    return `\n\u0000BLOCK${idx}\u0000\n`;
  });

  const lines = placeholderText.split("\n");
  const out = [];
  let paragraph = [];
  let listType = null;

  const flushParagraph = () => {
    if (!paragraph.length) return;
    out.push(`<p>${paragraph.map(formatInline).join("<br>")}</p>`);
    paragraph = [];
  };

  const closeList = () => {
    if (!listType) return;
    out.push(`</${listType}>`);
    listType = null;
  };

  for (const line of lines) {
    const blockMatch = line.match(/^\u0000BLOCK(\d+)\u0000$/);
    if (blockMatch) {
      flushParagraph();
      closeList();
      out.push(blocks[Number(blockMatch[1])] || "");
      continue;
    }

    if (!line.trim()) {
      flushParagraph();
      closeList();
      continue;
    }

    const heading = line.match(/^(#{1,4})\s+(.*)$/);
    if (heading) {
      flushParagraph();
      closeList();
      const level = heading[1].length;
      out.push(`<h${level}>${formatInline(escapeHtml(heading[2]))}</h${level}>`);
      continue;
    }

    if (/^\s*([-*_])\1{2,}\s*$/.test(line)) {
      flushParagraph();
      closeList();
      out.push("<hr>");
      continue;
    }

    const quote = line.match(/^>\s?(.*)$/);
    if (quote) {
      flushParagraph();
      closeList();
      out.push(`<blockquote>${formatInline(escapeHtml(quote[1]))}</blockquote>`);
      continue;
    }

    const ul = line.match(/^\s*[-*]\s+(.*)$/);
    if (ul) {
      flushParagraph();
      if (listType !== "ul") {
        closeList();
        out.push("<ul>");
        listType = "ul";
      }
      out.push(`<li>${formatInline(escapeHtml(ul[1]))}</li>`);
      continue;
    }

    const ol = line.match(/^\s*\d+\.\s+(.*)$/);
    if (ol) {
      flushParagraph();
      if (listType !== "ol") {
        closeList();
        out.push("<ol>");
        listType = "ol";
      }
      out.push(`<li>${formatInline(escapeHtml(ol[1]))}</li>`);
      continue;
    }

    closeList();
    paragraph.push(escapeHtml(line));
  }

  flushParagraph();
  closeList();
  return out.join("");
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
