# Changelog

所有重要变更将在此文件中记录。

## [2.4.5] - 2026-12-30

### 循环检测和后台任务

- 按文件版本及实际返回的行区间判断重复读取。识别 16 步等多步循环、混合文件批量重读和写入后反复回到旧内容的情况。连续向后翻页和穿插其他工具不再累计为同文件停滞。
- 非相邻重复计数和预警限制在最近 80 轮。创建已有目录、写入相同内容和其他 Worker 的写入不会重置当前 Worker 的读历史。
- `check_command` 根据任务状态、输出游标及退出码判断进展。对仍在运行的任务，显式阻塞等待有独立的静默轮询上限。

### 分页、上下文与日志

- 单模型、Leader 和 Parallel 按角色窗口核算请求预算，取消当前执行路径中的固定条数和字符数预截断。超窗错误进入原有错误处理流程。
- `read_file` 按真实分页边界计算上一页。工具结果缩短时保留头尾及可容纳的回读指引，Parallel 单独传递共享发现。
- Web 日志展示 `read_file`、`search_code` 的分页参数及 `check_command` 的任务标识与查询选项，保留原有 `tool_start.target` 行为。

### 回归验证

- 原先 134 轮仍未触发干预的两组离线回放中，重复批量读取在第 4 轮、读两页后重复创建已有目录在第 7 轮触发干预。正常读取 21 页可以继续总结。固定 16 步循环仍在第 19 轮预警、第 20 轮升级处理。
- 错误传播测试仅恢复自身修改的 `HYDRA_HOME`，避免在 Windows 上丢失其他环境变量的空值。分词器失败用例显式模拟本地缓存存在，消除对测试机缓存的依赖。
- Windows 下 Python 全量 **393/393** 项、Node.js 前端 **17/17** 项通过。可在项目根目录运行 `.\.venv\Scripts\python.exe -B -X utf8 -m unittest discover -s tests -q -b` 和 `node --test tests/test_web_frontend_behavior.mjs` 复查。

## [2.4.4] - 2026-12-30

### Leader 委派韧性、模型协议自愈与 256k 默认窗口

- 默认上下文窗口统一为 256k（`DEFAULT_CONTEXT_WINDOW = 256_000`）：`infer_context_window()` 对任意未显式配置 `context_window` 的模型默认返回 `256_000`，优先级保持“角色覆盖 > 模型配置 > 默认 256k”；同步更新各编排器回退值及 Web 模型表单占位提示（`hydra_code/config.py`、`hydra_code/orchestration/{coordinator,leader,parallel,utils}.py`、`hydra_code/web/static/index.html`）。
- OpenAI 兼容客户端增强与 400 自愈（`hydra_code/clients/openai_compatible.py`、`hydra_code/reasoning.py`、`hydra_code/tools/command_tools.py`、`hydra_code/web/static/app.js`）：兼容 `delta.reasoning` 与 `delta is None` 分片；扩充 400 思考/温度参数剥离，并新增一次性消息结构自愈（按服务端报错补齐或剥离 `reasoning_content`，或为 `assistant(tool_calls)` 补齐 `content: ""`）；重试超时上限改为累计退避等待时长，补齐 `httpx.ReadError`/`WriteError`/`PoolTimeout`/`ProtocolError`/HTTP `408` 重试并支持流式中途安全重试；`infer_reasoning_preset` 增加 `gpt-6` 前缀识别；补全 `check_command` Schema 的 `"required": []`；日志输出增加密钥脱敏。
- Leader/Worker 失败可见性与当前轮思考链保护（`hydra_code/orchestration/{leader,utils,parallel,coordinator}.py`）：窗口裁剪与消息准备保护 `last_user_idx` 之后的当前轮 `reasoning_content`（仅在紧急溢出且截断工具结果仍超限时释放）；Worker 流式回调标记 `_retry_safe`；Worker/委派/审查异常在监控看板与日志中保留 `调用异常: <brief>` / `委派异常: <brief>` / `执行异常: <brief>` 与完整错误详情，不再被空 `detail` 覆盖。

### Web 实时日志专属看板与历史会话管理

- 新增右侧可折叠/可拖拽调宽的实时日志专属看板（`Alt+L` 或顶栏「实时日志」按钮，宽屏默认展开、窄屏抽屉化），支持级别/分类/关键词筛选与计数、自动滚底/回到底部、复制与清空、未读错误角标、错误详情展开及 Leader 失败任务红标与直达日志按钮（`hydra_code/ui.py`、`hydra_code/web/{ui_adapter,server}.py`、`hydra_code/web/static/{index.html,styles.css,render.js,app.js}`）。
- 服务端 `WorkbenchState` 新增 500 条日志环形缓冲、`GET /api/logs`、`DELETE /api/logs` 与 WebSocket `log_entry`/`logs_cleared` 事件，并在 `_sender` 队列中合并连续 `monitor_update` 避免广播积压。
- 历史会话新增置顶与安全删除：`hydra_code/session_store.py` 通过独立 `.pin` 标记文件支持置顶且在超出 30 条自动清理时保留已置顶会话，写操作严格校验完整会话 ID 与重解析点边界；Web 侧栏支持图钉置顶、进行中会话固定排最前及核对摘要与工作目录后删除（`hydra_code/session_store.py`、`hydra_code/web/server.py`、`hydra_code/web/static/*`）。

### 测试隔离与回归验证

- 为 `tests/test_error_propagation.py` 与 `tests/test_security_and_reliability.py` 补齐 `HYDRA_HOME` 临时隔离，避免测试运行影响宿主机历史会话存档。
- Windows 上通过 Python **370/370** 项测试及 Node.js **17/17** 项前端测试。可在项目根目录运行 `.\.venv\Scripts\python.exe -m unittest discover -s tests -q` 和 `node --test tests/test_web_frontend_behavior.mjs` 复查。

## [2.4.3] - 2026-12-30

### 执行、搜索与 Web 认证加固

- 文件夹选择器（`_run_dir_dialog_sync`）改在隔离的 Python `-I -B` 子进程中启动，使用可信 `cwd` 并剔除 `PYTHON*` 环境变量；macOS/Linux 回退命令同样经可信路径解析（`hydra_code/web/server.py`、`hydra_code/security.py`）。
- 只读 `run_command` 免确认命令校验并绑定工作区/当前目录之外的可信可执行文件（Windows 仅限 `.exe`/`.com`），由 `create_subprocess_exec` 无 shell 直接执行；无法解析时降级为 `standard` 确认。内部 `git` 调用同步解析可信 `git`（`command_guard.py`、`command_tools.py`、`tools/base.py`、`codebase/ignore.py`）。
- Web 工作台移除跨端口共享的 `hydra_web_session` Cookie，改用按端口来源隔离的 `Authorization: Bearer` 令牌（`/#token=...` → `POST /api/auth/bootstrap`，前端存入 `sessionStorage` 并设置 `credentials: "omit"`）、30 秒一次性 WebSocket 票据（`POST /api/auth/ws-ticket`）、12 小时空闲 / 24 小时最长有效期，以及可关闭活动连接的 `POST /api/auth/logout` 吊销接口（`hydra_code/web/server.py`、`hydra_code/web/static/app.js`）。
- `search_code` 解析工作区/当前目录之外的可信 `rg` 并设置 30 秒超时；普通字面量与无效正则走线性匹配快路径，Python 正则回退限制模式长度、单行长度与文件数量，并在隔离的 `-I -B` 子进程中限时 10 秒硬终止执行（`hydra_code/tools/codebase_tools.py`）。
- 模型 `base_url` 校验默认仅允许 `https://` 与回环地址 `http://`；非回环明文 `http://` 端点须在配置文件或 Web 工作台模型表单中显式启用 `allow_insecure_http: true`（`config.py`、`clients/openai_compatible.py`、`orchestration/coordinator.py`、`web/server.py`、`web/static/index.html`、`web/static/app.js`）。
- 修复 Windows 后台任务清理时的子进程句柄竞争：`BackgroundJobManager` 与 `RunCommandTool` 在创建子进程前初始化 Job Object，停止后台任务时先等待输出管道自然 EOF 再返回（`hydra_code/tools/command_tools.py`）。

### 工作区重解析点边界、回滚与会话存储

- 新增共享安全模块 `hydra_code/security.py`，在 `file_tools.py`、`codebase_tools.py`、`codebase/context.py`、`codebase/mentions.py` 与 `input_handler.py` 中统一拦截符号链接与 Windows Junction/重解析点。
- `copy_file` 在复制前解析并校验目标边界，采用同目录临时文件与 `os.replace` 原子写入，并在替换前复核目标路径未越界。
- `CheckpointManager` 目标路径提取改为失败关闭（`strict=True`），记录 `workspace_root` 与 `parent_identities`；每次 `/undo`（包括 `--force`）均校验祖先目录仍位于工作区内，普通 `/undo` 额外检测未变更父目录的身份变化，读写采用 nofollow 与原子写入并避免对重解析点执行 `shutil.rmtree`。
- `session_store.save_session()` 拒绝符号链接与重解析点目标，在写入会话明文前强制设置并校验 Windows 私有 ACL（`advapi32` / SDDL 回读）及 POSIX `0o700`/`0o600`（`O_EXCL`），权限校验失败时中止写入。

### 回归验证

Windows 上通过 Python **361/361** 项测试（含 `tests/test_security_review_fixes.py` 新增的 17 项安全回归测试）及 Node.js **15/15** 项前端测试。可在项目根目录运行 `.\.venv\Scripts\python.exe -m unittest discover -s tests` 和 `node --test tests/test_web_frontend_behavior.mjs` 复查。

## [2.4.2] - 2026-12-28

### 工作台修复

- 修复 Web 工作台设置弹窗中模型列表的渲染异常：已保存但尚未执行连通性测试的模型不再因读取未定义的 `testRes.ok` 而报错中断渲染。
- 将模型连通性状态渲染提取为 `renderModelTestResult()`（`hydra_code/web/static/render.js`），统一处理未测试、测试中、成功与失败状态，并对耗时、回复预览和错误信息做 HTML 转义；同时将 `appState.modelTests` 改为无原型对象（`Object.create(null)`），避免模型名与 `Object.prototype` 属性冲突。
- 在 `tests/test_web_frontend_behavior.mjs` 中补充 `renderModelTestResult()` 的行为回归测试，替换原先对旧实现行内表达式的正则断言。

### 回归验证

Windows 上通过 Python **344/344** 项测试及 Node.js **14/14** 项前端测试。可在项目根目录运行 `python -m unittest discover -s tests -q -b` 和 `node tests/test_web_frontend_behavior.mjs` 复查。

## [2.4.1] - 2026-12-28

### 文件回滚与工作区操作

- 修复工具写入同级文件后，普通 `/undo` 可能覆盖人工修改的问题。检测到冲突时保留检查点。
- 修复大目录在同一轮内移动、编辑、删除后，子文件恢复到错误目录的问题。覆盖嵌套大文件移出、同名目录重建和部分失败后重试。
- 修正 `git clean` 影响预览。静默选项不会再隐藏待清理文件。命令确认、自动放行范围和会话授权匹配也已调整。
- 统一搜索、`@` 补全与工作区扫描对 `.gitignore` 目录重新纳入规则的处理。修复移动和删除符号链接时对目标的误操作，并检查目录复制中的循环引用。

### 模型配置与协作

