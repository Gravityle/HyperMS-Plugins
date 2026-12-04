# 管理员导入的可信 Python 插件包与 GitHub 导入规范

开发者可先使用[离线预检与确定性打包工具](plugin-package-tools.md)生成/检查 `format_version=1` 的首页源、数据源和元数据包；静态通过不代表安装、配置或运行通过。

插件是管理员信任的 Python 代码，安装和调用时以 HMS 服务权限在同一进程运行；这是代码信任边界，不是安全沙箱。仅有效管理员会话可上传、从 GitHub 导入或管理插件。外部插件按照本规范开发并导入安装后即可全流程运行，**无需修改 `BUNDLED_PLUGINS` 或 HMS 核心源码**。

## 当前支持范围

现行外部插件包完整支持**全部五大主类型**（均使用 `type_contract_version=1`），此外静态解析器也接收以 `link_recognition` 为主能力的 `downloader_adapter`：

1. **`poster_source`（首页源）**
   - 必需能力：`recommendation`（`sources`, `provider_for`）、`image_request`（`resource_request`）；可选叠加 `metadata_search`（`metadata_sources`, `metadata_provider_for`）。
   - `descriptors` 声明 `sources` 列表与 `default_source`；`resource_types` 必须为空数组 `[]`。
   - 海报来源继续按内容类型自动匹配已启用的搜索源；来源 `key` 保持全局唯一。
2. **`scraper`（刮削源）**
   - 必需能力：`metadata_search`（`metadata_sources`, `metadata_provider_for`）。
   - `descriptors` 声明 `metadata_sources` 列表（每项符合 `MetadataSourceDescriptor`）；`resource_types` 必须为空数组 `[]`。
3. **`resource_source`（数据源）**
   - 必需能力：`resource_search`（`resource_sources`, `resource_provider_for`）；可选叠加 `metadata_search`。
   - `resource_types` 不能为空；支持 `format_version=1`（无认证）、`format_version=2`（`auth` 顶层声明 + `password_form` 或 `qr_code` 用户私有认证，见[当前认证合同](plugin-auth.md)及[合成示例](examples/plugin_auth_demo/README.md)）和 `format_version=3`（`interactive_login` 顶层声明 + 内存交互浏览器登录）。
   - `descriptors.resource_sources` 每项除基础字段（`key`, `label`, `plugin_id`, `configured`, `pagination`, `supports_cloud_types`, `default_limit`, `max_limit`）外，还支持可选能力标记：`supports_resolve`、`dynamic_cloud_filters`、`allow_unrecognized_results` 及 **`drop_unrecognized_noise: true`**（用于丢弃未通过链接识别校验的噪声条目，避免单条脏数据打断整页结果；若同时设置 `allow_unrecognized_results: true` 则保留未识别结果）。
   - **延迟载荷交付（`resolve_payload` / `DeliveryPayload`）**：当 `supports_resolve: true` 时，`resource_source` 插件可在 `search()` 返回的 `ResourceCandidate` 中设置 `requires_resolution=True`、`resource_url=''` 及已声明的 `resource_type`（如 `torrent`、`nzb`、`magnet`），避免在搜索响应中暴露私密 Passkey 或下载 Cookie；用户触发推送下载时，核心再携带服务端签发的 `resolve_token` 调用 `provider.resolve_payload(source_item_id)` 返回 `hms.sdk.v1.delivery.DeliveryPayload(kind='uri' | 'blob', ...)`（支持最高 10 MiB 的 `.torrent` / `.nzb` 二进制 `blob` 在服务端内存直传目标处理器）。
