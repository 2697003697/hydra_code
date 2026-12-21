"""Shared discoveries and module locks for parallel collaboration."""

import threading
from dataclasses import dataclass, field


@dataclass
class Discovery:
    discoverer: str
    discovery_type: str
    content: str


@dataclass
class CollaborationState:
    user_request: str
    discoveries: list[Discovery] = field(default_factory=list)
    _owners: dict[str, str] = field(default_factory=dict)
    _mutex: threading.Lock = field(default_factory=threading.Lock)

    def acquire(self, module: str, owner: str) -> bool:
        with self._mutex:
            return self._owners.setdefault(module, owner) == owner

    def release(self, module: str, owner: str) -> None:
        with self._mutex:
            if self._owners.get(module) == owner:
                del self._owners[module]

    def get_relevant_context(self) -> str:
        parts = [f"原始请求: {self.user_request}"]
        with self._mutex:
            if self._owners:
                parts.append(f"\n当前活跃文件 (请勿冲突): {', '.join(self._owners)}")

        if self.discoveries:
            parts.append("\n已发现的信息 (最新 10 条):")
            for discovery in self.discoveries[-10:]:
                parts.append(f"  [{discovery.discoverer}] {discovery.content[:300]}")

        return "\n".join(parts)
