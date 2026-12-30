# Hydra Code

当前版本 **v2.4.5** · [更新日志](CHANGELOG.md) · [架构决策](docs/ARCHITECTURE_DECISIONS.md)

Hydra Code 是一个在本地终端运行的 AI 编程助手。它通过 OpenAI 兼容接口调用模型，支持按角色选择模型、自动路由、Leader 分工和分批并行执行。

- **模型与角色解耦**：在 YAML 中维护模型库，多个角色可以引用同一个模型。
- **工作区工具**：读写文件、搜索代码、执行命令和读取网页内容。
- **并行模式**：按架构设计分批并行实现各模块，支持基于 `target_files` 冲突自动拆批、文件级加锁、客观执行账单、结构化协作工具（`share_discovery` / `request_help`）与并发写保护，整合阶段直接输出最终报告。
- **API 统计与重试**：启用 `stream_options.include_usage` 采集真实输入/输出/缓存命中 Token（不兼容时自动降级估算）；对 429/5xx/网络抖动在请求发起阶段自动退避重试。
- **精确编辑与 Diff 确认**：`edit_file` 默认要求唯一匹配（可设 `replace_all=true` 全部替换）；确认框对 `edit_file` 和覆盖/新建 `write_file` 展示变更预览。
- **工程体验与安全加固**：三级工具风险授权与高危命令红色预警、`fetch_url` DNS/重定向 SSRF 防护与 2 MB 流式限流、`.gitignore` 统一忽略规则、`HYDRA.md`/`AGENTS.md`/`CLAUDE.md` 自动加载、`/diff` 与 `/undo` 文件快照回滚、`/sessions` 与 `/resume` 会话持久化、`prompt_toolkit` 多行粘贴与 Tab 补全以及非交互管道模式。

> 本地运行指交互界面和工具在本机运行，不代表离线推理。请求和相关代码上下文会发送到你配置的模型服务。请使用可信服务，并在独立的工作目录中运行。

## 角色说明

系统按“**成本 × 能力**”划分为四级算力梯队，使调度逻辑与具体厂商模型解耦（定义见 `hydra_code/orchestration/roles.py`）：

| 角色 | 梯队定位 | 典型承担任务 |
|------|----------|--------------|
| `fast` | 轻量经济档 | Auto 路由分类、快速问答、代码搜索、小改动与执行测试命令 |
| `pro` | 均衡主力档 | 常规功能实现、日常重构、单元测试与中等复杂度模块 |
| `sonnet` | 强编码调试档 | 复杂实现、跨模块重构、疑难排错与返工阶梯升级目标 |
| `opus` | 旗舰统筹档 | 高难度架构设计、Leader 默认规划审查、Parallel 规划修复整合与疑难兜底 |

## 安装

推荐使用 Python 3.12 或更新版本，以开发模式安装，这样修改代码后无需重新安装即可生效：

```bash
# 在项目根目录下运行
pip install -e .
```

安装完成后，你可以直接使用 `hydra` 命令启动程序，而不需要输入 `python -m hydra_code`。

> **注意**：如果安装后提示找不到 `hydra` 命令（如 `hydra : 无法将“hydra”项识别为 cmdlet...`），这是因为 Python 的脚本目录没有添加到系统 PATH 环境变量中。
> 
> 解决方法：
> 1. 将报错信息中提示的路径（例如 `...\Python313\Scripts`）添加到系统环境变量 Path 中。
> 2. 或者继续使用 `python -m hydra_code`。

## 配置

在终端运行 `hydra --init` 创建示例配置文件 `~/.hydra-code`。配置文件**不保存明文 API 密钥**，仅支持 `api_key_ref` 引用（`dpapi:` / `env:` / 可选 `keyring:`）：

- **本机零环境变量使用（推荐）**：在交互模式执行 `/key set <模型名>`，或运行 `hydra web` 在本地工作台录入；Windows 下自动通过原生 DPAPI 加密写入 `~/.hydra-code-secrets.json`（安装 `keyring` 后优先使用系统凭据库）。
- **CI / 容器环境**：使用 `env:<环境变量名>` 引用进程环境变量。
- **自定义数据目录（可选）**：设置环境变量 `HYDRA_HOME` 可将配置文件、加密凭据文件与历史会话目录统一切换至指定路径（默认位于用户主目录）。

你可以配置**模型库 (models)**，然后在**角色 (roles)** 中引用它们：