4. **`drive_adapter`（网盘源）** 与 **`downloader_adapter`（下载器）**
   - `resource_types` 不能为空（支持开放自定义协议 ID，如 `115`、`quark`、`magnet`、`ed2k`、`torrent`、`nzb`、`http_direct`）；`capabilities` 至少包含 `drive_read`、`link_recognition` 或 `resource_actions` 之一（若声明 `drive_index` 必须同时声明 `drive_read`）。
   - 通用处理能力接口（`drive_adapter` 与 `downloader_adapter` 共享）：
     - `link_recognition` → 实现 `recognize_share_link`、`recognize_deliverable_link`、`recognize_magnet_link`、`recognize_ed2k_link`、`recognize_link` 之一；其中 `downloader_adapter` 的非磁力/ED2K 类型自动归入 `deliverable` 语义（允许多处理器同时认领）。
     - `resource_actions` → `resource_actions(resource)` 动态声明可执行的语义动作（如 `download` / `transfer` / `strm` / `organize`）与 `resource_action_adapter(...)` 执行 `execute(action, payload, resource, target, checkpoint)`。
     - `task_queue` → `task_queue_adapter(...)` 返回实现 `list_tasks`、`pause_tasks`（可选）、`resume_tasks`（可选）、`delete_tasks`、`clear_tasks` 的适配器，输出标准 `TaskQueuePage` / `TaskQueueItem`，接入 `/api/v1/handlers/{plugin_id}/tasks` 统一任务队列弹窗。
   - `downloader_adapter` 专属可选能力：
     - `downloader_connection` → `connection_adapter().test()` 返回连接诊断结果（接管“测试连接”按钮）；
     - `drive_read` → `drive_adapters()`、`read_adapter()` 可选暴露容器映射本地下载目录供「媒体库」只读浏览；目标目录槽（`default` / `movie` / `tv` / `music` / `book`）由设置 → 网盘与存储 →「下载器」标签托管并传递给 `target['save_path']`。
   - `drive_adapter` 网盘基础能力与扩展方法：
     - `drive_read` → `drive_adapters()`、`read_adapter(cookie)`
     - `drive_index` → `index_read_adapter(cookie, read_budget)`
     - `drive_login` → `login_adapter()`（可选类属性 `login_apps = frozenset({'web', 'android', 'ios'})`，未声明时代理默认提供 `{'web', 'android', 'ios'}`）
     - `linked_share_read` → `share_read_adapter()`
     - `owned_file_resource` → `file_resource_adapter(cookie)`
     - 可选叠加 `metadata_search` → `metadata_sources()`、`metadata_provider_for(source_key)`
   - 网盘扩展方法（不单独占用 `capabilities` 枚举，由宿主 `collect_descriptors` 与动态提供器自动探测并代理）：
     - `index_change_adapter(cookie, read_budget)`：可选增量变化读取器，提供 `changes`、`validate_directory`、`browse`；见 [索引增量监听合同](drive-plugin-index-watch.md)
     - `share_scan_adapter(read_budget)`：带读取预算的分享目录扫描器
     - `share_playback_adapter()` / `registered_share_playback_adapter()`：分享播放解析适配器
     - `transfer_adapter(cookie)`：云端转存适配器（`transfer_file` / `transfer_share`）；目录另实现 `transfer_directory`
     - `transfer_capabilities()`：可选声明 `file` / `directory` / `share` 范围，目录须明确声明；见 [转存范围合同与发布包](drive-plugin-transfer.md)
     - `verify_cookie(cookie)`：Cookie / 凭据验活探测接口
   - `descriptors` 中通过可选字段 `drive_adapters` 声明网盘条目：`[{"key": "<drive_type>", "name": "展示名称", "plugin_id": "<plugin_id>"}]`（仅 `kind == "drive_adapter"` 允许非空）。安装后在“插件配置弹窗”自动挂载账号管理、Cookie/Token 登录、扫码登录（声明 `drive_login` 时）与 302 流式中继开关。

通用约束：
- 基于 **`hms.sdk.v1`**（须在 `manifest.json` 与入口类显式声明 `sdk_version: 1`，禁止直接导入内部 `hms.*` 模块，详见 [SDK v1 与宿主基础设施规范](plugin-sdk-v1.md)）；支持 `plugin.py` 搭配 `modules/*.py` 多文件包拆分（最多 24 个子模块），无外部 pip 依赖安装、无自动后台更新、无签名信任体系或插件市场。每实例最多 32 个导入包。
- 可按需声明 `host_fs`、`host_scheduler`、`host_http`、`host_storage`、`host_notify`、`host_events`、`host_tasks` 七项宿主基础设施能力，通过 `PluginContext` 获得目录隔离沙箱、定时任务托管与熔断、SSRF 防护 HTTP 客户端、加密 KV/密文与事件总线。
- `config_fields` 沿用字符串值、敏感掩码及原子保存合同。媒体服务器（`media_server`）等插件可通过可选字段 `encrypted_config_fields`（`manifest.json` 中为字符串数组、`plugin.py` 入口类中为字符串元组，如 `("api_key",)`）声明需要加密持久化的敏感配置字段；需要站点登录的数据源请使用 `format_version=2`（`auth`）或 `format_version=3`（`interactive_login`），网盘账号凭据由 HMS 核心网盘管理与加密库保管。

