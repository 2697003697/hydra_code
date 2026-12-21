"""
网络读取工具。
"""

import asyncio
import ipaddress
import json
import re
import socket
from typing import Any
from urllib.parse import urlparse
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


async def _resolve_and_check_host(hostname: str, port: int) -> bool:
    """解析目标域名 DNS，并确认所有解析结果均非内网或受限 IP（默认拒绝）。"""
    host = (hostname or "").strip().lower().rstrip(".")
    if not host:
        return False
    try:
        ipaddress.ip_address(host)
        return not _is_blocked_ip(host)
    except ValueError:
        pass

    try:
        infos = await asyncio.to_thread(
            socket.getaddrinfo, host, port, type=socket.SOCK_STREAM
        )
    except (socket.gaierror, OSError):
        return False

    if not infos:
        return False

    for info in infos:
        sockaddr = info[4]
        if not sockaddr:
            return False
        ip_str = sockaddr[0]
        if _is_blocked_ip(ip_str):
            return False
    return True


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
            async with httpx.AsyncClient(timeout=timeout) as client:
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
                    if not await _resolve_and_check_host(parsed.hostname or "", port):
                        return ToolResult(
                            success=False,
                            output="",
                            error="URL blocked: access to internal/private addresses is not allowed",
                        )

                    async with client.stream("GET", current_url, follow_redirects=False) as response:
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
                            current_url = str(response.url.join(location))
                            continue

                        response.raise_for_status()
                        content_type = response.headers.get("content-type", "")
                        encoding = response.encoding

                        chunks: list[bytes] = []
                        total_bytes = 0
                        bytes_truncated = False
                        async for chunk in response.aiter_bytes():
                            remaining = MAX_RESPONSE_BYTES - total_bytes
                            if len(chunk) > remaining:
                                chunks.append(chunk[:remaining])
                                total_bytes += remaining
                                bytes_truncated = True
                                break
                            chunks.append(chunk)
                            total_bytes += len(chunk)

                        body_bytes = b"".join(chunks)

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
