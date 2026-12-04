# 公共规范

本轮本地整合验收完成：后端全量8260项、前端954项及类型/构建通过；16组实际桌面/390px流程、4项HTTP检查与独立12项异常清理检查通过。已取消的索引删除UI成功分支仍未验证。统一 schema34（历史本地阶段基线；现行主线已收敛至纯 PostgreSQL 17 架构），未部署NAS，组合PG/Linux/恢复仍未验。 见本轮整合回执（本地档案 `acceptance-final.json`）；封包完成以同目录completion-final.json为准。

本页现行合同对照[开发入口所选新本地整合候选](README.md#当前源码与候选适用范围)，统一 schema34，本轮本地验收完成。638/28及三独立历史包保持原证据；代码合入不表示23/24/25兄弟数据库可直接升级或合并。最后已有NAS22记录不代表本轮验证。

仅支持空库fresh34、精确28→34显式CREATE-only和current34重入；组合PG catalog未冻时启动拒绝。22历史链到28→34已通过本轮非空合成验证，Linux/恢复/NAS未验，本轮不部署。auth/browser/chroot/SPlayer、自动调度清理、云写不在范围。类型与可信format1包沿用原合同，format2/format3不因此支持。

分享STRM生成不绑定账号，播放由插件当前default鉴权，无default明确失败且无fallback；owned固定account_id与generation，不随默认账号变化。HEAD默认off。订阅手检不是拥有集证据，owned/missing/fulfilled保持null，不推断缺集或完成。

## HTTP 消费者入口与会话

以下对齐开发入口所选整合候选源码，不新增统一 API 或协议版本。HTTP 路径以实际 `/api/v1` 为准；媒体、文件、账号、插件和来源 ID 各自属于独立命名空间，详见[文件身份](media-file-selection.md)及[STRM 消费合同](stable-strm-http.md)。旧项目的整数媒体 ID、API Key 或 Cookie 不能直接作为新会话使用。

| 请求 | 当前行为 |
| --- | --- |
| `GET /api/v1/auth/status` | 未登录仍返回 200，`data.is_authenticated=false`；读取 `requires_auth/needs_setup` 与当前 `user/role`，不能把 200 当已登录 |
| `POST /api/v1/auth/login`，JSON `username/password` | 成功 200；`data` 只有 username/role，凭据通过 `Set-Cookie: hyperms_auth=…` 交付，没有 JSON access_token/refresh_token |
| 已认证 API | 读取 `hyperms_auth` Cookie，或 `Authorization: Bearer <同一不透明会话值>`；识别到非空 Bearer 段时优先于 Cookie，失效 Bearer 不回退有效 Cookie |
| `POST /api/v1/auth/logout` | 撤销本次所选会话并清除 Cookie；成功响应有 success/message，没有 data；不会自动撤销所有稳定 STRM |

Cookie 为 HttpOnly、SameSite=Lax、Path=/，Secure 由部署配置决定。会话值不是 JWT，服务端仅保存其摘要；客户端不解析其中的用户、角色或到期字段。`Settings.session_seconds` 默认 30 天，读请求不延长会话，无独立 refresh 接口；到期或撤销后重新登录。账号停用、auth_version 不匹配同样使会话失效。登录成功不保证插件或网盘已连接，平台登录也不授予 HMS 权限。

带 Origin 的 API 写请求必须匹配请求的 scheme/host/port，否则 403；原生客户端也须使用正常会话，不借省略 Origin 绕过权限。API 响应 `Cache-Control: no-store`。一般成功响应为 `{success:true,data:…}`，但 logout、health 等有各自形状，不能强制所有成功响应都有 data。

### 错误信封按接口识别

| 情形 | HTTP 与 JSON |
| --- | --- |
| `AppError` 业务失败 | 对应状态码；`{"success":false,"error":"安全说明","error_type":"类型"}`，以状态码及 error_type 分支，不匹配中文消息 |
| 普通 FastAPI/Pydantic 输入校验，如 login 缺字段 | 422；`{"detail":[{"loc":…,"msg":…,"type":…}]}`，不含原始 input；不等同业务错误信封 |
| 稳定引用/服务端导出/owned 路由严格输入失败 | 路由将校验失败归一成 400 / ValidationError；不是全站统一 400 |
| 默认 `/s/{secret}` HEAD | 405、Allow: GET、空正文，不应尝试 JSON 解码 |
| 成功 `/s/{secret}` GET | 302、Location，不是 API JSON，也不是视频正文 |

具体 404/409/503 与重试边界见[稳定 STRM](stable-strm-http.md)。框架的未匹配路由/方法也不能假定一定有 AppError 信封；不要把 HTML、空正文或未知错误形状解析成成功空列表。

### 分页与能力不能从一个接口推导到全部接口

资源源 descriptor 明确 none/page/cursor；对应 envelope 和 `total_kind=returned/exact/estimate` 的规则见下文[通用资源分页 DTO](#通用资源分页-dto)。不能为 none 增加虚构 next_cursor，也不能把 returned 总数当远端完整总数。网盘 browse 返回完整当前层而无分页 envelope；当前层的完整性不等于整盘递归扫描完成。

播放引用与导出历史使用 limit/offset，但字段、排序和权限并不相同，见[引用列表](stable-strm-http.md#列表与分页)和[导出历史](server-strm-export.md#批量导出与历史列表2026-10-21)。不要添加未返回的 total_kind 或将所有列表混成一种 DTO。

插件 `kind`、声明 `capabilities`、媒体 `media_type`、内容领域 `content_types` 和资源格式 `resource_types` 是五个不同概念；实际可执行能力还受 descriptor/catalog、安装启停、配置、当前账号和权限共同限制。没有新增全局能力协商接口。读取已存在的插件/来源/网盘 descriptor 及专用 configuration 接口；`health.version` 不是能力协商版本，health 中静态字段不替代这些接口或具体调用的授权结论。

首页条目明确 content_type 时匹配该类型；字段缺失时使用**插件声明的类型并集**，不缩成分类声明、不为每个分类另选搜索源；null/空值/非法类型不能当缺失处理。按类型匹配仅决定候选来源范围，不授予访问权限。声明支持 magnet/115 也不等于实现离线下载、转存或特定播放器协议。

## Core 与插件的责任

| 责任 | HMS core | 插件/适配器 |
| --- | --- | --- |
| 加载与状态 | 显式 reviewed catalog、数据库启停/删除记录、source 路由 | 稳定 `id`、单一 `kind`、metadata、无副作用构造器 |
| 平台协议 | 不解析某平台私有响应 | 固定目标、参数/headers、响应大小/时间限制、严格解析和字段白名单 |
| 访问权限 | HMS 会话、管理员检查、全局能力和网盘逐账号授权；网盘调用前后撤权复核 | 不绕过 core；不自行推断管理员，不把平台登录当 HMS 授权 |
| 凭据 | 115 账号/扫码 token 独立加密保存，密钥管理，generation | 只在一次受授权调用内使用 core 传入的凭据，不输出或自行落盘 |
| 推荐 | DTO 校验、添加插件及图片传输信息、用户可见状态 | 推荐数据、source/filter 描述、平台分页、本地过滤说明、图片策略 |
| 资源搜索 | 权限、关键词基础校验、调用、通用 identity 去重与公开投影 | URI 解析、规范身份、筛选与排序；只返回候选，不访问分享内容 |
| 纯链接识别 | 通用URI边界、能力注册分发、严格DTO、歧义与handler聚合；API读取生命周期状态 | 网盘/下载器显式拥有分享、magnet、ED2K格式与规范身份；主动调用共享协议工具，纯函数无I/O |
| 只读元数据 | 来源授权、预算、DTO与身份复核 | 显式metadata facet、平台搜索/详情与typed映射，不写库 |
| 网盘 | account_id 解析、默认账号、限流、版本复核、公开 envelope | 单次目录完整性、DriveNode、status、目录 item、平台扫码协议 |

扩展的 `__init__(config)`、metadata、`validate_config` 必须快速、确定且不联网；registry 会重复构造实例，不能假定单例、启动钩子或全局登录状态。元数据不是可信代码沙箱；所有内置 Python 都具有应用进程权限，必须先审查。

纯识别不构造已登录适配器、PluginRegistry或SDK，不访问凭据/账号/网络；共享语法工具不独立注册为核心协议识别器。RecognitionProvider/RecognitionMatch及状态/handler完整合同见[适配器纯链接识别](link-recognizers.md)。当前P115声明三种格式，其它10盘仅轻量识别，所有execution_supported=False、actions=[]、remote_status=not_checked。停用或卸载保留识别及管理员显式本地保存，并明确标记状态；不代表可执行远端动作。

## 标识、metadata 与 config

`Plugin`（本地档案 `contracts.py`） 的真实属性为 `id: str`、`name: str`、`kind: str`、`config_fields: tuple[dict, ...]`。构造器不是 Protocol 的成员，但 registry 实际调用 `PluginClass(deepcopy(record.config))`，所以类必须接受位置参数 `config: dict`。内置类也接受 `None` 便于直接测试。

- `id` 不超过数据库的 64 字符；drive descriptor 的 key 不超过 `drive_type` 的 32 字符。新扩展使用稳定、唯一的 ASCII slug；元数据 catalog 会检测重复 source key；现有系统不提供重命名迁移。
- 所有 source key 必须全局唯一且稳定。descriptor 的 `plugin_id` 必须是所属插件 `id`，不要用展示名或平台用户 ID 当 source key。
- `kind` 是单个字符串。已执行的种类见类型文档；常量中出现不等于已经有 executor。
- `config_fields` 是字段描述 tuple，不是 JSON Schema，不支持任意对象树、动态执行表达式或 manifest。

当前 UI/registry 使用的字段形状：

```python
config_fields = (
    {"key": "api_url", "label": "API 地址", "type": "text", "default": "", "sensitive": False},
    {"key": "api_key", "label": "API Key", "type": "password", "sensitive": True},
)
```

`key/label/type` 是描述字段所需信息；`default`、`sensitive` 可省略，`help`可选静态说明由配置表单关联显示。公开配置输入值只有 `str`；显式声明加密的字段在内部持久化为core envelope，不能由客户端提交。registry 更新只接收声明过的 key，每值最多 512 字符，拒绝控制字符和 DEL 后再 `.strip()`；超过插件自身更小限制也应失败。`default` 是描述/UI 信息，registry 不自动将它写入数据库或用作实际配置默认值：未保存的公开值为 `""`，实际运行默认由构造器/validator 实现。

`validate_config(config)` 是可选的静态校验惯例，并非 `Plugin` Protocol 的方法。registry 在修改持久状态前校验合并后的完整 config，失败必须保持 config 和 enabled 原值。返回/异常不得反射输入值。声明 `sensitive=True` 时，非空公开值显示为 `"********"`；更新传回该掩码保留原值，`""` 清空值。**掩码不是加密**：未声明加密的普通插件 config 仍在数据库 JSON 中；TMDB API Key 使用此路径。Emby显式声明 `encrypted_config_fields=('api_key',)`，由core加密、purpose绑定并控制解密生命周期，见[媒体服务器合同](media-server-connections.md)。网盘 Cookie 必须走 core 的独立凭据保存，不能塞进插件 config。

registry 的统一公开 metadata：

```python
{
    "id": "example-poster", "name": "Synthetic recommendations", "kind": "poster_source",
    "enabled": True, "builtin": True, "config_fields": [], "config": {},
    "sources": [], "resource_sources": [], "drive_adapters": [], "metadata_sources": [],
}
```

原有三个 descriptor 数组只由对应 `kind` 填充；`metadata_sources` 则由明确的可选 facet 提供，独立元数据插件使用scraper，TMDB保留poster_source；可安装列表还增加 `installed: bool`。`media_server_capabilities`从静态媒体服务catalog派生connection/libraries/counts/library_item_count（仅Emby），非media_server为空，kind不暗授全部能力；metadata不创建reader或解密。内置目录与测试注入的catalog为 `builtin=True`；导入包为 `builtin=False`，其installed/enabled仍各自表达当前状态。

registry 首次为 catalog 中缺记录的类创建 enabled=True/deleted=False/config={}；停用保留 config 并让调用403，删除标记 tombstone、停用并清空 config，后续 registry 构造不会自动复活；恢复安装仅切回 installed/enabled，已清空的 config 不恢复。删除不移除磁盘 Python 代码。构造 registry 可以初始化记录，所以不能在无写入预期的读取中随意实例化 registry 探测能力。

插件管理按功能分组；同一插件提供海报与元数据时显示在两个组，状态和设置仍绑定同一plugin_id。字段由各插件设置弹窗编辑，敏感掩码/草稿/失败规则见[设置界面合同](plugin-settings-ui.md)。首页卡片由core签发search_context，按明确内容类型或缺字段时插件类型并集自动匹配授权来源；见[插件类型与搜索上下文](plugin-types.md)。旧绑定只读保留，写入拒绝，类型匹配不授予权限。全局搜索继续独立鉴权。

## 推荐 DTO 与图片策略

`RecommendationProvider`（本地档案 `contracts.py`） 返回普通 `dict`，没有独立 envelope TypedDict。必须完整返回下面六项，类型是约定，不要依赖 HTTP 层的宽松转换：

| 字段 | 类型 | 是否必须 | 语义 |
| --- | --- | --- | --- |
| `source_key` | `str` | 是 | 绑定 source key |
| `source_name` | `str` | 是 | 展示名称 |
| `page` | `int` | 是 | 从 1 开始；HTTP 最终使用请求页码 |
| `total` | `int >= 0` | 是 | 上游总量；未知可为 0，不能伪称返回数量是全量 |
| `has_more` | `bool` | 是 | 按上游分页证据决定 |
| `items` | `list[dict]` | 是 | 由真实 `DiscoveryCard` 校验 |

`DiscoveryCard`（本地档案 `main.py`） 精确字段与默认如下；只有 `external_id` 和 `title` 无默认、必须提供。发布适配器还应始终提供真实 `source_key`、明确 `media_type`，避免依赖容错。

| 字段 | 类型 | 默认 |
| --- | --- | --- |
| `external_id`, `title` | `str` | 必填 |
| `source_key`, `tmdb_id`, `media_type` | `str` | `""` |
| `poster_url`, `backdrop_url`, `original_title`, `overview` | `str` | `""` |
| `year` | `int \| None` | `None` |
| `rating` | `float \| None` | `None` |
| `genres` | `list[str]` | 新空列表 |
| `in_emby`, `in_jiyingshi`, `in_feiniu` | `bool` | `False` |
| `emby_episode_count`, `jiyingshi_episode_count`, `feiniu_episode_count`, `aired_episode_count` | `int \| None` | `None` |
| `plugin_id`, `poster_fallback_url` | `str` | `""` |
| `poster_headers` | `dict[str, str]` | 新空字典 |
| `poster_transport` | `str` | `"direct"` |

core 在内置路由中补充 `plugin_id`、`poster_headers`、`poster_transport` 和允许时的 `poster_fallback_url`。适配器不应伪造这些授权结果，也不应填写未经查询的库命中信息。最小卡片例子：`{"external_id": "synthetic-1", "title": "Synthetic movie", "source_key": "example-weekly", "media_type": "movie"}`。

`resource_request(url: str) -> dict` 只描述经过精确校验的公开图片请求：

```python
{"url": "https://posters.example.invalid/film-1.png",
 "headers": {}, "mode": "direct", "allowed_hosts": ("posters.example.invalid",),
 "allow_web_fallback": False}
```

`url: str`、`mode: str` 为推荐传输所需，`headers: dict[str,str]` 推荐显式给出（core 默认 `{}`）。实际使用中的 `mode` 是 `direct` 或 `requires_headers`。允许 core 回退时必须明确 `allow_web_fallback is True`，并提供非空 `allowed_hosts: tuple[str,...]`。这不是任意 URL 代理授权。

core 的 `ResourceRequest`（本地档案 `resources.py`） 是 frozen dataclass：`url: str`、`allowed_hosts: tuple[str,...]` 必填，`headers: dict[str,str]` 默认新空字典。executor 独立检查 HTTPS/443、规范域名、DNS 所有地址均为公网、连接 IP 固定且 TLS SNI/Host 保持原域、无重定向；只允许公开 User-Agent/Referer/Accept/Accept-Language 头，禁止 Cookie、Authorization 等。当前回退限制：8 MiB、总时限 30 秒、DNS 5 秒、全局并发 4/每用户 2、identity 编码和受支持图片 MIME。流开始后的失败只能中断流，不能改写已经发送的 HTTP 状态。调用者必须关闭未消费或取消的流；core 响应使用 `Cache-Control: no-store`。

## 资源候选 DTO

`ResourceCandidate`（本地档案 `resource_sources.py`） 是 `@dataclass(slots=True)`，不是 JSON dict：

| 字段 | 类型 | 默认 |
| --- | --- | --- |
| `source_key`, `title`, `resource_url` | `str` | 必填 |
| `cloud_type_hint`, `size_text`, `published_at` | `str` | `""` |
| `source_item_id`, `source_user`, `source_instance` | `str` | `""` |
| `quality_hint` | `int` | `0` |
| `resource_kind`, `resource_key`, `share_code` | `str` | `""` |
| `has_access_code` | `bool` | `False` |

虽然构造器允许 `resource_key=""`，core 投影**拒绝空 identity**。每个候选必须由适配器先规范化成非空且稳定的 `resource_key`，匹配请求的 `source_key`，并明确 `resource_kind`（内置使用 `share`/`magnet`/`ed2k`）。identity 在**整个插件内**唯一；一个插件有多个 source 时应在 resource_key 中加 source_key 前缀，core 的 ID 算法不另外拼 source_key。仅填 source_item_id 不能替代身份。不要把存取码拼入日志、把 API Key 拼入候选 URL，或误把 `share_code` 当存取密码；内置 `share_code` 是分享 ID，密码保留在规范 URI。

`project_candidates(candidates, *, source_key, plugin_id, limit)` 接收 list，最多 2000 个，逐项检查 dataclass 类型、source key、非空 identity和所有公开文本字段的str类型，拒绝嵌套对象/列表；has_access_code须bool、quality_hint须int。按 `resource_key` 去重，同 identity 的较完整候选优先；质量比较顺序为非通用标题、含存取码、大小、日期、来源用户、标题长度、quality_hint。最终 ID 是 `sha256(plugin_id + NUL + resource_key)[:24]`，插件 identity 也隔离了不同插件。

投影返回字段：`id/source_key/plugin_id/title/resource_url/resource_kind/cloud_type_hint/size_text/published_at/source_item_id/source_user/source_instance/share_code` 均为字符串，另有 `resource_headers={}`、`expires_at=None`。这里不校验分享有效性、打开链接、保存资源、连接网盘、下载磁力或创建任务。

### 通用资源分页 DTO

`ResourceSearchPage`（本地档案 `resource_sources.py`） 为 `@dataclass(slots=True)`，不依赖任何平台 payload：

| 字段 | 类型 | 默认/约束 |
| --- | --- | --- |
| `items` | `list[ResourceCandidate]` | 必填 |
| `pagination` | `str` | `"none"`；允许 none/page/cursor，须匹配 descriptor |
| `total` | `int \| None` | `None`；非负；exact/estimate 必须提供 |
| `total_kind` | `str` | `"returned"`；允许 returned/exact/estimate |
| `has_more` | `bool` | `False` |
| `page` | `int \| None` | `None`；页式必须等于本次请求页（省略请求页则1） |
| `next_cursor` | `str \| None` | `None`；游标式有下一页时须提供非空的新 token |

无分页 descriptor 可返回旧 `list[ResourceCandidate]`，core 按无分页 page 对待；页式/游标式不得返回裸 list。`search_projection(result, *, source, plugin_id, limit, page=None, cursor=None)` 独立校验分页与候选、再生成公开 envelope。页式/游标式候选原始数量不能超过 limit；不能依赖投影截断后声称这一页完整。

- `pagination="none"`：has_more必须False、page/next_cursor必须None；公开 envelope 保持既有形状，无 has_more/page/next_cursor 键。盘搜使用 `total_kind="returned"`、`total=len(items)`，不伪称全量。
- `pagination="page"`：返回正确 page、真实 has_more，next_cursor 必须为 None；公开 envelope 加 has_more/page。
- `pagination="cursor"`：page 必须为 None；has_more=True 时 next_cursor 长度1–1024且不同于当前 cursor，结束时 next_cursor 必须 None；公开 envelope 加 has_more/next_cursor。游标是平台的不透明数据，不包含凭据，不解释其内部结构。
- `total_kind="returned"` 的公开 total 始终是投影后 len(items)；exact/estimate 的 total 为上游提供的数值，不得小于本次投影条数。只有平台能证明时才能标 exact；去重后的已返回条数不等于远端全量。
- descriptor 的 `supports_cloud_types: bool` 声明是否接受 cloud_types 筛选；缺省为True以兼容旧描述，存在时必须是bool。False 的来源收到此筛选须拒绝，不猜测类型、也不静默忽略。盘搜为 True，独立 records 示例为 False。

core 根据 descriptor 把 page/cursor 交给对应 provider，不解析 records/merged_by_type 或任何平台分页 token。新 provider 实现真实 Protocol 中的可选 page/cursor；无分页来源收到分页参数返回400，页式不接受 cursor、游标式不接受 page。

## 网盘 DTO、账号隔离与权限

`DriveNode`（本地档案 `contracts.py`） 是全部字段必填的 TypedDict，无默认值：

| 字段 | 类型 | 示例 |
| --- | --- | --- |
| `file_id` | `str` | `"7"` |
| `parent_id` | `str` | `"0"`，根目录自身为 `""` |
| `name` | `str` | `"Synthetic directory"` |
| `path` | `str` | `"/Synthetic directory"` |
| `is_dir` | `bool` | `True` |
| `size_bytes` | `int` | `0` |
| `modified_at` | `str \| None` | `None`，有值时 115 归一化为 UTC ISO 时间 |
| `is_video` | `bool` | `False` |

适配器节点不含账号、Cookie、下载 URL 或原始平台响应。core 添加 `account_id` 和 `drive_type`，browse 返回 `{"drive_type": str, "account_id": str, "parent_id": str, "items": list}`，item 返回扩充后的节点。API 当前对 `parent_id/item_id` 使用数字字符串（1–25 位）的查询校验，115 适配器更严格地拒绝非零 ID 的前导零。新增非数字 ID 平台需要先审查 core 路由兼容，不能声称现有接口自动支持。

`ReadDrive.validate_directory(directory_id: str) -> DriveNode` 要对根与非根都执行有限远端目录读取；它与可以本地合成根的item不同。目标配置API及双CAS见[账号级目录合同](transfer-directories.md)。

`ReadDrive.status() -> dict` 没有独立 TypedDict；core 只依据 `result.get("available")` 生成公开状态。因此必须返回可信 `available: bool`。115 适配器内部还提供 configured、drive_type、uid、username/user_name/nickname/account_label、space_total/space_used/space_remain；这些不是稳定公开保证，core 不透传平台个人资料。公开 status 为 `drive_type/account_id/configured/logged_in/account_label/status/message`，未配置时 `status="unconfigured"`，正常为 `"ready"`，available 为 false 时 `"error"`；协议异常仍为错误响应。

每次 core 读取先解析明确 `account_id`，缺省才取默认账号，并将这次读取的 identity 与 `generation` 固定下来。默认账号随后改变不重定向已开始的请求；账号删除、停用、generation 改变会让结果在返回前失败，不静默切换到其他账号。

| 操作 | 管理员所需 |
| --- | --- |
| provider 可见 | 有效 HMS 管理员会话 |
| status | 有效管理员会话 + 所选账号 enabled 与 active 插件 |
| browse / item / accounts 列表 | 有效管理员会话 + 所选/可见账号 enabled 与 active 插件 |
| 管理账号、默认选择、扫码与断开 | 有效管理员会话 |

账号管理、状态读取与目录浏览仅对有效管理员会话开放，多账号实例之间保持凭据与 generation 独立隔离。

网盘读限流由 core 跨请求按账号保存：status 每 0.5 秒一个独立额度，browse/item 共用每 0.5 秒一个额度。多账号不能共用 Cookie、当前目录或全局 adapter；adapter 工厂每次拿到本次账号凭据，测试注入工厂的真实形状为 `(drive_type, account_id, cookie)`，生产插件方法仍是 `read_adapter(cookie)`。

### 显式有界索引插件契约

**owned25代码已合入新本地候选并完成本地验收。** IndexDrive、drive_index及索引示例以新candidate为当前源码；原[独立目录索引合同](drive-index.md)保留历史证据，不能推断NAS22能力或兄弟25库直接准入。已取消的索引DELETE实际UI成功分支仍未验。

索引复用已注册的 `drive_adapter`，必须同时声明 `drive_read` 和 `drive_index`。manifest 校验 `drive_read` 的 `drive_adapters/read_adapter` 及 `drive_index` 的 `index_read_adapter`；未声明能力不能进入索引，也不能回退普通浏览器。115 是首个生产实现，平台数字 ID 校验不属于通用索引 core。

`index_read_adapter(cookie, read_budget) -> IndexDrive` 每次接收冻结账号的凭据和同一个操作级 `ReadBudget`。返回值实现 `__aenter__`、`__aexit__`、`validate_directory(directory_id)`、`browse(parent_id)`；节点仍为上面的完整 `DriveNode`。目录和文件 ID 是 1–256 字符不透明非空白文本，拒绝控制字符；普通 browse/item HTTP 的数字 ID 限制不扩散到索引接口。适配器负责平台格式校验、分页一致性，以及完整直接子项列表；无法证明完整时抛错，不能截断后成功。

共享 budget 在校验目录、所有目录和全部分页之间不得重建或重置。每次 HTTP 请求调用 `start_request()`，对实际读到的每个响应正文块调用返回 meter 的 `charge(len(chunk))`，并使用 `timeout()`/`check()`遵守同一 deadline；错误响应和分页也计费。超限不可吞掉后返回部分节点。core 负责授权复核、范围冻结、树遍历限制、原子发布与异常/取消后的 reader 清理；适配器负责响应关闭和自身资源释放，不保留跨账号 reader。

[现有 drive_adapter 合成示例](examples/drive_adapter.py)演示非数字 ID 和共享 meter，只使用内存 MockTransport 与占位字符串，不接收真实凭据、不联网、不安装生产插件。固定响应简化解析，不可替换成公网 transport 后直接用于生产。HTTP、任务和快照运行合同见[显式目录索引](drive-index.md)。

## 错误、完整性、缓存和生命周期

资源搜索的registry构造/descriptor/provider工厂/search/投影及来源列表共享5xx异常脱敏边界，普通异常映射502；保留安全的4xx业务说明。不能以错误类型或文本透传上游秘密。

统一错误使用 `AppError(message: str, status: int = 400, error_type: str = "ValidationError")`。消息必须是稳定安全说明，不能使用 `str(exc)`、原始响应、带 query 的请求 URL、凭据、私有文件路径或平台资料。

| 情况 | 当前惯例 |
| --- | --- |
| 参数无效 / 配置缺失 | 400 / `ValidationError` 或 `ConfigurationError` |
| HMS 未登录 / 已失效 | 401 / `AuthenticationError` |
| 被禁用 / 无权限 | 403 / `PermissionDeniedError` |
| source、账号、目录不存在 | 404 / `NotFoundError` |
| 并发替换、generation 不符、扫码阶段冲突 | 409 / `ConflictError` |
| 请求过密 | 429 / `RateLimitError` |
| 上游 HTTP、格式、分页或预算失败 | 502 / `ExternalServiceError` |
| 独立凭据密钥不可用 | 503 / `ConfigurationError` |
| core 图片总时限耗尽 | 504 / `ExternalServiceError` |

成功空结果与失败必须区分；网络失败、缺字段、无效 JSON、分页截断不得转换成成功的 `[]`。推荐有本页过滤时仍按上游信息给 total/has_more。目录 browse 返回完整当前目录，否则整体失败：115 当前对整次聚合设 30 秒、最多 100 页、20000 节点，每页最多 1000 条、单响应最多 4 MiB，校验 count/path 不漂移、offset 连续、ID 不重复、空页不提前结束。不应把这些 115 参数误称为所有平台已由 core 强制的通用限制；新平台必须自己实现同等明确的预算与完整性策略。

当前实现无通用插件缓存、无盘搜查询缓存、无115目录缓存，也无持久化 adapter 生命周期。显式目录索引是管理员提交后发布的独立本地快照，不是普通 browse 的缓存或失败回退。不要承诺 TTL、强制刷新语义或离线读取。若未来提出缓存，必须把 `(plugin_id, drive_type, account_id, generation, target, filters/page)` 中适用的部分纳入 key，设容量/TTL，撤权与停用后仍重新授权；不得从另一账号缓存回退。

客户端注入是测试接缝。调用者注入的 `httpx.Client/AsyncClient` 由调用者关闭；adapter 只关闭自己创建的客户端。当前网盘工厂返回值必须支持 `async with adapter`（ReadDrive Protocol 本身未声明 context 方法），实现 `__aenter__/__aexit__/aclose` 并支持幂等清理、异常与取消清理。生产网络请求必须限定时间与字节数、禁重定向和隐式环境代理，避免注入 client 的默认 Cookie/auth/params 污染跨账号请求。synthetic 示例因固定内存响应而简化解析，不可直接将它的请求函数换成真实公网 transport。

## 独立凭据与扫码生命周期

115 账号由 core 的 `DriveAccount` 保存，配置与账号是两个独立生命周期。停用插件阻止读取；删除插件只记 tombstone 并清空插件 config，**不会删除网盘账号或其加密凭据**。管理员须另行断开/删除账号；断开清除该账号的凭据与标签、停用并增加 generation、取消账号活动扫码会话，若它是默认则清空默认值，不自动选其他账号。

`CredentialVault` 使用 Fernet；明文绑定用途 `account:<account_id>` 或 `qr:<session_id>` 后加密，防止跨账号/用途混用。独立密钥文件须为当前用户拥有的普通文件、权限 0600（实现拒绝任何组/其他用户权限与符号链接），与数据库/数据库备份分开管理。已有密文时密钥丢失、错误或权限过宽会关闭失败，不得自动生成替代密钥覆盖证据或绕过解密。插件 API 的密码掩码不能替代此 vault。

扫码由有效的 HMS **会话**拥有，不只是由管理员身份拥有；另一个同名管理员会话不能查询或确认。当前本地期限 120 秒，轮询间隔 2 秒；每账号最多一个活动扫码会话，每 HMS 会话最多两个，全局最多四个，账号最多20个。典型状态为 creating → waiting/scanned → confirmed → confirming → completed，另有 expired/cancelled/failed。平台“confirmed”只代表平台扫码确认，仍须 HMS 显式调用 confirm 才交换凭据并保存；替换已有账号先要求 `replace_existing=True`，确认前保留旧凭据。异步调用后再次检查 owner、HMS 会话、权限、插件、账号 enabled/generation 与扫码状态。不要在 adapter 内绕过确认并写入 DB。

当前没有统一持久 task executor；已交付的115单文件转存执行器与各专用运行时不等同于统一调度/恢复链。统一任务接入时，必须在创建时绑定明确 `account_id + generation` 并持久化所需授权上下文，执行和回写前复核，失效时失败/待处理，不得追随默认账号或静默换号。这是统一任务未来接入的固定约束，不否定现有显式转存和扫描能力。

## 只读媒体元数据 DTO

完整合同见[元数据适配器](metadata-adapters.md)：`MetadataItem` 使用严格schema_version=1、typed extension.version=1、四维主身份、external_ids及受控field_sources。None为未知，空文本/空集合为明确空值，图片原URL不自动抓取。此DTO与插件管理metadata、DiscoveryCard及ResourceCandidate各自独立，不能混用；不实施匹配、入库、索引或媒体合并。


## 核心本地媒体实体

2026-10-27 本地候选的[媒体搜索排序](media-search-ranking.md)只调整非空关键词结果顺序，原请求/DTO/权限不变，未部署。

[媒体库合同](media-library.md)独立于只读MetadataItem：核心手动保存稳定本地实体、四维来源引用与显式whole_share关系，不在provider中实施媒体匹配、入库或来源合并。现有source引用不因插件状态删改；新增本地API不改变元数据适配器仍只读的职责。

## 分享只读与媒体授权

[分享只读能力](share-readonly.md)采用独立ReadShare/ShareReadProvider合同和静态catalog；分享格式仍由识别适配器维护。核心以已关联的媒体/分享本地ID及当前管理员会话校验，不能由来源绑定或基础媒体查询直接跳过当前插件状态复核。匿名115 reader不访问已登录账号或凭据。列表和远端响应均在投影后重新验证当前状态；checked仅为本次成功，期限状态和本地登记信息分别表达。


## 管理员自有文件访问资料

已实现的独立合同、精确工厂及原URL＋必要头政策见[文件资源](file-resources.md)。早期独立 FileResource 示例不承担真实平台验收。后续 owned 稳定 STRM 已通过有界首帧验证，广泛115/播放器兼容仍需独立验证，见[现行映射](../refactor/CURRENT_MIGRATION_MAP.md)。实现时同步保持第九个离线示例与协议/会话/迟到清理测试，不导出登录Cookie或请求文件内容。

## 显式分享扫描任务与手动重试

阶段C的scan-tasks提交、tasks查询/取消见[任务合同](../refactor/DURABLE_TASK_EXECUTION.md)。已部署POST `/api/v1/tasks/{id}/retry`及can_retry布尔能力见[手动重试协议](share-scan-task-retry.md)，部署状态以该片回执为准。它只创建/查回原任务的唯一后继，不是自动重试、通用payload回放或未知发布重扫。
