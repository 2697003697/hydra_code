# Hydra Code 架构决策记录（ADR）

> 本文档整理了 Hydra Code（尤其是 Leader-Worker 多模型协作模式、工具授权与跨厂商适配层）的核心设计思路与方案权衡，用于说明“**为什么选择这种架构**”以及“**为什么放弃其他备选方案**”。

---

## 1. 系统总体架构与四种模式定位

Hydra Code 是一个面向本地终端的多模型 AI 编程助手，围绕“模型与角色解耦、工作区工具受控执行、按任务规模分层协作”构建了四种互补的运行模式：

| 模式 | 调度结构 | 适用场景 | 优势 | 局限 |
|------|----------|----------|------|------|
| **单模型**（`/fast` `/pro` `/sonnet` `/opus`） | 单 Agent 循环 | 明确小改动、快速问答、指定模型调试 | 延迟最低、上下文连贯 | 单价与能力绑定，无算力分层 |
| **Auto**（`/auto`） | 轻量路由器 + 单模型/Leader | 混合日常任务，用户不想手动切模式 | 自动按复杂度/领域/意图分流 | 多一次轻量路由调用 |
| **Leader**（`/leader [role]`） | 强 Leader + 经济 Worker 两层主从 | 迭代开发、修 Bug、重构、多步探索与验证 | 强决策与低成本执行解耦、上下文隔离、真闭环审查 | 比单模型多编排开销 |
| **Parallel**（`/parallel`） | 固定流水线（架构 → 分批并行 → 修复 → 整合） | 边界清晰的绿地项目或多模块批处理 | 模块级吞吐最高 | 面对动态探索和紧耦合修改灵活性不足 |

### 为什么保留严格两层（Leader → Worker），而不采用多层 Agent 树？
- **可控性与可观测性**：多层嵌套委派（Agent A → B → C）容易产生隐蔽的职责循环、Token 指数放大和排错困难。
- **上下文保真度**：每多一层传递，就会多一次摘要有损压缩；严格两层能保证关键设计决策直接抵达执行者，客观执行结果直接回到决策者。
- **与毕业设计工程目标一致**：在本地终端交互场景下，两层结构能够在可验证、可调试的前提下拿到多模型协作的核心收益。

---

## 2. Leader-Worker“强调度 + 经济执行”分层架构

```mermaid
flowchart TD
    U["用户请求"] --> L["强 Leader 模型<br/>(规划 / 设计决策 / 只读观察 / 审查验收)"]
    L -- "delegate_task (结构化契约)<br/>互不重叠自动并发 / 冲突自动串行" --> W1["经济 Worker (如 fast)"]
    L -- "delegate_task" --> W2["主力 Worker (如 pro / sonnet)"]
    W1 -- "客观执行账单 + 精炼汇报 (≤4000字)" --> L
    W2 -- "客观执行账单 + 精炼汇报 (≤4000字)" --> L
    L -- "review_task(approved=false, feedback)<br/>复用原 Worker 上下文续跑" --> W1
    L -- "review_task(approved=false, escalate_to=pro)<br/>携带前序账单阶梯升级" --> W2
    L -- "take_over(reason)<br/>按需解锁写/命令工具" --> H["Leader 亲自兜底修改与验证"]
    L -- "finish_task(summary)" --> Out["最终总结并同步 work_history / memory"]
```

### 为什么这样分工能用更少 Token 获更高品质？
软件工程任务中，Token 消耗的大头通常并非“思考架构与做决策”，而是**高噪声的探索、试错与构建反馈**：多次 `search_code`、读取上千行源码、修改代码、跑测试看到冗长报错栈、再修一轮。
- 若由高价强模型独自完成全流程，这些过程性噪声会永久留在主上下文中，**后续每一轮都要为它们重复付费**。
- 采用“强 Leader + 经济 Worker”后，过程性噪声被隔离在单价低得多的 Worker 子会话中消化，回到 Leader 视野的只是**程序采集的客观执行账单 + 限长后的精炼汇报**。
- 因此 Leader 既能始终以“高信息密度上下文”做出高质量判断，又能显著降低高价模型的输入/输出 Token 消耗。

### 为什么不直接禁用 `take_over`（纯调度 Leader）？
- 现实工程中存在“最后一公里”难题：例如 Worker 连续失败的微妙竞态 Bug、需要精准权衡跨模块接口的小修改，或验收时顺手跑一条验证命令。
- 彻底剥夺 Leader 的动手能力会逼迫它反复往返委派，反而更慢更贵；保留“按需接管”则在约束与灵活性之间取得了平衡。

---

## 3. 工具权限约束：为什么选择两阶段“按需接管（`take_over`）”

对比三种方案：

| 方案 | 实现方式 | 实际问题 / 效果 |
|------|----------|-----------------|
| **纯提示词软约束** | 开放全部工具，靠 Prompt 提醒“优先委派” | 强模型倾向“顺手自己写”，极易退化为套壳单模型，失去分层降本意义 |
| **彻底禁用写/命令工具** | Leader 永不可写文件或执行命令 | 遇到 Worker 无法解决的硬骨头时死锁或反复烧返工 Token |
| **两阶段按需接管（采用）** | 有 Worker 时默认仅开放编排工具 + 只读观察工具；调用 `take_over(reason)` 后解锁全部写/执行工具 | 物理层面阻止偷懒越权；接管有显式原因并记录在监控面板，透明可审计；无 Worker 时自动直接开放全部工具 |

此外，在执行分发层还加了**双保险校验**：即使模型幻觉输出了未解锁的工具名，程序也会拒绝执行并提示其先委派或调用 `take_over(reason)`。

---

## 4. 结构化委派与安全并发策略

### 结构化 `delegate_task`
将委派接口从单一的 `task_description` 升级为：
- `worker_role`：目标执行角色；
- `task_description`：具体目标、设计约束与上下文要点；
- `target_files`（可选）：预期操作的文件/目录范围；
- `acceptance_criteria`（可选）：明确验收标准（如必须通过的测试命令）。

**设计理由**：经济模型最大的失败源并非“不会写代码”，而是“任务描述模糊导致盲搜乱改”。用 Schema 约束倒逼 Leader 先完成设计与边界划分再下发，可显著降低返工率。

### 为什么“仅当 `target_files` 明确互不重叠时才并发”？
- **无条件并发**的风险：两个 Worker 同时编辑同一文件或互为父子目录的文件，会产生竞态覆盖、测试结果相互污染。
- **全部串行**的缺陷：互不相关的模块（如分别改 `a.py` 与 `b.py`，或两个独立模块的测试）白白浪费等待时间。
- **基于路径冲突检测的自适应并发（采用）**：程序对 `target_files` 归一化（统一斜杠、去 `./`、Windows 不区分大小写），检查是否相等或互为父子目录前缀。仅当同轮所有 `delegate_task` 均声明了 `target_files` 且两两不冲突时，才预分配确定性 `task_id` 并通过 `asyncio.gather` 并发执行；否则自动退化为串行并在面板记录原因。

---

## 5. 客观执行账单与有状态返工闭环

### 客观执行账单（对抗经济模型“嘴硬谎报”）
低成本模型在工具报错、命令退出码非零甚至未执行任何写操作时，仍有可能在正文汇报中声称“已完成所有修改并验证通过”。
- 程序在 `_run_workspace_tool()` 层拦截并记录每次真实工具调用结果，自动生成 **`[客观执行账单]`**（步数、创建/修改/删除文件或“无（未执行写操作）”、命令及 `ok/failed/denied` 状态、失败/被拒工具清单），强制拼接在 Worker 汇报之前返回给 Leader。
- 该机制 **零额外模型成本**，却能彻底消除信息不对称，使 Leader 不必重新通读全部文件来核实真假。

### `review_task` 有状态返工闭环
- 旧版 `review_task` 仅修改状态字段，没有实际触发返工；Leader 若想修改，只能新开一个从零开始的 `delegate_task`，丢失 Worker 已读的文件上下文。
- 新版为每个 `SubTask` 保存对应 Worker 的 `messages`：
  - `approved=False`（未填 `escalate_to`）：直接把审查意见作为 `user` 消息发回原 Worker 续跑，**完整复用其已探索的文件上下文**；
  - `approved=True`：立即清空 `task.messages` 释放内存；
  - 每次成功的文件变更和命令同时写入本轮共享变更列表 `_shared_changes`（注入后续委派的 Worker）以及会话级的 `WorkHistory` / `ConversationMemory`。

---

## 6. 三层鲁棒返工控制（为什么不用死板的固定重试次数？）

固定 `max_revisions = 2` 存在两难：
- 若廉价 Worker 卡死在同一个错误上，第 2 次返工已经在白烧 Token；
- 若 Worker 正稳步收敛（如通过测试数从 3/5 升至 4/5），固定 2 次一刀切又过于武断。

因此采用了**“无进展检测 + 阶梯升级 + 宽松硬兜底”**三层机制：
1. **无进展检测（快速止损）**：每次返工后对比前后两轮 `RunRecord`。若出现工具被用户拒绝、执行报错、零改动且存在失败、或命令以完全相同方式失败且无新改动，立即附加 `[无进展预警]`，提示 Leader 及时换人或接管。
2. **阶梯升级（`escalate_to`）**：`review_task` 支持可选的 `escalate_to` 参数。原地打回适合修小遗漏；一旦遇到能力天花板，Leader 可将原任务 + 前序客观账单 + 审查意见整体移交给更强角色（如 `fast → pro → sonnet`），重置单 Worker 连续返工计数并清空低阶模型可能受污染的上下文。
3. **软提醒 + 宽松硬兜底**：同一 Worker 连续返工达 2 次时附加 `[升级建议]`；单任务总返工硬上限设为 3 次（并受第 15 节分层循环治理约束），彻底杜绝死循环消耗。

---

## 7. Leader 上下文管理与 KV Cache（前缀缓存）权衡

### 为什么不对 Leader 常规每轮裁剪历史？
在单模型长对话中，常规滑动窗口/裁剪能有效控制长度；但在“强调度”Leader 场景下，每轮动态改写中间历史会带来三个副作用：
1. **失忆与重复调度**：裁掉早期决定后，Leader 可能忘记接口约束或已审核完成的 `task_id`，造成重复委派。
2. **破坏前缀缓存（KV Cache）**：主流模型服务（如 Claude、DeepSeek、OpenAI）对稳定不变的消息前缀提供缓存折扣（常降低 50%~90% 输入成本与延迟）。若每轮都改写历史中段，缓存命中率会骤降，实际账单反而更贵。
3. **审查失真**：早期变更摘要丢失会导致验收失准。

### 如何兼顾前缀缓存与小窗口模型

- Worker 在本地保留探索过程，将报告正文控制在 `4,000` 字符以内，另附工具执行记录。
- 从 v2.4.5 起，Leader 与 Parallel 在发起模型请求时按实际角色的窗口核算消息、工具定义和输出空间。旧的 `60,000` 字符阈值仅用于未传窗口的兼容预处理方法。
- 窗口足够时复用原消息。预算不足时保留当前任务、按组缩减历史，避免向模型发送孤立的工具结果。具体算法见第 32 和 35 节。

---

## 8. 跨模式统一工具授权、三级风险策略与并发终端隔离

为兼顾安全性与交互可用性，所有模式（单模型、Auto、Leader、Worker、Parallel）统一通过 `ToolRegistry.execute()` 鉴权。系统从早期的“全工具无差别确认”演进为**三级风险分级授权**：

| 风险等级 | 涵盖范围 | 默认策略 |
|----------|----------|----------|
| **只读（`readonly`）** | `read_file`、`list_directory`、`search_files`、`search_code`、`get_file_info` | 默认免确认（消除频繁敲回车负担） |
| **常规（`standard`）** | `write_file`、`edit_file`、`move_file`、`copy_file`、`create_directory`、`fetch_url`、常规 `run_command` | 黄色边框 + Diff 预览，`[Y/a/n]`（回车=本次，`a`=本会话允许该工具，`n`=拒绝） |
| **高危（`high`）** | `delete_file`、匹配高危正则的命令（如 `rm -rf`、`git reset --hard`、`git push --force`、管道执行远程脚本等） | 红色边框 + `⚠ 高危预警`，`[y/N]`（回车默认拒绝，**且绝不随 `a` 免确认**） |

