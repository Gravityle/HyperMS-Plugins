# HyperMS Plugin SDK v1 与核心宿主基础设施规范

**适用范围**：全部 `plugins/`、`extensions/` 及管理员导入的外部 ZIP / GitHub 插件包（要求 `manifest.json` 中 `plugin.sdk_version = 1`）。外部包打包、认证与 GitHub 清单规则见 [外部插件包规范](plugin-packages.md)。

## 1. 模块导入约束（AST 强制门禁）

- 插件代码（含 `plugin.py` 与可选 `modules/*.py`）**只能**通过 `hms.sdk.v1` 及 `hms.sdk.v1.*` 访问宿主能力，禁止直接导入 `hms.database`、`hms.plugins.*`、`hms.drives.*`、`hms.media_servers.*` 或使用 `from hms.sdk.v1.* import *`。
- `hms.sdk.v1` 采用惰性导入设计：导入根模块或子模块不会连带初始化重型核心服务或其它插件目录。

### 领域外观子模块

| 子模块 | 核心导出 | 用途 |
|---|---|---|
| `hms.sdk.v1.errors` | `AppError`, `PluginError`, `TransferAlreadyReceived`, `OfflineCookieExpired`, `OrganizeRejected`, `PluginSecondFactorRequired` | 标准错误与业务异常契约 |
| `hms.sdk.v1.auth` | `PluginAuthContext`, `is_envelope` | 认证上下文与密文信封识别 |
| `hms.sdk.v1.discovery` | `select_filter` | 海报发现筛选辅助 |
| `hms.sdk.v1.metadata` | `MetadataItem` | 元数据条目结构 |
| `hms.sdk.v1.resources` | `ResourceCandidate` | 资源检索候选项结构 |
| `hms.sdk.v1.drives` | `DriveNode`, `NumericIdMapper`, `global_numeric_mapper`, `RecognitionMatch`, `playback_user_agent`, `rebuild_share_playback_context` | 网盘通用浏览/识别/播放上下文 |
| `hms.sdk.v1.media_servers` | `validate_base_url`, `close_resource`, `parse_json_payload` | 媒体服务器 URL 校验与响应解析 |
| `hms.sdk.v1.messaging` | `sanitize_error_text`, `rich_text_fallback`, `clean_str`, `validate_http_url`, `open_http_client`, `compose_message`, `read_notification_state`, `decrypt_optional_secret`, `resolve_effective_proxy_url` | 消息接入公共 HTTP/代理与通知助手 |
| `hms.sdk.v1.bot` | `BOT_COMMANDS_METADATA`, `strip_bot_mentions`, `BotInteractionEngine`, `BotReply`, `BoundedDeduplicator` | 机器人命令与交互引擎 |

### P2.5 核心宿主基础设施子模块

| 子模块 | 核心导出 | 用途 |
|---|---|---|
| `hms.sdk.v1.context` | `PluginContext`, `HOST_SERVICE_CAPABILITIES` | 注入插件的作用域宿主服务总句柄 |
| `hms.sdk.v1.fs` | `PluginFileStore`, `PluginFileInfo` | 配额受控的文件与缓存沙箱（含路径穿越/符号链接拦截与 `os.replace` 原子写） |
| `hms.sdk.v1.storage` | `PluginKVStore`, `PluginSecretStore`, `read_scoped_setting`, `write_scoped_setting` | 命名空间 JSON KV 与 `CredentialVault` 加密密文存储 |
| `hms.sdk.v1.http` | `PluginHttpClient`, `PluginHttpPolicy`, `validate_plugin_http_url` | 带代理继承、SSRF 内网屏蔽与流式字节上限的 HTTP 客户端 |
| `hms.sdk.v1.scheduler` | `PluginJobSpec`, `validate_plugin_job_specs` | 插件声明式定时任务描述符 |
| `hms.sdk.v1.concurrency` | `TokenBucketRateLimiter`, `BoundedTTLCache`, `ScopedLockManager` | 令牌桶限流、有界 TTL/LRU 缓存、异步/线程命名锁 |
| `hms.sdk.v1.events` | `PluginEventBus`, `ScopedEventClient`, `EventMessage` | `plugin.<id>.*` 命名空间事件发布/通配订阅总线 |
| `hms.sdk.v1.notify` | `PluginNotifier` | 带令牌桶限流（默认每分钟 10 条）的通知分发代理 |
| `hms.sdk.v1.tasks` | `PluginTaskManager`, `CancellationToken` | 受并发上限约束的后台协程与停用协同取消 |
| `hms.sdk.v1.logging` | `PluginLogger` | 脱敏日志与有界审计环形缓冲区（`hms.plugin.<id>.audit_v1`） |

## 2. 按能力声明鉴权的宿主服务（`host_*`）

