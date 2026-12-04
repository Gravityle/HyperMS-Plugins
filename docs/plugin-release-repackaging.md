# HyperMS 独立插件包全量重打包与分发说明

更新日期：2026-11-23

HyperMS 采用 **SDK v1（`hms.sdk.v1.*`）单源独立包架构**，宿主核心（`backend/hms/`）在零内置模式下运行，所有推荐源、资源搜索源、元数据刮削源、网盘适配器、媒体服务器适配器与消息平台接入均由独立插件 ZIP 包提供。本文档说明全部 15 个随仓独立插件的分层边界、最新包清单、确定性重打包命令、校验门禁及宿主热升级路径。

---

## 1. 分层目录与镜像暂存边界

| 目录 | 包含数量 | 分发与运行策略 |
|---|---:|---|
| [`plugins/`](../../plugins) | 10 个官方插件 | 核心推荐、盘搜、TMDB、网盘与媒体服务器适配器。Docker [`Dockerfile`](../../Dockerfile) 的 `AS plugin-staging` 构建阶段会自动调用 [`scripts/build_staging_plugins.py`](../../scripts/build_staging_plugins.py) 将 `plugins/` 预编译为 ZIP 放入运行镜像的 `HMS_STAGING_PLUGIN_DIR=/var/cache/hyperms/staging-plugins`（宿主机无源码目录），按需安装启用。 |
| [`extensions/`](../../extensions) | 5 个扩展插件 | `telegram-user`（个人号 MTProto）及四类消息接入（`telegram-messaging`、`wechat-messaging`、`wecom-aibot-messaging`、`feishu-messaging`）。**不进入**默认 Docker `plugin-staging` 暂存区，避免未配置用户拉入额外平台/会话边界；由管理员按需从本地 ZIP 或 GitHub 导入。 |
| [`dist/plugin-releases/`](../../dist/plugin-releases) | 15 个发布 ZIP | 全量 **10 官方 + 5 扩展** 确定性离线发布包与统一样本校验清单 [`SHA256SUMS`](../../dist/plugin-releases/SHA256SUMS)，供离线上传导入、热升级及一致性门禁校验。 |
| [`hyperms-plugins.json`](../../hyperms-plugins.json) | 15 条清单声明 | 仓库根目录清单，供 GitHub 导入与 `verify_release_gate.py --quick` 核对 `id`、`name`、`kind`、`version` 与各插件 `manifest.json` 严格一致。 |

---

## 2. 全部 15 个独立插件包清单（2026-11-23 Baseline）