- **并发确认零交错**：
  1. `asyncio.Lock` **只保护确认交互阶段**，并在锁内二次检查 `_needs_approval()`（防止前一个并发请求刚被用户授予 `a`）；已批准的工具可在锁外并发执行；
  2. 确认前临时暂停 `Live` 监控面板，确认后重建恢复，防止刷新覆盖输入行；
  3. 事件循环线程用 `with console:` 包裹 `asyncio.to_thread(self._ask_tool, ...)`，利用 Rich 的线程局部缓冲区暂存其他并发协程的输出，待用户输入完毕再统一刷新，保证提示框和输入归属唯一明确。
- **会话态与持久化配置解耦**：`-y`、`/yes`、`/leader -y`、`-d` 以及临时模式切换均**不修改内存中的持久化 `Config` 对象**，避免执行 `/model use` 调用 `save_config()` 时把临时授权或目录意外永久写入配置文件。

---

## 9. 补充：清晰的角色画像、显式结束与协议稳定性保障

- **统一四级角色梯队与唯一事实来源**：移除历史遗留角色 `chat` 及旧字段 `default_role` 兼容，仅保留 `fast`、`pro`、`sonnet`、`opus` 四级“成本 × 能力”梯队；在 `hydra_code/orchestration/roles.py` 集中维护 `ROLE_PROFILES`，统一供给 Leader、Parallel 规划器（现同样优先 `opus → sonnet → pro → fast`）与 CLI `/roles` `/help` 展示，彻底消除多处描述口径冲突。
- **显式 `finish_task(summary)` 替代脆弱文本匹配**：旧版通过 `"任务完成" in content` 判断结束，计划阶段顺嘴提到“等全部任务完成后汇总”就会误触发提前退出。新版以 `finish_task` 作为首要退出方式，仅在无工具调用兜底时使用锚定行首/独立行的正则 `_is_completion_reply()`。
- **中性手动入口意图**：手动执行 `/leader` 不再写死 `intent="new"`，避免修 Bug 或重构场景被误导为“从头新建”。
- **多厂商 OpenAI 兼容层稳定性加固**：
  - 截断或不合法的工具参数 JSON 通过 `ToolCall.parse_error` 拦截并提示缩短输出，避免以空参数静默执行；
  - 流式工具调用兼容 `index=None`，并生成单轮内非空唯一的 `ToolCall.id`；
  - JSON 提取器先验证 Markdown 代码块，再以感知字符串/转义的花括号扫描器提取合法对象；
  - `tiktoken` 加载失败后缓存降级为字符估算，终端动态错误统一防御 Rich `MarkupError`；
  - 文件工具补齐超范围 `offset` 总行数计算、缺失 `content` 拒绝覆盖及空路径校验。

---

## 10. 真实 Token 可观测性与成本量化（支撑实验评估）

- **问题**：早期仅统计 API 调用次数，`total_tokens_estimate` 始终为 0，无法量化“强 Leader + 经济 Worker”相对于单模型的 Token 与成本差异。
- **方案**：在 `OpenAICompatibleClient` 流式请求中开启 `stream_options={"include_usage": True}`，兼容提取 `prompt_tokens`、`completion_tokens` 以及缓存命中字段（`prompt_tokens_details.cached_tokens` / DeepSeek `prompt_cache_hit_tokens`）。
- **兼容性降级**：若某个第三方兼容服务返回包含 `stream_options` 的 400 错误，客户端自动关闭该标记并重试；当服务未返回真实 usage 时，回退至本地 `count_tokens()` 估算并标注 `estimated=True`（统计汇总中明确标记 `[含估算]`）。
- **价值**：`/stats` 与协作结束面板可按角色精确展示调用次数、输入/输出/缓存命中 Token，为毕业设计对比实验提供可复现的数据支撑。

---

## 11. API 瞬时错误自动重试边界

- **为什么只重试请求发起阶段？** 仅对 `chat.completions.create()` 发起阶段的瞬时故障（`429`、`5xx`、超时、连接中断）做有限次数退避重试（默认 `1s`、`2s`），**不在流式输出中途重试**，避免重复产生部分输出或造成计费翻倍。
- **为什么不重试 401/403/400？** 鉴权失败、参数错误等确定性错误重试只会浪费时间；直接快速报错能让用户或上层调度器立即感知原因。

---

## 12. 精确编辑防歧义与 Diff 确认预览

- **`edit_file` 唯一性校验**：默认要求 `old_content` 在目标文件中**唯一匹配**；若命中多处且未显式传入 `replace_all=true`，直接拒绝修改并提示补充前后文，防止静默误改第一处（按行忽略首尾空白的回退匹配同样遵守唯一性校验）。
- **确认框统一 Diff 预览**：`ui._ask_tool()` 对 `edit_file` 和覆盖已有文件的 `write_file`（≤100KB）自动渲染红/绿/青着色的 `unified_diff`（新建文件显示前 10 行内容与总行数），所有文本经过 `_visible()` 转义，消除用户“盲批”风险。

---

## 13. Auto 与 Parallel 模式对齐成熟度

### Auto 模式升级
- **上下文感知 + 静默路由**：路由器接收轻量工作区摘要与近期对话摘要，不再对多轮追问“盲判”；路由调用关闭 `LiveStreamSession`，避免原始 JSON 污染终端输出。
- **支持三分流**：新增可选 `strategy` 字段（`single` / `leader` / `parallel`），明确的多模块绿地项目或分章长文可直达 Parallel；路由彻底失败时，长请求且多模型可用则保守降级至 Leader，而非把复杂任务丢给最弱模型。
- **Simple 路径瘦身与连续性**：移除硬塞 60,000 字项目全量源码的做法，改为轻量文件列表 + 按需调用 `read_file`/`search_code`；保留近期多轮对话（12,000 字符预算，去旧 `reasoning_content`），循环治理与单模型/Leader 统一对齐第 15 节，并同步 `work_history` / `memory`。

### Parallel 模式升级
- **文件所有权自动分批与加锁**：`ModuleSpec` 增加 `target_files`，规划后通过 `_split_conflicting_batches()` 将存在路径/父子目录重叠的模块自动拆到后续批次；执行期按排序后的规范化路径集合加锁（防死锁），彻底修复旧版“锁模块名不锁文件”的漏洞。
- **复用 `RunRecord` 客观执行账单**　Parallel 的实现、修复与整合三阶段复用 Leader 的执行记录及 `work_history`/`memory` 同步机制，各阶段按执行角色的实际窗口核算请求预算。
- **显式协作协议与领域推断**：早期通过 `[DISCOVERY]` / `[REQUEST_HELP]` 文本标签协作（0.9.x 已升级为第 17 节的结构化协作工具 `share_discovery` / `request_help`）；强制 `/parallel` 时基于请求轻量推断 `coding` / `content` 领域。
- **消除多余的二次 Opus 总结调用**：要求整合阶段完成验证后直接输出最终报告，省去一次仅看 `final_content[:3000]` 的重复高价调用，并配合 `_last_streamed` 防止重复打印。

---

## 14. 基础能力加固与主流编程助手工程体验对齐

在多模型协同之上，针对单机终端编程助手的关键基础短板进行了集中补齐：

1. **`fetch_url` 纵深 SSRF 防护与流式限流**：
   - 仅校验字面 IP 容易被解析到 `127.0.0.1` 的域名或 302 重定向绕过。现改为关闭自动重定向，在每一跳执行字面量规则检查 + `socket.getaddrinfo()` DNS 解析后校验（涵盖 IPv4/IPv6、IPv6 映射地址及保留网段，失败默认拒绝），并以 `stream()` 流式读取严格限制响应体在 `2 MB` 以内。
2. **`run_command` Windows 兼容与故障定位优化**：
   - 在 `ToolDefinition` 中补齐 `timeout`（默认 120s、上限 600s）；输出解码优先严格 UTF-8、失败回退系统默认编码（兼容中文 Windows CP936/GBK）；超长输出改为**头尾双端保留截断**（确保末尾 Traceback 与测试摘要不丢失）；超时后在 Windows 用 `taskkill /F /T /PID`、POSIX 用 `os.killpg` 清理整棵子进程树。
3. **统一 `.gitignore` 规则与延迟扫描**：
   - 抽离纯 Python `GitIgnoreMatcher` 与 `is_binary_file()`，同时服务于 `SmartContext`、`search_files`、`search_code` 与 `@文件` 补全；`search_code` 补齐单文件搜索、1 MB 大文件跳过、二进制嗅探、取消硬编码扩展名白名单（可搜 `Dockerfile`/`Makefile` 等）以及超过 50 条命中时的总数截断提示；`SmartContext.scan()` 移除全盘 `_count_lines()` 预读，改为读取文件时延迟统计。
4. **文件级轮次快照（`/diff` 与 `/undo`）**：
   - 不强依赖目标目录是否为 Git 仓库，由 `CheckpointManager` 在变更工具（写/改/删/移/复制）执行前按轮次捕获原始字节快照（含目录删除受限快照），支持 `/diff` 统一 Diff 预览与 `/undo [n]` 逆序回滚。
5. **项目规范自动加载与会话持久化**：
   - 启动与扫描工作区时按 `HYDRA.md > .hydra/HYDRA.md > AGENTS.md > CLAUDE.md` 优先级自动加载首个非空规范文件并注入全部四种模式；对话状态保存至 `~/.hydra-code-sessions/`，支持 `/sessions` 与 `/resume [编号或ID]`。
6. **输入体验增强、客户端一致性与管道模式**：
   - 引入 `prompt_toolkit`（非 TTY 或未安装时无缝回退 Rich `Prompt`），解决标准 `input()` 粘贴多行报错拆包痛点，并提供命令与 `@文件` Tab 补全及持久化历史；统一 `chat()`/`chat_stream()` 的 `enable_thinking` 参数注入与自动降级，补齐 `aclose()` 连接池关闭，并在非交互模式支持管道 stdin 与错误退出码 `1`。

---

## 15. 分层循环治理与 Leader 按需人机澄清（`LoopDetector` + `ask_user`）

### 一、为什么放弃静态小轮数硬上限（Leader 15 轮 / 单模型 20 轮）？
早期为防止死循环消耗 Token，Leader 主循环写死 `max_steps = 15`，单模型与 Auto 简单路径写死 `max_iterations = 20`。在真实工程任务中，探索、分派、`review_task`、返工与 `take_over` 都会各占一轮，正常推进的中大型任务经常被硬截断在半路，既损害完成率，也掩盖了“真正该拦的是原地打转而非正常长任务”的本质问题。

### 二、主流编程工具方案对照
| 工具 | 交互模式（有人值守） | 非交互 / 脚本模式 | 核心防死循环机制 |
|------|---------------------|------------------|-----------------|
| **Claude Code** | 不设固定小轮数上限，随时 `Esc`/`Ctrl+C` 打断 | `--max-turns` 或费用上限硬截断 | 停滞自动停止告警 + 用户即时控制 |
| **Gemini CLI** | `maxSessionTurns = -1`（默认不限） | 配置 `maxSessionTurns` 后超限退出 | 两级 `LoopDetectionService`（工具指纹检测：先警告纠偏、再停机）+ 子代理独立预算（如 `20`） |
| **Codex CLI / OpenCode** | 开放循环 + 上下文压缩 | `--max-turns` 显式限制 | 范围约束 + 上下文管理 |
| **Cline（v3.35+）** | 移除全局 `Max Requests` 上限 | — | 分级授权 + Checkpoint 回滚 |

