# Emby：指定库的电影或电视剧数量

现有库列表中，只有真实声明library_item_count能力的插件显示“读取数量”。当前仅Emby支持电影库与电视剧库；其他类型明确暂不支持。手动点击一行才读取该库，不自动扫描所有库，不复用[全局分类计数](media-server-counts.md)填行，也不混加影片总数。权限、Key保管和清理沿用[连接核心](media-server-connections.md)。

## 独立合同

真实定义：[library_count_contracts.py](../../backend/hms/media_servers/library_count_contracts.py)，在[静态catalog](../../backend/hms/media_servers/catalog.py)单独注册MediaServerLibraryCountProvider。主kind、connection/libraries/counts或任意manifest字段均不暗授此能力。metadata固定按connection/libraries/counts/library_item_count导出实际注册项，Jellyfin仍只有前三项。

```python
class ReadLibraryItemCount(Protocol):
    async def library_item_count(self, *, library_id: str, offset: int = 0, limit: int = 20) -> LibraryItemCount: ...
```

LibraryItemCount严格、冻结、拒绝额外字段；必需library_id、offset、limit、state、collection_type、item_type、count。ID非空、1–256字符、无控制字符，offset为0–1000000、limit为1–100的严格整数。state为ok/authentication_failed/forbidden/unreachable/invalid_response/unsupported/not_observed。

ok只允许movies→Movie或tvshows→Series，count为0–2147483647严格整数或None。缺失/null代表未知，实际0显示零，bool/浮点/数值字符串/负数/溢出均拒绝。所有失败状态collection_type/item_type/count均None。core重建DTO并绑定请求ID/页，拒绝反射Key、地址或密文；不导出Items、库路径或其它详情。

## Admin API 与观察边界

`GET /api/v1/media-servers/{provider_key}/library-item-count?library_id=<opaque>&offset=0&limit=20`。library_id必需，各参数只出现一次；只接受这三项，拒绝client类型、UserId/IsFavorite、任意URL及未知query。ID放URLSearchParams编码的query值，允许斜杠、问号及Unicode，不拼入路径或强转数字。

```json
{"success":true,"data":{"provider_key":"emby","configured":true,"state":"ok","available":true,"library_id":"opaque:library/one","offset":0,"limit":20,"collection_type":"movies","item_type":"Movie","count":0,"scope":"library","total_kind":"reported","snapshot_consistent":false,"checked_at":2000000000}}
```

scope固定library、total_kind固定reported；offset/limit指本次用于验证库身份的库页，不是影片分页参数。未配置本地返回unconfigured、count及类型None、checked_at=None，不解密/创建reader。要求有效Admin会话；所有操作共享原限时/并发和fresh会话/代际复验。上游401是结果authentication_failed，HMS当前401才触发登出。响应no-store，不持久化统计。

一次操作先重新观察当前[库页](media-server-libraries.md)，按ID找到库，再由服务器CollectionType决定单位。若本次页未观察到该ID，返回not_observed，不请求Items、不扫描其它页，也不据此断言库已删除。类型未知、混合或本片未支持则unsupported。UI响应必须与当前行ID/页/单位一致；类型变化要求重新读取列表。翻页、重试列表、草稿、关闭/卸载取消清空；晚到401隔离，失败不保留旧数值。

## 固定Emby请求

同一个隔离client、整个10秒预算：

1. `GET {base}/emby/Library/VirtualFolders/Query?StartIndex={offset}&Limit={limit}`，完整验证本页，按ID选择，限1MiB。
2. 仅对支持类型发 `GET {base}/emby/Items?ParentId={library_id}&Recursive=true&IncludeItemTypes=Movie|Series&StartIndex=0&Limit=1`。

固定X-Emby-Token、无默认Cookie/auth、环境代理、重定向、fallback、登录、扫描或refresh。每个body沿用1MiB及严格JSON深度/节点预算，owned client/response始终awaited close。库前置失败不请求Items，未配置零请求。

Items必须为列表、最多1个对象；如果存在StartIndex，必须严格整数0。TotalRecordCount缺失/null为未知，非法数字整次失败；明确0却返回非空Items同样无效。只读取服务器报告的类型筛选总数，不按当前Items长度或跨页累加推导。401/403/404/5xx及异常沿用认证失败/禁止/unsupported/不可达/无效状态。

依据官方[Items查询](https://dev.emby.media/reference/RestAPI/ItemsService/getItems.html)及[库页Query](https://dev.emby.media/reference/RestAPI/LibraryStructureService/getLibraryVirtualfoldersQuery.html)。这是指定ParentId与类型的报告数量，不是唯一作品数、物理文件数或集数。库页与Items是两次观察，snapshot_consistent=false，不保证原子快照或与其它客户端一致；GET可能触发平台内部缓存，不承诺平台零内部副作用。

扩展的[Emby离线例子](examples/media_server.py)用真实认证API、生产reader和MockTransport，连接1次、库页1次、全局counts1次、本库计数2次，共5次固定GET。全部合成Key/隔离数据库。Jellyfin本facet、在库匹配、季集查询及真实版本/反代兼容性仍待独立实现或联调。
