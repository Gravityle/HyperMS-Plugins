# 媒体服务器静态 Key 连接检查

生产 catalog 当前注册 Emby 及独立的[Jellyfin连接](jellyfin-connections.md)。管理员在插件设置保存服务根地址和已有 API Key，再点击“检查连接”；打开页面、保存、启用、首页及搜索都不会自动请求服务器。Emby的[独立库列表](media-server-libraries.md)由另一个显式操作读取一页；另有独立[全局分类计数](media-server-counts.md)及[Emby指定库数量](emby-library-count.md)；用户名密码登录、令牌续发、Jellyfin每库条目计数、扫描、刷新、同步及用户管理尚未实现。

## 真实合同与接入

定义见 [contracts.py](../../backend/hms/media_servers/contracts.py)，平台实现见 [emby.py](../../backend/hms/media_servers/emby.py)。`ReadConnection.status(self)` 是异步方法，返回严格、冻结、禁止额外字段的 `ConnectionStatus`：

| 字段 | 约束 |
| --- | --- |
| state | connected / authentication_failed / forbidden / unreachable / invalid_response |
| server_name | connected 必须非空、最多256字符；失败必须 None |
| version | connected 必须非空、最多128字符；失败必须 None |

文本不得含控制字符或纯空白。core 会重建 DTO，拒绝伪造对象、额外字段、反射 Key/完整地址/密文的服务器名称。适配器不返回原始响应、headers 或完整地址。

插件使用单一 `kind="media_server"`，普通 `config_fields` 描述地址及密码字段；声明 `encrypted_config_fields = ('api_key',)` 选择 core 加密保管。生产 provider 必须另外加入 [静态能力 catalog](../../backend/hms/media_servers/catalog.py)：`MediaServerProvider(key, plugin_id, label, factory)`，factory 接收位置参数 `(base_url, api_key)`，生成具有 `__aenter__`、`__aexit__` 和 `status` 的 reader。公开media_server_capabilities从实际catalog导出，kind本身不授予所有操作。当前一个插件对应一个已保存连接，不支持多配置实例或任意 manifest。

不要在插件构造、metadata/listing 或配置保存中解密和联网。core 在授权和新鲜状态复验后按 plugin/field purpose 解密，明文只交给当前 reader。自建客户端必须关闭；注入客户端属于调用者，适配器不得关闭它。生产 Emby 每次 status 独立创建客户端；所有响应均 awaited close，包括取消和重复取消。清理可能延长15秒总读取预算，但并发名额直到清理结束才释放。

完整离线示例 [media_server.py](examples/media_server.py) 使用隔离 PostgreSQL 测试库（`HMS_DB_URL`）、临时密钥、真实认证 API、加密配置和生产 Emby reader 的 MockTransport，验证反代路径、固定 GET、Key 仅出现在请求头、客户端归属及公开投影。它不是外部插件安装接口。

## 配置及凭据

沿用 `PUT /api/v1/plugins/emby`，配置字段仅接收字符串。地址与 Key 都可为空；配置未完整时不建立 reader。公共非空 Key 显示 `********`，回传掩码保留原值，空字符串清空；删除清空配置，重新安装为空配置。

加密是显式选择能力，`encrypted_config_fields` 只能引用已声明的 sensitive 字段。core 将值保存为内部 Fernet envelope，以 plugin ID 和字段名绑定 purpose；内部 envelope、修订号不属于公开 API，也不接受客户端提交。配置及启停改变增加内部代际，禁止关/开或改回原值后接受旧读取结果。TMDB 等未声明加密的已有 sensitive 字段仍采用原 JSON 存储路径，掩码本身不构成加密。

共享密钥必须持久化并备份；若已有网盘 Cookie、二维码 token 或插件密文而密钥丢失，新增加密必须失败，不能生成替代密钥覆盖旧密文。清空/删除不需要解密，允许本地恢复操作。配置更新与海报绑定更新仍保持事务原子性。

## HTTP 与权限

`GET /api/v1/media-servers/{provider_key}/connection-status` 仅当前有效管理员；拒绝全部查询参数，不接受 URL、Key、method 或任意 path。返回 `Cache-Control: no-store`：

```json
{"success":true,"data":{"provider_key":"emby","configured":true,"state":"connected","available":true,"server_name":"Example library","version":"4.9-synthetic","checked_at":2000000000}}
```

未完整配置时 `configured=false,state="unconfigured",available=false`，名称、版本、时间均为 null，不解密/联网。已配置不意味着可达；只有本次受保护信息校验成功才 available。上游401/403分别是状态 authentication_failed/forbidden，不伪装 HMS 会话过期；HMS 当前会话失效才返回 HTTP401。停用403、未安装404、读期间配置/代际变更409、凭据不可用503、外部读取错误502、总预算超时504、并发超限429；错误不反射输入或上游正文。

core 全局最多4个、每用户最多1个，无队列、缓存或持久状态。解密、工厂、进入/读取/退出及投影前后复验当前会话、管理员、静态 provider、插件安装/启用和配置代际；每次读取结束数据库事务后才跨网络 await。断连取消并 awaited close，任何清理前授权/数据库错误都不得跳过关闭，新取消优先于原失败。

## Emby 协议与边界

管理员明确保存的 HTTP(S) 地址可指向局域网/本机，保留反代前缀；末尾已有 `/emby` 时不重复添加。固定 `GET {base}/emby/System/Info`、`X-Emby-Token`，不继承默认 Cookie/auth/环境代理，不跟随跳转，不使用 query Key。地址禁止 userinfo/query/fragment、控制字符、反斜杠及路径穿越编码；通用配置字段仍受512字符上限。该管理连接边界不修改海报公网资源防护。

单次协议读取10秒、正文最多1 MiB；仅接受 JSON、无内容编码、严格完整结构，拒绝重复键、非有限数字、无效 Unicode、深度/节点超预算及截断响应。只选择 ServerName/Version，额外平台字段丢弃。没有认证 POST、公共系统信息冒充 Key 验证、自动登录/重试改设备或隐式远程写。

协议依据为官方 [API Key 认证](https://dev.emby.media/doc/restapi/API-Key-Authentication.html)及[受保护系统信息](https://dev.emby.media/reference/RestAPI/SystemService/getSystemInfo.html)。旧库裸路径与当前 [VirtualFolders Query 分页](https://dev.emby.media/reference/RestAPI/LibraryStructureService/getLibraryVirtualfoldersQuery.html)不同，另片处理，失败不归零伪称完整。所有本片测试仅合成 Key/隔离库/MockTransport；不代表真实 Emby 版本、反代或账号联调通过。
