# 插件内容类型、资源类型与首页搜索上下文

现行状态：这些声明、安装校验和首页类型规则已包含于 NAS source `deployment-fingerprint-omitted`，原 f574/fa7 动态验收及后续正式回归证据见[现行映射](../refactor/CURRENT_MIGRATION_MAP.md)。本轮核对合同，不改变类型语义。本文替代旧海报手动绑定的执行规则；历史绑定只保留备份读取。

## 三个独立概念

| 字段 | 作用 | 示例 |
|---|---|---|
| `kind` | 插件主分类 | `poster_source`、`resource_source`、`drive_adapter`、`downloader_adapter` |
| `content_types` / 条目 `content_type` | 内容领域；插件自己映射网站标签 | `video` 影视、`anime` 动漫、`music` 音乐、`novel` 小说、`book` 非小说图书 |
| `resource_types` / 结果 `resource_type` | 资源来源的输出格式、处理插件的接收格式、具体结果的实际格式 | `115`、`quark`、`baidu`、`magnet`、`ed2k`、`torrent`、`nzb`、`http_direct` |

元数据的 `media_type` 仍使用 movie、tv、music_album、music_track、book、book_volume、book_chapter。它描述实体结构，不会被核心自动转换为内容领域。账号 ID、操作权限和能力 catalog 也各自独立。

资源类型 ID 可扩展，匹配 `[a-z0-9][a-z0-9_-]{0,63}`。核心不按域名或协议写死分支；`resource_kind` 仅区分交互语义：`share`（可浏览目录的网盘分享）与 `deliverable`（含 `magnet`、`ed2k`、`.torrent`、`.nzb`、直链等可推送下载的载荷）。前端与核心均依据插件动态返回的 `action_offers` 渲染动作、选择处理器实例并通过 `/api/v1/resource-actions/execute` 与 `DeliveryPayload`（`uri` / `blob`）完成跨插件无硬编码投递。

## 静态声明与安装边界

新插件使用完整声明，例如资源来源：

```python
version = '1.0.0'
type_contract_version = 1
content_types = ('video', 'anime')
resource_types = ('115', 'magnet')
capabilities = ('resource_search',)
```

所有插件都声明 `content_types`。资源来源及网盘/下载器必须提供非空 `resource_types`；其他主分类使用空列表。资源来源声明输出类型，网盘/下载器声明接收类型。`capabilities` 只列出实现的接口；操作能否执行仍由原能力 catalog、安装启停、账号、权限和当前请求共同决定。

静态校验位于 `backend/hms/plugins/manifest.py`。它读取已审核目录中的类属性，不调用构造器或属性描述符来验证声明。检查 ID、显示名称、主分类、版本、配置字段、权限声明、类型列表、角色和接口方法的一致性。错误只报告字段位置及修复提示，不反射配置值。

当前能力接口包括 recommendation/image_request、resource_search、metadata_search、drive_read/drive_login、link_recognition、linked_share_read、owned_file_resource、media_server_connection。比如海报插件必须实现 sources/provider_for/resource_request，元数据 facet 必须成对实现 metadata_sources/metadata_provider_for。

整个 catalog 先通过静态校验，才允许初始化安装记录。随后，仅对已审核的插件构造运行时 descriptor，在持久写入前验证来源所有权、类型子集、独立权限及同类来源 key 唯一性；失败不留下半安装或半启用状态。配置/安装变更锁定当前 catalog 记录后检查合并命名空间，跨事务范围按各次冻结验收记录判断，不因这份合同而额外承诺并发行为。

现有安装、恢复和启用入口复用同一校验。当前另有[可信外部 v1 包导入](plugin-packages.md)与[离线检查/打包](plugin-package-tools.md)：导入静态检查和显式安装执行是两个阶段，离线通过不保证运行兼容，更不构成沙箱。根开发目录中的 format2 认证与 format3 浏览器候选尚未部署，不能当作当前外部包能力。

