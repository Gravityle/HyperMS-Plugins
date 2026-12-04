# AI 辅助开发任务与验收

本轮本地整合验收完成：后端全量8260项、前端954项及类型/构建通过；16组实际桌面/390px流程、4项HTTP检查与独立12项异常清理检查通过。已取消的索引删除UI成功分支仍未验证。统一 schema34（历史本地阶段基线；现行主线已收敛至纯 PostgreSQL 17 架构），未部署NAS，组合PG/Linux/恢复仍未验。 见本轮整合回执（本地档案 `acceptance-final.json`）；封包完成以同目录completion-final.json为准。

当前源码与示例以新本地整合candidate（本地档案 `candidate-final`）为准；本轮本地验收完成，不得把下面固定638的历史命令或旧通过数当成本轮结果。命令、真实导入路径与结果已由本轮实际回执记录。schema34与排除范围见[整合边界](../refactor/LOCAL_INTEGRATION_20261028.md)。

将下面模板复制给 AI，填入明确的平台证据与范围。AI 必须先读当前代码和可执行示例，不要凭常见 SDK 经验虚构方法。正式生产代码仍需人工审查后纳入 catalog。

## 可直接使用的任务模板

```text
你从开发入口明确选择并记录身份的版本创建独立工作副本，实现一个待审核的内置插件。
先记录源码身份与锁环境；不得直接修改冻结candidate，不选择含暂停auth/browser的根backend。

目标：<平台/展示名>，选择一个 kind：poster_source / resource_source / drive_adapter / scraper / media_server。
只读元数据允许在已有插件上实现明确metadata facet，保留同一plugin_id/设置。
若范围仅为纯链接识别，在网盘/下载器所属适配器声明RecognitionProvider，
无需完整运行时；先读link-recognizers.md、share-links.md、share-records.md及第六个link_recognizer.py示例。
插件 id：<稳定唯一 slug>；source/drive key：<稳定唯一 key>。
允许范围：<只读功能、允许改动的路径>。
明确不做：真实账号/凭据/扫描二维码、远程写操作、外部安装器、假 SDK。
平台协议证据：<官方文档或已提供的脱敏静态 fixture；不得填私人 URL/真实响应/密钥>。
配置：<声明字段及运行默认值，敏感性，是否可为空；账号Cookie禁止进入plugin config>。
会话与隔离：<管理员会话复核；网盘需说明多账号与 generation 隔离>。
分页：<none/page/cursor；上游total是否exact/estimate/unknown；结束信号与预算>。
输出：<推荐卡片 / ResourceCandidate+ResourceSearchPage / DriveNode+status / MetadataItem>。

先阅读：
- docs/developers/README.md、public-spec.md、extension-types.md、builtin-differences.md；
- backend/hms/plugins/contracts.py、registry.py、catalog.py；
- 所选类型的真实DTO、调用方、现有适配器及测试；
- docs/developers/examples/ 对应完整示例和 backend/tests/test_developer_examples.py。

实现要求：
1. 写明现有Protocol和实际工厂签名，构造器和metadata不联网；core不解析平台payload。
2. 实现真正的新平台映射。数据源不要复制PanSou的merged_by_type格式作为公共契约；
   用自己的响应fixture映射ResourceCandidate，并在需要时返回ResourceSearchPage。
3. 验证独立 source key 的安装、启停与配置隔离；测试启用/停用此源与 PanSou 互不影响。
4. 实现明确的超时/响应大小/分页完整性限制，拒绝重定向及注入client默认凭据；
   任何失败不可伪装成功空结果，错误不可回显原始响应/凭据/私有URL。
5. 多source的resource_key在插件内唯一；网盘账号与generation由core固定，
   默认账号变化不能重定向已开始的操作；不实现静默换号。
6. 用MockTransport或纯synthetic数据写可运行示例和有意义的契约测试，禁止真实网络；
   注入client由调用方关闭，自建client异常/取消时释放。
7. 先用PluginRegistry(db, catalog=(YourPlugin,))隔离验证。提交明确catalog diff供人工审查；
   纯识别改用独立recognition catalog隔离注册，不初始化账号工厂或PluginRegistry；
   不设计外部包加载、无界manifest或独立SDK。
8. 运行相关测试和开发示例，将实际命令、结果、风险及待确认事项写入交付说明；
   不把离线协议测试描述成真实平台/账号验证。
9. 更新公共规范的必要变更、单插件差异和CHANGELOG，保持共同规则单一来源。

验收完成前持续修复；不要停在概念设计、伪代码或“后续可补测试”。
```

如果协议证据不足，先实现可验证的纯映射/错误路径并明确标记待确认项，不得猜一个 endpoint 后用真实账号试探。新增推荐过滤参数、网盘登录机制或非数字 ID 需要审查 core 支持；不得偷偷用现有参数承载另一种含义。

## 审查清单

