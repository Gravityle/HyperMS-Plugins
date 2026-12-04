# 内置插件差异

这是公共规范与类型接口的差异表，不是另一套 SDK。共用要求只维护在 [公共规范](public-spec.md) 和 [类型接口](extension-types.md)。六个现有类在同一 reviewed catalog 中；不能因为某平台使用一种 payload 就将它硬编码进 core。

## 豆瓣：douban

代码：[`builtin_douban.py`](../../backend/hms/plugins/builtin_douban.py)、[`discovery.py`](../../backend/hms/discovery.py)。类型 `poster_source`，无 config，默认 `douban-tv`，另有 `douban-movie`。

- 复用 `DoubanDiscoveryProvider`，绑定 wrapper 拒绝推荐源错配；固定请求 `recent_hot`，上游每页20条，15秒请求、2 MiB 响应限制，第一页为空会延迟0.35秒再读一次。
- category/type_name 为上游参数；genre/year/min_rating/region 主要用于本页过滤，`region="全部"` 是不过滤哨兵。metadata 如实声明不支持排序，has_more 在本地过滤之前决定。
- 评分取实际值，不将已是10分制的评分再除10；原始文本对象不会被 stringify 到公开字段。
- 图片仅允许精确 `https://img数字.doubanio.com/view/photo/字母数字下划线/public/p数字.(jpg|jpeg|png|webp)`，不接受端口/query/fragment/编码/替代域；返回公开 Referer 和 User-Agent，mode 为 `requires_headers`，允许受控 Web 回退。
- 适配器内部的格式错误为 `DiscoveryResponseError(ValueError)`；推荐 HTTP 边界统一转换为安全502。不要把它误当成对所有插件要求的异常类型。

## TMDB：tmdb

代码：[`builtin_tmdb.py`](../../backend/hms/plugins/builtin_tmdb.py)。类型 `poster_source`，默认 `tmdb-editor-picks`，共五个 source（编辑精选、电影/剧集热门、电影/剧集高分）。

- 唯一 config `api_key` 为可选 password/sensitive 字符串；公开掩码仍不是数据库加密。
- 有 Key 使用 API（热榜/trending 或 Discover），支持 media_type、genre 数字ID、region 两位国家代码、year、min_rating、sort_by；高分榜通过 vote_average 排序和最低票数门槛实现。
- 无 Key 使用固定公开 HTML 列表，filters 为空；主动传 Discover 筛选会400，不悄悄忽略。此时编辑精选回退到正在播出剧集列表，total 未知为0，has_more 依页面下一页标记判断。
- 15秒请求、4 MiB 响应限制。HTTP 异常不回显 query URL，避免 API Key 泄露；图片仅精确 image.tmdb.org/t/p 的规定尺寸/扩展名，mode=`direct`、无 headers、允许受控回退。

