# 只读元数据适配器

HMS 当前实现 `search(title, year, media_type) → get_details(external_id, media_type)`。源码合同见 [`metadata.py`](../../backend/hms/metadata.py)、[`metadata_service.py`](../../backend/hms/metadata_service.py) 和 [`registry.py`](../../backend/hms/plugins/registry.py)。它只返回候选与详情，不自动匹配、合并、enrich、入库或写索引；媒体文件识别、AI 识别、季集详情、播放器与阅读器均不属于此接口。动漫的分类及系列归属规则仍待确定。

## Provider 与显式 facet

```python
class MetadataProvider(Protocol):
    async def search(self, *, title: str, media_type: str, year: int | None = None,
                     limit: int = 20) -> list[MetadataItem]: ...
    async def get_details(self, *, external_id: str, media_type: str) -> MetadataItem | None: ...
```

插件通过两个明确方法提供此能力：`metadata_sources() -> list[dict]` 与 `metadata_provider_for(source_key) -> MetadataProvider`。这不是任意 manifest；registry 不猜测普通 `search()` 的意义。独立元数据插件使用 `kind="scraper"`。现有 TMDB 保持 `kind="poster_source"` 和同一 `plugin_id`，增加此可选 facet；同一个插件可在海报与元数据功能组展示，安装、启停、删除和设置仍是一份，不能复制 Key 或安装实例。

完整可执行示例为 [`metadata_adapter.py`](examples/metadata_adapter.py)，其 descriptor 为：

```python
{"schema_version": 1, "key": "example-music", "plugin_id": "example-music",
 "label": "Offline music metadata", "namespace": "offline-music",
 "supported_media_types": ["music_album", "music_track"],
 "capabilities": ["search", "details"],
 "configured": True,
 "default_limit": 20, "max_limit": 100}
```

`supported_media_types` 与 `capabilities` 独立声明，不以某个 media type 推断 search/details。两者非空且不得重复；支持 `movie/tv/music_album/music_track/book/book_volume/book_chapter`。书、卷、章当前只有公共 schema，没有真实内置来源。不同来源可以支持同样类型，也可以共享外部 namespace；source key 必须在元数据 catalog 中唯一，不能把 namespace 当 source key。descriptor 的 plugin_id 必须匹配所属类。

`configured` 只表示必需配置齐备，不代表上游健康。default_limit 为1–max_limit，max_limit 为1–100；返回数不得超过请求 limit。当前 search 是有界候选集，没有分页与全量计数承诺。

## DTO、身份与值语义

`MetadataItem` 是严格 Pydantic DTO，拒绝额外字段与隐式类型转换。顶层 `schema_version=1`；`extension` 使用 `type` 判别联合和独立 `version=1`，不得塞入任意 provider payload。

| 公共字段 | 合同 |
| --- | --- |
| `source_key/namespace/media_type/external_id` | 四维主身份；每项必须与调用 source/type 一致，详情还须与请求 ID 完全一致 |
| `title` | 必填非空、非纯空白文本，最多512字符 |
| `year/release_date` | 可选；year 1–9999，release_date 为有效 YYYY-MM-DD；不要求音乐或书籍强制有年份 |
| `original_title/overview/languages/genres` | 文本或有界文本列表；overview 最多20000字符 |
| `cover_url/backdrop_url` | 原始 HTTP(S) 图片 URL；不带账号信息，HMS 不自动抓取、解析 DNS 或代理 |
| `external_ids` | 必填非空 namespace+external_id 列表，必须包含主 namespace/ID；不要求 TMDB ID |
| `field_sources` | 已知公共字段或 `extension.<已知字段>` 到四维身份的映射；当前每个值必须等于本项主身份 |
| `extension` | 可选 typed v1 扩展，type 必须等于主 media_type |

external_id 为不透明字符串（1–256字符，不得纯空白或带控制字符）；不能转整数、拆冒号、按斜线分路径、strip 后改写或凭标题生成。示例使用 `album:demo/one`、`track:demo/one`，通过 details 查询参数原样往返。source_key 是 HMS 路由，namespace 表示外部标识体系；不能伪造其他来源身份，不能用 secondary external_ids 冒充主来源或暗示已合并。

`None` 表示缺失或未知；`""` 表示明确的空文本；`[]` 表示明确空集合。不要把未知强制变成空集合，也不要用空值填充“已知来源”。field_sources 只对实际已知字段声明 provenance，禁止任意路径、外部 payload 字段或其他身份。`extension.album` 自身的字段来源仍是当前 track；其引用值则是 album 的 typed 四维身份。