## 包结构与 `manifest.json` 合同

本地 ZIP 上传时，包根目录或唯一一层包装目录下必须包含 `manifest.json` 与 `plugin.py`，并允许携带相对导入子模块 `modules/*.py`（最多 24 个，禁止越界 `..` 相对导入及通配符导入 `hms.sdk.v1.*`）。可附带 `README.md`、`declaration.json`、`verify.py`、`sample-output.json`、`SHA256SUMS`（均不会被 HMS 执行）。ZIP 最多 1 MiB，最多 64 项，单文件及入口源码最多 256 KiB，解压总内容最多 1 MiB；`manifest.json` 最多 64 KiB。拒绝重复文件、目录穿越、符号链接、加密文件和额外外部依赖。

- `format_version=1`：`manifest.json` 恰含 `format_version`、`entrypoint`、`plugin`、`descriptors` 四个顶层字段（通过 GitHub 导入时允许额外包含 `author`/`description` 顶层辅助字段，归一化打包时会自动剥离）。
- `format_version=2`：在上述四字段外必须增加非空顶层 `auth`（仅支持 `resource_source`、单 `password_form`（认证 v1）或 `qr_code`（认证 v2）、用户私有认证）。
- `format_version=3`：在上述四字段外必须增加非空顶层 `interactive_login`（仅支持 `resource_source`、内存交互浏览器登录，不能与 `auth` 同时出现）。

`manifest.json` 的 `plugin` 对象**必须严格包含以下 9 个必填字段**（并允许按需增加可选字段 `encrypted_config_fields`）：
`id`、`name`、`kind`、`version`、`type_contract_version`、`content_types`、`resource_types`、`capabilities`、`config_fields`。

## GitHub 仓库直接导入规范

除手动离线上传本地 ZIP 外，管理员可在插件管理页通过 GitHub 仓库检查与导入流程（`POST /api/v1/plugins/github/inspect`、`POST /api/v1/plugins/github/import`）**直接粘贴官方公开 GitHub 仓库地址**拉取公开开源仓库或 Monorepo 中的插件源码：

- **仅支持官方公开 GitHub 仓库（`https://api.github.com` / `https://github.com/owner/repo` 或 `owner/repo`）**：彻底移除账户托管、Personal Access Token / PAT 认证与自定义企业 API Base；所有向 GitHub 发出的请求均为匿名无认证请求（不携带 `Authorization` 头），且遇到 `private: true` 仓库将直接拒绝导入。
- **全链路 SSRF 与重定向防护**：固定使用官方 `https://api.github.com`，执行公网 DNS/IP 预检（拦截回环、内网、链路本地、IPv4-mapped / 6to4 / Teredo 地址及非生产 Mock 外的 DNS 解析失败）与直连公网 IP 固定（SNI 保持原始主机名），并严格限定仅允许 `github.com` / `githubusercontent.com` 的 HTTPS 重定向（仓库源码快照上限 20 MiB）；导入接口继续强制要求 `X-HMS-Plugin-Trust: confirmed`。