- CLI 和 Web 在写盘前先构建候选模型客户端。配置无效、初始化失败或保存失败时保留原客户端与配置。保持原角色绑定时，角色单独设置的窗口、回复上限、超时和 API 版本不再丢失。
- 修复工作台无法清空未设置的 `env:` 引用、切换凭据后遗留旧引用等问题。拒绝溢出的思考参数，读取含非法数值的旧配置时给出错误提示。
- 单模型、Auto、Leader、Worker、Parallel 和只读规划按实际模型窗口估算请求大小，计入工具定义和回复空间。缩短过长工具结果时保留当前需求及调用配对。
- 修复并行整合误报成功的问题。若补救文件已删除或移出，空目录无法使失败模块通过验收。
- 修复工具调用分片在索引延迟、复用或交错到达时被错误拆分的问题。取消请求时关闭响应流。

### 会话与工作台

- 各会话独立记录调用次数、Token 用量和单价。保存、恢复、清空或切换工作区时，其他会话的统计保持不变。
- 清空或恢复会话时立即移除旧后台任务记录，异步停止旧进程。修复 GBK 日志跨分块丢字和 raw deflate 响应因分块位置不同而解压失败的问题。
- 修复规划模式下普通消息的路由、任务运行期间的设置冲突、跨标签页状态同步、Markdown 展示与取消后的界面更新。

### 回归验证

Windows 上通过 Python **344/344** 项测试及 Node.js **13/13** 项前端测试。测试使用模拟模型响应和临时工作目录。可在项目根目录运行 `python -m unittest discover -s tests -q -b` 和 `node tests/test_web_frontend_behavior.mjs` 复查。

## [2.4.0] - 2026-12-28

### 命令安全护栏、事务化文件回滚与配置原子性加固

- **命令行安全护栏（P0 + P1，`hydra_code/tools/command_guard.py` 等）**：
  - 新增引号感知复合命令拆分（`&&` / `||` / `;` / `|` / `&`）与嵌套 Shell 解包（`cmd /c`、`powershell -Command`、`bash/sh -c`、`xargs`、`ForEach-Object`），将全部删除/清空/镜像同步（`rm`/`del`/`rmdir`/`Remove-Item`/`Clear-Content`/`robocopy /mir`/`git clean` 等）、破坏性 Git 操作、不透明编码/内联执行（`-EncodedCommand`/`iex`）、内联脚本删除（`python -c`/`node -e`）以及工作区外写重定向统一归类为 `high` 风险强制红色确认。
  - `auto` 自动模式收紧命令放行范围为开发/测试/构建白名单（`pytest`、`unittest`、`npm test`、`cargo test`、`go test`、`tsc`、`node --check` 等），未知命令与后台命令仍须确认；同时在 `prompts.py` 与 `command_tools.py` 强化优先使用专用文件工具、禁用编码脚本与多步 PowerShell `$ErrorActionPreference = 'Stop'` 约束。
  - `ui.py` 为 `run_command` 与 `delete_file` 确认面板增加 dry-run 影响面预览（如 `git clean -ndx`、待删文件数与清单预览）；`ToolRegistry.execute()` 在已批准的高危命令执行前自动创建零侵入 Git 安全快照（`git stash create` 或记录当前 `HEAD`）并附带恢复指令。
  - `DeleteFileTool` 默认将待删文件/目录移入会话隔离回收区，回收区移动失败时中止删除而非直接 `unlink`/`rmtree`，防止唯一副本丢失。
- **事务化文件提交、大文件/目录无损回滚与编码/行尾保护**：
  - `ToolRegistry` 新增 `FileWriteGuard`、`FileWriteTool`、按路径 `asyncio.Lock` 串行提交与 `asyncio.shield` 取消收敛机制：审批后提交前再次校验目标版本（拦截等待确认期间的外部修改与同版本并发双写），取消正在落盘的文件写入时会等待完成并登记检查点；`_compute_file_fingerprint` 改为 256 KB 分块流式哈希，移除 2 MB 上限使大文本文件可正常先读后改。
  - `CheckpointManager` 取消冲突核对的 50 文件/2 MB 盲区（全量目录清单比对，不可读/特殊文件拒绝无确认回滚），新增 `_merge_disk_state()` 精确合并同轮父目录与子文件状态、新增 `disk_backups`（>2 MiB 覆盖前磁盘备份）、`moved_backups` 与 `recreated_move_sources`（支持链式移动、移动后删除/覆盖以及同轮移动后重建源路径的无损换位回滚，并保留外部新建同名文件的安全保护）。
  - 新增共享编码识别模块 `hydra_code/codebase/encoding.py`（`bom_encoding`/`detect_text_encoding`/`decode_preview`），修复 UTF-16/UTF-32 BOM 文本被误判二进制，并在 `edit_file` 中保留原文件字节序、BOM 与原有行尾（`CRLF`/`CR`/`LF`）。
- **Web 配置原子事务、规划生命周期、上下文预算与会话统计隔离**：
  - `WorkbenchState`（`hydra_code/web/server.py`）改为基于独立配置副本的事务提交 `commit_config()` 与独立凭据暂存 `stage_model_secret()`：模型/角色/全局设置校验或写盘失败时彻底回滚工作台、会话与协调器配置且不污染旧凭据；`PUT /api/settings` 更新 `auto_approve` 同步维护 `last_non_plan_permission_mode` 并广播状态。
  - 修复 `generate_plan()` 失败/空回复/停滞/超限时误弹审批卡与丢失原权限模式（`auto`/`turbo`）的问题，同步修复 `process_message()` 被取消时跳过 `finalize_todo()` 的遗留；单模型上下文预算 `_get_compact_messages()` 计入当前轮、瞬时提示、工具定义与 `reasoning_content`，请求前动态封顶输出 `max_tokens` 并在预算为 `0` 时避免误报超长/误触发自动压缩；`stats.py` 与 `chat.py` 支持会话级累计用量持久化与恢复隔离。
- **测试补齐**：新增 `tests/test_command_safety_guard.py`、`tests/test_workflow_regressions.py`、`tests/test_checkpoint_sequences.py`、`tests/test_chat_lifecycle.py`、`tests/test_web_config_transactions.py` 并更新 `tests/test_web_server.py`；全量测试 Python **279/279** + Node **8/8** 通过。

## [2.3.2] - 2026-12-27

### `@文件` 补全、Markdown 解析与 `hydra web` 状态一致性修复

- **`@文件` 补全与附件预览解析修复**：
  - Web（`hydra_code/web/static/projection.js`）、CLI（`hydra_code/input_handler.py`）与后端展开（`hydra_code/codebase/mentions.py`）统一前置中英文标点分隔符（补齐中文 `！？`），支持 `请检查，@src`、`真的吗？@app`、`完成！@a.py` 等场景，同时继续忽略邮箱、无分隔符汉字和标点中断后的文本。
  - `projection.js` 重写附件块解析：收紧 `ATTACHED_BLOCK_RE`，新增 `parseAttachedItems()` 按结构化闭合边界定位，避免文件内容含字面 `</file>` / `</directory>` / `</attached_context>` 截断历史预览。
  - `app.js` 在 `promptInput` 失焦、点击 `.composer-card-wrap` 外部、打开弹窗及切换会话/工作目录时统一关闭 `@` 补全弹窗。
- **Markdown 行内转义、链接保护与表格解析加固（`hydra_code/web/static/render.js`）**：
  - 新增 `extractCodeSpans()` 遵循 CommonMark 行内代码转义语义（代码内部反斜杠保持字面量）；行内反斜杠转义仅作用于语法字符 `\`、`` ` ``、`*`、`~`、`[`、`]`、`(`、`)`（保留 Windows 路径），粗体/删除线/斜体补齐非空白边界防止 `\*a* *b*` 跨空格误配对。
  - `safeHref()` 不再对已转义 URL 二次调用 `escapeHtml()`，消除查询参数 `&` → `&amp;amp;`；新增 `replaceLinks()` 支持 URL 成对括号并将链接开标签占位保护，防止 `*`/`**`/`~~` 改写 `href` 同时保留链接文案内的行内格式。
  - `splitTableCells()` 改用 `codeTickLen` 与 `isEscapedAt()` 对齐 `formatInline()`，修复代码跨度末尾反斜杠吞列（`` | `a\` | c | ``）与偶数反斜杠 `\\|` 误合并。
- **`hydra web` 状态一致性与交互细节修复（`server.py` + `app.js` + `styles.css`）**：
  - `WorkbenchState` 新增 `get_session_key()` 并随会话快照与 `turn_complete` 下发，`mode_switch` 附带 `reason: "mode_switch"`，`/api/compact` 成功后广播 `state_update`。
  - 修复回合结束后切换底栏胶囊清空实时时间线、跨标签切会话/目录残留旧看板与侧栏未刷新、「压缩对话」不重绘时间线及缺少并发锁/运行态禁用、`stats_update` 反复覆写打开中的底栏弹窗、按角色自定义思考输入框缺少 Enter 提交以及 `browseWorkspaceDirectory()` 漏置 `turnCancelled`。
  - 设置页模型管理修复测通加载态标红（新增双主题 WCAG AA 中性样式 `.model-test-result.loading`）、编辑含非预设自定义默认思考强度模型时丢值/跨模型残留（显式传递 `preferredEffort` 并避免事件监听误传 `Event`）以及删除正在编辑的模型后表单未重置。
- **测试补齐**：扩展 `tests/test_web_frontend_behavior.mjs`、`tests/test_web_server.py` 与 `tests/test_tier1_tier2_enhancements.py`，覆盖中文标点补全、字面闭合标签、链接/转义/表格边界、加载态对比度、`session_key`/`mode_switch`/压缩广播与 CLI `HydraCompleter`；全量测试 Python **228/228** + Node **8/8** 通过。

## [2.3.1] - 2026-12-27

### 任务清单隔离、全链路运行态收口与 `hydra web` 深度加固

- **任务清单隔离与全链路运行态收口**：
  - `hydra_code/prompts.py` 将 `todo_write` 拆分为独立的 `TODO_CHECKLIST_POLICY`，仅注入单模型/Auto 简单路径主提示词；同时在 `leader.py` 与 `parallel.py` 所有工具列表中排除 `todo_write`，避免与协作看板重复冲突。
  - `ToolRegistry`（`hydra_code/tools/base.py`）新增回合级 `begin_turn()`（自动重置任务清单）与 `finalize_todo(succeeded=...)`，在 `ChatSession.process_message()` 与 `generate_plan()` 结束或取消时自动收口未完成项；`ToolRegistry.execute()` 在捕获 `asyncio.CancelledError` 时补发工具取消结果事件。
  - `ParallelCollaborator`（`hydra_code/orchestration/parallel.py`）改为实时推送任务清单更新，在默认架构/回退路径初始化清单、整合补救成功时同步完成状态、取消时将进行中项标记失败。
  - `hydra_code/ui.py` 与 `hydra_code/web/ui_adapter.py` 为 Leader/Parallel 监控看板新增 `finalize_abnormal()`，`live_monitor()` 在异常或取消时自动收口任务与阶段标题；`StreamRenderer` 修复纯思考流完成或中断时未折叠的问题；Web 前端同步收口跨卡片运行中工具胶囊、挂起交互卡（审批/提问/环路/规划）及空思考块。
- **`hydra web` 展示投影、交互与可访问性深度加固（含后端协同）**：
  - 新增零构建原生 ES 模块 `hydra_code/web/static/projection.js`，将历史会话渲染与存储结构解耦：拆离 `<attached_context>` 附件标签、折叠展示内部“已批准方案执行”提示；`session_store.py` 同步清理侧边栏预览摘要。`Message` 新增本地持久化但不进入 `to_dict()` 的结构化 `tool_success` 字段，彻底消除历史工具假绿勾与误判正文/日志为失败的问题。
  - `ui.py`、`web/ui_adapter.py` 与 `tools/base.py` 端到端透传工具 `call_id` 至 WebSocket `tool_start`/`tool_result` 事件，前端按 `call_id`（FIFO 兜底）精准匹配并永久保留工具目标路径，不再被完成态覆盖。
  - 协作看板与任务清单支持折叠（`#toggleTodoBtn`）、`monitor_end` 后自动收起为摘要条，并增加 `.board-area` 高度预算与矮视口/手机横屏防裁切兜底（`.main-pane` 纵向滚动 + 媒体查询收紧）。
  - 修复 `/plan` 重复渲染方案、取消规划后侧边栏残留不可点击幽灵草稿，并新增显式 `turnCancelled` 状态防止取消规划或停止生成后 `turn_complete` 再次补画完整方案。
  - 集中修复 `@文件` 补全 5 项交互缺陷：中文输入法 `isComposing` 吞键、防抖/请求期按 Escape 彻底取消防重开、`AbortController` + 请求序号防旧响应覆盖、光标移走自动关闭及方向键弹窗内滚动不跳页。
  - 修复 Diff/Undo 并发连点、为“强制回滚”增加应用内二次确认条、回滚后即时刷新 Diff 与按钮禁用态（切换会话/工作目录同步关闭或清空）；修复设置页“测试连通”全量重绘丢失未保存编辑，改为局部更新 `renderModelList()` 并加提交锁。
  - 补齐双主题 WCAG AA（≥4.5:1）对比度（分离 `--accent-text` 与 `--btn-accent-*`/`--btn-warn-hover-fg`，覆盖浅色/暗色/徽章/hover 共 15 组）；统一弹窗焦点管理（`openModal`/`closeModal`）、补齐 dialog/tab/toast ARIA 与交互卡 Enter 提交；补齐 `index.html` 输入卡闭合标签并支持跨断点自动收起侧栏抽屉。
  - 修复发送被拒/双标签卡死与草稿丢失；`server.py` 新增多标签 `broadcast_state()` 广播与全局 `state.active_task` 取消，前端区分 `ownsActiveTurn` 并在被动标签自动同步空闲态；延后 `turn_footer` 落位在最终答复之后并用 `needsFallbackFinalResponse` 精确兜底；权限/协作胶囊改为等待服务端确认；解耦 `bootstrap()` 初始化与 WebSocket 连接、去重首屏渲染、暴露 WS 处理异常日志，并将 `apiFetch` 超时覆盖完整响应体读取。