### 三、Hydra Code 的四层渐进式循环治理（`loop_guard.py`）
1. **交互 vs 非交互分治**：配置项 `max_turns` 默认 `0`（交互模式下 Leader 与单模型/Auto 简单路径均不设固定硬上限，监控面板显示 `第 X 轮`；非交互/管道模式默认安全上限 `50` 轮）；显式传入正整数或 `--max-turns N` 时按硬上限执行（CLI 临时参数不回写配置）。
2. **主调度开放、子任务有界**：Leader 外层按任务进展持续推进，但每个 Worker 子任务保留独立 `MAX_WORKER_STEPS = 20` 步预算，超限后通过 `hit_max_steps` 交由 Leader 决策续跑、升级或 `take_over`。
3. **两级环路和停滞检测（`LoopDetector`）**　检查重复调用、两步往返、多步循环、连续 4 轮工具全失败及同文件重复覆盖。分页和后台任务按实际进展判断，详见第 35 节。
   - **一级软纠偏**　首次命中注入 `[环路预警]`，要求模型换思路或排查根因。未命中循环的实质变更会清除预警状态。
   - **二级交还控制权**：软纠偏后复发时，交互模式暂停监控面板弹出操作面板（继续 / 补充指示 / 立即收尾 / 中止）；选择“立即收尾”时收紧工具列表（Leader 仅开放 `finish_task`，单模型传 `tools=[]`），确保一轮内安全结束；非交互模式直接停止（单模型同步写入 `last_error` 便于脚本判定退出码 `1`）。
4. **单模型历史隔离**：单模型与 Auto 简单路径的一级软纠偏与收尾提示仅通过瞬时 `pending_nudge` 随当次请求发送，不写入 `session.messages`，避免破坏 `_get_compact_messages()` 按 `last_user` 切分当前轮的逻辑并保持持久化会话干净。

### 四、`ask_user` 专属归属 Leader 的人机澄清边界
- **痛点**：早期 Leader 没有对外提问入口，且主循环会把纯文本提问当作 `idle_rounds` 强行注入 `CONTINUE_PROMPT` 推回干活，导致需求存在明显歧义时仍盲目开工。
- **权限边界**：`ask_user(question, options?, default_assumption?)` **仅向 Leader 开放，绝不下发给 Worker**，避免并发 Worker 抢占终端并守住“Leader 统一对外决策与沟通、Worker 专注执行”的分层定位；单模型模式本身直接通过文本对话与用户交互，无需额外包装该工具。
- **按需澄清约束**：提示词明确要求“先查后问（能用只读工具查明的项目现状不得询问）、按需提问（仅关键歧义才问，明确需求直接干）、一次问清（合并问题并附带 `default_assumption`）”；调用时复用 `confirm_tool` 的监控面板暂停/恢复机制，非交互模式跳过等待并直接按默认方案推进。

---

## 16. 上下文增强、只读规划门禁、细粒度权限与评测可观测性（0.9.0）

围绕日常体验短板与毕设量化评估需求，0.9.0 进一步补齐了六项主流工程能力：

1. **`@文件` 预读注入（`codebase/mentions.py`）**：
   - 将 `@路径` 从纯 Tab 补全升级为提交时预读：经工作区边界校验（`is_relative_to`）、忽略规则与二进制嗅探后，按单文件 `12,000` 字 / 总计 `24,000` 字预算注入 `<attached_context>`，消除“用户指明了文件还要再多跑一轮 `read_file`”的往返与 Token 浪费。
2. **显式只读规划模式 `/plan`（Plan-then-Act）**：
   - 与 Leader 内部的按需澄清互补：`/plan` 在工具层硬禁用写、删、改与命令执行工具（`ToolRegistry.plan_mode` 与 Leader `_build_leader_tools()` 双重门禁），仅保留本地只读工具与 `ask_user`；`/plan <需求>` 在产出方案后支持“回车执行 / 输入意见修订 / 取消”。
3. **命令级细粒度权限与文件乐观锁（`tools/base.py`）**：
   - **纯只读查询命令免确认**：仅当命令不含管道/重定向/拼接/命令替换且匹配严格只读白名单（如 `git status`/`git diff`/`git log`、严格 2-token `python -V` 等）时自动放行；
   - **命令前缀级会话放行**：常规命令选择 `a` 不再一键放行整个 `run_command`，而是仅放行安全前缀（如 `pytest *`、`python -m unittest *`、`git fetch *`），高危命令仍强制红色 `[y/N]` 拦截；
   - **文件乐观锁**：记录 `read_file`/写入后的 `(mtime_ns, size, sha256)` 指纹，编辑或覆盖前检测外部或并发改动并拒绝盲写，防止静默覆盖。
4. **经济模型驱动的 `/compact` 主动语义压缩**：
   - 优先调用最经济角色（`fast → pro → sonnet → opus`）把冗长历史压缩为保留目标、已改文件、决策与待办的结构化中文摘要（支持指定保留重点），无模型或调用失败时降级到本地规则摘要；单模型上下文接近 `80%` 预算时在脚标提示可运行 `/compact`。
5. **会话累计费用核算与 `--output-format json`**：
   - 拆分“本轮统计”与“本会话累计统计”（`/clear` 清零）；`models`/内联角色支持可选 `input_price_per_1m`、`output_price_per_1m`、`cached_price_per_1m`、`currency`（未配置时不估算费用，避免虚构数字）；非交互 `--output-format json` 抑制装饰输出并返回单条纯净 JSON（含响应、分角色 Token、估算费用、耗时与文件变更清单），可直接支撑毕业设计批量自动化对比实验。
6. **轻量 AST 符号级 Repo Map（`codebase/repo_map.py`）**：
   - Python 使用标准库 `ast` 零依赖提取顶层类（含核心方法）与函数签名，JS/TS/Go/Rust/Java 等使用轻量正则提取声明，受控预算（前 25 个源码文件、≤3,500 字）注入 `SmartContext.get_lightweight_context()`，减少首轮探索轮数。

---

## 17. 多代理通信协议加固（从文本标签到结构化工具化通信）

针对代码审计发现的 Parallel 同角色锁穿透、文本标签正则截断、Helper“盲人求助”及 Leader 并发越界与信息失真问题，对两种协作模式的通信机制做了系统加固：

1. **资源锁归属与线程安全（Parallel）**：
   - 修正 `CollaborationState` 资源锁持有者为唯一 `f"{task.id}:{module.name}"`（不再用角色名，防止同角色并发模块互相穿透或提前释放对方锁），并引入原子 `acquire_all()` / `release_all()` 避免部分持锁死锁；`discoveries` 与 `shared_changes` 读写全面加锁。
2. **结构化工具替代文本标签协议（Parallel）**：
   - 废弃易被代码方括号（如 `list[str]`）截断的 `[DISCOVERY:]` / `[REQUEST_HELP:]` 正则解析，改为向 Worker 注入 `share_discovery(kind, summary)` 与 `request_help(target_role, question, relevant_files?)`（在编排层直接分发，不经工具确认门禁误拦）。
   - `share_discovery` 支持同轮多条、运行期增量同步到其他模块的 `Role.TOOL` 上下文，并完整透传给 `_repair_module()` 与 `_integrate_modules()`；`request_help` 自动预读相关文件、附带客观账单与共享发现，并向 Helper 开放纯本地只读工具（限制最多 `2` 次/模块、`4` 步/次，禁止自问）。
   - 在 Parallel 的实现、修复与整合三个循环接入 `LoopDetector`，并将硬编码的 `"Pro"`/`"Opus"` 阶段标题改为动态实际角色名。
3. **并发写范围硬保护与通信保真度（Leader & Parallel）**：
   - 同轮并发子任务（均声明不重叠 `target_files`）执行期间，工具层校验写/改/删/移/复制目标路径是否位于声明范围内，越界即阻断并提示上报（串行委派保持灵活）。
   - `RunRecord` 新增 `last_error_detail` 记录最近失败工具/命令尾部摘要；Worker 汇报及 Parallel 跨模块参考统一采用头尾保留截断（`clip_head_tail`），确保结尾结论与报错栈不被裁掉。
   - Leader `review_task(escalate_to=...)` 移交时附带前序 Worker 排查汇报片段，完成任务时向 `_shared_changes` 补充核心结果摘要，减少接棒模型与后续 Worker 的重复探索。

---

## 18. 单所有权错误传播与非交互成功/失败边界统一

1. **问题背景**：
   - 此前 Leader 路径在返回错误文本时未设置 `last_error`，导致非交互 CLI 退出码仍为 `0` 且 `--output-format json` 返回 `"ok": true`；同时 `ChatSession` 曾依赖 `result.startswith("Error:")` 做文本前缀嗅探，既会漏判中文报错，又会误判合法以 `"Error:"` 开头的解释型答复，直接影响脚本、CI 与自动化评测的可信度。
2. **单所有权错误归属（避免双份状态与覆盖根因）**：
   - 各叶子执行器（`LeaderCollaborator`、`ParallelCollaborator`、单模型主循环、`DynamicCoordinator._quick_response`）各自独占错误状态；`DynamicCoordinator.last_error` 设计为只读 `@property`，当存在 `_last_delegate` 时无损透传其 `last_error`，否则返回 `_own_error`。
   - `ChatSession.process_message` 每轮开头重置 `self.last_error = None` 防止跨轮残留，结束时直接承接底层结构化错误并彻底废除文本前缀猜测。
3. **任务失败与静默收尾的明确边界**：
   - **判为失败**：无可用模型、API/架构设计/整合异常、环路停滞或用户中止、达到最大轮数或整合步数上限（`ParallelCollaborator.MAX_INTEGRATION_STEPS = 30`）、以及零动作空响应（包括收紧后的两处边界：Leader 委派子任务全部失败后连续空响应、Parallel 整合阶段未调用工具且无正文的空响应）。
   - **判为成功**：工具成功执行后次轮模型无额外文字的静默完成、正当以 `"Error:"` 开头的答复、以及 Parallel 单模块失败但经 `_repair_module` 修复并整合成功。
4. **非交互判定单一真源与回归验证**：
   - `cli._run_once` 使用同一布尔条件 `ok = session.last_error is None` 同步决定进程退出码（`0`/`1`）与 JSON 的 `"ok"`/`"error"` 字段。
   - 新增离线端到端回归测试矩阵 `tests/test_error_propagation.py`，通过 `cli._run_once(..., output_format="json")` 覆盖单模型、Auto、Leader、Parallel 的全部失败入口、原始错误保留、无跨轮残留及静默完成场景。

---

## 19. 基础可靠性、符号链接边界与工作区扫描加固

在 0.9.1 完成单所有权错误传播后，基于新一轮代码审计对若干基础工程隐患做了集中收口，并明确了几项语义与平台权衡：

1. **Parallel 并发安全错误返回与未完成模块防掩盖**：
   - 将 `_call_agent` 与 `_call_agent_with_tools` 改为直接返回 `(结果, call_error)` 二元组，删除共享实例属性 `self._last_call_error` 及全文件残余 `startswith("Error:")` 判断，避免并发实现模块时发生错误串扰或误杀以 `"Error:"` 开头的合法回复。
   - 修复 `_repair_module` 在首轮空响应时误标 `TaskStatus.COMPLETED` 的漏洞；`_integrate_modules` 在收敛时校验未完成模块：若仍有模块未完成且整合阶段未发生真实写盘补救，则将失败模块名写入 `self.last_error` 并判为失败。
2. **中间工具失败与 `ok: true` 语义界定**：
   - 编程助手执行中常出现试探性工具失败或测试先挂后过。只要模型自行纠错并最终完成任务，整轮流程就应判定成功；因此 `ok: true` 明确表示“本轮模型/协作流程成功收敛完成”，而不是要求中间每次工具调用零失败。
3. **`/undo` 外部修改冲突保护与原子会话存储**：
   - `CheckpointManager` 在工具成功写入后采样 `(状态, sha256)` 存入 `after_states`；`/undo` 先在不弹栈的前提下完成全目标预检，一旦发现磁盘内容已被外部改动即中止并提示 `/undo --force`，避免静默覆盖用户后续手工编辑。大文件（2 MB）与大目录（50 文件 / 5 MB）快照上限继续保留以防止内存膨胀。
   - `session_store.save_session()` 改用同目录临时文件 + `flush` + `os.fsync` + `os.replace` 原子替换；新增 `list_sessions_with_report()`，让 `/sessions` 显式提示损坏文件而非静默丢弃。
