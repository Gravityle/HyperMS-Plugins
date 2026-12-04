# HyperMS 插件开发文档导航

本目录收录 **HyperMS Plugin SDK v1（`sdk_version = 1`）** 独立插件包的权威开发规范、能力契约与打包示例。所有外部插件与官方独立插件均无需修改 HMS 核心源码，通过 ZIP 导入或 GitHub 仓库声明导入即可加载与零残留卸载。

## 1. 快速入门与打包规范

- [**Plugin SDK v1 与核心宿主基础设施规范**](plugin-sdk-v1.md)：`hms.sdk.v1.*` 允许导入边界（AST 白名单）、`PluginContext` 七项受控宿主能力（`host_fs` / `host_storage` / `host_http` / `host_scheduler` / `host_notify` / `host_events` / `host_tasks`）、生命周期钩子与卸载零残留契约。
- [**外部插件包与 GitHub 仓库导入规范**](plugin-packages.md)：七大插件类型、`manifest.json` 合同（`format_version` 1/2/3）、多文件子模块 `modules/*.py` 规则、延迟载荷交付（`resolve_payload` / `DeliveryPayload`）及必需的根目录 `hyperms-plugins.json` 声明规范。
- [**离线预检与确定性打包工具**](plugin-package-tools.md)：构建与离线验证插件 ZIP 包的方法与边界说明。
- [**独立插件发布与再打包指南**](plugin-release-repackaging.md)：插件版本更新、发布打包及校验摘要流程。
- [**AI 辅助开发工作流与验收清单**](ai-workflow.md)：标准化插件需求拆解、契约自检与上线验收步骤。

## 2. 通用规范与扩展类型

- [**公共规范**](public-spec.md)：模块职责边界、metadata、DTO、标准错误码、安全边界与生命周期。
- [**扩展类型的真实接口与接入方法**](extension-types.md)：海报源、搜索源、刮削源、网盘、下载器、媒体服务器与消息接入协议概览。
- [**插件双类型与内容类型映射**](plugin-types.md)：`kind`、支持的内容类型与自动资源匹配逻辑。
- [**插件分组与设置弹窗映射**](plugin-settings-ui.md)：`config_fields`、`encrypted_config_fields` 与前端动态设置表单生成规则。
- [**插件用户私有认证合同（v1/v2/v3）**](plugin-auth.md)：`password_form`、`qr_code` 与 `interactive_login` 认证规范。
- [**官方内置插件实现差异对照**](builtin-differences.md)：豆瓣、TMDB、盘搜、115、Emby、Jellyfin 的协议实现差异。
- [**版本、兼容规则与变更记录**](CHANGELOG.md)：SDK v1 演进及契约变更摘要。

## 3. 各领域能力专项合同

### 海报源与元数据
- [**海报源与资源源绑定合同**](poster-resource-bindings.md)
- [**通用元数据适配器开发规范**](metadata-adapters.md)

### 网盘、链接识别与媒体服务器
- [**适配器纯链接识别合同**](link-recognizers.md)
- [**管理员自有文件资源合同**](file-resources.md)
- [**自有网盘全量索引合同**](drive-index.md)
- [**网盘分享临期提醒边界**](drive-plugin-expiry.md)
- [**网盘转存范围与能力合同**](drive-plugin-transfer.md)
- [**网盘目录增量监听合同**](drive-plugin-index-watch.md)
- [**STRM、播放与 WebDAV 插件对齐合同**](drive-plugin-media-delivery.md)
- [**Emby / 通用媒体服务器连接与库读取**](media-server-connections.md) · [**库列表**](media-server-libraries.md) · [**全局计数**](media-server-counts.md) · [**Emby 单库计数**](emby-library-count.md)
- [**Jellyfin 独立连接规范**](jellyfin-connections.md) · [**Jellyfin 库列表与观察总数**](jellyfin-libraries.md)

### 互联、机器人与消息接入
- [**互联、公告、机器人与消息接入契约**](peer-bot-notification-parity.md)

## 4. 独立插件包完整示例

- [**`examples/plugin_auth_demo/`**](examples/plugin_auth_demo/README.md)：带认证与多文件组织的独立插件包可运行示例。
- [**`examples/offline_home_demo/`**](examples/offline_home_demo/README.md)：离线首页推荐源与交互演示完整插件包。