| 插件 ID | 名称 | 类型（`kind`） | 当前版本 | 源码目录 | 发布包（`dist/plugin-releases/`） | 大小（Bytes） | SHA-256（前 16 位） | 说明 / 近期变更 |
|---|---|---|---:|---|---|---:|---|---|
| `douban` | 豆瓣 | `poster_source` | `1.0.0` | `plugins/douban` | `douban.zip` | 6,227 | `0c6437afa67b278f` | 豆瓣电影/剧集/综艺榜单与图片代理 |
| `emby` | Emby | `media_server` | `1.0.1` | `plugins/emby` | `emby.zip` | 6,585 | `f49af57c4e73ea84` | **B11**：新增通用 `series_episodes` 逐季逐集能力 |
| `feiniu` | 飞牛影视 | `media_server` | `1.0.1` | `plugins/feiniu` | `feiniu.zip` | 7,634 | `feab1c072f9c0c11` | **B11**：新增通用 `series_episodes`（含 `ParentId` 兼容） |
| `guangya` | 光鸭网盘 | `drive_adapter` | `1.1.1` | `plugins/guangya` | `guangya.zip` | 22,556 | `e5ebe2bc8d62e171` | 目录读取、分享浏览、转存与链接识别 |
| `jellyfin` | Jellyfin | `media_server` | `1.0.1` | `plugins/jellyfin` | `jellyfin.zip` | 7,308 | `3f17f4cbadb8e48b` | **B11**：新增通用 `series_episodes` 逐季逐集能力 |
| `jiyingshi` | 极影视 | `media_server` | `1.0.1` | `plugins/jiyingshi` | `jiyingshi.zip` | 7,794 | `b06837b6ab7f2e16` | **B11**：新增通用 `series_episodes` 与媒体服连接 |
| `p115` | 115网盘 | `drive_adapter` | `1.1.2` | `plugins/p115` | `p115.zip` | 48,240 | `cd27b6f38ed8e0f0` | 多文件 `modules/*.py` 包，含扫码/全量索引/增量游标/目录转存/互联搬家/旧 STRM 解码 |
| `pansou` | 盘搜 | `resource_source` | `1.0.0` | `plugins/pansou` | `pansou.zip` | 6,148 | `4a2baee941334a47` | PanSou 13 类网盘与磁力/ED2K 聚合资源搜索 |
| `quark` | 夸克网盘 | `drive_adapter` | `1.1.1` | `plugins/quark` | `quark.zip` | 18,268 | `18798b85ed46e2af` | 扫码登录、目录浏览、分享转存与链接识别 |
| `tmdb` | TMDB | `poster_source` | `1.0.3` | `plugins/tmdb` | `tmdb.zip` | 12,555 | `2d1bca2c527262da` | **B09**：新增可选元数据语言、`season=0` 特别篇统计、跨季整剧汇总、单季批量剧集与单集时长 |
| `feishu-messaging` | 飞书消息接入 | `messaging_adapter` | `1.0.0` | `extensions/feishu-messaging` | `feishu-messaging.zip` | 9,176 | `3c6e608c24eb5868` | 飞书卡片/通知/长连接会话扩展 |
| `telegram-messaging` | Telegram 消息接入 | `messaging_adapter` | `1.0.0` | `extensions/telegram-messaging` | `telegram-messaging.zip` | 6,412 | `3ed8259aad7fb401` | Telegram 机器人通知与交互扩展 |
| `telegram-user` | Telegram 个人号 | `resource_source` | `1.0.0` | `extensions/telegram-user` | `telegram-user.zip` | 9,702 | `f4b25f5109804bf4` | **B06**：个人号扫码/两步验证与已加频道搜索扩展 |
| `wechat-messaging` | 企业微信应用消息接入 | `messaging_adapter` | `1.0.0` | `extensions/wechat-messaging` | `wechat-messaging.zip` | 7,952 | `7ad6e4c82c2d05c0` | 企微应用消息回调/卡片发送扩展 |
| `wecom-aibot-messaging` | 企业微信智能机器人消息接入 | `messaging_adapter` | `1.0.0` | `extensions/wecom-aibot-messaging` | `wecom-aibot-messaging.zip` | 11,458 | `2151dc23a2e5841b` | 企微智能机器人长连接/会话交互扩展 |

> 完整 64 位 SHA-256 校验值以 [`dist/plugin-releases/SHA256SUMS`](../../dist/plugin-releases/SHA256SUMS) 为准（按 ZIP 文件名字典序排列，固定时间戳 `(2026, 1, 1, 0, 0, 0)`，确定性复现）。

---

## 3. 确定性重打包机制与约束

[`scripts/build_staging_plugins.py`](../../scripts/build_staging_plugins.py) 会在生成 `.zip` 的同时执行完整的安全与结构门禁：

1. **白名单文件收录**：仅打包 `manifest.json`、`plugin.py`、可选说明/声明文件（`README.md`、`declaration.json`、`verify.py`、`sample-output.json`、`SHA256SUMS`）以及有序子模块 `modules/*.py`（拒绝 `__pycache__`、`.pyc`/`.pyo`、符号链接、越界相对导入及目录穿越）。
2. **SDK v1 强制静态审计（AST）**：校验 `sdk_version == 1`，所有来自宿主的导入仅允许 `hms.sdk.v1.*`，严格禁止导入内部实现（如 `hms.discovery`、`hms.plugins.builtin_*`、`hms.media_servers.{emby,jellyfin,feiniu,jiyingshi}`、`hms.drives.p115*` 等）、禁止通配符导入 `hms.*` 及顶层符号重复定义。
3. **宿主解析回测**：调用 `hms.plugins.packages.parse_package` 复核包大小、条目数、入口契约、加密配置字段声明等规则全部合法。
4. **字节级可复现**：所有 ZIP 条目统一写死 DOS 时间戳 `2026-01-01 00:00:00` 与 POSIX `0644` 权限并按固定顺序写入，多次构建同源码产出完全相同的 SHA-256。

---

## 4. 标准操作指令

### 4.1 一键全量重打包全部 15 个插件并刷新 `SHA256SUMS`

在仓库根目录 `<HyperMS 仓库根目录>` 执行：

```sh
PYTHONDONTWRITEBYTECODE=1 backend/.venv/bin/python scripts/build_staging_plugins.py \
  --source-dir plugins --output-dir dist/plugin-releases

PYTHONDONTWRITEBYTECODE=1 backend/.venv/bin/python scripts/build_staging_plugins.py \
  --source-dir extensions --output-dir dist/plugin-releases

(cd dist/plugin-releases && shasum -a 256 *.zip > SHA256SUMS && shasum -a 256 -c SHA256SUMS)
```

