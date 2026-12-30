"""
命令执行工具。
"""

import asyncio
import codecs
import ctypes
import locale
import os
import signal
import sys
import time
import uuid
from dataclasses import dataclass, field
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


def get_shell_syntax_rules() -> str:
    """返回当前平台下 run_command 的 shell 语法约束说明。"""
    if sys.platform == "win32":
        return (
            "Shell 与命令语法约束（Windows）：\n"
            "- `run_command` 通过 `cmd.exe` 执行；调用 PowerShell 时环境严格为 **Windows PowerShell 5.1**（不是 PowerShell 7+/pwsh，也不是 bash）。\n"
            "- 在 PowerShell 5.1 中禁止使用 `&&`、`||`、`??`、`?:` 等高版本或 bash 运算符；串联命令请改用 `;` 并检查 `$LASTEXITCODE` 或 `$?`。\n"
            "- 禁止混用 `head -n`、`tail -n`、`grep`、`rm -rf`、`ls -la`、`export` 等 POSIX 命令/参数；请改用 PowerShell 原生 cmdlet（如 `Get-Content`、`Select-Object`、`Select-String`、`Remove-Item`、`Get-ChildItem`）或优先使用内置文件/搜索工具。\n"
            "- 通过 `powershell -NoProfile -Command \"...\"` 调用时注意外层 `cmd.exe` 引号及 `|`/`&`/`>`/`<` 特殊字符转义；禁止使用 `-EncodedCommand` / `Invoke-Expression (iex)` 等不透明编码执行，复杂多行脚本优先写入临时文件执行，并在多步脚本开头加 `$ErrorActionPreference = 'Stop'` 防止前步失败后继续执行后续命令。"
        )
    return (
        "Shell 与命令语法约束：\n"
        "- 请使用当前系统默认 Shell 兼容的语法；若在 Windows PowerShell 环境下执行，必须严格遵守 Windows PowerShell 5.1 语法（禁止 `&&`/`||`/`??`/`?:`，改用 `;` 并检查 `$LASTEXITCODE` 或 `$?`）。"
    )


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


async def _read_stream_bounded_parts(
    stream: Optional[asyncio.StreamReader],
    head_bytes: int = MAX_STREAM_HEAD_BYTES,
    tail_bytes: int = MAX_STREAM_TAIL_BYTES,
) -> tuple[bytes, bytes, int]:
    """流式读取子进程输出并仅保留头尾固定字节窗口，防止大输出耗尽内存。"""
    if stream is None:
        return b"", b"", 0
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
    return bytes(head), bytes(tail), dropped


async def _read_stream_bounded(
    stream: Optional[asyncio.StreamReader],
    head_bytes: int = MAX_STREAM_HEAD_BYTES,
    tail_bytes: int = MAX_STREAM_TAIL_BYTES,
) -> tuple[bytes, int]:
    head, tail, dropped = await _read_stream_bounded_parts(stream, head_bytes, tail_bytes)
    if dropped > 0:
        marker = f"\n... [输出流过长，已丢弃中间 {dropped} 字节] ...\n".encode("utf-8")
        return head + marker + tail, dropped
    return head + tail, 0


def _trim_utf8_boundaries(head: bytes, tail: bytes) -> tuple[bytes, bytes]:
    """在字节窗口截断点裁剪半个 UTF-8 多字节字符，避免整段解码误回退到 GBK。"""
    if head:
        idx = len(head) - 1
        back = 0
        while idx >= 0 and back < 4 and (head[idx] & 0xC0) == 0x80:
            idx -= 1
            back += 1
        if idx >= 0:
            lead = head[idx]
            if lead >= 0xF0:
                expected = 4
            elif lead >= 0xE0:
                expected = 3
            elif lead >= 0xC0:
                expected = 2
            else:
                expected = 1
            if back + 1 < expected:
                head = head[:idx]
    if tail:
        start = 0
        while start < len(tail) and start < 4 and (tail[start] & 0xC0) == 0x80:
            start += 1
        if start > 0:
            tail = tail[start:]
    return head, tail


