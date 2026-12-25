"""并行协作模式下的共享发现、变更记录与资源锁状态。"""

import threading
from dataclasses import dataclass, field
from typing import Sequence


@dataclass
class Discovery:
    discoverer: str
    discovery_type: str
    content: str


@dataclass
class CollaborationState:
    user_request: str
    discoveries: list[Discovery] = field(default_factory=list)
    shared_changes: list[str] = field(default_factory=list)
    _owners: dict[str, str] = field(default_factory=dict)
    _mutex: threading.Lock = field(default_factory=threading.Lock)

    def acquire(self, resource: str, owner_id: str) -> bool:
        """按唯一持有者标识获取单个资源锁。"""
        with self._mutex:
            current = self._owners.get(resource)
            if current is None or current == owner_id:
                self._owners[resource] = owner_id
                return True
            return False

    def release(self, resource: str, owner_id: str) -> None:
        """仅当资源归属当前持有者时释放锁，避免误释放他人锁。"""
        with self._mutex:
            if self._owners.get(resource) == owner_id:
                del self._owners[resource]

    def acquire_all(self, resources: Sequence[str], owner_id: str) -> bool:
        """原子获取全部资源锁；任一冲突时不持有任何锁，防止死锁。"""
        unique_keys = list(dict.fromkeys(resources))
        with self._mutex:
            for key in unique_keys:
                current = self._owners.get(key)
                if current is not None and current != owner_id:
                    return False
            for key in unique_keys:
                self._owners[key] = owner_id
            return True

    def release_all(self, resources: Sequence[str], owner_id: str) -> None:
        """批量释放归属当前持有者的全部资源锁。"""
        with self._mutex:
            for key in resources:
                if self._owners.get(key) == owner_id:
                    del self._owners[key]

    def add_discovery(self, discoverer: str, discovery_type: str, content: str) -> Discovery:
        """线程安全地记录一条跨模块共享发现。"""
        item = Discovery(
            discoverer=str(discoverer or "unknown"),
            discovery_type=str(discovery_type or "info").strip() or "info",
            content=str(content or "").strip(),
        )
        with self._mutex:
            self.discoveries.append(item)
        return item

    def discovery_count(self) -> int:
        with self._mutex:
            return len(self.discoveries)

    def get_discoveries(self, since: int = 0) -> list[Discovery]:
        """返回从 `since` 索引开始的增量发现副本。"""
        start = max(0, int(since))
        with self._mutex:
            return list(self.discoveries[start:])

    def record_change(self, entry: str) -> None:
        text = str(entry or "").strip()
        if not text:
            return
        with self._mutex:
            if text not in self.shared_changes:
                self.shared_changes.append(text)

    def get_changes(self) -> list[str]:
        with self._mutex:
            return list(self.shared_changes)

    def format_discoveries(self, *, limit: int = 15, max_item_chars: int = 600) -> str:
        with self._mutex:
            recent = list(self.discoveries[-limit:])
        if not recent:
            return ""
        lines: list[str] = []
        for item in recent:
            body = item.content
            if len(body) > max_item_chars:
                body = body[:max_item_chars] + "..."
            lines.append(f"- [{item.discoverer} | {item.discovery_type}] {body}")
        return "\n".join(lines)

    def get_relevant_context(self) -> str:
        with self._mutex:
            owners = list(self._owners.keys())
            changes = list(self.shared_changes[-20:])
            recent_discoveries = list(self.discoveries[-15:])

        parts = [f"原始请求: {self.user_request}"]
        if owners:
            parts.append(f"\n当前活跃文件 (请勿冲突): {', '.join(owners)}")
        if changes:
            parts.append("\n本轮已完成变更 (最新 20 条):")
            parts.extend(f"- {item}" for item in changes)
        if recent_discoveries:
            parts.append("\n已共享发现 (最新 15 条):")
            for discovery in recent_discoveries:
                body = discovery.content
                if len(body) > 500:
                    body = body[:500] + "..."
                parts.append(f"- [{discovery.discoverer} | {discovery.discovery_type}] {body}")
        return "\n".join(parts)
