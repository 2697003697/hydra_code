"""文件工具与代码库扫描共用的文本编码识别。"""

import codecs
import locale
from pathlib import Path


def bom_encoding(raw: bytes) -> str | None:
    # UTF-32 LE 和 UTF-16 LE 的前两个字节相同。
    if raw.startswith((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)):
        return "utf-32"
    if raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return "utf-16"
    if raw.startswith(codecs.BOM_UTF8):
        return "utf-8-sig"
    return None


def detect_text_encoding(path: Path, sample_bytes: int = 65536) -> tuple[str, str]:
    """按 BOM、UTF-8、GB18030 与系统编码顺序探测文本文件编码。"""
    try:
        with open(path, "rb") as f:
            raw = f.read(sample_bytes)
    except OSError:
        return "utf-8", "strict"
    return _detect_sample(raw, truncated=len(raw) == sample_bytes)


def decode_preview(raw: bytes) -> str:
    """用与文件工具一致的编码展示磁盘内容和内存快照。"""
    encoding, _ = _detect_sample(raw[:65536], truncated=len(raw) > 65536)
    return raw.decode(encoding, errors="replace")


def _detect_sample(raw: bytes, *, truncated: bool) -> tuple[str, str]:
    encoding = bom_encoding(raw)
    if encoding:
        return encoding, "strict"

    candidates: list[str] = ["utf-8", "gb18030"]
    preferred = locale.getpreferredencoding(False) or ""
    if preferred and preferred.lower() not in ("utf-8", "utf8", "gb18030", "gbk", "gb2312", "cp936"):
        candidates.append(preferred)

    for enc in candidates:
        try:
            raw.decode(enc, errors="strict")
            return enc, "strict"
        except LookupError:
            continue
        except UnicodeDecodeError as exc:
            # 样本边界恰好切断多字节字符时裁去末尾残字节再试一次
            if truncated and (exc.reason == "unexpected end of data" or len(raw) - exc.start <= 4):
                trimmed = raw[:exc.start]
                if trimmed:
                    try:
                        trimmed.decode(enc, errors="strict")
                        return enc, "strict"
                    except (LookupError, UnicodeDecodeError):
                        pass
            continue

    return "utf-8", "replace"
