# 扩展接口

共同的标识、DTO、权限、错误、安全和生命周期规则统一见 [公共规范](public-spec.md)。此处只列各类型的调用边界。所有 Protocol 都是结构类型，当前没有 `@runtime_checkable`；不要使用 `isinstance(plugin, Protocol)` 作运行时校验。

## 媒体服务器：media_server

Emby和Jellyfin已提供管理员显式静态Key连接检查，采用独立 `ReadConnection.status()`、严格 `ConnectionStatus` 和静态能力catalog；Key由core保管，仅在检查时解密。详见[完整合同与接入](media-server-connections.md)及[可运行示例](examples/media_server.py)。另有[显式分页库列表](media-server-libraries.md)；[全局分类计数](media-server-counts.md)独立声明ReadCounts，保留单位及未知值；[Emby指定库数量](emby-library-count.md)只支持电影/电视剧两类，Jellyfin该能力及用户名密码、刷新/扫描/同步仍未实现。

## 新推荐源：poster_source

真实定义在 [`plugins/contracts.py`](../../backend/hms/plugins/contracts.py)：

```python
class RecommendationProvider(Protocol):
    def recommendations(self, *, source_key: str, page: int, filters: dict) -> dict: ...

class DiscoveryPlugin(Plugin, Protocol):
    default_source: str
    def sources(self) -> list[dict]: ...
    def provider_for(self, source_key: str) -> RecommendationProvider: ...
    def resource_request(self, url: str) -> dict: ...
```

这是**同步** provider；不要将 `recommendations` 改成 coroutine。`provider_for` 先绑定源，调用时 `source_key=""` 表示 core 已解析默认源；非空 key 须与绑定源相同，不可悄悄改源。`default_source` 必须属于 `sources()` 返回的 key。无可用默认值时 registry 按 catalog 顺序选第一个可用推荐源。

每个 source descriptor 使用：

```python
{"key": "example-weekly", "label": "Synthetic recommendations", "plugin_id": "example-poster",
 "media_type": "movie", "filters": [
     {"key": "year", "label": "Year", "type": "number", "min": 1888, "max": 2100, "step": 1}],
 "filter_note": "Year filters only this page."}
```

filters 是 UI 描述列表，当前形状为 text/number/select；select 的 `options` 为 `[{"key": str, "label": str}]`，`default` 可指定，number 可有 min/max/step。`select_filter(key, label, values, default="")` 只是返回字典的真实小工具。豆瓣还使用 `options_by={"field": "category", "values": {value: options}}` 表达联动。metadata 不执行筛选，provider 必须实现并声明本地/上游语义。

当前推荐 HTTP 查询只传固定字段 `media_type/category/type_name/genre/region/year/min_rating/sort_by`；任意新增 filter key 不会自动变为 HTTP 参数。新能力须连同 core/API/UI 变化一起审查，不要只发布一个 UI 字段。推荐源与只读元数据 provider 是独立合同；没有后台 scraper 调度器。

入口：`GET /api/v1/homepage/sources`、`GET /api/v1/homepage/recommendations?source_key=...&page=1`；图片回退为受认证的 `GET /api/v1/resources/{plugin_id}?url=...`。运行 [完整推荐示例](examples/poster_source.py)；它展示“过滤后本页为空但 has_more=True”的必要行为。

## 新数据搜索源：resource_source

先定义你的平台查询、payload 和 identity，再映射为 HMS 候选。**盘搜只是此通用接口的一种实现**；新数据源不需要仿照其 `merged_by_type`、URL 形状或排序策略。

```python
class ResourceSourceProvider(Protocol):
    async def search(self, *, keyword: str, cloud_types: list[str] | None = None,
                     limit: int = 50, page: int | None = None,
                     cursor: str | None = None) -> list[ResourceCandidate] | ResourceSearchPage: ...

class ResourceSourcePlugin(Plugin, Protocol):
    def resource_sources(self) -> list[dict]: ...
    def resource_provider_for(self, source_key: str) -> ResourceSourceProvider: ...
```

