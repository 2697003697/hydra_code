"""共享安全原语：重解析点校验、受信任可执行文件解析、传输校验与私有权限控制。"""

import ctypes
import ipaddress
import os
import re
import stat
import tempfile
from pathlib import Path
from typing import Optional, Sequence
from urllib.parse import urlsplit

_IO_REPARSE_TAG_MOUNT_POINT = 0xA0000003
_IO_REPARSE_TAG_SYMLINK = 0xA000000C
_FILE_ATTRIBUTE_REPARSE_POINT = 0x0400
_CLOUD_REPARSE_TAG_MASK = 0xFFFF0000
_CLOUD_REPARSE_TAG_PREFIX = 0x90000000

_WIN_ALLOWED_PATH_EXTS = frozenset({".com", ".exe", ".bat", ".cmd"})
_WIN_DEFAULT_EXTS = (".exe", ".com", ".cmd", ".bat")
_BAD_EXE_CHARS = frozenset('/\\:"\'\x00')

_WIN_TOKEN_QUERY = 0x0008
_WIN_TOKEN_USER = 1
_WIN_SE_FILE_OBJECT = 1
_WIN_OWNER_SECURITY_INFORMATION = 0x00000001
_WIN_DACL_SECURITY_INFORMATION = 0x00000004
_WIN_PROTECTED_DACL_SECURITY_INFORMATION = 0x80000000
_WIN_SDDL_REVISION_1 = 1

_TRUSTED_SYSTEM_SIDS = frozenset({"SY", "S-1-5-18", "BA", "S-1-5-32-544"})
_TRUSTED_OWNER_RIGHTS_SIDS = frozenset({"OW", "S-1-3-4"})
_DENY_ACE_TYPES = frozenset({"D", "OD", "XD"})
_ALLOW_ACE_TYPES = frozenset({"A", "OA", "XA", "ZA"})


def is_reparse_or_symlink(path: Path) -> bool:
    """判断路径本身是否为符号链接、Windows 目录联接或其他非云占位符重解析点。"""
    try:
        if path.is_symlink():
            return True
    except OSError:
        return False

    isjunction = getattr(os.path, "isjunction", None)
    if callable(isjunction):
        try:
            if isjunction(path):
                return True
        except OSError:
            pass

    try:
        st = os.lstat(path)
    except OSError:
        return False

    if stat.S_ISLNK(st.st_mode):
        return True

    if os.name == "nt":
        reparse_tag = int(getattr(st, "st_reparse_tag", 0) or 0)
        if reparse_tag in (_IO_REPARSE_TAG_SYMLINK, _IO_REPARSE_TAG_MOUNT_POINT):
            return True
        file_attrs = int(getattr(st, "st_file_attributes", 0) or 0)
        if (
            (file_attrs & _FILE_ATTRIBUTE_REPARSE_POINT)
            and (reparse_tag & _CLOUD_REPARSE_TAG_MASK) != _CLOUD_REPARSE_TAG_PREFIX
        ):
            return True

    return False


def remove_reparse_or_file(path: Path) -> None:
    """移除文件、符号链接或 Windows 目录联接本身，避免对目录联接误调 rmtree。"""
    if is_reparse_or_symlink(path) and not path.is_symlink() and path.is_dir():
        os.rmdir(path)
    else:
        path.unlink()


def _path_is_within(path: Path, root: Path) -> bool:
    if os.name == "nt":
        norm_p = os.path.normcase(str(path))
        norm_r = os.path.normcase(str(root))
        try:
            return os.path.commonpath([norm_p, norm_r]) == norm_r
        except ValueError:
            return False
    return path == root or root in path.parents


def _relative_under_root(path: Path, root: Path) -> Optional[Path]:
    try:
        return path.relative_to(root)
    except ValueError:
        pass
    if os.name == "nt":
        norm_p = os.path.normcase(str(path))
        norm_r = os.path.normcase(str(root))
        try:
            if os.path.commonpath([norm_p, norm_r]) == norm_r:
                rel = os.path.relpath(str(path), str(root))
                return Path() if rel == "." else Path(rel)
        except ValueError:
            return None
    return None


