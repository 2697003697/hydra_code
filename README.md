# Hydra Code

Hydra Code 是一个在本地终端运行的 AI 编程助手。它通过 OpenAI 兼容接口调用模型，支持按角色选择模型、自动路由、Leader 分工和分批并行执行。

- **模型与角色解耦**：在 YAML 中维护模型库，多个角色可以引用同一个模型。
- **工作区工具**：读写文件、搜索代码、执行命令和读取网页内容。
- **会话内记忆**：记录近期对话、关键决策和文件变更，支持查看和清空。

> 本地运行指交互界面和工具在本机运行，不代表离线推理。请求和相关代码上下文会发送到你配置的模型服务。请使用可信服务，并在独立的工作目录中运行。

## 角色说明

| 角色 | 名称 | 职责 |
|------|------|------------------|
| chat | Chat | 兼容已有配置，未单独配置时继承 Fast，可作为协作角色 |
| fast | Fast | 快速响应，任务分类与分发 |
| pro | Pro | 项目规划与核心代码编写 |
| sonnet | Sonnet | 深度推理与问题解决 |
| opus | Opus | 复杂架构设计与统筹 |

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

在终端运行 `hydra --init` 创建示例配置文件 `~/.hydra-code`。请将示例密钥和模型信息替换为真实配置，不要把密钥提交到仓库。

你可以配置**模型库 (models)**，然后在**角色 (roles)** 中引用它们：

```yaml
single_model_mode: true
default_work_mode: fast
max_tokens: 4096
temperature: 0.7
auto_approve: false
verbose: false

# 1. 定义模型库（存储所有可用的 API 配置）
models:
  deepseek-official:
    provider: deepseek
    api_key: "sk-..."
    base_url: "https://api.deepseek.com"
    model_name: "deepseek-chat"
    description: "DeepSeek 官方接口"

  gpt-4-azure:
    provider: azure
    api_key: "..."
    base_url: "https://my-azure.openai.azure.com"
    model_name: "gpt-4"
    description: "Azure 美东区域"

# 2. 分配角色（引用上面的模型名称，或直接配置）
roles:
  chat: deepseek-official # 默认交互角色
  fast: deepseek-official  # 引用模型库
  pro: gpt-4-azure         # 引用模型库
  sonnet: deepseek-official
  opus:
    # 也可以直接在这里配置（旧方式）
    provider: openai
    api_key: "sk-..."
    base_url: "https://api.openai.com/v1"
    model_name: "gpt-4"
```

`single_model_mode: true` 时按 `default_work_mode` 选择单模型角色；设为 `false` 时启动自动路由。更改配置后可先运行 `hydra --roles` 核对角色映射。

## 使用方法

```bash
# 查看本地配置
hydra --config

# 进入交互式会话（也可用 python -m hydra_code）
hydra

# 指定工作目录，执行单条请求
hydra -d ./demo "解释这个项目的目录结构"
```

进入交互会话后，输入 `/fast`、`/pro`、`/sonnet` 或 `/opus` 切换到指定角色的单模型模式。使用 `/help` 查看命令。

### 工具确认

默认 `auto_approve: false`。单模型、Auto、Leader、Worker 和并行模式在调用工具前都会询问，包括只读工具。确认框显示请求角色、工作目录、工具和操作目标，终端命令会完整显示。

- **`[Y/n]`：直接回车或输入 `y` 执行本次操作，输入 `n` 拒绝。** 输入流结束不会自动确认。同一轮内，已拒绝的相同工具和参数不会重复询问；下一条用户请求可以重新确认。
- 并行任务依次询问，已批准的工具仍可并行执行。Leader 内部的任务分派和审核无需确认，但不能替 Worker 批准工具调用。
- `hydra -y` 或模式命令加 `-y`（如 `/leader sonnet -y`）会为当前会话开启自动确认。`/yes` 可随时切换，`/config` 查看当前状态。切换模式、清空历史、使用 `/model use` 更换模型均保留当前状态，不会把临时授权写回配置文件。
- `hydra --config` 查看配置文件中的默认值；只有将 `auto_approve` 设为 `true` 才会默认跳过确认。

