# 媒体服务器库列表：显式单页读取

Emby 在同一插件配置弹窗提供“读取库列表”和上一页/下一页，使用已保存地址与加密 Key。进入弹窗、保存、启用和连接检查都不自动读取库列表；不先做 System/Info、登录或其它额外请求。连接、凭据及生命周期共用[媒体服务器合同](media-server-connections.md)；[Jellyfin库列表](jellyfin-libraries.md)另按完整数组和前后初始化观察实现；Emby电影/电视剧库另有[显式数量](emby-library-count.md)，Jellyfin逐库计数、扫描/刷新及同步仍未实现。

## 适配器合同

真实定义在 [library_contracts.py](../../backend/hms/media_servers/library_contracts.py)，能力在[独立静态 catalog](../../backend/hms/media_servers/catalog.py)声明；仅实现 ReadConnection 不会隐式获得库列表能力。

```python
class ReadLibraries(Protocol):
    async def libraries(self, *, offset: int = 0, limit: int = 20) -> LibraryPage: ...
```

LibraryItem 严格、冻结且拒绝额外字段，只有 id/name/collection_type；前两项非空字符串、最多256字符，类型可为 None 或最多64字符的非空字符串，均拒绝纯空白和控制字符。类型缺失不猜测电影类型，未知非空类型保留其平台值。

LibraryPage包含state/items/offset/limit/total和严格total_kind（reported/observed，默认reported）。state 为 ok、authentication_failed、forbidden、unreachable、invalid_response 或 unsupported；items 最多100、offset 为0–1000000整数、limit 为1–100整数，total 为0–1000000整数或 None，不接受 bool/数值字符串。失败必须 items=[]、total=None；成功必须有 total，当前页 ID 唯一、返回数量不超 limit、非空页的 offset+数量不超 total，不能在 offset<total 时返回空页。offset 已达/越过 total 的合法空页表示远端列表可能变化。

core 重建 DTO、校验 offset/limit 与当前请求严格相同，拒绝伪造模型和 id/name/type 中反射当前 Key、完整服务器地址或密文。成功只代表本页结构校验成功；不缓存、写库、聚合跨页结果或声称完整快照。factory 接收 `(base_url, api_key)`，生命周期及清理同连接 reader；两个操作共享相同并发名额与限时，不能分别绕过限流。

## Admin API 与投影

`GET /api/v1/media-servers/{provider_key}/libraries?offset=0&limit=20`，只允许 offset/limit，各最多一个，拒绝未知参数、重复值、非十进制整数和越界。HMS当前Admin会话、插件状态及配置代际在每个异步边界复验。

```json
{"success":true,"data":{"provider_key":"emby","configured":true,"state":"ok","available":true,"scope":"page","total_kind":"reported","snapshot_consistent":false,"items":[{"id":"opaque:library/one","name":"Example library","collection_type":"movies"}],"offset":0,"limit":20,"total":3,"has_more":true,"next_offset":1,"checked_at":2000000000}}
```

has_more 只在 ok 且 offset+本次返回数量<total 时为 true；next_offset 按实际返回条数推进，短页不代表结束。失败/未配置均空 items、total=None、has_more=false、next_offset=None；未配置还 checked_at=None，无解密/factory/网络。响应均 no-store。

Emby总数为**服务器报告值**，Jellyfin为完整数组的**本次观察数量**；静态provider规定来源，core校验DTO匹配，不能转换为影片数量。scope=page、snapshot_consistent=false 说明远端未提供快照或稳定排序保证；翻页替换当前页，不把多页拼接伪装一致快照。当前页失败清除旧数据，重试保持准确 offset；回退记录实际历史 offset，不能按 limit 减法猜测。草稿、插件上下文变化或关闭会取消请求并清空状态，旧401不会影响新上下文。

## 固定 Emby 协议

一次只发 `GET {base}/emby/Library/VirtualFolders/Query?StartIndex={offset}&Limit={limit}`，仅在 root 未以 /emby 结尾时补前缀。使用 X-Emby-Token，沿用1 MiB/10秒/严格JSON、独立 headers、无 Cookie/auth 默认污染、无环境代理、无重定向及 awaited close。不回退旧裸 VirtualFolders，不取 Items 计数，不触发认证 POST、库刷新或扫描。

响应必须为对象，Items 为列表、TotalRecordCount 为严格整数；若存在 StartIndex 则必须匹配当前 offset。每项优先使用存在的 ItemId，否则使用 Id，标识必须合法字符串；不把非法标识转换数字或丢弃后伪称完整页。CollectionType 缺失/null/空字符串转 None。只白名单投影 id/name/type，Locations、LibraryOptions、PathInfos 的用户名/密码及其它字段全部丢弃。

上游401/403映射认证失败/禁止，404为 unsupported，5xx或网络超时为 unreachable，其它HTTP或正文异常为 invalid_response；均无库资料。上游401不触发HMS登出；HMS权限/会话、配置冲突、凭据不可用及预算错误仍按连接核心的HTTP错误处理。

依据官方 [VirtualFolders Query](https://dev.emby.media/reference/RestAPI/LibraryStructureService/getLibraryVirtualfoldersQuery.html)及[模型](https://dev.emby.media/reference/pluginapi/MediaBrowser.Model.Entities.VirtualFolderInfo.html)。官方未给最早支持版本、稳定排序、快照或服务端默认页大小保证；404明确告知版本可能不支持。旧“影片总数”混合类型和失败归零路径尚未迁移。

扩展后的[离线示例](examples/media_server.py)通过真实认证API、生产Emby reader和MockTransport验证一页、opaque ID、路径/密码不泄漏；全部合成数据。自动测试通过不等于真实Emby版本、Key、反代或并发远端编辑联调通过。
