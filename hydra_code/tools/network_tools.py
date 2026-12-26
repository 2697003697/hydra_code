"""
网络读取工具。
"""

import asyncio
import ipaddress
import json
import re
import socket
import zlib
from typing import Any, Optional
from urllib.parse import urlparse, urlunparse
from xml.etree import ElementTree

import httpx

from ..clients.base import ToolDefinition
from .base import Tool, ToolResult

_BLOCKED_HOSTS = {
    "localhost",
    "127.0.0.1",
    "0.0.0.0",
    "::1",
    "metadata.google.internal",
    "metadata.goog",
}
_BLOCKED_SUFFIXES = (".localhost", ".local", ".internal")
_BLOCKED_PREFIXES = (
    "169.254.", "10.", "192.168.", "172.16.", "172.17.", "172.18.",
    "172.19.", "172.20.", "172.21.", "172.22.", "172.23.",
    "172.24.", "172.25.", "172.26.", "172.27.", "172.28.",
    "172.29.", "172.30.", "172.31.",
)
_REDIRECT_STATUS_CODES = {301, 302, 303, 307, 308}
MAX_REDIRECTS = 5
MAX_RESPONSE_BYTES = 2 * 1024 * 1024  # 2 MB


def _is_blocked_ip(ip_str: str) -> bool:
    """判断 IP 地址是否属于本地、内网、链路本地、保留或未指定网段。"""
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return True

    candidates = [ip]
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        candidates.append(ip.ipv4_mapped)

    for addr in candidates:
        if (
            addr.is_private
            or addr.is_loopback
            or addr.is_link_local
            or addr.is_reserved
            or addr.is_multicast
            or addr.is_unspecified
        ):
            return True
    return False


def _is_safe_url(url: str) -> bool:
    """校验 URL 协议与字面主机名是否安全（拦截内网与本地地址，防止 SSRF）。"""
    try:
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https"):
            return False
        hostname = (parsed.hostname or "").strip().lower().rstrip(".")
        if not hostname:
            return False
        if hostname in _BLOCKED_HOSTS or hostname.endswith(_BLOCKED_SUFFIXES):
            return False
        try:
            ipaddress.ip_address(hostname)
            return not _is_blocked_ip(hostname)
        except ValueError:
            for prefix in _BLOCKED_PREFIXES:
                if hostname.startswith(prefix):
                    return False
        return True
    except Exception:
        return False


async def _resolve_and_check_host(hostname: str, port: int) -> Optional[str]:
    """解析目标域名 DNS，确认全部解析结果均为公网地址并返回首个安全 IP；失败或受限返回 None。"""
    host = (hostname or "").strip().lower().rstrip(".")
    if not host:
        return None
    try:
        ipaddress.ip_address(host)
        return None if _is_blocked_ip(host) else host
    except ValueError:
        pass

    try:
        infos = await asyncio.to_thread(
            socket.getaddrinfo, host, port, type=socket.SOCK_STREAM
        )
    except (socket.gaierror, OSError):
        return None

    if not infos:
        return None

    verified_v4: Optional[str] = None
    verified_v6: Optional[str] = None
    for info in infos:
        sockaddr = info[4]
        if not sockaddr:
            return None
        ip_str = sockaddr[0]
        if _is_blocked_ip(ip_str):
            return None
        try:
            addr = ipaddress.ip_address(ip_str)
            if isinstance(addr, ipaddress.IPv4Address) and verified_v4 is None:
                verified_v4 = ip_str
            elif isinstance(addr, ipaddress.IPv6Address) and verified_v6 is None:
                verified_v6 = ip_str
        except ValueError:
            return None
    return verified_v4 or verified_v6


def _build_pinned_request(url: str, verified_ip: str) -> tuple[str, dict[str, str], dict[str, Any]]:
    """构造固定到已验证 IP 的连接 URL、Host 头与 TLS SNI 扩展，防止 DNS 重绑定。"""
    parsed = urlparse(url)
    ip_host = f"[{verified_ip}]" if ":" in verified_ip else verified_ip
    netloc = f"{ip_host}:{parsed.port}" if parsed.port else ip_host
    pinned_url = urlunparse(parsed._replace(netloc=netloc))
    headers = {
        "Host": parsed.netloc,
        "Accept-Encoding": "identity",
    }
    extensions: dict[str, Any] = {}
    hostname = (parsed.hostname or "").strip()
    if parsed.scheme == "https" and hostname:
        extensions["sni_hostname"] = hostname
    return pinned_url, headers, extensions


