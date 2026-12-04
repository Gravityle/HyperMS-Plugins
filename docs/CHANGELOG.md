# 版本与变更记录

## 2026-11-19 SPlayer 对接手册按当前实现修订

更新 [HyperMS 通用客户端开放 API 契约手册（v1）](client-integration-contract.md)：补齐媒体摘要、主来源与自定义分类、网盘播放设置和 `playback-profile`、可选 stream relay、`/d` / `/e` 兼容入口与只读 WebDAV；明确直链 JSON 与中转重定向、不同入口 HEAD 行为及凭据隔离。修正解析并发按用户而非会话计数、观看同步输入与 LWW 边界，以及配置快照“原始 JSON → Base64/摘要 → 服务端 Fernet”的实际流程和首次密钥生成条件。

[文档契约测试](../../backend/tests/test_developer_splayer_contract_docs.py)扩展到隐藏的中转/WebDAV 路由，并通过真实本地 HTTP 接口验证手册请求示例。此次为文档与契约测试修订，不改变业务 API、数据库 schema 或部署状态；以下条目保持各自历史版本的验收口径。

## 2026-11-14 Wave 9 终局收口：WebDAV 只读媒体库协议、MoviePilot 客户端兼容层、P2P 节点互联与跨实例检索/秒传签名协议闭环

1. **WebDAV 只读媒体库协议（`PE-035`–`PE-041` / `CUR-201`–`206`，零 DDL）**：新增 `backend/hms/{webdav_service,webdav_api}.py` 与 `backend/tests/test_w9_webdav.py`，并在 `frontend/vite.config.ts` 代理 `^/dav(?:/|$)`。挂载 `/dav`、`/dav/`、`/dav/{path:path}`，实现 OPTIONS 免密、PROPFIND（Depth: 0/1/infinity）有界 `207 Multi-Status` XML、GET/HEAD 115 自有与分享源 302 直链跳转及 `.strm`/`?mode=strm` 播放直出、全写方法 405 Method Not Allowed 只读拦截、Basic 密码/Token 节流认证与会话认证。
2. **MoviePilot 客户端兼容层（`PE-066`–`PE-068` / `CUR-105`–`117`，零 DDL）**：新增 `backend/hms/{moviepilot_compat_service,moviepilot_compat_api}.py` 与 `backend/tests/test_w9_moviepilot_compat.py`。挂载 `POST /api/v1/login/access-token`（OAuth2 密码流 JSON/Form 双模、Bearer 免密与暴力破解节流认证）、`GET /api/v1/user/info` 及 `/api/v1/subscribe*` 订阅 CRUD 全套路由（多别名归一化、双模整数/hex ID 反查与未命中 HTTP 200 `{}` 容错降级）。
3. **P2P 节点互联、跨实例检索与秒传签名协议（`PN-001`–`029`、`076`–`078` 等，零 DDL）**：新增 `backend/hms/{peer_interconnect_service,peer_interconnect_api}.py`、`backend/tests/test_w9_peer_interconnect.py`、`frontend/src/api/peers.ts` 与 `frontend/tests/w9-peer-interconnect.test.mjs`，更新 `frontend/src/components/AutomationHub.vue`。实现默认关闭（`peer_listen_enabled=False`）的 HMAC-SHA256 签名与防重放双工 WebSocket `realtime/peer/ws` 协议、`/api/v1/realtime/*` 节点与收发信箱管理、`/api/v1/library/peer-*` 跨节点实时检索、`/api/v1/drive/index/roots/{root_id}/publish` 索引快照推送与 `/api/v1/emby/channel/seed/sign` 跨节点秒传二次签名，并在 `AutomationHub.vue` 提供纯 SPlayer 风格节点互联面板；同时包含 115 实网兼容热修与 PanSou 容器化兼容修复。
4. **重构台账终局归档闭环**：全量同步 `docs/refactor/{FEATURE_PARITY,MIGRATION_STATUS,API_CHANGES,API_CONSUMERS,CURRENT_MIGRATION_MAP,HANDOFF}.md` 与 `docs/developers/CHANGELOG.md`，将历史延后的全部条目统一正式更新为 **`已迁移并验收通过（Wave 9）`**，实现台账零“已延后/待迁移”遗留。全仓冻结 36 表零 DDL、零新增 PyPI 依赖，最新回归基线为后端 `9113 passed`、前端 `1108 passed`，详见[现行迁移映射](../refactor/CURRENT_MIGRATION_MAP.md)与[交接恢复点](../refactor/HANDOFF.md)。

## 2026-11-13 Wave 8 终局收口：Vite 无环分包 DAG、媒体主来源与自定义二级分类消费、115 离线任务全周期与建分享自动联动、订阅追更串联入库与伴生 NFO 刮削、混合搜索聚合预览、配置脱敏备份与运行日志安全下载/清空

