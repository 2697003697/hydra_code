"""供模型维护当前会话多步骤任务清单的工具。"""

from typing import Any, Optional

from ..clients.base import ToolDefinition
from ..todo import TaskStatus, TodoItem, TodoList
from ..ui import TodoListRenderer, console, ui
from .base import Tool, ToolResult

_VALID_STATUSES = {status.value: status for status in TaskStatus}


class TodoWriteTool(Tool):
    name = "todo_write"
    description = "Create or replace the current session task checklist to track multi-step work progress."

    def __init__(self, todo_list: Optional[TodoList] = None):
        self.todo_list = todo_list if todo_list is not None else TodoList(title="任务清单")

    def get_definition(self) -> ToolDefinition:
        return ToolDefinition(
            name=self.name,
            description=self.description,
            parameters={
                "type": "object",
                "properties": {
                    "title": {
                        "type": "string",
                        "description": "Optional checklist title.",
                    },
                    "items": {
                        "type": "array",
                        "description": "Complete task list replacing the previous checklist.",
                        "items": {
                            "type": "object",
                            "properties": {
                                "id": {
                                    "type": "string",
                                    "description": "Optional task identifier.",
                                },
                                "content": {
                                    "type": "string",
                                    "description": "Concise task description.",
                                },
                                "status": {
                                    "type": "string",
                                    "enum": list(_VALID_STATUSES.keys()),
                                    "description": "Current status of the task.",
                                },
                            },
                            "required": ["content", "status"],
                        },
                    },
                },
                "required": ["items"],
            },
        )

    async def execute(self, arguments: dict[str, Any], working_dir: str) -> ToolResult:
        raw_items = arguments.get("items")
        if not isinstance(raw_items, list):
            return ToolResult(False, "", "items must be a list of task objects.")

        raw_title = arguments.get("title")
        if raw_title is not None and not isinstance(raw_title, str):
            return ToolResult(False, "", "title must be a string.")

        parsed_items: list[TodoItem] = []
        for idx, entry in enumerate(raw_items):
            if not isinstance(entry, dict):
                return ToolResult(False, "", f"items[{idx}] must be an object.")
            content = entry.get("content")
            if not isinstance(content, str) or not content.strip():
                return ToolResult(False, "", f"items[{idx}].content must be a non-empty string.")
            status_raw = entry.get("status")
            if not isinstance(status_raw, str) or status_raw not in _VALID_STATUSES:
                allowed = ", ".join(_VALID_STATUSES.keys())
                return ToolResult(False, "", f"items[{idx}].status must be one of: {allowed}.")
            raw_id = entry.get("id")
            if raw_id is not None and not isinstance(raw_id, str):
                return ToolResult(False, "", f"items[{idx}].id must be a string.")
            kwargs: dict[str, Any] = {
                "content": content.strip(),
                "status": _VALID_STATUSES[status_raw],
            }
            if isinstance(raw_id, str) and raw_id.strip():
                kwargs["id"] = raw_id.strip()
            parsed_items.append(TodoItem(**kwargs))

        if isinstance(raw_title, str) and raw_title.strip():
            self.todo_list.title = raw_title.strip()
        self.todo_list.items = parsed_items

        total = len(parsed_items)
        completed = sum(1 for item in parsed_items if item.status == TaskStatus.COMPLETED)
        if ui.is_monitor_active:
            ui.log_monitor(f"更新任务清单 ({completed}/{total})")
        elif parsed_items:
            console.print(TodoListRenderer(self.todo_list))

        summary_lines = [f"已更新任务清单（{completed}/{total} 已完成）："]
        for item in parsed_items:
            summary_lines.append(f"- [{item.status.value}] {item.content}")
        return ToolResult(True, "\n".join(summary_lines))