这是**异步**搜索边界。core 不解析平台响应，不要求 provider 对象与 plugin 是同一对象。`cloud_types=None` 表示未指定类型；支持此筛选的来源收到明确空列表时应按空筛选集合处理，不能偷偷变为全部类型。不支持此筛选的示例对任何非None值返回400。

descriptor 使用以下键：

```python
{"key": "example-resource", "label": "Synthetic resources", "plugin_id": "example-resource",
 "configured": True, "supports_cloud_types": False,
 "pagination": "page", "default_limit": 50, "max_limit": 300}
```

`configured` 说明配置是否具备，不意味着远端可达。core 校验 `max_limit` 为1–300的整数、`default_limit` 为1–max_limit的整数；请求省略limit时使用descriptor默认，请求超过该源max_limit返回400。provider仍需独立检查自身输入。

无分页来源可继续返回 `list[ResourceCandidate]`，对应 descriptor `pagination="none"`；盘搜保持无分页协议并显式拒绝 page/cursor。页式/游标式来源须接受相应分页参数并返回 `ResourceSearchPage`，其精确字段见公共规范。不要用 `limit` 假装完整分页，也不要让 core 猜测 `records`、offset 或 continuation token。

入口：`GET /api/v1/resource-sources`、`GET /api/v1/resource-sources/{source_key}/search?keyword=...&limit=50`，页式可加 `page`（1–100000），游标式可加 `cursor`（1–1024字符）。keyword查询长度1–200、limit查询1–300，再受source自身预算限制。不支持的分页参数返回400；不能静默忽略并重复第一页。返回的总量必须区分 returned/exact/estimate。

