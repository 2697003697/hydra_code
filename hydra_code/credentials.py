"""本机凭据安全存储层：支持 Windows 原生 DPAPI 加密文件、环境变量引用及可选系统 keyring。"""

import base64
import ctypes
import json
import os
import re
import sys
import uuid
from pathlib import Path
from typing import Any, Optional

KEYRING_SERVICE = "hydra-code"
SECRETS_FILE_NAME = ".hydra-code-secrets.json"
REF_PREFIX_DPAPI = "dpapi:"
REF_PREFIX_KEYRING = "keyring:"
REF_PREFIX_ENV = "env:"
_CRYPTPROTECT_UI_FORBIDDEN = 0x01
_SAFE_KEY_ID_RE = re.compile(r"[^a-zA-Z0-9_.-]")
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def get_secrets_path() -> Path:
    """动态返回加密凭据文件路径（支持 HYDRA_HOME 覆盖，默认位于用户主目录）。"""
    override = os.environ.get("HYDRA_HOME", "").strip()
    base = Path(override).expanduser() if override else Path.home()
    return base / SECRETS_FILE_NAME


def parse_secret_ref(ref: Any) -> Optional[tuple[str, str]]:
    """解析凭据引用并返回 (backend, target)；拒绝明文密钥与非法引用格式。"""
    if not isinstance(ref, str):
        return None
    text = ref.strip()
    if text.startswith(REF_PREFIX_DPAPI):
        key_id = text[len(REF_PREFIX_DPAPI):].strip()
        if not key_id or _SAFE_KEY_ID_RE.search(key_id):
            return None
        return "dpapi", key_id
    if text.startswith(REF_PREFIX_KEYRING):
        key_id = text[len(REF_PREFIX_KEYRING):].strip()
        if not key_id or _SAFE_KEY_ID_RE.search(key_id):
            return None
        return "keyring", key_id
    if text.startswith(REF_PREFIX_ENV):
        var_name = text[len(REF_PREFIX_ENV):].strip()
        if not _ENV_NAME_RE.match(var_name):
            return None
        return "env", var_name
    return None


def is_valid_secret_ref(ref: Any) -> bool:
    """判断字符串是否为受支持的非明文凭据引用。"""
    return parse_secret_ref(ref) is not None


def mask_secret(secret: Optional[str]) -> str:
    """仅保留首尾少量字符用于状态展示，严禁暴露完整密钥。"""
    if not secret:
        return ""
    if len(secret) <= 8:
        return "****"
    return f"{secret[:3]}****{secret[-4:]}"


def _sanitize_key_id(key_id: str) -> str:
    cleaned = _SAFE_KEY_ID_RE.sub("_", (key_id or "").strip()).strip("._-")
    return cleaned


def is_dpapi_available() -> bool:
    """检查当前环境是否支持 Windows 原生 DPAPI 加密。"""
    if sys.platform != "win32":
        return False
    windll = getattr(ctypes, "windll", None)
    return windll is not None and hasattr(windll, "crypt32") and hasattr(windll, "kernel32")


def _dpapi_protect(raw: bytes) -> bytes:
    from ctypes import wintypes

    class _DATA_BLOB(ctypes.Structure):
        _fields_ = [
            ("cbData", wintypes.DWORD),
            ("pbData", ctypes.POINTER(ctypes.c_char)),
        ]

    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB),
        wintypes.LPCWSTR,
        ctypes.POINTER(_DATA_BLOB),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_DATA_BLOB),
    ]
    crypt32.CryptProtectData.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    buf = ctypes.create_string_buffer(raw, len(raw))
    in_blob = _DATA_BLOB(len(raw), buf)
    out_blob = _DATA_BLOB()
    ok = crypt32.CryptProtectData(
        ctypes.byref(in_blob),
        KEYRING_SERVICE,
        None,
        None,
        None,
        _CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(out_blob),
    )
    if not ok:
        raise OSError("Windows DPAPI 加密失败。")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        if out_blob.pbData:
            kernel32.LocalFree(out_blob.pbData)


def _dpapi_unprotect(blob: bytes) -> bytes:
    from ctypes import wintypes

    class _DATA_BLOB(ctypes.Structure):
        _fields_ = [
            ("cbData", wintypes.DWORD),
            ("pbData", ctypes.POINTER(ctypes.c_char)),
        ]

    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB),
        ctypes.POINTER(wintypes.LPWSTR),
        ctypes.POINTER(_DATA_BLOB),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_DATA_BLOB),
    ]
    crypt32.CryptUnprotectData.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    buf = ctypes.create_string_buffer(blob, len(blob))
    in_blob = _DATA_BLOB(len(blob), buf)
    out_blob = _DATA_BLOB()
    ok = crypt32.CryptUnprotectData(
        ctypes.byref(in_blob),
        None,
        None,
        None,
        None,
        _CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(out_blob),
    )
    if not ok:
        raise OSError("Windows DPAPI 解密失败。")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        if out_blob.pbData:
            kernel32.LocalFree(out_blob.pbData)