- **测试补齐**：新增 `tests/test_web_frontend_behavior.mjs`（Node 原生 `node --test`，覆盖展示投影、DOM 结构、15 组双主题 WCAG AA 对比度与关键交互守卫），并扩展 `tests/test_developer_harness.py`、`tests/test_ui_adapter.py`、`tests/test_basic_capabilities.py` 与 `tests/test_web_server.py`；全量测试 Python **228/228** + Node **7/7** 通过。

## [2.3.0] - 2026-12-26

### 面向开发场景的统一提示词内核与确定性 Harness 协同升级

- **统一提示词内核（`hydra_code/prompts.py`）**：收拢 `chat.py`、`coordinator.py`、`leader.py`、`parallel.py` 中分散且手写重复的 16 行工具清单，采用“静态规则前置 → 半静态环境居中 → 动态上下文后置”的缓存友好布局；系统性注入先读后改、事实优先、最小必要改动、根因修复、验证闭环以及专用工具优于 Shell、同轮并行只读探索（激活 `execute_batch()`）、批量 `edits` 与 `todo_write` 拆解策略；Leader 审查强化以 `[客观执行账单]` 为第一真相源，Worker/Parallel 保持同角色跨任务/跨模块 `SYSTEM` 前缀逐字节一致。
- **零子进程工作区工具链画像（`hydra_code/codebase/context.py`）**：新增 `detect_workspace_toolchain()`，仅读取根目录元数据（`.git/HEAD`、`.venv` 及 `site-packages`、`pyproject.toml`、`package.json` 及锁文件、`go.mod`、`Cargo.toml`、`pom.xml`/`build.gradle*`、`*.csproj`、`CMakeLists.txt`/`Makefile`），在轻量上下文中注入最多 8 行 `## 开发环境与工具链` 提示，减少开局猜错解释器或测试框架的轮数。
- **Read-before-Edit 硬护栏、`edit_file` 近似行号定位与 Schema 精修**：`ToolRegistry` 默认开启 `enforce_read_before_write`，对已存在且非空的文件要求本会话先 `read_file` 或经 `@文件` 预读注入，否则在弹出交互确认前拦截并引导先读后改（新建与空文件放行，非交互未授权拒绝仍最优先）；`edit_file` 匹配失败时基于锚点行与 `difflib.SequenceMatcher` 返回最接近的行号范围、预览片段与可直接执行的 `read_file(offset=..., limit=60)` 指引，成功输出附带变更行号区间；精修 `read_file`/`write_file`/`edit_file`/`search_files`/`search_code`/`run_command`/`todo_write` 描述。
- **改后验证单次闭环提醒（`verify_after_edit`）**：新增 `verify_after_edit` 全局配置（默认 `true`，同步至 CLI `/config` 与 Web「设置 → 全局参数」）；在单模型与 Auto 简单路径本轮修改源码文件且之后未成功执行 `run_command` 时，收尾前精确提醒最多 1 次（非源码文件不打扰，最后一轮不强制超限）。
- **文档与测试补齐**：`docs/ARCHITECTURE_DECISIONS.md` 追加第 29 节“面向开发场景的提示词与确定性 Harness 协同优化（含毕设消融实验设计）”；新增 `tests/test_developer_harness.py` 并适配 5 处既有测试断言，全量单元测试 **215/215 通过**。

## [2.2.0] - 2026-12-26

### 可自定义模型思考程度（CLI + Web 全链路同步）、消息名 `hydra` 与 Worker KV Cache 优化

- **统一思考强度与自定义字段映射引擎（`hydra_code/reasoning.py`、`config.py`、`openai_compatible.py`）**：内置 `default`（继承）/ `off` / `low` / `medium` / `high` / `xhigh` / `max` 档位（保留 `"auto"` 等厂商取值，不与继承哨兵冲突），支持模型级自定义档位名和会话级临时强度（字符串、数值、布尔、JSON 对象）；提供 `auto`、`reasoning_effort`、`enable_thinking`、`thinking_budget`、`thinking_object`、`none`、`custom` 7 种预设，支持点号嵌套字段路径与 `extra_body` 多键合并并禁止覆盖 `model`/`messages`/`tools`/`stream` 等核心协议字段；按 `会话角色 > 会话统一 > 角色默认 > 模型默认 > 全局默认` 解析生效强度，YAML 保存时无覆盖角色保持简写字符串，有角色覆盖则写字典。
- **内部调用隔离与两级 400 自动降级**：`OpenAICompatibleClient` 支持原地 `set_reasoning_effort()` 动态切换；升级 400/422 降级逻辑（自动剔除冲突的 `temperature`、`xhigh`/`max` 回退 `high`、剥离不支持的思考字段且拒绝 `off` 时不永久禁用后续高档位）；通过 `use_reasoning_effort_override("off")` 在 Auto 路由分类、`/compact` 对话压缩及 Web 连通性测试中强制关闭思考；`session_store.py` 与 `ChatSession` 同步支持会话级 `reasoning_effort` / `role_reasoning_efforts` 原子持久化与结构校验。
- **CLI 与 Web 工作台全链路同步**：
  - CLI 新增 `--think` / `--reasoning-effort` 启动参数（支持单值、`opus=max,fast=off` 批量语法与 JSON 值，非法参数在 JSON 模式返回退出码 `2`），新增 `/think`（别名 `/reasoning`）交互命令（查看状态与参数预览、统一设定、单角色覆盖、`role=level` 批量及 `reset`），扩展 `/model think` 与 `/model role-think` 维护模型/角色永久配置，并同步 Tab 补全与提示符标签。
  - Web 新增/编辑模型表单内嵌独立的「思考模式配置」区块（自动识别联动、预设下拉、自定义字段路径、「+ 添加自定义强度」行及实时 JSON 参数预览），设置弹窗「角色映射」与「全局参数」同步支持默认思考强度与不支持提示，输入栏底栏新增「思考程度」胶囊（一级快捷切换与自定义输入，二级「按角色分别设定 ▸」展开面板独立控制 4 个角色并支持一键重置）；Web 端 AI 消息名称（默认卡片、历史记录、流式与收尾兜底、`ask_user` 兜底）统一由 `"助手"` 改为 `"hydra"`。
- **Worker KV Cache 前缀优化（`leader.py` / `parallel.py`）**：`LeaderCollaborator._build_worker_messages()` 与 `ParallelCollaborator` 的模块执行/修复/求助调用统一将跨任务共享的静态角色定位、工作目录、请求目标、Shell 约束与代码库上下文前置至 `SYSTEM`，动态子任务描述、模块信息、`target_files`、验收标准与共享发现后置至 `USER`，提高同角色连续调用的前缀缓存命中率。
- **测试补齐**：新增 `tests/test_reasoning_config.py` 并扩展 `tests/test_web_server.py`、`tests/test_leader_architecture.py`、`tests/test_inter_model_communication.py`、`tests/test_p0_auto_parallel.py`，全量单元测试 **207/207 通过**。

## [2.1.1] - 2026-12-26

### 工作台流畅度、目录选择、表格渲染、协作看板与 PowerShell 5.1 约束

- **工作目录胶囊与系统资源管理器选择**：左侧栏移除常驻目录区块，改为在输入栏外部上方展示工作目录胶囊（`#workspacePillBtn`，长路径缩略显示末两级、`title` 保留完整路径），旁配手动输入按钮与 Git/规范文件标签；后端新增 `POST /api/workspace/browse` 与防重入锁，通过独立短生命周期子进程调起系统文件夹选择器（Windows 启用 `CREATE_NO_WINDOW` 与 UTF-8 路径输出，macOS/Linux 提供 `osascript`/`zenity`/`kdialog` 回退），无 GUI 环境自动回退手动输入弹窗（弹窗内同步提供「浏览...」按钮）。
- **工具调用与长文本流式性能优化**：`ToolRegistry` 的乐观锁/检查点/超长输出落盘与 `WebUIAdapter.confirm_tool()` 的预览生成迁入 `asyncio.to_thread()`（对 `_spill_dir`/`_read_snapshots` 加锁并修复 `confirm_tool` 关闭竞态），工具起止后主动让出事件循环；10 个文件工具与 `search_code` Python 回退扫描同步线程化；`chat_stream()` 按 `15ms` 周期主动让出，WebSocket `_sender()` 对积压分片做零延迟合并并限制单批 `64` 条；前端升级为 O(1) 块级增量 DOM 更新（`patchMarkdownContainer`）与 60fps 自适应吐字缓冲（保护 UTF-16 代理对，支持 `visibilitychange` 续刷），修复 `autoScrollSticky` 误解锁导致长输出停滚的问题，补回 `renderPlanConfirmCard()` 缺失的 `labels` 定义，并新增暖色渐变粒子运行图标（`.particle-orb` / `.particle-dot-mini`）。
- **GFM Markdown 表格与流式代码块渲染**：`render.js` 新增并导出 `splitMarkdownBlocks()` 与 `renderMarkdownBlock()`，完整支持 GFM 表格（列对齐、单元格内代码与转义管道符、列补齐、XSS 转义及暖色滚动容器 `.table-wrap`/`.md-table`）、流式未闭合围栏代码块实时成块、`h1`–`h6`、`~~删除线~~` 及任务复选框。
- **实时指标与左侧会话同步**：`stats.py` 新增 `listen_stats_updates()` `ContextVar` 回调，后端在每次 API 调用/用量记录与工具完成时实时推送 `turn_start` / `stats_update` 并在切目录/新建/恢复后广播 `state_update`；前端流式期间平滑叠加估算 Token 并在每次 `stats_update` 对齐后端精确值，发送瞬间即在左侧「当前目录」列表置顶展示进行中对话并实时更新检查点与 Git/规范标签。
- **自动模式调整为方案 A**：`hydra_code/tools/base.py` 将 `AUTO_SAFE_STANDARD_TOOLS` 替换为 `AUTO_CONFIRM_STANDARD_TOOLS = frozenset({"read_file"})`，`auto` 模式下放行全部非高危常规操作（文件增改移复制、非高危 `run_command`、`stop_command`、`fetch_url`），仍拦截敏感 `read_file` 与全部高危操作（`delete_file`、高危命令）。
- **可折叠实时计时协作看板与 PowerShell 5.1 语法约束**：`_WebLeaderMonitor`/`_WebParallelMonitor` 与 `live_monitor()` 补齐 `active` 与 `elapsed`，前端新增 `#toggleMonitorBtn` 支持自由折叠为最简状态条（跨更新保留折叠态与日志展开态）并以本地 1 秒定时器驱动 `.monitor-elapsed-text` 原地走秒，消除静默思考期间计时卡滞；新增 `get_shell_syntax_rules()` 并在 `RunCommandTool` Schema 与全模式系统提示词（单模型、Auto、Leader、Worker、Parallel）统一注入 Windows PowerShell 5.1 语法硬约束（禁止 `&&`/`||`/`??`/`?:` 与 POSIX 命令参数，改用 `;` + `$LASTEXITCODE`/`$?`）。
- **测试补齐**：`tests/test_web_server.py` 与 `tests/test_ui_adapter.py` 补齐 `POST /api/workspace/browse`、流式前 `stats_update` 推送、方案 A 权限规则、看板 `active`/`elapsed` 状态及 PowerShell 5.1 约束注入回归用例。