async def _read_bounded_body(response: Any, max_bytes: int = MAX_RESPONSE_BYTES) -> tuple[bytes, bool]:
    """按原始字节与解压后字节双重上限流式读取响应体，防压缩炸弹耗尽内存。"""
    encoding = (response.headers.get("content-encoding") or "").strip().lower()
    if encoding in ("", "identity"):
        decomp = None
    elif encoding == "gzip":
        decomp = zlib.decompressobj(16 + zlib.MAX_WBITS)
    elif encoding == "deflate":
        decomp = zlib.decompressobj(zlib.MAX_WBITS)
    else:
        raise ValueError(f"Unsupported content-encoding: {encoding}")

    iterator_fn = getattr(response, "aiter_raw", None)
    if not callable(iterator_fn):
        iterator_fn = response.aiter_bytes

    raw_read = 0
    total_out = 0
    chunks: list[bytes] = []
    truncated = False

    async for raw_chunk in iterator_fn():
        if not raw_chunk:
            continue
        raw_remaining = max_bytes - raw_read
        if len(raw_chunk) > raw_remaining:
            raw_chunk = raw_chunk[:raw_remaining]
            truncated = True
        raw_read += len(raw_chunk)

        if decomp is None:
            chunks.append(raw_chunk)
            total_out += len(raw_chunk)
        else:
            out_remaining = max_bytes - total_out
            try:
                piece = decomp.decompress(raw_chunk, out_remaining + 1)
            except zlib.error as exc:
                raise ValueError(f"Invalid compressed response body: {exc}") from exc
            if len(piece) > out_remaining:
                chunks.append(piece[:out_remaining])
                total_out += out_remaining
                truncated = True
                break
            chunks.append(piece)
            total_out += len(piece)
            if decomp.unconsumed_tail:
                truncated = True
                break

        if raw_read >= max_bytes or total_out >= max_bytes:
            if truncated or total_out >= max_bytes:
                truncated = True
            break

    if decomp is not None and not truncated and total_out < max_bytes:
        try:
            tail = decomp.flush()
        except zlib.error as exc:
            raise ValueError(f"Invalid compressed response tail: {exc}") from exc
        if tail:
            out_remaining = max_bytes - total_out
            if len(tail) > out_remaining:
                chunks.append(tail[:out_remaining])
                truncated = True
            else:
                chunks.append(tail)

    return b"".join(chunks), truncated


def _decode_response_bytes(data: bytes, encoding: str | None) -> str:
    """按响应头编码（缺省 UTF-8）安全解码响应体字节。"""
    candidates = []
    if encoding:
        candidates.append(encoding)
    candidates.append("utf-8")
    for enc in candidates:
        try:
            return data.decode(enc)
        except (LookupError, UnicodeDecodeError):
            continue
    return data.decode("utf-8", errors="replace")


def extract_text_from_html(html: str) -> str:
    """从 HTML 中提取可读正文，剔除脚本、样式与布局标签。"""
    html = re.sub(r'<script[^>]*>.*?</script>', '', html, flags=re.DOTALL | re.IGNORECASE)
    html = re.sub(r'<style[^>]*>.*?</style>', '', html, flags=re.DOTALL | re.IGNORECASE)
    html = re.sub(r'<nav[^>]*>.*?</nav>', '', html, flags=re.DOTALL | re.IGNORECASE)
    html = re.sub(r'<footer[^>]*>.*?</footer>', '', html, flags=re.DOTALL | re.IGNORECASE)
    html = re.sub(r'<header[^>]*>.*?</header>', '', html, flags=re.DOTALL | re.IGNORECASE)
    html = re.sub(r'<aside[^>]*>.*?</aside>', '', html, flags=re.DOTALL | re.IGNORECASE)
    html = re.sub(r'<!--.*?-->', '', html, flags=re.DOTALL)
    html = re.sub(r'<[^>]+>', ' ', html)
    html = re.sub(r'\s+', ' ', html)
    html = re.sub(r'\n\s*\n', '\n\n', html)
    return html.strip()