- [ ] 只有一个明确 kind；ID/source key 唯一稳定；没有虚构外部安装、SDK、后台scraper调度器或无界manifest。
- [ ] config_fields 与实际默认/校验一致，registry 的512字符限制有考虑；敏感掩码与独立加密凭据没有混淆。
- [ ] metadata、Protocol/工厂、DTO 类型和必填/默认与当前代码一致；返回的是实际 dataclass/TypedDict/Pydantic DTO形状。
- [ ] 新数据源能解释自己的 payload → 候选映射；无需 core 新增平台特定分支；独立 source key 启停与PanSou隔离。
- [ ] none/page/cursor 参数与 descriptor 一致；unsupported cloud_types 明确拒绝；total_kind准确、has_more有证据、无截断成功；多source身份无冲突。
- [ ] 推荐的本地过滤不修改上游分页；图片精确策略不包含登录头，代理回退仍经core校验。
- [ ] 网盘的账户选择、status/browse/item会话校验与generation并发复核均受core约束；item能力不被夸大为文件详情。
- [ ] 目录聚合有时间/页数/节点/字节预算，检查页码或offset、路径、总数漂移、重复与提前空页，失败时不返回半个目录。
- [ ] 客户端无隐式共享账号，注入与自建资源各归其主，关闭/取消不泄漏连接，不跟随平台重定向或继承client秘密。
- [ ] 插件启停、tombstone、删除清config、恢复空config已测；网盘账号独立断开，加密密钥独立保存且0600，失败关闭。
- [ ] 扫码owner绑定HMS会话、120秒期限/2秒poll、HMS显式confirm/替换要求未被adapter绕过；测试没有真实QR或真实Cookie。
- [ ] 没有 task/walk/cache/平台写能力的越界承诺；未来task明确绑定account_id+generation，失效不换号。
- [ ] 示例实际加载执行，测试禁真实网络、旧配置、真实密钥/账号/私人URL与远程副作用；运行命令可从干净checkout复现。
- [ ] 人工审查协议来源、安全边界、兼容性及catalog diff；记录真实平台尚未验证的项目。

## 历史638协议核对命令（不验证新整合候选）