def validate_path_ancestors_under_root(
    path: Path,
    root: Path,
    *,
    allow_leaf_symlink: bool = False,
) -> Optional[str]:
    """逐层校验目标路径祖先链不含符号链接/重解析点且未越出根目录。"""
    try:
        resolved_root = root.resolve()
    except OSError as exc:
        return f"Path traversal denied: unable to resolve workspace root ({exc})"

    rel = _relative_under_root(path, resolved_root)
    if rel is None:
        abs_path = Path(os.path.abspath(str(path)))
        rel = _relative_under_root(abs_path, resolved_root)
    if rel is None:
        return f"Path traversal denied: {path} is outside working directory"

    cur = resolved_root
    for part in rel.parts[:-1]:
        cur = cur / part
        if is_reparse_or_symlink(cur):
            return f"Path traversal denied: ancestor is a symlink or reparse point ({cur})"
        if cur.exists():
            try:
                cur_resolved = cur.resolve()
            except OSError as exc:
                return f"Path traversal denied: unable to inspect ancestor ({exc})"
            if not _path_is_within(cur_resolved, resolved_root):
                return f"Path traversal denied: ancestor resolves outside working directory ({cur})"

    if not rel.parts:
        if is_reparse_or_symlink(resolved_root):
            return f"Path traversal denied: root is a symlink or reparse point ({resolved_root})"
        return None

    leaf = resolved_root / rel
    if is_reparse_or_symlink(leaf):
        if not allow_leaf_symlink:
            return f"Path traversal denied: destination is a symlink or reparse point ({leaf})"
        return None

    if leaf.exists():
        try:
            leaf_resolved = leaf.resolve()
        except OSError as exc:
            return f"Path traversal denied: unable to inspect destination ({exc})"
        if not _path_is_within(leaf_resolved, resolved_root):
            return f"Path traversal denied: {leaf} resolves outside working directory"

    return None


def get_trusted_subprocess_cwd() -> str:
    """返回不受当前工作区控制的受信任子进程工作目录。"""
    if os.name == "nt":
        sys_root = os.environ.get("SystemRoot", "").strip()
        if sys_root and os.path.isdir(sys_root):
            return sys_root
    elif os.path.isdir("/"):
        return "/"
    return tempfile.gettempdir()


def build_isolated_python_env() -> dict[str, str]:
    """剔除所有 PYTHON* 环境变量，防止子解释器被注入模块搜索路径或启动脚本。"""
    return {
        k: v
        for k, v in os.environ.items()
        if not k.upper().startswith("PYTHON")
    }


def _collect_untrusted_roots(
    working_dir: str,
    extra_untrusted_dirs: Sequence[Path | str],
) -> list[Path]:
    candidates: list[Path | str] = []
    try:
        candidates.append(Path.cwd())
    except OSError:
        pass
    if working_dir:
        candidates.append(working_dir)
    candidates.extend(extra_untrusted_dirs)

    roots: list[Path] = []
    seen: set[str] = set()
    for item in candidates:
        if not item:
            continue
        try:
            resolved = Path(item).resolve()
        except OSError:
            continue
        key = os.path.normcase(str(resolved)) if os.name == "nt" else str(resolved)
        if key not in seen:
            seen.add(key)
            roots.append(resolved)
    return roots


def _is_under_any_root(path: Path, roots: Sequence[Path]) -> bool:
    return any(_path_is_within(path, root) for root in roots)


