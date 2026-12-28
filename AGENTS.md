# AGENTS.md

## 范围与验证

- Python 3.15。根目录执行 `uv sync`、`npm ci`、`uv run prek install`；开发用 `uv run poe dev`。先跑相关测试，再跑 `uv run poe check`。避免无关重构与全库格式化。
- 未经用户明确要求，禁止使用真实账号绘制或购买。站点 DOM、JS、API、坐标或时序变更须有针对性测试或实测依据。`uv run poe check-resolver` 仅匿名探活。
- 保留本地数据与无关改动。不得提交凭据、浏览器配置、模板、下载块、暂存更新或 `data/`、`logs/`、`.local/`、`build/`、`dist/`、`release/`。提交用 Conventional Commits，中文简述。
- **限时活动**：圣诞集卡在活动结束后的首个版本从 `master` 完整移除，包含入口、调度分支、配置、界面、脚本、翻译、测试及本条约定。保留用户本地数据和通用绘制能力。

## 代码与启动

- 源码、注释、文档字符串用英文。GUI 文案同步 `zh_CN`、`en_US`、`lzh` 的键和占位符。仅应用户要求更新英文 `README.md`。
- 按职责拆分模块。同包用相对导入，跨包优先走公开入口。`__init__.py` 用显式 `__all__`，入口及汇总包用 `lazy from`，不用 `X as X`。
- 启动路径、重型依赖和按需标准库延迟导入；轻量标准库及 Pydantic 模型构建链路直接导入。纯类型重型或平台符号放 `TYPE_CHECKING`，保持 `ty` 全平台通过。依赖变更同步 `pyproject.toml` 和 `uv.lock`。
- 复用模型和异常，结构化数据用 Pydantic v2。可能接收凭据（含嵌套输入）的入口模型设 `hide_input_in_errors=True`。日志用 `app.log.logger`，保留 traceback 和 `diagnose=False`，转义不可信 markup，禁止泄露凭据或签名 URL。账号任务用 `logger.contextualize(user_id=...)`，页面回调沿用 `UserContext` 绑定的 `user_logger()`。
- `main.py` → `app/__main__.py`：冻结进程先 `freeze_support()`。`--version` 不初始化运行时；仅源码支持 `--no-gui`。两条路径和 `app/bootstrap.py` 均不引入 Qt。
- 冻结构建单实例独占 `data/`。`Application.run()` 锁前只创建根目录；长期 `QLockFile` 获取失败不读配置，区分锁冲突与目录错误。锁内初始化日志、迁移、schema 和语言，后台任务与写入结束后释放，异常也须释放。源码开发入口由开发者保证互斥。

## 配置与模板

- `GlobalConfig`、`UsersConfig` 独立加载、缓存和保存。改模型，不改生成的 schema。`app/config/storage.py` 同目录临时文件原子替换后才更新缓存。全局保存清除日志级别和代理缓存；用户保存与凭据刷新共用 `users_lock`，刷新须核对预期凭据并保留无关字段。
- v0.3.x 从 `config.json` 只补缺失分区。旧图复制成功后再切换引用，保留共享关系、原图和旧配置。仅启动时在用户配置有效、引用迁移完成后清理孤立 UUID 图片，保护旧配置引用。
- 新图 `file_id` 用小写 UUIDv4，不覆盖；`alias` 仅显示。全部用户和图片校验后再发布新图、提交配置。仅确认配置未替换时回滚本次创建且归属明确的文件。
- 模板用 `bot7685-ext` 字节接口。预览、diff、绘制共用选区与模板的交集，空交集拒绝。末坐标偏移 `(width - 1, height - 1)`；`WplacePixelCoords` 不可变，原点校验不限制内部偏移。
- 模型不依赖 GUI。字段用 `Annotated`、`model_proxy()`、`model_field()`；显式 `FieldKind` 优先，重复或无法推导时报路径。`_template_source` 不持久化，`template.file_id` 由导入器维护。文案键 `config.fields.<path>.<label|help|placeholder>`，用户路径以 `users` 开头且省略下标。
- `ConfigEditSession` 按稳定 key 保留原始草稿和未激活分支，切换、判脏不解析。`draft_default` 仅用于新用户，区分未指定与 `None`。错误按模型路径定位。可空文本空白转 `None`，拒绝空 token 和不安全文件名，保留非空 cookie。容量目标 `None` 不限，零停止购买。
- 分区独立保存和重载，读取失败只锁对应分区。`all` 只处理脏分区；`start` 校验两区并要求至少一名用户。只写脏分区，先用户后全局，部分成功按 `saved_scopes` 更新基线。运行及停止期间锁定账号增删、标识和凭据；保存时合并最新凭据，后台操作结束后再同步草稿和控件。

## GUI