def parse_rss_feed(xml_content: str) -> str | None:
    """解析 RSS/Atom 订阅源并提取条目摘要。"""
    try:
        root = ElementTree.fromstring(xml_content)
    except ElementTree.ParseError:
        return None
    
    results = []
    
    atom_ns = '{http://www.w3.org/2005/Atom}'
    
    if root.tag == f'{atom_ns}feed':
        entries = root.findall(f'{atom_ns}entry')
        for entry in entries[:10]:
            title_elem = entry.find(f'{atom_ns}title')
            link_elem = entry.find(f'{atom_ns}link')
            summary_elem = entry.find(f'{atom_ns}summary') or entry.find(f'{atom_ns}content')
            
            title = title_elem.text if title_elem is not None else "无标题"
            link = link_elem.get('href') if link_elem is not None else ""
            summary = ""
            if summary_elem is not None and summary_elem.text:
                summary = summary_elem.text[:300]
                if len(summary_elem.text) > 300:
                    summary += "..."
            
            results.append(f"### {title}\n{summary}\n链接: {link}\n")
    
    elif root.tag == 'rss' or root.tag.endswith('rss'):
        channel = root.find('channel')
        if channel is not None:
            items = channel.findall('item')
            for item in items[:10]:
                title_elem = item.find('title')
                link_elem = item.find('link')
                desc_elem = item.find('description')
                
                title = title_elem.text if title_elem is not None else "无标题"
                link = link_elem.text if link_elem is not None else ""
                desc = ""
                if desc_elem is not None and desc_elem.text:
                    desc = re.sub(r'<[^>]+>', '', desc_elem.text)[:300]
                    if len(desc_elem.text) > 300:
                        desc += "..."
                
                results.append(f"### {title}\n{desc}\n链接: {link}\n")
    
    if results:
        return "# RSS/Atom Feed 内容\n\n" + "\n---\n".join(results)
    return None


def smart_truncate(text: str, max_length: int = 4000) -> str:
    """按段落或句号边界智能截断超长文本。"""
    if len(text) <= max_length:
        return text
    
    truncated = text[:max_length]
    
    last_para = truncated.rfind('\n\n')
    last_sentence = truncated.rfind('。')
    last_period = truncated.rfind('.')
    
    cut_point = max(last_para, last_sentence, last_period)
    if cut_point > max_length * 0.7:
        truncated = truncated[:cut_point + 1]
    
    return truncated + f"\n\n... [内容已截断，原始长度: {len(text)} 字符]"