老插件真正缺少全部新类型字段时标记 `type_contract_version=0`：内容默认 `video`，资源输出/接收类型标为未知。显式 null、空内容列表或部分新字段不走兼容默认。未知资源声明不能用于生产搜索的类型证明，应先补齐审核后的声明。

## 首页卡片和自动匹配

插件推荐条目可提供一个明确的 `content_type`。核心只接受规范单值且属于当前插件/来源声明的类型。

- 明确合法值：仅搜索该类型。
- 字段真正不存在：按首页插件全部 `content_types` 并集匹配；一个来源只搜索一次。
- null、空字符串、数组、未知值、歧义或越界：该卡片没有可用搜索上下文，不扩大范围，也不弹出类型选择器。

核心从实际分发的推荐响应签发 `search_context`，同时返回 `search_content_types` 和安全错误说明。证明绑定当前用户、会话、授权版本、plugin/source/item、类型选择及配置指纹，有效期 15 分钟；实例重启或配置变化后需刷新首页。插件返回的自制 proof 被忽略。签名是本次范围证明，不是权限授予。

```http
GET /api/v1/homepage/resource-context?source_key=...&search_context=...
GET /api/v1/homepage/resource-search?source_key=...&search_context=...&keyword=...
```

两条 GET 都必须提供服务端证明。允许编辑搜索词，不接受客户端任意改内容类型。来源按类型交集、已安装、启用、配置及用户权限自动匹配，不读取历史 binding 决定执行范围。没有匹配来源时停止，不回退到无关类型。

响应返回 `matched_count`、`search_content_types`、`unmatched_content_types`、可访问 `sources` 或 `available_source_keys`；旧 `bound_count` 仅为 matched_count 的兼容别名。计数不授予访问权限，未授权来源身份不回显。

保留各源 none/page/cursor 的独立分页、显式逐源续页、并发上限 3、总预算 25 秒、取消后清理。调用前、每次 await 后及最终聚合前重验会话、权限、插件状态、声明和配置。已完成来源若在等待其它来源时变更配置，其旧结果也会被丢弃。没有全局页码或伪造的全局总量。

## 具体结果必须有识别证据

生产搜索使用 `ResourceTypeEvidenceContext`，对每条候选调用现有纯链接识别适配器。识别必须得到一个无歧义实际类型，且属于该来源的输出声明；候选显式 claim 只能约束识别结果，不能替代证据。未知 HTTP、冲突身份、超出声明的类型拒绝，不能用 `cloud_type_hint` 补成可信结果。

结果新增 `resource_type`、`resource_recognition`、`processing_candidates`。前者是单值实际类型；后两者记录适配器证据及全部候选，不包含内部 content key 或秘密，候选一律 `execution_supported=false`、`actions=[]`。只有声明接收该类型的网盘/下载器识别 facet 才形成声明已匹配的处理候选；仅识别的平台仍可说明格式，但不提供执行能力。

来源 opaque `resource_key`、公开 ID、source/plugin 身份及旧 hint/兼容字段继续保留。相同 opaque key 若映射到不同识别内容，拒绝结果而不错误合并。规范 URL 来自适配器，核心不引入平台解析分支，也不选择账号、不触发转存、下载或离线任务。

直接调用纯 `project_candidates/search_projection` 且不提供 evidence context 仍是旧的未验证兼容投影；生产搜索服务强制提供证据，开发示例应展示这一差别。

## 旧绑定与设置界面

旧 `poster_plugin_resource_bindings` 和 `homepage_resource_bindings` 原样保留。管理员的 `GET /homepage/resource-bindings` 仅供备份核对；不迁移、不删除、不参与新路由。插件更新中显式出现 `resource_bindings`（包括 null 或 []）固定拒绝，且不顺带保存其他配置；旧 `source_bindings` 同样拒绝。

界面沿用旧布局和 CSS，插件弹窗显示只读内容类型及输出/接收资源类型，不再提供绑定复选框。登录/扫码仍在插件设置，网盘管理负责已登录账号。HEAD 默认关闭，视频技术信息缓存不属于本片。