1. **前端 Vite 无环分包 DAG 与可选路由预注册（Phase 0）**：重构 `frontend/vite.config.ts` 的 `manualChunks` 边界（将 `/src/utils/`、`useSettingsDialog`、`descriptiveMetadata`、`resourceSearch` 收敛至 `hms-core`），彻底消除 `hms-shares <-> hms-settings` 循环分包告警（生产打包 0 `Circular chunk`，全部 7 个 JS chunk 远低于 `500 kB` 预算，并由 `frontend/tests/w8-vite-chunk-dag.test.mjs` 守护严格 DAG）；`backend/hms/main.py` 预注册 `search_preview_api` 与 `config_backup_api`。
2. **媒体主来源（Primary Source）与自定义二级分类全链路消费（$W_1$，零 DDL）**：新增 `PUT /api/v1/media-library/{record_id}/primary-source`（基于 `AppSetting` `hms.media_library.meta_ext_v1` + 乐观并发 CAS 指定主分享或自有文件绑定、主分享置顶排序、移除主分享自动顺延及删除媒体同步清理，保持 `create_app()` 装配期零连接与严格 SQL 查询预算）与 `PUT /api/v1/media-library/{record_id}/custom-category`；打通 `GET /api/v1/media-library?custom_category_id=...`、`GET /api/v1/media-library/summary` 二级分类活跃计数、`POST /api/v1/drive-index/tasks/{task_id}/batch-import-media` 可选分类写入及 115 整理执行器二级分类目录路由，配套 `MediaLibrary.vue`、`PendingLibraryManager.vue`、`IndexManager.vue`、`ClassificationRules.vue` 纯令牌闭环。
3. **115 离线下载全周期管理与创建云端分享下游自动联动（$W_2$，零 DDL）**：扩展 `P115OfflineAdapter` 与 `offline_api.py`，公开 `GET /api/v1/drive/115/offline-tasks`、`POST /api/v1/drive/115/offline-tasks/delete`（默认保留网盘已下载源文件）与 `POST /api/v1/drive/115/offline-tasks/clear`（清空已完成/失败/全部并写入操作审计）；扩展 `POST /api/v1/drive/115/shares` 可选 `auto_register_local`、`auto_generate_strm`、`publish_ntfy`（默认全 `False`，启用时故障隔离串联本地分享入库、单视频受控根 `.strm` 直出与 `ntfy` 广播），并在 `DriveSettings.vue`、`ShareRecordLibrary.vue`（含云端分享内联编辑 `updateDriveShare`）、`DriveBrowseDialog.vue`、`LinkRecognitionDialog.vue` 完成闭环。
4. **订阅自动追更串联 `ingest_pipeline` 与纯标准库伴生 `.nfo` 原子刮削（$W_3$，零 DDL）**：`subscription_auto_transfer.py` 支持全局与单订阅级 `trigger_ingest_pipeline` 策略（转存成功后故障隔离触发全自动入库流水线，并在订阅卡片投影真实已追更集数、时间与流水线回执）；新增纯标准库 `backend/hms/nfo_writer.py`，在 `TrustedStrmRoot` 受控目录内经 `O_NOFOLLOW` + 同目录临时文件 `fsync` + `os.replace` 原子输出 `<movie>` / `<tvshow>` / `<episodedetails>` UTF-8 `.nfo`，配套 `SubscriptionManager.vue` 与 `AutomationHub.vue` 闭环。
5. **混合搜索联想、四路全源聚合资源预览、系统配置脱敏备份与运行日志安全下载/清空（$W_4$ & $W_5$，零 DDL）**：新增 `GET /api/v1/search-preview/suggestions`（本地媒体 + 未归档待整理分组混合联想）与 `GET /api/v1/search-preview/aggregate`（本地媒体 + 待整理 + 本地分享库 + 已启用外部资源源四路只读并发聚合去重、单源超时隔离降级与洗版质量分排序），配套 `HeaderBar.vue`（零 `<img>`、220ms 防抖 + `AbortController`）与 `TitleResourcePreviewDialog.vue`；新增 `GET /api/v1/system/config-backup/export`、`POST /api/v1/system/config-backup/preview`、`POST /api/v1/system/config-backup/import`（严格限定 11 项白名单 `AppSetting`，递归 `"__REDACTED__"` 脱敏且导入绝不覆盖原库私有密文）以及 `GET /api/v1/logs/download`、`DELETE /api/v1/logs`（`O_NOFOLLOW` 脱敏导出与 `os.ftruncate` 清空），并在 `SettingsOverview.vue`、`LogsViewer.vue`、`OperationLog.vue`（接入 `GET /api/v1/organize/logs`）闭环。全仓冻结 36 表零 DDL、零新增 PyPI 依赖，最新回归基线为后端 `9091 passed`、前端 `1105 passed`，详见[现行迁移映射](../refactor/CURRENT_MIGRATION_MAP.md)与[交接恢复点](../refactor/HANDOFF.md)。

## 2026-11-12 Wave 6 & Wave 7 终局收口：SPlayer 1:1 纯令牌全量视觉去旧壳、飞牛/极影视连接与在库注解、全自动入库流水线、订阅自动选源追更及短链/批处理闭环