class FetchUrlTool(Tool):
    name = "fetch_url"
    description = "Fetch content from a URL. Automatically extracts readable text from HTML or parses RSS feeds. Use max_length to control output size."

    def get_definition(self) -> ToolDefinition:
        return ToolDefinition(
            name=self.name,
            description=self.description,
            parameters={
                "type": "object",
                "properties": {
                    "url": {
                        "type": "string",
                        "description": "The URL to fetch.",
                    },
                    "timeout": {
                        "type": "integer",
                        "description": "Timeout in seconds. Default is 30.",
                    },
                    "max_length": {
                        "type": "integer",
                        "description": "Maximum length of returned content in characters. Default is 4000. Set higher for detailed content.",
                    },
                    "raw": {
                        "type": "boolean",
                        "description": "If true, return raw content without processing. Default is false.",
                    },
                },
                "required": ["url"],
            },
        )

    async def execute(self, arguments: dict[str, Any], working_dir: str) -> ToolResult:
        url = (arguments.get("url") or "").strip()
        raw_timeout = arguments.get("timeout")
        try:
            timeout = int(raw_timeout) if raw_timeout is not None else 30
        except (TypeError, ValueError):
            timeout = 30
        timeout = max(1, min(timeout, 120))

        raw_max_length = arguments.get("max_length")
        try:
            max_length = int(raw_max_length) if raw_max_length is not None else 4000
        except (TypeError, ValueError):
            max_length = 4000
        max_length = max(100, min(max_length, 50000))

        raw_mode = bool(arguments.get("raw", False))

        if not url:
            return ToolResult(success=False, output="", error="No URL provided")

        if "://" not in url:
            url = "https://" + url

        try:
            async with httpx.AsyncClient(
                timeout=timeout,
                trust_env=False,
                headers={"Accept-Encoding": "identity"},
            ) as client:
                current_url = url
                for redirect_count in range(MAX_REDIRECTS + 1):
                    if not _is_safe_url(current_url):
                        return ToolResult(
                            success=False,
                            output="",
                            error="URL blocked: access to internal/private addresses is not allowed",
                        )

                    parsed = urlparse(current_url)
                    port = parsed.port or (443 if parsed.scheme == "https" else 80)
                    verified_ip = await _resolve_and_check_host(parsed.hostname or "", port)
                    if not verified_ip:
                        return ToolResult(
                            success=False,
                            output="",
                            error="URL blocked: access to internal/private addresses is not allowed",
                        )

                    pinned_url, req_headers, req_extensions = _build_pinned_request(
                        current_url, verified_ip
                    )
                    async with client.stream(
                        "GET",
                        pinned_url,
                        follow_redirects=False,
                        headers=req_headers,
                        extensions=req_extensions,
                    ) as response:
                        if response.status_code in _REDIRECT_STATUS_CODES:
                            location = response.headers.get("location")
                            if not location:
                                return ToolResult(
                                    success=False,
                                    output="",
                                    error=f"HTTP error {response.status_code}: Redirect missing Location header",
                                )
                            if redirect_count >= MAX_REDIRECTS:
                                return ToolResult(
                                    success=False,
                                    output="",
                                    error="Too many redirects",
                                )
                            # 相对跳转必须基于原始逻辑域名 URL 解析，避免丢失主机名
                            current_url = str(httpx.URL(current_url).join(location))
                            continue

                        response.raise_for_status()
                        content_type = response.headers.get("content-type", "")
                        encoding = response.encoding

                        try:
                            body_bytes, bytes_truncated = await _read_bounded_body(
                                response, MAX_RESPONSE_BYTES
                            )
                        except ValueError as enc_err:
                            return ToolResult(
                                success=False,
                                output="",
                                error=f"Blocked response encoding: {enc_err}",
                            )
                        total_bytes = len(body_bytes)

                        is_text_like = raw_mode or any(
                            token in content_type.lower()
                            for token in ("xml", "html", "json", "text")
                        ) or current_url.lower().endswith((".xml", ".rss", ".atom"))
                        if not is_text_like:
                            suffix = " (truncated at 2MB limit)" if bytes_truncated else ""
                            return ToolResult(
                                success=True,
                                output=f"Binary content: {content_type}\nSize: {total_bytes:,} bytes{suffix}",
                            )

                        text_raw = _decode_response_bytes(body_bytes, encoding)
                        truncate_notice = "\n\n... [响应体超过 2MB 上限，已截断读取]" if bytes_truncated else ""

                        if raw_mode:
                            return ToolResult(
                                success=True,
                                output=smart_truncate(text_raw, max_length) + truncate_notice,
                            )

                        if "xml" in content_type.lower() or current_url.lower().endswith((".xml", ".rss", ".atom")):
                            rss_result = parse_rss_feed(text_raw)
                            if rss_result:
                                return ToolResult(
                                    success=True,
                                    output=smart_truncate(rss_result, max_length) + truncate_notice,
                                )

                        if "html" in content_type.lower():
                            text = extract_text_from_html(text_raw)
                            return ToolResult(
                                success=True,
                                output=smart_truncate(text, max_length) + truncate_notice,
                            )

                        if "application/json" in content_type.lower():
                            try:
                                data = json.loads(text_raw)
                                formatted = json.dumps(data, ensure_ascii=False, indent=2)
                                return ToolResult(
                                    success=True,
                                    output=smart_truncate(formatted, max_length) + truncate_notice,
                                )
                            except json.JSONDecodeError:
                                return ToolResult(
                                    success=True,
                                    output=smart_truncate(text_raw, max_length) + truncate_notice,
                                )

                        return ToolResult(
                            success=True,
                            output=smart_truncate(text_raw, max_length) + truncate_notice,
                        )

                return ToolResult(success=False, output="", error="Too many redirects")
                
        except httpx.TimeoutException:
            return ToolResult(
                success=False,
                output="",
                error=f"Request timed out after {timeout} seconds",
            )
        except httpx.HTTPStatusError as e:
            return ToolResult(
                success=False,
                output="",
                error=f"HTTP error {e.response.status_code}: {e.response.reason_phrase}",
            )
        except Exception as e:
            return ToolResult(success=False, output="", error=str(e))