## [2.1.0] - 2026-12-26

### Claude 风格二栏工作台重构与四档权限模式

- **温暖双栏视觉与自适应布局**：`hydra web` 静态工作台切换为暖象牙白默认亮色主题（`data-theme="light"`，可切换暖炭灰暗色主题）与陶土色强调色，引入衬线标题与 SVG 图标并移除常驻右侧配置栏；新增左侧可拖拽调整宽度（`200–420px`，双击恢复默认、支持键盘方向键微调）且可收起的侧边栏（`Ctrl+B`，布局持久化于 `hydra-layout-v2`），配合原生 CSS Container Queries（`@container`）实现侧栏与主区内容自适应，并支持窄屏抽屉与回到底部按钮。
- **左下角设置弹窗与交互直觉优化**：将原常驻右侧的模型与凭据、角色映射、全局参数及统计与变更整合至左下角「设置」双栏弹窗（`Ctrl+,`），表单开关改为拨动开关；移除与 `/plan` 重复的输入框规划发送按钮及复选框，在输入框底栏提供两个上弹胶囊选择器，直接展示当前选中的权限模式与协作模式（切换规划模式不再自动发送，在规划模式下提交自动走规划流程），顶栏精简展示 Token 胶囊、`Diff / Undo` 与「压缩对话」。
- **后端四档互斥权限状态机**：`ToolRegistry`（`hydra_code/tools/base.py`）、`ChatSession` 与 `hydra_code/web/server.py` 统一新增 `permission_mode`（`plan` / `review` / `auto` / `turbo`），保留 `plan_mode` 与 `auto_approve` 兼容属性；其中 `auto` 仅自动放行工作区常规文件修改工具（`write_file`、`edit_file`、`create_directory`、`move_file`、`copy_file`），高危操作、非只读 `run_command`、`fetch_url` 与敏感文件读取仍须人工确认；在 Web 端批准规划方案执行后自动恢复切换规划前的非规划权限档位（`last_non_plan_permission_mode`）。
- **渲染与回归测试补齐**：`render.js` 补充 HTML 转义后的 Markdown 水平分割线（`---`/`***`/`___`）渲染；`tests/test_web_server.py` 更新静态工作台断言并新增 `test_four_permission_modes_enforcement_and_api` 覆盖四档权限状态机与 API 校验。

## [2.0.0] - 2026-12-26

### 凭据安全与本地工作台（`hydra web`）

- **零明文凭据安全存储（破坏性变更，Phase 1）**：新增 `hydra_code/credentials.py`（`CredentialStore`），支持 Windows 原生 DPAPI 零依赖加密文件（`~/.hydra-code-secrets.json`）、`env:<变量名>`（CI/容器）与可选系统 `keyring`；`config.py` 移除旧明文 `api_key` 支持，配置文件仅解析与写入 `api_key_ref`（升级前需通过 `/key set` 或 `hydra web` 重新录入或改为 `env:` 引用）；支持 `HYDRA_HOME` 自定义配置/凭据/会话目录，修复原子写临时文件双点号前缀并增强 Web 端写盘失败回滚与权限排查提示；CLI 新增 `/key status | set <model> | delete <model>`（`getpass` 掩码录入）并在 `/model list` 中脱敏展示凭据状态。
- **`ContextVar` UI 代理与事件适配器（Phase 2）**：`hydra_code/ui.py` 新增 `_CURRENT_UI` / `_SUPPRESS_CONSOLE` 上下文变量、`_ContextConsole`、`use_ui()` 与共享预览函数 `build_tool_preview()`，在零破坏既有 `HydraUI` 与单测 mock 的前提下支持并发多会话隔离；`todo_tools.py` 与 `parallel.py` 统一走 `ui.print_todo_list()`；新增 `hydra_code/web/ui_adapter.py` 将流式思考/正文、Leader/Parallel 看板、Todo 清单及 4 类阻塞交互桥接为事件队列与异步 `Future`（高危操作在服务端再次拒绝伪造 `session` 授权，`cancel_pending()` / `close()` 安全释放挂起交互）。
- **`hydra web` 本地后端与四道安全护栏（Phase 3）**：新增 `fastapi` + `uvicorn` 依赖、`hydra_code/web/server.py` 与 `hydra web` CLI 子命令；强制仅绑定回环地址、一次性引导令牌兑换 `HttpOnly; SameSite=Strict` 会话 Cookie、校验 `Host`/`Origin`/`Referer`/`Sec-Fetch-Site` 防御 DNS 重绑定与 CSRF，并在模型测通等全部输出中对密钥做零回显与错误脱敏；提供模型 CRUD、角色与全局设置、会话管理、Diff/Undo、Compact、`@文件` 检索与 `/ws/session` 双向实时协作接口。
- **零构建静态工作台前端（Phase 4）**：新增 `hydra_code/web/static/`（`index.html`、`styles.css`、`render.js`、`app.js`，纯 HTML/CSS/原生 ES Modules，零外部 CDN 与 Node.js 依赖），实现暗/亮主题三栏工作台、安全 Markdown 渲染与代码块复制、嵌入式协作看板、彩色 Diff 交互审批与高危预警卡片、`ask_user`/环路停滞/`/plan` 卡片、`@文件` 补全、模型与凭据配置中心以及 Token/费用仪表盘。

### 上下文窗口、工具输出落盘、并发只读与长任务能力

- **模型感知 Token 预算与自动压缩（#1）**：`config.py` 新增 `infer_context_window()`、可选 `context_window` 与 `auto_compact`（默认开启）；`ChatSession` 改按当前模型窗口扣除输出与系统提示后的 Token 预算裁剪，交互会话达 80% 预算时自动调用 `compact_conversation()`，非交互单次模式不触发额外压缩调用。
- **超长工具输出落盘与分页回读（#2）**：超过 8000 字符的工具输出自动落盘至会话临时目录（仅对 `read_file` 注册只读白名单，写/改/删仍严守工作区边界），`ToolResult.to_message()` 返回头尾预览与 `read_file` 分页路径，并在 `reset_context()` 与 `aclose()` 时自动清理。
- **连续只读工具并发执行（#3）**：`ToolRegistry.execute_batch()` 将连续的本地免确认只读工具以 `Semaphore(6)` + `asyncio.gather` 并发执行并保序写回，写操作、需确认调用（含敏感文件、`fetch_url`）与 `todo_write` 作为顺序屏障，覆盖单模型、`/plan` 与 Auto 简单路径。
- **重试工程化与可配置超时（#4）**：新增角色/模型/全局 `request_timeout`（连接超时与读超时分离，默认 120s）；重试升级为指数退避 `(1.0, 2.0, 4.0)` + jitter，优先解析 `Retry-After`（秒数与 HTTP-date）并受 `max_retry_elapsed = 30.0` 总时长封顶。
- **`search_code` 优先 ripgrep 与分页（#5）**：环境存在 `rg` 时优先走 `rg --json`（遵循 `.gitignore`、逐文件工作区边界校验与 500 处早停），执行失败/语法不兼容或非 ASCII 关键词零命中时自动回退 Python 扫描；新增 `offset` 与 `max_matches` 分页参数。
- **`run_command` 后台长任务（#6）**：新增 `BackgroundJobManager`（复用 `_WindowsJobObject` 与 POSIX 进程组）、`run_command(background=true)`（强制 `standard` 确认）、只读免确认 `check_command`（支持 `wait_seconds`/`tail_lines`/`since` 增量游标）与 `stop_command`；会话退出 `aclose()` 自动清理残留后台任务。
- **`edit_file` 同文件原子批量编辑（#7）**：新增可选 `edits: [{old_content, new_content, replace_all?}]`，先在内存中逐段校验应用（任一段失败整文件零写入），全部通过后按原编码一次性原子写盘，并在确认面板合并展示多段 Diff 预览。
- **文件编码自动探测与原编码保留（#8）**：`_detect_text_encoding()` 按 BOM → UTF-8 → GB18030 → 系统首选编码顺序探测（处理采样边界截断）；`read_file` 在脚标注明非 UTF-8 编码，`edit_file` 按原编码原子写回（无法无损解码时拒改），`search_code` 同步支持 GBK/GB18030 中文检索。
- **`provider` 语义清晰化与可配置 Azure `api_version`（#9）**：明确 `provider` 仅用于协议适配（`openai`/`openai-compatible`/`deepseek`/`azure`），新增模型/角色级 `api_version` 字段并透传至 `AsyncAzureOpenAI`。

### 终端交互与缺陷修复

- **`/new` 原地热重置（C-1）**：移除 `subprocess.Popen` 新窗口重启逻辑，改为关闭旧会话客户端、按需重载磁盘配置、重置统计并在原地以新 `session_id` 开启会话，完整保留 `-d`/`-y`/`--max-turns`。
- **模型可用任务清单 `todo_write`（C-2）**：新增 `TodoWriteTool` 注册至 `READ_ONLY_TOOLS`，复用 `TodoListRenderer` 渲染进度，并在 `reset_context()` 时自动清空。
- **`--no-color` 与 `NO_COLOR` 统一无色适配（C-3）**：新增 `--no-color` CLI 参数与 `configure_console()`；启用无色模式时跳过 Windows VT 初始化、关闭 Rich 着色并将 `prompt_toolkit` 提示符降级为纯文本与 `ColorDepth.MONOCHROME`。

## [1.0.0] - 2026-12-26

### 撤销安全、无人值守 CLI、编辑校验与会话分叉