1. **方向 A（Wave 6）SPlayer 1:1 纯令牌全量视觉去旧壳与工作台增强**：完成全部 26 个遗留 Vue 组件与 6 个样式表（`legacy-shell.css`、`legacy-settings.css`、`legacy-drive.css`、`legacy-transfer-directory.css`、`legacy-resource.css`、`classification-rules.css`）的 100% SPlayer 设计令牌重构（清除硬编码深蓝底色、`rgba(...)` 暗色遮罩与内联样式，完整兼容亮暗双主题及 `inline` 页内/模态双态契约）；`ShareRecordLibrary.vue` 合一「本地登记分享」与「115 云端分享」分段双视图；`HomeRecommendations.vue` 支持渲染 `Emby` / `极影视` / `飞牛` 入库角标与集数胶囊；`SettingsOverview.vue` 支持按需展开媒体服务器子媒体库分类树与分级刷新。
2. **飞牛影视（`feiniu`）与极影视（`jiyingshi`）主动连接适配器及发现页在库注解（Wave 7）**：新增内置插件 `hms/plugins/builtin_feiniu.py`（注册 `connection`、`libraries` `observed`、`counts`、`library_item_count` 四分面）与 `hms/plugins/builtin_jiyingshi.py`（注册含 `refresh` 在内的全部五分面）及纯异步 `httpx` 适配器 `hms/media_servers/{feiniu,jiyingshi}.py`（`username` + Fernet 加密掩码 `password` 认证）；新增 `POST /api/v1/homepage/annotate`（单批上限 60 条、DB 快照即刻释放、单服异常静默降级）及前端 `HomeRecommendations.vue` 后台渐进式在库状态与集数合并。
3. **零 DDL 端到端全自动入库流水线（Wave 7）**：新增 `hms/ingest_pipeline.py` 与 `hms/ingest_pipeline_api.py`，公开 `GET /api/v1/ingest-pipeline/settings`、`PUT /api/v1/ingest-pipeline/settings`、`GET /api/v1/ingest-pipeline/history`、`POST /api/v1/ingest-pipeline/run`（默认 `enabled=False`），在 `transfer_service.py` 转存落盘成功后经双层异常隔离安全串联「115 自动整理重命名 → 受控目录生成 `.strm` → 已启用媒体服扫库刷新 → 多渠道通知/ntfy 推送」，并在 `AutomationHub.vue` 提供配置、空跑演练、手动触发与最近 30 条步骤回执面板。
4. **零 DDL 订阅缺集自动选源与自动追更转存（Wave 7）**：新增 `hms/subscription_auto_transfer.py`，扩展 `GET /api/v1/subscriptions/auto-transfer-policy`、`PUT /api/v1/subscriptions/auto-transfer-policy`、`PUT /api/v1/subscriptions/{subscription_id}/auto-transfer`、`POST /api/v1/subscriptions/{subscription_id}/auto-transfer` 并联动 `scheduler_service.py` 定时 `subscription_check` 巡检，结合洗版评分规则自动优选 115 候选源、基于 `transferred_ledger` 幂等账本防重复转存并写入统一 `OperationLog` 审计，配套 `SubscriptionManager.vue` 自动追更策略栏与卡片级开关。
5. **短链 `/d` `/e` 兼容代理、云端分享反向入库、网盘索引批量建档与可选同步清理 115 源文件（Wave 7）**：`playback_reference_api.py` 同源挂载 `GET/HEAD /d/{secret}` 与 `GET/HEAD /e/{secret}` 重定向兼容入口（统一附加 `Cache-Control: no-store` 与 `Referrer-Policy: no-referrer`），`frontend/vite.config.ts` 与统一发版门禁升级为精确正则 `^/(?:s|d|e)(?:/|$)` 防劫持代理；新增 `POST /api/v1/share-records/import-cloud-shares` 服务端分页同步 115 云端分享入库、`POST /api/v1/drive-index/tasks/{task_id}/batch-import-media` 网盘索引批量识别建档媒体（含可选 TMDB 富化与无损降级），以及 `DELETE /api/v1/media-library/{record_id}?delete_cloud_files=true` 显式可选将已绑定 115 源文件移入回收站（默认严格 `false`、前置版本 CAS 防误删与高危 `OperationLog` 审计）。全仓冻结 36 表零 DDL，最新回归基线为后端 `9074 passed`、前端 `1087 passed`，详见[现行迁移映射](../refactor/CURRENT_MIGRATION_MAP.md)与[交接恢复点](../refactor/HANDOFF.md)。

## 2026-11-11 Wave 5 终局收口：密码重置双通道、115 整理落盘、定时调度、ntfy 广播、五通道通知/Webhook、四平台机器人与统一发版门禁

1. **管理员密码重置双通道（零 DDL）**：新增 `POST /api/v1/auth/reset-admin-password`（基于环境变量 `HMS_ADMIN_KEY` 恒定时间比对，连续 3 次失败锁定 30 分钟并返回 `429` + `Retry-After`，重置成功同步递增 `auth_version` 并全量吊销既有会话）与本地 CLI 运维入口（`python -m hms.cli reset-password` / `python -m hms.auth reset-admin-password`），前端 `LoginPanel.vue` 接入内联密钥重置模式。
2. **115 整理落盘执行器**：新增 `hms/drives/p115_organize.py`（纯 `httpx` 实现 `create_folder` / `ensure_path` / `move_items` / `batch_rename`）与 `hms/organize_executor.py`，公开 `POST /api/v1/organize/execute`、`GET /api/v1/organize/logs`、`POST /api/v1/pending-groups/{group_id}/organize` 与 `POST /api/v1/drive-index/roots/{root_id}/organize`，串联分类/命名规则引擎、`dry_run` 演练、受控根 `.strm`/`.nfo` 落盘与媒体服刷新，并在 `PendingLibraryManager.vue` 与 `IndexManager.vue` 落地整理落盘面板。
3. **后台定时调度与 ntfy 分享广播/公告通道**：新增 `hms/scheduler_service.py`（`GET /api/v1/scheduler/status`、`PUT /api/v1/scheduler/config`、`POST /api/v1/scheduler/jobs/{job_id}/run`，覆盖 `subscription_check`、`share_validity_check`、`drive_index_watch`）与 `hms/ntfy_service.py`（`GET /api/v1/notice/current`、`GET /api/v1/ntfy/config`、`PUT /api/v1/ntfy/config`、`POST /api/v1/ntfy/publish`、`POST /api/v1/ntfy/sync`），统一在页内工作台 `AutomationHub.vue` 承载配置与手动触发。
4. **五通道消息通知、代理连通性诊断、Emby/Jellyfin 被动 Webhook 与四平台双向交互机器人**：新增 `hms/notification_service.py`（`GET /api/v1/notifications/config`、`PUT /api/v1/notifications/config`、`POST /api/v1/notifications/telegram/test`、`POST /api/v1/notifications/wechat/test`、`POST /api/v1/notifications/wecom-aibot/test`、`POST /api/v1/notifications/feishu-bot/test`、`POST /api/v1/notifications/serverchan/test`、`POST /api/v1/notifications/proxy/test`）、被动媒体服回调（`POST /api/v1/bot/emby/webhook`、`POST /api/v1/webhooks/media-server`、`GET /api/v1/webhooks/media-server/events`，自动同步 `viewing.sync.state.v1` 观看进度）及 `hms/bot/*` 四平台交互机器人（`GET /api/v1/bot/status`、`PUT /api/v1/bot/config`、`POST /api/v1/bot/telegram/webhook`、`GET /api/v1/bot/wechat/webhook`、`POST /api/v1/bot/wechat/webhook`、`GET /api/v1/bot/wecom-aibot/webhook`、`POST /api/v1/bot/wecom-aibot/webhook`、`POST /api/v1/bot/feishu/webhook`），配套设置页 `NotificationBotSettings.vue`。
5. **工程分包、部署兼容入口与架构延后边界**：`frontend/vite.config.ts` 配置 `manualChunks` 多包切分（消除 `>500 kB` 单包告警）与 `/s` 短链开发代理；新增 `docker-compose.yml`（严格绑定 `127.0.0.1` 回环端口并透传可选 `HMS_ADMIN_KEY`）与统一发版门禁 `release-checks/verify_release_gate.py`；P2P 节点互联/反向隧道/跨实例迁移、WebDAV（`/dav`）与 MoviePilot 兼容层原标记为延后（注：上述延后模块已在 Wave 9 全量闭环迁移并验收通过），详见[现行迁移映射](../refactor/CURRENT_MIGRATION_MAP.md)与[交接恢复点](../refactor/HANDOFF.md)。