`run_command` 不读取终端输入，也不会在命令失败后自行安装依赖或重跑。工具确认不是沙箱，也不控制工作区扫描或发送给模型的上下文。请在可信的工作目录中使用，并检查命令的完整内容。

## 协作模式

### Leader 模式
由一个 Leader 模型统筹全局，分发任务给其他 Worker 模型。适合复杂任务。实时显示 Round 进度、Worker 状态和活动日志。
```bash
/leader          # 默认使用 Opus 作为 Leader
/leader sonnet   # 指定 Sonnet 作为 Leader
```

### 并行模式
多个模型并行工作，适合无明显依赖的任务。
```bash
/parallel
```

### 自动模式
根据任务特征智能选择执行策略，支持多维度分析：

```bash
/auto
```

#### 路由分析维度
Auto 模式会分析以下三个维度：

| 维度 | 取值 | 说明 |
|------|------|------|
| **复杂度** | `simple` / `moderate` / `complex` | 决定使用单模型还是 Leader 协作 |
| **领域** | `coding` / `content` / `general` | 影响 Leader 的策略偏好 |
| **意图** | `new` / `modify` / `qa` | 影响代码修改方式 |

#### 执行策略

| 复杂度 | 执行方式 | 模型选择 |
|--------|----------|----------|
| `simple` | 单模型快速响应 | Fast → Sonnet → Opus |
| `moderate` / `complex` | Leader 协作模式 | Opus → Sonnet → Pro |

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
|---------|-------------|
| `/help` | 显示帮助信息 |
| `/roles` | 显示角色配置 |
| `/config` | 显示当前配置 |
| `/model list` | 列出模型库 |
| `/model use <role> <model_name>` | 切换角色绑定的模型并保存配置；就地重建客户端，保留当前模式和历史 |
| `/clear` | 清除对话历史 |
| `/context` | 显示代码库上下文 |
| `/status` | 显示协作状态 |
| `/memory` | 查看本次会话的记忆统计 |
| `/stats` | 查看已记录的 API 调用统计 |
| `/lang` | 切换中英文 |
| `/yes` | 切换当前会话所有模式的工具自动确认 |
| `/exit` | 退出 CLI |

## 协作与上下文

- Leader 通过 `delegate_task` 分派子任务，通过 `review_task` 记录审核结果。
- 并行模式按模块分批执行，支持 `[REQUEST_HELP: role]` 请求协助和 `[DISCOVERY: type]` 共享发现。模块锁按模块名协调，不保证同一文件不会被多个模块改写。
- CLI 只保留本次会话的记忆。`/memory` 查看统计，`/clear` 清空会话历史；退出后不恢复上一次对话。
- `fetch_url` 用于主动读取网页内容。文件工具会校验工作目录边界，不能用它来限制 `run_command` 的操作范围。

## 配置示例

### 使用不同的 API 提供商

```yaml
roles:
  chat:
    api_key: "deepseek-key"
    base_url: "https://api.deepseek.com/v1"
    model_name: "deepseek-chat"

  fast:
    api_key: "stepfun-key"
    base_url: "https://api.stepfun.com/v1"
    model_name: "step-3.5-flash"

  pro:
    api_key: "qwen-key"
    base_url: "https://dashscope.aliyuncs.com/compatible-mode/v1"
    model_name: "qwen-plus"

  sonnet:
    api_key: "deepseek-key"
    base_url: "https://api.deepseek.com/v1"
    model_name: "deepseek-chat"

  opus:
    api_key: "glm-key"
    base_url: "https://open.bigmodel.cn/api/paas/v4"
    model_name: "glm-4-flash"
```

### 所有角色使用同一个模型

```yaml
single_model_mode: true
default_work_mode: fast
models:
  example:
    api_key: "your-key"
    base_url: "https://api.example.com/v1"
    model_name: "example"
roles:
  fast: example
  pro: example
  sonnet: example
  opus: example
```