| 扩展 type/version | v1 字段 |
| --- | --- |
| movie/1 | runtime_minutes、credits、credits_truncated |
| tv/1 | season_count、episode_count、credits、credits_truncated |
| music_album/1 | 必填 artists，label、track_count |
| music_track/1 | 必填 artists，duration_seconds、album、disc_number、track_number |
| book/1 | 必填 authors，publisher、isbn |
| book_volume/1 | book、volume_number、volume_title |
| book_chapter/1 | book、volume、chapter_number、chapter_title |

album/book/volume 引用分别只接受对应 music_album/book/book_volume 类型；这只是外部关系引用，不创建库内媒体或自动查询关联详情。credits 最多100项，每项有 name/role 和可选 character；适配器若截断，必须明确 `credits_truncated=True`。

## 真实 HMS API 与执行边界

- `GET /api/v1/metadata-sources`：认证后只返回用户获准读取且启用安装的 sources。
- `GET /api/v1/metadata-sources/{source_key}/search?title=...&media_type=...&year=...&limit=...`：data 包含 schema_version/source_key/namespace/media_type/items/total/total_kind/limit/status。total_kind 固定 returned，status 为 ready 或 empty。
- `GET /api/v1/metadata-sources/{source_key}/details?external_id=...&media_type=...`：data 包含 schema_version/source_key/item。用查询参数编码 opaque ID，不构造 ID 路径。

未知或来源不支持的 media_type、未配置来源为400；未获来源权限、停用为403；不存在来源或详情为404；查询途中来源配置发生变化为409（请重新查询）；超额并发为429；失效上游响应为502，超时为504。HTTP 查询基础校验也可能返回400。失败不能伪装为成功空结果；异常消息、原始响应、Key 和私有 URL 均须脱敏。

executor 每次最多20秒、每用户最多2个并行操作，无无界队列。执行前及回包前复验会话、权限、安装/启用、配置、类型与 capability；派发时使用实际factory实例同一配置的私有深拷贝快照，配置从A改为仍有效的B也返回409且不返回旧结果，同值不拒绝。快照不落库、不回显配置或敏感指纹；连接取消会取消并 await provider 任务，provider 不应吞掉取消。core 再校验 DTO、主身份与 limit，不向 provider 传数据库、索引或写操作接口。同步写库或未被取消的后台线程不是此合同允许的实现方式。

## 离线验收与 TMDB 证据

从根目录运行：

```sh
PYTHONPATH=backend backend/.venv/bin/python docs/developers/examples/metadata_adapter.py
backend/.venv/bin/python -m pytest -q backend/tests/test_developer_examples.py backend/tests/test_metadata_api.py backend/tests/test_tmdb_metadata.py
```

示例用完全独立的 `form/caption/performers/release_ref` synthetic wire schema 映射音乐 DTO，空 config 可运行，label 仅作展示前缀。它 patch reviewed catalog，显式创建隔离 PostgreSQL 测试 Settings（`HMS_DB_URL`）并进入/退出 app lifespan，通过真实 HMS 登录和 ASGI API 执行 search→details。默认 app 的导入不启动生命周期；不读取正常数据库、旧凭据，不请求真实 HTTP 或图片。

TMDB 的协议参考为官方 [search/multi](https://developer.themoviedb.org/reference/search-multi)、[movie details](https://developer.themoviedb.org/reference/movie-details)、[TV details](https://developer.themoviedb.org/reference/tv-series-details) 与 [append_to_response](https://developer.themoviedb.org/docs/append-to-response)。当前适配器只提供 movie/tv：search/multi 固定第一页，本地过滤媒体类型；year 提示保留未知年份，已知年份允许±1。详情 GET movie/{id} 或 tv/{id}，append credits,external_ids；语言固定 zh-CN，不复制旧项目 proxy/language 配置。复用 TMDB 现有 api_key，无 Key 时元数据不可调用，海报的无 Key HTML 行为独立保留。credits 取最多100项并声明截断。离线 fixture 验证不是有效真实 Key 的联调证明。

Web工具菜单的“元数据查询”沿用旧资源弹窗样式，来源声明决定类型选项与search/details入口；无权限/未配置明确显示，不查询其他来源兜底。图片只显示原URL，不自动下载或载入。只有details能力的来源可按opaque编号查询。

Web已提供[元数据详情到显式本地登记](metadata-media-registration.md)：Admin从当前详情预填原媒体表单，明确保存才创建，不新增后端接口或自动enrich，身份唯一冲突不合并。