TMDB 同时提供明确的只读 metadata facet，source=`tmdb`、namespace=`tmdb`；保持同一插件 ID、poster_source kind、api_key 与安装状态。元数据要求 Key，仅支持movie/tv，固定zh-CN；search/multi第一页后本地过滤type和year±1（未知年份保留），details追加credits/external_ids。元数据请求15秒/2 MiB，credits最多100并显式truncated。无Key海报HTML路径不提供元数据。官方协议及离线验证边界见[元数据适配器](metadata-adapters.md#离线验收与-tmdb-证据)，不复制旧proxy/language配置。

## 盘搜：pansou

代码：[`builtin_pansou.py`](../../backend/hms/plugins/builtin_pansou.py)、[`resource_links.py`](../../backend/hms/plugins/resource_links.py)。它是 `resource_source` 的一个实现；新增数据源先读 [通用数据源入口](extension-types.md#新数据搜索源resource_source) 与独立 records 示例。

- source key=`pansou`；config 只有 `api_url`，默认空导致 configured=False，调用报 ConfigurationError。管理员配置是刻意选择的 PanSou 服务目标，可为自建服务；不是公开图片 executor 的 SSRF 白名单。禁止在文档/测试填写私人服务地址或凭据。
- 地址须为无凭据、query、fragment、空白或反斜线的绝对 HTTP(S) URL；validator 自身上限2048，但通过 registry 更新仍受通用512字符限制。若非 `/api/search` 结尾，adapter 自动追加该路径。
- 固定 GET 查询 `kw` 与可选 `cloud_types`；协议是 `code=0` / `data.merged_by_type`。30秒整次预算、4 MiB 响应、最多100类型/2000上游项、identity JSON、不跟随重定向，fresh Request 不继承注入 client 凭据。
- 保持无分页 `pagination="none"`，`supports_cloud_types=True`；当前 `search(*, keyword, cloud_types=None, limit=50, page=None, cursor=None) -> list[ResourceCandidate]` 兼容旧调用，收到 page/cursor 会拒绝，不改变平台请求协议。这不是所有新数据源的分页约束。默认50/最大300；不同云类型队列轮流取，类型内按相关性、日期、大小和标题排序。
- URI 规范化由 adapter 使用 `normalize_candidate` 完成，core 不解析115/夸克 share、magnet 或 ed2k。115/夸克用分享 ID 去重，并优先保留含存取码的完整记录；magnet/ed2k 保留完整 URI 身份。这里只查询并返回链接，无有效性检查、转存或任务。
- 兼容路径 `/api/v1/library/resource-sources/pansou` 仅作旧 Web 投影，`force` 不绕过权限、启停或删除，也没有查询缓存可以绕过。

## 115：p115

代码：[`builtin_p115.py`](../../backend/hms/plugins/builtin_p115.py)、[`p115.py`](../../backend/hms/drives/p115.py)、[`p115_login.py`](../../backend/hms/drives/p115_login.py)。类型 `drive_adapter`、drive_type=`115`，普通 plugin config 为空，账号属于独立 core 模型。

- 所有网盘接口均要求有效管理员会话；完整规则和多账号 generation 机制见公共规范，禁止在 adapter 重写鉴权判断。
- 只读固定官方 HTTPS 目标：webapi.115.com/files、webapi.115.com/files/index_info、my.115.com/proapi/3.0/index.php；不引入平台 SDK，不允许配置任意读取 endpoint。缺 UID 时用根目录只读探测，不使用 SDK 的默认 uid。
- browse 聚合完整当前目录；30秒/100页/20000节点，页大小1000、响应4 MiB，路径/父子关系/count/offset/重复项严格校验。item 仅目录 breadcrumb（根目录为合成节点），不扫描文件、不 walk。
- 二维码目标固定 qrcodeapi.115.com；app 枚举 web/android/ios/tv/alipaymini/wechatmini，默认 android；token_data 恰好 uid/sign/time，PNG 不超过256 KiB且校验分块、CRC与尺寸。result 提取 UID/CID/SEID（可选KID），仅 ios 结果交换加 UPhone User-Agent。core负责期限、poll节流、owner、显式确认、替换、加密与撤权。
- 平台读取不修改打开时间（record_open_time=0），没有网盘写路由、下载、分享转存、磁力离线、任务、递归缓存或 STRM。扫码交换凭据属于管理员显式登录流程，自动化仅允许 synthetic fixture。
- 已有离线测试覆盖固定平台协议、core 会话权限、多账号隔离/限流、并发撤权、密钥失败和写路由缺失；真实扫码与真实账号读取未验证。固定 web API 对部分 app 登录 Cookie 可能不兼容，不能凭枚举 app 或离线成功宣称所有设备实测兼容。

## 适配器纯链接识别差异

能力注册在[`drives/link_recognizers/catalog.py`](../../backend/hms/drives/link_recognizers/catalog.py)，合同见[纯链接识别](link-recognizers.md)。P115Plugin以静态method显式提供share、magnet、ed2k，ED2K另声明空格文件名span扩展；共享protocol_tools由P115主动调用。三项均execution_supported=False，未迁移离线启动。magnet/ed2k采用handlers策略，供其它声明支持的适配器并列候选，不按账号或注册顺序选主。

夸克、阿里、百度、天翼、UC、123、迅雷、移动、PikPak、光鸭各在自己的owner模块声明分享格式，仅轻量识别，plugin_id=None、状态recognition_only，不属于六个完整插件的安装catalog。core不维护这些平台格式，也不自动兜底magnet/ED2K。115启停/卸载返回enabled/disabled/uninstalled；纯识别及管理员显式本地保存保持兼容，不读取账号或凭据、不联网，全部remote_status=not_checked。

## 115分享只读facet

P115Plugin.share_read_adapter()是静态无参延迟工厂，生成独立P115ShareReader，不构造完整插件或使用账号。p115.share由单独share_read_catalog注册，固定匿名GET share/snap；info与完整当前目录、严格投影、预算/错误和协议出处见[分享只读](share-readonly.md)。停用/删除禁止远端读取，纯识别兼容仍保留。其它十盘只有格式识别，不能因此读取目录。


## 管理员自有文件访问资料

已实现的独立合同、精确工厂及原URL＋必要头政策见[文件资源](file-resources.md)。真实115兼容性仍待联调。实现时同步保持第九个离线示例与协议/会话/迟到清理测试，不导出登录Cookie或请求文件内容。

## Emby：emby

主类型media_server，配置base_url/api_key，后者显式声明加密；管理员保存后点击固定受保护系统信息GET。地址允许明确配置的局域网和反代前缀，Key只在X-Emby-Token；默认不探测、不登录/续期、不刷新扫描；库列表仅按[显式分页](media-server-libraries.md)读取，另有独立[全局分类计数](media-server-counts.md)，不把全局数当逐库条目数；Emby另提供[指定库电影/电视剧数量](emby-library-count.md)，Jellyfin尚无此facet。独立协议和core权限/代际/清理合同见[媒体服务器连接](media-server-connections.md)。Jellyfin已独立注册连接及库列表，旧继承类不作为当前协议依据。

## Jellyfin：jellyfin

独立media_server插件、加密32小写hex Key、MediaBrowser Authorization与根System/Info；严格初始化完成条件，以官方v12.2为基线。连接、库列表及全局分类计数独立实现，不继承Emby的路径/头/库Query，旧10.10.7 null响应明确拒绝。详见[Jellyfin合同](jellyfin-connections.md)。
