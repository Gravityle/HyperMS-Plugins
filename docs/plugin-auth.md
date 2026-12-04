# 插件认证合同（密码 v1 / 扫码 v2）

2026-11-19 新增 QR 认证 v2，见文末；本节历史验收记录和主体说明针对密码认证 v1。

2026-10-23。通用认证候选已通过完整回归和同镜像隔离验收，可冻结；按本轮要求未部署。当前 NAS 仍为 `current18`；认证切片需要显式升级至 `current20`。历史设计见 [提案](plugin-auth-proposal.md)，实施边界见 [切片记录](../refactor/PLUGIN_AUTH_SLICE.md)。

## 支持范围与包格式

认证是导入 `resource_source` 的可选 facet，不增加插件主分类。无认证插件继续使用 `format_version=1`，不得给 v1 追加 auth。认证包使用 `format_version=2`：顶层恰为 `format_version`、`entrypoint`、`plugin`、`descriptors`、`auth`；auth 不能为空。`type_contract_version=1` 不因此升级。包静态声明、Python 类声明和运行时声明必须一致。

```json
{"auth_contract_version":1,"requirement":"required","credential_scope":"user","methods":[{"id":"account","kind":"password_form","label":"账号登录"}],"supports_refresh":false,"supports_remote_logout":false}
```

`requirement` 只允许 `optional` 或 `required`；不使用认证时省略整个 facet，不能填 `none`。只允许一个 `password_form` 方法，id 匹配 `[a-z][a-z0-9_-]{0,31}`，label 为 1–64 个无控制字符的字符。字段集合严格校验。认证 v1 不支持二维码、浏览器授权、浏览器 Cookie 导入、refresh 或远端退出；二维码和远端撤销使用文末的认证 v2。

## 插件实现

- `auth_provider_for(method_id)` 返回认证 provider，其 `async authenticate(*, username, password)` 实现平台登录协议。
- 认证结果必须恰为 `{'credentials': {...}, 'expires_at': None或Unix秒整数}`。credentials 为 1–16 个字符串键值，键匹配 `[A-Za-z][A-Za-z0-9_-]{0,63}`，值 1–16384 字符，JSON 总长度不超过 65536 字节。到期时间必须在未来且不超过 253402300799。
- `resource_provider_for_authenticated(source_key, context)` 接收不可变 `PluginAuthContext`：`credential_ref`、只读 `credentials`、`expires_at`。optional 无有效会话时收到空 credentials 与空引用；插件自行实现公开搜索。required 则在调用 provider 前拒绝。
- 搜索确认上游凭据过期时抛出 `PluginAuthenticationExpired()`；不要通过异常传递上游响应或秘密。插件上游 `AppError(..., 401)` 也映射为插件认证过期。

平台 URL、参数、请求头、登录响应解析均在插件内；宿主不包含目标站认证协议。导入检查不等于代码沙箱：插件为同进程可信 Python，可访问进程能力，必须先审查代码。合同和输出过滤只提供逻辑隔离，无法防止恶意插件自行泄密。

## 用户归属与保存

认证档案按插件与当前 HMS 管理员隔离；仅有效管理员会话能管理和使用自己的已认证档案。插件启停与内容类型校验仍独立执行。optional 来源在无认证会话时走匿名上下文，required 来源无有效认证会话时在调用前拒绝。

必须主动勾选“保存加密会话凭据供后续搜索使用（不保存密码）”才能开始；当前没有不保存会话的登录模式。密码只用于这次调用，不进入普通配置、认证表或公开状态，提交后清空表单。宿主拒绝密码命名字段及键或值包含提交密码的凭据。会话凭据由独立密钥加密，purpose 绑定插件、实例、用户、档案、用户版本、generation 和凭据引用。公开引用不是授权令牌。

## HTTP 与状态

所有接口位于 `/api/v1/plugins/{plugin_id}/auth`，要求当前 HMS 管理员会话，不接受查询参数。成功为 `{"success":true,"data":...}`。

| 方法/相对路径 | 输入 | 返回 |
|---|---|---|
| GET 空路径 | 无 | 当前本地状态 |
| POST `/sessions` | `method_id`、严格布尔 `save_session:true` | 短期 session |
| POST `/sessions/{id}/submit` | `username`、`password` | 当前本地状态 |
| DELETE `/sessions/{id}` | 无 | 取消后的 session |
| DELETE 空路径 | 无 | 清除本地凭据后的状态 |

账号长度 1–320（不能只有空白或带控制字符），密码 1–1024；请求不接受额外字段。公开状态恰为 `state`、`credential_ref`、`expires_at`、`session`；不会公开用户名、原始凭据或上游消息。state 为 `logged_out/authenticated/expired/disabled`。session 为 `id/state/expires_at`，状态包括 `pending/running/authenticated/failed/cancelled/expired`。

短期 session 有效期 120 秒，认证调用超时 15 秒，开始登录间隔至少 5 秒。同一档案有未过期活动 session 时拒绝重复开始；session 还绑定发起它的 HMS 登录会话。开始新登录会清除先前认证并推进 generation。取消、退出、配置变更、启停及包生命周期变化会使旧调用不能发布凭据；返回结果前重新核对用户、配置、实例、generation 与 session 状态。退出只清除本地保存状态，不调用远端注销。