- **大单文件与链式移动无损回滚（P0）**：`CheckpointManager` 对大于 2 MiB 的单文件改用 `stat`（`size:mtime_ns`）记录外部修改指纹，并将 `move_pairs` 扩展到所有 `move_file`（含单文件、目录及同轮链式移动 `a -> b -> c`）；普通 `/undo` 逆序无损移回而非先删目标再跳过源，源路径被重建或后续步骤失败时保留检查点与目标文件，绝不删除唯一副本。
- **非交互模式默认拒绝未授权工具（P1）**：`ToolRegistry` 新增 `interactive` 参数并由 `ChatSession` / `DynamicCoordinator` 透传；非交互模式（文本与 JSON）仅自动放行本地只读工具，未授权常规/高危工具直接拒绝并返回 `-y/--yes` 引导提示，不再阻塞读 stdin 或在隐藏确认框下误批准。
- **JSON CLI 参数错误结构化、UTF-8 稳定输出与 `--version`（P1）**：新增 `_HydraArgumentParser` 与 `_wants_json_output()`，将 `--output-format json` 下的 argparse 参数错误（如 `--max-turns bad`）统一输出为单行 JSON 与退出码 `2` 且保持 stderr 干净；新增 `_write_json_stdout()` 优先直写 UTF-8 字节修复 Windows GBK 流乱码与 emoji 编码异常；补齐 `--version` / `-V`。
- **`edit_file` 与 `write_file` 严格参数校验（P1）**：`edit_file` 拒绝缺 `new_content`、非字符串 `old_content`/`new_content`/`file_path` 以及非布尔 `replace_all`（拦截 `"false"`、`1` 等），仅显式 `new_content=""` 表示删除；`write_file` 同步校验 `file_path` 为非空字符串。
- **Parallel 遵守 `max_turns` 上限（P1）**：`ParallelCollaborator` 新增 `max_turns` 与 `interactive` 参数及 `_stage_max_iterations()`，直接 Parallel 与 Auto 分流 Parallel 的模块实现、修复、整合及只读求助循环均遵守 `--max-turns`。
- **跨目录 `/resume --all` 创建会话副本（P2）**：`session_store` 新增 `is_same_working_dir()`；跨目录恢复时生成新 `session_id` 并明确提示已创建副本，原项目会话与 `working_dir` 保持不变。

### 会话隔离、事务式撤销、压缩保尾与容错修复

- **会话目录严格隔离（F-01）**：移除 `load_session()` 与 `/sessions` 的隐式跨工作目录回退，并拦截空 `working_dir` 记录泄漏到其他目录；新增显式 `/sessions [--all]` 与 `/resume [id] [--all]` 选项。
- **`/undo` 恢复成功后才弹栈（F-02）**：重构 `CheckpointManager.undo()` 为逐轮先恢复、全部路径无 `OSError` 后才从历史栈移除；多文件部分失败时仅清理已完成路径并保留栈顶检查点，方便解除占用后直接重试。
- **`/compact` 头尾窗口保留最新消息（F-03）**：超限压缩不再正序截断丢弃最新记录，改为保留头部初始目标（约 20%）+ 中间省略标记 + 尾部最新对话窗口（约 80%），确保最新指令、决策与待办完整进入摘要模型。
- **损坏会话文件全面校验（F-04）**：抽离 `_load_and_validate_session_file()`，捕获 `UnicodeError` 并校验顶层及 `messages`/字符串字段类型，非 UTF-8 或畸形 JSON 统一归入损坏文件告警跳过，不阻断有效会话列表。
- **保存失败可见告警**：`ChatSession.save_to_store()` 不再静默吞掉 `OSError`，改为记录 `last_save_error` 并在交互模式打印黄色提醒（非交互 JSON 输出保持纯净）；补齐 Parallel 部分成功写盘 + 整合失败的退出码回归测试。
- **`move_file` 目录回滚修复（R-01）**：`CheckpointManager` 对 `move_file` 源目录同样执行 `_snapshot_directory()` 递归快照（支持空子目录记录与还原），并将移入已有目标目录的实际路径规范为 `dst/src.name`，避免 `/undo` 丢失目录内容或误删已有目标目录。
- **嵌套会话结构校验与原子恢复（R-02）**：`_load_and_validate_session_file()` 递归校验 `messages`、`work_history`、`memory` 内部列表/字符串/整数（排除 `bool`）与 `tool_calls`/`usage` 结构；`deserialize_*` 兜底容错不抛异常；`ChatSession.load_from_store()` 改为先解析到局部变量全部成功后一次性更新 `self`，杜绝失败时部分污染会话状态。
- **目录部分恢复重试修复（T-01）**：`CheckpointManager.undo()` 对已存在的目标目录仍逐项写回快照子文件与空子目录（不再因上次部分恢复已建出根目录而跳过内容）；部分失败保留检查点时同步刷新已创建目录的 `after_states`，保证普通与 `--force` 重试均能完整还原。
- **会话切换隔离检查点（T-02）**：`DynamicCoordinator.reset_context()` 清空 `tool_registry.checkpoints` 与 `_read_snapshots`，确保 `/resume` 成功或 `/clear` 后不会沿用旧会话的文件回滚记录（`/resume` 失败时不触碰原检查点）。
- **单条超长用户消息保尾（T-03）**：`/compact` 格式化单条用户消息时改为 3000 字内全文保留、超限按 40/60 头尾截取并标注 `[用户消息头部]` / `[用户消息尾部]`；同步收紧工具输出为头尾 600 字，并在超长单条兜底与本地规则摘要中统一使用 `clip_head_tail`。

### 安全性、并发边界与可靠性全面加固

- **`fetch_url` 防解压放大与 DNS 重绑定**：显式 `trust_env=False` 与 `Accept-Encoding: identity`，改用 `aiter_raw()` + `zlib.decompressobj` 双重 2 MiB 字节上限（拒收 `br`/`zstd` 等未限额编码）；连接直连已验证公网 IP 并携带 `Host` 与 `sni_hostname`，重定向相对路径基于原逻辑 URL 解析。
- **命令风险门禁与敏感文件读取保护**：剥离 `sudo`/`env`/`timeout` 等包装器与 `git` 全局选项（如 `-C`/`-c`）后执行高危规则与结构化判定（覆盖 `git clean --force`、`find -delete/-exec rm`、`sudo rm -rf` 等）；包装器与带全局选项的 `git` 退回精确命令授权（杜绝 `git *`）；`read_file` 读取 `.env`/私钥/凭据类文件升为 `standard` 需确认（豁免 `.env.example` 等模板）。
- **并发写范围与批次隔离**：`is_within_target_files()` 消解 `..` 并禁止越界；Leader/Parallel 并发写保护均对相对与绝对路径统一 `resolve()` 并拦截非只读 `run_command`；Parallel 未声明 `target_files` 的模块独占串行批次。
- **原子文件写入与 `/undo` 缺口补齐**：`write_file`/`edit_file` 改用先编码再同目录临时文件原子替换，防止写失败截断旧文件；`copy_file` 复制文件至已有目录按 `dst/src.name` 快照；目录状态采样递归内容摘要以检测外部改动；超限大目录 `move_file` 回滚改为无损反向移回；`create_directory` 纳入检查点支持 `/undo`；`work_history` 区分新建与覆盖并补录 `files_deleted`/`copy`/`move`。
- **失败工具后空回复与整合掩盖修复**：单模型、Auto、Leader Worker、Parallel 实现/修复/整合统一改用“存在成功工具执行”+ `.strip()` 非空正文判定静默完成；整合阶段仅在写入并落盘失败模块声明的全部 `target_files` 时才认定完成补救。
- **JSON CLI 纯净性与中优加固**：`load_config_with_error()` 捕获编码/IO/YAML 异常；JSON 模式静默前置输出并将配置损坏、无模型、非法 `--max-turns` 与 `_create_session` 异常统一输出为单条纯净 JSON 与非零退出码；`run_command` 改流式头尾字节限额读取并接入 Windows Job Object 清理孤儿进程；`ReadFileTool` 单行与 `SearchFilesTool` 列表实施流式/计数限流；`session_store` 在 POSIX 保留路径大小写敏感并设置私有文件权限（`0o700`/`0o600`），`save_config` 设置 `0o600`；`pyproject.toml` 提升 `pyyaml>=6.0.5`。

## [0.9.2] - 2026-12-25

### 安全边界、回滚冲突保护与扫描可靠性加固

- **Parallel 失败防掩盖与并发安全错误传播**：`ParallelCollaborator._call_agent` 与 `_call_agent_with_tools` 改为返回 `(响应, 错误信息)` 二元组，移除共享 `self._last_call_error` 并消除残余 `startswith("Error:")` 判断；修复 `_repair_module` 空响应误标 `COMPLETED`；若实现与修复均失败且整合阶段未实际写盘补救，则将仍未完成模块写入 `last_error` 并返回失败。
- **`/undo` 外部修改冲突检测**：`CheckpointManager` 在工具成功变更后记录磁盘指纹；`/undo` 预检发现文件在变更后被外部改动时取消回滚且不弹栈，支持 `/undo [n] --force`（或 `-f`）显式强制覆盖。
- **会话存储原子写入与损坏提示**：`save_session()` 改用同目录临时文件 + `fsync` + `os.replace()` 原子替换；新增 `list_sessions_with_report()` 并在 `/sessions` 中提示被跳过的损坏会话文件。
- **越界符号链接防护**：`SearchFilesTool`、`SearchCodebaseTool`、`SmartContext.scan` 与 `@目录` 展开跳过指向工作区外的符号链接；`CopyFileTool` 复制目录前拦截包含越界符号链接的源目录。
- **嵌套 `.gitignore` 与 `git ls-files` 快速扫描**：`GitIgnoreMatcher` 支持 `.git/info/exclude`、子目录嵌套 `.gitignore`、父目录忽略不可救回与行尾转义空格；`SmartContext.scan` 在 Git 仓库中优先使用 `git ls-files -z`（UTF-8 原始字节解析），非 Git 环境回退 `os.walk` 并按 `MAX_WALK_SCANNED_FILES`（5000）早停。

## [0.9.1] - 2026-12-25

### Leader 与 Parallel 模型间通信修复与加固

- **Parallel 锁归属与线程安全修复**：资源锁归属由角色名改为唯一 `f"{task.id}:{module.name}"`，新增原子 `acquire_all()`/`release_all()` 避免同角色并发穿透、误释放与死锁；`CollaborationState` 的 `discoveries` 与 `shared_changes` 全面加锁。
- **结构化协作工具替代文本标签**：废弃脆弱的 `[DISCOVERY:]` / `[REQUEST_HELP:]` 正则解析，改为向 Parallel Worker 注入 `share_discovery` 与 `request_help` 工具（编排层直接分发）；支持方括号安全内容、运行期增量同步发现及透传至修复/整合阶段；`request_help` 自动预读 `relevant_files` 并向 Helper 开放只读工具（上限 2 次/模块、4 步/次，禁止自问）。
- **并发写保护与 `LoopDetector` 覆盖**：Leader 同轮并发委派与 Parallel 多模块并发批次启用 `target_files` 写范围保护（串行委派保持灵活）；Parallel 实现、修复与整合三阶段接入 `LoopDetector`，阶段标题改为动态实际角色名。
- **通信保真度与升级交接增强**：`RunRecord` 新增 `last_error_detail` 尾部摘要；Worker 汇报与跨模块参考统一改为头尾保留截断（`clip_head_tail`）；Leader `escalate_to` 升级移交附带前序 Worker 排查汇报，完成时向 `_shared_changes` 写入简短结果摘要。

### 单所有权错误传播与全模式退出码统一