```yaml
single_model_mode: true
default_work_mode: fast
max_tokens: 4096
temperature: 0.0
auto_approve: false

# 1. 定义模型库（仅存 api_key_ref，不存放明文密钥）
models:
  deepseek-official:
    provider: deepseek
    api_key_ref: "env:DEEPSEEK_API_KEY"
    base_url: "https://api.deepseek.com"
    model_name: "deepseek-chat"
    description: "DeepSeek 官方接口"

  gpt-4-azure:
    provider: azure
    api_key_ref: "env:AZURE_OPENAI_API_KEY"
    base_url: "https://my-azure.openai.azure.com"
    model_name: "gpt-4"
    api_version: "2024-05-01-preview"
    description: "Azure 美东区域"

# 2. 分配角色（引用上面的模型名称，或直接内联配置）
roles:
  fast: deepseek-official  # 引用模型库
  pro: gpt-4-azure         # 引用模型库
  sonnet: deepseek-official
  opus:
    # 也可以直接在这里内联配置
    provider: openai
    api_key_ref: "env:OPENAI_API_KEY"
    base_url: "https://api.openai.com/v1"
    model_name: "gpt-4"
```

`single_model_mode: true` 时按 `default_work_mode` 选择单模型角色；设为 `false` 时启动自动路由。`provider` 仅用于协议适配（支持 `openai` / `openai-compatible` / `deepseek` / `azure`，其他兼容 OpenAI 接口的服务商统一填 `openai` 并设置 `base_url`）。模型 `base_url` 默认仅允许 `https://` 与回环地址 `http://`（`localhost` / `127.0.0.1` / `::1`）；如需连接非回环明文 `http://` 端点，必须在模型或内联角色配置中显式设置 `allow_insecure_http: true`（或在 Web 工作台模型表单中勾选对应选项）。配置同时支持可选的 `context_window`（窗口 Token 数，未填默认 256k / 256000）、`request_timeout`（请求超时秒数，角色 → 模型 → 全局 → 120s）、`auto_compact`（默认 `true`）、`verify_after_edit`（默认 `true`，修改源码文件后未跑验证命令时在单模型/Auto 简单路径最多提醒一次）、Azure 专用的 `api_version`，以及模型/角色/全局思考强度配置（`default_reasoning_effort`、`reasoning_preset`、`reasoning_effort`、`reasoning_field`、`reasoning_values`）：

- 支持标准档位 `default`（继承）/ `off` / `low` / `medium` / `high` / `xhigh` / `max` 和自定义档位。自定义映射可传递布尔值、有限数值或 JSON 对象。建议在 YAML 中将 `"off"` 加上引号。若加载配置时报告数值溢出，请检查自定义映射中的 `.inf`、`1e309` 等值。
- 协议预设支持 `auto`、`reasoning_effort`、`enable_thinking`、`thinking_budget`、`thinking_object`、`none`、`custom`；`reasoning_field` 支持点号嵌套路径与 `extra_body` 多键合并（禁止覆盖 `model`/`messages`/`tools`/`stream` 等核心协议字段）。
- 生效优先级为：`会话角色 > 会话统一 > 角色默认 > 模型默认 > 全局默认`；无覆盖的角色仍保持简写字符串 `fast: deepseek-official`，有角色级 `reasoning_effort` 等覆盖时使用 `{ use_model: ..., reasoning_effort: ... }`。更改配置后可先运行 `hydra --roles` 核对角色映射。

### 修改已有模型

在工作台保存角色映射或运行 `/model use` 时，沿用原模型会保留该角色的 `max_tokens`、`context_window`、`request_timeout` 和 `api_version`。切换到另一模型时会保留角色的默认思考强度，其他覆盖项需按新模型重新设置。模型客户端初始化或配置文件写入失败时，当前会话继续使用原配置。

在工作台编辑模型时，留空本机密钥输入框会保留已有密钥。要取消已有的 `env:` 引用，请在环境变量模式下清空引用并保存。即使变量尚未设置，也可以清除引用。此操作只修改模型配置，系统环境变量保持原样。

## 使用方法

