"""
命令执行工具。
"""

import asyncio
import locale
import os
import signal
import sys
from typing import Any

from ..clients.base import ToolDefinition
from .base import Tool, ToolResult

MAX_TIMEOUT_SECONDS = 600
DEFAULT_TIMEOUT_SECONDS = 120
MAX_OUTPUT_CHARS = 7900
HEAD_OUTPUT_CHARS = 2400
TAIL_OUTPUT_CHARS = 5300


def _decode_output(data: bytes) -> str:
    """优先使用 UTF-8 严格解码；失败时回退到系统默认编码（兼容中文 Windows GBK/CP936）。"""
    if not data:
        return ""
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        preferred = locale.getpreferredencoding(False) or "utf-8"
        if preferred.lower() != "utf-8":
            try:
                return data.decode(preferred)
            except (LookupError, UnicodeDecodeError):
                pass
        return data.decode("utf-8", errors="replace")


def _truncate_head_tail(
    output: str,
    max_chars: int = MAX_OUTPUT_CHARS,
    head_chars: int = HEAD_OUTPUT_CHARS,
    tail_chars: int = TAIL_OUTPUT_CHARS,
) -> str:
    """超长命令输出采用头尾保留截断，确保末尾报错栈与测试摘要不丢失。"""
    if len(output) <= max_chars:
        return output
    omitted = len(output) - head_chars - tail_chars
    if omitted <= 0:
        return output[:max_chars]
    marker = f"\n\n... [输出过长，已省略中间 {omitted} 字符，原始总长度: {len(output)} 字符] ...\n\n"
    return output[:head_chars] + marker + output[-tail_chars:]


async def _kill_process_tree(process: asyncio.subprocess.Process) -> None:
    """超时后强制清理整个子进程树，防止 Windows cmd 或 POSIX shell 残留孤儿进程。"""
    if process.returncode is not None:
        return
    try:
        if sys.platform == "win32":
            killer = await asyncio.create_subprocess_exec(
                "taskkill", "/F", "/T", "/PID", str(process.pid),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            try:
                await asyncio.wait_for(killer.wait(), timeout=5)
            except asyncio.TimeoutError:
                killer.kill()
        else:
            os.killpg(process.pid, signal.SIGKILL)
    except Exception:
        try:
            process.kill()
        except ProcessLookupError:
            pass

    try:
        await asyncio.wait_for(process.wait(), timeout=5)
    except (asyncio.TimeoutError, ProcessLookupError):
        pass


class RunCommandTool(Tool):
    name = "run_command"
    description = "Execute a shell command and return the output. Use this to run terminal commands."

    def get_definition(self) -> ToolDefinition:
        return ToolDefinition(
            name=self.name,
            description=self.description,
            parameters={
                "type": "object",
                "properties": {
                    "command": {
                        "type": "string",
                        "description": "The command to execute.",
                    },
                    "timeout": {
                        "type": "integer",
                        "description": "Timeout in seconds (default 120, max 600).",
                    },
                },
                "required": ["command"],
            },
        )

    async def _run_single_command(self, command: str, working_dir: str, timeout: int) -> tuple[int, str]:
        """执行单条命令并返回退出码与输出。"""
        kwargs: dict[str, Any] = {
            # 将标准输入置为空设备，确保并发工具确认时终端输入不被子进程抢占
            "stdin": asyncio.subprocess.DEVNULL,
            "stdout": asyncio.subprocess.PIPE,
            "stderr": asyncio.subprocess.PIPE,
            "cwd": working_dir,
        }
        if sys.platform != "win32":
            kwargs["start_new_session"] = True

        process = await asyncio.create_subprocess_shell(command, **kwargs)

        try:
            stdout, stderr = await asyncio.wait_for(
                process.communicate(),
                timeout=timeout,
            )
        except asyncio.TimeoutError:
            await _kill_process_tree(process)
            return -1, f"Command timed out after {timeout} seconds"

        output = ""
        if stdout:
            output += _decode_output(stdout)
        if stderr:
            output += f"\n[STDERR]\n{_decode_output(stderr)}"

        return process.returncode if process.returncode is not None else -1, output

    async def execute(self, arguments: dict[str, Any], working_dir: str) -> ToolResult:
        command = arguments.get("command", "")
        raw_timeout = arguments.get("timeout")
        try:
            timeout = int(raw_timeout) if raw_timeout is not None else DEFAULT_TIMEOUT_SECONDS
        except (TypeError, ValueError):
            timeout = DEFAULT_TIMEOUT_SECONDS
        if timeout <= 0:
            timeout = DEFAULT_TIMEOUT_SECONDS
        elif timeout > MAX_TIMEOUT_SECONDS:
            timeout = MAX_TIMEOUT_SECONDS

        if not command:
            return ToolResult(success=False, output="", error="No command provided")

        exit_code, output = await self._run_single_command(command, working_dir, timeout)

        output = _truncate_head_tail(f"[Exit code: {exit_code}]\n{output}")

        success = exit_code == 0
        return ToolResult(success=success, output=output.strip())