- **单所有权错误传播链路**：`LeaderCollaborator` 与 `ParallelCollaborator` 显式维护 `last_error`，`DynamicCoordinator.last_error` 通过只读 `@property` 无损透传当前委托对象或 `_own_error`（避免重复维护或覆盖原始原因）；`ChatSession` 每轮清零 `last_error` 并移除脆弱的 `startswith("Error:")` 文本前缀猜测。
- **失败与静默收尾边界收紧**：明确区分真实失败（无模型、API/架构设计/整合异常、环路停滞、达到轮数或 `ParallelCollaborator.MAX_INTEGRATION_STEPS` 步数上限、零动作空响应——含 Leader 子任务全失败后连续空响应与 Parallel 整合阶段零动作空响应）与合法完成（工具执行后无额外文字的静默完成、正当以 `Error:` 开头的答复、失败模块经修复后成功整合）。
- **CLI 退出码与 JSON `ok` 统一及回归覆盖**：`cli._run_once` 使用单一 `ok = session.last_error is None` 同步驱动退出码（`0`/`1`）与 `--output-format json` 的 `"ok"`/`"error"` 字段；新增 `tests/test_error_propagation.py` 覆盖单模型、Auto、Leader、Parallel 全失败入口与静默完成端到端用例。

## [0.9.0] - 2026-12-25

### 上下文增强、只读规划、细粒度权限与评测可观测性

- **`@文件` 预读注入**：新增 `hydra_code/codebase/mentions.py`，提交消息时解析 `@相对路径`（支持文件与目录），执行工作区边界校验、`.gitignore` 过滤、二进制跳过与字符预算控制后直接注入 `<attached_context>`（邮箱与装饰器不误触发）。
- **显式只读规划模式 `/plan`**：支持 `/plan` 切换会话级规划态与 `/plan <需求>` 调研出方案并弹出执行/修订/取消确认框；`ToolRegistry.plan_mode` 与 Leader 双重硬禁用写、删、改与命令执行工具，仅保留本地只读工具与 `ask_user`。
- **命令级细粒度权限与文件乐观锁**：`is_readonly_command()` 自动放行无 shell 元字符的纯只读查询命令（如 `git status`/`git diff`/`python --version`）；常规 `run_command` 选择 `a` 改为按命令前缀放行（如 `pytest *`、`python -m unittest *`）；`ToolRegistry` 记录 `(mtime_ns, size, sha256)` 乐观锁指纹，拒绝在外部改动后盲写并提示重读。
- **`/compact` 主动语义压缩**：优先调用最经济角色（`fast → pro → sonnet → opus`）将长历史压缩为结构化中文摘要（支持指定保留重点），失败或无模型时回退本地规则摘要；单模型接近上下文 `80%` 预算时在回合脚标提示。
- **会话累计费用统计与 `--output-format json`**：`config.py` 支持可选每百万 Token 单价（`input_price_per_1m` / `output_price_per_1m` / `cached_price_per_1m` / `currency`）；`stats.py` 拆分本轮与会话累计统计并支持缓存命中分档计费；CLI 新增 `--output-format text|json` 方便自动化评测。
- **轻量 AST 符号级 Repo Map**：新增 `hydra_code/codebase/repo_map.py`，Python 基于标准库 `ast` 零依赖提取类/方法/函数签名，JS/TS/Go/Rust/Java 采用轻量正则提取顶层声明，注入 `SmartContext.get_lightweight_context()` 与 `/context`。

## [0.8.0] - 2026-12-21

### Leader 架构升级与设计文档

- 重构 Leader-Worker 为“强调度 + 经济执行”分层架构：有可用 Worker 时默认仅向 Leader 开放编排工具与只读观察工具，通过 `take_over(reason)` 按需解锁写与命令工具，并在执行层做双保险校验。
- `delegate_task` 升级为结构化契约（含可选 `target_files` 与 `acceptance_criteria`）；同轮多委派仅在 `target_files` 明确互不重叠时并发执行，否则自动串行防止写冲突。
- Worker 执行自动采集并前置 `[客观执行账单]`（步数、文件变更、命令状态与拒绝/失败记录），共享本轮变更清单并同步回写 `work_history` 和 `memory`。
- `review_task(approved=false)` 形成真实返工闭环：默认复用原 Worker 上下文续跑，支持无进展预警、`escalate_to` 阶梯升级和单任务宽松硬上限（3 次）；`approved=true` 时释放任务历史。
- 采用源头控流（Worker 汇报限长 4000 字）加 60,000 字符极高阈值保底截断，保护 Leader 前缀缓存；新增 `finish_task(summary)` 显式收尾工具并收紧兜底结束匹配。
- 提示词展示 Worker 能力画像并去重自动继承自 `fast` 的冗余 `chat`；手动 `/leader` 改用中性 `intent="auto"` / `complexity="auto"`。
- 新增毕业设计架构决策文档 `docs/ARCHITECTURE_DECISIONS.md` 并更新 `README.md`。

### P0 基础能力与 Auto / Parallel 升级

- 真实 Token 采集与统计：`OpenAICompatibleClient` 支持 `stream_options={"include_usage": True}` 采集真实 `prompt_tokens` / `completion_tokens` / 缓存命中（不支持时自动降级并回退本地估算），全模式接入 `stats.record_usage()` 并在 `/stats` 与协作结束时展示分角色明细。
- API 瞬时错误重试：仅在发起请求阶段对 429、5xx、超时与连接错误做有限退避重试，避免并发场景一次限流打断整次任务。
- `edit_file` 唯一性校验与 Diff 确认预览：默认要求 `old_content` 唯一匹配（新增可选 `replace_all` 参数）；确认框对 `edit_file` 与 `write_file` 渲染统一 Diff 或内容预览。
- Auto 模式升级：路由阶段静默执行并携带工作区/对话摘要，支持 `strategy` 分流至 `single` / `leader` / `parallel`；Simple 路径不再注入 6 万字全量源码，改用轻量工作区摘要、保留近期多轮对话、迭代上限提至 20 并同步 `memory`。
- Parallel 模式升级：复用 `RunRecord` 客观执行账单与历史同步；引入 `target_files` 冲突自动拆批与多路径排序加锁；提示词显式提供 `[DISCOVERY]` / `[REQUEST_HELP]` 协作协议；强制并行自动推断 `coding` / `content` 领域；整合阶段直接输出最终报告，省去多余的二次 Opus summary 调用；补充 60,000 字符极高阈值上下文保底。

### 配置清理与全项目中文化

- 重构 `hydra_code/config.py`：统一 `Config` 与 `parse_config()` 的 `single_model_mode` 默认值为 `True`；移除未使用的 `verbose` 字段和废弃的 `.aicli` 兼容；补齐 `max_tokens`、`temperature`、`language`、`auto_approve` 等参数的安全类型校验；`save_config()` 不再写出自动继承的 `chat`、空角色及冗余 `default_role`；重写中文 `create_sample_config()` 并移除误导性的 Anthropic 直连示例。
- `/model use chat <model>` 显式绑定后取消 `_chat_inherited` 标记以正常持久化。
- 统一全项目源码注释、docstring 与面向用户的终端提示/面板文案为中文（保留给模型看的 `ToolDefinition` schema、内部协议错误与 `/lang` 英文切换）。

### 基础能力加固与主流工程体验对齐

- **`fetch_url` SSRF 加固与响应体限流**：关闭自动重定向，在每一跳执行字面量校验 + DNS 解析 IP 校验（拦截本地、内网、链路本地、IPv6 映射地址及保留网段，失败默认拒绝）；采用流式读取并限制响应体上限为 2 MB。
- **`run_command` Windows 兼容与超时保护**：在 schema 中补齐 `timeout`（默认 120s，上限 600s）；输出解码兼容中文 Windows GBK/CP936；超长输出改为头尾保留截断以保留末尾报错栈；超时后清理整棵子进程树（Windows `taskkill /F /T /PID`，POSIX `os.killpg`）。
- **代码搜索与文件工具边界修复**：新增共享 `GitIgnoreMatcher` 与 `is_binary_file()`；`search_files` 剪枝 `.git`/`.venv`/`node_modules`/`.gitignore`；`search_code` 支持单文件路径、`file_pattern` 过滤、1 MB 大文件跳过、取消扩展名白名单限制、长行裁剪及超过 50 处命中时的总数截断提示；`read_file` 拒绝二进制文件、截断超过 4000 字符的超长单行并控制页预算；`move_file` 禁止移动工作目录且自动创建目标父目录。
- **客户端与会话摘要修复**：`chat()` 与 `chat_stream()` 统一通过 `_apply_reasoning_params()` 注入思考参数（不支持 `enable_thinking` 时自动降级）；新增 `aclose()` 在退出及 `/model use` 重载时关闭 HTTP 连接池；`SYSTEM_PROMPT` 补全全部 13 个工具列表并修正编号；单模型触发历史裁剪时将 `ConversationMemory` 摘要注入系统提示副本。
- **三级工具授权与高危预警**：本地只读工具默认免确认；常规变更工具提供 `[Y/a/n]`（`a` 为本会话允许该工具）；`delete_file` 与高危终端命令（`rm -rf`、`git reset --hard`、`git push --force`、远程脚本管道等）弹出红色 `⚠ 高危预警` 并强制 `[y/N]` 默认拒绝（绝不受 `a` 免确认）。
- **快照回滚、项目规范、增强输入、会话持久化与管道模式**：新增 `CheckpointManager` 支撑 `/diff` 与 `/undo [n]`；按 `HYDRA.md > .hydra/HYDRA.md > AGENTS.md > CLAUDE.md` 自动加载项目规范；接入 `prompt_toolkit`（支持多行粘贴、`Alt+Enter`/`Ctrl+J` 换行、持久化历史、`/` 命令与 `@文件` Tab 补全，非 TTY 或未安装时自动降级）；新增 `~/.hydra-code-sessions/` 会话持久化（`/sessions` 与 `/resume`）；非交互模式支持管道 stdin 并在出错时返回退出码 `1`。

### 统一四级角色体系并移除旧配置兼容

- 统一 `hydra_code/orchestration/roles.py` 为角色枚举与能力梯队画像（`ROLE_PROFILES`）的唯一事实来源，移除历史遗留角色 `chat`（含 `_chat_inherited` / `ModelAgent.inherited`）以及旧配置键 `default_role` 兼容，仅保留 `fast`、`pro`、`sonnet`、`opus` 四级“成本 × 能力”梯队。
- Parallel 架构规划阶段统一改为强模型优先（`opus → sonnet → pro → fast`），并在 `coding`/`content` 规划提示词中注入当前可用角色及能力画像。
- 将核心终端界面类 `ClaudeStyleUI` 重命名为 `HydraUI`；取消双语切换功能（删除 `hydra_code/i18n.py`、`--lang`/`/lang` 与 `Config.language`），全量收口为纯中文 CLI。
- 抽取公共 `hydra_code/orchestration/utils.py::extract_json` 消除重复实现；修正 Auto 简单路径回退顺序为 `Fast → Pro → Sonnet → Opus` 并补全 13 个工具列表；消除 `ROUTING_PROMPT` 与整合阶段硬编码角色名；删除未使用的死代码（`SmartContext` 的 `get_full_context`/`read_file`/`_count_lines`、`DynamicCoordinator._get_project_context` 及整合阶段无用 `stream_buffer`）。
- 同步更新 CLI `--yes` 帮助文本、`README.md`、`docs/ARCHITECTURE_DECISIONS.md`。

### 命令行 UI 风格统一、Bug 修复与 Worker 静默状态模式