def resolve_trusted_executable(
    name: str,
    *,
    working_dir: str = "",
    extra_untrusted_dirs: Sequence[Path | str] = (),
    win_exts: Optional[Sequence[str]] = None,
) -> Optional[Path]:
    """仅从 PATH 的绝对受信任目录中解析可执行文件，排除 cwd、工作区及相对路径项。"""
    if not isinstance(name, str) or not name:
        return None
    if name in (".", "..") or ".." in name:
        return None
    if any(ch in _BAD_EXE_CHARS or ch.isspace() for ch in name):
        return None

    untrusted_roots = _collect_untrusted_roots(working_dir, extra_untrusted_dirs)
    raw_path = os.environ.get("PATH", "")
    if not raw_path:
        return None

    if os.name == "nt":
        if win_exts is not None:
            exts = tuple(
                ext.lower() if ext.startswith(".") else f".{ext.lower()}"
                for ext in win_exts
                if ext
            )
        else:
            pathext = os.environ.get("PATHEXT", "")
            parsed = [
                part.strip().lower()
                for part in pathext.split(os.pathsep)
                if part.strip()
            ]
            filtered = tuple(ext for ext in parsed if ext in _WIN_ALLOWED_PATH_EXTS)
            exts = filtered or _WIN_DEFAULT_EXTS
    else:
        exts = ("",)

    for raw_entry in raw_path.split(os.pathsep):
        entry = raw_entry.strip()
        if os.name == "nt" and len(entry) >= 2 and entry[0] == '"' and entry[-1] == '"':
            entry = entry[1:-1].strip()
        if not entry or entry in (".", ".."):
            continue
        entry_path = Path(entry)
        if not entry_path.is_absolute():
            continue
        try:
            dir_resolved = entry_path.resolve()
            if not dir_resolved.is_dir():
                continue
        except OSError:
            continue
        if _is_under_any_root(dir_resolved, untrusted_roots):
            continue

        for ext in exts:
            candidate = dir_resolved / f"{name}{ext}"
            try:
                if not candidate.is_file() or not os.access(candidate, os.X_OK):
                    continue
                real = candidate.resolve()
            except OSError:
                continue
            if not real.is_file() or _is_under_any_root(real, untrusted_roots):
                continue
            return real

    return None


def is_loopback_hostname(hostname: str) -> bool:
    """判断主机名是否指向本机回环地址。"""
    cleaned = (hostname or "").strip().lower().rstrip(".")
    if cleaned.startswith("[") and cleaned.endswith("]"):
        cleaned = cleaned[1:-1]
    if not cleaned:
        return False
    if cleaned == "localhost":
        return True
    try:
        addr = ipaddress.ip_address(cleaned)
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return addr.ipv4_mapped.is_loopback
    return addr.is_loopback


def validate_provider_base_url(value: str, *, allow_insecure_http: bool = False) -> str:
    """校验模型服务商 URL，默认禁止对非回环地址使用明文 HTTP。"""
    url = (value or "").strip()
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError as exc:
        raise ValueError("base_url 必须是包含有效主机和端口的 HTTP(S) 地址。") from exc

    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https") or not parsed.hostname or port == 0:
        raise ValueError("base_url 必须是包含有效主机和端口的 HTTP(S) 地址。")

    if scheme == "http" and not is_loopback_hostname(parsed.hostname) and not allow_insecure_http:
        raise ValueError(
            "远程模型接口必须使用 HTTPS，避免明文传输 API 密钥与提示词；"
            "仅本机回环地址默认允许 HTTP。如确需连接内网 HTTP 服务，请显式启用 allow_insecure_http。"
        )
    return url


def _split_sddl_sections(sddl: str) -> dict[str, str]:
    """在括号外切分 SDDL 顶层段（O:/G:/D:/S:），避免把 SID 中的 S-1-5-... 误当段标记。"""
    sections: dict[str, str] = {}
    markers: list[tuple[int, str]] = []
    depth = 0
    n = len(sddl)
    i = 0
    while i < n:
        ch = sddl[i]
        if ch == "(":
            depth += 1
        elif ch == ")" and depth > 0:
            depth -= 1
        elif depth == 0 and ch in ("O", "G", "D", "S") and i + 1 < n and sddl[i + 1] == ":":
            markers.append((i, ch))
            i += 2
            continue
        i += 1
    for idx, (pos, key) in enumerate(markers):
        end = markers[idx + 1][0] if idx + 1 < len(markers) else n
        sections[key] = sddl[pos + 2 : end]
    return sections