```bash
# 查看版本号
hydra --version

# 查看本地配置
hydra --config

# 进入交互式会话（也可用 python -m hydra_code）
hydra

# 指定工作目录，执行单条请求
hydra -d ./demo "解释这个项目的目录结构"

# 非交互模式显式限制最大轮数（0 表示交互不限、非交互默认 50）
hydra --max-turns 30 "修复失败的测试"

# 仅本次会话指定思考强度（支持统一档位或按角色批量覆盖）
hydra --think high "分析性能瓶颈"
hydra --think opus=max,fast=off "设计并实现模块拆分"

# 非交互结构化 JSON 评测输出（含响应、分角色 Token、费用与文件变更）
hydra --output-format json "解释 @README.md"

# 禁用终端 ANSI 颜色输出（也支持 NO_COLOR 环境变量）
hydra --no-color "解释项目结构"

# 非交互管道模式（出错时返回退出码 1）
git diff | hydra "审查这些改动"
```

进入交互会话后，输入 `/fast`、`/pro`、`/sonnet` 或 `/opus` 切换到指定角色的单模型模式。支持多行粘贴不拆包、`Alt+Enter` / `Ctrl+J` 换行、Tab 补全 `/` 命令与 `@文件`（提交消息时自动预读并注入文件内容）。使用 `/help` 查看全部命令（含 `/plan`、`/compact`、`/diff`、`/undo`、`/sessions`、`/resume`）。

### 工具确认（三级风险策略）

默认 `auto_approve: false`，单模型、Auto、Leader、Worker 和并行模式统一经过三级风险门禁：

- **本地只读工具默认免确认**：`read_file`（`.env`、私钥等敏感文件除外）、`list_directory`、`search_files`、`search_code`、`get_file_info`、`todo_write`、`check_command` 可直接执行，减少高频打断。连续的本地免确认只读工具会自动并发执行（`todo_write` 除外）以降低多文件探索延迟。
- **常规操作 `[Y/a/n]`**：写入/编辑/移动/复制/创建目录、`read_file` 读取敏感文件、`fetch_url`、`run_command(background=true)`、`stop_command` 及常规终端命令弹出黄色确认框与 Diff 预览。回车或 `y` 允许本次，`a` 在本会话内免确认该工具（包装器命令与带 `-C` 等全局选项的 `git` 仅按精确命令放行），`n` 拒绝。
- **高危操作 `[y/N]`**：`delete_file` 以及匹配高危规则的命令（经引号感知复合拆分与嵌套 Shell 解包识别全部删除/清空/镜像同步、破坏性 Git、`-EncodedCommand`/`iex`、内联脚本删除及工作区外写重定向等）弹出红色 `⚠ 高危预警` 面板与 dry-run 影响面预览，回车默认拒绝，且不会因之前对常规工具选择 `a` 而跳过确认；已批准的高危命令执行前会自动记录零侵入 Git 安全快照（`git stash create` 或当前 `HEAD`）并附带恢复指令。
- 并行任务依次询问，已批准的工具仍可并行执行。Leader 内部的任务分派和审核无需确认，但不能替 Worker 批准工具调用。
- 非交互模式（含 `--output-format json`）下默认仅放行本地只读工具，未获授权的常规/高危工具直接拒绝而不等待键盘输入；如需在无人值守场景下放行，请显式传入 `-y/--yes` 或配置 `auto_approve: true`。
- `hydra -y` 或模式命令加 `-y`（如 `/leader sonnet -y`）会为当前会话开启全量自动确认。`/yes` 可随时切换，`/config` 查看当前状态。切换模式、清空历史、使用 `/model use` 更换模型均保留当前状态，不会把临时授权写回配置文件。
- `hydra --config` 查看配置文件中的默认值；只有将 `auto_approve` 设为 `true` 才会默认跳过全部确认。

`git clean` 的影响预览会忽略静默显示选项，保留支持的路径范围和排除规则。命令带有 Git 全局选项时会跳过本地预演，并提示手动核对。预览只反映当时的工作区状态。

`run_command` 不读取终端输入，也不会在命令失败后自行安装依赖或重跑。工具确认不是沙箱，也不控制工作区扫描或发送给模型的上下文。请在可信的工作目录中使用，并检查命令的完整内容。

## 本地可视化工作台（`hydra web`）

对于不想手动编辑 YAML 或配置环境变量的使用者，可以直接启动本地可视化工作台（无需安装 Node.js）：

```bash
# 启动并自动在默认浏览器打开（随机空闲回环端口）
hydra web

# 指定工作目录与端口，且不自动打开浏览器
hydra web -d ./demo -p 8765 --no-browser
```

工作台与 CLI 共享同一套多模型协作引擎，主要能力包括：