- 统一 `HydraUI` 视觉规范：固定语义色板（`cyan` 主色、`green` 成功、`yellow` 警告/确认、`red` 错误/高危、`dim` 辅助）与等宽友好的 Unicode 符号，废除所有手拼固定宽度边框，统一改用自适应 `Panel(box=ROUNDED)` 与 `Rule`。
- 修复多处 UI Bug：`StreamRenderer`、`LeaderMonitor`、`ParallelMonitor`、`print_phase`、`print_module_status` 与 `/diff` 标题全面转义/改用 `Text` 防止方括号引发 `MarkupError`；思考完成后折叠标题切换为“已完成”；`LeaderMonitor` 按插入顺序展示（避免 `task_10` 排在 `task_2` 前）；移除写死的监控日志 `height` 避免折行裁掉最新日志；修复启动欢迎框被 `可用模型` 日志腰斩的问题。
- Worker 静默状态与防串屏：`Leader` 与 `Parallel` 执行 Worker 时不再打印正文、代码片段或字数，也不再使用 `end="\r"`；监控面板活跃期间 `ToolRegistry` 与 `ParallelCollaborator` 仅向监控状态栏与日志区写入极简状态，避免并发串屏。
- 统一工作流页面与提示符：四种模式统一采用 `Rule` 回合头与紧凑收尾脚标（含耗时、调用次数、`Tokens`）；补齐单模型与 Leader 的收尾统计；输入提示符升级为带模式与自动确认状态的提示（如 `[leader:opus] > `）。
- 终端流式流畅度与响应反馈优化：启动时在 Windows 控制台尝试启用 `ENABLE_VIRTUAL_TERMINAL_PROCESSING`（避免 Rich 退回慢速 legacy 模式）；`StreamRenderer` 在首包到达前显示 ASCII Spinner 与等待计时，思考滚动区收紧为 6 行（标题显示字数与耗时），写入时归一化歧义宽度字符，正文 `Markdown` 对象按版本缓存，工具参数字数改为 `O(1)` 累加；`OpenAICompatibleClient.chat_stream` 在首帧收到 `function.name` 时立即触发工具状态回调；流式刷新率调至 `6 FPS`，`ParallelMonitor` 调至 `4 FPS`。

### 分层循环治理与 Leader 按需澄清（`LoopDetector` + `ask_user`）

- 新增共享循环治理模块 `hydra_code/orchestration/loop_guard.py`：参考 Claude Code / Gemini CLI 方案，交互模式下 Leader 与单模型（含 Auto 简单路径）取消静态小轮数硬上限，非交互模式默认安全上限 `50` 轮，并支持配置文件 `max_turns` 与临时 CLI 参数 `--max-turns`（`0` 表示交互不限、非交互默认 `50`；正整数为显式硬上限且不回写配置）。
- `LoopDetector` 实现两级环路/停滞检测（连续 3 轮相同指纹、A-B-A-B ping-pong 往返、连续 4 轮工具全失败）：一级注入 `[环路预警]` 软纠偏（单模型与 Auto 简单路径为瞬时消息，不污染持久历史），二级交还控制权（支持继续 / 补充指示 / 立即收尾 / 中止；非交互自动停止）。
- Worker 独立子任务步数预算由 `15` 调至 `20` 步；`LeaderMonitor` 在无上限时展示 `第 X 轮`，有上限时展示 `第 X/Y 轮`。
- 新增 Leader 专属工具 `ask_user(question, options?, default_assumption?)`（不下发给 Worker）：提示词要求“先查后问、按需提问、一次问清”，交互模式暂停监控面板弹出圆角确认框，非交互模式自动按 `default_assumption` 推进。
- 同步更新 `docs/ARCHITECTURE_DECISIONS.md`（新增第 15 节并修正第 4/13 节旧轮数表述）与 `README.md`。

## [0.7.0] - 2026-12-21

### 稳定性修复（单模型 / Auto / Leader / Parallel）

- 工具参数 JSON 被截断或不合法时，不再静默按空参数执行；该调用直接返回错误并提示缩短输出，不弹出确认。
- 单模型上下文以会话消息为唯一来源：始终保留原系统提示，当前轮的工具结果完整保留，历史按整轮裁剪并去掉旧推理内容；空回复不再写入历史，达到最大迭代次数会提示。
- tiktoken 无法加载时一次失败后降级为字符估算，不再反复重试或崩溃；`Message.to_dict` 对无内容的消息输出空字符串。
- 终端统一使用同一个 Console，Leader/Parallel 面板运行时关闭嵌套的流式 Live，避免画面错乱。
- `/model use` 就地重建模型客户端，保留当前模式、Leader 角色、历史和自动确认状态；切换模式不再改写 `single_model_mode`；未配置的单模型角色会给出警告。
- 第一次 Ctrl+C 取消当前请求后继续留在交互界面。
- Auto：简单任务的最终答案不再重复输出；`max_tokens`/`temperature` 使用配置而非硬编码；Leader/Parallel 能看到对话记忆；路由结果做大小写和空值规范化。
- Leader：模型调用出错立即结束并报告，不再空转到最大轮数；连续无动作两轮即停止并提示继续；没有 Worker 时不提供 `delegate_task`/`review_task`；Worker 失败会标记为失败；Worker 获得用户请求和上下文，最多 15 步。
- Parallel：未配置的角色自动改用可用角色；执行顺序兼容扁平列表，未排期和重名模块会被补全；模块 API 错误、异常、修复失败都会正确标记；完成报告不再重复输出；统计覆盖并行模式。
- 客户端与 JSON 提取：流式工具调用兼容 `index=None`，确保单次响应内 `ToolCall.id` 非空且唯一；`chat()` 响应空 `choices` 不再崩溃；工具参数序列化保留中文；`_extract_json` 校验候选 JSON 对象并跳过无效代码块与字符串内花括号。
- Auto / Leader / Parallel 补充加固：Auto 仅在内容实际流式输出时跳过重复打印，并在简单任务结束后显示统计；Leader 空回复不再产生连续两条 `user` 消息，`LeaderMonitor` 与各模块错误输出安全处理 Rich 标记避免 `MarkupError`；Parallel 按能力优先级回退角色，架构设计接口报错立即快速失败，模块空响应触发修复，整合纯错误退出不再重复生成报告。
- 配置与工具边界：非单模型模式尊重 `default_work_mode` 中的 `auto`/`leader`/`parallel`；CLI 交互循环捕获未预期异常；`parse_config`/`load_config` 防护空节点与 YAML 语法错误；修复 `ReadFileTool` `offset` 超范围的总行数计算，`WriteFileTool` 缺少 `content` 时拒绝覆盖已有文件，`MoveFileTool`/`CopyFileTool`/`CreateDirectoryTool` 校验空路径，`path`/`timeout`/`max_length` 兼容 `null`。
- `-d`、`--lang` 和 `/lang` 仅作用于当前会话，使用 `/model use` 保存配置时不再将临时目录或语言写回配置文件。

### 工具确认与架构精简

- 单模型、Auto、Leader、Worker 和并行协作使用统一的工具确认入口。手动确认 `[Y/n]` 回车执行，输入 `n` 拒绝；并发请求逐一确认，拒绝结果通过原调用 ID 返回。
- `-y` 和 `/yes` 只更改本次会话，切换模型时不再把临时授权写入配置。移除 `run_command` 未公开的自动安装和重试分支。
- 上下文压缩按调用 ID 成组保留工具请求和结果，避免长对话丢失拒绝信息或将提议误记为成功写入。
- 修复 `/auto` 简单任务使用错误的流式工具回调参数，导致无法调用模型的问题。
- 修复 `/parallel` 传入裸客户端而非带角色的模型代理的问题，并兼容只返回工具调用、不返回正文的模型响应。
- 移除远程访问服务、浏览器界面、Web 专用对话和长期记忆模块、文件传输接口以及相关依赖。`--server`、`--port`、`--ngrok`、`--ngrok-auth` 和 `download_file` 不再提供。
- 保留本地 CLI、角色与模型配置、会话内记忆和 `fetch_url` 网页读取工具；不删除已有的本地记忆文件。
- 删除旧编排器、顺序执行器和未使用的通信协议，简化会话模式切换、并行共享状态、终端展示与依赖。
- 移除版本库中的 Python 字节码，忽略本地缓存、配置和会话数据。

## [0.6.0] - 2026-05-11

### 修复

#### 1. Token 估算精度修复
- **现象**: 中文内容 token 数被严重低估（公式按 4 字符/token 估算，中文实际 1-2 token/字符）
- **修复**: 引入 `tiktoken` 精确计算，替换原来的 `len(content) // 4 + len(split)` 估算公式

#### 2. 上下文系统并发安全
- **现象**: 并行模式下多模型并发写入消息列表可能导致数据竞争
- **修复**: 为 `ConversationMemory.add_message()` 添加 `threading.Lock` 保护

#### 3. 孤立工具消息清理
- **现象**: 上下文中残留没有对应 assistant 调用的 tool 消息，违反 API 协议
- **修复**: `get_context_for_model()` 现在会检测并移除孤立的 tool 消息

#### 4. 上下文压缩保留工具链
- **现象**: 压缩旧消息时丢失 tool_calls 相关上下文，导致后续对话断裂
- **修复**: 压缩时保留与 tool_call_id 关联的消息链

#### 5. JSON 提取稳健性
- **现象**: 路由分析时 JSON 解析失败（模型输出含前导文本或 Markdown 代码块）
- **修复**: 使用括号深度计数替代贪婪正则提取，支持代码块和嵌套 JSON

#### 6. DeepSeek Provider 判断修复
- **现象**: 任意 URL 含 "deepseek" 子串都会触发 reasoning 模式
- **修复**: 改为检查 `api.deepseek.com` 域名或显式 `provider == "deepseek"`

#### 7. 路径穿越防护
- **风险**: 文件工具可能被利用访问工作目录外的文件
- **修复**: 所有 10 个文件工具添加 `_resolve_safe_path()` 校验，拒绝目录遍历

#### 8. SSRF 防护
- **风险**: `fetch_url` 工具可能被利用访问内网地址
- **修复**: 添加 `_is_safe_url()` 检查，阻断 localhost、私有 IP、链路本地地址

#### 9. 工具安全加固
- **DownloadFileTool**: 修复 `base_dir` 未定义导致的 NameError
- **DeleteFileTool**: 添加空路径和工作目录删除保护
- **ReadFileTool**: 修复分页时 `total_lines` 计算错误
- **EditFileTool**: 添加空 `old_content` 防护
- **RunCommandTool**: `package_map` key 统一小写，`auto_install` 默认改为 False

### 优化

#### 1. Leader 模式可视化
- **问题**: Leader 模式终端看起来像卡住，无进度反馈
- **优化**: 新增 `LeaderMonitor` 持久面板，实时显示 Round 进度、Worker 状态、活动日志和耗时

#### 2. Sequential 模式修复
- **问题**: `LiveStreamSession` 缺少 `update_status` / `update_tool_status` 方法，Sequential 模式调用会崩溃
- **优化**: 补全方法实现，修复 `async with` 误用

#### 3. 路由分析 Token 预算
- **优化**: `max_tokens` 从 150 提升至 300，避免 Fast/Pro 模型输出被截断导致 JSON 解析失败

## [0.5.0] - 2026-02-23

### 新增特性

#### 1. 对话层架构 (Dialogue Layer)
- **功能**: 引入全新的对话层架构，将交互层与执行层分离。
- **组件**:
  - `IntentParser`: 意图解析器，自动识别用户意图 (CODE/MODIFY/DEBUG/QUESTION/EXPLAIN...)
  - `TaskRouter`: 任务路由器，根据意图和复杂度智能路由到合适模式
  - `DialogueManager`: 对话管理器，统一协调整个对话流程
  - `TaskExecutor`: 任务执行器，统一调度不同执行模式
- **优势**: 
  - 支持多端接入 (CLI/Web/API)
  - 智能路由决策透明可解释
  - 易于扩展新的交互渠道

