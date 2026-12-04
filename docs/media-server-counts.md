# 媒体服务器：全局分类计数

Emby/Jellyfin在插件设置中提供独立“读取分类计数”按钮。打开、保存、启用、连接检查和读取库列表均不自动取计数。只显示服务器报告的电影（部）、电视剧（部）与单集（集）；不混加成“影片总数”，不把全局数填到媒体库行。连接及凭据生命周期见[连接合同](media-server-connections.md)，库条目分页见[库列表合同](media-server-libraries.md)。

## 独立能力与DTO

[静态 catalog](../../backend/hms/media_servers/catalog.py)的 MediaServerCountsProvider 独立提供 counts facet；主kind、connection、libraries 或任意manifest字段均不暗授此能力。metadata的 media_server_capabilities 按 connection/libraries/counts 顺序列出实际注册项，不创建reader、不解密。

[真实合同](../../backend/hms/media_servers/count_contracts.py)：

```python
class ReadCounts(Protocol):
    async def counts(self) -> ServerCounts: ...
```

ServerCounts严格、冻结、拒绝额外字段：state为ok/authentication_failed/forbidden/unreachable/invalid_response/unsupported；movie_count、series_count、episode_count均必需，但值可为None或0–2147483647的严格整数。bool、字符串、浮点、负数、溢出均失败。失败状态三个值必须全部None。core重建DTO，不能用model_construct绕过校验。

wire只提取MovieCount/SeriesCount/EpisodeCount，至少存在一个识别字段；缺失或null保持未知，三个已出现的null可合法表示全部未知。空对象或只有其它类型统计无效，其它合法统计被丢弃。未知显示“未知”，只有实际整数0显示“0 部/集”，不从失败推导零。

## Admin API

`GET /api/v1/media-servers/{provider_key}/counts`，拒绝任何query，包括UserId/IsFavorite/ParentId及分页参数。未配置时只返回本地unconfigured，不解密或创建reader；要求有效Admin会话。响应no-store：

```json
{"success":true,"data":{"provider_key":"emby","configured":true,"state":"ok","available":true,"scope":"server","total_kind":"reported","snapshot_consistent":false,"movie_count":0,"series_count":null,"episode_count":12,"checked_at":2000000000}}
```

scope始终server，total_kind始终reported，不提供total_items/total或求和。失败计数全null，available=false；未配置checked_at=null。上游401作为authentication_failed结果，不冒充HMS401；HMS当前权限、会话、配置代际冲突与预算仍使用核心HTTP错误。各操作共享同一限流、15秒执行预算、fresh重验和awaited close，无跨外部await的数据库事务。

Web按真实facet显示按钮。读取前清空旧结果；草稿、上下文变化或关闭取消并清空，晚到401不能影响新上下文。读取时间只说明本次观察；不保证远端原子鉴权、快照、文件去重或与其它客户端统计完全相同。

## 固定平台协议

Emby单次 `GET {base}/emby/Items/Counts`，沿用根前缀规则与X-Emby-Token；不附加query、不提前读Info。依据官方[Items Counts](https://dev.emby.media/reference/RestAPI/LibraryService/getItemsCounts.html)。

Jellyfin按官方v12.2独立根路径与现代MediaBrowser Authorization，固定同一client执行 `System/Info → Items/Counts → System/Info`。前后StartupWizardCompleted均严格True，名称/版本一致；前置失败不读Counts，后置失败/变化丢弃全部数值。Counts自身要求授权，仍保留既有初始化观察边界；不调用Public或旧Emby路径。协议依据[Jellyfin LibraryController](https://github.com/jellyfin/jellyfin/blob/v12.2/Jellyfin.Api/Controllers/LibraryController.cs)，版本边界见[Jellyfin连接](jellyfin-connections.md)。

每个body限1MiB，严格JSON深度64/节点100000，单适配操作共享10秒预算（Jellyfin三GET合用）。401/403为认证失败/禁止，Counts404为unsupported，Info404仍invalid_response，5xx/网络为unreachable，其它错误或非法body为invalid_response。无fallback、登录、扫描、refresh、缓存或文件请求。GET可能触发平台内部缓存行为；这里只保证未调用修改/扫描API。

[Emby示例](examples/media_server.py)及[Jellyfin示例](examples/jellyfin_connection.py)使用真实认证API、生产reader和MockTransport，分别累计5次（含指定库计数）与8次固定GET，覆盖连接、库和计数。仅合成Key及隔离数据库；不代表真实服务器版本、反代、权限或统计一致性已联调。另有[Emby指定库电影/电视剧数量](emby-library-count.md)，不使用本全局接口替代；Jellyfin逐库数量及完整概览仍待迁移。
