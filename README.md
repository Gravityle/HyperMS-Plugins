# HyperMS-Plugins

HyperMS 官方独立插件源码仓库。所有插件均按照 HyperMS 单文件插件规范开发，可直接在本仓库根目录通过声明文件 `hyperms-plugins.json` 被 HyperMS 识别、校验、安装与零残留卸载。

## 仓库内置插件清单（共 10 个）

| 插件 ID | 名称 | 类型 | 版本 | 源码目录 | 说明 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `douban` | 豆瓣 | `poster_source`（海报来源） | `1.0.0` | [`plugins/douban`](plugins/douban) | 豆瓣热门电影、剧集、综艺与片单推荐来源 |
| `tmdb` | TMDB | `poster_source`（海报来源） | `1.0.0` | [`plugins/tmdb`](plugins/tmdb) | TMDB 推荐列表与影视元数据只读适配器 |
| `pansou` | 盘搜 | `resource_source`（数据搜索源） | `1.0.0` | [`plugins/pansou`](plugins/pansou) | PanSou 网盘及磁力/ED2K 资源聚合搜索源 |
| `emby` | Emby | `media_server`（媒体服务器） | `1.0.0` | [`plugins/emby`](plugins/emby) | Emby 媒体服务器连接、媒体库与计数适配器 |
| `jellyfin` | Jellyfin | `media_server`（媒体服务器） | `1.0.0` | [`plugins/jellyfin`](plugins/jellyfin) | Jellyfin v12.2 媒体服务器连接、媒体库与计数适配器 |
| `feiniu` | 飞牛影视 | `media_server`（媒体服务器） | `1.0.0` | [`plugins/feiniu`](plugins/feiniu) | 飞牛影视媒体服务器连接、媒体库与计数适配器 |
| `jiyingshi` | 极影视 | `media_server`（媒体服务器） | `1.0.0` | [`plugins/jiyingshi`](plugins/jiyingshi) | 极影视连接与媒体库适配器 |
| `p115` | 115网盘 | `drive_adapter`（网盘适配器） | `1.0.0` | [`plugins/p115`](plugins/p115) | 115 网盘扫码登录、目录浏览、全量索引、分享转存与链接识别 |
| `quark` | 夸克网盘 | `drive_adapter`（网盘适配器） | `1.0.0` | [`plugins/quark`](plugins/quark) | 夸克网盘扫码登录、目录浏览、分享只读、转存与链接识别 |
| `guangya` | 光鸭网盘 | `drive_adapter`（网盘适配器） | `1.0.0` | [`plugins/guangya`](plugins/guangya) | 光鸭网盘目录读取、分享浏览、转存与链接识别 |

## 在 HyperMS 中直接导入

1. 打开 HyperMS 管理后台 → **资源与插件**。
2. 在「从 GitHub 仓库导入插件」输入框中**直接粘贴本仓库地址**（例如 `https://github.com/Gravityle/HyperMS-Plugins`，或子目录如 `https://github.com/Gravityle/HyperMS-Plugins/tree/main/plugins/emby`），无需打包或粘贴 `.zip` 下载链接。
3. 点击 **识别仓库**，确认根目录声明文件 `hyperms-plugins.json` 校验通过后，勾选需要的插件并确认来源可信，点击 **从仓库导入** 并在下方列表按需安装。

## 仓库目录结构

- `hyperms-plugins.json`：仓库根目录强制声明文件（定义插件 ID、名称、类型、版本号及相对路径）。
- `plugins/<plugin_id>/manifest.json`：单个插件的静态清单声明。
- `plugins/<plugin_id>/plugin.py`：单个插件的独立单文件入口源码。
