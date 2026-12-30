import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

import {
  extractToolTarget,
  matchAtMention,
  modelCredentialFields,
  needsFallbackFinalResponse,
  pairStoredToolResults,
  parseStoredUserMessage,
  resolveStoredToolCall,
} from "../hydra_code/web/static/projection.js";
import {
  filterLogEntries,
  formatLogsAsText,
  formatLogTimestamp,
  renderLogEntry,
  renderMarkdown,
  renderModelTestResult,
  renderSessionItem,
} from "../hydra_code/web/static/render.js";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const STATIC_DIR = path.resolve(__dirname, "../hydra_code/web/static");

function lum(hex) {
  const channels = [1, 3, 5].map((i) => parseInt(hex.slice(i, i + 2), 16) / 255);
  const lin = channels.map((v) => (v <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4));
  return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2];
}

function blendHex(fg, bg, alpha) {
  const rgb = (h) => [1, 3, 5].map((i) => parseInt(h.slice(i, i + 2), 16));
  const f = rgb(fg);
  const b = rgb(bg);
  const mixed = f.map((v, idx) => Math.round(v * alpha + b[idx] * (1 - alpha)));
  return `#${mixed.map((v) => v.toString(16).padStart(2, "0")).join("").toUpperCase()}`;
}

function contrastRatio(a, b) {
  const [l1, l2] = [lum(a), lum(b)].sort((x, y) => y - x);
  return (l1 + 0.05) / (l2 + 0.05);
}