def verify_windows_private_sddl(sddl: str, user_sid: str) -> tuple[bool, str]:
    """核验 Windows SDDL 的属主与全部允许 ACE 主体仅限当前用户及系统/管理员。"""
    if not sddl or not user_sid:
        return False, "缺少 SDDL 或当前用户 SID。"
    sections = _split_sddl_sections(sddl.strip())
    owner = sections.get("O", "").strip().upper()
    if not owner:
        return False, "SDDL 缺少属主信息。"

    norm_user = user_sid.strip().upper()
    allowed_owners = _TRUSTED_SYSTEM_SIDS | {norm_user}
    if owner not in allowed_owners:
        return False, f"文件属主不受信任: {owner}"

    if "D" not in sections:
        return False, "SDDL 缺少 DACL。"
    dacl = sections["D"].strip()
    if not dacl or dacl.upper().startswith("NO_ACCESS_CONTROL"):
        return False, "检测到空 DACL（所有用户均可访问）。"

    aces = re.findall(r"\(([^()]*)\)", dacl)
    if not aces:
        return False, "DACL 未包含任何有效的访问控制项。"

    allowed_trustees = allowed_owners | _TRUSTED_OWNER_RIGHTS_SIDS
    allow_count = 0
    for ace in aces:
        parts = ace.split(";")
        if len(parts) < 6:
            return False, f"无法解析的 ACE: {ace}"
        ace_type = parts[0].strip().upper()
        if ace_type in _DENY_ACE_TYPES:
            continue
        if ace_type not in _ALLOW_ACE_TYPES:
            return False, f"检测到未识别的访问控制项类型: {ace_type}"
        trustee = parts[5].strip().upper()
        if trustee not in allowed_trustees:
            return False, f"检测到未授权主体访问权限: {trustee}"
        allow_count += 1

    if allow_count == 0:
        return False, "DACL 不包含任何受信任主体的允许项。"
    return True, ""