def _decode_bounded_output(head: bytes, tail: bytes, dropped: int) -> str:
    if dropped <= 0:
        return _decode_output(head + tail)
    clean_head, clean_tail = _trim_utf8_boundaries(head, tail)
    marker = f"\n... [输出流过长，已丢弃中间 {dropped} 字节] ...\n"
    return _decode_output(clean_head) + marker + _decode_output(clean_tail)


async def _kill_process_tree(process: asyncio.subprocess.Process) -> None:
    """超时或取消后强制清理整个子进程树，防止父 shell 先退出后残留孤儿进程。"""
    try:
        if sys.platform == "win32":
            killer = await asyncio.create_subprocess_exec(
                "taskkill", "/F", "/T", "/PID", str(process.pid),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            try:
                await asyncio.wait_for(killer.wait(), timeout=5)
            except asyncio.TimeoutError:
                killer.kill()
                try:
                    await asyncio.wait_for(killer.wait(), timeout=2)
                except (asyncio.TimeoutError, ProcessLookupError):
                    pass
            if process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
        else:
            # POSIX 即使主 shell 已退出也继续对进程组发 SIGKILL，避免孤儿孙进程占用管道
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                pass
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


MAX_BACKGROUND_JOBS = 10
MAX_BACKGROUND_BUFFER_CHARS = 200_000


@dataclass
class BackgroundJob:
    job_id: str
    command: str
    working_dir: str
    process: asyncio.subprocess.Process
    job_obj: Optional[_WindowsJobObject]
    started_at: float = field(default_factory=time.monotonic)
    finished_at: Optional[float] = None
    exit_code: Optional[int] = None
    buffer: str = ""
    total_chars: int = 0
    stopped: bool = False
    job_assigned: bool = False
    reader_task: Optional[asyncio.Task] = None
    done_event: asyncio.Event = field(default_factory=asyncio.Event)

    @property
    def is_running(self) -> bool:
        return not self.done_event.is_set()


class BackgroundJobManager:
    """管理当前会话的后台长耗时命令进程，支持轮询日志、停止与退出清理。"""

    def __init__(self, max_jobs: int = MAX_BACKGROUND_JOBS):
        self.max_jobs = max(1, max_jobs)
        self._jobs: dict[str, BackgroundJob] = {}

    async def start(self, command: str, working_dir: str) -> BackgroundJob:
        if len(self._jobs) >= self.max_jobs:
            exited = [jid for jid, job in self._jobs.items() if not job.is_running]
            for jid in exited:
                self._jobs.pop(jid, None)
                if len(self._jobs) < self.max_jobs:
                    break
        if len(self._jobs) >= self.max_jobs:
            raise RuntimeError("后台任务数已达上限，请先使用 stop_command 停止不再需要的任务。")

        kwargs: dict[str, Any] = {
            "stdin": asyncio.subprocess.DEVNULL,
            "stdout": asyncio.subprocess.PIPE,
            "stderr": asyncio.subprocess.STDOUT,
            "cwd": working_dir,
        }
        if sys.platform != "win32":
            kwargs["start_new_session"] = True

        jobs = self._jobs
        job_obj = _WindowsJobObject() if sys.platform == "win32" else None
        try:
            process = await asyncio.create_subprocess_shell(command, **kwargs)
        except Exception:
            if job_obj is not None:
                job_obj.close()
            raise
        job_assigned = job_obj.assign(process.pid) if job_obj is not None else False

        job_id = f"job_{uuid.uuid4().hex[:8]}"
        job = BackgroundJob(
            job_id=job_id,
            command=command,
            working_dir=working_dir,
            process=process,
            job_obj=job_obj,
            job_assigned=job_assigned,
        )
        job.reader_task = asyncio.create_task(self._drain_job(job))
        if self._jobs is not jobs:
            await self._stop_job(job)
            raise RuntimeError("启动后台任务时会话已重置，任务已停止。")
        self._jobs[job_id] = job
        return job

    async def _drain_job(self, job: BackgroundJob) -> None:
        decoder = codecs.getincrementaldecoder("utf-8")(errors="strict")

        def _append_text(text: str) -> None:
            if not text:
                return
            job.total_chars += len(text)
            combined = job.buffer + text
            if len(combined) > MAX_BACKGROUND_BUFFER_CHARS:
                combined = combined[-MAX_BACKGROUND_BUFFER_CHARS:]
            job.buffer = combined

        try:
            stream = job.process.stdout
            if stream is not None:
                while True:
                    chunk = await stream.read(4096)
                    pending, _ = decoder.getstate()
                    try:
                        text = decoder.decode(chunk, final=not chunk)
                    except UnicodeDecodeError:
                        # UTF-8 可能把上一个分块的末尾字节暂存至本次解码，回退时一并重放。
                        preferred = locale.getpreferredencoding(False) or "utf-8"
                        try:
                            decoder = codecs.getincrementaldecoder(preferred)(errors="replace")
                        except LookupError:
                            decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
                        text = decoder.decode(pending + chunk, final=not chunk)
                    _append_text(text)
                    if not chunk:
                        break
            await job.process.wait()
            job.exit_code = job.process.returncode
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            err_line = f"\n[后台读取异常] {exc}\n"
            job.total_chars += len(err_line)
            job.buffer = (job.buffer + err_line)[-MAX_BACKGROUND_BUFFER_CHARS:]
        finally:
            job.finished_at = time.monotonic()
            if job.exit_code is None:
                job.exit_code = job.process.returncode
            if job.job_obj is not None:
                job.job_obj.close()
                job.job_obj = None
            job.done_event.set()

    def list_jobs(self) -> list[dict[str, Any]]:
        now = time.monotonic()
        items: list[dict[str, Any]] = []
        for job in self._jobs.values():
            end = job.finished_at if job.finished_at is not None else now
            items.append({
                "job_id": job.job_id,
                "command": job.command[:120],
                "status": "running" if job.is_running else ("stopped" if job.stopped else "exited"),
                "exit_code": job.exit_code,
                "elapsed_seconds": round(max(0.0, end - job.started_at), 2),
                "total_chars": job.total_chars,
            })
        return items

    async def wait_or_status(
        self,
        job_id: str,
        *,
        wait_seconds: int = 0,
        tail_lines: int = 80,
        since: Optional[int] = None,
    ) -> Optional[dict[str, Any]]:
        job = self._jobs.get(job_id)
        if job is None:
            return None
        clamped_wait = max(0, min(30, int(wait_seconds or 0)))
        if clamped_wait > 0 and job.is_running:
            try:
                await asyncio.wait_for(job.done_event.wait(), timeout=clamped_wait)
            except asyncio.TimeoutError:
                pass
            if self._jobs.get(job_id) is not job:
                return None

        now = time.monotonic()
        end = job.finished_at if job.finished_at is not None else now
        if since is not None and since >= 0:
            buf_start = max(0, job.total_chars - len(job.buffer))
            rel = max(0, since - buf_start)
            snippet = job.buffer[rel:]
        else:
            lines = job.buffer.splitlines()
            limit = max(1, min(500, int(tail_lines or 80)))
            snippet = "\n".join(lines[-limit:]) if lines else ""
        return {
            "job_id": job.job_id,
            "command": job.command,
            "status": "running" if job.is_running else ("stopped" if job.stopped else "exited"),
            "exit_code": job.exit_code,
            "elapsed_seconds": round(max(0.0, end - job.started_at), 2),
            "cursor": job.total_chars,
            "output": snippet,
        }

    async def stop(self, job_id: str) -> tuple[bool, str]:
        job = self._jobs.get(job_id)
        if job is None:
            return False, f"未找到后台任务：{job_id}"
        return await self._stop_job(job)

    @staticmethod
    async def _stop_job(job: BackgroundJob) -> tuple[bool, str]:
        job_id = job.job_id
        if job.is_running:
            job.stopped = True
            if job.job_obj is not None:
                job.job_obj.terminate()
            if job.job_assigned:
                try:
                    await asyncio.wait_for(job.process.wait(), timeout=2.0)
                except asyncio.TimeoutError:
                    pass
            if not job.job_assigned or job.process.returncode is None:
                await _kill_process_tree(job.process)
            if job.reader_task is not None and not job.reader_task.done():
                try:
                    # 等待输出管道自然 EOF，避免孙进程尚未退出释放 cwd 句柄时就返回
                    await asyncio.wait_for(asyncio.shield(job.reader_task), timeout=2.0)
                except asyncio.TimeoutError:
                    job.reader_task.cancel()
                    try:
                        await job.reader_task
                    except (asyncio.CancelledError, Exception):
                        pass
                except asyncio.CancelledError:
                    job.reader_task.cancel()
                    try:
                        await job.reader_task
                    except (asyncio.CancelledError, Exception):
                        pass
                    raise
                except Exception:
                    pass
            if job.job_obj is not None:
                job.job_obj.close()
                job.job_obj = None
            job.finished_at = job.finished_at or time.monotonic()
            job.exit_code = job.process.returncode
            job.done_event.set()
            return True, f"已停止后台任务 {job_id}（{job.command[:80]}）。"
        return True, f"后台任务 {job_id} 已结束（退出码：{job.exit_code}）。"

    def stop_all_sync(self) -> None:
        """无事件循环上下文下同步终止所有仍在运行的后台任务。"""
        for job in list(self._jobs.values()):
            if not job.is_running:
                continue
            job.stopped = True
            if job.job_obj is not None:
                job.job_obj.terminate()
                job.job_obj.close()
                job.job_obj = None
            if sys.platform != "win32":
                try:
                    os.killpg(job.process.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError, OSError):
                    pass
            if job.process.returncode is None:
                try:
                    job.process.kill()
                except (ProcessLookupError, OSError):
                    pass
            job.finished_at = job.finished_at or time.monotonic()
            job.done_event.set()
        self._jobs = {}

    def detach_jobs(self) -> list[BackgroundJob]:
        """重置会话时同步移出旧任务，避免延迟清理误停新会话的进程。"""
        jobs, self._jobs = self._jobs, {}
        return list(jobs.values())

    async def cleanup_all(self, jobs: Optional[list[BackgroundJob]] = None) -> None:
        if jobs is None:
            jobs = list(self._jobs.values())
        for job in jobs:
            if job.is_running:
                await self._stop_job(job)


class RunCommandTool(Tool):
    name = "run_command"
    description = (
        "Execute a shell command and return the output (for builds, tests, git, package managers). "
        "Prefer dedicated file/search tools (read_file/edit_file/write_file/search_code/search_files) over shell commands for file operations. "
        "When invoking PowerShell on Windows, strictly follow Windows PowerShell 5.1 syntax "
        "(no &&, ||, ??, ?:; chain with `;` and check $LASTEXITCODE/$?; use PowerShell cmdlets instead of POSIX flags). "
        "Set background=true for long-running builds/tests/servers and inspect via check_command/stop_command."
    )

    def __init__(self, job_manager: Optional[BackgroundJobManager] = None):
        self.job_manager = job_manager if job_manager is not None else BackgroundJobManager()

    def get_definition(self) -> ToolDefinition:
        return ToolDefinition(
            name=self.name,
            description=self.description,
            parameters={
                "type": "object",
                "properties": {
                    "command": {
                        "type": "string",
                        "description": (
                            "The command to execute. For PowerShell, strictly use Windows PowerShell 5.1 syntax "
                            "(avoid &&/||/??/?:, use `;` with $LASTEXITCODE/$?, avoid POSIX commands like grep/head/rm -rf)."
                        ),
                    },
                    "timeout": {
                        "type": "integer",
                        "description": "Timeout in seconds for synchronous execution (default 120, max 600).",
                    },
                    "background": {
                        "type": "boolean",
                        "description": "If true, start command in background and return a job_id immediately.",
                    },
                },
                "required": ["command"],
            },
        )

    async def _run_single_command(
        self,
        command: str,
        working_dir: str,
        timeout: int,
        *,
        argv: Optional[list[str]] = None,
    ) -> tuple[int, str]:
        """执行单条命令并返回退出码与输出；提供 argv 时跳过 shell 直接执行。"""
        kwargs: dict[str, Any] = {
            # 将标准输入置为空设备，确保并发工具确认时终端输入不被子进程抢占
            "stdin": asyncio.subprocess.DEVNULL,
            "stdout": asyncio.subprocess.PIPE,
            "stderr": asyncio.subprocess.PIPE,
            "cwd": working_dir,
        }
        if sys.platform != "win32":
            kwargs["start_new_session"] = True

        job = _WindowsJobObject() if sys.platform == "win32" else None
        try:
            if argv:
                process = await asyncio.create_subprocess_exec(*argv, **kwargs)
            else:
                process = await asyncio.create_subprocess_shell(command, **kwargs)
        except Exception:
            if job is not None:
                job.close()
            raise
        if job is not None:
            job.assign(process.pid)

        stdout_parts: Optional[tuple[bytes, bytes, int]] = None
        stderr_parts: Optional[tuple[bytes, bytes, int]] = None
        stdout: bytes = b""
        stderr: bytes = b""
        try:
            if isinstance(process.stdout, asyncio.StreamReader) or isinstance(process.stderr, asyncio.StreamReader):
                stdout_task = _read_stream_bounded_parts(process.stdout)
                stderr_task = _read_stream_bounded_parts(process.stderr)
                stdout_parts, stderr_parts, _ = await asyncio.wait_for(
                    asyncio.gather(stdout_task, stderr_task, process.wait()),
                    timeout=timeout,
                )
            else:
                stdout, stderr = await asyncio.wait_for(
                    process.communicate(),
                    timeout=timeout,
                )
        except asyncio.CancelledError:
            if job is not None:
                job.terminate()
            await _kill_process_tree(process)
            raise
        except asyncio.TimeoutError:
            if job is not None:
                job.terminate()
            await _kill_process_tree(process)
            return -1, f"Command timed out after {timeout} seconds"
        finally:
            if job is not None:
                job.close()

        output = ""
        if stdout_parts is not None:
            head, tail, dropped = stdout_parts
            if head or tail or dropped:
                output += _decode_bounded_output(head, tail, dropped)
        elif stdout:
            output += _decode_output(stdout)
        if stderr_parts is not None:
            head, tail, dropped = stderr_parts
            if head or tail or dropped:
                output += f"\n[STDERR]\n{_decode_bounded_output(head, tail, dropped)}"
        elif stderr:
            output += f"\n[STDERR]\n{_decode_output(stderr)}"

        return process.returncode if process.returncode is not None else -1, output

    async def execute(
        self,
        arguments: dict[str, Any],
        working_dir: str,
        *,
        verified_argv: Optional[list[str]] = None,
    ) -> ToolResult:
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

        if arguments.get("background") is True:
            try:
                job = await self.job_manager.start(command, working_dir)
            except Exception as exc:
                return ToolResult(success=False, output="", error=str(exc))
            return ToolResult(
                success=True,
                output=(
                    f"后台任务已启动：{job.job_id}\n"
                    f"命令：{command}\n"
                    f'请使用 check_command(job_id="{job.job_id}", wait_seconds=5) 查看状态与输出，'
                    f'或使用 stop_command(job_id="{job.job_id}") 终止。'
                ),
                metadata={"job_id": job.job_id},
            )

        if verified_argv is not None:
            exit_code, output = await self._run_single_command(
                command, working_dir, timeout, argv=verified_argv
            )
        else:
            exit_code, output = await self._run_single_command(command, working_dir, timeout)

        # 完整有界输出交由 ToolRegistry/ToolResult.to_message 统一预览与落盘，避免二次截断丢失中间日志
        formatted = f"[Exit code: {exit_code}]\n{output}".strip()
        success = exit_code == 0
        return ToolResult(success=success, output=formatted)


class CheckCommandTool(Tool):
    name = "check_command"
    description = "Inspect status and recent or incremental output of background commands started via run_command(background=true)."

    def __init__(self, job_manager: Optional[BackgroundJobManager] = None):
        self.job_manager = job_manager if job_manager is not None else BackgroundJobManager()

    def get_definition(self) -> ToolDefinition:
        return ToolDefinition(
            name=self.name,
            description=self.description,
            parameters={
                "type": "object",
                "properties": {
                    "job_id": {
                        "type": "string",
                        "description": "Optional background job ID. Omit to list all background jobs.",
                    },
                    "wait_seconds": {
                        "type": "integer",
                        "description": "Optional seconds to wait for completion before returning (max 30).",
                    },
                    "tail_lines": {
                        "type": "integer",
                        "description": "Number of recent lines to return when `since` is omitted (default 80).",
                    },
                    "since": {
                        "type": "integer",
                        "description": "Optional character cursor returned by a previous call for incremental output.",
                    },
                },
                "required": [],
            },
        )

    async def execute(
        self,
        arguments: dict[str, Any],
        working_dir: str,
        *,
        verified_argv: Optional[list[str]] = None,
    ) -> ToolResult:
        job_id = str(arguments.get("job_id") or "").strip()
        if not job_id:
            jobs = self.job_manager.list_jobs()
            if not jobs:
                return ToolResult(True, "当前没有后台任务。", metadata={"command_state": ()})
            lines = ["后台任务列表："]
            for j in jobs:
                lines.append(
                    f"- {j['job_id']} | {j['status']} | 耗时 {j['elapsed_seconds']}s "
                    f"| 退出码: {j['exit_code']} | {j['command']}"
                )
            states = tuple(
                (j["job_id"], j["status"], j["total_chars"], j["exit_code"]) for j in jobs
            )
            return ToolResult(True, "\n".join(lines), metadata={"command_state": states})

        wait_seconds = arguments.get("wait_seconds") or 0
        tail_lines = arguments.get("tail_lines") or 80
        raw_since = arguments.get("since")
        since = int(raw_since) if isinstance(raw_since, int) and not isinstance(raw_since, bool) else None
        status = await self.job_manager.wait_or_status(
            job_id, wait_seconds=wait_seconds, tail_lines=tail_lines, since=since
        )
        if status is None:
            return ToolResult(False, "", f"未找到后台任务：{job_id}")
        header = (
            f"任务: {status['job_id']} | 状态: {status['status']} "
            f"| 退出码: {status['exit_code']} | 耗时: {status['elapsed_seconds']}s "
            f"| cursor: {status['cursor']}"
        )
        body = status["output"] or "（暂无新输出）"
        state = (job_id, status["status"], status["cursor"], status["exit_code"])
        return ToolResult(
            True, f"{header}\n{body}",
            metadata={
                "command_state": (state,),
                "waiting": status["status"] == "running" and int(wait_seconds) > 0,
            },
        )


class StopCommandTool(Tool):
    name = "stop_command"
    description = "Stop a running background command started via run_command(background=true)."

    def __init__(self, job_manager: Optional[BackgroundJobManager] = None):
        self.job_manager = job_manager if job_manager is not None else BackgroundJobManager()

    def get_definition(self) -> ToolDefinition:
        return ToolDefinition(
            name=self.name,
            description=self.description,
            parameters={
                "type": "object",
                "properties": {
                    "job_id": {
                        "type": "string",
                        "description": "Background job ID to stop.",
                    },
                },
                "required": ["job_id"],
            },
        )

    async def execute(
        self,
        arguments: dict[str, Any],
        working_dir: str,
        *,
        verified_argv: Optional[list[str]] = None,
    ) -> ToolResult:
        job_id = str(arguments.get("job_id") or "").strip()
        if not job_id:
            return ToolResult(False, "", "job_id is required.")
        ok, msg = await self.job_manager.stop(job_id)
        return ToolResult(ok, msg if ok else "", "" if ok else msg)
