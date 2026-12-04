2026-10-23 后续更新：现已实现[管理员可信插件包导入](../../plugin-packages.md)。本目录的 `build_package.py` 可生成新的真实导入格式：`PYTHONPATH=backend backend/.venv/bin/python docs/developers/examples/offline_home_demo/build_package.py /tmp/offline-home-demo-import.zip`。历史源码 ZIP 与 declaration.json 仍不是可导入文件。下文“没有导入入口”属于本演示初次交付的历史边界；现行能力以导入合同为准。

# 纯虚拟影视首页演示包 1.0.0

本包使用原创虚拟内容演示现行 HMS 接口。它是供开发者审核、导入 Python 测试进程的源码包，**不是可在当前 HMS / NAS 插件页面上传安装的包**。`declaration.json` 是类属性的静态镜像，供核对和测试使用；HMS 没有声明 JSON 的导入协议。

## 实际规范与接入边界

核对日期：2026-10-23。代码基线 `hyperms-backend 0.1.0`；插件自身 `version=1.0.0`、`type_contract_version=1`；元数据 DTO `schema_version=1`。这些版本含义不同，公共文档没有一个额外的“全局插件协议版本”。实际接口事实来自仓库的 `docs/developers/public-spec.md`、`plugin-types.md`、`metadata-adapters.md` 以及 `backend/hms/plugins/manifest.py`、`registry.py`、`catalog.py`、`main.py`。

部分规范文件顶部仍保留当时“待NAS验收”的历史状态；当前部署/迁移结论应结合 `docs/refactor/CURRENT_MIGRATION_MAP.md`，不能仅凭旧标题推断现状。本包没有改变任何接口版本或应用业务代码。

| 能力 | 本包提供什么 | 现有消费者/限制 |
|---|---|---|
| 首页列表/来源 | 电影、剧集两个推荐来源，各6条虚拟条目 | 现有首页来源与推荐接口；只有先经审核纳入应用catalog才会显示 |
| 分类/年份 | 温馨日常、科幻想象、旅途探索；可选年份 | 复用现有 `category/year` 筛选控件；对全量12条内存数据先筛选，再分页 |
| 推荐分页 | 固定每页3条，精确total、page、has_more；越过末页返回空页 | 现有首页“加载下一页”，无游标或全局资源页码 |
| 首页卡片摘要 | 原创标题、年份、分类与简介 | 点击卡片进入原影片资源搜索，摘要取自卡片；不会自动调用metadata详情 |
| 独立详情/名称查询 | metadata facet 支持 movie/tv、search/details | 通过现有“元数据查询”及元数据HTTP接口使用；不是新增首页详情端点或点击消费者 |
| 资源搜索分发 | 每张卡片明确 `content_type=video`，推荐来源也声明video | core签发搜索上下文，并按类型、启停、配置、权限匹配当前资源来源；本包不绑定也不提供资源来源 |
| 图片 | poster/backdrop为空，图片请求一律403 | 现有UI空海报占位；不含图片文件、远程URL或图片下载策略 |
| 安装 | 供审查的Python类和声明镜像 | 当前“安装”仅恢复reviewed catalog中已有代码的数据库状态；不读取ZIP/JSON/Python上传包 |

`content_types=('video',)` 描述影视领域，`media_type` 的 movie/tv 描述实体结构。`resource_types=()` 因为本插件不输出资源候选、不接收网盘或下载器任务。声明的 `image_request` 为当前poster_source必需接口，其实现明确拒绝一切图片传输。

本包不包含任何网站域名、DOM、抓取规则、实际文件名或媒体文件，不连接外部平台；不实现播放、下载、转存、账号或凭据配置。校验脚本中的 `offline.test` 和 `images.example.invalid` 仅为ASGI请求标签/被拒绝的输入，均不经网络访问。

## 文件

- `plugin.py`：固定12条原创内容、纯推荐provider、独立metadata provider和完整静态类声明。
- `declaration.json`：声明镜像，明确 `HMS_import_supported=false`。不提供执行入口、安装钩子或JSON加载器。
- `verify.py`：6组离线测试，包含真实Registry、manifest/MetadataItem校验和真实ASGI认证路由。
- `sample-output.json`：真实provider生成的可阅读样例；不含会话令牌、搜索proof、密码或资源链接。
- `SHA256SUMS`（发布ZIP内）：各源文件与说明的校验值。

## 本地验证

使用本项目已存在的 Python 3.12.13 环境与锁定依赖。在 HyperMS 仓库根目录运行：

```sh
PYTHONPATH=backend backend/.venv/bin/python docs/developers/examples/offline_home_demo/verify.py
```

若把ZIP解压到其他目录，仍需使用这份HMS源码及其既有环境；把上面的脚本路径改为解压后的绝对路径。它不是独立SDK，也不要求新装依赖、启动Docker或配置账号。

验证仅使用 `HMS_DB_URL` 指定的测试 PostgreSQL 数据库及合成管理员会话。通过显式、局部、测试期间的 `patch(BUNDLED_PLUGINS, ...)` 注入本包，不修改真实catalog文件。

6组覆盖：完整静态声明与安装生命周期；电影/剧集3/3/0分页及先筛选；输入/图片拒绝；12条详情与名称搜索及结果独立副本；元数据错误边界；真实HTTP会话校验与服务端proof/自动分发。推荐非法页在provider中为400；HTTP `page=0` 在FastAPI查询校验层返回422。合法但不存在的详情ID在provider中返回None、HTTP返回404；未认证请求返回401。

资源分发使用验证脚本内的两个video空结果探针和一个anime探针：两个video均被匹配，anime不被调用；停用其中一个后仅调用另一个。探针不属于交付插件、不提供任何可执行资源URL，也不用于生产catalog。此项证明类型路由，不证明真实外部资源源可用。

socket连接、DNS、真实httpx transport、凭据加解密/密钥访问在测试时全部阻断。实际API请求使用 `httpx.ASGITransport`，不监听端口，不接触NAS、正常数据库或现有登录会话。关闭/清理均由测试生命周期负责。

## 后续审核接线说明（本轮未执行）

当前生产扩展流程是：审核此类及测试 → 将代码以普通模块纳入应用源码 → 在 `backend/hms/plugins/catalog.py` 显式登记已审核类 → 用同一应用构建部署 → 使用现有插件设置管理状态。metadata facet 的独立权限由审核catalog登记；推荐与metadata来源key不可与其他插件重复。

本轮没有执行以上生产接线，没有增加动态import、上传安装器、外部代码加载或沙箱，没有改catalog、界面、容器或NAS用户数据。若未来要进入NAS首页，需要另行授权相应审核接线与部署；不能通过复制文件进运行容器规避目前无外部导入路径的事实。

## NAS与验收范围

本轮NAS安装/导入验收未执行：当前 `http://nas.example.invalid:18116/` 所用代码没有外部包或声明导入路径，现有catalog也没有此演示插件。没有发起安装写请求、SSH/sudo、密码输入、容器替换或正常数据修改。旧8115/8196与SPlayer保持不变。

本包通过的本地ASGI验证不等于浏览器端到端、真实平台或NAS安装通过。未增加新页面，未变更旧布局；页面消费者关系仅经实际前端源码核对。