1. **仓库根目录声明文件强制规范（`hyperms-plugins.json`，不限制目录深度）**：
   - **强制要求：任何通过 GitHub 仓库地址导入的插件仓库，仓库根目录必须包含声明文件 `hyperms-plugins.json`（≤ 256 KiB）**；系统**不执行无声明目录盲扫**，缺少根目录 `hyperms-plugins.json` 的仓库将直接拒绝识别，无法导入安装。
   - **不限制插件目录嵌套深度**：仓库根目录下的单插件（`path: "."` 或 `""`）以及任意深层嵌套子目录（例如 `plugins/emby`、`packages/team/group/v2/my-plugin`）均可由 `hyperms-plugins.json` 精确声明并识别安装。
   - 直接支持官方公开 GitHub 仓库完整地址或带 `/` 的 `owner/repo` 简写（如 `https://github.com/owner/repo`、`https://github.com/owner/repo.git`、`https://github.com/owner/repo/tree/<ref>/<parent-or-plugin-dir>`、`https://github.com/owner/repo/blob/<ref>/<subpath>/manifest.json`、`https://github.com/owner/repo/releases/tag/<tag>`、`owner/repo[@ref|#ref]`、`owner/repo/<subpath>` 等，不支持无 `/` 的单段短仓库名）。当 URL 指向子目录（如 `.../tree/main/plugins`）时，系统仍强制读取**仓库根目录 `hyperms-plugins.json`**，并按 `path` 前缀筛选该子目录下的声明条目。
   - **禁止粘贴 `.zip`/`.tar.gz` 压缩包或 Release/Archive 下载链接**（系统会提示直接改填代码仓库地址）。
   - `hyperms-plugins.json` 结构规范：
     - `schema_version`：必填整数，当前固定为 `1`。
     - `repository`：可选对象，可声明 `name`、`description`、`author`、`homepage`。
     - `plugins`：必填非空数组（1–64 项），每项必须声明：
       - `id`（插件唯一 ID，≤ 128 字符，数组内不可重复）
       - `name`（插件展示名称，≤ 128 字符）
       - `kind`（支持 `poster_source`、`resource_source`、`scraper`、`drive_adapter`、`downloader_adapter`、`media_server`）
       - `version`（插件版本号，≤ 64 字符）
       - `path`（相对仓库根目录的路径，根目录填 `"."` 或 `""`；子目录填 POSIX 相对路径，禁止前导 `/`、`\`、`:` 及 `.`/`..` 穿越片段，数组内不可重复）
     - 每项可选声明：`author`（字符串或 `{"name": "..."}`）、`description`、`content_types`、`resource_types`、`capabilities`。
   - **强一致性校验**：每个声明 `path` 下必须同时存在 `manifest.json` 与 `plugin.py`，且 `manifest.json` 中的 `plugin.id`、`plugin.name`、`plugin.kind`、`plugin.version` 必须与 `hyperms-plugins.json` 中的对应字段严格一致，否则该条目标记为校验失败且禁止导入安装。

   单插件仓库根目录 `hyperms-plugins.json` 示例：

   ```json
   {
     "schema_version": 1,
     "repository": {
       "name": "My Poster Plugin",
       "description": "单插件 GitHub 仓库示例",
       "author": "PluginAuthor"
     },
     "plugins": [
       {
         "id": "demo-poster",
         "name": "示例首页源",
         "kind": "poster_source",
         "version": "1.0.0",
         "path": ".",
         "description": "演示从仓库根目录直接声明导入",
         "content_types": ["video"],
         "resource_types": [],
         "capabilities": ["recommendation", "image_request"]
       }
     ]
   }
   ```

   多插件 Monorepo / 深层目录 `hyperms-plugins.json` 示例：

   ```json
   {
     "schema_version": 1,
     "repository": {
       "name": "Community HyperMS Plugins",
       "description": "多插件集合仓库示例",
       "author": "CommunityTeam"
     },
     "plugins": [
       {
         "id": "demo-poster",
         "name": "示例首页源",
         "kind": "poster_source",
         "version": "1.0.0",
         "path": "plugins/demo-poster",
         "capabilities": ["recommendation", "image_request"]
       },
       {
         "id": "deep-emby",
         "name": "深层目录 Emby 插件",
         "kind": "media_server",
         "version": "1.2.0",
         "path": "packages/media/emby/v1/deep-emby",
         "capabilities": ["media_server_connection"]
       }
     ]
   }
   ```

2. **白名单文件与单文件限制**：
   - 归一化打包仅收录：`manifest.json`、`plugin.py`（必需）及可选辅助文件 `README.md`、`declaration.json`、`verify.py`、`sample-output.json`、`SHA256SUMS`。
   - **禁止多模块拆分额外 `.py` 文件或依赖未内置的第三方包**：额外 `.py` 模块会被归一化过程忽略或被手动 ZIP 上传拒绝，亦不读取 `requirements.txt` 安装依赖；`plugin.py` 只能使用 Python 标准库、HMS 宿主运行环境已有库（如 `httpx`）及 HMS 公开契约。
3. **4 级作者识别规则**：
   - **Level 1 (`manifest`)**：读取 `manifest.json` 顶层 `author` 或 `manifest.plugin.author`（支持字符串或 `{"name": "..."}`）。注意：若同时需兼顾手动上传标准 ZIP，请优先用 Level 2 或 Level 3，避免把非标准键写入手工 ZIP 的 `manifest.json`。
   - **Level 2 (`declaration`)**：优先读取根目录 `hyperms-plugins.json` 对应插件条目的 `author`，其次读取插件同目录 `declaration.json` 的 `author` / `maintainer` 或 `README.md` 中 `author: ...` / `maintainer: ...` 行（忽略大小写），最后回退到 `hyperms-plugins.json` 顶层 `repository.author` / `author`。
   - **Level 3 (`plugin_class`)**：对 `plugin.py` 做 AST 静态分析，提取模块顶层或入口类体内的 `__author__`、`AUTHOR`、`author` 字符串字面量。
   - **Level 4 (`github_owner`)**：以上均无声明时，自动回退为 GitHub 仓库所有者 `owner`（本地手工 ZIP 上传无仓库上下文时回退为 `"外部开发者"`）。
4. **`entrypoint` 简写规则**：
   - 完整格式为 `"plugin.py:ClassName"`（正则 `plugin\.py:[A-Za-z_][A-Za-z_0-9]{0,127}`）。
   - 在 GitHub 仓库的 `manifest.json` 中，允许省略文件名前缀简写为 `"ClassName"`（不含冒号），归一化构建器会自动补全为 `"plugin.py:ClassName"`；手动打包上传 ZIP 时必须写完整 `"plugin.py:ClassName"`。
5. **入口类 AST 静态校验红线（上传与导入共守）**：
   - 入口类必须在 `plugin.py` 模块顶层直接定义，**严禁使用类继承、类装饰器（`@...`）或元类/关键字参数**（`class MyPlugin:` 必须为空基类列表）。
   - `plugin` 的全部 9 个必填声明字段（以及可选的 `encrypted_config_fields` 和 v2 `auth` / v3 `interactive_login`）**必须使用 Python 字面量**在入口类体中静态赋值（允许元组/列表解包赋值，同一属性禁止重复赋值；声明 `encrypted_config_fields` 时必须为字符串元组如 `("api_key",)`），且其求值结果与 `manifest.json` 中的对应字段**严格逐字一致**。
   - 上传与检查阶段只做 ZIP/JSON/AST/语法静态验证，绝不 `import` 或执行 `plugin.py`、`verify.py`；仅在管理员点击“安装”、重新启用或保存配置时才加载入口类并收集描述符快照。

## 四大类插件极简完整示例

以下四组示例均可直接作为单文件外部包照抄打包（或放入 GitHub 仓库根目录/子目录直接导入），并已通过 HMS `parse_package` 与 `collect_descriptors` 校验。

### 1. 首页源示例（`poster_source`）

`manifest.json`：

```json
{
  "format_version": 1,
  "entrypoint": "plugin.py:DemoPosterPlugin",
  "plugin": {
    "id": "demo-poster",
    "name": "示例首页源",
    "kind": "poster_source",
    "version": "1.0.0",
    "type_contract_version": 1,
    "content_types": ["video"],
    "resource_types": [],
    "capabilities": ["recommendation", "image_request"],
    "config_fields": []
  },
  "descriptors": {
    "sources": [
      {
        "key": "demo-hot",
        "label": "示例推荐",
        "plugin_id": "demo-poster",
        "media_type": "movie",
        "filters": [],
        "filter_note": ""
      }
    ],
    "resource_sources": [],
    "metadata_sources": [],
    "default_source": "demo-hot"
  }
}
```

`plugin.py`：

```python
__author__ = "example-dev"