- 在左侧的**历史会话**中，点击记录右侧的图钉可置顶或取消置顶，进行中的会话始终排在最前。点击垃圾桶后，核对摘要和工作目录再确认删除。删除会同步移除 CLI 使用的本地存档，无法撤销。删除当前会话会开启空白会话，如有任务正在执行，需先停止该任务。
- **可视化模型与凭据中心（左下角设置弹窗，`Ctrl+,`）**：整合「模型与凭据」「角色映射」「全局参数」「统计与变更」四个标签页，支持增删改模型库、掩码录入密钥（本机加密存储或 `env:` 引用）、一键测试连通性、在新增/编辑模型表单内直接配置「思考模式配置」（自动识别联动、协议预设、自定义字段与自定义强度行、实时 JSON 参数预览）、四级角色映射（含角色永久默认思考强度与不支持提示）、开关式全局参数（含全局默认思考强度与改后验证提醒）以及分角色 Token、缓存命中、估算费用与文件变更统计。
- **双栏协作工作台与自适应布局**：默认采用温暖亮色主题（支持切换暗色），双主题小字与交互按钮均达 WCAG AA 对比度标准；左侧可自由拖拽调整宽度并支持收起（`Ctrl+B`，窄屏跨断点自动收起抽屉）管理历史会话（支持当前/全部目录切换、进行中会话实时置顶、干净预览摘要及跨目录副本恢复）；输入栏外部上方提供工作目录胶囊（点击调用系统资源管理器选择目录，旁配手动输入按钮与 Git/规范文件标签）；主区将 AI 消息名称统一展示为 `hydra`，采用块级增量流式渲染并完整支持 GFM Markdown 表格、未闭合代码块实时成块、暖色渐变粒子运行指示器、右上角 Token 实时同步，以及限高、可自由折叠并在结束后自动收起为摘要条的 Leader/Parallel 看板与任务清单；历史回放通过独立展示投影拆离附件与已批准方案提示，按结构化结果展示工具成败，并通过 `call_id` 精确关联工具目标路径；内置交互式工具审批/Diff（强制回滚含应用内二次确认）/澄清/`/plan` 卡片、统一的弹窗焦点管理与键盘无障碍支持、多标签运行态实时同步与全局停止（支持中英文标点后 `@文件` 自动补全、Markdown 反斜杠转义与链接保护、压缩对话即时重绘、代码块复制与回到底部）。
- **实时日志专属看板**：右侧提供可折叠、可拖拽调宽的实时日志面板（顶栏「实时日志」按钮或 `Alt+L` 开关，宽屏 `>= 1280px` 默认展开，窄屏抽屉化），支持按级别（`ERROR`/`WARN`/`INFO`）、分类（`llm`/`tool`/`leader`/`routing`/`system`）与关键词筛选、自动滚底/回到底部、复制与清空、未读错误角标、展开错误详情及从 Leader 失败行一键跳转对应日志；后端维护 500 条环形缓冲，提供 `GET /api/logs`、`DELETE /api/logs` 与 WebSocket `log_entry`/`logs_cleared` 事件。
- **直观底栏选择器与四档权限模式**：输入框底栏直接显示当前选中的执行/权限模式、思考程度与协作策略（`Auto` / `Leader` / `Parallel` / 单模型角色，切换即生效且不误触发发送）。「思考程度」胶囊在一级菜单提供统一档位与自定义强度快捷输入，二级「按角色分别设定 ▸」展开面板可独立控制 `fast`/`pro`/`sonnet`/`opus` 四个角色并支持一键重置。权限模式在 `规划模式 (plan)`（只读调研出方案）、`请求审查 (review)`（常规与高危操作均需确认）、`自动模式 (auto)`（自动放行常规编辑、常用只读/测试/构建命令与联网，未知命令、高危操作与读取敏感文件仍须确认）与 `极速模式 (turbo)`（本会话全部免确认）四档间互斥切换；批准规划方案执行后自动恢复原非规划权限档位。
- **四道本地安全护栏**：仅允许绑定回环地址（`127.0.0.1` / `localhost` / `::1`）；启动输出带 `#token=...` 片段的回环地址，前端通过 `POST /api/auth/bootstrap` 兑换按端口来源隔离的 `Authorization: Bearer` 会话令牌并存入 `sessionStorage`（12 小时空闲 / 24 小时最长有效期，可通过 `POST /api/auth/logout` 吊销），WebSocket 经 `POST /api/auth/ws-ticket` 申请 30 秒一次性票据建连（不再使用跨端口共享 Cookie）；校验 `Host` / `Origin` / `Referer` / `Sec-Fetch-Site` 防御 DNS 重绑定与跨站调用；任何接口、错误与日志均严禁回显完整明文密钥。