4. **符号链接边界防护与 TOCTOU 取舍**：
   - 在 `SearchFilesTool`、`SearchCodebaseTool`、`CopyFileTool`、`SmartContext.scan` 与 `@目录` 展开中拦截或跳过解析目标超出工作区的符号链接，堵住遍历泄露与目录复制越界风险。
   - 对理论上的路径检查与读写之间 TOCTOU 竞态，因本项目定位为本地单用户 CLI（不承诺 OS 沙箱，且 `run_command` 可执行本地命令），同时 Windows 缺少 POSIX `openat(O_NOFOLLOW)` 的无竞态原语，暂不引入高复杂度的平台特化封装。
5. **嵌套 `.gitignore` 语义与 `git ls-files` 快速扫描**：
   - `GitIgnoreMatcher` 补齐 `.git/info/exclude`、按目录懒加载嵌套 `.gitignore`、父目录忽略不可被子级 `!` 救回及行尾转义空格处理。
   - `SmartContext.scan` 在 Git 仓库内优先执行 `git ls-files --cached --others --exclude-standard -z`（读取原始字节按 `\x00` 切分后 UTF-8 解码，避免中文路径乱码与转义），同时获得原生 Git 忽略语义与扫描提速；非 Git 环境或 `git` 不可用时回退至 `os.walk` 并以 `MAX_WALK_SCANNED_FILES = 5000` 早停。

---

## 20. 审计边界修复（会话隔离、事务式撤销与保尾压缩）

围绕独立审计复现的 4 项边界缺陷（F-01 ~ F-04）与持久化可观测性缺口，确立以下约束：

1. **会话默认严格按工作目录隔离**：
   - `load_session()` 与 `/sessions` 不再在当前目录为空时隐式回退全局，空 `working_dir` 记录也不得混入指定目录列表，杜绝跨项目上下文串入；跨目录恢复必须显式传入 `--all`。
2. **`/undo` 先恢复、成功后才弹栈**：
   - 将弹栈时机推迟到单个检查点内所有路径恢复无 `OSError` 之后；多文件部分失败时仅移除已完成路径，将剩余失败路径留在栈顶以便解除占用后直接重试，不因瞬时 IO 错误丢失恢复依据。
3. **`/compact` 头尾双锚点窗口**：
   - 超出 `COMPACT_TRANSCRIPT_LIMIT` 时采用“头部初始目标（约 20%）+ 中间省略标记 + 尾部最新对话（约 80%）”，即使最新单条消息超长也会裁剪保留，确保最新指令、决策与待办不会因正序截断被丢弃。
4. **损坏会话边界校验与保存失败告警**：
   - 读取边界统一收口至 `_load_and_validate_session_file()`，拦截 `UnicodeError` 与顶层/`messages`/标量字段类型错误；`ChatSession.save_to_store()` 在 `OSError` 时记录 `last_save_error` 并提示用户，同时依靠 `console.quiet` 确保非交互 JSON 输出不被污染。
5. **目录移动快照与原子会话恢复（R-01、R-02）**：
   - `CheckpointManager` 对 `move_file` 的源目录补齐递归文件与空子目录快照，并在目标为已有目录时将实际写入路径记为 `dst/src.name`，防止 `/undo` 生成空源目录或误删既有目录内容。
   - `_load_and_validate_session_file()` 扩展为递归校验 `messages`、`work_history` 与 `memory` 嵌套字段（严格排除 `bool` 冒充 `int`）；`deserialize_*` 提供安全默认值兜底，且 `ChatSession.load_from_store()` 先在局部变量完成全部反序列化后再一次性提交状态，确保损坏数据不会污染当前 `session_id` 或上下文。
6. **目录重试幂等恢复、检查点会话隔离与超长用户消息保尾（T-01 ~ T-03）**：
   - 目录恢复不再以“目录不存在”作为跳过条件，即使上次失败已创建根目录，重试仍会逐项写回快照文件与空子目录，并同步更新失败目录的 `after_states` 防止误报冲突或假成功。
   - `DynamicCoordinator.reset_context()` 同步清理检查点与文件读快照，使 `/resume` 成功与 `/clear` 自然隔离旧会话回滚记录。
   - `/compact` 与本地摘要统一对超长用户消息执行头尾保留并加边界标识，避免关键指令位于末尾时被前向切片丢弃。

---

## 21. 安全边界、原子写入与可观测性全面加固

围绕新一轮全量审计指出的 9 项高优先级与 6 项中优先级风险，落地以下核心架构约束：

1. **网络请求双防线（`fetch_url`）**：
   - 关闭 `trust_env` 并请求 `Accept-Encoding: identity`，以 `aiter_raw()` 结合 `zlib.decompressobj` 施加原始线字节与解压后字节双重 2 MiB 硬上限，规避 `httpx 0.29.0` 自动解压放大；将连接直连已校验的公网 IP（附 `Host` 与 HTTPS `sni_hostname`）且相对重定向基于原始域名 URL 解析，消除 DNS 重绑定窗口。
2. **命令门禁保守化与敏感文件提示**：
   - 剥离 `sudo`/`env`/`timeout` 等包装器与 `git` 全局选项后再做高危判定，包装器或带全局选项的多子命令工具一律退回精确命令授权（杜绝 `git -C repo status` 放行 `git *`）。
   - `read_file` 对 `.env`、私钥与凭据类文件升为 `standard` 确认级别，防止无感泄露至外部模型。
3. **并发写保护与精准补救判定**：
   - `is_within_target_files()` 消解 `..` 穿越，并发批次对相对/绝对路径统一 `resolve()` 校验并拦截非只读 `run_command`；未声明 `target_files` 的模块强制独占串行批次。
   - 失败工具后的空/纯空白回复不再视作静默完成；Parallel 整合阶段必须真实落盘失败模块声明的全部 `target_files` 才能解除失败状态，杜绝无关写入掩盖失败。
4. **原子写入、目录状态摘要与无损大目录回滚**：
   - `write_file`/`edit_file` 先完成 UTF-8 编码再写同目录 `.tmp` 并 `os.replace()`；`/undo` 为目录计算递归内容摘要以检测外部改动，超限大目录移动回滚改为无损反向移回，`create_directory` 纳入检查点管理。
5. **CLI、进程与平台细节**：
   - JSON CLI 将启动/配置/初始化异常全部收敛为单条纯净 JSON 与非零码；`run_command` 采用流式头尾字节限额读取并在 Windows 引入 Job Object 防止 `start /b` 孤儿进程存活；`session_store` 仅在 Windows 忽略路径大小写，POSIX 施加 `0o700`/`0o600` 私有权限；`pyproject.toml` 提升 `pyyaml>=6.0.5`。

---

## 22. 1.0.0 无人值守自动化、大文件无损回滚与边界收口

围绕发布前对撤销数据安全与 CI 无人值守可靠性的核验，落地以下约束：

1. **大单文件与链式 `move_file` 无损反向移回**：
   - 将 `move_pairs` 从大目录扩展到所有 `move_file`（含大于 2 MiB 单文件及同轮链式移动），回滚优先逆序 `shutil.move`；若源路径被重建或后续链式步骤失败，保留目标文件与检查点，绝不先删目标导致唯一副本丢失。
   - `_capture_disk_state()` 对大于 2 MiB 的单文件改用 `stat`（`size:mtime_ns`）记录外部修改指纹，无需读取全文即可阻断误覆盖。
2. **非交互模式默认拒绝未授权工具**：
   - `ToolRegistry` 显式区分 `interactive`，非交互模式（文本与 JSON）仅自动放行本地只读工具，未获授权的常规/高危工具直接返回拒绝提示（引导使用 `-y/--yes`），彻底消除隐藏确认框阻塞 stdin 或回车误批准的风险。
3. **JSON CLI 参数错误结构化、UTF-8 输出与 `--version`**：
   - 在 `--output-format json` 下接管 `ArgumentParser.error()`，使 `--max-turns bad` 与 `--max-turns -1` 一样稳定返回退出码 `2` 与单行 JSON；直接向 `sys.stdout.buffer` 写入 UTF-8 字节解决 Windows GBK 控制台中文/emoji 异常；补齐标准 `--version` / `-V`。
4. **`edit_file` 严格参数校验与 Parallel 轮数契约对齐**：
   - 拒绝缺 `new_content`、非字符串内容或非布尔 `replace_all`（如 `"false"`），避免模型参数畸形时误删或批量误改；`ParallelCollaborator` 接收并执行 `max_turns` 与 `interactive`，确保直接 Parallel 与 Auto 分流 Parallel 均遵守 `--max-turns`。
5. **跨目录 `/resume --all` 会话副本分叉**：
   - 跨目录恢复不再沿用原项目 `session_id`，而是在当前工作目录创建副本，防止下一次保存静默改写原会话的 `working_dir` 归属。

---

## 23. 上下文预算模型化、工具吞吐与长任务工程化改造

针对工程能力审计中暴露的 9 项基础局限与 3 项实现缺陷，分两批完成以下架构取舍与落地：

1. **模型感知 Token 预算 + 交互端自动压缩（#1）**：
   - 弃用硬编码 `HISTORY_CHAR_BUDGET = 24000` 字符预算，改为基于 `context_window`（配置优先，未填则按模型名推断）扣除预留输出与系统提示后的 Token 预算，既避免 128k/200k 模型严重浪费，又避免 8k 小模型溢出。（注：v2.4.4 已将未显式配置的默认上下文窗口统一为 256k，详见第 34 节）
   - 自动压缩仅在交互会话达 80% 预算时于回合末触发（支持 `auto_compact: false` 关闭）；非交互单次模式不触发额外压缩 API 调用，以免浪费耗时与费用或污染 JSON 评测统计。
2. **超长工具输出“头尾预览 + 会话只读白名单落盘”（#2）**：
   - 超过 8000 字符的输出自动写入会话专属临时目录，仅向 `read_file` 注册只读白名单（写/改/删/搜索工具仍严守工作区边界），`ToolResult.to_message()` 提供头尾预览与精确分页读取指引，并在会话重置或退出时自动销毁目录与撤销授权，零污染工作区。
3. **连续只读并发屏障、`ripgrep` 双路径与编码保真（#3、#5、#8）**：
   - `ToolRegistry.execute_batch()` 仅将连续的本地免确认只读调用以 `Semaphore(6)` 并发执行并保序写回；写操作、敏感读取、`fetch_url` 与 `todo_write` 自然充当顺序屏障，在保持语义不变的前提下降低多文件探索延迟。
   - `search_code` 优先调用 `rg --json` 并保留 Python 回退；当关键词包含非 ASCII 字符且 `rg` 返回零命中时自动回退 Python 探测路径，兼顾无 BOM 的 GBK/GB18030 中文项目。
   - `_detect_text_encoding()` 处理采样边界截断并覆盖 BOM/UTF-8/GB18030/系统首选编码；`edit_file` 按原编码原子写回（无法无损解码时拒改），避免无意中把 GBK 项目文件转为 UTF-8 污染 diff。
4. **单文件原子批量编辑与后台长任务生命周期（#7、#6）**：
   - 相比脆弱的绝对行号型 unified diff，提供 `edits` 数组先在内存中全量校验再一次性原子落盘，更适合中小模型稳定执行且确认预览更清晰。
   - `BackgroundJobManager` 复用 `_WindowsJobObject` 与 POSIX 进程组管理长耗时构建/测试，`run_command(background=true)` 强制走 `standard` 确认，只读 `check_command` 支持增量游标轮询，`aclose()` 退出时统一终止全部残留任务。
