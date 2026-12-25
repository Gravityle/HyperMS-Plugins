# HyperMS-Plugins

HyperMS 官方独立插件源码与插件开发文档仓库。所有插件均基于 **HyperMS Plugin SDK v1（`sdk_version = 1`）** 开发，支持通过根目录声明文件 `hyperms-plugins.json` 在 HyperMS 后台一键识别、校验、安装、原地热升级与零残留卸载。

## 1. 官方标准插件清单（`plugins/`，共 12 个）

| 插件 ID | 名称 | 类型 | 版本 | 源码目录 | 说明 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `douban` | 豆瓣 | `poster_source`（海报来源） | `1.0.0` | [`plugins/douban`](plugins/douban) | 豆瓣热门电影、剧集、综艺与片单推荐来源 |
| `tmdb` | TMDB | `poster_source`（海报来源） | `1.0.4` | [`plugins/tmdb`](plugins/tmdb) | TMDB 推荐列表与影视元数据只读适配器 |
| `pansou` | 盘搜 | `resource_source`（数据搜索源） | `1.0.2` | [`plugins/pansou`](plugins/pansou) | PanSou 网盘及磁力/ED2K 资源聚合搜索源 |
| `torznab_pt` | Torznab / PT 站点 | `resource_source`（数据搜索源） | `1.0.0` | [`plugins/torznab_pt`](plugins/torznab_pt) | Torznab / PT 站点种子与磁力聚合资源搜索源（支持延迟载荷交付） |
| `emby` | Emby | `media_server`（媒体服务器） | `1.0.3` | [`plugins/emby`](plugins/emby) | Emby 媒体服务器连接、媒体库与计数适配器 |
| `jellyfin` | Jellyfin | `media_server`（媒体服务器） | `1.0.3` | [`plugins/jellyfin`](plugins/jellyfin) | Jellyfin v12.2 媒体服务器连接、媒体库与计数适配器 |
| `feiniu` | 飞牛影视 | `media_server`（媒体服务器） | `1.0.3` | [`plugins/feiniu`](plugins/feiniu) | 飞牛影视（fnOS Trim Media）媒体服务器连接、媒体库与计数适配器 |
| `jiyingshi` | 极影视 | `media_server`（媒体服务器） | `1.0.3` | [`plugins/jiyingshi`](plugins/jiyingshi) | 极影视（UGREEN/NAS 极空间影视服务）连接与媒体库适配器 |
| `p115` | 115网盘 | `drive_adapter`（网盘适配器） | `1.1.11` | [`plugins/p115`](plugins/p115) | 115 网盘扫码登录、目录读取与全量索引、分享转存与链接识别（含 `modules/*.py` 多文件模块化结构） |
| `quark` | 夸克网盘 | `drive_adapter`（网盘适配器） | `1.1.9` | [`plugins/quark`](plugins/quark) | 夸克网盘扫码登录、目录浏览、分享只读、转存与链接识别适配器 |
| `guangya` | 光鸭网盘 | `drive_adapter`（网盘适配器） | `1.1.9` | [`plugins/guangya`](plugins/guangya) | 光鸭网盘目录读取、分享浏览、转存与链接识别适配器 |
| `qbittorrent` | qBittorrent | `downloader_adapter`（下载器） | `1.0.1` | [`plugins/qbittorrent`](plugins/qbittorrent) | qBittorrent 下载器连接校验、任务队列控制、下载目录读取与磁力/种子推送 |

## 2. 官方扩展插件清单（`extensions/`，共 5 个）

| 插件 ID | 名称 | 类型 | 版本 | 源码目录 | 说明 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `telegram-user` | Telegram 个人号 | `resource_source`（数据搜索源） | `1.0.0` | [`extensions/telegram-user`](extensions/telegram-user) | 个人号扫码与两步验证，搜索已加入广播频道帖子中的网盘、磁力和 ED2K 资源 |
| `telegram-messaging` | Telegram 消息接入 | `messaging_adapter`（消息接入） | `1.0.0` | [`extensions/telegram-messaging`](extensions/telegram-messaging) | 独立消息接入：机器人回调、会话回复、通知及按需长连接 |
| `wechat-messaging` | 企业微信应用消息接入 | `messaging_adapter`（消息接入） | `1.0.0` | [`extensions/wechat-messaging`](extensions/wechat-messaging) | 独立消息接入：企业微信应用回调、会话回复与通知推送 |
| `wecom-aibot-messaging` | 企业微信智能机器人消息接入 | `messaging_adapter`（消息接入） | `1.0.0` | [`extensions/wecom-aibot-messaging`](extensions/wecom-aibot-messaging) | 独立消息接入：智能机器人长连接与消息交互 |
| `feishu-messaging` | 飞书消息接入 | `messaging_adapter`（消息接入） | `1.0.0` | [`extensions/feishu-messaging`](extensions/feishu-messaging) | 独立消息接入：飞书机器人长连接、会话回复与通知 |

## 3. 在 HyperMS 中直接导入

1. 打开 HyperMS 管理后台 → **插件管理**。
2. 在「从 GitHub 仓库导入插件」输入框中**直接粘贴本仓库地址**（例如 `https://github.com/Gravityle/HyperMS-Plugins`，或子目录如 `https://github.com/Gravityle/HyperMS-Plugins/tree/main/plugins`、`.../tree/main/extensions`），无需手动打包或粘贴 `.zip` 下载链接。
3. 点击 **识别仓库**，确认根目录声明文件 `hyperms-plugins.json` 校验通过后，勾选需要的插件并确认来源可信，点击 **从仓库导入** 并在列表按需安装（升级已有插件时勾选允许覆盖更新即可）。

## 4. 插件开发文档

开发者（含 AI 辅助开发）编写自定义 HyperMS 插件请直接查阅 [`docs/`](docs/README.md)：

- [**文档总导航（`docs/README.md`）**](docs/README.md)
- [**Plugin SDK v1 与宿主基础设施规范**](docs/plugin-sdk-v1.md)（`hms.sdk.v1.*` 允许导入白名单与七项 `host_*` 能力）
- [**外部插件包与 GitHub 仓库声明规范**](docs/plugin-packages.md)（七大类型、`manifest.json`、`modules/*.py` 与 `hyperms-plugins.json` 规范）
- [**插件认证合同（v1/v2/v3）**](docs/plugin-auth.md)
- [**AI 辅助开发工作流与验收清单**](docs/ai-workflow.md)
- [**示例包目录（`docs/examples/`）**](docs/examples/)

## 5. 仓库目录结构

- `hyperms-plugins.json`：仓库根目录强制声明文件（定义全部 17 个插件的 ID、名称、类型、版本号及相对路径）。
- `plugins/<plugin_id>/`：官方标准插件源码（含 `manifest.json`、`plugin.py` 及可选 `modules/*.py`、`README.md`）。
- `extensions/<plugin_id>/`：可选扩展插件源码（含 Telegram 个人号与四平台消息接入）。
- `docs/`：HyperMS SDK v1 插件开发规范、领域合同与示例包。