class DemoPosterPlugin:
    id = "demo-poster"
    name = "示例首页源"
    kind = "poster_source"
    version = "1.0.0"
    type_contract_version = 1
    content_types = ("video",)
    resource_types = ()
    capabilities = ("recommendation", "image_request")
    config_fields = ()
    default_source = "demo-hot"

    def __init__(self, config=None):
        self.config = config or {}

    def sources(self):
        return [
            {
                "key": "demo-hot",
                "label": "示例推荐",
                "plugin_id": self.id,
                "media_type": "movie",
                "filters": [],
                "filter_note": "",
            }
        ]

    def provider_for(self, source_key):
        return self

    def recommendations(self, *, source_key, page, filters):
        return {
            "source_key": self.default_source,
            "source_name": self.name,
            "page": page,
            "total": 0,
            "has_more": False,
            "items": [],
        }

    def resource_request(self, url):
        return {
            "url": url,
            "headers": {},
            "allowed_hosts": (),
            "mode": "direct",
            "allow_web_fallback": False,
        }
```

### 2. 刮削源示例（`scraper`）

`manifest.json`：

```json
{
  "format_version": 1,
  "entrypoint": "plugin.py:DemoScraperPlugin",
  "plugin": {
    "id": "demo-scraper",
    "name": "示例刮削器",
    "kind": "scraper",
    "version": "1.0.0",
    "type_contract_version": 1,
    "content_types": ["video"],
    "resource_types": [],
    "capabilities": ["metadata_search"],
    "config_fields": []
  },
  "descriptors": {
    "sources": [],
    "resource_sources": [],
    "metadata_sources": [
      {
        "schema_version": 1,
        "key": "demo-scraper",
        "plugin_id": "demo-scraper",
        "label": "示例刮削器",
        "namespace": "demo-meta",
        "supported_media_types": ["movie", "tv"],
        "capabilities": ["search", "details"],
        "configured": true,
        "default_limit": 20,
        "max_limit": 50
      }
    ],
    "default_source": ""
  }
}
```

`plugin.py`：

```python
from hms.metadata import ExternalIdentifier, MetadataItem
```
（构造 `MetadataItem` 时须提供必填字段 `external_ids=[ExternalIdentifier(namespace=..., external_id=...)]` 并包含主标识。）

```python
class DemoScraperPlugin:
    id = "demo-scraper"
    name = "示例刮削器"
    kind = "scraper"
    version = "1.0.0"
    type_contract_version = 1
    content_types = ("video",)
    resource_types = ()
    capabilities = ("metadata_search",)
    config_fields = ()

    def __init__(self, config=None):
        self.config = config or {}

    def metadata_sources(self):
        return [
            {
                "schema_version": 1,
                "key": self.id,
                "plugin_id": self.id,
                "label": self.name,
                "namespace": "demo-meta",
                "supported_media_types": ["movie", "tv"],
                "capabilities": ["search", "details"],
                "configured": True,
                "default_limit": 20,
                "max_limit": 50,
            }
        ]

    def metadata_provider_for(self, source_key):
        return self

    async def search(self, *, title, media_type, year=None, limit=20) -> list[MetadataItem]:
        return []

    async def get_details(self, *, external_id, media_type) -> MetadataItem | None:
        return None