#### 2. 远程访问支持
- **Web 服务器**: 新增 `--server` 命令，支持浏览器访问
- **移动端适配**: 响应式 Web 界面，支持手机/平板
- **访问方式**:
  - 局域网访问: `http://<IP>:8080`
  - Tailscale: 自动检测并显示 P2P 地址
  - ngrok: 支持 `--ngrok` 一键公网穿透
- **实时通信**: WebSocket 双向通信，支持流式响应

#### 3. 长期记忆系统
- **功能**: 让 AI 越用越懂你，自动学习用户偏好
- **组件**:
  - `UserProfile`: 用户画像 (常用模式、使用统计)
  - `HabitMemory`: 习惯记忆 (常用短语、沟通风格)
  - `ContextSummary`: 上下文摘要 (对话历史、关键话题)
- **存储位置**: `工作目录/.hydra/memory/`
- **智能特性**:
  - 自动推断用户意图
  - 推荐常用执行模式
  - 重启后记忆不丢失

#### 4. 工具输出优化
- **智能截断**: 各工具添加输出长度限制，防止 API 超限
  - `fetch_url`: 4000 字符 + HTML/RSS 智能提取
  - `read_file`: 500 行 + 分页信息
  - `run_command`: 8000 字符
  - `search_files`: 100 个
- **分页支持**: 大文件显示"上一页/下一页"导航

#### 5. Chat 角色正式化
- **功能**: `chat` 现在是系统中的一个正式角色 (`ModelRole.CHAT`)，拥有独立的职责定义和 Prompt。
- **配置**: 支持在配置文件中单独配置 `chat` 角色的模型参数（如 `api_key`, `model_name`）。
- **默认行为**: 如果未显式配置，`chat` 角色会自动继承 `fast` 角色的配置，确保开箱即用。

#### 2. 角色/模式分离架构
- **架构**: 引入 `default_work_mode` 配置项，将"对话交互层"（始终为 Chat）与"任务执行层"（可切换 Fast/Pro/Sonnet/Opus）分离。
- **优势**: 
  - 解决了对话过程中角色混淆的问题。
  - 允许用户在保持对话上下文的同时，灵活切换后台执行任务的模型。
  - 兼容旧版配置：`default_role` 会自动映射为 `default_work_mode`。

#### 3. 文件下载工具
- **功能**: 新增 `DownloadFileTool`，支持通过 URL 下载文件到本地工作目录。
- **集成**: 模型现在可以自主决定下载外部资源（如文档、代码片段）以辅助任务。

### 修复

#### 1. 远程模式切换逻辑修复
- **修复**: 修复了 Web 界面/远程模式按钮可能错误切换对话层角色的问题，现在严格限制为切换工作层模式（Work Mode）。

#### 2. 配置文件兼容性
- **优化**: 增强了配置文件的容错处理，确保在缺少新字段时自动使用合理的默认值。

#### 3. Web 模式自动授权
- **修复**: 修复 Web 模式下交互式授权导致卡死的问题。
- **方案**: 服务器模式启动时自动启用 `auto_approve`，确保远程访问流程顺畅。

#### 4. 长期记忆系统 Bug 修复
- **修复**: 修复 `LongTermMemory` 缺少 `save()` 方法导致的 `AttributeError`。

#### 5. 工具输出截断
- **修复**: 修复工具输出过长导致 API 返回 "messages 参数非法" 错误 (错误码 1214)。

#### 6. Web 模式文件上传后离线问题
- **现象**: Web 远程模式下上传文件后页面显示离线，需要刷新。
- **修复**: 
  - 移除文件上传成功后的 WebSocket 广播消息，避免连接异常
  - 添加 WebSocket 连接自动重连机制，最多5次重连尝试
  - 改进连接状态管理，重连成功后自动恢复在线状态

#### 7. Web 模式消息重复显示问题
- **现象**: Web 远程模式下发送第二条及后续消息时，消息和回复都显示两次。
- **原因**: WebSocket 重连机制导致重复创建连接，多个连接同时接收消息。
- **修复**: 
  - 添加 `isConnecting` 标志防止重复连接
  - 改进连接状态检查，避免同时创建多个 WebSocket 连接
  - 修复重连定时器逻辑，避免重复创建多个定时器
  - 添加 `onerror` 事件处理程序
  - 在 `sendMessage()` 中添加 WebSocket 连接状态检查

## [0.4.1] - 2026-02-22

### 优化

#### 1. Auto 模式智能路由增强
- **多维度分析**: 路由分析现在会提取 `complexity`（复杂度）、`domain`（领域）、`intent`（意图）三个维度，而非仅判断简单/复杂。
- **领域感知**: Leader 模式会根据任务领域（coding/content/general）调整策略：
  - `coding`: 严格遵守代码规范，确保代码可运行
  - `content`: 侧重于结构清晰、语言优美
  - `general`: 直接回答问题，必要时调用工具验证
- **意图感知**: Leader 模式会根据用户意图调整行为：
  - `new`: 从头设计实现，确保架构合理
  - `modify`: 先理解现有代码，只修改必要部分
  - `qa`: 提供准确详尽的解答
- **复杂度分级**: 区分 `simple`/`moderate`/`complex` 三级复杂度，Leader 会根据复杂度调整计划详细程度。

#### 2. 路由分析容错增强
- **Fallback 机制**: 当 Fast 模型分析失败时，自动回退到 Pro 模型进行路由判断。
- **模型选择优化**: 简单任务优先使用 Fast 模型（速度优先），复杂任务使用 Leader 模式统筹。

### 修复

#### 1. force_mode 处理逻辑修复
- **现象**: `/parallel` 命令设置的 `force_mode="complex"` 未被正确处理，导致与 `/auto` 行为相同。
- **修复**: 将 `force_mode="complex"` 改为 `force_mode="parallel"`，确保并行模式正确执行。

#### 2. 死代码清理
- **清理**: 移除了 `coordinator.py` 中未使用的 `_full_workflow`、`_create_plan`、`_execute_task_with_collaboration` 等方法。

## [0.4.0] - 2026-02-22

### 新增特性

#### 1. Leader-Worker 协作架构
- **功能**: 引入全新的 Leader-Worker 协作模式，由指定的 Leader 模型（默认为 Opus）负责统筹规划、任务分发、结果审查和最终整合。
- **命令**: 
  - `/leader [role]`: 切换到 Leader 模式。可指定 Leader 角色（如 `/leader sonnet`），默认为 `opus`。
  - `/parallel`: 原 `/complex` 模式更名为 `/parallel`，用于无 Leader 的并行协作。
- **智能路由**: `/auto` 模式现在会将复杂任务自动路由到 Leader 模式，而非旧版的并行模式，提供更强的任务掌控力。
- **体验**: Leader 模式输出风格与其他模式统一，支持流式输出和思考过程折叠。

### 优化

#### 1. 命令行交互优化
- **重命名**: `/complex` 命令重命名为 `/parallel`，语义更清晰。
- **帮助信息**: 更新 `/help` 内容，包含新的协作模式说明。

### 修复

#### 1. 路由分析错误修复
- **现象**: 在某些情况下，路由分析可能因模型返回空内容而报错 "expected string or bytes-like object, got 'NoneType'"。
- **修复**: 增强了 `coordinator.py` 中的 `_call_agent` 方法，确保始终返回字符串，避免 NoneType 错误。

## [0.3.2] - 2026-02-22

### 新增特性

#### 1. 多模型库管理与动态切换
- **功能**: 支持在配置文件中定义 `models` 列表，存储多个模型配置（包含 `description`, `base_url`, `provider` 等）。
- **配置**: `roles` 可以直接引用 `models` 中定义的模型名称，实现配置复用。
- **CLI**: 新增 `/model` 命令：
  - `/model list`: 列出所有可用模型及其详情（包括描述和API地址）。
  - `/model use <role> <model_name>`: 运行时动态切换角色的底层模型。

#### 2. 思考窗口 (Thinking Window) UI 优化
- **优化**: 解决了思考过程过长导致 UI 无法滚动和内容阻塞的问题。
- **实现**: 
  - 引入滑动窗口机制，仅展示最近 20 行思考内容，保持界面流畅。
  - 思考结束后自动折叠为摘要行，释放屏幕空间。
  - 移除了低效的字符串拼接逻辑，提升渲染性能。

#### 3. 配置系统增强
- **功能**: 支持为每个模型单独配置 `max_tokens`。
- **功能**: 支持 `description` 字段，用于区分同名但不同平台的模型（如 "Azure版" vs "官方版"）。
- **修复**: 修复了 YAML 解析错误和配置保存逻辑，确保模型引用关系正确持久化。

## [0.3.1] - 2026-02-20

### 修复

#### 1. config.py role_configs 问题修复
- **现象**: 当配置文件中没有定义 roles 时，向 Config 构造函数传递 None 而非空字典
- **原因**: parse_config 函数中使用了 `role_configs if role_configs else None` 表达式
- **修复**: 简化为直接传递 `role_configs`，Config.__post_init__ 会正确处理空字典情况

#### 2. parallel.py 重复导入清理
- **现象**: 文件中存在重复的 `from rich.live import Live` 导入
- **修复**: 删除了重复的导入语句，保持代码整洁
#### 3. config.py 示例中单个模型未添加max_tokens 问题修复
- **现象**: 示例配置文件中单个模型未添加 max_tokens 字段，用户可能无法意识到能够设置该参数
- **修复**: 在示例配置文件中为单个模型添加 max_tokens 字段，默认值设为 4096

## [0.3.0] - 2026-02-20

### 修复

#### 1. 消息顺序问题修复
- **现象**: `get_context_for_model` 获取的消息顺序混乱
- **原因**: 使用 `reversed()` 遍历消息时，插入逻辑有误
- **修复**: 重构遍历逻辑，确保消息按时间正序排列（最旧的消息在前，最新的在后），符合模型上下文要求

#### 2. 压缩判断逻辑问题修复
- **现象**: 即使 Token 数超标，如果消息条数未超标，也不会触发压缩
- **原因**: 判断条件逻辑错误，需同时满足两个条件才压缩
- **修复**: 将判断逻辑改为"消息数量超标 **或** Token 数量超标"即触发压缩

#### 3. 重要性覆盖问题修复
- **现象**: 用户手动指定的消息 `importance` 参数被系统默认值覆盖
- **修复**: 添加条件判断，仅当 `importance` 为 0（默认值）时才应用系统自动评分逻辑，保留用户手动设置的高优先级

#### 4. 正则提取 Bug 修复
- **现象**: `_extract_key_info` 无法正确提取文件名，例如输入"我创建了文件 test.py"，系统错误地提取为 ['创建了文']
- **原因**: 正则表达式 `r'创建[了]?\s*[文件|项目|模块]'` 缺少对文件名的捕获组
- **修复**: 更新了 `create_patterns` 和 `modify_patterns`，增加了对文件名的捕获组（如 `([a-zA-Z0-9_\-\./\\]+\.[a-zA-Z0-9]+)`），现在能正确提取文件名

#### 5. 工具调用原子性保护
- **现象**: 当对话历史过长触发 `max_tokens` 限制时，截断点可能发生在 Assistant 调用工具和工具返回结果之间，导致工具返回结果保留但调用消息被丢弃，造成发送给模型的上下文以 tool 消息开头，违反 LLM API 协议，引发 422 Invalid tool protocol 错误
- **修复**: 在 `get_context_for_model` 方法中加入原子性保护逻辑：
  - 软限制保护: 遍历消息时，如果即将因为 Token 超限停止，且当前上下文第一条消息是 tool 类型，系统会检查即将丢弃的消息是否是发起该调用的 assistant 消息，如是则强制包含
  - 安全清理: 在构建最终上下文前，移除以 tool 消息开头的孤儿工具消息

## [0.2.0] - 之前版本

### 特性
- 初始版本发布
