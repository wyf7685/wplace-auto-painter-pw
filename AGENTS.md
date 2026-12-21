# AGENTS.md

## 范围与命令

Python 3.15，入口 `main.py` → `app/__main__.py`。PySide6 GUI 在 `app/gui/`，Playwright 生命周期在 `app/browser/`，绘制在 `app/wplace/`，更新在 `app/update/`。仅源码运行支持 `--no-gui`；`--version` 不初始化 GUI 或运行时服务。

- 未经用户明确要求，禁止使用真实账号绘制或购买。站点 DOM、JS、API、坐标与时序变更须有针对性测试或实测依据。
- 保留本地数据与无关改动。不得提交凭据、浏览器配置、模板、下载块、暂存更新或 `data/`、`logs/`、`.local/`、`build/`、`dist/`、`release/`。

在仓库根目录运行：

```bash
uv sync
npm ci
uv run prek install
uv run main.py
uv run poe check
uv run poe build
uv run poe release package --bundle-dir dist/wplace-auto-painter --platform windows-x86_64 --output-dir release
```

- 单独检查用 `uv run poe lint` 或 `uv run poe test`；串行调试用 `uv run python -m pytest -q tests`。避免无关重构与全库格式化。
- `uv run python scripts/check_resolver.py` 匿名探活，不绘制或购买，报告写入 `data/resolver-check/run-*`。

## 代码约定

- 源码、注释和文档字符串用英文。GUI 文案同步 `zh_CN`、`en_US`、`lzh` 的键和占位符。仅应用户要求更新英文 `README.md`。
- 包 `__init__.py` 统一用显式 `__all__` 声明公共导出（不用 `X as X` 重导出），入口与汇总包用 `lazy from .<mod>` 延迟导出；跨包优先从顶层公开入口导入，同包内使用相对导入。
- 保留启动路径、重型三方库及较重/按需标准库（如 `asyncio`、`multiprocessing`、`subprocess`、`concurrent.futures`、`shutil`、`tempfile`、`tarfile`、`zipfile`、`urllib`、`email`）的 `lazy import`；轻量标准库及 Pydantic 模型构建链路直接用普通导入。纯类型用的重型或平台特有符号放 `TYPE_CHECKING`，隔离平台导入以满足 `ty` 全平台检查；依赖变更同步 `pyproject.toml` 与 `uv.lock`。
- 按职责和功能归属放置组件。位置合理、职责清晰的小模块优于持续膨胀的大模块，不为减少文件数而合并独立组件。
- 复用现有模型和异常，结构化数据用 Pydantic v2。可能接收凭据（含嵌套输入）的校验入口模型须设置 `hide_input_in_errors=True`，防止校验错误暴露凭据。其他模型不强制设置。
- 日志用 `app.log.logger` 或 `logger_wrapper`，保留 traceback 和 `diagnose=False`，转义不可信 markup，禁止泄露凭据。

## 配置与模板

- **单实例独占 `data/`**。GUI 与无头入口不并发共享目录，不保证外部修改后的可用性。仍须保护实例内并发、受支持版本迁移及写入失败时的数据一致性。
- `GlobalConfig`、`UsersConfig` 分别管理 `global.json`、`users.json`，独立加载、缓存和保存。改模型，不改生成的 `.global.schema.json`、`.users.schema.json`。
- `app/config_storage.py` 用同目录临时文件原子替换，提交后才更新缓存。全局保存清除日志级别和代理缓存；用户保存与凭据刷新共用 `users_lock`。刷新须核对预期凭据并保留无关字段。
- v0.3.x 从 `config.json` 只补齐缺失分区。旧图复制成功后再切换引用，保留共享关系、原图和旧配置供回退。仅在启动时、用户配置有效且引用均已迁移后清理孤立 UUID 图片，保护旧配置引用。
- 新图用规范小写 UUIDv4 作为 `file_id`，不可覆盖；`alias` 只供显示。先校验全部用户和图片，再发布新图、提交用户配置。仅在确认配置未替换时回滚本次创建且归属明确的文件。
- 模板使用 `bot7685-ext` 字节接口。选区 `(x, y, width, height)` 与模板取交集，无重叠则拒绝；预览、diff 和绘制共用裁剪。末坐标偏移 `(width - 1, height - 1)`；`WplacePixelCoords` 不可变，原点校验不限制内部偏移。

## GUI 与保存

