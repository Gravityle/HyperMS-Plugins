# Jellyfin库列表：完整数组与本次观察总数

Jellyfin通过实际静态 libraries facet支持管理员显式库读取，沿用已有[库API](media-server-libraries.md)的offset/limit及当前页替换。媒体服务器metadata据实际catalog派生connection/libraries/counts，不因主kind自动授予能力。另有独立[全局分类计数](media-server-counts.md)，本库接口不提供每库条目数；仍无扫描、修改、同步或真实平台联调结论。

## 固定读取及初始化条件

官方v12.2 `GET /Library/VirtualFolders`没有查询参数，返回VirtualFolderInfo数组，没有分页或TotalRecordCount。控制器的FirstTimeSetupOrElevated在未完成初始化时存在匿名例外；裸库GET200不足以证明Key有效。因此一次reader.libraries操作使用同一个隔离客户端，固定顺序：

1. GET `{base}/System/Info`，严格确认StartupWizardCompleted为JSON true、ServerName/Version合法。
2. GET `{base}/Library/VirtualFolders`，完整接收并验证数组。
3. 再GET `{base}/System/Info`，相同严格条件且名称/版本与前次一致；失败或变化则丢弃所有库资料。

前置检查失败不请求库；库请求失败不导出数据，直接返回失败。每次翻页重新执行本次读取，不使用历史连接结果，不请求Public/Query，不回退/emby或其它路径，不登录/续期/创建Key。鉴权为[Jellyfin静态Key合同](jellyfin-connections.md)的MediaBrowser头；APIKey与默认Cookie/auth隔离。

**这只是同次操作前后观察到初始化条件成立**，三个远端请求不是事务，无法证明中间状态没有改变；不声称原子鉴权或数据快照。scope=page、snapshot_consistent=false保持此限制。旧版缺少初始化字段仍拒绝，不为读库放宽连接条件。

## 全数组验证及分页

整个适配器操作10秒，每个响应最多1 MiB、JSON深度64/节点100000；库数组另有10000条客户端保护上限，core仍用15秒和共享并发预算。资源关闭与重复取消必须await完成，清理可延长预算。任何响应、数组项、标识重复或预算错误都整次失败，不截断、不跳过，不只验证当前切片。

库根必须数组；共享wire解析只有显式array入口允许数组，Emby/连接默认仍必须对象。每项只投影ItemId→id、Name→name、CollectionType→collection_type，不接受缺失/非法标识，不合成或退回Id；ID在整份数组唯一。类型缺失/null/空字符串为None，未知合法短字符串保留。Locations、LibraryOptions及PathInfos/用户名密码等只在预算校验后丢弃，不导出或反射入错误。验证完成后再按offset/limit切片。

`total=len(完整验证数组)`、`total_kind="observed"`说明本次读取所得数量。Emby仍是上游报告的`reported`。LibraryPage增加严格reported/observed字段，默认reported保持既有输入兼容；静态provider固定其来源，core重建DTO后要求来源匹配provider，防止适配器冒称。失败/未配置仍total=None，但保留该provider的来源标记；has_more/next_offset按实际本页数量推进。

Web显示“本次读取到 N 个媒体库”，不显示成服务器报告或全部影片数；Emby继续原报告提示。当前页替换、准确offset历史回退/重试、变更清空/取消及晚到401隔离与原库消费者一致。boxsets/mixed显示合集/混合内容，未知名称使用自有属性映射，避免原型属性误显示。

401/403为authentication_failed/forbidden，库端点404为unsupported，5xx/网络超时为unreachable，其余HTTP/结构/后置不一致为invalid_response。前后System/Info的404保持其原invalid_response语义。任何失败无items或total，不缓存早先成功资料。

## 官方证据与范围

契约依据[版本化OpenAPI 12.2](https://api.jellyfin.org/openapi/stable/jellyfin-openapi-12.2.json)、[LibraryStructureController](https://github.com/jellyfin/jellyfin/blob/v12.2/Jellyfin.Api/Controllers/LibraryStructureController.cs)、[VirtualFolderInfo](https://github.com/jellyfin/jellyfin/blob/v12.2/MediaBrowser.Model/Entities/VirtualFolderInfo.cs)及[FirstTimeSetupHandler](https://github.com/jellyfin/jellyfin/blob/v12.2/Jellyfin.Api/Auth/FirstTimeSetupPolicy/FirstTimeSetupHandler.cs)。10000条/响应预算是HMS保护，不是平台保证。

该GET未触发scan/refresh任务；官方读取内部可能首次创建目录或填充缓存，不能承诺服务器内部零副作用。HMS只调用固定读取API，不发库修改或扫描操作。[LibraryManager](https://github.com/jellyfin/jellyfin/blob/v12.2/Emby.Server.Implementations/Library/LibraryManager.cs)

扩展的[离线示例](examples/jellyfin_connection.py)通过真实认证API、生产reader与MockTransport跑连接及三请求库读取，验证observed来源、白名单和原始Key不回传。所有协议与PG验收仅合成Key/隔离库；尚未使用真实服务器验证不同版本、反代或并发变更。
