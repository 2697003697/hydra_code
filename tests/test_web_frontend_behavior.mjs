import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

import {
  extractToolTarget,
  matchAtMention,
  needsFallbackFinalResponse,
  pairStoredToolResults,
  parseStoredUserMessage,
  resolveStoredToolCall,
} from "../hydra_code/web/static/projection.js";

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
  assert.equal(matchAtMention("user@example.com", 16), null);
  assert.equal(matchAtMention("看看 @src/ap 之后", 13), null);
  assert.deepEqual(matchAtMention("@note", 5), {
    startPos: 0,
    endPos: 5,
    prefix: "note",
  });
});

test("needsFallbackFinalResponse catches non-streamed tails without duplicating streamed replies", () => {
  assert.equal(needsFallbackFinalResponse([], "最终答复"), true);
  assert.equal(needsFallbackFinalResponse(["前半段规划内容"], "最终整合报告"), true);
  assert.equal(needsFallbackFinalResponse(["最终整合报告"], "最终整合报告"), false);
  assert.equal(needsFallbackFinalResponse(["说明\n\n最终答复"], "最终答复"), false);
  assert.equal(needsFallbackFinalResponse(["任意文本"], "   "), false);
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
  ];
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
});