- `ConfigurationActions` 串行协调操作。启动须通过校验；退出或安装可保存、丢弃或取消，保存失败或取消即中止。`request_save()` 被拒绝也须发出 `save_finished` 并通知回调，不覆盖在途状态。
- Qt 可能同步发信号，先更新草稿再改控件。耗时工作移出主线程，worker 仅通过信号通知 GUI。配置会话、校验和持久化独立于 Qt。验证实际界面，状态逻辑可用离屏 Qt。
- `app.i18n`：即时文案用 `tr()`，后台或跨语言保留的消息及嵌套字段名用 `tr_lazy()`，展示时 `.resolve()`。全局提交成功或有效重载后同步语言。`retranslate()` 不重载草稿、不重新校验、不重置进度。测试切换后恢复原语言。
- `ThemeAware` 组件初始化完成后调用一次 `bind_theme(self)`，不自行订阅。共享色用 `theme.color(colors.TEXT_MUTED)`，局部用 `theme.choose(light, dark)`，标签用 `set_label_color()`。`widgets` 可依赖 `theme`，两者不依赖功能包。
- GUI 独立捕获 TRACE 及以上，仅传不可变 `LogEntry`。先订阅后重放，按跨 sink 单调序列去重；清空含隐藏记录，以 `LogBridge.latest_sequence()` 排除排队旧消息。整条过滤和淘汰，按文本块限量，关闭自动滚动时重过滤保留位置。

## 浏览器与绘制

- AnyIO 编排，通过 `app/browser/manager.py` 上下文管理器访问 Playwright。必要清理用 shield；安装取消或超时回收进程树与管道，保留取消语义。
- `runner` 错峰启动并汇总，`UserSession` 管理账号上下文和单调截止时间，`Painter.run_cycle()` 执行一轮。新上下文首轮限量。账号失败经 `on_user_failed` 上报，不中断其他账号；任一失败最终返回 `False`，GUI 进入 `error`。
- 原子认领颜色，冲突跳过，`finally` 释放。保留选区回退，受阻不忙等。异常组取最晚 `RetryableError.retry_at`，先关上下文再等待，不计失败；`PaintFinished` 优先于重试，其他 `ShouldQuit` 上抛。
- `paint_input_mode` 同步 GUI、分发、翻译和测试。回溯只重复移动，计费与提交只算原始目标。购买从浏览器上下文发起，不显式设置 `Content-Type`。绘制或购买成功后清除用户信息缓存。
- 保持 `script_data.py`、`submit_bridge.ts`、resolver 契约与 `WplacePage` 消息一致。先等绘制入口，面板打开后等提交桥，每个 payload 仅提交一次，以 `submit-success` 判定完成。
- `scripts/browser/` 入口同步 `spec.json`。`app/assets/js/` 为生成目录，不手改、不提交。直接运行 Python 前用 `uv run poe build-browser-scripts`；脚本改动用 `uv run poe verify-browser-scripts`。

## Resolver

- 不依赖压缩符号名。`resolve_js()` 按 painter、worker、season 返回引用及最新数字补丁版本，站点脚本执行前写入两个版本标记。
- 依赖图抓取和契约校验复用匿名发现页，各限 30 s，超时先关上下文。仅动态导入并检查类型，不调用站点函数。解析、缺块或契约错误抛 `ResolveFailed`；导入、传输和 HTTP 失败共享冷却，不缓存异常。冷却期跳过全部步骤，到期并发只刷新一次。
- 401/403/429 或 `Retry-After` 立即延期，支持秒数和带时区 HTTP 日期。普通失败延迟 1 s 重新入队，最多重试 3 次，不阻塞就绪任务；耗尽后网络错误保留末次原因并延期，其他错误传播。取消不重试、不退避。
- 已完成的 ETag 写入用 shield，失败记录 traceback，不改变下载或取消结果。按发现的块名清理元数据和脚本，禁止用 ETag key 拼接删除路径。

## 更新与发布

- 仅冻结构建自更新。每次一跳，复核目标清单、协议与资产；升级路径异常不得跳到 latest。检查更新不迁移数据。目标 ≥ v0.4.0 时，保存或丢弃后、启动 helper 前只读检查配置拆分和 UUIDv4 迁移。
- 静默刷新失败保留目标，确认撤回后清理缓存和提示。阅读说明与下载目标一致，`applying` 锁定全部配置页，失败恢复。GUI 进入事件循环后才报告就绪。
- 增量匹配平台、版本与完整提交，Linux 主程序须有所有者执行位。区分 `index`、`payload`、`full` 进度。增量不可用仅回退一次到同目标完整包；取消、空间不足或本地写入失败不回退。失败或取消清理本次暂存。
- 校验大小、SHA-256、受管条目和包清单。拒绝路径穿越、绝对路径、非法分隔符、链接及过度膨胀；tar 仅接受目录和普通文件。`app/update_helper.py` 独立构建，仅用标准库。只替换受管顶层条目，保留 `data/`、`logs/` 和非受管文件。激活前备份，启动或就绪失败回滚。
- CI 只发布 `master` 可达的 `v<project-version>` 标签。以 `pyproject.toml` 为准，发布与包清单须匹配版本、标签、提交、平台、可执行文件和协议。客户端 `UPDATER_PROTOCOL` 为 2；清单升级下限/协议要求在 v0.3.x 为 `0.2.0`/`1`，v0.4.0 起至少 `0.3.0`/`2`。
- `uv run poe release` 需 `gh`、`GH_TOKEN`。`build-manifest` 依据完整历史和祖先标签静态声明，逐次选资产可用且扩大覆盖范围的最高已发布稳定版，到 `0.2.0` 路径断裂则阻止发布。增量基线独立判定。`publish-release` 另需 `curl`，仅复用草稿，资产验证后发布。
- 新增 Qt 特性或图片格式时检查 `build.spec` 平台裁剪；打包改动验证 `uv run poe build-all` 和产物 `--version`。
