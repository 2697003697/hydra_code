"""
Command execution tools.
"""

import asyncio
from typing import Any

from ..clients.base import ToolDefinition
from .base import Tool, ToolResult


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
                },
                "required": ["command"],
            },
        )

    async def _run_single_command(self, command: str, working_dir: str, timeout: int) -> tuple[int, str]:
        """Run a single command and return exit code and output."""
        process = await asyncio.create_subprocess_shell(
            command,
            # Keep terminal input reserved for CLI prompts, including parallel approvals.
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=working_dir,
        )

        try:
            stdout, stderr = await asyncio.wait_for(
                process.communicate(),
                timeout=timeout,
            )
        except asyncio.TimeoutError:
            process.kill()
            await process.wait()
            return -1, f"Command timed out after {timeout} seconds"

        output = ""
        if stdout:
            output += stdout.decode("utf-8", errors="replace")
        if stderr:
            output += f"\n[STDERR]\n{stderr.decode('utf-8', errors='replace')}"

        return process.returncode, output

    async def execute(self, arguments: dict[str, Any], working_dir: str) -> ToolResult:
        command = arguments.get("command", "")
        raw_timeout = arguments.get("timeout")
        timeout = int(raw_timeout) if raw_timeout is not None else 120
        if timeout <= 0:
            timeout = 120

        if not command:
            return ToolResult(success=False, output="", error="No command provided")

        exit_code, output = await self._run_single_command(command, working_dir, timeout)
        
        output = f"[Exit code: {exit_code}]\n{output}"
        
        if len(output) > 8000:
            output = output[:8000] + f"\n... [输出已截断，原始长度: {len(output)} 字符]"

        success = exit_code == 0
        return ToolResult(success=success, output=output.strip())