插件可在 `manifest.json` 的 `plugin.capabilities` 与入口类静态 `capabilities` 中按需声明以下可选宿主能力（**未声明即拒绝：访问 `PluginContext` 对应属性将抛出 HTTP 403 `PermissionDeniedError`**）：

| 能力声明 | 访问属性 | 宿主隔离边界与默认配额 |
|---|---|---|
| `host_fs` | `ctx.fs`, `ctx.cache_dir` | 严格限制在 `HMS_PLUGIN_DATA_ROOT/<id>` 与 `HMS_PLUGIN_CACHE_ROOT/<id>`；惰性建目录；拒绝绝对路径、`..` 与符号链接；默认数据单文件 ≤ 10 MiB / 总计 ≤ 64 MiB / 512 文件，缓存总计 ≤ 128 MiB / 1024 文件 |
| `host_storage` | `ctx.kv`, `ctx.secrets` | `hms.plugin.<id>.kv.*`（默认 128 键、64 KiB/值、`cas_update`）与 `hms.plugin.<id>.secret.*`（`CredentialVault` 加密存储、默认 32 键） |
| `host_http` | `ctx.http` | 默认继承宿主有效代理、流式上限 5 MiB（超出返回 413）、错误脱敏、可选 `block_private_hosts` SSRF 防护与 `allowed_hosts` 域名白名单 |
| `host_scheduler` | `scheduled_jobs` + `run_scheduled_job` | 须同时实现两项方法（双向静态校验）；支持 `minutes`/`hours`/`days`（最小间隔 ≥ 60 秒、单插件最多 8 个任务、单次执行超时 5–600 秒、连续失败 1–20 次自动暂停熔断） |
| `host_notify` | `ctx.notify` | 自动附加 `[<plugin_id>]` 前缀、超限返回 429，委托宿主 `NotificationDispatcher` 投递 |
| `host_events` | `ctx.events` | 仅允许发布 `plugin.<id>.*` 主题（越界 403）；停用时自动按插件退订；单订阅回调异常不阻塞其它订阅方 |
| `host_tasks` | `ctx.tasks` | 上限 8 个并发后台任务；停用或升级时自动 `cancel_all()` 并激活 `CancellationToken` |

`ctx.logger`、`ctx.cache`、`ctx.concurrency` 始终对已启用插件开放。

## 3. 插件生命周期与诊断接口

- 入口类可按需实现以下宿主生命周期钩子（`def` 或 `async def` 均可，由 `PluginHostRuntime` 托管，`proxy_type` 在保持描述符读取不执行上传代码的前提下按 `_host_facets` 惰性转发）：
  1. `set_context(self, ctx: PluginContext)`：实例化或激活时注入作用域上下文。
  2. `on_enable(self, ctx: PluginContext)`：安装启用或服务启动激活后调用。
  3. `scheduled_jobs(self) -> tuple[PluginJobSpec, ...]` / `run_scheduled_job(self, job_id: str, ctx: PluginContext)`：声明与执行插件定时任务（对应任务 ID 形式为 `plugin:<id>:<job_id>`）。
  4. `on_disable(self)`：停用、热升级切换或服务关闭前调用，同时触发任务注销、事件退订与后台任务取消。
- **管理诊断与调度接口**：
  - `GET /api/v1/plugins/{plugin_id}/host-status`：查看插件激活状态、声明的 `host_*` 能力、磁盘文件/缓存占用、KV/密文/审计键数量、活跃后台任务数、事件订阅数与托管定时任务列表。
  - 启用 `host_scheduler` 的任务自动并入 `GET /api/v1/scheduler/status`、`PUT /api/v1/scheduler/config` 与 `POST /api/v1/scheduler/jobs/{job_id}/run` 统一管控。
- **卸载零残留契约**：调用 `DELETE /api/v1/plugins/{plugin_id}` 后，宿主自动停用实例、清理 `HMS_PLUGIN_DATA_ROOT/<id>` 与 `HMS_PLUGIN_CACHE_ROOT/<id>` 目录并精准清除 `AppSetting` 下 `hms.plugin.<id>.*`（绝不误删下划线兄弟插件或宿主系统配置）。

## 4. 零内置部署（Zero-Builtin Mode）

- 生产镜像（`Dockerfile` `AS runtime`）默认设置 `HMS_ZERO_BUILTIN_PLUGINS=true` 与 `HMS_STAGING_PLUGIN_DIR=/var/cache/hyperms/staging-plugins`，不打包仓库 `plugins/` 与 `extensions/` 源码目录。
- 管理员在网页或通过接口安装暂存/上传/GitHub 导入的插件包时，包内代码消费端到端由 `hms.sdk.v1` 与 `PluginHostRuntime` 驱动，与本地 `plugins/` 在场时行为一致。
