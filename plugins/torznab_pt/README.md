# Torznab / PT 站点资源源插件 (SDK v1)

标准外部 `resource_source` 插件包，兼容 Jackett、Prowlarr 及标准 Torznab XML/RSS 索引接口：
- 搜索返回列表阶段强制使用延迟解析（`requires_resolution=True`），**绝不在搜索响应中暴露 API Key、Cookie 或 Passkey**；
- 推送下载时由 HMS 服务端调用 `resolve_payload()` 带凭据抓取 `.torrent` 二进制文件，包装为 `DeliveryPayload(kind='blob')` 直接投递给 qBittorrent 等下载器插件（或切换 `download_mode=uri` 返回下载链接）。