## 2026-11-11 单管理员架构收口、永久 STRM、115 离线/ED2K STRM 与 SPlayer v1 协议收敛

1. **单管理员身份与会话收口**：当前组合应用（36 表 `combined_auth36_v1`）统一收敛为唯一管理员角色 `role: "admin"`，彻底移除历史附属账号、细粒度权限数组与附属有效期上限；`GET /api/v1/auth/status` 仅暴露管理员会话状态，`POST /api/v1/auth/login` 保持 `HttpOnly` Cookie 交付与 `429 Retry-After` 滑动窗口防爆破限速。
2. **稳定 STRM 显式永久有效期**：浏览器下载 STRM、媒体关联分享服务端 STRM、管理员自有文件服务端 STRM 与[独立登记分享 STRM](registered-share-strm.md)统一无隐式默认期限，支持显式传入未来 UTC Unix 秒或永久有效期哨兵常量 `PERMANENT_STRM_EXPIRES_AT = 253402300799`（`9999-12-31T23:59:59Z`）；`/s/{token}` 维持默认 `HEAD 405`、严格单值 `User-Agent` 贯通与不可逆永久撤销（详见[稳定 STRM 发行与消费](stable-strm-http.md)、[单文件服务端 STRM 导出](server-strm-export.md)）。
3. **115 离线、ED2K STRM 与整份分享转存公开合同**：正式冻结 `POST /api/v1/drive/115/offline-tasks`（含 Cookie 失效 `409 DriveCookieExpiredError` + `reason_code: "offline_link"`）、`POST /api/v1/ed2k-strm-exports`（受控 `TrustedStrmRoot` 原子写入 `.mp4/.mkv/.avi` 永久 STRM）及分享转存 `WHOLE_SHARE_FILE_ID = "9999999999999999999999999"`、`already_received` 终态与显式 `retransfer: true` + 新 `idempotency_key` 代际重转存合同，详见[115 离线任务、ED2K STRM 与整份分享转存公开合同](offline-and-ed2k-strm.md)。
4. **SPlayer 四端权威对接手册与自动化契约守护**：发布面向 Windows / macOS / iOS / Android Plus 客户端改造的一站式权威协议规范[HyperMS 通用客户端开放 API 契约手册（v1）](client-integration-contract.md)，并新增自动化契约对齐测试对照真实 FastAPI `openapi()` 路由/方法与文档相对链接持续校验。下方历史条目按各自切片时点保留原貌，早期关于“仅有限期限 STRM”或旧细粒度权限的表述仅代表历史快照。

本轮本地整合验收完成：后端全量8260项、前端954项及类型/构建通过；16组实际桌面/390px流程、4项HTTP检查与独立12项异常清理检查通过。已取消的索引删除UI成功分支仍未验证。统一 schema34（历史本地阶段基线；现行主线已收敛至纯 PostgreSQL 17 架构），未部署NAS，组合PG/Linux/恢复仍未验。 见本轮整合回执（本地档案 `acceptance-final.json`）；封包完成以同目录completion-final.json为准。

## 2026-10-28 本地代码整合候选（本地验收完成）

以638/28为基线合入订阅561/24、分享STRM 567 R4/23与owned索引564/25代码，统一schema34；旧源码、包、历史验收及计数不改。仅精确28→34显式CREATE-only、fresh34和current34重入，不合并已有兄弟数据库。开发源码与示例链接改指新candidate，固定638协议命令保留为历史证据。

保持旧App/HeaderBar/ToolDialog入口、shareSTRM当前default鉴权、owned固定generation、HEAD默认off及订阅未知证据null。索引DELETE已取消UI缺口仍保留；组合PG/Linux/恢复/NAS未验，本轮不部署。详细范围、验收结果与保留缺口见[本轮整合](../refactor/LOCAL_INTEGRATION_20261028.md)；不新增SDK或统一协议版本。

## 2026-10-28 开发入口与版本适用范围收敛（仅文档补证）

[开发入口](README.md)统一当前本地638/28、最后已有NAS22、历史工具21及独立订阅24/STRM23/owned25/认证候选的适用范围；撤下失效SSH/提权部署指令与根venv/PYTHONPATH运行入口。公共HTTP语义未改，不新增API、SDK、版本协商或UI；显式索引章节标注仅属独立owned25。

本次仅运行对应示例与原五项HTTP组合合同，执行环境固定638专属锁venv；结果见独立补证（本地档案 `acceptance.json`）。原638源码、7950/907/18UI验收与归档保持不变，不把本次文档修订算作业务发布或全量重测。原开发文档全文保留于补证before-docs。下方均为各自历史时点，不构成现行NAS授权。

## 2026-10-24 插件包离线检查与打包（已验收并部署 NAS）

新增`python -m hms.plugin_tools check/pack`，覆盖v1海报、资源搜索、元数据三类可信包，复用静态解析器，不执行插件顶层代码。类型声明及首页缺项取插件声明并集语义保持；这是离线开发工具，不是独立SDK、沙箱或运行安装兼容保证。

候选511文件中506个owned基线文件逐字节保持；完整后端7181通过、3 warnings，已包含20项工具定向。macOS Python3.12.13与NAS Linux Python3.13.16隔离CLI生成相同合成包，Windows未验证。NAS source `deployment-fingerprint-omitted`、image `deployment-fingerprint-omitted`、container `deployment-fingerprint-omitted`已发布；21表schema不升级，表行、密钥、STRM和8115/8196保留，HEAD默认关闭。旧UI及前端字节不变，没有新增前端或PG验收；未进行新增真实转存、STRM续期、SPlayer或Emby验收。用法见[开发指南](plugin-package-tools.md)，证据见[切片记录](../refactor/PLUGIN_PACKAGE_TOOLS.md)及部署回执（本地档案 `deployment.json`）。以下记录按各自历史时点有效。