5. **重试退避治理、协议适配诚实化与终端缺陷修复（#4、#9、C-1 ~ C-3）**：
   - 将固定重试升级为指数退避 + jitter + `Retry-After`（秒数与 HTTP-date）+ 总时长封顶，并分离 connect/read 超时以适配思考模型。
   - 在配置与文档中明确 `provider` 仅承担协议适配（`openai`/`openai-compatible`/`deepseek`/`azure`），开放 Azure `api_version` 配置，消除误导。
   - `/new` 改为原地关闭旧客户端、按需重载配置并保留启动覆盖参数；新增免确认 `todo_write` 工具使单模型/Leader 具备自建任务清单能力；补齐 `--no-color` 与 `NO_COLOR` 同步关闭 Rich 及 `prompt_toolkit` 着色。

---

## 24. 凭据安全存储与 `hydra web` 本地可视化工作台架构决策

针对“配置 API 密钥既不能明文落盘、又不能强迫普通用户折腾系统环境变量”的现实需求，同时为 CLI 与图形化体验提供统一底座，做出以下四项核心决策：

1. **淘汰磁盘明文密钥，采用 Windows DPAPI + `env:`（可选 `keyring`）双轨模型**：
   - `~/.hydra-code` 仅允许存储非敏感的 `api_key_ref` 引用，不再兼容旧版明文 `api_key` 或保留迁移包袱，从根源上杜绝配置文件被误提交/分享时泄露密钥。
   - 在 Windows 上通过 `ctypes` 调用内置 `crypt32.CryptProtectData`/`CryptUnprotectData` 实现零额外依赖的本机用户绑定加密文件（`~/.hydra-code-secrets.json`），若系统已安装可用 `keyring` 则自动优先使用 OS 凭据库；同时保留 `env:<VAR_NAME>` 服务于无桌面 CI 与容器部署。
   - 任何配置 API、连通性测试报错、日志与 Web 事件均贯彻“只写不读与零回显”契约，仅返回 `configured`、`source` 与首尾脱敏 `hint`。
   - 配置文件、加密凭据与历史会话默认位于用户主目录，同时支持通过 `HYDRA_HOME` 统一重定向至自定义可写目录；原子写盘临时文件统一去除前导点后加单点号前缀（如 `.hydra-code-secrets.json.<id>.tmp`），避免双点号异常命名触发安全策略拦截，且 Web 端保存失败时完整回滚内存状态与新建凭据。
2. **基于 `ContextVar` 的 UI 代理实现 CLI / Web 双前端零侵入复用同一引擎**：
   - 核查发现核心编排与工具层对 `ui` 的调用仅收敛在十余个渲染与 4 个阻塞交互方法（`confirm_tool`、`ask_user`、`prompt_loop_intervention`、`confirm_plan_execution`）。
   - 通过在全局默认 `HydraUI(_is_default_proxy=True)` 上使用 `ContextVar` 转发（同时配合 `_ContextConsole` 按上下文静默终端输出），既保留 `isinstance(ui, HydraUI)` 与既有 `patch.object(ui, ...)` 测试 100% 兼容，又使多个并发异步会话拥有彼此隔离的 `WebUIAdapter` 事件队列与 `Future` 交互桥；`todo_tools.py` 与 `parallel.py` 也同步改用 `ui.print_todo_list()` 消除终端硬编码分支。
   - `WebUIAdapter.confirm_tool` 复用 `build_tool_preview()` 生成统一 Diff 预览，并在服务端再次拦截高危工具上可能被伪造的 `session` 授权；连接取消/断开时通过 `cancel_pending()` / `close()` 自动释放挂起 `Future` 并按拒绝/中止/取消收尾，防止后台协程永久死锁。
3. **为本机工作台服务施加四道安全护栏**：
   - 本地 Web 服务具备本机文件读写、命令执行与密钥写入能力，因此默认强制仅监听回环地址（拒绝 `0.0.0.0` 等非回环绑定），启动时使用 `socket` 预绑定端口避免竞态；
   - 通过一次性 `bootstrap_token` 兑换 `HttpOnly; SameSite=Strict` 会话 Cookie（浏览器访问 `/?token=...` 后立即 `303` 重定向抹去地址栏令牌，令牌兑换即作废）；（注：v2.4.3 已升级为按端口来源隔离的 Bearer 令牌与 30 秒一次性 WebSocket 票据，详见第 33 节）
   - 在 HTTP 中间件与 WebSocket 握手入口统一校验 `Host`、`Sec-Fetch-Site` 与 `Origin`/`Referer`，阻断 DNS 重绑定与恶意网页跨站调用；
   - 错误响应统一执行 `_redact_secret()` 脱敏，防止上游 SDK 异常文本带回明文密钥。
4. **前端采用零构建纯静态 ES Modules**：
   - 相比引入 React/Vite + Node.js 构建链，`hydra_code/web/static/` 下的纯 HTML5 + CSS3 + 原生 ES Modules 可直接随 Python 包分发，离线/内网可用、零额外安装门槛，且更便于代码审查与毕设展示；所有 Markdown 与 Diff 渲染均采用“先全量 HTML 转义、再受限协议解析”的防御式实现，消除 XSS 风险。

---

## 25. 二栏工作台信息架构与四档互斥权限状态机决策

基于 `2.0.0` 首版三栏工作台的实操反馈，发现常驻右侧配置栏挤压阅读视野、左下与右下控件职责错位以及“规划发送按钮”与 `/plan` 状态重复等问题，在 `2.1.0` 中做出以下三项设计调整：

1. **收敛为“会话侧栏 + 聚焦主区”二栏结构，低频配置下沉至设置弹窗**：
   - 将模型与凭据、角色映射、全局参数及统计与变更从常驻右栏迁入左下角「设置」双栏弹窗（`Ctrl+,`），仅在顶栏保留轻量的 Token 胶囊入口、`Diff / Undo` 与「压缩对话」，把水平空间还给对话、代码块和 Diff 审批卡片。
   - 高频且每轮可变的执行/权限模式与协作策略统一收归输入框底栏，使用两个上弹胶囊选择器直接显示当前值（消除复选框与双份入口的认知摩擦），并确保切换模式只改状态、不意外发送请求。
2. **将 `/plan` 与工具授权合并为四档互斥权限状态机（`plan` / `review` / `auto` / `turbo`）**：
   - 把只读规划态与三级工具授权表达为单一 `permission_mode` 枚举，避免用户同时面对相互矛盾的布尔开关（如“既开只读规划又开自动确认”）；同时保留 `plan_mode` 与 `auto_approve` 属性，确保既有 CLI 命令和单元测试无需改动。
   - **关于 `auto` 模式的边界取舍**：在保证安全底线的前提下，经实际使用反馈将 `auto` 调整为放行所有非高危常规操作（包含文件增改移复制、普通非高危 `run_command`、`stop_command`、`fetch_url`），仅通过 `AUTO_CONFIRM_STANDARD_TOOLS` 保留对敏感文件读取（`read_file` 读取 `.env`/私钥等）的人工确认，所有 `high` 风险操作（如 `delete_file` 与高危命令）仍强制红色高危确认。
   - 记录 `last_non_plan_permission_mode`：用户在 `plan` 模式下点击“按方案执行”时自动恢复切换规划前的非规划权限档位，避免执行阶段被卡死在只读状态或意外提权。
3. **采用原生 CSS Container Queries（`@container`）实现无脚本组件级自适应**：
   - 左侧边栏支持自由拖拽宽度与快捷键收起（`Ctrl+B`）后，传统 `@media` 视口查询无法感知单栏自身的实际宽度；使用 `@container` 让侧栏与主区直接依据自身容器宽度折叠文字标签与调整间距，在不引入前端框架或额外 `ResizeObserver` 布局脚本的前提下保持平滑缩放。

---

## 26. 流式流畅度、系统目录选择、实时状态同步与 PowerShell 5.1 约束决策

基于 `2.1.0` 在真实编码长任务中的使用反馈，在 `2.1.1` 中围绕事件循环防阻塞、前端渲染管线与本机交互可靠性做出以下五项工程取舍：

1. **工具 I/O 与预览计算异步线程化 + 事件循环定期让出**：
   - 原先文件工具、检查点哈希、超大输出落盘、Diff 预览与大仓库 Python 搜索直接运行在 uvicorn 主事件循环上，容易导致工具起止帧挤在一起到达、页面一卡一卡；通过将同步磁盘操作迁入 `asyncio.to_thread()`（配合 `_state_lock` 保护共享字典与 `confirm_tool` 关闭态二次校验）并在 `chat_stream()` 与 WS `_sender()` 中引入定期让出与批次上限，既消除了后端阻塞又不破坏工具确认顺序语义。
2. **O(1) 块级增量 Markdown 渲染与自适应吐字缓冲**：
   - 长回复流式期间每帧整段重跑 `innerHTML` 会触发频繁重排并打断选中复制；将 Markdown 解析拆为 `splitMarkdownBlocks()` + `renderMarkdownBlock()`（原生支持 GFM 表格与流式未闭合围栏代码块）后，仅替换末尾变化的顶层块节点；配合按待显示长度动态调节的 60fps 吐字缓冲与基于滚动方向的 `autoScrollSticky` 判定（仅用户真实上滑才解锁吸底），兼顾实时性与丝滑观感。
3. **独立短生命周期子进程调起系统资源管理器**：
   - 在 FastAPI 主进程内直接创建 `tkinter` 会触发 Tcl 线程亲和异常与进程级 DPI 冲突；改用带 `CREATE_NO_WINDOW`（Windows）与 UTF-8 标准输出的独立子进程执行文件夹选择，同时保留 macOS/Linux 命令回退、防重入锁与无 GUI 手动输入弹窗回退。
4. **`ContextVar` 实时指标订阅与前端本地秒表解耦**：
   - 若将 Token 统计、检查点计数与看板秒表都绑定到“整轮结束”或“后端主动推送帧”，在模型长思考/工具静默期间界面会显得卡死；通过 `stats.listen_stats_updates()` `ContextVar` 回调实时推送 `stats_update`，并将协作看板计时改为后端提供 `active`/`elapsed` 锚点、前端本地 1 秒 `setInterval` 原地更新 DOM 文本，同时支持看板自由折叠并保留用户折叠与日志展开偏好。
5. **在工具 Schema 与全模式系统提示词统一注入 Windows PowerShell 5.1 约束**：
   - 仅在单一入口提示容易在 Auto/Leader/Worker/Parallel 切换时失效；将 `get_shell_syntax_rules()` 集中维护在 `command_tools.py`，同步注入 `RunCommandTool` 参数说明与全部协作模式系统提示词，从源头减少 `&&`/`||`、POSIX 参数等跨 shell 语法错误。

---

## 27. 多 Agent 局限性思辨、KV Cache 前缀工程与确定性 Harness 边界

针对社区对多 Agent 架构的典型质疑（“过量 Token 消耗、注意力分散、上下文互相污染、破坏前缀缓存、纯提示词注入治标不治本”），结合行业工程复盘（Cognition *Don't Build Multi-Agents*、Anthropic *Building Effective Agents*）与 Hydra Code 的源码实践，将核心立场与工程对策记录如下（可直接用于论文论证与答辩回应）：