- 从 `app.i18n` 导入 `tr` 和 `tr_lazy`。立即展示的文案用 `tr()`；跨语言切换保留或由后台任务传递的可翻译消息用 `tr_lazy()` 创建 `LocalizedText`，展示时调用 `.resolve()`。嵌套字段名也用 `tr_lazy()`；数字和已脱敏的外部错误详情按原值传入。
- 全局配置提交成功或有效重载后同步语言。常驻组件在 `retranslate()` 中按当前状态重新设置文案，不重载草稿、不重新校验、不重置进度。测试通过 `lang.set_language()` 切换并恢复原语言；配置测试可用 `isolated_lang`。
- 需要响应主题变化的组件遵循 `app.gui.theme.ThemeAware` 结构化协议（只读 `destroyed` 信号和 `_apply_theme(self, theme: ThemeContext, /) -> None`），无需显式继承。相关状态和子控件初始化后调用一次 `bind_theme(self)`，由绑定层立即应用主题、在 Fluent 样式刷新完成后更新并在销毁时解绑。组件不自行订阅主题信号；仅需重绘时参数命名为 `_theme` 并调用 `self.update()`。
- 共享语义色集中在 `app/gui/theme/colors.py`，从 `app.gui.theme` 导入 `colors` 后通过模块命名空间引用。当前主题用 `theme.color(colors.TEXT_MUTED)` 解析，组件局部值用 `theme.choose(light, dark)`，双主题标签用 `set_label_color(label, colors.TEXT_MUTED)`。
- 公共控件、对话框及重译协议从 `app.gui.widgets` 导入，领域组件留在对应功能包。`widgets` 可依赖 `theme`，两者均不依赖 GUI 功能包。Qt 网络代理适配归入 `app/gui/update/proxy.py`。
- `app/gui/config/` 根目录保留会话、校验和持久化逻辑，不依赖 Qt。字段描述和编解码归入 `fields/`，表单、适配器和字段错误反馈归入 `forms/`，模板预览与选区交互归入 `template/`，编辑器横幅和导航归入 `editor/`。
- 共享模型不依赖 GUI。用 `Annotated` 声明编辑语义，`model_proxy()` 与 `model_field()` 注册模型字段。`_template_source` 是非持久化选择器；`template.file_id` 由导入器维护。
- 基础类型推导 `FieldKind`，显式声明优先；重复声明或无法推导时报字段路径。覆盖率、类型、路径与选项对齐由 `tests/config/test_field_metadata.py` 验证。字段文案用 `config.fields.<path>.<label|help|placeholder>`，用户路径以 `users` 开头，省略下标。
- `ConfigEditSession` 按稳定用户 key 保留原始草稿。切换用户、判脏不解析输入；`draft_default` 仅用于新用户，区分未指定与 `None`。错误按模型路径定位，重命名或删除不清除无关问题。
- 可空文本字段将空白输入转为 `None`。共享模型拒绝空 token 和不安全文件名，保留非空 cookie。购买目标 `None` 表示不限量，零表示停止容量购买；保留未激活分支草稿。
- 分区可独立保存、重载，读取失败只锁定对应分区。`all` 只处理脏分区；`start` 校验两区并要求至少一名用户，只写脏分区。先提交用户再提交全局，部分成功按 `saved_scopes` 更新基线。
- 绘制及停止期间锁定账户增删、标识和凭据，此时保存用户配置须合并最新已提交凭据。任务和配置后台操作结束后再同步到草稿与控件。
- `ConfigurationActions` 串行协调操作，加载或保存时拒绝冲突请求。启动必须通过校验；退出或安装更新时可保存、丢弃或取消。保存失败或取消则中止。`request_save()` 即使拒绝也要发出 `save_finished` 并通知回调，不覆盖进行中的保存状态。
- Qt 控件可能同步发信号，先更新草稿再改控件。耗时工作移出主线程，worker 只通过信号通知 GUI。`Application` 管理单实例锁、运行时和日志桥；更新就绪表示 GUI 已进入事件循环。
- GUI 独立于 `GlobalConfig.log_level` 捕获 TRACE 及以上。只传不可变 `LogEntry`，不保留异常或原始 record。先订阅后重放，按跨 sink 重启单调递增的序列去重；清空时以 `LogBridge.latest_sequence()` 排除排队旧消息。
- 日志按整条过滤和淘汰，按文本块限制历史；清空含隐藏记录，关闭自动滚动时重过滤保留位置。

## 浏览器与绘制