## 2026-10-23 通用插件认证（隔离验收通过，可冻结，NAS 保持现版）

导入 resource_source 新增 format2 可选 auth facet，仅单 password_form、当前管理员私有加密会话、显式保存和本地退出；format1 无 auth 合同不变。复用现有配置弹窗，增加短期会话、取消/晚到/不确定提交处理与搜索最终复核。新库20表，既有17→18→20显式离线升级，独立备份数据库和密钥。最终后端6683项、前端763项/typecheck/build、同一候选镜像的PG schema及认证和包生命周期5组隔离验证通过。按本轮要求保留NAS现版，不升级或替换服务；目标站登录协议受阻，独立站点插件尚未实现。范围与证据见[合同](plugin-auth.md)、[切片记录](../refactor/PLUGIN_AUTH_SLICE.md)及最终回执（本地档案 `acceptance.json`）。

## 2026-10-23 可信插件包导入（已验收并更新 NAS）

新增管理员ZIP入库、独立权限及安装/启停/运行，支持海报、资源搜索与元数据；固定17→18数据库升级，旧布局仅增加必要导入控件。边界与验收见[合同](plugin-packages.md)和[切片记录](../refactor/PLUGIN_IMPORT.md)。

## 2026-10-23 离线首页演示包（仅开发产物）

- 新增[纯虚拟影视首页演示](examples/offline_home_demo/README.md)：12条原创虚拟数据、电影/剧集来源、分类/年份/精确分页、metadata facet详情和名称搜索、空海报。声明基于type_contract_version=1。
- 真实Registry/ASGI离线验证按类型匹配两个独立video探针，不绑定固定资源来源；无图片传输、平台访问或凭据。
- 源码包及声明镜像不等于HMS可导入包。该历史切片当时没有外部包/声明导入入口，未改catalog、核心/UI或NAS部署；后续真实导入入口及独立import包见本页上方切片。

## 2026-10-21 迁移审查整改（已验收并更新 NAS）

- A08：建立[唯一现行映射](../refactor/CURRENT_MIGRATION_MAP.md)，更正detect、账号三槽目标目录、公开扫描、PG与服务端STRM状态；旧记录归历史，不用测试数或旧待迁移数量计算完成率。
- 按内容类型自动匹配搜索源为最终决定，手动统一绑定仅历史；HEAD默认关闭。
- A03：仅引用列表新增安全context，当前可见绑定决定file_name，issue/revoke metadata保持。A05–A07按旧页面和入口归整，最终后端 6546、前端 730、三组 PG17.11 及浏览器通过，见[整改验收](../refactor/MIGRATION_REMEDIATION_20261021.md)。

## 既有变更记录（各切片历史快照，非现行状态）

待NAS动态验收：[插件内容/资源双类型、首页服务端proof、自动匹配及安装启用静态校验](plugin-types.md)。旧绑定只读保留；实际资源类型须adapter证据，候选不执行，旧UI沿用。当前仅静态检查，不继承历史全量测试数字。

验收中：[单文件服务端导出](server-strm-export.md)，固定部署私有root、真实HTTP与旧式UI、安全收据查询；正常库不操作。

最新验收：[STRM显式离线升级](../refactor/STRM_SCHEMA_UPGRADE.md)已5222后端 / 530前端 / 同一生产镜像PG45通过；生产Python3.13.16另85项、独立15项通过。只升级已审核14→15结构，旧行零DML；启动先只读拦截旧库/半结构，不自动升级。正常13表和key摘要保持，本轮未启动正常服务；HEAD默认关闭、视频信息缓存后排，旧UI保持。真实部署和公开root/UI仍待后续。

已验收：[十四到十五表显式离线升级](strm-schema-upgrade.md)，严格预检、单事务DDL、旧行零DML；不对正常十三表执行，也不自动升级应用。

最新验收：[内部持久STRM导出编排](../refactor/STRM_EXPORT_INTERNAL.md)已5137后端 / 530前端 / 同一生产镜像PG44通过；独立11项攻击探针与取消专项15项通过。prepare新引用保持pending，真实临时writer确认后原子激活；失败/恢复仅永久终止本scope未完成引用，不重发、不删final。仅内部合成能力，公开导出/UI/真实root未接入；HEAD默认关闭、缓存后排。正常13表和key状态未改，旧进程未运行且本轮未启动。

已验收：[持久导出编排](strm-export-internal.md)以pending引用和持久intent分开DB/FS提交，仅在合成数据库与私有临时目录运行；HEAD默认关闭、视频缓存后排。当前内部编排隔离验收通过，真实root/公开导出仍未接入。

已验收：[内部单文件writer](strm-writer.md)完成5064后端 / 530前端、Mac与Linux各23组实际临时FS验证及最终镜像静态HTTP检查。独立444项与4个故障探针通过；不接正常签发/真实root，发布后失败indeterminate，不覆盖或盲删。PG未重复，后续持久编排另片实现。

最新迁移：[本地媒体年份精确筛选](../refactor/MEDIA_YEAR_FILTER.md)已4956后端 / 530前端 / 最终镜像PG43通过，独立126后端+53前端及开发例子41项通过；修复PG夹具命名空间后真实PG验证组合过滤、精确分页和清理。旧式表单可联合名称/来源ID、类型、年份。HEAD默认关闭、视频信息缓存后排；正常PID29659及13表/会话/key保持，无真实平台/视频请求。

已验收：本地查库追加year精确筛选，1..9999与既有媒体数据一致，旧式表单联合关键词/类型过滤；无schema/远端请求。HEAD仍默认关闭，视频技术信息缓存后排。完整隔离4956后端 / 530前端 / 最终镜像PG43已通过。