1. **客观承认多 Agent 的五类真实缺陷，不将其包装为“全面优于单模型”**：
   - **用户参与度下降**：若追求“一句话黑盒跑完整个项目”，用户会丧失对需求边界与架构取舍的掌控感。Hydra Code 通过将人保留在高杠杆决策节点（`/plan` 先调研出方案再审批、Leader 按需 `ask_user` 澄清、敏感/高危操作确认、`LoopDetector` 停滞交还裁决）实现人在回路（Human-in-the-loop）。
   - **重复执行与总控微管理干扰**：群聊式共享上下文或总控逐步插嘴会打散子 Agent 注意力。Hydra Code 采用“粗粒度派发 + 独立上下文闭环 + 客观验收”，总控一次性给出目标、`target_files` 与 `acceptance_criteria`，执行期间不干预子 Agent 推理流，并通过冲突拆批、资源锁与写范围守卫从程序侧消除重复与越界写入。
   - **上下文堆积与污染两难**：若将全部原始工具输出堆回总控，总控迅速上下文爆炸；若完全不汇总，子 Agent 又容易接口割裂。同时单模型在超长跨模块任务中同样存在 Context Rot（上下文腐化）与全程旗舰单价问题。Hydra Code 的折中方案是**分层信息压缩**：子 Agent 吸收脏乱的试错过程，仅向总控返回程序核实的客观执行账单（`RunRecord`）与头尾保留的精简汇报。
   - **跨 Agent 的 KV Cache 失效成本**：不同模型/服务商无法共享 KV Cache；单模型连续多轮工具调用往往能保持高前缀缓存命中率。因此 Hydra Code **坚持“单模型优先”的混合路由**：`Auto` 将简单和强耦合任务直接分流至单模型以最大化缓存命中与低延迟，仅在复杂度或模块独立性确实需要时才启用 Leader 或 Parallel。
   - **纯 Prompt 注入治标不治本**：提示词只是软引导，确定性运行时机制（Harness）才是兜底。Hydra Code 的核心约束由程序硬逻辑承担——包括客观执行账单、写范围拦截与资源锁、窗口感知 Token 预算与自动压缩、超长输出落盘分页以及两级 `LoopDetector`。

2. **面向 Prompt Cache 的静态前缀重排实践（`leader.py` / `parallel.py`）**：
   - 此前自检发现一处真实的缓存缺陷：Leader 的 `_build_worker_messages()` 与 Parallel 的 `_execute_module()` / `_repair_module()` / `_handle_help_tool()` 曾将每次变化的任务描述、模块名、`shared_changes` 等动态字段放在 `SYSTEM` 消息开头，而把跨任务共享且篇幅最大的仓库上下文与 Shell 规则放在其后，导致同角色连续执行多个子任务时共享前缀无法命中缓存。
   - 本次统一执行 **“静态前缀前置到 `SYSTEM`、动态指令后置到 `USER`”** 重排：
     - `LeaderCollaborator._build_worker_messages()`：`SYSTEM` 固定为角色定位、工作目录、用户原始请求、Shell 约束与工作区上下文；`USER` 承载子任务描述、`target_files`、验收标准、`_shared_changes` 以及返工/升级移交信息。
     - `ParallelCollaborator`：`_execute_module()`（`content` / `coding`）、`_repair_module()` 与 `_handle_help_tool()` 均移除 `SYSTEM` 中因模块/求助而异的动态字段，使同角色多个模块或连续修复/求助调用的 `SYSTEM` 前缀逐字节一致，为上游服务端前缀缓存复用创造条件。

---

## 28. 可自定义模型思考程度架构：统一档位抽象、自定义字段映射与分级覆盖

在多厂商 OpenAI 兼容接入场景中，推理强度参数并无统一协议标准（OpenAI/DeepSeek/Azure 使用顶层 `reasoning_effort`，Qwen/vLLM 使用 `extra_body.enable_thinking`，百炼/硅基流动组合 `enable_thinking` + `thinking_budget`，智谱/豆包/Anthropic 兼容网关使用 `extra_body.thinking` 嵌套对象）。若把参数格式硬编码在客户端里，既无法按任务动态调节成本与推理深度，也难以适配新模型或中转站。

1. **三层解耦模型（`hydra_code/reasoning.py`）**：
   - **模型层（决定“怎么发”与“有哪些自定义档位”）**：在 `ModelProfile`（及内联 `RoleConfig`）中定义 `reasoning_preset`（7 种预设含 `auto` 与 `custom`）、`reasoning_effort`（模型默认）、`reasoning_field`（支持顶层键、点号嵌套与 `extra_body` 多键合并）及 `reasoning_values`（可添加自定义档位名与 JSON 值，显式 `null` 表示省略该字段）。`validate_reasoning_field()` 强制拦截 `model`、`messages`、`tools`、`stream`、`max_tokens` 等核心协议键，避免误配破坏请求结构。
   - **角色层（决定“长期默认用多高”）**：`RoleConfig.reasoning_effort` 独立于模型协议保存角色永久默认，允许同一模型在不同梯队角色上使用不同默认强度（例如 `opus` 默认 `max`、`fast` 默认 `off`）；YAML 序列化对无覆盖角色保持简写字符串，仅在存在覆盖时写入字典以保持配置可读。
   - **会话层（决定“本次对话临时怎么调”）**：CLI（`--think`、`/think`）与 Web 底栏胶囊（一级统一调节 + 二级「按角色分别设定 ▸」展开面板）均按 `会话角色 > 会话统一 > 角色默认 > 模型默认 > 全局默认` 解析并支持会话级原子持久化，临时调节不会污染全局 `~/.hydra-code`。

2. **`"default"` 与厂商 `"auto"` 语义隔离**：
   - 部分推理接口（如豆包）自身接受 `"auto"` 作为有效的思考取值，若将 `"auto"` 用作“继承默认”哨兵会导致无法透传。因此系统严格约定仅 `None` / `""` / `"default"` 表示继承，将 `"auto"` 等其他非空字符串完整保留为厂商值或自定义强度。

3. **内部辅助调用隔离与两级 400 自动降级**：
   - 通过 `ContextVar` 实现的 `use_reasoning_effort_override("off")` 在 Auto 路由分类与 `/compact` 对话压缩期间单次强制关闭思考，避免高思考档位拖慢低价值辅助调用；Web 模型连通性测试同样显式关闭思考。
   - `OpenAICompatibleClient` 支持 `set_reasoning_effort()` 原地热切换（无需重建连接池），并在 `_create_with_retry()` 中提供面向 400/422 的保守降级：自动剔除与推理模型冲突的 `temperature`、`xhigh`/`max` 不受支持时先回退至 `high` 并记住该模型本会话状态、仍被拒绝时剥离注入的思考字段；且拒绝 `off`（如接口不支持 `reasoning_effort="none"`）时仅当次剥离，不会永久禁用后续高档位请求。

4. **CLI 与 Web 交互对称性与体验细节**：
   - 在添加/编辑模型时同步内嵌独立的「思考模式配置」区块（自动推断联动、自定义字段与自定义强度行、实时 JSON 参数预览），从配置源头定义协议与自定义档位，保存后 Web 角色映射、底栏胶囊与 CLI `/think` / `/model list` 自动同步。
   - 同步将 Web 端 AI 消息显示名称统一由 `"助手"` 改为 `"hydra"`，保持品牌与命令行人设一致。

---

## 29. 面向开发场景的提示词与确定性 Harness 协同优化（含毕设消融实验设计）

观察到 Kimi、DeepSeek、Qwen、GLM 等国产模型在 Claude Code 上的基准表现普遍优于通用外壳，核心成因在于两点叠加：一是模型后训练/RL 轨迹已与“先读后改、并行只读、专用工具优先、改完实测”的交互范式高度对齐；二是宿主系统提示词与工具层护栏共同提供了强工程纪律与可行动反馈。因此单纯堆砌长篇文案收益有限，必须让提示词、工具契约与运行时 Harness 形成闭环。

1. **统一提示词内核（`hydra_code/prompts.py`）与缓存友好排布**：
   - 将原先分散且手写重复 16 行工具清单的 `chat.py`、`coordinator.py`、`leader.py`、`parallel.py` 提示词收拢到单一模块，用高信噪比精炼中文（保留工具名与工程术语英文）表达核心工程纪律、工具选择/并发策略（明确引导同轮并行发起独立只读调用以激活 `execute_batch()`）与简洁事实输出要求。
   - 严格保持“静态工程规则前置 → 半静态 Shell 与环境画像居中 → 动态任务/上下文后置”，同时确保 `Leader` / `Parallel` 同角色跨子任务与跨模块的 `SYSTEM` 前缀逐字节一致，兼顾指令密度与 Prompt Cache 命中率。
   - Leader 审查提示明确以 `[客观执行账单]` 为第一真相源（Worker 改代码未跑验证或有失败命令时优先 `review_task(approved=false)` 打回）。

2. **工具层硬护栏与可行动报错（`tools/base.py`、`tools/file_tools.py`）**：
   - **Read-before-Edit（方案 A）**：`ToolRegistry` 对已存在且非空的文件强制要求本会话先通过 `read_file` 或 `@文件` 预读注入建立快照，否则拦截并引导先读后改（新建文件与空文件直接放行）；校验顺序置于交互确认弹窗之前，避免用户点完批准才得知未先读文件。
   - **`edit_file` 近似行号定位与行号回报**：匹配失败时用锚点行 + `difflib.SequenceMatcher` 快速定位最接近的行号范围与 5 行预览，直接返回可执行的 `read_file(offset=..., limit=60)` 指令；编辑成功时回报变更起止行号，减少多余回读。
   - **工具 Schema 精修**：统一说明相对/绝对路径均支持、优先专用工具而非 Shell 替代、同文件多处改优先 `edits` 数组、`todo_write` 面向 3 步以上复杂任务。

3. **零子进程工作区工具链画像（`codebase/context.py`）**：
   - `detect_workspace_toolchain()` 仅读取根目录元数据（`.git/HEAD`、`.venv` 与 `site-packages`、`pyproject.toml`、`package.json` 及锁文件、`go.mod`、`Cargo.toml`、`pom.xml`/`build.gradle*`、`*.csproj`、`CMakeLists.txt`/`Makefile`），在 <5ms 内自动生成最多 8 行开发环境与验证命令提示注入轻量上下文，消除模型开局猜错 `pytest`/`unittest` 或 `npm`/`pnpm` 的试错轮数。

4. **改后验证单次闭环提醒（方案 A，`verify_after_edit`）**：
   - 在单模型与 Auto 简单路径中，若本轮修改了源码文件（`CODE_FILE_EXTENSIONS`）且之后未成功执行 `run_command`，在模型准备收尾时自动附带最多 1 次轻量提醒（改 `.md`/`.txt` 等非源码不打扰，最后一轮不强行超限，并可通过 YAML 或 Web「全局参数」关闭）。

5. **毕设量化消融实验建议**：
   - 依托 Hydra 现有的 `--output-format json`，固定同一模型与 10–20 道开发/修 Bug 任务，对比优化前后（或逐项开关 `enforce_read_before_write`、工具链画像、`verify_after_edit`）的四项核心指标：一次通过率、工具报错率（尤其是 `edit_file` 失配与 Shell 语法错）、平均交互轮数及缓存命中率（`cached_tokens / prompt_tokens`）。

---

## 30. 全链路状态收口与本地工作台展示投影架构

围绕实际使用中暴露的“任务清单卡滞”“历史工具假绿勾”“取消后重复补画”以及多标签与无障碍边界问题，本次升级确立了从编排层到零构建前端的状态收口与投影边界：

1. **`todo_write` 隔离与多模式/中断状态收口**：
   - 将 `todo_write` 从 Leader 与 Parallel 的全部工具列表中移除，并将提示词拆为独立的 `TODO_CHECKLIST_POLICY` 仅注入单模型/Auto 简单路径，消除模型清单与协作看板双轨并行导致的状态滞留。
   - `ToolRegistry` 以回合为边界提供 `begin_turn()`（自动重置清单）与 `finalize_todo(succeeded=...)`，保证 `process_message()` 与 `generate_plan()` 结束/取消时自动收口未完成项；`ToolRegistry.execute()` 在捕获 `asyncio.CancelledError` 时补发取消结果事件。
   - `LeaderMonitor` / `ParallelMonitor`（及对应 Web 适配器）新增 `finalize_abnormal()`，`live_monitor()` 在异常或取消退出时统一收口任务状态与阶段标题；`StreamRenderer` 修复纯思考流结束/中断时不收起的问题，前端同步收口跨卡片运行中工具胶囊、挂起交互卡与空思考块。