现行源码、独立候选与环境选择统一以[开发入口](README.md#当前源码与候选适用范围)为准。以下历史文档收敛只复验已有示例与五项HTTP组合合同，从仓库根目录执行：

```sh
python3 artifacts/acceptance/local-convergence-20261028/verify_protocol.py
```

该命令不运行全仓、不安装依赖、不选择根editable包；真实源码与导入路径会写入补证回执。新增实现应在自己的独立工作副本/锁环境选择对应专项，只有实际改动、失败或未解问题才扩大回归。不得以本次合成验证代替真实平台、PG、Linux镜像/恢复或NAS发布。

## 交付报告格式

用简短文字给出改动文件、实现行为、测试命令与真实结果、已知风险、待确认的平台证据；不要写“支持全部功能”或将synthetic扫码成功当成真实认证成功。版本号和兼容性按 [版本记录](CHANGELOG.md) 维护。

## 设置与自动类型匹配变更的额外验收

- [ ] 按[类型合同](plugin-types.md)补齐静态版本、内容/资源声明和角色接口，不执行外部代码验证声明。
- [ ] 明确条目只搜该类型；真正缺失按插件类型并集去重；非法/歧义拒绝，无用户类型选择或无关fallback。
- [ ] 首页签发proof，context/search均验证当前用户/会话/配置/声明；await与最终聚合前复验，变更丢弃旧结果。
- [ ] 每条resource_type须adapter证据；候选保留多handler但不执行，不用hint伪造类型，不选择账号。
- [ ] 旧binding备份保留且写拒绝；UI不再编辑绑定；保留逐来源分页、取消、权限裁剪及旧样式。
- [ ] 当前允许在独立锁环境执行有界本地合成验证；NAS/Linux专项仍是独立未验门槛，静态检查不算动态通过。

## 只读元数据额外验收

- [ ] 阅读[元数据合同](metadata-adapters.md)，显式facet与单一plugin状态一致，types/capabilities独立声明。
- [ ] 使用独立wire fixture证明通用core无需平台分支；opaque ID含冒号/斜线原样search→details，无强制TMDB ID/年份。
- [ ] typed v1扩展、四维身份、external_ids、field_sources与None/空值准确，失效响应和错误脱敏；图片不自动fetch。
- [ ] 通过真实认证API或core executor验证会话、source/type与详情身份；限时、并发、取消await、前后复验有测试。
- [ ] 不引入季集/AI识别/自动匹配/入库/enrich/索引写/媒体合并/播放器阅读器；书卷章只承诺schema，动漫归类规则待定。
- [ ] 在途配置有效变更使search/details返回409且不回旧结果，配置同值正常，快照不回显。

## 纯链接识别额外验收

- [ ] 分享、magnet、ED2K规则归声明支持的网盘或下载器适配器；共享工具必须主动调用，删除注册无core兜底，不新增平台/协议core分支。
- [ ] 严格不可变RecognitionMatch与RecognitionProvider、固定安全错误、exclusive冲突、handlers全部内容一致且稳定排序；多个handler顶层无主选、不含account_id。
- [ ] extract_spans只扩展通用URI同起点、不跨独立URI或抽取未知外层嵌套链接；覆盖ED2K空格和伪装输入。
- [ ] 纯函数不联网/读库/读凭据/选账号/构造SDK；API只读认证及PluginRecord生命周期，actions=[]、execution_supported=False、remote_status=not_checked。
- [ ] P115三种识别及其它10盘recognition_only状态准确；停用/卸载仍识别和管理员显式保存，原记录身份/访问码/版本不变，不能重认时unrecognized。
- [ ] 运行第六个link_recognizer.py和test_recognizer_providers/test_link_recognition/test_share_recognizer_integration/test_developer_examples；不借识别注册扩大到SDK、下载器运行时或远端动作。


## 本地媒体与关联的额外验收

- [ ] 遵守[媒体库合同](media-library.md)：稳定本地ID、四维来源唯一、七类媒体、opaque ID原样，不自动合并或获取MetadataItem。
- [ ] version条件更新和数组整体替换原子，冲突409不覆写；软移除恢复保留身份和whole_share关系，新绑定已移除分享拒绝。
- [ ] 未认证访问返回401；已移除详情与列表状态筛选符合合同。
- [ ] 显式本地操作、旧式双端UI、409保稿、取消与上下文变化/卸载使晚到详情及401失效。
- [ ] 运行第七个media_library.py、test_media_library/test_developer_examples、前端专项和独立PG并发/回滚验证，不将引用当作扫描或远端授权。

## 分享只读额外验收

- [ ] 按[真实合同](share-readonly.md)实现ReadShare/严格DTO/无参async context工厂及静态provider；无平台特定core分支。
- [ ] 只从现存关联媒体进入，独立目录/平台权限，基础媒体DTO不变；列表不泄露隐藏数量、URL、码或账号。
- [ ] 投影完成后新事务重验列表与远端结果，跨PG连接撤权/改关系/改期限不可回旧数据；取消等待退出并释放名额。
- [ ] 平台失败忽略附带数据，未知/快照/风控固定失败，无半目录或自动风险重试；本地期限不阻断，本次checked不等于有效。
- [ ] 第八个示例、协议/API/期限/前端测试和专用PG脚本实际执行，真实平台另标待联调，保持原网盘管理与插件登录边界。

## 来源取消保留媒体的额外验收

- [ ] 遵守用户确认的新规则：最后来源移除仍保留active媒体、元数据、身份、原分享记录及所有非目标关系，不复制旧跨媒体硬清理或自动删除。
- [ ] 单条Admin POST/DELETE和原PATCH同版本CAS、同事务回滚；差量SQL不重建未变关联，新增只允许active分享且最多100，不自动恢复。
- [ ] 真实none/associated与当前可见零项区分；末端会话失效/关系变化仍丢弃旧投影。
- [ ] 确认取消不写，成功采用新version并刷新，重新关联恢复展示，409保留上下文；共享媒体不受影响，迟到响应和关窗受护栏。
- [ ] 第七个示例、专项测试及PG跨连接CAS/回滚/在途读取取消关系有真实证据；规则授权只覆盖代码与合成验收，不运行正常库清理。

## 元数据显式登记衔接的额外验收

- [ ] 按[衔接合同](metadata-media-registration.md)，只复制当前详情自身title/year/type和四维identity；不推断external_ids或field_sources身份、抓图或预选分享。
- [ ] 仅Admin显示登记动作，App交接验证当前会话/导航代际，原POST继续Admin；预填和取消不写，保存不走enrich/merge/自动重试。
- [ ] 预填类型固定，名称/年份明确编辑和opaque Unicode身份保留；超过本地标题上限提示修改，不截断。
- [ ] 409保留identity草稿；取消、常规重开、expired和退出开始清空一次性草稿，退出挂起/失败不留下可保存表单。
- [ ] 实际浏览器和组件/App消费测试；后端未变时只验证源码同基线及必要静态镜像，不伪报重复全后端/PG。


## 管理员自有文件访问资料

已实现的独立合同、精确工厂及原URL＋必要头政策见[文件资源](file-resources.md)。真实115兼容性仍待联调。实现时同步保持第九个离线示例与协议/会话/迟到清理测试，不导出登录Cookie或请求文件内容。

## 媒体服务器连接检查追加验收

- [ ] 阅读[媒体服务器合同](media-server-connections.md)，固定受保护只读端点，不把公共状态当Key验证或引入隐式登录/刷新。
- [ ] sensitive与encrypted_config_fields分开声明，公开输入只收字符串；掩码保留、空值/删除清除，purpose跨字段失败，共享密钥丢失不覆盖现有密文。
- [ ] 未配置不联网、只有Admin显式检查；await前结束SQL事务，配置/ABA/会话变化拒绝旧响应，任何失败和重复取消都await关闭。
- [ ] 运行media_server.py、协议/核心/UI测试及独立PG代际验收；MockTransport通过不宣称真实平台联调，库/统计/Jellyfin单独迁移。
