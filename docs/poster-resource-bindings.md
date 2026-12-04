# 海报来源与资源搜索源绑定（历史合同）

**以下为旧版历史记录，当前执行规则已由[插件类型与自动匹配](plugin-types.md)替代。** 旧绑定只保留备份读取，显式 resource_bindings 写入（包括 null、[]）均拒绝；搜索必须携带首页签发的 search_context，按当前类型及权限匹配。下面的旧写入示例不能用于当前接口。

本合同属于 HMS core。海报插件继续只提供推荐，资源源插件继续只提供独立搜索；两者不相互调用，也不依赖 PanSou 的协议、名字或权限。管理界面见[插件设置弹窗](plugin-settings-ui.md)，候选、分页、权限和错误仍遵守[公共规范](public-spec.md)。

## 插件统一选择与兼容读取

绑定键是海报插件ID，例如`douban`、`tmdb`。每个海报插件只有一组搜索源，所有分类共用；`douban-tv`和`douban-movie`不是两套可编辑绑定。值是资源descriptor的key，有序去重、每插件最多16项。空列表明确不绑定，没有历史值的插件默认未绑定，不自动选择全部。

核心以`AppSetting(key='poster_plugin_resource_bindings')`保存插件引用，不能写入插件config。管理员读取：

```http
GET /api/v1/homepage/resource-bindings
```

```json
{"success":true,"data":{"bindings":{"douban":["pansou"],"tmdb":[]},"legacy_conflicts":[]}}
```

管理员在一次更新中提交该插件配置与统一搜索源：

```http
PUT /api/v1/plugins/douban
Content-Type: application/json

{"config":{},"resource_bindings":["pansou"]}
```

- 原有enabled、config仍可独立使用。省略resource_bindings或传null保留原值，传[]清空；只修改URL所指插件，保留其他插件绑定。
- 非poster_source提交列表400。新增引用仅接受当前已安装资源源，可保存已停用/未配置项但不能执行。有效旧列表中的失效引用可保留或取消，不能作为另一个插件的新失效引用。
- 未认证会话无读取或写入权限，后端401；UI只有一组复选项，取消无写、失败留稿，旧敏感字段掩码保留规则不变。
- 配置、enabled与resource_bindings同事务，任一失败全部回滚。PostgreSQL upsert/行锁串行化不同插件合并；同插件最后一次成功保存生效，当前没有版本冲突提示。
- 停用/删除阻止执行但保留core引用。移除清普通插件配置；重装稳定ID后恢复引用可见性，执行仍要启用、配置与当前授权。网盘账号另行管理。

早期`homepage_resource_bindings`按分类保存的原始数据只读保留。新表已有该插件项（包括[]）时以新项为准；否则沿用该插件**所有分类列表的交集**，未配置分类按[]处理，保持首列表顺序并去重。不同列表将插件ID加入仅Admin可见的legacy_conflicts。不会取并集扩大旧分类的请求范围，也不会在GET中改写旧数据；管理员在弹窗确认并保存统一列表后，新设置覆盖生效，旧原始数据仍保留。旧字段source_bindings（包括null）明确400，不能继续偷偷写分类级配置。

绑定本身不改变各资源源的安装/启停配置，也不会把115账号Cookie交给资源搜索插件。

## 影片入口上下文

首页卡片将其真实海报分类 `source_key`、title、external_id、media_type、year传给本地影片资源弹窗。弹窗先读取上下文，用户明确点击搜索才查询；当前搜索协议只使用source key和关键词，其余影片字段不是识别/刮削执行能力。不能只传title后调用全局搜索来替代绑定入口。

```http
GET /api/v1/homepage/resource-context?source_key=douban-tv
```

`data` 包含 `source_key`、`status`、`message`、`sources`、`bound_count`、`unavailable_count`。sources是当前绑定中**已安装、启用、configured不为False且当前账号有权访问**的资源descriptor，按绑定顺序排列。失败项只计数，不向无权用户暴露source key或名称。

| status | 含义 |
|---|---|
| unbound | 没有绑定；sources为空，不查询其他来源 |
| ready | 全部绑定当前可用且有权访问 |
| partial | 至少一个可用，其余失效/未配置/未获授权 |
| unavailable | 有绑定，但无可用且获授权的来源 |