> 说明：macOS `shasum -a 256 *.zip` 会按字典序输出 `digest  filename.zip`，格式与 Linux `sha256sum` 及 [`verify_release_gate.py`](../../release-checks/verify_release_gate.py#L415-L431) 完全兼容。

### 4.2 仅重打包指定单个或多个插件

更新某个插件源码（以及 `manifest.json` 和 `hyperms-plugins.json` 版本号）后，可通过 `--plugins` 仅重打变更插件并重生成 `SHA256SUMS`：

```sh
# 示例：仅重打 10 官方目录中的 tmdb 与 4 个媒体服务器插件
PYTHONDONTWRITEBYTECODE=1 backend/.venv/bin/python scripts/build_staging_plugins.py \
  --source-dir plugins --plugins tmdb,emby,jellyfin,feiniu,jiyingshi --output-dir dist/plugin-releases

# 示例：仅重打 extensions 目录中的 telegram-user
PYTHONDONTWRITEBYTECODE=1 backend/.venv/bin/python scripts/build_staging_plugins.py \
  --source-dir extensions --plugins telegram-user --output-dir dist/plugin-releases

# 刷新完整 15 包校验文件
(cd dist/plugin-releases && shasum -a 256 *.zip > SHA256SUMS)
```

### 4.3 修改插件版本后的必做三步

1. 同时更新插件目录内 `manifest.json` 的 `plugin.version` 与 `plugin.py` 入口类上的 `version` 字面量（AST 校验要求严格逐字一致）。
2. 同步更新仓库根目录 [`hyperms-plugins.json`](../../hyperms-plugins.json) 对应条目的 `version`（及如有新增的 `capabilities` / `content_types` / `resource_types`）。
3. 重打包 `.zip` 并刷新 `dist/plugin-releases/SHA256SUMS`。

---

## 5. 校验命令（发布前必跑）

```sh
# 1) 校验 15 个 ZIP 校验和
(cd dist/plugin-releases && shasum -a 256 -c SHA256SUMS)

# 2) 运行发布门禁快速校验（含第 7 项 plugin_decoupling_audit：检查 15 插件 AST/SDK 边界、清单一致、SHA256SUMS 与 Dockerfile）
PYTHONDONTWRITEBYTECODE=1 python3 release-checks/verify_release_gate.py --quick

# 3) 运行后端插件打包、边界与零内置回归测试
cd backend && PYTHONDONTWRITEBYTECODE=1 .venv/bin/pytest -q \
  tests/test_p3_lean_zero_builtin_runtime.py \
  tests/test_p1_sdk_v1_boundary.py \
  tests/test_p0_single_source_decoupling.py \
  tests/test_p0_2_upgrade_and_multifile_packages.py \
  tests/test_release_gate_script.py
```

---

## 6. 在运行中的 HMS 实例安装与热升级

- **首次本地 ZIP 导入并安装**：
  - 管理界面「系统设置 → 插件管理」上传 `.zip`（勾选可信确认）；或调用 `POST /api/v1/plugins/import`（请求头携带 `X-HMS-Plugin-Trust: confirmed` 与 `Content-Type: application/zip`），再调用 `POST /api/v1/plugins/{plugin_id}/install` 安装启用。
  - 若使用已预制到 `HMS_STAGING_PLUGIN_DIR` 的官方插件，可直接在插件管理点击安装或调用 `POST /api/v1/plugins/{plugin_id}/install`。
- **已有同 ID 插件的事务性热升级**：
  - 使用本地 ZIP：调用 `POST /api/v1/plugins/{plugin_id}/upgrade` 或 `POST /api/v1/plugins/import?allow_upgrade=true`（需携带 `X-HMS-Plugin-Trust: confirmed`）。宿主会保留原配置、加密字段、启用状态，原子替换包源码并触发插件运行时热重载（`reload_plugin`），失败自动回滚；不传 `allow_upgrade=true` 直接向 `/import` 上传同 ID 包会被冲突保护拒绝。
  - 使用 GitHub 仓库：调用 `POST /api/v1/plugins/github/inspect` 校验清单，再调用 `POST /api/v1/plugins/github/import` 传入 `allow_update: true` 与 `X-HMS-Plugin-Trust: confirmed`。

更多架构规范见 [`plugin-sdk-v1.md`](plugin-sdk-v1.md) 与 [`plugin-packages.md`](plugin-packages.md)。
