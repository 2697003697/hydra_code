// 会话历史展示投影与纯逻辑辅助（零外部依赖，便于独立测试）

const PLAN_EXEC_MARKER = "\n\n请严格按以下已批准方案执行并完成验证：\n";
const ATTACHED_OPEN_TAG = "<attached_context>";
const ATTACHED_CLOSE_RE = /\s*<\/attached_context>\s*$/;
const ATTACHED_OPEN_RE = /^<(file|directory)\s+path="([^"]*)">\n?/;
const AT_MENTION_RE = /(?:^|[\s，。、；：（）()\[\]【】「」『』,;:!?！？])@([^\s@"'<>|`，。、；：！？]*)$/;
const TOOL_TARGET_KEYS = [
  "file_path",
  "path",
  "directory_path",
  "source",
  "destination",
  "command",
  "pattern",
  "url",
];

// 编辑时空的本机密钥表示保留。清空原有环境变量引用须显式发送空串。
export function modelCredentialFields({ model, mode, clear, key = "", ref = "" }) {
  if (model && clear) return { clear_api_key: true };
  if (mode === "local") return key.trim() ? { api_key: key.trim() } : {};
  const value = ref.trim();
  if (value || model?.secret?.source === "env") return { api_key_ref: value };
  return {};
}

function normalizeText(text) {
  return String(text || "").replace(/\r\n/g, "\n").trim();
}

function parseAttachedItems(inner) {
  const attachments = [];
  let cursor = 0;

  while (cursor < inner.length) {
    while (cursor < inner.length && /\s/.test(inner[cursor])) {
      cursor += 1;
    }
    if (cursor >= inner.length) break;

    const openMatch = inner.slice(cursor).match(ATTACHED_OPEN_RE);
    if (!openMatch) break;

    const kind = openMatch[1] === "directory" ? "directory" : "file";
    const path = openMatch[2] || "";
    const multiline = openMatch[0].endsWith("\n");
    const contentStart = cursor + openMatch[0].length;
    const tail = inner.slice(contentStart);
    const closePrefix = multiline ? "(?:^|\\n)" : "\\n?";

    // 优先按空行分隔的下一项或块尾闭合标签定位，避免文件内容里的字面闭合标签截断预览
    const nextBlankRe = new RegExp(`^([\\s\\S]*?)${closePrefix}</${kind}>\\n\\n(?=<(?:file|directory)\\s+path="[^"]*">)`);
    const endRe = new RegExp(`^([\\s\\S]*?)${closePrefix}</${kind}>\\s*$`);
    const nextSingleRe = new RegExp(`^([\\s\\S]*?)${closePrefix}</${kind}>\\n(?=<(?:file|directory)\\s+path="[^"]*">)`);

    const closeMatch = tail.match(nextBlankRe) || tail.match(endRe) || tail.match(nextSingleRe);
    if (!closeMatch) break;

    attachments.push({
      kind,
      path,
      content: closeMatch[1] || "",
    });
    cursor = contentStart + closeMatch[0].length;
  }

  while (cursor < inner.length && /\s/.test(inner[cursor])) {
    cursor += 1;
  }
  return { attachments, consumedAll: cursor >= inner.length };
}

function splitTrailingAttachedContext(source) {
  const closeMatch = source.match(ATTACHED_CLOSE_RE);
  if (!closeMatch) return null;
  const closeStart = closeMatch.index;
  let searchEnd = closeStart;
  while (searchEnd >= 0) {
    const idx = source.lastIndexOf(ATTACHED_OPEN_TAG, searchEnd);
    if (idx === -1) break;
    if (idx === 0 || source[idx - 1] === "\n") {
      const inner = source.slice(idx + ATTACHED_OPEN_TAG.length, closeStart).replace(/^\s+/, "");
      const parsed = parseAttachedItems(inner);
      if (parsed.attachments.length > 0 && parsed.consumedAll) {
        return {
          remaining: source.slice(0, idx).trimEnd(),
          attachments: parsed.attachments,
        };
      }
    }
    searchEnd = idx - 1;
  }
  return null;
}

export function parseStoredUserMessage(rawContent) {
  const source = String(rawContent || "").replace(/\r\n/g, "\n");
  let attachments = [];
  let remaining = source;

  const split = splitTrailingAttachedContext(source);
  if (split) {
    attachments = split.attachments;
    remaining = split.remaining;
  }

  const markerIdx = remaining.indexOf(PLAN_EXEC_MARKER);
  if (markerIdx !== -1) {
    const requirement = remaining.slice(0, markerIdx).trim();
    const planText = remaining.slice(markerIdx + PLAN_EXEC_MARKER.length).trim();
    return {
      kind: "plan_exec",
      requirement,
      planText,
      text: requirement,
      attachments,
    };
  }

  return {
    kind: "user",
    text: remaining,
    attachments,
  };
}

export function extractToolTarget(toolName, args) {
  if (!args || typeof args !== "object") return "";
  for (const key of TOOL_TARGET_KEYS) {
    const val = args[key];
    if (typeof val === "string" && val.trim()) {
      return val.trim();
    }
  }
  return "";
}

export function pairStoredToolResults(messages) {
  const resultMap = new Map();
  if (!Array.isArray(messages)) return resultMap;

  for (const msg of messages) {
    if (!msg || typeof msg !== "object") continue;
    if (msg.role !== "tool" || !msg.tool_call_id) continue;

    const content = normalizeText(msg.content);
    let status;
    let summary = "";
    if (typeof msg.tool_success === "boolean") {
      status = msg.tool_success ? "ok" : "fail";
      if (!msg.tool_success) {
        const firstLine = content.split("\n").find((line) => line.trim()) || "";
        summary = firstLine.replace(/^Error:\s*/i, "").trim().slice(0, 80);
      }
    } else {
      // 旧会话无结构化状态时，仅对明确的框架拒绝文案判失败，避免误伤正常日志输出
      const stripped = content.replace(/^Error:\s*/i, "");
      const isExplicitRejection =
        /Tool execution denied by user/i.test(content)
        || stripped.startsWith("非交互模式禁止执行")
        || stripped.startsWith("当前处于只读规划模式");
      if (isExplicitRejection) {
        status = "fail";
        const firstLine = content.split("\n").find((line) => line.trim()) || "";
        summary = firstLine.replace(/^Error:\s*/i, "").trim().slice(0, 80);
      } else {
        status = "neutral";
      }
    }

    resultMap.set(msg.tool_call_id, {
      status,
      summary,
      rawContent: content,
    });
  }

  return resultMap;
}

export function resolveStoredToolCall(tc, resultMap) {
  const name = tc?.name || "tool";
  const target = extractToolTarget(name, tc?.arguments);
  const callId = tc?.id || "";
  const matched = callId && resultMap instanceof Map ? resultMap.get(callId) : null;
  if (!matched) {
    return {
      name,
      target,
      status: "neutral",
      summary: "",
    };
  }
  return {
    name,
    target,
    status: matched.status,
    summary: matched.status === "fail" ? matched.summary : "",
  };
}

export function matchAtMention(value, cursorPos) {
  const text = String(value || "");
  const pos = Number.isFinite(cursorPos) ? Math.max(0, Math.min(text.length, cursorPos)) : text.length;
  const textBefore = text.slice(0, pos);
  const match = textBefore.match(AT_MENTION_RE);
  if (!match) return null;
  const prefix = match[1];
  return {
    startPos: pos - prefix.length - 1,
    endPos: pos,
    prefix,
  };
}

export function needsFallbackFinalResponse(streamedTexts, finalResponse) {
  const finalNorm = normalizeText(finalResponse);
  if (!finalNorm) return false;
  if (!Array.isArray(streamedTexts) || !streamedTexts.length) return true;

  const nonEmpty = streamedTexts.map(normalizeText).filter(Boolean);
  if (!nonEmpty.length) return true;

  const lastChunk = nonEmpty[nonEmpty.length - 1];
  if (lastChunk === finalNorm || lastChunk.endsWith(finalNorm)) {
    return false;
  }
  if (nonEmpty.join("\n").trim() === finalNorm) {
    return false;
  }
  return true;
}