最新UI切片：[管理员本地关联摘要](../refactor/MEDIA_SOURCE_SUMMARY.md)已524前端/独立20项及最终镜像静态HTTP验收。计数含本地已移除记录、远端未验证；未知数组不假作0。104个后端文件与此前4913/PG43基线一致，本片未重复后端/PG。HEAD默认关闭的决定保持。

已验收：HEAD部署开关默认OFF，只有明确true才允许控制面预探测；媒体本地搜索补通用external_id候选且不改变四维身份。合并4913后端 / 520前端 / 同一最终镜像PG43通过。正常部署保持；关闭HEAD不能阻止GET预扫描的潜在领取。

已验收：GET-UA修复4765/520/PG42；账号级三槽目录配置4689/520/PG41。前者仅合成GET兼容，不宣称真实广泛播放器或HEAD完成；后者无转存执行。以下开发中记录为历史过程。

开发中：普通STRM GET本次唯一严格UA贯通控制面与f=1必要头，精确匹配条件302；不转Cookie/Auth、不代理视频，HEAD405独立未完成，广泛普通播放器仍目标。

开发中：账号级通用/电影/电视剧目录本地配置与单请求只读validator；新第19例覆盖真实本地API，无转存消费者，隔离验收进行中。

状态纠正：公开稳定STRM的引用管理隔离通过；当前115必要UA导致普通跳转409，是尚未满足的播放功能，HEAD405及SPlayer也未完成。

新增[稳定STRM公开HTTP及旧式UI](stable-strm-http.md)：显式部署base、认证有限期限发行、当前原主体bearer消费、HEAD零解析405、无必要头原字节302/必要头409及DTO、本人/Admin永久撤销；应用日志脱敏与断连drain。第18个离线例子不跟随302或写真实文件，正常数据不签发，真实平台和播放器兼容仍未验。

新增内部稳定原文件播放引用：生成时明确选择有限期限、摘要存储、原主体/绑定/来源策略身份、管理 CAS 与逐边界当前权限消费；复用分享播放执行器，不创建消费用登录 session。主动撤销永久生效需重新生成。未增加公开路由、URL 或正常库签发。见[内部接口](playback-references-internal.md)。

新增精确媒体文件本地关联与旧式列表消费者：选择观察双版本、Admin完整重读后短事务保存/重复no-op、精确CAS解除。复合FK使显式来源detach清除目标文件配置，软移除保留历史观察；见[合同](media-file-bindings.md)与[离线API例子](examples/media_file_bindings.py)。

新增独立分享播放阶段值合同：generation不resolve，resolution/content_fetch按证据声明平台可能领取；稳定原分享目标与本次principal/账号generation/独立实例策略分开，秘密仅服务端上下文。未注册生产模式或发行公开URL/STRM；见[合同](share-playback-modes.md)及[离线消费者](examples/share_playback.py)。

新增真实认证文件资源POST和明确的direct-strm-preview子模式：严格来源引用/path一致、无query/URL/账号输入、Origin/no-store及断连重复取消drain，生产facet仍空。分享稳定HMS引用和播放时平台可能领取是独立主分支，不能被直URL预览替代。见[HTTP合同](media-resource-api.md)。

内部媒体来源授权资源管线已实现：严格五ID及每次调用/版本绑定，当前session/媒体来源/平台状态复验，规范FileResource交付与纯STRM消费；生产无副作用facet为空，115明确不支持，不暗用账号或自有文件resolver。无HTTP路由或SPlayer接入。见[合同](media-resource-pipeline.md)。

内部单文件STRM纯预览已实现：复用现有FileResource投影，无生产路由/授权/写入；当前原名换后缀、严格100MiB过滤、合成冲突检测，必要头和过期时无内容。详见[合同](strm-preview.md)。

## 兼容规则

本开发资料对应仓库当前 `hyperms-backend 0.1.0` 代码，文档基线日期 **2026-10-19**。项目运行验证基线为 Python **3.12.13**，加密依赖为 **cryptography 50.0.2**；依赖来源是 `backend/pyproject.toml` 与 `backend/uv.lock`。`requires-python >=3.12` 不是对所有未来 Python 版本的测试承诺。

当前新增静态插件 version（主.次.修订）与 type_contract_version=1；校验规则见[类型合同](plugin-types.md)。它们不构成独立SDK release或动态兼容协商。元数据DTO的schema_version=1与typed extension.version=1只校验响应结构，不是插件版本协商。以下不是新增的运行时版本机制：开发者应在PR中注明所针对的仓库 commit，并随应用构建一起验证和发布。不要向metadata擅自加入 `api_version` 然后声称core会协商。

- 修改真实Protocol、工厂、DTO字段/默认、descriptor、权限或生命周期时，同次更新公共规范、离线示例与契约测试。
- 稳定 ID/source key/resource identity 不能无迁移改名，尤其 `plugin_id + resource_key` 影响已公开资源ID。
- 对既有调用保留兼容：资源来源的旧无分页 list 仅在 pagination=none 时支持；PanSou page/cursor 参数默认None且拒绝非None，不改变既有请求协议和默认响应形状。
- 账号凭据与插件删除状态分开，删除插件不会连带删除网盘账号密文。
- 未实现能力必须标记为未实现；不得让文档先于代码承诺外部安装、sandbox、通用OAuth、任意文件item、task或缓存。

## 2026-10-19：已关联媒体的单文件选择

- 目录文件行显式选择，服务端完整重读后生成来源作用域SelectedFileRef/MediaFileSelection；只确认本次资料，不返回URL/凭据、不授予播放/STRM或持久绑定。
- 复用share读取授权/限流，补分配即关闭、事务边界与取消drain；选择上下文变化清空，合成分享示例扩展至4次读取，详见[合同](media-file-selection.md)。

## 2026-10-19：Emby指定库分类数量