2. **结构化 `Message.tool_success` 与纯前端展示投影层（`projection.js`）**：
   - 在 `Message` 上新增 `tool_success: Optional[bool] = None`，由 `ToolResult.to_message()` 写入并随会话文件校验/落盘，但明确排除出 `to_dict()`，避免向第三方 OpenAI 兼容接口发送非标准字段。
   - 新增零构建原生 ES 模块 `hydra_code/web/static/projection.js`，将“存储格式”与“界面展示”解耦：分离 `<attached_context>` 附件卡片、折叠内部“已批准方案执行”系统提示，优先依据 `tool_success` 判定工具成败（缺失的历史日志退回中性态，仅明确拒绝/取消文本标红）；`session_store.py` 的 `_clean_session_preview()` 同步保持侧边栏预览干净。
   - `ui.py`、`web/ui_adapter.py` 与 `tools/base.py` 端到端透传工具 `call_id` 至 WebSocket `tool_start`/`tool_result` 事件，前端按 `call_id`（FIFO 兜底）精准匹配并永久保留工具目标路径，不再以完成态覆盖原标签。

3. **多标签状态一致性、防重复兜底与可访问性验证**：
   - `web/server.py` 通过 `broadcast_state()` 在回合与规划起止（清理 `state.active_task` 后）向全部连接广播运行态，并将 `cancel` 改为取消全局 `state.active_task`/`state.active_adapter`；前端区分 `ownsActiveTurn`，被动观察标签可在任务结束后自动对账恢复空闲。
   - 新增显式 `turnCancelled` 状态替代清空 `turnStreamedTexts` 隐式表达取消，杜绝取消规划或停止生成后 `turn_complete` 因残留 `last_response` 再次补画完整方案；`turn_footer` 改为等最终答复落位后再统一渲染。
   - 样式层分离 `--accent-text` 与 `--btn-accent-*`/`--btn-warn-hover-fg`，在浅色、暗色、徽章淡底与 hover 全组合下达到 WCAG AA（≥4.5:1）；矮视口通过 `.main-pane` 纵向滚动与媒体查询收紧看板避免输入区裁切。
   - 在保持零 Node.js 运行时依赖的前提下，引入 `tests/test_web_frontend_behavior.mjs`（标准库 `node --test`）对 `projection.js` 纯函数、`index.html` DOM 结构、15 组双主题对比度及关键前端状态守卫执行自动化回归。

4. **单次还原渲染管线与元数据刷新防误绘约定**：
   - `render.js` 在 `formatInline()` 中按 `extractCodeSpans()` → 语法字符反斜杠占位 → `replaceLinks()` 开标签占位 → 行内强调 → 单次还原（`CODE`/`ESC`/`LINK`）的固定顺序执行，使代码跨度、链接 `href` 与转义字面量互不穿刺，同时保持 Windows 路径反斜杠原样展示；`splitTableCells()` 与之共享相同的反斜杠与闭合反引号语义。
   - `web/server.py` 通过 `WorkbenchState.get_session_key()` 为快照与 `turn_complete` 提供一致的 4 段会话指纹，并在 `mode_switch` 的 `state_update` 中显式标注 `reason: "mode_switch"`，保证权限/思考/协作等轻量元数据变更与后台 `stats_update` 不会误触发时间线重绘或打断打开中的底栏弹窗，而跨标签切会话、切目录与 `/api/compact` 则通过 `broadcast_state()` 完整同步。

---

## 31. 命令安全护栏（P0+P1）、事务化文件提交与配置原子性

针对“命令误删与嵌套绕过”“审批后并发/外部改动覆盖”“大文件及复杂操作序列 `/undo` 失真”以及“Web 配置/凭据部分提交污染运行态”四类底层可靠性风险，系统补充了确定性安全与事务边界：

1. **复合/嵌套命令解析、自动模式白名单与执行前安全网（`hydra_code/tools/command_guard.py`）**：
   - 使用引号感知分段器与嵌套 Shell 解包器检查 `cmd /c`、`powershell -Command`、`bash/sh -c`、`xargs` 与 `ForEach-Object` 内部载荷，将全部删除/清空/镜像同步、破坏性 Git 命令、`-EncodedCommand`/`iex`、内联脚本删除及工作区外写重定向统一归类为 `high` 风险，防止包装层绕过红色确认。
   - `auto` 模式仅自动放行白名单内的常规开发/测试/构建命令，未知命令与后台命令仍需确认；确认面板为 `run_command` 与 `delete_file` 提供 dry-run 影响面预览；已批准高危命令执行前通过 `git stash create`（或记录 `HEAD`）创建零侵入恢复点。
   - `DeleteFileTool` 默认将目标移入会话隔离回收区，移入失败时直接中止删除（Fail-Closed），杜绝无备份直删唯一副本。

2. **事务化文件提交与全量目录回滚状态机（`tools/base.py`、`tools/checkpoints.py`）**：
   - 引入 `FileWriteGuard`、`FileWriteTool`、按路径 `asyncio.Lock` 串行提交与 `asyncio.shield` 取消收敛机制：在原子替换前二次核对审批时的分块流式 SHA-256 指纹（移除 2 MiB 上限），防止等待确认期间的外部改动或同版本并发双写被覆盖；任务在落盘途中被取消时会等待线程收敛并登记检查点。
   - `CheckpointManager` 取消冲突检测的 50 文件/2 MiB 盲区（采用全量路径+哈希清单 `DiskState`，不可读或特殊文件拒绝无确认回滚），并用 `_merge_disk_state()` 精确合并同轮父子路径状态；针对超限覆盖与链式操作维护 `disk_backups`、`moved_backups` 与 `recreated_move_sources`，仅在同轮由工具重建源路径时执行换位无损移回，外部新建同名文件仍严格受保护（即使 `--force`）。

3. **跨模块编码与原行尾一致性（`codebase/encoding.py`、`tools/file_tools.py`）**：
   - 统一提取 `bom_encoding()` / `detect_text_encoding()` / `decode_preview()` 供文件工具、代码搜索、`@文件`、Repo Map 与 Diff 预览共用，在 NUL 字节检测前优先识别 UTF-16/UTF-32 BOM，并在 `edit_file` 中完整保留原文件字节序、BOM 与 `CRLF`/`CR`/`LF` 行尾。

4. **Web 配置副本事务、规划权限隔离与精确预算记账（`web/server.py`、`chat.py`、`stats.py`）**：
   - Web 模型/角色/全局设置接口统一改为修改独立 `Config` 副本并通过 `commit_config()` 原子写盘后统一切换 `state`/`session`/`coordinator` 引用；更新 API 密钥时经 `stage_model_secret()` 写入独立键位，失败仅清理新建暂存引用，绝不破坏旧配置仍在引用的凭据。
   - 规划期间修改全局 `auto_approve` 仅更新 `last_non_plan_permission_mode` 而不提前解除只读门禁；`generate_plan()` 失败/空响应/停滞/超限统一置 `last_error` 并恢复原权限模式；`process_message()` 在 `finally` 中收敛 `finalize_todo()`；上下文预算纳入当前轮、瞬时提示、工具 Schema 与 `reasoning_content` 并动态封顶输出 `max_tokens`（预算为 `0` 时跳过阈值告警与自动压缩）；累计用量随会话快照持久化并按会话隔离恢复。

---

## 32. v2.4.1 的回滚、配置提交与会话隔离

### 32.1 检查点分别记录逻辑路径与备份位置

工具写入目录内的一个文件时，如果重新采集整个目录，其他文件刚刚发生的人工编辑也会成为检查点的预期状态。`CheckpointManager.mark_mutated()` 因此只采集本次成功修改的路径，由 `_merge_disk_state()` 将变更合并到已有清单。普通 `/undo` 再将这份清单与磁盘状态比较，发现冲突时保留检查点。

大目录移动后仍可能发生子项编辑、嵌套移动和整目录删除。`moved_dir_children` 记录目录进入回收区时已经变动的子项。逆序撤销时，快照继续按工作区路径查找，实际写入位置按相对路径映射到备份树。子项恢复完成后才移回父目录。若其中一步失败，保留未完成的路径和相关备份，解除文件占用后可以重试。这样也能区分回收前的原树和后来重建的同名目录。

### 32.2 构建客户端与写入配置的顺序

CLI 和 Web 都先修改独立的 `Config` 副本。`DynamicCoordinator.stage_agents()` 在旧客户端仍可用时构建候选客户端。候选构建失败时释放已创建的资源，写盘失败时释放整批候选客户端。保存成功后切换配置和代理，安排释放旧客户端，并刷新该会话的计价表。Web 对暂存凭据单独处理，避免失败的更新影响原引用。

`Config.bind_role_model()` 在绑定未变时保留角色覆盖值。改绑时保留角色默认思考强度，并从新模型读取其余参数。工作台表单通过 `secret.source` 判断引用来源，省略字段表示保留配置，显式提交空的 `api_key_ref` 表示清除引用。

### 32.3 由实际执行角色决定请求预算

`Config.get_role_context_window()` 依次读取角色覆盖值、模型库设置和按模型名推断的窗口。协调器在构建或重载 `ModelAgent` 时写入该值，Leader 和 Worker 各用自己的窗口。（注：v2.4.4 已将未显式配置的默认上下文窗口统一为 256k，详见第 34 节）

`guard_messages_for_window()` 对需要裁剪的请求保留系统提示和当前任务。调用者用 `task_index` 标识任务起点，防止后续以 `USER` 角色发送的纠偏提示取代原需求。消息预算取窗口的 72% 与扣除工具定义和回复预留后的剩余空间两者中的较小值。先按轮移除旧历史，再成组移除较早的调用与结果，最后按实际估算长度缩短最近的工具输出，保留头尾和完整的调用参数。`fit_model_request()` 用剩余空间限制 `max_tokens`。必要输入放不下时，请求在计入 API 调用次数之前结束。

并行整合还需区分执行记录和最终产物。`_integrate_modules()` 对本阶段创建或修改的路径重新检查磁盘状态。失败模块声明的每个目标都要有仍然存在的产物，目录目标需要有实际文件。已删除或移出目标目录的临时文件无法将该模块标记为完成。

### 32.4 会话拥有统计和后台任务

每个 `ChatSession` 持有一个 `StatsScope`，包含本轮计数、累计用量和角色单价。聊天、规划与压缩入口通过 `ContextVar` 将它传给异步子任务。Web 的状态接口和实时事件直接读取所属会话，多个标签页连接同一工作台时共享同一份统计。存档只保存累计用量，恢复时清零本轮统计并按当前单价估算费用。

重置会话时，`BackgroundJobManager.detach_jobs()` 先同步移出旧任务，再异步停止这一批进程。正在启动的任务如果发现会话已重置，会停止进程并放弃登记。正在等待输出的查询也会复核任务归属。由此避免清理协程误停新任务或向新会话返回旧日志。

### 32.5 跨分块保留解析状态

流式工具调用优先按 `(index, id)` 组合续传。分片只带其中一个字段时使用对应索引，允许未完成的调用补上迟到的索引。相同索引下交错的不同 ID 分别组装，复用 ID 的不同索引仍能生成独立调用。

后台日志切换本地编码时，会把 UTF-8 增量解码器缓存的尾部字节与当前块一起重放。对 `deflate` 响应，在解压器首次输出前保留受原始字节上限约束的前缀。识别出 raw deflate 后重放这段前缀，继续同时限制输入和解压后的长度。

### 32.6 回归依据

- [目录移动与部分恢复](../tests/test_checkpoint_sequences.py)覆盖同级人工编辑、嵌套大文件移出和失败重试。
- [配置事务](../tests/test_web_config_transactions.py)同时检查落盘内容、活动客户端、角色窗口和引用清除。
- [请求预算与并行整合](../tests/test_orchestration_regressions.py)检查实际发往模拟客户端的消息、回复上限和整合后的文件。
- [会话生命周期](../tests/test_chat_lifecycle.py)用两套单价并发运行独立工作台，并检查存档恢复和清空行为。
- [流式工具调用](../tests/test_p0_audit_fixes.py)和[后台任务与解码](../tests/test_p1_audit_fixes.py)覆盖分片交错、会话重置和逐字节分块。

---

## 33. v2.4.3 安全审计加固与 Windows 重解析点边界收口

### 33.1 隔离执行与可信可执行文件解析

