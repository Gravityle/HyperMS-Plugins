# 自有目录显式索引 HTTP 与运行合同

此文描述本版本目录索引源码合同；实际部署状态与验收范围以迁移文档及对应发布回执为准。通用插件要求以[公共规范中的 IndexDrive 契约](public-spec.md#显式有界索引插件契约)为准，115 为首个生产适配器。

## 范围与授权

仅管理员显式触发，读取网盘后写 HMS 本地完整快照。有效 HMS 会话、active 插件、已连接且 enabled 的明确账号以及 `drive_index` 声明均需通过；读取前后、发布前重新检查账号代际、权限和插件/凭据状态。默认账号切换不会重定向任务。无自动调度、远程写入、自动转存/分享/删除/重命名；不生成 STRM、不整理媒体，HEAD 默认关闭。

根身份由管理员、drive_type、account_id、account_generation、root_id、recursive 确定。请求还冻结 expected_revision；首次范围为 0，重建或删除后使用 scope 返回的当前单调 revision。平台 key 匹配 `[a-z0-9][a-z0-9_-]{0,31}`，目录和文件 ID 是 1–256 字符不透明非空白文本且无控制字符。account_id 最多 64 字符；generation 为正整数，revision 为非负整数。不要把平台目录 ID 与 HMS 快照根 ID 混用。

## HTTP

均遵循现有会话、无缓存与错误 envelope；成功为 `{"success":true,"data":...}`。写操作要求同源及 JSON，body 严格类型且拒绝额外字段；未知/重复 query 按现有严格查询规则拒绝。跨属主对象 404。

| 方法与路径 | 输入 | data |
| --- | --- | --- |
| `GET /api/v1/drive-index/scope` | 必填 query `drive_type,account_id,root_id,recursive`，recursive 仅 `true/false` | 六字段 scope：`drive_type,account_id,account_generation,root_id,recursive,expected_revision`；只检查本地状态，不读远端 |
| `POST /api/v1/drive-index/tasks` | 六字段 scope 加 `idempotency_key`（1–128 位 `[A-Za-z0-9._:-]+`） | 202，统一任务 DTO |
| `GET /api/v1/drive-index/roots` | 可选 `limit=20`（1–20）、`offset=0`（0–100）、`keyword`（最多256字符）、`drive_type` | `{items,total,limit,offset}`；仅当前授权且未删除的已发布快照，过滤后计数与分页 |
| `GET /api/v1/drive-index/roots/{id}/files` | 必填正整数 `expected_revision`；`limit=50`（1–50）、`offset=0`（0–5000） | `{root_id,revision,items,total,limit,offset}`；items 为 DriveNode，包含目录与文件，total 为 node_count |
| `DELETE /api/v1/drive-index/roots/{id}` | JSON `{expected_revision}`，正整数 | `{id,revision,deleted:true}`；活动任务或版本不符为409 |

根 DTO 为 `id,drive_type,account_id,account_generation,account_label,root_id,recursive,name,path,revision,indexed_at,file_count,video_count,node_count`。文件分页要求固定 revision，版本变化409后重新取根，不能拼接不同版本。scope/tasks expected_revision 和 DELETE/files revision 上界为 `9223372036854775806`；account_generation 上界为 `9223372036854775807`。

`GET /api/v1/tasks` 省略 task_type 仍默认 `share_scan`；只有显式 `task_type=all` 才聚合所有类型，`task_type=drive_index` 单独筛选索引。现有详情与取消按任务 ID 分派。索引 DTO 的 `task_type="drive_index"`，request 为六字段 scope，`can_retry=false`，完成 result 为 `{index_root_id,revision}`。状态沿用 `pending/running/cancelling/completed/failed/cancelled/uncertain`，phase 为 `queued/collect/publish`。失败后由原目录或根卡片明确重新索引，重新读取 scope；不存在索引任务行内 retry。

同一管理员、同一 key、同一请求重放返回原任务，变更请求409；认证版本也参与请求摘要。未知提交响应应查询/重放原 key，不能盲目生成新任务。完成回执记录当次 revision，查询不依赖该快照现在仍存在或仍为同一版本。

## 完整性、预算与恢复

一次读取共享20秒、64请求、单响应4MiB、总响应16MiB；树遍历最多32次完整目录读取（含显式根目录）、5000节点、递归目录深度16（根为0）、8MiB投影。校验根、各层、全部分页共享同一预算。异常、分页不完整、重复 ID、循环、超限或授权变化均失败，不发布部分结果。任务共用原单实例所有权和全局4/每管理员1额度；取消等待 reader 清理完毕才释放额度。

完整读取并重新授权后，同一事务替换 entries、更新 root、从 collect 转 publish 并完成任务回执。读取或明确发布验证失败保留旧完整快照。提交结果未知只查持久状态，不重读、不再次发布；持久 publish 未决记录保留范围围栏。重开应用不会自动重新执行原任务。

删除只移除本地 entries，根保留 tombstone 并增加 revision，任务、幂等摘要和完成回执不删除；现有分享任务重试回执也不受影响。不存在逐文件删除接口，以免将完整快照变为残缺快照。存储新增 roots/entries/tasks 三张专用表，既有分享任务字段与重试证据保持原样，按显式 schema 升级流程迁移。

## 离线示例

在候选根运行（仅复用依赖，不联网）：

```sh
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=backend /workspace/HyperMS/backend/.venv/bin/python -B docs/developers/examples/drive_adapter.py
```

示例检查 `folder:films` 与 `file:movie`，经 MockTransport 验证根与完整直接子项并展示共享请求/字节计数。它只演示接口与计量，不是生产插件安装包，也不证明真实平台分页或本片端到端验收通过。

预算计数说明：目录数量按实际完整目录读取回调计费，非递归结果中的子目录条目不额外消耗目录读取次数；深度限制只作用于递归目录，深度16的目录下可包含第17级文件节点。所有分页仍共用请求数、响应字节和时间预算。