| 错误 | 含义 |
|---|---|
| 401 `AuthenticationError` | HMS 宿主会话失效；可以触发 HMS 重新登录 |
| 409 `PluginAuthenticationRequired` | 插件缺少会话或上游会话过期；不退出 HMS |
| 409 `PluginAuthenticationError` | 插件登录失败、状态冲突等安全错误 |
| 504 `PluginAuthenticationError` | 登录超时 |
| 503 `PluginAuthenticationUnknown` | 提交或后续读取结果不确定；重新读取状态，禁止直接自动重交密码 |
| 403 / 404 / 429 | 权限或停用 / 不存在或会话不归属当前主体 / 频率限制 |

客户端断开会取消待完成调用；取消不等于撤回已经提交的数据库事务。commit 异常后宿主只按本次精确凭据引用进行确认，无法确认时报告 unknown。前端失败后读取本地状态，不自动重试密码；卸载、取消及切换采用代次隔离，忽略晚到结果。读取状态只读本地，不测试远端有效性。

## 搜索发布与秘密反射

搜索前、provider 返回后、公开投影前及聚合发布前复核认证和宿主权限。并发退出、配置修改或凭据代次变化时丢弃旧结果。上游异常统一映射为受控消息。对最终公开投影递归检查当前凭据字符串（包括 URL、字典键和分页信息）；命中则拒绝整个响应。该保守子串规则可能误拒绝短凭据，也不能检测所有编码、拆分或变换后的泄露，不能作为沙箱保证。

## 数据库与部署边界

新增 `hms_plugin_auth_profiles`、`hms_plugin_auth_sessions` 两表，固定 `current18 → current20`；应用启动不自动迁移已有 current18。使用 [显式升级工具](../../scripts/verify_plugin_auth_schema.py) 对明确目标先 `--dry-run`，停止全部服务和其他写入者，分别备份数据库与独立凭据密钥，再凭检查 fingerprint 加 `--apply --offline --expected-fingerprint` 执行。备份数据库不能替代密钥备份；不要在已有密文时生成替代密钥。PostgreSQL 使用显式 `--postgres-dsn-env` 和 `--schema`，凭据不放命令行。

升级后的回退必须恢复一致的18表数据库备份和匹配的原密钥，配合原镜像、原STRM挂载与配置。旧18表版本镜像不能直接启动20表库，不以删除认证表代替恢复。本轮没有对现有NAS服务执行备份、升级、替换或实际回退。

PostgreSQL catalog 已捕获并冻结；同一候选镜像的 PostgreSQL schema 升级8项、PostgreSQL 认证 HTTP 及既有无认证插件生命周期共5组隔离验证通过。完整后端6683项、前端763项及类型检查/构建通过，证据见 验收回执（本地档案 `acceptance.json`）。这些结果不等于已有 NAS 数据库完成升级；本轮明确保留 NAS 现版。目标站具体认证提交协议和独立客户端响应格式未确认。用户手工登录后可见电影/tv 搜索和种子、网盘、115 分页，只能证明页面能力，不能证明站点插件已实现。

可执行合成示例见 [plugin_auth_demo](examples/plugin_auth_demo/README.md)。

## QR 认证合同 v2（独立插件可选）

包仍使用 `format_version=2`，将顶层及入口类的 `auth.auth_contract_version` 设为 `2`。仅用于 `resource_source`，只声明一个 `qr_code` 方法；`supports_refresh=false`，`supports_remote_logout` 为布尔值。v1 的单 `password_form` 合同保持不变。扫码和密码处理属于插件，宿主仅负责私有会话、二维码图片、状态与加密持久化。

```json
{"auth_contract_version":2,"requirement":"required","credential_scope":"user","methods":[{"id":"qr","kind":"qr_code","label":"扫码授权"}],"supports_refresh":false,"supports_remote_logout":true}
```

`auth_provider_for(method_id)` 返回短期提供者：

- `async begin()` 返回 `{"uri": "扫码内容", "expires_at": Unix秒}`，过期时间应在未来、且不超过宿主 120 秒尝试期限。宿主本地生成 PNG，不把内容提交给第三方二维码服务。
- `async wait()` 等待扫码完成，成功返回与 v1 相同的 `credentials/expires_at`；需要两步密码时抛出 `PluginSecondFactorRequired`。
- `async password(password)` 完成同一连接的两步验证；错误密码抛出 `PluginSecondFactorInvalid`，用户可手动重试。不得在返回凭据中保存提交的密码。
- `async close(revoke=bool)` 必须释放连接；`revoke=True` 时清除尚未提交给宿主的远端授权。已成功保存或提交结果暂时无法确认时，宿主仅断开连接。
- `async logout(context)` 在声明远端撤销能力时必需。撤销失败抛异常；宿主仍清除本地会话，并以 `remote_revoked=false` 明确告知客户端。

限流可抛出 `PluginAuthenticationRateLimited`；搜索中失效仍使用 `PluginAuthenticationExpired`。插件专有 SDK 由独立插件的安装说明管理，不加入 HMS 默认依赖。

在已有 `POST /auth/sessions` 上开始 QR 认证，响应含 `phase`、`qr_image`、`qr_expires_at`；新增 `GET /auth/sessions/{id}` 轮询和 `POST /auth/sessions/{id}/password`（JSON 只含 `password`）提交两步密码。接口完整前缀为 `/api/v1/plugins/{plugin_id}`。原 `DELETE /auth/sessions/{id}` 取消，`DELETE /auth` 清除并按声明撤销远端会话。轮询只能由发起该尝试的 HMS 会话访问，成功持久化前重新检查账号、插件配置、世代、期限和启用状态。取消、超时、关闭应用均会释放客户端；进程重启后未完成尝试不能恢复。

敏感配置可声明 `encrypted_config_fields`。平台适配器执行认证或搜索时，宿主才解密并构造运行实例；元数据、公开配置及状态读取不解密。配置保存仍会使已有认证失效。
