# Jellyfin静态Key连接：独立协议及版本边界

Jellyfin 为第六个内置插件，主类型 media_server，已注册 connection 及[库列表](jellyfin-libraries.md)能力。管理员在插件设置保存服务根地址及已有 API Key 后手动检查；不登录/续期/创建 Key、扫描或同步；库读取是独立显式操作。凭据、权限、配置代际、限时/并发、事务释放和 awaited close 复用[连接核心合同](media-server-connections.md)。没有真实服务器或真实 Key 联调结论。

## 固定请求及成功条件

以官方 **v12.2** 源码契约为核验基线：固定 `GET {base_url.rstrip('/')}/System/Info`，完整保留反代前缀，不补 /emby、不改端口或尝试其它路径。只发送 `Authorization: MediaBrowser Token="<key>"`；不使用 X-Emby-Token、query Key、默认 Cookie/auth、环境代理或跳转。官方静态 API Key 分支会补齐缺失 Client/Device/DeviceId/Version，不需要HMS伪造用户会话身份。[AuthorizationContext](https://raw.githubusercontent.com/jellyfin/jellyfin/v12.2/Jellyfin.Server.Implementations/Security/AuthorizationContext.cs)

Key 仅接受 `[0-9a-f]{32}`，与官方 `Guid.NewGuid().ToString("N", InvariantCulture)` 生成格式一致，安全插入带引号 Token；引号、逗号、反斜杠、大写或其它形式会在保存/构造阶段拒绝，不自动转小写改变凭据。[v12.2 ApiKey](https://raw.githubusercontent.com/jellyfin/jellyfin/v12.2/src/Jellyfin.Database/Jellyfin.Database.Implementations/Entities/Security/ApiKey.cs)、[v10.10.7 ApiKey](https://raw.githubusercontent.com/jellyfin/jellyfin/v10.10.7/Jellyfin.Data/Entities/Security/ApiKey.cs)

HTTP200还必须 `StartupWizardCompleted is True`，以及合法的 ServerName/Version。首次设置未完成时，接口授权存在匿名例外，单纯200不能证明 Key 有效；false、null、字段缺失、数字1或字符串true都不能判 connected。只用当前这一响应，不附加 Public、用户或其它探测请求。[FirstTimeSetupHandler](https://raw.githubusercontent.com/jellyfin/jellyfin/v12.2/Jellyfin.Api/Auth/FirstTimeSetupPolicy/FirstTimeSetupHandler.cs)、[SystemManager](https://raw.githubusercontent.com/jellyfin/jellyfin/v12.2/Emby.Server.Implementations/SystemManager.cs)

**不保证旧版兼容**：v10.10.7 的受保护 System/Info 未赋 StartupWizardCompleted，会被此窄合同拒绝为 invalid_response；不将其 null 猜为已初始化，也不回退公共信息。[旧版实现](https://raw.githubusercontent.com/jellyfin/jellyfin/v10.10.7/Emby.Server.Implementations/SystemManager.cs)；官方12.0已移除 /emby、/mediabrowser 兼容路径并默认关闭 legacy auth，所以不能继承Emby路径/鉴权。[12.0发布说明](https://jellyfin.org/posts/jellyfin-release-12.0/)

401/403分别 authentication_failed/forbidden，5xx/网络超时为 unreachable，其余HTTP或正文不合法为 invalid_response，失败不携带名称/版本；HMS会话失效才HTTP401。Web提示明确检查版本、初始化状态和地址，不能把初始化字段缺失描述成Key认证失败。1 MiB/10秒、JSON MIME/identity、重复键/非有限数/Unicode/深度/节点预算、默认污染隔离与重复取消清理均按现已审查wire规则执行。Jellyfin和Emby只共享通用wire基础，平台路径/头/Key及成功条件独立，Jellyfin库读取独立实现，不继承Emby Query。

API Key 本身在平台授权中具备管理权限；HMS只保证本能力发出固定只读GET，不把它称作平台只读Key。HMS加密保管与公开掩码、purpose隔离、空值清除、删除清配置及共享密钥丢失保护均沿用既有核心。

## metadata及前端消费

公开插件 metadata 增加 `media_server_capabilities`，由[真实静态能力catalog](../../backend/hms/media_servers/catalog.py)按 plugin_id 导出，提供 connection/libraries/counts 三项，Emby另有独立[指定库数量](emby-library-count.md)facet，其它kind为空；未注册的自定义 media_server 类不会因kind自动获得能力。启停或未安装列表仍描述支持能力，实际执行继续由安装/启用和Admin guard控制；metadata不解密、创建reader或联网。

PluginConfigDialog仅在对应能力存在时显示操作。只有声明libraries才有库按钮、counts才有[分类计数按钮](media-server-counts.md)；移除该facet后API404且不创建reader，不能从kind推导支持。config_fields新增可选静态 help说明，由通用表单呈现并加入aria-describedby，Jellyfin在地址/Key字段说明v12.2和32位格式，帮助用户判断兼容条件，无平台ID前端分支。

运行[第十一个离线示例](examples/jellyfin_connection.py)：内存库/临时Key/真实ASGI API/生产Jellyfin reader+MockTransport，校验加密purpose、能力声明、未初始化拒绝后成功、连接及三请求库读取和注入客户端归属。它不会访问任何真实平台，也不证明旧版本、实际反代或管理员Key可用。