- 独立library_item_count facet，按当前库页重新观察身份/类型后固定Items查询；电影与电视剧分别计量，不求和或混用全局数。未知、未观察到与错误保持区分。
- 旧式库行手动读取、准确ID/页/类型绑定与变更取消清空；[合同](emby-library-count.md)、5请求离线示例及测试同步。Jellyfin该能力/匹配/季集与真实平台仍待迁移或联调。

## 2026-10-19：媒体服务器全局分类计数

- Emby/Jellyfin新增独立counts facet、严格ReadCounts及Admin无query API；电影/电视剧/单集分单位，未知保留null、失败清空，不提供混合总数或冒称逐库数量。
- 固定Counts路径，Jellyfin前后初始化观察弃无效结果；复用核心限流、fresh授权和取消清理。旧式插件弹窗显式读取，两个离线示例与[合同](media-server-counts.md)同步。真实平台仍待联调。

## 2026-10-19：Jellyfin完整库数组与观察总数

- 新增真实libraries facet，三固定GET在库读取前后观察严格初始化条件；完整数组验证/去重后本地分页，超预算或任一项非法整次失败。
- LibraryPage及静态provider增加total_kind约束，Embyreported/Jellyfinobserved，UI明确总数来源，无原子快照/影片计数承诺。原only-connection负面回归改为显式移除facet隔离场景，公开例子和[合同](jellyfin-libraries.md)同步。

## 2026-10-19：Jellyfin独立连接及显式能力

- 第六个插件仅connection；固定根System/Info、现代MediaBrowser头、32小写hex静态Key与严格初始化完成，明确v12.2核验基线和旧版null响应拒绝。
- 通用wire提取并回归Emby；metadata由真实静态catalog导出能力，前端按能力显示操作，通用help说明版本/Key格式。新增第十一个离线[例子](examples/jellyfin_connection.py)和[合同](jellyfin-connections.md)，无真实账号联调或Jellyfin库迁移。

## 2026-10-19：Emby显式分页库列表

- 新增独立ReadLibraries/严格单页DTO及静态facet，复用加密Key、授权代际与共享并发。固定Query无旧路径回退，白名单库名/类型/标识，不输出物理路径/选项凭据。
- 旧式插件弹窗手动逐页读取、短页按实际数量推进、准确重试/回退；总数标为服务器报告，不冒充快照或影片统计。同步[合同](media-server-libraries.md)、离线示例和相关测试，真实平台仍待联调。

## 2026-10-19：Emby静态Key连接检查

- 新增media_server主类型、Emby内置插件、严格ReadConnection合同与静态catalog；Admin保存配置后手动读取受保护系统信息，不自动探测、登录或操作库。
- 显式encrypted_config_fields由core做purpose绑定加密、掩码/清除及共享密钥丢失保护；全生命周期复验、独立事务、限时并发及取消关闭同步实现。
- 旧式插件弹窗新增连接消费者及第十个离线可运行示例，详见[连接合同](media-server-connections.md)。真实账号、Jellyfin及库概览仍待迁移/联调。

## 2026-10-19：首页本地媒体搜索建议

- 旧式下拉复用本地列表/按ID详情，220毫秒、8项、精确同名选择和App重挂载；保持现有权限及手动关联目录入口，无后端或插件合同变化。
- 新增15项真实App消费测试、精确ID重试/IME/键盘焦点与滚动、离线镜像及双端合成验证，详见[本地建议](local-media-suggestions.md)。后端68文件保持1761/PG26验收基线，当前前端211；未重复未变后端。

## 2026-10-19：管理员自有文件访问资料

- 新增独立FileResource/ReadFileResource及静态catalog；显式账号/目录/文件、Admin授权、全生命周期复验与no-store，core不取文件内容。115完整当前层校验后走固定chrome RSA端点，仅支持空f/1及必要UA。
- 旧式文件行显式获取/复制；MIT许可声明随镜像携带，第九个可运行泛型示例及离线RSA/会话/PG验收同步。真实115播放仍待验收，详见[文件资源合同](file-resources.md)。

## 2026-10-19：元数据详情显式登记到本地媒体

- 管理员从当前成功详情预填现有新建表单，类型固定，名称/年份可改，仅复制自身四维identity，显式保存才复用原POST；无自动enrich/入库/合并或抓图。
- 交接绑定会话和导航代际，退出开始清空已消费草稿，409保留身份；新增App真实消费测试和离线前端镜像源码比对工具，详见[登记衔接](metadata-media-registration.md)。

## 2026-10-19：最后来源移除保留媒体

- 用户明确选择保留媒体、仅移除来源，改变旧最后来源自动删除媒体规则。新增Admin单条关联POST/DELETE，原PATCH改差量SQL；CAS与回滚保护媒体、身份、原分享和非目标关系。
- Admin显示真实无来源或暂不可浏览，resources返回association_state与可见items。旧式确认/重新关联、可执行示例和专用PG验收同步，见[媒体库合同](media-library.md)。

## 2026-10-19：可见资源本地对比摘要

- 现有resources端点增加local_size_bytes/local_expire_at，原始登记值保留；Web明确标为整份分享登记大小、登记到期及当前可见数量，只统计可见items，不新增远端请求、主来源或选中文件API。

## 2026-10-19：媒体关联分享信息与完整当前目录

- 新增独立ReadShare/ShareInfo/ShareNode/ShareReadProvider合同及静态能力catalog，生产仅115匿名reader；核心按媒体关系与当前会话校验，不读取账号凭据。
- 新增resources/info/browse三个只读端点，不返回原URL或访问码；基础媒体DTO不变。列表及远端投影后复验，跨事务改变拒绝旧响应；限时并发与取消清理完整。
- 旧式双端关联资源浏览、完整目录/空目录/安全错误、到期与读取结论分离；第八个可运行示例、期限消费者及专用PG验收同步。完整边界见[分享只读](share-readonly.md)。

## 2026-10-19：本地媒体实体、泛型身份与显式分享关联

- HMS核心新增三张增量媒体表和管理员版本CRUD/软移除恢复；来源四维唯一、opaque ID保留，不以TMDB ID作主键，不自动合并。
- Admin仅通过显式whole_share关联既有本地记录，软移除引用保留。
- 旧式媒体查询与管理弹窗、原搜索框接线；不调用远端刮削、封面、扫描或任务。补第七个可执行示例和真实PG并发/事务验收脚本。完整合同见[媒体库](media-library.md)。