- 用 AnyIO 编排，`asyncio` 用于事件循环、Playwright 回调、镜像探测及安装子进程。通过 `app/browser/manager.py` 的上下文管理器访问 Playwright。明确资源归属，必要清理用 shield；安装取消或超时须回收进程树和管道，保留取消语义。
- 每用户错峰启动独立 painter，新上下文首轮限量。单用户失败经 `on_user_failed` 上报，不中断其他用户；全部结束后任一失败则 `run_painter()` 返回 `False`，GUI 进入 `error`。
- 原子认领颜色，冲突跳过，`finally` 释放。保留选区回退；绘制或购买成功后清除用户信息缓存。受阻时禁止忙等。
- 异常组取最晚的单调 `RetryableError.retry_at`，先关闭上下文再等待。可恢复错误不计失败；`PaintFinished` 优先于重试，其他 `ShouldQuit` 继续传播。
- `paint_input_mode` 同步 GUI、分发、翻译与测试。回溯只重复移动，计费与提交只算原始目标。购买在浏览器上下文内发起，不显式设置 `Content-Type`。
- 保持 `app/wplace/script_data.py`、`scripts/paint_btn.ts`、`app/wplace/resolver/browser.py` 接口校验与 `WplacePage` 消息一致。页面等待绘制入口，面板打开后等待提交桥；每个 payload 只提交一次，以 `submit-success` 判定批次完成。修改脚本后运行 `uv run poe build-paint-script`，同步提交 `app/assets/js/paint_btn.js`。`uv run poe check` 包含脚本类型检查和编译。

## Resolver 与缓存

- 不依赖压缩符号名。`resolve_js()` 按 painter、worker、season 顺序返回模块引用及最新数字补丁版本，站点脚本执行前同步写入两个补丁版本标记。
- 依赖图抓取与模块契约校验复用同一匿名发现页，各限时 30 s，超时先关闭上下文。校验仅动态导入并检查类型，不调用站点函数；解析、源块缺失、导出或类型不符抛 `ResolveFailed`，导入、传输与 HTTP 失败共享冷却元数据，不缓存异常。冷却期跳过发现、下载与校验，到期并发只刷新一次。
- 分块遇 401/403/429 或 `Retry-After` 立即延期，支持秒数及带时区的 HTTP 日期。普通失败延迟 1 s 重新入队，最多重试 3 次，不阻塞就绪任务。耗尽后网络错误保留末次原因并延期，其他错误传播。取消不重试、不退避。
- 已完成的 ETag 写入用 shield；元数据失败记录 traceback，不改变下载或取消结果。按发现的块名分别清理元数据和过期脚本，禁止用 ETag key 拼接删除路径。

## 更新与发布

- CI 只发布 `master` 可达的 `v<project-version>` 标签。版本源为 `pyproject.toml`；发布与包清单须匹配版本、标签、提交、平台、可执行文件和协议要求。
- `UPDATER_PROTOCOL` / `build_info.json` 表示客户端能力（2）。`[tool.wplace.update]` 的 `min_upgrade_version` 是直接升级下限，`required_updater_protocol` 是清单要求。v0.3.x 保持 `0.2.0` / `1`；v0.4.0 起至少 `0.3.0` / `2`。错过窗口的协议 1 用户需手动安装 v0.3.x。
- `build-manifest` 用完整历史和祖先标签的静态声明，逐次选取资产可用、已发布且扩大覆盖范围的最高稳定版本。到 `0.2.0` 的路径断裂则阻止发布。发布工具需 `gh`、`GH_TOKEN`；`publish-release` 另需 `curl`，仅复用草稿，全部资产验证后发布。
- 仅冻结构建自更新。每次安装一跳，复核目标清单、协议与资产；索引异常不得回退到 latest。检查更新不迁移数据。目标为 v0.4.0 及以上时，在保存或丢弃后、启动 helper 前只读检查配置拆分和 UUIDv4 迁移是否完成。
- 校验下载大小及 SHA-256。拒绝路径穿越、绝对路径、非法分隔符、链接、不支持的格式及过度膨胀；tar 仅允许目录和普通文件。
- `app/update_helper.py` 独立构建，仅用标准库。只替换清单管理的顶层条目，保留 `data/`、`logs/` 和非受管文件。激活前备份，启动或就绪失败则回滚。

## 验证与交付

- 代码改动先跑相关测试，再跑 `uv run poe check`；文档改动核对实现与命令。同步调用方、模型、翻译、测试和打包元数据。
- 更新器用 `tests/update/test_update.py` 覆盖成功、回滚及恶意输入。GUI 验证实际界面，状态逻辑可用离屏 Qt。新增 Qt 特性或图片格式时检查 `build.spec` 的平台裁剪；打包改动验证 `uv run poe build-all` 和产物 `--version`。
- 提交用 Conventional Commits，中文简述。