```

### 3. 数据源示例（`resource_source`）

以下展示 `format_version=1`（含可选 `drop_unrecognized_noise: true`）；如需账号密码登录请升级至 `format_version=2` 并在顶层及类内声明 `auth`（见[当前认证合同](plugin-auth.md)），如需站点交互浏览器登录请使用 `format_version=3` 并声明 `interactive_login`。

`manifest.json`：

```json
{
  "format_version": 1,
  "entrypoint": "plugin.py:DemoResourcePlugin",
  "plugin": {
    "id": "demo-resource",
    "name": "示例数据源",
    "kind": "resource_source",
    "version": "1.0.0",
    "type_contract_version": 1,
    "content_types": ["video"],
    "resource_types": ["115", "magnet"],
    "capabilities": ["resource_search"],
    "config_fields": []
  },
  "descriptors": {
    "sources": [],
    "resource_sources": [
      {
        "key": "demo-resource",
        "label": "示例数据源",
        "plugin_id": "demo-resource",
        "configured": true,
        "supports_cloud_types": true,
        "pagination": "page",
        "default_limit": 20,
        "max_limit": 100,
        "drop_unrecognized_noise": true
      }
    ],
    "metadata_sources": [],
    "default_source": ""
  }
}
```

`plugin.py`：

```python
from hms.resource_sources import ResourceCandidate, ResourceSearchPage


class DemoResourcePlugin:
    id = "demo-resource"
    name = "示例数据源"
    kind = "resource_source"
    version = "1.0.0"
    type_contract_version = 1
    content_types = ("video",)
    resource_types = ("115", "magnet")
    capabilities = ("resource_search",)
    config_fields = ()

    def __init__(self, config=None):
        self.config = config or {}

    def resource_sources(self):
        return [
            {
                "key": self.id,
                "label": self.name,
                "plugin_id": self.id,
                "configured": True,
                "supports_cloud_types": True,
                "pagination": "page",
                "default_limit": 20,
                "max_limit": 100,
                "drop_unrecognized_noise": True,
            }
        ]

    def resource_provider_for(self, source_key):
        return self

    async def search(
        self,
        *,
        keyword: str,
        cloud_types: list[str] | None = None,
        limit: int = 20,
        page: int | None = None,
        cursor: str | None = None,
    ) -> list[ResourceCandidate] | ResourceSearchPage:
        return ResourceSearchPage(
            items=[],
            pagination="page",
            total=0,
            total_kind="exact",
            has_more=False,
            page=page or 1,
        )