## 协作模式

### Leader 模式
由最强的 Leader 模型统筹规划、制定设计决策并审查结果，将搜索、编辑、构建和测试委派给更经济的 Worker 模型。实时显示 Round 进度、Worker 状态和活动日志。
```bash
/leader          # 默认使用 Opus 作为 Leader
/leader sonnet   # 指定 Sonnet 作为 Leader
```
- **按需接管**：存在可用 Worker 时，Leader 默认仅拥有编排工具与只读观察工具；需要亲自修改或运行命令时通过 `take_over(reason)` 解锁。
- **结构化委派与安全并发**：`delegate_task` 支持 `target_files` 与 `acceptance_criteria`；同轮多个任务仅在目标文件明确互不重叠时并发执行，否则自动串行。
- **客观账单与闭环返工**：Worker 返回结果自动附带程序记录的文件变更和命令状态；`review_task(approved=false)` 会复用原 Worker 上下文返工，并支持无进展预警与 `escalate_to` 阶梯升级。
- **按需澄清与循环检测**　Leader 可以用 `ask_user` 澄清关键歧义。交互模式下主循环默认不限轮数，非交互默认 `50` 轮，可用 `max_turns` 或 `--max-turns` 调整。检测到重复操作时先提醒模型换一种方法，持续停滞时请用户介入或自动停止。每个 Worker 独立判断进展，保留 `20` 步预算。
- **失败可见性与思考链保护**：Worker 或委派调用失败时在监控看板与实时日志中保留具体失败摘要与错误详情，且多轮工具调用期间保护当前轮 `reasoning_content`，降低思考模型与代理接口的 400/流中断失败率。
- **架构决策文档**：关于模式选型、KV Cache 权衡、权限约束与返工控制的设计说明详见 [docs/ARCHITECTURE_DECISIONS.md](docs/ARCHITECTURE_DECISIONS.md)。

### 并行模式

优先由 `Opus` 设计架构和分配模块，按 `target_files` 分批执行。模块修复失败后，整合阶段会逐项检查声明的目标。只有整合阶段实际写入且最终仍存在的文件才计入补救结果。目录目标需要有保留下来的文件，临时文件被删除或移出后留下的空目录不算完成。

```bash
/parallel
```

### 自动模式
根据任务特征智能选择执行策略，支持多维度分析：

```bash
/auto
```

#### 路由分析维度
Auto 模式会静默分析以下四个维度：

| 维度 | 取值 | 说明 |
|------|------|------|
| **复杂度** | `simple` / `moderate` / `complex` | 辅助评估任务规模 |
| **领域** | `coding` / `content` / `general` | 影响协作提示词策略 |
| **意图** | `new` / `modify` / `qa` | 影响代码修改方式 |
| **策略** | `single` / `leader` / `parallel` | 直接决定执行模式 |

#### 执行策略

| 策略 | 执行方式 | 模型选择 |
|------|----------|----------|
| `single` | 单模型快速响应 | Fast → Pro → Sonnet → Opus |
| `leader` | Leader 主从协作模式 | Opus → Sonnet → Pro（默认 Leader） |
| `parallel` | Parallel 分批并行模式 | Opus → Sonnet → Pro → Fast（规划/修复/整合） |

若路由分析失败且请求较长（> 80 字符）且有多个可用模型，会自动保守降级至 Leader 模式。

#### 领域感知
Leader 会根据任务领域调整策略：
- **coding**: 严格遵守代码规范，确保代码可运行
- **content**: 侧重于结构清晰、语言优美
- **general**: 直接回答问题，必要时调用工具验证

#### 意图感知
Leader 会根据用户意图调整行为：
- **new**: 从头设计实现，确保架构合理
- **modify**: 先理解现有代码，只修改必要部分，保持风格一致
- **qa**: 提供准确详尽的解答


## 交互命令