function parseCssVars(block) {
  const vars = {};
  for (const m of block.matchAll(/(--[a-z0-9-]+):\s*(#[0-9a-fA-F]{6})\s*;/g)) {
    vars[m[1]] = m[2].toUpperCase();
  }
  return vars;
}

test("parseStoredUserMessage splits attachments and detects plan execution prompts", () => {
  const withAttachments = [
    "请检查 @app.py 和 @src",
    "",
    "<attached_context>",
    '<file path="app.py">',
    "print('hello')",
    "</file>",
    "",
    '<directory path="src">',
    "main.py",
    "utils/",
    "</directory>",
    "</attached_context>",
  ].join("\n");

  const parsed = parseStoredUserMessage(withAttachments);
  assert.equal(parsed.kind, "user");
  assert.equal(parsed.text, "请检查 @app.py 和 @src");
  assert.equal(parsed.attachments.length, 2);
  assert.deepEqual(parsed.attachments[0], {
    kind: "file",
    path: "app.py",
    content: "print('hello')",
  });
  assert.deepEqual(parsed.attachments[1], {
    kind: "directory",
    path: "src",
    content: "main.py\nutils/",
  });

  const planExec = "重构登录模块\n\n请严格按以下已批准方案执行并完成验证：\n## 方案\n1. 拆分 auth.py";
  const parsedPlan = parseStoredUserMessage(planExec);
  assert.equal(parsedPlan.kind, "plan_exec");
  assert.equal(parsedPlan.requirement, "重构登录模块");
  assert.equal(parsedPlan.planText, "## 方案\n1. 拆分 auth.py");
  assert.equal(parsedPlan.attachments.length, 0);

  const withLiteralClosingTags = [
    "请解释 <attached_context> 的格式，并查看 @notes.md 和 @dir",
    "",
    "<attached_context>",
    '<file path="notes.md">',
    "行内包含 </file> 标签",
    "</file>",
    "以及 </attached_context> 字面文本",
    "</file>",
    "",
    '<directory path="dir">',
    "sub/</directory>",
    "</directory>",
    "keep.txt",
    "</directory>",
    "</attached_context>",
  ].join("\n");
  const parsedClosing = parseStoredUserMessage(withLiteralClosingTags);
  assert.equal(parsedClosing.kind, "user");
  assert.equal(parsedClosing.text, "请解释 <attached_context> 的格式，并查看 @notes.md 和 @dir");
  assert.equal(parsedClosing.attachments.length, 2);
  assert.deepEqual(parsedClosing.attachments[0], {
    kind: "file",
    path: "notes.md",
    content: "行内包含 </file> 标签\n</file>\n以及 </attached_context> 字面文本",
  });
  assert.deepEqual(parsedClosing.attachments[1], {
    kind: "directory",
    path: "dir",
    content: "sub/</directory>\n</directory>\nkeep.txt",
  });

  const singleLiteralTag = [
    "查看 @end.xml",
    "",
    "<attached_context>",
    '<file path="end.xml">',
    "</file>",
    "</file>",
    "</attached_context>",
  ].join("\n");
  const parsedSingle = parseStoredUserMessage(singleLiteralTag);
  assert.equal(parsedSingle.text, "查看 @end.xml");
  assert.deepEqual(parsedSingle.attachments, [
    { kind: "file", path: "end.xml", content: "</file>" },
  ]);

  const proseOnly = "说明一下 <attached_context> 的结构";
  assert.deepEqual(parseStoredUserMessage(proseOnly), {
    kind: "user",
    text: proseOnly,
    attachments: [],
  });
});

test("pairStoredToolResults prefers structured tool_success and avoids false positives on legacy logs", () => {
  const messages = [
    {
      role: "assistant",
      content: "",
      tool_calls: [
        { id: "c_ok_log", name: "read_file", arguments: { file_path: "error.log" } },
        { id: "c_ok_cancel_text", name: "run_command", arguments: { command: "stop_all" } },
        { id: "c_denied", name: "write_file", arguments: { file_path: "app.py" } },
        { id: "c_err", name: "run_command", arguments: { command: "pytest" } },
        { id: "c_legacy_log", name: "read_file", arguments: { file_path: "old.log" } },
        { id: "c_legacy_denied", name: "write_file", arguments: { file_path: "secret.py" } },
        { id: "c_missing", name: "search_code", arguments: { pattern: "foo" } },
      ],
    },
    { role: "tool", tool_call_id: "c_ok_log", content: "Error: simulated line inside a log file", tool_success: true },
    { role: "tool", tool_call_id: "c_ok_cancel_text", content: "已取消 0 个后台任务，全部正常", tool_success: true },
    { role: "tool", tool_call_id: "c_denied", content: "Error: Tool execution denied by user. Do not retry.", tool_success: false },
    { role: "tool", tool_call_id: "c_err", content: "Error: command failed with exit code 1", tool_success: false },
    { role: "tool", tool_call_id: "c_legacy_log", content: "Error: simulated legacy log output" },
    { role: "tool", tool_call_id: "c_legacy_denied", content: "Error: Tool execution denied by user. Do not retry." },
  ];

  const map = pairStoredToolResults(messages);
  assert.deepEqual(resolveStoredToolCall(messages[0].tool_calls[0], map), {
    name: "read_file",
    target: "error.log",
    status: "ok",
    summary: "",
  });
  assert.deepEqual(resolveStoredToolCall(messages[0].tool_calls[1], map), {
    name: "run_command",
    target: "stop_all",
    status: "ok",
    summary: "",
  });
  const denied = resolveStoredToolCall(messages[0].tool_calls[2], map);
  assert.equal(denied.status, "fail");
  assert.equal(denied.target, "app.py");
  assert.match(denied.summary, /denied by user/i);

  const err = resolveStoredToolCall(messages[0].tool_calls[3], map);
  assert.equal(err.status, "fail");
  assert.equal(err.target, "pytest");
  assert.match(err.summary, /exit code 1/);

  assert.equal(resolveStoredToolCall(messages[0].tool_calls[4], map).status, "neutral");
  assert.equal(resolveStoredToolCall(messages[0].tool_calls[5], map).status, "fail");
  const missing = resolveStoredToolCall(messages[0].tool_calls[6], map);
  assert.equal(missing.status, "neutral");
  assert.equal(missing.target, "foo");
  assert.equal(extractToolTarget("move_file", { source: "a.txt", destination: "b.txt" }), "a.txt");
});

test("matchAtMention respects word boundaries and cursor position", () => {
  assert.deepEqual(matchAtMention("看看 @src/ap", 10), {
    startPos: 3,
    endPos: 10,
    prefix: "src/ap",
  });
  assert.deepEqual(matchAtMention("请检查，@src", 8), {
    startPos: 4,
    endPos: 8,
    prefix: "src",
  });
  assert.deepEqual(matchAtMention("请看（@app", 7), {
    startPos: 3,
    endPos: 7,
    prefix: "app",
  });
  assert.deepEqual(matchAtMention("真的吗？@src", 8), {
    startPos: 4,
    endPos: 8,
    prefix: "src",
  });
  assert.deepEqual(matchAtMention("完成！@a.py", 8), {
    startPos: 3,
    endPos: 8,
    prefix: "a.py",
  });
  assert.deepEqual(matchAtMention("注意：@", 4), {
    startPos: 3,
    endPos: 4,
    prefix: "",
  });
  assert.deepEqual(matchAtMention("check,@src", 10), {
    startPos: 6,
    endPos: 10,
    prefix: "src",
  });
  assert.equal(matchAtMention("请检查，@src，然后", 11), null);
  assert.equal(matchAtMention("请检查@src", 7), null);
  assert.equal(matchAtMention("user@example.com", 16), null);
  assert.equal(matchAtMention("看看 @src/ap 之后", 13), null);
  assert.deepEqual(matchAtMention("@note", 5), {
    startPos: 0,
    endPos: 5,
    prefix: "note",
  });
});

test("renderMarkdown honors backslash escapes without breaking code spans or Windows paths", () => {
  assert.equal(renderMarkdown("\\*literal*"), "<p>*literal*</p>");
  assert.equal(renderMarkdown("\\*\\*bold\\*\\*"), "<p>**bold**</p>");
  assert.equal(renderMarkdown("\\~\\~strike\\~\\~"), "<p>~~strike~~</p>");
  assert.equal(renderMarkdown("\\*a* *b*"), "<p>*a* <em>b</em></p>");
  assert.equal(renderMarkdown("\\*\\*a** **b**"), "<p>**a** <strong>b</strong></p>");
  assert.equal(renderMarkdown("\\~\\~a~~ ~~b~~"), "<p>~~a~~ <del>b</del></p>");
  assert.equal(renderMarkdown("\\\\*italic*"), "<p>\\<em>italic</em></p>");
  assert.equal(renderMarkdown("\\\\\\*literal*"), "<p>\\*literal*</p>");
  assert.equal(renderMarkdown("\\`not code\\`"), "<p>`not code`</p>");
  assert.equal(renderMarkdown("`\\*code*`"), "<p><code>\\*code*</code></p>");
  assert.equal(renderMarkdown("`a\\`"), "<p><code>a\\</code></p>");
  assert.equal(renderMarkdown("\\\\`code`"), "<p>\\<code>code</code></p>");
  assert.equal(
    renderMarkdown("\\[text](https://example.com)"),
    "<p>[text](https://example.com)</p>"
  );
  assert.equal(
    renderMarkdown(".\\.venv\\Scripts\\python.exe hydra_code\\__init__.py C:\\Users\\name\\app.py"),
    "<p>.\\.venv\\Scripts\\python.exe hydra_code\\__init__.py C:\\Users\\name\\app.py</p>"
  );
  assert.equal(
    renderMarkdown("**粗体** *斜体* ~~删除~~"),
    "<p><strong>粗体</strong> <em>斜体</em> <del>删除</del></p>"
  );
  assert.match(
    renderMarkdown("| 列A | 列B |\n|---|---|\n| \\*原样* | **加粗** |"),
    /<table class="md-table">[\s\S]*<td>\*原样\*<\/td><td><strong>加粗<\/strong><\/td>/
  );
  assert.equal(
    renderMarkdown("[q](https://example.com?a=1&b=2)"),
    '<p><a href="https://example.com?a=1&amp;b=2" target="_blank" rel="noopener noreferrer">q</a></p>'
  );
  assert.equal(
    renderMarkdown("[a](https://example.com/x*1) and [b](https://example.com/y*2)"),
    '<p><a href="https://example.com/x*1" target="_blank" rel="noopener noreferrer">a</a> and <a href="https://example.com/y*2" target="_blank" rel="noopener noreferrer">b</a></p>'
  );
  assert.equal(
    renderMarkdown("[d](https://example.com/~~v1~~)"),
    '<p><a href="https://example.com/~~v1~~" target="_blank" rel="noopener noreferrer">d</a></p>'
  );
  assert.equal(
    renderMarkdown("[wiki](https://en.wikipedia.org/wiki/Foo_(bar))"),
    '<p><a href="https://en.wikipedia.org/wiki/Foo_(bar)" target="_blank" rel="noopener noreferrer">wiki</a></p>'
  );
  assert.equal(
    renderMarkdown("[**粗体**](https://example.com/a*b) 和 [\\*字面*](https://example.com)"),
    '<p><a href="https://example.com/a*b" target="_blank" rel="noopener noreferrer"><strong>粗体</strong></a> 和 <a href="https://example.com" target="_blank" rel="noopener noreferrer">*字面*</a></p>'
  );
  assert.equal(
    renderMarkdown("数组 [0] 见 [文档](https://example.com)"),
    '<p>数组 [0] 见 <a href="https://example.com" target="_blank" rel="noopener noreferrer">文档</a></p>'
  );
  assert.equal(
    renderMarkdown("[a \\[b\\]](https://example.com)"),
    '<p><a href="https://example.com" target="_blank" rel="noopener noreferrer">a [b]</a></p>'
  );
  assert.match(
    renderMarkdown("| 列1 | 列2 |\n|---|---|\n| `a\\` | c |"),
    /<tbody><tr><td><code>a\\<\/code><\/td><td>c<\/td><\/tr><\/tbody>/
  );
  assert.match(
    renderMarkdown("| 列1 | 列2 |\n|---|---|\n| a\\\\|b | c |"),
    /<tbody><tr><td>a\\<\/td><td>b<\/td><\/tr><\/tbody>/
  );
  assert.match(
    renderMarkdown("| 列1 | 列2 |\n|---|---|\n| a\\|b | c |"),
    /<tbody><tr><td>a\|b<\/td><td>c<\/td><\/tr><\/tbody>/
  );
});

test("needsFallbackFinalResponse catches non-streamed tails without duplicating streamed replies", () => {
  assert.equal(needsFallbackFinalResponse([], "最终答复"), true);
  assert.equal(needsFallbackFinalResponse(["前半段规划内容"], "最终整合报告"), true);
  assert.equal(needsFallbackFinalResponse(["最终整合报告"], "最终整合报告"), false);
  assert.equal(needsFallbackFinalResponse(["说明\n\n最终答复"], "最终答复"), false);
  assert.equal(needsFallbackFinalResponse(["任意文本"], "   "), false);
});

test("每条已保存会话独立提供恢复、置顶和删除按钮，运行中的会话不能删除", () => {
  const item = { session_id: "old-01", preview: '修复 "<按钮>"', mode: "fast", message_count: 3 };
  const row = renderSessionItem(item, { active: true });
  assert.match(row, /data-session-id="old-01"/);
  assert.match(row, /aria-current="true"/);
  assert.match(row, /修复 &quot;&lt;按钮&gt;&quot;/);
  assert.doesNotMatch(row, /<按钮>/);
  assert.deepEqual([...row.matchAll(/data-session-action="(\w+)"/g)].map(m => m[1]), ["resume", "pin", "delete"]);
  assert.match(row, /<\/button>\s*<div class="session-actions">/);
  assert.match(row, /title="置顶会话"[^>]*aria-pressed="false"/);
  assert.match(row, /title="删除会话"/);
  assert.doesNotMatch(row, /disabled/);

  const pinned = renderSessionItem({ ...item, pinned: true }, { active: true, live: true });
  assert.match(pinned, /title="取消置顶"[^>]*aria-pressed="true"/);
  assert.match(pinned, /data-session-action="delete"[^>]*disabled/);
  assert.match(pinned, /进行中/);
  const draft = renderSessionItem(item, { live: true, draft: true });
  assert.match(draft, /未保存/);
  assert.doesNotMatch(draft, /<button/);
});

test("index.html balances composer div tags and includes required ARIA and confirm controls", () => {
  const html = fs.readFileSync(path.join(STATIC_DIR, "index.html"), "utf-8");

  // 确认 composer-card 和 composer-card-wrap 正确闭合，#composerHint 位于 .composer-inner 下而非卡片内
  const footerMatch = html.match(/<footer class="composer-wrap">([\s\S]*?)<\/footer>/);
  assert.ok(footerMatch, "missing composer footer");
  const footerHtml = footerMatch[1];
  const opens = (footerHtml.match(/<div\b/g) || []).length;
  const closes = (footerHtml.match(/<\/div>/g) || []).length;
  assert.equal(opens, closes, `unbalanced div tags in composer footer: open=${opens}, close=${closes}`);

  const stack = [];
  let footnoteParent = "";
  for (const m of footerHtml.matchAll(/<(\/?)div\b([^>]*)>/g)) {
    const isClose = m[1] === "/";
    const attrs = m[2] || "";
    if (!isClose) {
      const cls = (attrs.match(/class="([^"]*)"/) || [])[1] || "";
      const id = (attrs.match(/id="([^"]*)"/) || [])[1] || "";
      if (id === "composerHint") {
        footnoteParent = stack[stack.length - 1] || "";
      }
      stack.push(cls);
    } else {
      stack.pop();
    }
  }
  assert.equal(footnoteParent, "composer-inner", `expected #composerHint inside composer-inner, got "${footnoteParent}"`);

  assert.match(html, /id="diffModal"[^>]*aria-label=/);
  assert.match(html, /id="workspaceModal"[^>]*aria-label=/);
  assert.match(html, /id="toastContainer"[^>]*aria-live="polite"/);
  assert.match(html, /id="undoForceConfirmBar"/);
  assert.match(html, /id="confirmUndoForceBtn"/);
  assert.match(html, /id="cancelUndoForceBtn"/);
  assert.match(html, /id="deleteSessionModal"[^>]*role="alertdialog"/);
  assert.match(html, /id="cancelDeleteSessionBtn"[^>]*data-close-modal="deleteSessionModal"/);
  assert.match(html, /id="confirmDeleteSessionBtn"/);
  assert.match(html, /class="settings-tab active"[^>]*aria-selected="true"/);
});

test("styles.css meets board height budget, short-viewport safety, and light/dark WCAG AA contrast", () => {
  const css = fs.readFileSync(path.join(STATIC_DIR, "styles.css"), "utf-8");
  assert.match(css, /height:\s*100dvh;/);
  assert.match(css, /\.main-pane\s*\{[\s\S]*?overflow-y:\s*auto;/);
  assert.match(css, /\.board-area\s*\{[\s\S]*?max-height:\s*clamp\(140px,\s*28dvh,\s*280px\);/);
  assert.match(css, /@media\s*\(min-height:\s*560px\)\s*\{\s*\.timeline-wrap\s*\{\s*min-height:\s*180px;/);
  assert.match(css, /@media\s*\(max-height:\s*520px\)\s*\{\s*\.board-area\s*\{\s*max-height:\s*64px;/);
  assert.match(css, /\.tool-pill\.neutral\s*\{/);

  const lightVars = parseCssVars((css.match(/:root,[\s\S]*?\}/) || [""])[0]);
  const darkVars = parseCssVars((css.match(/html\[data-theme="dark"\]\s*\{[\s\S]*?\}/) || [""])[0]);

  const cases = [
    ["light --accent-text on --bg", lightVars["--accent-text"], lightVars["--bg"]],
    ["light --accent-text on --surface", lightVars["--accent-text"], lightVars["--surface"]],
    ["light --accent-text on chip/surface", lightVars["--accent-text"], blendHex(lightVars["--accent"], lightVars["--surface"], 0.12)],
    ["light --accent-text on chip/panel", lightVars["--accent-text"], blendHex(lightVars["--accent"], lightVars["--panel"], 0.12)],
    ["light --yellow on --bg", lightVars["--yellow"], lightVars["--bg"]],
    ["light button fg on bg", lightVars["--btn-accent-fg"], lightVars["--btn-accent-bg"]],
    ["light button fg on hover", lightVars["--btn-accent-fg"], lightVars["--btn-accent-hover"]],
    ["light warn hover fg on --yellow", lightVars["--btn-warn-hover-fg"], lightVars["--yellow"]],
    ["dark --accent-text on --bg", darkVars["--accent-text"], darkVars["--bg"]],
    ["dark --accent-text on --surface", darkVars["--accent-text"], darkVars["--surface"]],
    ["dark --accent-text on chip/surface", darkVars["--accent-text"], blendHex(darkVars["--accent"], darkVars["--surface"], 0.16)],
    ["dark --accent-text on chip/panel", darkVars["--accent-text"], blendHex(darkVars["--accent"], darkVars["--panel"], 0.16)],
    ["dark button fg on bg", darkVars["--btn-accent-fg"], darkVars["--btn-accent-bg"]],
    ["dark button fg on hover", darkVars["--btn-accent-fg"], darkVars["--btn-accent-hover"]],
    ["dark warn hover fg on --yellow", darkVars["--btn-warn-hover-fg"], darkVars["--yellow"]],
    ["light loading text on --panel", lightVars["--muted"], lightVars["--panel"]],
    ["dark loading text on --panel", darkVars["--muted"], darkVars["--panel"]],
  ];
  assert.match(css, /\.model-test-result\.loading\s*\{/);
  for (const [label, fg, bg] of cases) {
    assert.ok(fg && bg, `missing color token for ${label}`);
    const ratio = contrastRatio(fg, bg);
    assert.ok(ratio >= 4.5, `${label} contrast ${ratio.toFixed(2)}:1 < 4.5`);
  }
});

test("app.js guards cancelled fallback, Escape during @ debounce, cross-tab ownership, and body timeout", () => {
  const appJs = fs.readFileSync(path.join(STATIC_DIR, "app.js"), "utf-8");
  assert.match(appJs, /!appState\.turnCancelled\s*&&\s*needsFallbackFinalResponse\(/);
  assert.match(appJs, /ev\.key === "Escape"\s*&&\s*\(appState\.atState\.active\s*\|\|\s*appState\.atState\.timer\s*\|\|\s*appState\.atState\.abortController\)/);
  assert.match(appJs, /ownsActiveTurn/);
  const apiFetchBody = (appJs.match(/async function apiFetch[\s\S]*?return data;\s*\}/) || [""])[0];
  assert.ok(apiFetchBody.indexOf("await resp.json()") < apiFetchBody.indexOf("window.clearTimeout(timer)"));

  assert.match(appJs, /ev\.reason !== "mode_switch"/);
  assert.match(appJs, /if \(ev\.session_key\)\s*\{\s*appState\.renderedSessionKey = ev\.session_key;/);
  assert.match(appJs, /if \(appState\.compacting \|\| appState\.running\) return;/);
  assert.match(appJs, /applySessionState\(res\.state,\s*\{\s*renderMessages:\s*Boolean\(res\.ok\)\s*\}\)/);
  assert.match(appJs, /updateWorkspaceBadges\(\{\s*refreshMenus:\s*false\s*\}\)/);
  assert.match(appJs, /input\.addEventListener\("blur",\s*\(\)\s*=>\s*\{\s*hideAtPopup\(\);/);
  assert.match(appJs, /!ev\.target\.closest\("\.composer-card-wrap"\)/);
  assert.match(appJs, /if \(\$\("editingModelName"\)\.value\.trim\(\) === name\) resetModelForm\(\);/);
  assert.match(appJs, /syncProviderUI\(model\.reasoning_effort \|\| ""\)/);
  assert.doesNotMatch(appJs, /addEventListener\("(?:change|input)",\s*sync(?:Provider|ReasoningForm)UI\)/);
  assert.match(appJs, /if \(ev\.error && !appState\.turnEmittedError && !appState\.turnCancelled\)/);
  assert.match(appJs, /appState\.turnEmittedError = true;/);
});

test("render.js supports CommonMark info strings on fenced code blocks", () => {
  assert.match(
    renderMarkdown('```ts title="a.ts"\nconst x = 1;\n```'),
    /<div class="code-head"><span>ts title=&quot;a\.ts&quot;<\/span>/
  );
  assert.match(
    renderMarkdown("```c++\nint main() {}\n```"),
    /<div class="code-head"><span>c\+\+<\/span>/
  );
  assert.match(
    renderMarkdown("~~~python {1-2}\nprint(1)\n~~~"),
    /<div class="code-head"><span>python \{1-2\}<\/span>/
  );
});

test("app.js avoids unintended permission_mode changes on form submit", () => {
  const appJs = fs.readFileSync(path.join(STATIC_DIR, "app.js"), "utf-8");
  assert.match(
    appJs,
    /const nextAutoApprove = \$\("sAutoApprove"\)\.checked;\s*const prevAutoApprove = Boolean\(appState\.config\?\.settings\?\.auto_approve\);\s*if \(nextAutoApprove !== prevAutoApprove\)\s*\{\s*payload\.auto_approve = nextAutoApprove;/
  );
});

test("saved models render without a connectivity result and show only their own test status", () => {
  const results = {
    running: { loading: true },
    ready: { ok: true, latency_ms: 12, reply_preview: "ok <1>" },
    failed: { ok: false, error: "offline & retry" },
  };
  const [initial, running, ready, failed] = ["untested", "running", "ready", "failed"]
    .map((name) => renderModelTestResult(results[name]));
  assert.equal(initial, "");
  assert.equal(renderModelTestResult(null), "");
  assert.match(running, /class="model-test-result loading">正在测试连通性/);
  assert.match(ready, /class="model-test-result ok">连通正常（12ms） · ok &lt;1&gt;/);
  assert.match(failed, /class="model-test-result fail">测试失败：offline &amp; retry/);
});

test("model form distinguishes clearing an env reference from leaving local credentials alone", () => {
  const model = { name: "m", secret: { source: "env", ref: "env:UNSET", configured: false } };
  const local = { name: "l", secret: { source: "dpapi", configured: true } };
  assert.deepEqual(modelCredentialFields({ model, mode: "env", ref: " " }), { api_key_ref: "" });
  assert.deepEqual(modelCredentialFields({ model, mode: "env", ref: " env:NEW " }), { api_key_ref: "env:NEW" });
  assert.deepEqual(modelCredentialFields({ model: local, mode: "env" }), {});
  assert.deepEqual(modelCredentialFields({ model: local, mode: "local" }), {});
  assert.deepEqual(modelCredentialFields({ model: local, mode: "local", clear: true }), { clear_api_key: true });
  assert.deepEqual(modelCredentialFields({ mode: "env", ref: "" }), {});
});

test("render.js and projection.js handle backticks in URLs, non-link brackets, and nested attached_context examples", () => {
  const urlWithTick = renderMarkdown("[doc](https://example.com/`a`b)");
  assert.doesNotMatch(urlWithTick, /\u0000/);
  assert.match(urlWithTick, /href="https:\/\/example\.com\/%60a%60b"/);

  assert.equal(renderMarkdown("arr[0](x)"), "<p>arr[0](x)</p>");
  assert.equal(renderMarkdown("[bad](javascript:alert(1))"), "<p>bad</p>");

  const msgWithExample = [
    "示例开始：",
    "<attached_context>",
    '<file path="fake.txt">',
    "not an attachment",
    "</file>",
    "</attached_context>",
    "后面才是真正问题 @real.py",
    "",
    "<attached_context>",
    '<file path="real.py">',
    "x = 1",
    "</file>",
    "</attached_context>",
  ].join("\n");
  const parsed = parseStoredUserMessage(msgWithExample);
  assert.equal(parsed.attachments.length, 1);
  assert.equal(parsed.attachments[0].path, "real.py");
  assert.ok(parsed.text.includes("后面才是真正问题 @real.py"));
  assert.ok(parsed.text.includes("fake.txt"));

  const legacyPairs = pairStoredToolResults([
    { role: "tool", tool_call_id: "t1", content: "Error: 非交互模式禁止执行未获授权的工具" },
    { role: "tool", tool_call_id: "t2", content: "Error: 当前处于只读规划模式 (/plan)" },
  ]);
  assert.equal(legacyPairs.get("t1").status, "fail");
  assert.equal(legacyPairs.get("t2").status, "fail");
});

test("app.js handles think menu force refresh, IME guard, ws state versioning, and passive reject errors", () => {
  const appJs = fs.readFileSync(path.join(STATIC_DIR, "app.js"), "utf-8");
  assert.match(appJs, /appState\.forceNextThinkMenuRefresh = true;/);
  assert.match(appJs, /const shouldForce = forceMenu \|\| appState\.forceNextThinkMenuRefresh;/);
  assert.match(appJs, /\$\("thinkCustomInput"\)\?\.addEventListener\("keydown",\s*\(ev\)\s*=>\s*\{\s*if \(ev\.isComposing \|\| ev\.keyCode === 229\) return;/);
  assert.match(appJs, /const wsVerBefore = appState\.wsStateVersion;/);
  assert.match(appJs, /if \(appState\.wsStateVersion === wsVerBefore\)/);
  assert.match(appJs, /const passivelyRunning = Boolean\(appState\.session\?\.running\) \|\| \/已有任务正在执行\/\.test\(ev\.message \|\| ""\);/);
});

test("app.js and index.html use origin-scoped bearer auth, ws tickets, and allow_insecure_http toggle", () => {
  const appJs = fs.readFileSync(path.join(STATIC_DIR, "app.js"), "utf-8");
  const html = fs.readFileSync(path.join(STATIC_DIR, "index.html"), "utf-8");

  assert.match(appJs, /credentials:\s*"omit"/);
  assert.match(appJs, /headers\.Authorization\s*=\s*`Bearer \$\{token\}`/);
  assert.match(appJs, /sessionStorage\.getItem\(SESSION_TOKEN_STORAGE_KEY\)/);
  assert.match(appJs, /apiFetch\("\/api\/auth\/ws-ticket",\s*\{\s*method:\s*"POST"\s*\}\)/);
  assert.match(appJs, /\/ws\/session\?ticket=\$\{encodeURIComponent\(ticket\)\}/);
  assert.match(appJs, /apiFetch\("\/api\/auth\/bootstrap",\s*\{\s*method:\s*"POST"/);
  assert.match(appJs, /allow_insecure_http:\s*Boolean\(\$\("mAllowInsecureHttp"\)\?\.checked\)/);
  assert.match(html, /id="mAllowInsecureHttp"/);
});

test("live log dashboard helpers filter, escape, format, and DOM wiring exists", () => {
  const entries = [
    { id: 1, ts: 1700000000.125, level: "info", category: "routing", role: "fast", task_id: "", message: "路由到 leader", detail: "" },
    { id: 2, ts: 1700000001.5, level: "error", category: "worker", role: "pro", task_id: "task_1", message: "调用异常：<script>", detail: "HTTP 400 invalid & thinking" },
  ];
  assert.match(formatLogTimestamp(entries[0].ts), /^\d{2}:\d{2}:\d{2}\.\d{3}$/);
  assert.equal(filterLogEntries(entries, { level: "error" }).length, 1);
  assert.equal(filterLogEntries(entries, { category: "routing" }).length, 1);
  assert.equal(filterLogEntries(entries, { query: "thinking" }).length, 1);
  assert.equal(filterLogEntries(entries, { query: "不存在的词" }).length, 0);

  const htmlEntry = renderLogEntry(entries[1]);
  assert.match(htmlEntry, /class="log-entry log-error"/);
  assert.match(htmlEntry, /<details class="log-detail" open>/);
  assert.match(htmlEntry, /&lt;script&gt;/);
  assert.doesNotMatch(htmlEntry, /<script>/);
  assert.match(htmlEntry, /invalid &amp; thinking/);

  const exported = formatLogsAsText(entries);
  assert.match(exported, /\[ERROR\] \[worker:pro\/task_1\]/);
  assert.match(exported, /HTTP 400 invalid & thinking/);

  const html = fs.readFileSync(path.join(STATIC_DIR, "index.html"), "utf-8");
  assert.match(html, /id="toggleLogPanelBtn"/);
  assert.match(html, /id="rightResizer"/);
  assert.match(html, /id="logPanel"/);
  assert.match(html, /id="mContextWindow"[^>]*placeholder="默认 256000"/);
});