def _load_dpapi_store(*, strict: bool = False) -> dict[str, str]:
    path = get_secrets_path()
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError:
        if strict:
            raise
        return {}
    except (UnicodeError, json.JSONDecodeError) as exc:
        if strict:
            raise RuntimeError(
                f"加密凭据文件 {path} 损坏或无法解析，已中止写入以防覆盖已有密钥。"
            ) from exc
        return {}
    if not isinstance(data, dict) or not isinstance(data.get("secrets"), dict):
        if strict:
            raise RuntimeError(
                f"加密凭据文件 {path} 结构异常，已中止写入以防覆盖已有密钥。"
            )
        return {}
    raw_secrets = data["secrets"]
    return {
        str(k): str(v)
        for k, v in raw_secrets.items()
        if isinstance(k, str) and isinstance(v, str)
    }


def _save_dpapi_store(secrets: dict[str, str]) -> None:
    path = get_secrets_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": 1,
        "backend": "dpapi",
        "secrets": secrets,
    }
    content = json.dumps(payload, ensure_ascii=False, indent=2)
    tmp_path = path.parent / f".{path.name.lstrip('.')}.{uuid.uuid4().hex[:8]}.tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def is_keyring_available() -> bool:
    """探测系统是否已安装可用的 keyring 后端（排除 fail/null 占位实现）。"""
    try:
        import keyring
    except ImportError:
        return False
    try:
        backend = keyring.get_keyring()
        priority = float(getattr(backend, "priority", 0) or 0)
        cls_name = type(backend).__name__.lower()
        if priority <= 0 or "fail" in cls_name or "null" in cls_name:
            return False
        return True
    except Exception:
        return False


class CredentialStore:
    """统一管理 API 密钥引用与本机加密存储（DPAPI / 可选 keyring / env）。"""

    def preferred_backend(self) -> str:
        if is_keyring_available():
            return "keyring"
        if is_dpapi_available():
            return "dpapi"
        return "env"

    def get_backend_info(self) -> dict[str, Any]:
        return {
            "backend": self.preferred_backend(),
            "dpapi_available": is_dpapi_available(),
            "keyring_available": is_keyring_available(),
            "secrets_file": str(get_secrets_path()),
        }

    def set_secret(self, key_id: str, secret: str, *, backend: Optional[str] = None) -> str:
        safe_id = _sanitize_key_id(key_id)
        if not safe_id:
            raise ValueError("凭据标识不能为空。")
        value = (secret or "").strip()
        if not value:
            raise ValueError("API 密钥不能为空。")

        chosen = (backend or self.preferred_backend()).lower()
        if chosen == "keyring":
            if not is_keyring_available():
                raise RuntimeError("当前环境未安装可用的 keyring 后端，请改用 dpapi 或 env: 环境变量引用。")
            import keyring

            keyring.set_password(KEYRING_SERVICE, safe_id, value)
            return f"{REF_PREFIX_KEYRING}{safe_id}"

        if chosen == "dpapi":
            if not is_dpapi_available():
                raise RuntimeError("当前系统不支持 Windows DPAPI，请使用 env:<变量名> 或安装 keyring。")
            encrypted = _dpapi_protect(value.encode("utf-8"))
            encoded = base64.b64encode(encrypted).decode("ascii")
            store = _load_dpapi_store(strict=True)
            store[safe_id] = encoded
            _save_dpapi_store(store)
            return f"{REF_PREFIX_DPAPI}{safe_id}"

        raise RuntimeError(
            "当前环境无可用的本机加密凭据库，请在配置中使用 env:<环境变量名> 引用密钥。"
        )

    def get_secret(self, ref: Optional[str]) -> Optional[str]:
        parsed = parse_secret_ref(ref)
        if parsed is None:
            return None
        scheme, target = parsed
        if scheme == "env":
            val = os.environ.get(target, "")
            return val.strip() or None
        if scheme == "dpapi":
            if not is_dpapi_available():
                return None
            encoded = _load_dpapi_store().get(target)
            if not encoded:
                return None
            try:
                blob = base64.b64decode(encoded.encode("ascii"))
                return _dpapi_unprotect(blob).decode("utf-8").strip() or None
            except (ValueError, UnicodeError, OSError):
                return None
        if scheme == "keyring":
            if not is_keyring_available():
                return None
            try:
                import keyring

                val = keyring.get_password(KEYRING_SERVICE, target)
                return val.strip() if isinstance(val, str) and val.strip() else None
            except Exception:
                return None
        return None

    def delete_secret(self, ref: Optional[str]) -> bool:
        parsed = parse_secret_ref(ref)
        if parsed is None:
            return False
        scheme, target = parsed
        if scheme == "dpapi":
            store = _load_dpapi_store(strict=True)
            if target not in store:
                return False
            store.pop(target, None)
            _save_dpapi_store(store)
            return True
        if scheme == "keyring":
            if not is_keyring_available():
                return False
            try:
                import keyring

                keyring.delete_password(KEYRING_SERVICE, target)
                return True
            except Exception:
                return False
        return False

    def describe_ref(self, ref: Optional[str]) -> dict[str, Any]:
        parsed = parse_secret_ref(ref)
        if parsed is None:
            return {
                "configured": False,
                "ref": "",
                "source": "none",
                "hint": "",
            }
        scheme, _ = parsed
        secret = self.get_secret(ref)
        return {
            "configured": bool(secret),
            "ref": (ref or "").strip(),
            "source": scheme,
            "hint": mask_secret(secret),
        }


credential_store = CredentialStore()