文件夹选择器、Python 正则回退以及只读命令和内部工具调用统一收口到 `hydra_code/security.py` 的可信执行原语：

- `_run_dir_dialog_sync` 与 `search_code` 的正则回退 worker 均以 `[sys.executable, "-I", "-B", ...]` 启动，切换至可信 `cwd` 并剔除 `PYTHON*` 环境变量，避免工作区内的同名模块或注入环境变量劫持执行；正则回退额外限制模式长度、单行长度和扫描文件数，普通字面量与非法正则走线性匹配，复杂正则受 10 秒超时硬终止约束。
- 只读免确认命令、`rg` 与内部 `git` 均通过 `resolve_trusted_executable()` 在工作区和当前目录之外解析（Windows 只读豁免限定 `.exe`/`.com`）。`ToolRegistry.execute()` 将校验后的 `verified_argv` 传递给 `RunCommandTool` 直接 `create_subprocess_exec` 执行，不再经过 shell 重新解释；无法解析时降级为 `standard` 确认。

### 33.2 按来源隔离的工作台认证与一次性 WebSocket 票据

浏览器 Cookie 按主机名跨端口共享，`localhost` 不同端口上的其他本地服务可能与 Hydra 工作台发生会话混用或携带冲突。v2.4.3 移除 `hydra_web_session` Cookie，改由 `WebAuthManager` 管理三层凭据：

- 启动时输出 `/#token=...` 片段 URL（`fragment` 不随 HTTP 请求发往服务端），前端加载后立即清除地址栏并通过 `POST /api/auth/bootstrap` 兑换按端口来源隔离的 `Authorization: Bearer` 令牌，仅保存于 `sessionStorage` 并以 `credentials: "omit"` 发起请求。
- WebSocket 建连前通过 `POST /api/auth/ws-ticket` 申请 30 秒有效、使用即作废的一次性票据（`/ws/session?ticket=...`）。
- 会话设置 12 小时空闲与 24 小时最长有效期；`POST /api/auth/logout` 立即吊销令牌并关闭绑定的活动 WebSocket 连接。

### 33.3 Windows 重解析点（Junction）边界与检查点父目录校验

共享原语 `is_reparse_or_symlink()` 与 `remove_reparse_or_file()` 统一覆盖 POSIX 符号链接与 Windows Junction/重解析点，并接入 `file_tools.py`、`codebase_tools.py`、`codebase/context.py`、`codebase/mentions.py` 及 `input_handler.py`：

- `copy_file` 先解析并校验目标路径，再以同目录临时文件 + `os.replace` 提交，并在替换前再次核对边界未漂移。
- `CheckpointManager` 改为严格失败关闭的目标路径提取（`strict=True`），在检查点中记录 `workspace_root` 和 `parent_identities`。无论是否指定 `--force`，`/undo` 都必须校验父目录链位于工作区内；普通回滚还检查未被工具修改的父目录身份是否变化。恢复过程使用 nofollow 读取和原子写入，不对重解析点调用 `shutil.rmtree`。

### 33.4 会话文件私有 ACL 与明文 HTTP 端点显式授权

- `session_store.save_session()` 在写入会话明文前拒绝符号链接和重解析点路径；Windows 通过 `advapi32` 设置仅允许当前用户/系统/管理员访问的私有 ACL 并回读 SDDL 校验，POSIX 强制 `0o700`/`0o600` 与 `O_EXCL`，任一校验失败均以 `PermissionError` 失败关闭。
- 模型 `base_url` 默认只允许 `https://` 与回环地址 `http://`（`localhost` / `127.0.0.1` / `::1`）。确需接入内网或远端明文 HTTP 模型服务时，必须在模型/内联角色配置或 Web 模型表单中显式开启 `allow_insecure_http`。

### 33.5 回归依据

- [安全审计回归测试](../tests/test_security_review_fixes.py)覆盖隔离执行、可信可执行文件、Bearer/票据认证、正则超时、重解析点边界、私有 ACL、HTTP 校验及检查点父目录验证。
- [工作台服务端测试](../tests/test_web_server.py)、[前端行为测试](../tests/test_web_frontend_behavior.mjs)和[检查点序列测试](../tests/test_checkpoint_sequences.py)同步验证认证交互与回滚兼容性。

---

## 34. v2.4.4 统一 256k 默认窗口、Leader 委派韧性与 Web 实时日志看板

### 34.1 默认上下文窗口统一为 256k

模型迭代速度远快于客户端内置名称表，继续依赖启发式模型名推断容易将新模型或自定义代理别名误判为 32k/64k 小窗口，导致过早压缩或截断。v2.4.4 在 `config.py` 中新增 `DEFAULT_CONTEXT_WINDOW = 256_000`，让 `infer_context_window()` 对未显式配置的任意模型统一返回 `256_000`，同时同步替换各编排器中的旧回退字面量。显式优先级仍保持“角色覆盖 > 模型配置 > 默认 256k”，小窗口模型仍可通过配置显式收紧。

### 34.2 客户端协议自愈、流式安全重试与当前轮 reasoning_content 保护

针对 Leader 委派给 `fast`/`pro` 时在代理与思考模型上易触发 400 或流中断、且失败原因被界面吞没的问题，本版本从请求适配、重试预算和编排可见性三处收敛：

- **协议兼容与一次性 400 自愈**：`openai_compatible.py` 兼容 `delta.reasoning` 与 `delta is None` 分片，扩充思考/温度参数剥离关键字；遇到消息结构类 400 时按服务端报错执行一次性自愈（补齐或剥离 `reasoning_content`，或为带 `tool_calls` 的 `assistant` 消息补齐 `content: ""`），且不改动 `Message.to_dict()` 的通用语义。
- **退避预算与流式安全重试**：`max_retry_elapsed` 改为仅累计退避等待时长，避免慢请求本身耗尽重试预算；扩展 `httpx` 连接/读写/协议异常与 HTTP `408` 的可重试集合，并在 `chat_stream()` 中仅当尚未向用户输出可见正文、无回调或回调显式标记 `_retry_safe = True`（如后台 Worker 流）时允许流式中途重试。
- **当前轮思考链保护与失败摘要保留**：`leader.py`、`utils.py` 与 `parallel.py` 在消息准备与窗口裁剪时保留 `last_user_idx` 之后的当前轮 `reasoning_content`，仅在紧急溢出且截断工具结果仍无法装下时释放；Worker/委派/审查失败不再清空 `detail`，在监控看板和运行日志中保留 `调用异常: <brief>`、`委派异常: <brief>`、`执行异常: <brief>` 与脱敏后的完整错误详情。

### 34.3 Web 实时日志管线与右侧专属看板

为避免协作失败时只能在对话区看到笼统报错，`ui.py` 新增无副作用的 `emit_runtime_log()` 与 `HydraUI.emit_log()` 扩展点，由路由、客户端、工具与 Leader 编排器输出带级别、分类和详情的结构化日志。`web/ui_adapter.py` 将其与回合头、阶段切换、工具起止（含监控激活期的目标与错误）及 Leader/Parallel 监控日志桥接到 `WorkbenchState`：

- 后端维护 500 条环形缓冲，提供 `GET /api/logs`、`DELETE /api/logs` 及 WebSocket `log_entry`/`logs_cleared` 事件，并在 `_sender` 队列中合并连续 `monitor_update` 避免高频协作刷新造成积压。
- 前端在主工作区右侧新增可折叠、可拖拽调宽的 `#logPanel`（`Alt+L` 或顶栏按钮切换，`>= 1280px` 默认展开，窄屏抽屉化），支持级别/分类/关键词筛选与计数、自动滚底/回到底部、复制与清空、未读错误角标、错误详情展开，并在 Leader 监控失败行上高亮并支持一键跳转对应日志。

### 34.4 历史会话置顶与安全删除

`session_store.py` 使用独立的空 `.pin` 标记文件表示置顶状态，避免修改会话 JSON 的 `mtime` 或被下一轮自动保存覆盖。超出 30 条上限执行自动清理时跳过存在 `.pin` 的存档；置顶与删除均通过 `_session_path_for_update()` 校验完整会话 ID（拒绝编号、前缀或清洗后匹配）、校验文件内 `session_id` 与文件名一致，并拒绝符号链接与重解析点。Web 侧栏同步提供图钉置顶（进行中会话固定排最前）和核对摘要与工作目录后的确认删除。

### 34.5 回归依据

- [Leader 架构测试](../tests/test_leader_architecture.py)、[思考与客户端配置测试](../tests/test_reasoning_config.py)和[开发 harness 测试](../tests/test_developer_harness.py)覆盖 256k 默认窗口、400 自愈、流式安全重试、当前轮 `reasoning_content` 保护及失败摘要保留。
- [UI 适配器测试](../tests/test_ui_adapter.py)、[工作台服务端测试](../tests/test_web_server.py)和[前端行为测试](../tests/test_web_frontend_behavior.mjs)覆盖日志缓冲、`/api/logs`、WS 事件、日志面板交互及会话置顶/删除。
- [错误传播测试](../tests/test_error_propagation.py)覆盖失败退出码语义并补齐 `HYDRA_HOME` 临时隔离。

## 35. v2.4.5 按实际进展判断工具循环并保留分页信息

### 35.1 区分重复操作与正常推进

`ToolResult.to_message()` 将文件路径、内容摘要、实际行区间、后台任务状态和完整输出路径放入本地 `Message.tool_metadata`。这些字段供编排器使用，模型请求和持久化会话均不包含该字段。单模型、只读规划、Auto 简单路径、Leader、Worker 以及 Parallel 的三个执行阶段都将本轮结果按调用顺序交给 `LoopDetector`。

- **实际读取**　同一版本的文件按返回区间比较。纯读取批次忽略工具排列顺序。任一文件读到新行都算作翻页进展。连续读取相同文件集合且没有新行时，累计 20 轮触发保底预警。切换工具或读到新行会中断连续计数。
- **短期历史**　保留最近 80 轮的指纹和读取区间。连续或非相邻的等效调用通常第 3 次预警。两步往返单独判断，多步循环比较最近 3 个指纹与更早的序列。若 16 步序列从头重复，第 19 轮可识别，第 20 轮继续重复则升级处理。预警也会在 80 轮后失效。
- **写操作**　文件读取复用现有快照摘要。相同内容的写入先校验写保护，再跳过替换。重复创建已有目录也不计入变更。有效写入清除读历史，另保留跨写入的短期指纹，识别内容反复回到旧状态。每个 Worker 只依据自身工具结果更新进展，其他 Worker 修改同一文件时，下一次读取会得到新的文件摘要。
- **后台任务**　按任务标识、状态、输出游标和退出码识别进展，忽略耗时和显示选项。单独调用 `check_command` 并显式等待运行中任务时，相同状态在窗口内累计 20 次才预警。若仍无进展，再次命中则升级处理。非阻塞查询和已结束任务使用常规阈值。原有轮数与 Worker 步数上限仍然生效。

### 35.2 分页、裁剪与日志

`read_file` 在跳过前文时用相同的行数和字符预算计算上一页起点。模型应按返回的下一页偏移继续读取。Web 日志显示读取、搜索的分页参数和后台任务查询选项，`tool_start.target` 保持兼容。

单模型取消最近 6 条工具结果之外的固定头部截取。Leader 和 Parallel 在已有异常处理范围内通过 `fit_model_request()` 一次核算预算。若不得不缩短工具结果，`clip_tool_output()` 在字符预算内保留头尾，并在空间允许时附上完整输出的回读路径。Parallel 单独传递共享发现，避免把分页提示挤到工具结果中间。

### 35.3 回归依据

[循环治理测试](../tests/test_loop_governance.py)覆盖长文件翻页、重复批次、写入循环、后台任务与并发 Worker。[编排回归测试](../tests/test_orchestration_regressions.py)覆盖小窗口错误处理、回读定位和 Parallel 三阶段。[界面适配器测试](../tests/test_ui_adapter.py)覆盖日志参数、长路径预览及告警级别。