运行 [完整数据源示例](examples/resource_source.py)：它使用完全独立的 synthetic `records[{label,uri}]` payload，适配为页式候选，然后调用 core 通用投影。只有在理解该流程后再读 [盘搜差异](builtin-differences.md#盘搜pansou)。资源 URI 是数据；搜索不意味着获准访问网盘、校验分享或执行任务。

## 新网盘适配器：drive_adapter

唯一已声明的网盘 Protocol 在 [`drives/contracts.py`](../../backend/hms/drives/contracts.py)：

```python
class ReadDrive(Protocol):
    async def status(self) -> dict: ...
    async def browse(self, parent_id: str = "0") -> list[DriveNode]: ...
    async def item(self, item_id: str) -> DriveNode: ...
    async def validate_directory(self, directory_id: str) -> DriveNode: ...
```

`browse` 是完整的**当前目录**，不是递归树或流式迭代器。`item` 在当前115实现与示例中仅取目录 breadcrumb，不能作为任意文件详情 API。对未知/文件 ID 应明确失败，不遍历父目录碰运气、不递归搜索。

当前 registry/service 还使用以下实际工厂惯例，它们尚未统一为独立 `DrivePlugin` 或 `LoginAdapter` Protocol，不要从不存在的 SDK import：

```python
class MyDrivePlugin:
    id: str
    name: str
    kind = "drive_adapter"
    config_fields: tuple[dict, ...]
    login_apps: frozenset[str]

    def __init__(self, config: dict | None = None): ...
    def drive_adapters(self) -> list[dict]: ...
    def read_adapter(self, cookie: str): ...  # ReadDrive + async context lifecycle
    def login_adapter(self): ...           # login methods + async context lifecycle
```

descriptor 使用 `{"key": "115", "name": "115网盘", "plugin_id": "p115"}`。注意这里是 `name` 而非推荐/数据源的 `label`。`PluginRegistry.drive_adapter(drive_type, *, active=True)` 返回 `(plugin, descriptor, record)` 并使用 `record.config`（无记录时为空字典 `{}`）构造插件实例；网盘账号凭据由 HMS 核心加密库统一管理，不要把账号 Cookie 放入普通插件配置。

实际115构造器为 `P115ReadAdapter(cookie: str, client: httpx.AsyncClient | None = None)`，`P115LoginAdapter` 继承的构造器为 `(client=None)`。两个对象都支持 `async with` 与 `aclose()`；注入客户端保持调用方所有权。外部导入的 `drive_adapter` 插件若未显式声明 `login_apps`，代理默认支持 `frozenset({'web', 'android', 'ios'})`。

登录方法的真实调用形状：

```python
async def start(self, app="android") -> dict: ...
async def poll(self, token_data) -> str: ...
async def result(self, uid, app="android") -> dict: ...
```

- `start` 返回 `{"token_data": dict, "qrcode": str}`；qrcode 是不含 data URL 前缀的 base64 PNG 字符串。token_data 仅 core 内部保存；115 要求恰好 `uid: str/sign: str/time: int`，这是115协议差异，不强加到所有平台。
- `poll` 返回 `waiting/scanned/confirmed/expired/cancelled` 状态之一，core 拥有轮询限制和生命周期。
- `result` 返回 `{"cookie": str, "user_info": dict}`。core 当前要求 cookie 为长度1–16384、可打印 ASCII 的非空字符串；115自身额外验证 UID/CID/SEID（KID可选）。`user_info.user_id` 用于生成安全标签，115 adapter 还返回 user_name/is_vip。不要返回 raw response。
- core 调用 `result(token['uid'], app)`，这意味着扫码登录编排要求 `token_data` 包含 `uid`；若网盘仅支持凭据登录，可省略 `drive_login` 能力而通过 Cookie / Token 路径（`/api/v1/drive/{drive_type}/cookie-login`）与 `verify_cookie` 接口接入。

公开路径以 `/api/v1/drive/{drive_type}` 开头：`/accounts`、`/status`、`/browse`、`/item`，以及 `/login-sessions`、`/login-sessions/{session_id}`、`/confirm`、`/cookie-login` 与账号管理路径。`LoginStart` 请求默认 `app="android", account_id=None, replace_existing=False`，拒绝多余字段；`AccountUpdate` 仅接受可选的 `enabled` 布尔值，默认 `None`（不更新）。既有browse/status/item账号ID可省略以选择默认，但异步读取中途不得重新解析。新增[目标目录配置](transfer-directories.md)必须显式账号，三槽独立并执行新validate_directory只读校验；没有转存或默认回退。

运行 [完整网盘示例](examples/drive_adapter.py)：真实 ReadDrive 形状、目录与视频节点、仅目录 item、永久 MockTransport 和 synthetic 登录工厂都可执行。示例不保存账号或授予权限，完整 core 授权/撤权由 [现有 Drive API 测试](../../backend/tests/test_drive_api.py) 约束。生产登录会产生真实凭据；本示例绝不扫描或调用真实二维码。

## 新只读元数据适配器：scraper / 显式 metadata facet

实现 `metadata_sources()` 与 `metadata_provider_for(source_key)`，provider 使用异步 `search(*, title, media_type, year=None, limit=20)` 和 `get_details(*, external_id, media_type)`。公共DTO、descriptor、typed扩展、权限和API边界见[完整元数据合同](metadata-adapters.md)，运行[音乐示例](examples/metadata_adapter.py)。不要复用资源搜索keyword/pagination或强制TMDB ID。TMDB保持poster_source并复用同一Key；独立插件使用scraper。支持同类型多source与独立search/details能力，不扩展为无界manifest。

## 网盘或下载器的纯链接识别能力

在所属适配器实现同步纯函数`(url: str, access_codes: tuple[str, ...] = ()) -> RecognitionMatch | None`，以RecognitionProvider显式注册到识别catalog（外部导入的 `drive_adapter` / `downloader_adapter` 包若声明 `link_recognition` 能力，也会经 `dynamic_recognition_providers` 动态注入识别目录）；不经完整插件的账号工厂或PluginRegistry。平台域名/路径/ID/访问码/规范化，以及magnet/ED2K协议均归声明支持它的适配器。共享tools/protocol_tools由适配器主动调用，core只处理通用URI边界、注册、DTO、歧义和handler聚合。真实字段、exclusive/handlers策略与extract_spans约束见[完整合同](link-recognizers.md)。

纯识别不代表完整网盘或下载器运行时。当前P115提供share/magnet/ed2k且execution_supported=False；其它轻识别平台无账号运行时（`plugin_id=None`、`adapter_status=recognition_only`），而已接入完整网盘运行时的插件则具备完整目录与处理能力。第六个[可执行示例](examples/link_recognizer.py)以独立合成网盘和显式调用magnet工具的下载器，通过真实认证API及隔离 PostgreSQL 测试库验证识别、本地显式保存、编辑保留访问码及多个候选。

## 外部插件导入与内置 catalog 接入

### 外部插件开发与导入（无需修改 HMS 源码）

第三方或自定义插件**无需修改 `BUNDLED_PLUGINS` 或任何 HMS 源码**。外部用户只需按[外部插件包与 GitHub 导入规范](plugin-packages.md)编写 `manifest.json` 与单文件 `plugin.py`；若发布为 GitHub 仓库供直接导入，**仓库根目录必须提供声明文件 `hyperms-plugins.json`**（声明每个插件的名称、类型、版本号、所在目录路径等元数据，不限制目录嵌套深度，缺少该声明文件将无法被识别和安装）：

- 完整支持全部五大主类型：`poster_source`（首页源）、`resource_source`（数据源，支持 `format_version=1/2/3` 含认证与交互浏览器登录）、`scraper`（刮削源）、`drive_adapter`（网盘源，含账号/登录/读取/索引/分享/文件访问/转存等接口）以及 `media_server`（媒体服务器，支持可选 `encrypted_config_fields` 加密配置字段）。
- 管理员可通过插件管理页直接粘贴 GitHub 插件代码仓库地址导入（按根目录 `hyperms-plugins.json` 识别并拉取）或离线上传本地 ZIP，安装并启用后即可全流程运行，重启后自动从数据库恢复。

### 内置目录维护（仅限官方内置适配器）

仅在需要将核心适配器（例如 `media_server` 或官方内置数据源/网盘）固化到系统镜像的 `BUNDLED_PLUGINS` 时，按以下步骤审核：

1. 新内置插件选一个主类型，在 `backend/hms/plugins/` 实现类；也可在现有插件上增加上述明确metadata facet，保持原plugin ID、主kind、安装/启停状态与配置，不为跨组入口重复安装。大型平台协议放到相应 adapter 模块，保持 core 无平台分支。
2. 使用合成 fixture 和 MockTransport 完成契约、安全与生命周期测试。先在隔离测试通过 `PluginRegistry(db, catalog=(YourPlugin,))` 验证，不在生产配置里提供代码路径。
3. 数据源使用独立的 source key 并测试安装/启停/配置边界；若需要新的协议边界或扩展接口，提交明确的最小 core 变更及兼容测试；不得用插件内部快捷路径绕过限制。
4. 经人工审查后显式 import 并加入 `plugins/catalog.py` 中 `BUNDLED_PLUGINS`。新 catalog 项首次遇到缺记录时被 registry 置为 installed/enabled；涉及账号或网络的入口仍必须按权限与配置关闭失败。
5. 验证启停、删除、重新安装和新会话的持久行为。记录所有边界变化到本开发文档及版本记录。

## 新分享只读适配器

匿名ReadShare与账号ReadDrive独立，不属于后者的item扩展。真实签名、严格ShareInfo/ShareNode、ShareReadProvider静态catalog、媒体入口及重验规则见[分享只读合同](share-readonly.md)。新增平台由adapter处理其wire响应，核心不接收任意分享URL，不选择登录账号。运行第八个[share_reader.py](examples/share_reader.py)并覆盖完整目录失败、权限与在途撤权。


## 管理员自有文件访问资料

已实现的独立合同、精确工厂及原URL＋必要头政策见[文件资源](file-resources.md)。真实115兼容性仍待联调。实现时同步保持第九个离线示例与协议/会话/迟到清理测试，不导出登录Cookie或请求文件内容。
