"""CLI 与各协作模式共享的可配置模型角色枚举与能力梯队画像。"""

from enum import Enum


class ModelRole(Enum):
    FAST = "fast"
    PRO = "pro"
    SONNET = "sonnet"
    OPUS = "opus"


# 四级算力与成本梯队的唯一事实来源，供 Leader、Parallel、CLI 共享
ROLE_PROFILES: dict[ModelRole, str] = {
    ModelRole.FAST: "轻量经济档：Auto 路由分类、快速问答、代码搜索、小改动与执行测试命令",
    ModelRole.PRO: "均衡主力档：常规功能实现、日常重构、单元测试与中等复杂度模块",
    ModelRole.SONNET: "强编码调试档：复杂实现、跨模块重构、疑难排错与返工阶梯升级目标",
    ModelRole.OPUS: "旗舰统筹档：高难度架构设计、Leader 默认规划审查、Parallel 规划修复整合与疑难兜底",
}