不存在的海报来源404，已停用海报插件403，未登录401。同一海报插件的所有分类解析同一组绑定。这里不联网、不拉取推荐，也不检查用户是否刚从某个卡片进入。`source_key`是范围约束，不是签名凭据；调用者手写参数仍须通过相同授权。

## 范围内搜索和逐来源翻页

```http
GET /api/v1/homepage/resource-search?source_key=douban-tv&keyword=movie
GET /api/v1/homepage/resource-search?source_key=douban-tv&keyword=movie&resource_source_key=example-resource&page=2
```

必填 `source_key` 与有效 `keyword`（1–200字符、trim后非空、禁止控制字符）。可选 `resource_source_key`、`cloud_types`、`limit`、`page`、`cursor`沿用单源执行合同；limit未传时分别采用各源的default_limit，上限不超过其max_limit及core300。各源不支持的筛选/分页不会被静默忽略。

不指定resource_source_key时只查询当前可用绑定的首批结果，page/cursor必须省略，否则400。指定来源必须在所属海报插件统一绑定及授权可用集合中，否则403；不重新选择其他来源。分页必须显式指定一个来源，并按它声明的none/page/cursor使用参数；当前Web支持逐来源下一页，不自动遍历全量结果。

成功envelope中的 `data`：

| 字段 | 语义 |
|---|---|
| source_key | 此次海报上下文 |
| status, message | ready / empty / partial / error / unbound / unavailable，及脱敏说明 |
| items | 统一ResourceItem列表；复合身份为 `(source_key, id)`，不同源相同id不得合并 |
| source_results | 每个实际查询来源的source_key、label、status、message，以及其原分页元数据；不重复嵌入items |
| available_source_keys | **返回时**仍可用且已授权的绑定key，用于分页时裁剪旧结果和下拉选项；不包含无权来源 |
| bound_count, unavailable_count | 当前绑定总数与不可用数，不能据此扩大执行范围 |

source_results中的status为ready/empty/error；成功项保留pagination、has_more、page或next_cursor、total、total_kind、limit。聚合结果不声称拥有一个全局页码或全局总量。Web以逐源元数据推进，合并旧页前按available_source_keys裁剪，清除新撤权来源旧结果；unbound/unavailable直接清空，403/404也清空当前结果，保留错误且不重试其他源。

单源失败与成功并存为partial；所有执行源失败为error，不能伪装empty；全部成功无items为empty。绑定为空/全部不可用时不启动provider。最多3个并发、整体25秒预算，预留Web30秒请求超时内的传输时间；超时取消并等待子任务清理，保留已完成来源及失败说明。HTTP断开也取消并等待清理。

执行前和异步调用返回后重新读取会话、auth_version、权限、海报/资源生命周期与绑定。撤销登录401，海报停用403，显式请求来源失效403；聚合请求删除已失效来源身份和结果。数据源实现必须配合async取消并释放客户端；核心超时不构成第三方Python代码沙箱。

全局 `GET /resource-sources/{source_key}/search` 与旧 `GET /library/resource-sources/pansou` 不受海报绑定影响，继续使用各自权限和生命周期检查。当前结果地址仅展示，不隐式打开、取文件、转存、入库或创建任务。

## 可运行合同

[poster_resource_bindings.py](examples/poster_resource_bindings.py)复用两套离线适配器，实际调用核心未绑定、插件统一绑定、首批、显式第二页、停用流程。它使用隔离 PostgreSQL 测试库（`HMS_DB_URL`）和临时reviewed catalog，无联网/凭据/SDK。后端API测试另外覆盖原子回滚、权限、会话撤销、取消、超时及竞态。

```sh
PYTHONPATH=backend backend/.venv/bin/python docs/developers/examples/poster_resource_bindings.py
backend/.venv/bin/python -m pytest -q backend/tests/test_developer_examples.py backend/tests/test_poster_bindings.py
cd frontend
npm test
npm run type-check
npm run build
```

PostgreSQL集成使用 `scripts/verify_docker.py` 的独立容器和数据库，内嵌公开合成数据源验证真实行锁、并发合并、原子回滚、独立权限、逐源分页及读取不写库。不要指向已有数据库或把合成通过报告当真实服务验收。
