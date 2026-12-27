// 会话历史展示投影与纯逻辑辅助（零外部依赖，便于独立测试）

const PLAN_EXEC_MARKER = "\n\n请严格按以下已批准方案执行并完成验证：\n";
const ATTACHED_BLOCK_RE = /\n?\n?<attached_context>\s*([\s\S]*?)\s*<\/attached_context>\s*$/;
const ATTACHED_ITEM_RE = /<(file|directory)\s+path="([^"]*)">\n?([\s\S]*?)\n?<\/\1>/g;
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

function normalizeText(text) {
  return String(text || "").replace(/\r\n/g, "\n").trim();
}

export function parseStoredUserMessage(rawContent) {
  const source = String(rawContent || "").replace(/\r\n/g, "\n");
  const attachments = [];
  let remaining = source;

  const attachedMatch = source.match(ATTACHED_BLOCK_RE);
  if (attachedMatch) {
    const inner = attachedMatch[1] || "";
    ATTACHED_ITEM_RE.lastIndex = 0;
    let itemMatch;
    while ((itemMatch = ATTACHED_ITEM_RE.exec(inner)) !== null) {
      attachments.push({
        kind: itemMatch[1] === "directory" ? "directory" : "file",
        path: itemMatch[2] || "",
        content: itemMatch[3] || "",
      });
    }
    remaining = source.slice(0, attachedMatch.index).trimEnd();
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
      const isExplicitRejection =
        /Tool execution denied by user/i.test(content)
        || content.startsWith("非交互模式禁止执行")
        || content.startsWith("当前处于只读规划模式");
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
  const match = textBefore.match(/(^|\s)@([^\s@]*)$/);
  if (!match) return null;
  const prefix = match[2];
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