def _apply_windows_private_acl(path: Path, *, is_dir: bool) -> None:
    from ctypes import wintypes

    advapi32 = ctypes.windll.advapi32
    kernel32 = ctypes.windll.kernel32

    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    advapi32.OpenProcessToken.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.HANDLE),
    ]
    advapi32.OpenProcessToken.restype = wintypes.BOOL
    advapi32.GetTokenInformation.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    advapi32.GetTokenInformation.restype = wintypes.BOOL
    advapi32.ConvertSidToStringSidW.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(wintypes.LPWSTR),
    ]
    advapi32.ConvertSidToStringSidW.restype = wintypes.BOOL
    advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.c_void_p,
    ]
    advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wintypes.BOOL
    advapi32.GetSecurityDescriptorDacl.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(wintypes.BOOL),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(wintypes.BOOL),
    ]
    advapi32.GetSecurityDescriptorDacl.restype = wintypes.BOOL
    advapi32.SetNamedSecurityInfoW.argtypes = [
        wintypes.LPWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
    ]
    advapi32.SetNamedSecurityInfoW.restype = wintypes.DWORD
    advapi32.GetNamedSecurityInfoW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p),
    ]
    advapi32.GetNamedSecurityInfoW.restype = wintypes.DWORD
    advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW.argtypes = [
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.LPWSTR),
        ctypes.c_void_p,
    ]
    advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW.restype = wintypes.BOOL

    token = wintypes.HANDLE()
    if not advapi32.OpenProcessToken(
        kernel32.GetCurrentProcess(), _WIN_TOKEN_QUERY, ctypes.byref(token)
    ):
        raise PermissionError("无法打开当前进程令牌以设置私有目录 ACL。")
    try:
        needed = wintypes.DWORD(0)
        advapi32.GetTokenInformation(token, _WIN_TOKEN_USER, None, 0, ctypes.byref(needed))
        if needed.value == 0:
            raise PermissionError("无法获取当前进程用户 SID 长度。")
        buf = ctypes.create_string_buffer(needed.value)
        if not advapi32.GetTokenInformation(
            token, _WIN_TOKEN_USER, buf, needed.value, ctypes.byref(needed)
        ):
            raise PermissionError("无法读取当前进程用户 SID。")
        sid_ptr = ctypes.c_void_p.from_buffer_copy(buf.raw[: ctypes.sizeof(ctypes.c_void_p)])
        str_sid = wintypes.LPWSTR()
        if not advapi32.ConvertSidToStringSidW(sid_ptr, ctypes.byref(str_sid)):
            raise PermissionError("无法转换当前进程用户 SID。")
        try:
            user_sid = str_sid.value or ""
        finally:
            if str_sid.value is not None:
                kernel32.LocalFree(str_sid)
    finally:
        kernel32.CloseHandle(token)

    flags = "OICI" if is_dir else ""
    sddl = f"D:P(A;{flags};FA;;;{user_sid})(A;{flags};FA;;;SY)(A;{flags};FA;;;BA)"
    target = str(path)

    sec_desc = ctypes.c_void_p()
    if not advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        sddl, _WIN_SDDL_REVISION_1, ctypes.byref(sec_desc), None
    ):
        raise PermissionError(f"无法构建私有安全描述符: {path}")
    try:
        dacl_present = wintypes.BOOL()
        dacl_ptr = ctypes.c_void_p()
        dacl_defaulted = wintypes.BOOL()
        if not advapi32.GetSecurityDescriptorDacl(
            sec_desc,
            ctypes.byref(dacl_present),
            ctypes.byref(dacl_ptr),
            ctypes.byref(dacl_defaulted),
        ) or not dacl_present.value:
            raise PermissionError(f"无法提取私有 DACL: {path}")
        rc = advapi32.SetNamedSecurityInfoW(
            target,
            _WIN_SE_FILE_OBJECT,
            _WIN_DACL_SECURITY_INFORMATION | _WIN_PROTECTED_DACL_SECURITY_INFORMATION,
            None,
            None,
            dacl_ptr,
            None,
        )
        if rc != 0:
            raise PermissionError(f"设置私有 ACL 失败（错误码 {rc}）: {path}")
    finally:
        if sec_desc.value:
            kernel32.LocalFree(sec_desc)

    actual_sd = ctypes.c_void_p()
    info_flags = _WIN_OWNER_SECURITY_INFORMATION | _WIN_DACL_SECURITY_INFORMATION
    rc = advapi32.GetNamedSecurityInfoW(
        target, _WIN_SE_FILE_OBJECT, info_flags, None, None, None, None, ctypes.byref(actual_sd)
    )
    if rc != 0 or not actual_sd.value:
        raise PermissionError(f"回读 ACL 失败（错误码 {rc}）: {path}")
    try:
        sddl_out = wintypes.LPWSTR()
        if not advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW(
            actual_sd, _WIN_SDDL_REVISION_1, info_flags, ctypes.byref(sddl_out), None
        ):
            raise PermissionError(f"转换回读 ACL 失败: {path}")
        try:
            actual_sddl = sddl_out.value or ""
        finally:
            if sddl_out.value is not None:
                kernel32.LocalFree(sddl_out)
    finally:
        kernel32.LocalFree(actual_sd)

    # 沙箱等环境下 SetNamedSecurityInfoW 可能保留继承标记，但实际属主与允许主体仍须严格受限。
    ok, reason = verify_windows_private_sddl(actual_sddl, user_sid)
    if not ok:
        raise PermissionError(f"拒绝在权限过宽的位置写入私有会话数据（{reason}）: {path}")


def ensure_private_permissions(path: Path, *, is_dir: bool = False) -> None:
    """强制并核验目录或文件仅当前用户（及 Windows SYSTEM/Administrators）可访问。"""
    if is_reparse_or_symlink(path):
        raise PermissionError(f"拒绝使用符号链接或重解析点作为私有存储路径: {path}")

    if os.name == "nt":
        _apply_windows_private_acl(path, is_dir=is_dir)
        return

    mode = 0o700 if is_dir else 0o600
    os.chmod(path, mode)
    st = path.lstat()
    if hasattr(os, "getuid") and st.st_uid != os.getuid():
        raise PermissionError(f"私有存储路径属主不匹配: {path}")
    if (st.st_mode & 0o077) != 0:
        raise PermissionError(f"私有存储路径权限过宽（{oct(st.st_mode & 0o777)}）: {path}")
