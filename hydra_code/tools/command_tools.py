"""
命令执行工具。
"""

import asyncio
import ctypes
import locale
import os
import signal
import sys
from typing import Any, Optional

from ..clients.base import ToolDefinition
from .base import Tool, ToolResult

MAX_TIMEOUT_SECONDS = 600
DEFAULT_TIMEOUT_SECONDS = 120
MAX_OUTPUT_CHARS = 7900
HEAD_OUTPUT_CHARS = 2400
TAIL_OUTPUT_CHARS = 5300
MAX_STREAM_HEAD_BYTES = 32 * 1024
MAX_STREAM_TAIL_BYTES = 32 * 1024
_STREAM_READ_CHUNK_BYTES = 8192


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


class _WindowsJobObject:
    """在 Windows 上通过 Job Object 绑定整棵进程树，确保父 shell 先退出后也能清理后代进程。"""

    _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
    _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
    _PROCESS_SET_QUOTA = 0x0100
    _PROCESS_TERMINATE = 0x0001

    def __init__(self):
        self._handle: Optional[int] = None
        if sys.platform != "win32":
            return
        try:
            k32 = ctypes.windll.kernel32
            k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
            k32.CreateJobObjectW.restype = ctypes.c_void_p
            k32.SetInformationJobObject.argtypes = [
                ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32,
            ]
            k32.SetInformationJobObject.restype = ctypes.c_int
            k32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
            k32.OpenProcess.restype = ctypes.c_void_p
            k32.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
            k32.AssignProcessToJobObject.restype = ctypes.c_int
            k32.TerminateJobObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
            k32.TerminateJobObject.restype = ctypes.c_int
            k32.CloseHandle.argtypes = [ctypes.c_void_p]
            k32.CloseHandle.restype = ctypes.c_int

            handle = k32.CreateJobObjectW(None, None)
            if not handle:
                return

            class _BasicLimit(ctypes.Structure):
                _fields_ = [
                    ("PerProcessUserTimeLimit", ctypes.c_int64),
                    ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", ctypes.c_uint32),
                    ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t),
                    ("ActiveProcessLimit", ctypes.c_uint32),
                    ("Affinity", ctypes.c_size_t),
                    ("PriorityClass", ctypes.c_uint32),
                    ("SchedulingClass", ctypes.c_uint32),
                ]

            class _IoCounters(ctypes.Structure):
                _fields_ = [("ReadOperationCount", ctypes.c_uint64)] * 6

            class _ExtendedLimit(ctypes.Structure):
                _fields_ = [
                    ("BasicLimitInformation", _BasicLimit),
                    ("IoInfo", _IoCounters),
                    ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t),
                ]

            info = _ExtendedLimit()
            info.BasicLimitInformation.LimitFlags = self._JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if not k32.SetInformationJobObject(
                handle,
                self._JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                ctypes.byref(info),
                ctypes.sizeof(info),
            ):
                k32.CloseHandle(handle)
                return
            self._handle = handle
        except Exception:
            self._handle = None

    def assign(self, pid: int) -> bool:
        if not self._handle:
            return False
        k32 = ctypes.windll.kernel32
        proc_handle = k32.OpenProcess(
            self._PROCESS_SET_QUOTA | self._PROCESS_TERMINATE, False, int(pid)
        )
        if not proc_handle:
            return False
        try:
            return bool(k32.AssignProcessToJobObject(self._handle, proc_handle))
        finally:
            k32.CloseHandle(proc_handle)

    def terminate(self) -> None:
        if not self._handle:
            return
        try:
            ctypes.windll.kernel32.TerminateJobObject(self._handle, 1)
        except Exception:
            pass

    def close(self) -> None:
        if self._handle:
            handle = self._handle
            self._handle = None
            try:
                ctypes.windll.kernel32.CloseHandle(handle)
            except Exception:
                pass


async def _read_stream_bounded(
    stream: Optional[asyncio.StreamReader],
    head_bytes: int = MAX_STREAM_HEAD_BYTES,
    tail_bytes: int = MAX_STREAM_TAIL_BYTES,
) -> tuple[bytes, int]:
    """流式读取子进程输出并仅保留头尾固定字节窗口，防止大输出耗尽内存。"""
    if stream is None:
        return b"", 0
    head = bytearray()
    tail = bytearray()
    dropped = 0
    while True:
        chunk = await stream.read(_STREAM_READ_CHUNK_BYTES)
        if not chunk:
            break
        if len(head) < head_bytes:
            take = min(head_bytes - len(head), len(chunk))
            head.extend(chunk[:take])
            chunk = chunk[take:]
        if not chunk:
            continue
        if len(chunk) >= tail_bytes:
            dropped += len(tail) + (len(chunk) - tail_bytes)
            tail[:] = chunk[-tail_bytes:]
        else:
            overflow = len(tail) + len(chunk) - tail_bytes
            if overflow > 0:
                del tail[:overflow]
                dropped += overflow
            tail.extend(chunk)
    if dropped > 0:
        marker = f"\n... [输出流过长，已丢弃中间 {dropped} 字节] ...\n".encode("utf-8")
        return bytes(head) + marker + bytes(tail), dropped
    return bytes(head) + bytes(tail), 0


async def _kill_process_tree(process: asyncio.subprocess.Process) -> None:
    """超时后强制清理整个子进程树，防止 Windows cmd 或 POSIX shell 残留孤儿进程。"""
    if sys.platform != "win32" and process.returncode is not None:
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
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass

    if process.returncode is None:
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
        job = _WindowsJobObject() if sys.platform == "win32" else None
        if job is not None:
            job.assign(process.pid)

        try:
            if isinstance(process.stdout, asyncio.StreamReader) or isinstance(process.stderr, asyncio.StreamReader):
                stdout_task = _read_stream_bounded(process.stdout)
                stderr_task = _read_stream_bounded(process.stderr)
                (stdout, _), (stderr, _), _ = await asyncio.wait_for(
                    asyncio.gather(stdout_task, stderr_task, process.wait()),
                    timeout=timeout,
                )
            else:
                stdout, stderr = await asyncio.wait_for(
                    process.communicate(),
                    timeout=timeout,
                )
        except asyncio.TimeoutError:
            if job is not None:
                job.terminate()
            await _kill_process_tree(process)
            return -1, f"Command timed out after {timeout} seconds"
        finally:
            if job is not None:
                job.close()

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