## 2026-10-19：链接识别归属适配器与开发合同收口

- 分享、magnet、ED2K由声明支持的网盘/下载器适配器显式提供；core只保留通用URI边界、注册分发、严格DTO、歧义与handler聚合，共享协议工具由适配器主动调用。
- P115提供三项纯识别且execution_supported=False；其它10盘只有轻量识别，无新增SDK或完整下载器插件。多个handler稳定聚合、无主选及账号字段；全部actions为空、remote_status=not_checked。
- 停用/卸载保留纯识别及管理员显式本地登记，响应显示生命周期或recognition_only；记录返回recognition摘要，内部重认可容纳规范编码膨胀且不重写原资料。detect只读认证及PluginRecord生命周期，不联网或读凭据。
- 新增适配器合同入口并同步API、记录、公共责任、类型、AI验收及内置差异；第六个可执行示例覆盖合成网盘、下载器主动调用magnet工具、真实认证API和内存本地记录。以下历史条目保留，当前行为以上述合同为准。

## 2026-10-19：本地分享记录

- 新增管理员显式登记、查询、差量编辑、软移除和恢复；(platform,share_code)唯一，访问码独立保存，省略字段保持，版本条件更新防止覆盖并发修改。
- 本地expiry_status与固定remote_status=not_checked分开，不把未知包装为远端有效，不调用旧validate、入库扫描或云端操作。
- 沿用旧式分享库弹窗，识别结果可预填但不自动保存；保留失败草稿、冲突显式刷新和晚到响应隔离。

## 2026-10-19：分享链接纯识别

- 迁移独立的单条分享/磁力/ED2K识别与认证API，返回独立分享ID及访问码，remote_status固定not_checked，actions为空；不调用旧validate/自动入库/扫描链。
- 严格host和完整URI、多个资源及访问码冲突检查，修复审查发现的ED2K有效前缀截断；未知内容不回显原文。
- 沿用旧式弹窗，工具与资源结果可识别选中链接，保留取消、旧响应隔离与嵌套焦点规则。纯格式识别不宣称平台适配或远端有效性已完成。

## 2026-10-19：开发资料分组说明修订（仅文档）

- 修正plugin-settings-ui中将scraper组和跨组入口全称为未来能力的陈旧表述；明确TMDB海报与只读metadata已实现，两个功能组共用同一plugin ID、安装/启停/删除状态和Key配置。
- 同步开发入口及接入步骤，区分主kind、显式metadata facet与尚未实现的任意多能力manifest/外部扩展框架；音乐示例仍仅用于隔离演示。
- 本次仅修订文档；9份开发Markdown的62个本地链接（含4个标题锚点）检查通过，可执行示例定向测试14 passed。不修改功能、不重跑全量或全部容器验收。原验收记录和已交付历史ZIP保留，本次不重新打包或上传。

## 2026-10-19：通用只读元数据适配器

- 新增明确metadata_sources/metadata_provider_for facet、严格MetadataItem与typed v1电影/剧集/音乐/书卷章扩展；独立插件kind=scraper，TMDB保留poster_source并共享Key/状态。
- 新增认证search/details API，静态独立权限默认拒绝，20秒/每用户2并发/取消await及执行前后复验，无匹配、入库或索引写。
- 新增独立音乐synthetic wire示例，以隔离测试数据库和真实HMS认证API执行search→details；同步公共合同、开发入口与AI验收。离线验证不代表真实TMDB Key联调。
- 保留插件统一resource_bindings和仅插件设置扫码入口；无外部SDK/无界manifest。

## 2026-10-19：绑定粒度与登录入口纠正

- 海报插件统一resource_bindings，全部分类共用；旧source_bindings输入400，原分类数据只读保留，新值优先、旧值取交集并提示分歧，不自动扩大搜索范围。
- 115新增/重新扫码迁至插件设置；网盘管理只展示已登录实例，保留浏览/账号管理，转存及转存目录仍待业务切片。
- 支持父子弹窗最上层焦点/键盘和重叠inert恢复；设备切换串行等待旧会话取消。同步可运行例子和契约测试。

## 2026-10-19：插件设置弹窗与逐海报来源资源绑定（历史）

- 按实际功能分组；config_fields在旧样式弹窗编辑，保留掩码、取消无写、失败留稿、未保存确认与键盘焦点。115核心账号入口和稳定account_id不变。
- 新增core source_bindings、管理员绑定读取、按权限过滤context及scoped search；配置与绑定同事务，未绑定不回退，删除保留引用但禁止执行。
- 保留逐资源源身份与分页，回包前重新验证授权；available_source_keys裁剪分页旧结果，25秒聚合预算及断连清理。全局搜索兼容不变。
- 新增可运行核心绑定示例及契约测试；不引入SDK、外部运行时或多能力manifest。

## 2026-10-19：正式开发入口与可执行契约

- 集中公共metadata/config、DTO、错误、权限、完整性、凭据与生命周期规范；分别描述三种执行类型、四个内置插件差异。
- 为新通用数据源说明 ResourceSearchPage 的none/page/cursor与total_kind语义，静态来源权限声明和supports_cloud_types能力；PanSou作为单个无分页案例。
- 增加三套真正运行的synthetic示例与加载它们的契约测试：推荐本地过滤仍保留分页、独立records数据源、MockTransport网盘及synthetic登录工厂。
- 加入AI开发任务模板、验收清单、可复现命令及兼容边界；没有引入外部安装器、独立SDK或多能力manifest。
- 记录115当前只读、目录item、多账号与扫码的实现边界；真实扫码/真实账号/部分app Cookie与固定web API兼容性仍待单独验证。

- 元数据补强：限制权限为插件自有静态声明；执行期间配置快照变化统一409并压制旧结果，含success/异常/timeout分支；无facet scraper仍保留管理入口。