```

### 4. 网盘源示例（`drive_adapter` 完整签名）

`manifest.json`：

```json
{
  "format_version": 1,
  "entrypoint": "plugin.py:DemoDrivePlugin",
  "plugin": {
    "id": "demo-drive",
    "name": "示例网盘",
    "kind": "drive_adapter",
    "version": "1.0.0",
    "type_contract_version": 1,
    "content_types": ["video", "anime", "music", "novel", "book"],
    "resource_types": ["demo-drive"],
    "capabilities": [
      "drive_read",
      "drive_index",
      "drive_login",
      "link_recognition",
      "linked_share_read",
      "owned_file_resource"
    ],
    "config_fields": []
  },
  "descriptors": {
    "sources": [],
    "resource_sources": [],
    "metadata_sources": [],
    "default_source": "",
    "drive_adapters": [
      {
        "key": "demo-drive",
        "name": "示例网盘",
        "plugin_id": "demo-drive"
      }
    ]
  }
}
```

`plugin.py`：

```python
from hms.drives.file_contracts import FileResource
from hms.drives.share_contracts import ShareInfo, ShareNode
from hms.plugins.share_recognition_contracts import RecognitionMatch


class _DemoReadAdapter:
    def __init__(self, cookie: str, read_budget=None):
        self.cookie = cookie
        self.read_budget = read_budget

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        pass

    async def status(self) -> dict:
        return {"available": True, "uid": "1001", "username": "demo"}

    async def browse(self, parent_id: str = "0") -> list[dict]:
        return []

    async def item(self, item_id: str) -> dict:
        return {
            "file_id": item_id,
            "parent_id": "",
            "name": "Root",
            "path": "/",
            "is_dir": True,
            "size_bytes": 0,
            "modified_at": None,
            "is_video": False,
        }

    async def validate_directory(self, directory_id: str) -> dict:
        return await self.item(directory_id)


class _DemoLoginAdapter:
    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        pass

    async def start(self, app: str = "web") -> dict:
        return {"token_data": {"uid": "demo-token"}, "qrcode": ""}

    async def poll(self, token_data: dict) -> str:
        return "waiting"

    async def result(self, uid: str, app: str = "web") -> dict:
        return {"cookie": "demo=1", "user_info": {"user_id": "1001", "user_name": "demo"}}


class _DemoShareReader:
    def __init__(self, read_budget=None):
        self.read_budget = read_budget

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        pass

    async def info(self, *, share_code: str, receive_code: str) -> ShareInfo:
        return ShareInfo(title="示例分享", size_bytes=0, expire_at=None)

    async def browse(self, *, share_code: str, receive_code: str, parent_id: str = "0") -> list[ShareNode]:
        return []


class _DemoFileAdapter:
    def __init__(self, cookie: str):
        self.cookie = cookie

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        pass

    async def resolve(self, *, parent_id: str, file_id: str, user_agent: str | None = None) -> FileResource:
        return FileResource(
            file_id=file_id,
            parent_id=parent_id,
            name="demo.mp4",
            size_bytes=1,
            url="https://example.invalid/demo.mp4",
            headers={},
            expires_at=None,
        )


class _DemoTransferAdapter:
    def __init__(self, cookie: str):
        self.cookie = cookie

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        pass

    async def transfer_file(self, *, share_code: str, receive_code: str, file_id: str, directory_id: str) -> None:
        pass

    async def transfer_share(self, *, share_code: str, receive_code: str, directory_id: str) -> None:
        pass