| 命令 | 描述 |
|------|------|
| `/help` | 显示帮助信息 |
| `/new` | 原地开启新会话（重载磁盘配置并保留当前工作目录、轮数与自动确认覆盖参数） |
| `/roles` | 显示角色梯队配置 |
| `/config` | 显示当前配置 |
| `/model list` | 列出模型库（含思考协议与自定义档位摘要） |
| `/model use <role> <model_name>` | 切换角色绑定的模型并保存配置；就地重建客户端，保留当前模式和历史 |
| `/model think <model> [preset\|default\|field\|set\|del]` | 查看或修改指定模型的思考协议预设、默认强度、自定义字段路径与档位映射 |
| `/model role-think <role> <level>` | 设置或清除指定角色的永久默认思考强度（`default` 清除） |
| `/think [强度 \| role 强度 \| opus=max,fast=off \| reset]` | 查看或切换当前会话思考强度（别名 `/reasoning`，支持统一、按角色覆盖与自定义强度） |
| `/key status` / `set <model>` / `delete <model>` | 查看脱敏凭据状态、安全录入或清除模型 API 密钥（写入本机加密存储，不在配置文件落明文） |
| `/fast` `/pro` `/sonnet` `/opus` | 切换到对应单模型档位 |
| `/leader [role]` | 切换到 Leader 主从模式（默认 `opus`） |
| `/parallel` | 切换到 Parallel 并行模式 |
| `/auto` | 切换到 Auto 自动路由模式 |
| `/clear` | 清空当前会话的历史、统计和检查点，并清理后台命令 |
| `/context` | 显示代码库上下文 |
| `/status` | 显示协作状态 |
| `/memory` | 查看本次会话的记忆统计 |
| `/stats` | 查看 API 调用、Token 与估算费用（本轮 + 会话累计） |
| `/plan [需求]` | 只读规划模式（无参数切换开关，带需求先调研出方案再确认执行） |
| `/compact [重点]` | 优先调用经济模型将长对话压缩为结构化中文摘要 |
| `/diff` | 查看最近一轮文件变更 Diff |
| `/undo [n] [--force]` | 回滚最近 `n` 轮文件变更（默认 1，外部修改时中止，恢复失败保留检查点可重试，加 `--force` 强制覆盖） |
| `/sessions [--all]` | 列出已保存的历史会话（默认仅当前工作目录，`--all` 查看全部目录） |
| `/resume [id] [--all]` | 恢复指定历史会话（默认仅当前工作目录，`--all` 跨目录恢复会在当前目录创建副本，不覆盖原会话，留空恢复最近一条） |
| `/yes` | 切换当前会话所有模式的全量自动确认 |
| `/exit` | 退出 CLI |

### 文件回滚与会话恢复

文件工具的检查点仅在当前会话中有效，默认保留最近 20 轮有文件变更的记录。覆盖大于 2 MiB 的文件时会先在本机临时目录备份。删除操作会先移入临时回收区。无法完成所需备份时，工具会中止操作。取消任务时，已提交的文件变更仍可用 `/undo` 回滚。

普通回滚会核对文件内容和目录清单。即使工具随后写入同目录的其他文件，`/undo` 仍会检查你手动保存的改动。检测到冲突时会保留检查点。请先另存要保留的内容，再决定是否使用 `--force`。通过 `run_command` 产生的改动不在文件检查点内。

同一轮中移动目录、修改子文件、再删除整个目录时，`/undo` 会把子文件恢复到原目录。如果文件被占用导致部分恢复失败，解除占用后可再次执行 `/undo`。

`/resume` 会恢复对话和本会话的累计用量，重置本轮计数，并按当前单价重新估算费用。没有用量记录的旧会话从零开始统计。清空或恢复会话时会清理旧会话的后台命令与日志。存档不包含运行中的进程、文件检查点或临时备份。

## 协作与上下文

