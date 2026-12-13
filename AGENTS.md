# AGENTS.md

## 项目与范围

Python 3.15 应用：用 Playwright 驱动真实浏览器自动绘制 WPlace 像素画，PySide6 提供 GUI，另有 `--no-gui` 无头入口。依赖见 `pyproject.toml`（AnyIO、Pydantic v2、[`bot7685-ext`](https://github.com/wyf7685/bot7685-ext)）。

- 入口 `main.py` → `app/__main__.py`；绘制与页面自动化在 `app/wplace/`，GUI 在 `app/gui/`，浏览器生命周期在 `app/browser/`，更新在 `app/update/`。
- 保持现有模块边界，避免无关重构。
- 站点 DOM、压缩 JS、API、坐标投影、时序与反爬行为是外部契约：改动需要针对性测试或实测证据。
- 禁止用真实账号绘制或购买，除非用户明确要求。
- `data/`、`logs/`、`.local/`、`build/`、`dist/`、`release/` 是运行时或生成数据，不提交；不提交凭据、浏览器配置、模板、下载块或暂存更新；保留用户本地数据与无关改动。

## 命令

在仓库根目录用 `uv` 运行：

```bash
uv sync
uv run prek install
uv run main.py
uv run main.py --no-gui
uv run main.py --version
uv run python scripts/check_resolver.py
uv run poe lint
uv run poe test
uv run poe check
uv run poe build
uv run poe release package --bundle-dir dist/wplace-auto-painter --platform windows-x86_64 --output-dir release
```

- 串行调试：`uv run python -m pytest -q tests`。
- `scripts/check_resolver.py` 匿名探活 resolver，产物写入 `data/resolver-check/run-*`，从不绘制或购买。
- 仅在应用修复时运行 `uv run ruff check --fix .` 或 `uv run ruff format .`，避免无关格式化。

## 代码与数据约定

- 标识符、注释、文档字符串和源码文本用英文；GUI 文本用 `tr()`，`zh_CN` 与 `en_US` 的 key 同步。`README.md` 用英文，且只在用户明确要求时更新。
- `ty` 按全平台检查（`ty.toml`），平台相关导入必须隔离。
- 复用现有模型、异常与生命周期辅助函数；持久化或外部结构化数据用 Pydantic v2。
- 应用日志用 `app.log.logger` / `logger_wrapper`：保留 traceback 与上下文，转义不可信的 Loguru markup，不泄露凭据；保留配置 `hide_input_in_errors=True` 与日志 `diagnose=False`。
- 保留保护启动顺序与首帧性能的 lazy import；`--version` 不得初始化 GUI 或运行时服务；耗时工作不得放在 Qt 主线程。
- `data/.config.schema.json` 由 `Config` 生成，改模型而不是改产物；依赖元数据变化时同时更新 `pyproject.toml` 与 `uv.lock`。

## 运行时契约

### 并发与绘制

- 异步编排用 AnyIO；仅 Playwright 回调、事件循环标识和必须绑定循环的原语用 `asyncio`。浏览器、上下文、页面、任务组与后台操作都需要明确的所有者和清理路径，必要的异步清理要 shield 取消。
- 只通过 `app/browser/manager.py` 的公开上下文管理器访问 Playwright，按事件循环的归属、使用计数与空闲关停都依赖它。
- `setup_paint()` 为每个用户启动一个 painter 并错峰启动；新浏览器上下文的第一个周期只画一小批，用来吸收 Cloudflare 的首次提交挑战。
- 单用户失败只结束该用户的循环并通过 `on_user_failed` 单独上报，其他用户继续；全部循环结束后，只要任一用户失败，`run_painter()` 返回 `False`，GUI 运行时状态为 `error`（`tests/test_paint_input.py` 已固化）。
- 颜色认领必须原子且非阻塞：已被占用的颜色直接跳过，成功、异常、取消都在 `finally` 中释放。绘制或购买后使缓存的用户信息失效。
- 保留选区回退；重试与受阻周期都要有最小等待，空转或受阻的周期不得忙等。
- `paint_input_mode`、GUI 选项、分发表、翻译与测试必须同步。回溯路径可以重复经过像素，但计费与提交只使用原始目标像素。
- `Painter.paint_pixels` 的 `script_data`、`app/assets/js/paint_btn.js` 与 `WplacePage` 的 console 主题必须同步；批次完成以 `submit-success` 为准，单条成功响应不算。
- `resolve_js()` 返回有序的 painter、worker、season 模块引用和最新的数字 markdown 补丁版本；版本通过 `script_data` 传入，注入脚本在任何站点脚本前同步写入 `last_seen_patch_version` 与 `last_shown_patch_version`。
- `WplacePage.create()` 等待绘制入口；`PaintPanel.open()` 打开面板后等待提交桥。桥绑定到可见的面板提交控件，展开/收起布局复用同一节点，每个页面 payload 一个提交守卫；图标式 Close 查找限定在绘制面板或已打开的 modal 内。
- `.local/paint_btn.ts` 与 `app/assets/js/paint_btn.js` 必须同步，用 `npx esbuild .local/paint_btn.ts --bundle --minify --outfile=app/assets/js/paint_btn.js` 重新生成。
- 区分处理 token 过期、策略拦截、挑战、验证、账号超时与一般失败；购买在浏览器上下文内发起，且不显式设置 `Content-Type`（见 `tests/test_purchase.py`）。
- resolver 解析的是不稳定的压缩产物，不得假设符号名稳定。
- 绘制重试使用单调的 `RetryableError.retry_at` 截止时间：跨异常组保留最新截止时间，等待前先关闭用户上下文。可恢复错误不得判用户失败；`PaintFinished` 优先于可恢复错误，其他 `ShouldQuit` 异常继续传播。
- resolver 共享冷却元数据而非异常：到期前跳过发现与下载，并发调用只刷新一次。支持 `Retry-After` 秒数或带时区的 HTTP 日期；HTTP 401/403/429 及携带 `Retry-After` 的 HTTP 错误立即延期，其他传输/HTTP 失败在有界重试后延期。发现阶段的传输/HTTP 失败共享冷却，解析失败与空依赖图抛 `ResolveFailed`，取消不得产生退避。
- 依赖图求值（含抓取与响应体读取）限时 30 s，报告超时前先关闭发现上下文。
- 分块重试不得阻塞已就绪的下载：普通失败延迟 1 s 重新入队，最多 3 次；耗尽重试的传输/HTTP 错误仍可恢复并以最后一次失败为 cause，其他错误直接传播；取消不重试；已完成 ETag 的持久化要 shield。
- ETag 元数据可丢弃：读取、校验、序列化或写入失败时带 traceback 警告，但不改变下载结果与取消语义；成功下载重建失效元数据；元数据与过期的 `*/*.js` 分别按发现的 chunk 名清理，不得用 ETag key 作为删除路径。

### 模板、配置与 GUI

- 模板处理走 `bot7685-ext` 字节接口；选区为 `(x, y, width, height)`，裁剪到模板边界，无重叠即拒绝；绘制坐标、diff 像素与预览必须使用同一裁剪。
- WPlace 坐标端点包含式：末坐标是原点偏移 `(width - 1, height - 1)`。`WplacePixelCoords` 不可变；校验配置原点时不得限制内部偏移算术。
- `Config.load()` 有缓存；保存只走原子的 `Config.save()`，它会同步配置、日志级别与代理缓存。
- 公共字段类型、`FieldKind`、`FieldMetadata` 定义在 `app/schemas/fields.py`；编辑语义用共享模型字段上的 `Annotated` 声明，共享模型不得依赖 GUI。`app/gui/config/fields/registry.py` 只用 `model_proxy()` 声明分组与顺序，`model_field()` 从模型编译 `FieldSpec`；模型、适配器、序列化、两种语言与测试保持同步。
- 基础类型自动推导 kind：`bool`、`int`、`int | None`、`str` / `str | None`、纯字符串 `Literal` 分别对应 `BOOL`、`INT`、`OPTIONAL_INT`、`TEXT`、`ENUM`；`FieldMetadata.kind=None` 表示推导，显式 `FieldKind` 或 `FieldMetadata.kind` 优先。`MULTILINE`、`SOURCE`、`COORDS`、`AREA`、`COLORS`、`PURCHASE` 等编辑方式须显式声明；无法推导时报含字段路径的错误，不回退为文本框；同一字段重复声明编辑元数据报错。
- `FieldMetadata.draft_default` 用内置 `sentinel()` 创建的 `DRAFT_DEFAULT_UNSET` 区分未指定与显式 `None`；必填字段须提供创建草稿默认值，且不改变模型必填性、持久化值或 JSON Schema。字段覆盖率、kind 与模型类型的兼容性、路径唯一性与选项标签对齐由 `tests/test_field_metadata.py` 保证，不在运行时重复检查。
- 可空文本字段接受 `None` 草稿；空白输入规范化为 `None`，修剪策略来自 `FieldMetadata.trim`。凭据与模板 ID 仍在共享模型中校验（GUI 与无头同路径）：拒绝空 token 与不安全文件名（所有平台），保留非空 cookie 值。
- `ConfigEditSession` 持有原始草稿与稳定的用户 key：切换用户和检查脏状态时保留非法输入，不解析、不改控件。既有用户缺失的必填字段保持为空，只有新用户获得创建默认值。
- 校验问题经规范化的模型相对路径映射到本地化消息与出错的子控件；重命名或删除用户只刷新重复标识问题，不清除无关错误与草稿。
- 字段文本 key 为 `config.fields.<config-path>.<label|help|placeholder>`；用户路径以 `users` 开头、保留嵌套段、省略列表下标。两种语言都必须有 label；可选文本走语言回退，不暴露缺失 key。
- 购买目标经 GUI 保存/重载保留 `None` 与零：只有空目标变成 `None`（不限量），零表示停止容量购买；保留未激活购买分支的草稿。
- 保存前校验全部用户与图片再暂存；提交失败恢复模板，回滚失败保留备份。GUI 拥有保存线程；启动、退出与安装更新都要等待保存成功或明确丢弃。保存失败与被取消的确认会阻止操作；损坏的配置文件在成功重载前保持只读。
- 任何 `request_save()` 结果（含 busy/读取错误拒绝）都发出 `save_finished` 并调用回调；拒绝按 `show_message` 提示，且不覆盖进行中保存的状态。
- Qt 列表与选择变化可能同步发信号：改控件前先保存模型/草稿状态。worker 通过信号与 GUI 通信，不得直接改控件。
- GUI 日志独立于 `Config.log_level` 捕获 TRACE 及以上；通过 Qt 信号传递不可变 `LogEntry`，保留 ANSI 文本与数字级别；GUI 历史不保留 Loguru record 或异常对象。
- GUI 日志记录携带每桥单调递增的序列号；在 GUI 线程用 `LogBridge.connect_receiver()` 先订阅后重放，缓冲区快照加锁，查看器按序列号去重；sink 重启后序列继续。
- 清空日志时以 `LogBridge.latest_sequence()` 为 cutoff 并拒绝更早的排队记录；真实水位线提供者经 `MainWindow` 传给 `AnsiLogViewer`，只凭最后消费的事件覆盖不到排队中的 Qt 投递。
- 查看器按最低级别整条过滤；历史预算按文本块计数，淘汰完整记录，最新超大记录保留在文档上限内；清空日志同时丢弃可见与隐藏历史；关闭自动滚动后重过滤必须保持滚动位置。

### 更新与发布

- 发布/包版本、tag、commit、平台、可执行文件名与 updater 协议必须一致。`pyproject.toml` 是版本源；tag 必须是 `v<project-version>` 且提交可从 `master` 到达。
- CI 只在推送版本标签时发布。`[tool.wplace.update]` 的 `min_upgrade_version` 是允许直接升级的最低来源版本（含）；移除迁移逻辑时同步提高下限。v0.3.x 支持从 0.2.0 升级，v0.4.0 起下限至少为 0.3.0。
- `UPDATER_PROTOCOL` / `build_info.json` 表示客户端能力（2）；`required_updater_protocol` 写入发布和包清单的 `updater_protocol`，表示最低安装要求。v0.3.x 保持要求 1，v0.4.0 起至少要求 2，阻止旧客户端跳过迁移。错过窗口的协议 1 用户需手动安装 v0.3.x。
- `build-manifest` 需要完整 Git 历史和标签、`gh` 与 `GH_TOKEN`。仅读取祖先标签的静态声明，选择已发布、资产可用且能扩大覆盖范围的最高稳定版本写入 `compatible_releases`；到 0.2.0 的路径断裂时阻止发布。
- 每次只安装一跳，按目标标签复核实际清单、协议及资产；索引异常不得回退到 latest。离开 v0.3.x 前在保存或丢弃后、启动 helper 前只读检查磁盘上的配置拆分与 UUIDv4 迁移；未完成时允许窗口内修复更新。检查更新不得触发迁移。
- 下载必须校验大小与 SHA-256；解压必须拒绝路径穿越、绝对路径、非法分隔符、链接、非文件 tar 条目、不支持的格式与过度膨胀。
- 包 manifest 只管理顶层应用条目，不包含 `data` / `logs` 或非受管条目；激活前备份，启动或就绪检查失败则回滚。
- `app/update_helper.py` 独立构建，不得导入主应用或第三方库；自更新仅在冻结构建可用；协议或 schema 不兼容时审阅 `UPDATER_PROTOCOL`。
- 使用 `uv run poe release` 发布：`publish-release` 需要 `gh`、`curl` 与 `GH_TOKEN`，复用草稿、拒绝已发布版本，并在每个 asset 通过校验后才发布。
- 发布包为 onedir 布局；Windows 与 Linux 构建会裁剪 Qt 模块、插件与翻译；引入 Qt 特性或图片格式时检查 `build.spec` 的平台排除列表。

## 验证与交付

- 代码改动先跑最相关的测试，再跑 `uv run poe check`；文档改动核对对应的代码与命令。
- updater 改动需要 `tests/test_update.py` 覆盖成功、回滚与恶意输入；GUI 改动需要实际界面验证（状态逻辑可用离屏 Qt）；打包改动需要 `poe build-all` 测试构建，外加打包后的 `--version` 测试。
- 同步受影响的调用方、模型、GUI、翻译、测试与打包元数据。提交信息用 Conventional Commits，中文简述。