class DemoDrivePlugin:
    id = "demo-drive"
    name = "示例网盘"
    kind = "drive_adapter"
    version = "1.0.0"
    type_contract_version = 1
    content_types = ("video", "anime", "music", "novel", "book")
    resource_types = ("demo-drive",)
    capabilities = (
        "drive_read",
        "drive_index",
        "drive_login",
        "link_recognition",
        "linked_share_read",
        "owned_file_resource",
    )
    config_fields = ()
    login_apps = frozenset({"web", "android", "ios"})

    def __init__(self, config=None):
        self.config = config or {}

    def drive_adapters(self) -> list[dict]:
        return [{"key": "demo-drive", "name": self.name, "plugin_id": self.id}]

    def read_adapter(self, cookie: str):
        return _DemoReadAdapter(cookie)

    def index_read_adapter(self, cookie: str, read_budget):
        return _DemoReadAdapter(cookie, read_budget=read_budget)

    def login_adapter(self):
        return _DemoLoginAdapter()

    @staticmethod
    def verify_cookie(cookie: str) -> dict:
        return {"available": bool(cookie.strip()), "uid": "1001", "username": "demo"}

    @staticmethod
    def recognize_share_link(url: str, access_codes: tuple[str, ...] = ()) -> RecognitionMatch | None:
        if url.startswith("https://demo-drive.example/s/"):
            code = url.rsplit("/", 1)[-1]
            return RecognitionMatch(
                normalized_url=url,
                content_key=f"demo:{code}",
                share_code=code,
                receive_code=access_codes[0] if access_codes else "",
            )
        return None

    @staticmethod
    def share_read_adapter():
        return _DemoShareReader()

    @staticmethod
    def share_scan_adapter(read_budget):
        return _DemoShareReader(read_budget=read_budget)

    @staticmethod
    def file_resource_adapter(cookie: str):
        return _DemoFileAdapter(cookie)

    @staticmethod
    def transfer_adapter(cookie: str):
        return _DemoTransferAdapter(cookie)
```

> 若外部网盘插件仅支持 Cookie / Token 登录、不需要扫码，可省略 `drive_login` 能力与 `login_adapter()`，并在前端插件配置弹窗中直接使用 Cookie / Token 面板登录。
>
> 目录浏览、自有文件直链、`transfer-directory` 目录配置，以及 `transfer_adapter` 文件/目录/整份分享转存使用不透明字符串 ID。转存服务与前端统一限制 1–256 字符、无空白符和控制字符，平台特定格式由插件验证；宿主沿用意图中的内部 ID 映射。若使用自有文件媒体绑定（`owned-file-bindings`），外部网盘的 `parent_id` 与 `file_id` 长度限制为 1–25 字符。

## HTTP、生命周期与重启恢复

管理员在原插件管理页上传 ZIP 或通过 GitHub 仓库导入并确认来源可信后，包出现在对应功能分组的“可安装的插件”；点击“安装”才会执行可信入口 `validate_config` 与描述符收集并启用。列表、停用及移除仅读取声明/快照，不执行入口代码。

- `POST /api/v1/plugins/import`：原始 ZIP 请求体、`Content-Type: application/zip`、`X-HMS-Plugin-Trust: confirmed`；附加查询参数 `?allow_upgrade=true` 支持同 ID 原地热升级。
- `POST /api/v1/plugins/{plugin_id}/upgrade`：同 ID 事务化原地热升级（校验包内容、迁移兼容配置、逐出旧模块缓存并保留沙箱数据与 KV/密文）。
- `GET /api/v1/plugins/{plugin_id}/host-status`：查询插件的宿主激活态、`host_*` 授权能力、沙箱磁盘占用、KV/密文/审计键数量与定时任务状态。
- `POST /api/v1/plugins/github/inspect`、`POST /api/v1/plugins/github/import`（仅支持官方公开 GitHub 仓库匿名拉取，导入需 `X-HMS-Plugin-Trust: confirmed`）、`DELETE /api/v1/plugins/github/packages/{plugin_id}`（仅限清理已移除未安装的外部包）。
- 同 ID 且同完整 ZIP SHA256 的手动重试返回当前状态；同 ID 异包在不带 `allow_upgrade=true` 时返回 409。内置插件 ID 始终禁止被外部包覆盖。
- 卸载删除（`DELETE /api/v1/plugins/{plugin_id}`）触发 `on_disable`、注销定时任务、退订事件、关闭后台任务并彻底清除对应沙箱目录与 `hms.plugin.<id>.*` 设置；重启服务从数据库 `hms_plugin_packages` 表恢复所有已导入包（`source` 与原 `archive`），无需复制代码到容器或重建镜像。