- Leader 通过结构化 `delegate_task` 分派子任务、通过 `review_task` 审查并驱动返工/升级、通过 `take_over` 按需解锁写与命令工具，并通过 `finish_task` 提交最终总结。
- 命令与文件安全精修：`command_guard.py` 对复合与嵌套命令做引号感知解析并收紧 `auto` 模式安全命令白名单，高危命令执行前创建零侵入 Git 安全快照；无 shell 元字符的纯只读查询命令默认免确认，免确认前会校验并绑定工作区/当前目录之外的可信可执行文件（Windows 仅限 `.exe`/`.com`）且不经 shell 直接执行，无法解析的命令自动降级为 `standard` 确认，常规命令选 `a` 仅在本会话放行该命令前缀；`edit_file`/覆盖写入启用 Read-before-Edit 硬护栏、分块流式指纹二次校验（`FileWriteGuard`）、按路径串行锁与取消落盘收敛，避免等待确认或并发写入覆盖新改动；`delete_file` 回收区移入失败时直接中止删除，且同轮大文件/目录移动后由工具重建源路径仍可无损 `/undo`（外部新建同名文件继续受保护）。
- 自动工作区工具链画像与统一提示词内核：轻量上下文零子进程识别 Git 分支、Python `.venv`/`pytest`/`unittest`、Node 包管理器与脚本、Go/Rust/Java/.NET 等工具链提示；全模式共用 `hydra_code/prompts.py` 工程纪律与工具/并发路由策略（静态前置保护前缀缓存），并在单模型与 Auto 简单路径提供可关闭的 `verify_after_edit` 单次验证闭环提醒。
- 轻量 AST 符号级 Repo Map：`/context` 与各模式轻量上下文会自动附带 Python AST / 多语言正则顶层符号索引，降低前期探索轮数。
- **上下文窗口** 按角色设置、模型设置、默认 256k（256000）的顺序确定。单模型、Auto、Leader、Worker、Parallel 和只读规划会在请求前估算消息、工具定义与回复所需的空间。窗口充足时，当前任务不会因为累计超过 6 条工具结果或 60,000 字符而提前截断。预算紧张时优先保留当前需求、最近的调用与结果，并尽量保留分页提示、回读路径和报错结尾。
- **长文件翻页**　`read_file` 每次最多返回约 7,800 个正文字符，实际行数可能小于 `limit`。请按结果末尾的 `下一页: offset=…` 继续。正常翻页不会触发连续 20 轮无进展的保护，原有轮数和 Worker 步数上限仍生效。重复读同一段时，调整 `limit` 或交换同批文件的顺序仍会触发循环检测。
- **后台任务**　等待构建或测试可用 `check_command(job_id="…", wait_seconds=5)`。有新输出或状态变化时，模型可以继续检查并汇报退出码。单独阻塞等待同一个运行中任务时，最近 80 轮内相同状态和游标累计 20 次会触发预警，再次命中时停止或请用户介入。非阻塞查询沿用普通重复调用阈值。Web 实时日志会显示读取和搜索的分页参数，以及查询的后台任务标识。
- **自动压缩** 在交互式单模型会话接近历史预算的 80% 且消息足够时触发。设置 `auto_compact: false` 可关闭，非交互单次模式不会额外调用模型压缩历史。
- 超长工具输出落盘与分页回读：超过 8000 字符的工具输出自动落盘至会话临时目录（仅向 `read_file` 开放只读白名单，写/改/删仍严守工作区边界），消息内展示头尾预览与 `read_file` 分页路径，会话重置或退出时自动销毁清理。
- 搜索、编码、批量编辑与后台长任务：`search_code` 优先解析工作区/当前目录之外的可信 `rg`（30 秒超时；无 `rg` 或中文零命中时回退 Python 扫描，正则回退限制模式长度、单行长度与文件数并在隔离的 `-I -B` 子进程中限时 10 秒执行，支持 `offset`/`max_matches` 分页）；统一编码识别（`codebase/encoding.py`）支持 BOM（含 UTF-16/UTF-32 字节序保留） / UTF-8 / GB18030 / 系统编码并按原编码写回，`edit_file` 保留原有 `CRLF`/`CR`/`LF` 行尾且支持 `edits` 数组同文件原子批量编辑；`run_command` 支持 `background=true` 配合 `check_command`/`stop_command` 执行长耗时测试或构建（退出自动清理残留进程）；`todo_write` 仅对单模型/Auto 简单路径开放（与 Leader/Parallel 协作看板隔离），并在回合结束或取消时自动收口未完成项。
- API 重试与超时控制：支持可配置 `request_timeout`（连接/读超时分离）以及带 jitter、优先遵循 `Retry-After` 并受退避总时长上限（30s，仅累计等待退避时间、不计入慢请求耗时）约束的指数退避重试；支持流式中途异常的安全重试（尚未向用户输出可见内容或回调标记重试安全时）以及对 400 思考/温度参数与消息结构（`reasoning_content` / `assistant(tool_calls)` 空 `content`）的一次性自愈降级，日志自动脱敏凭据。
- 模型单价与费用核算：在 `models`（或内联角色）中按需配置 `input_price_per_1m`、`output_price_per_1m`、`cached_price_per_1m`、`currency` 后，`/stats` 与 `--output-format json` 会自动核算估算费用。
- 并行模式按模块与 `target_files` 分批执行，自动拆开目标文件重叠的并发模块并按模块唯一 ID 原子加锁，并同样遵守 `--max-turns` / `max_turns` 上限；内置结构化协作工具 `share_discovery`（增量同步发现至下游、修复与整合阶段）与 `request_help`（预读文件 + 只读工具协助），并接入 `LoopDetector` 与并发写范围保护。
- 非交互错误传播与退出码一致性：纯文本与 `--output-format json` 在单模型、Auto、Leader、Parallel 四种模式下共用同一失败判定；无可用模型、API 异常、环路停滞、达到轮数/步数上限、零动作空响应，或 Parallel 存在失败且未修复/未在整合阶段写盘补救的模块时，均返回退出码 `1` 并在 JSON 中标记 `"ok": false` 与保留原始 `error`。这里的 `ok: true` 表示本轮模型/协作流程成功收敛完成（允许执行期间个别工具失败后由模型自行纠错），工具执行后的静默完成以及失败模块经修复或整合补救后成功收尾均返回退出码 `0` / `"ok": true`。
- 每轮对话完成后自动以原子方式（临时文件 + `fsync` + 替换）保存到 `~/.hydra-code-sessions/`（保留最近 30 条及更早的已置顶会话，写入前拒绝符号链接/重解析点并在 Windows 经 `advapi32` 设置与校验仅当前用户/系统可访问的私有 ACL、在 POSIX 使用 `0o700`/`0o600` 与 `O_EXCL`；保存失败会给出提醒；工具消息附带结构化执行成败状态仅用于本地回放，不发往模型接口），默认严格按当前工作目录隔离；使用 `/sessions [--all]`（会校验编码与结构并提示损坏文件）与 `/resume [编号或ID] [--all]` 恢复（跨目录恢复会创建当前目录副本，原会话保持不变）；`/clear` 清空当前对话历史。
- 工作区上下文扫描在 Git 仓库中优先调用可信 `git ls-files -z` 以兼顾速度与原生忽略语义，非 Git 环境回退到支持嵌套 `.gitignore`、`.git/info/exclude` 与上限早停的本地扫描；遍历、搜索、目录复制、删除、移动与 `@目录` 展开/补全均拦截指向工作区外的符号链接与 Windows Junction/重解析点。
- `fetch_url` 禁用环境代理与自动解压（应用层限制解压后 2 MiB），并将连接固定到已校验的公网 IP 以防范 DNS 重绑定；文件工具会校验工作目录边界（含遍历/复制越界符号链接与重解析点拦截），`copy_file` 采用临时文件原子替换并在替换前复核目标边界，`/undo` 即使在 `--force` 下也会校验父目录仍位于工作区内并在普通回滚中检查未变更父目录的身份变化；`edit_file` 严格校验参数（仅显式 `new_content=""` 表示删除、`replace_all` 仅接受布尔值），且 `write_file`/`edit_file` 采用原子替换避免写失败截断原文件。
- JSON CLI 模式（`--output-format json`）保证无前置装饰输出，统一以 UTF-8 单行 JSON 输出（兼容 Windows GBK 控制台与 emoji）；参数解析错误（如 `--max-turns bad`）返回退出码 `2` 与 JSON，无模型、配置损坏或初始化异常均返回单条纯净 JSON 与非零退出码，载荷同步提供 `files_created`、`files_modified` 与 `files_deleted`。

## 配置示例

### 使用不同的 API 提供商

```yaml
roles:
  fast:
    api_key_ref: "env:STEPFUN_API_KEY"
    base_url: "https://api.stepfun.com/v1"
    model_name: "step-3.5-flash"

  pro:
    api_key_ref: "env:DASHSCOPE_API_KEY"
    base_url: "https://dashscope.aliyuncs.com/compatible-mode/v1"
    model_name: "qwen-plus"

  sonnet:
    api_key_ref: "env:DEEPSEEK_API_KEY"
    base_url: "https://api.deepseek.com/v1"
    model_name: "deepseek-chat"

  opus:
    api_key_ref: "env:ZHIPU_API_KEY"
    base_url: "https://open.bigmodel.cn/api/paas/v4"
    model_name: "glm-4-plus"
```

### 所有角色使用同一个模型

```yaml
single_model_mode: true
default_work_mode: fast
models:
  example:
    api_key_ref: "dpapi:example"
    base_url: "https://api.example.com/v1"
    model_name: "example"
roles:
  fast: example
  pro: example
  sonnet: example
  opus: example
```
