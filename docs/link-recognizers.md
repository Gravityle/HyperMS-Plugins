# 适配器的纯链接识别能力

所有链接识别由支持它的网盘或下载器适配器声明并提供，包括磁力和ED2K。核心只负责通用URI边界、已注册能力调度、严格DTO、歧义处理及handler候选聚合；不维护平台域名/路径/密码规则，也不自动识别固定协议。删除对应适配器能力注册后，该协议不会由核心兜底识别。

## 能力与真实签名

合同见[`share_recognition_contracts.py`](../../backend/hms/plugins/share_recognition_contracts.py)，调度见[`link_recognition.py`](../../backend/hms/plugins/link_recognition.py)。provider实现同步纯函数：

```python
def recognize_share_link(url: str, access_codes: tuple[str, ...] = ()) -> RecognitionMatch | None: ...
```

不属于自身格式返回None；自身口令错误可抛合同中的固定LinkRecognitionError。禁止网络、数据库、凭据读取、SDK/client构造、账号选择或写操作。构造函数不是识别前置条件；P115通过静态method提供能力，不实例化已登录账号适配器。

`RecognitionMatch`严格、不可变、禁止额外字段，字段为`normalized_url`、`content_key`、`share_code=""`、`receive_code=""`。平台规则、规范地址与内容key都由适配器决定。HTTP分享保持`(platform,share_code)`，不把访问码放入身份；磁力/ED2K保持既有整条规范URI身份，包括tracker/query差异，不因承接适配器、账号或粘贴顺序改变去重。

注册项`RecognitionProvider`的真实字段为：

```python
RecognitionProvider(
    key="example-drive.share", platform="example-drive", label="Example drive",
    plugin_id=None, resource_kind="share", recognize=ExampleDriveRecognizer.recognize_share_link,
    adapter_id="example-drive", adapter_kind="drive_adapter",
    selection_policy="exclusive", extract_spans=None, execution_supported=False,
)
```

`adapter_kind`是此识别能力所属的drive_adapter或downloader_adapter，不等于宣布已有完整DownloaderPlugin运行时。`plugin_id`绑定现有完整插件的安装/启停状态；没有完整插件时为None，公开状态为recognition_only。`execution_supported`当前仅允许False，`actions`始终为空，不能通过声明开启离线下载。

catalog在[`drives/link_recognizers/catalog.py`](../../backend/hms/drives/link_recognizers/catalog.py)显式注册，`recognition_providers()`返回tuple。新增适配器只实现并注册能力，无需修改core、Auth或本地分享记录服务。它是应用内已审核代码，不是外部包安装器、通用manifest或沙箱。

## 规则所有权与多匹配

11种网盘的域名、path、别名、ID、访问码及规范化分别在各自owner模块。共享[`tools.py`](../../backend/hms/drives/link_recognizers/tools.py)只提供无平台分支的机械处理；具体规则来自provider声明。

生产当前由P115Plugin显式提供分享、magnet、ED2K三项识别；依据旧115离线URL消费者的协议支持，**本版没有迁移离线启动执行**。协议语法工具在[`protocol_tools.py`](../../backend/hms/drives/link_recognizers/protocol_tools.py)，必须由声明支持的适配器主动调用；不是核心独立协议识别器，也不表示所有网盘/下载器支持ED2K。其它10盘目前只有轻量识别，未加入完整插件安装catalog，不显示为已经实现登录/目录/写能力。

HTTP分享注册采用exclusive，同一URL多个provider匹配时明确拒绝。可由多个适配器处理的同一内容采用handlers：内容key、platform、kind及规范内容必须一致才合并；跨所有重复token汇总并按注册key排序，不按首条或账号状态静默选一个。

公开结果保留matched/platform/normalized_url/share_code/receive_code/resource_kind/actions/remote_status，新增content_key、recognizer_key、plugin_id、adapter_status和handlers。handler包含recognizer_key、adapter_id、adapter_kind、plugin_id、label、adapter_status、execution_supported，不包含account_id。多个候选时顶层recognizer_key/plugin_id为空、adapter_status=multiple；后续真正执行流程必须另行明确适配器、账号和权限，本接口不会执行。

特殊结构可提供`extract_spans(text: str) -> tuple[tuple[int,int], ...]`。它只扩展同一通用URI起点，不能跨独立URI起点或从未知外层URI内抽取子链接；ED2K文件名空格由P115显式声明的span工具处理。核心不增加协议名称表。opaque外层URI整体消费，防止data/javascript/urn等包裹地址绕过；这里列举的是测试案例，不是核心专用分支。

## 状态与本地记录兼容

公开请求仍POST `/api/v1/share-links/detect`，输入长度1–8192。识别本身不依赖登录账号、account_id或凭据；HMS端点仍要求HMS登录。API仅查询PluginRecord生命周期，不构造PluginRegistry或初始化账号SDK。

停用或移除完整插件后仍可纯格式识别，保持旧行为，同时明确返回disabled或uninstalled；enabled仅指插件启用，不证明账号已登录或已授权。轻量实现返回recognition_only。所有remote_status仍not_checked。

管理员仍可显式保存本地资料，兼容既有[分享库](share-records.md)，响应和界面展示识别状态及限制；不导入网盘、不扫描、不执行后续操作。原记录身份、地址、独立访问码和版本去重不变，不因插件状态删记录或换来源。已有记录摘要使用内部`recognize_stored_link(normalized_url, receive_code="", *, recognizers=None, statuses=None)`：规范URL单独限98304、码限64，以便处理百分号编码膨胀，公共输入上限仍8192。摘要仅解释当前能力，绝不重写原记录；无法重认时标为unrecognized并保留资料。

## 可执行示例与离线验证

完整[`link_recognizer.py`](examples/link_recognizer.py)含独立synthetic网盘格式及显式调用共享magnet工具的下载器，仅在隔离catalog注册。通过真实HMS认证API和隔离 PostgreSQL 测试库（`HMS_DB_URL`）执行识别→显式本地登记→编辑保留访问码，并验证同一magnet的115/合成下载器候选集合、无主选/无账号/无执行。

```sh
PYTHONPATH=backend backend/.venv/bin/python docs/developers/examples/link_recognizer.py
backend/.venv/bin/python -m pytest -q backend/tests/test_recognizer_providers.py backend/tests/test_link_recognition.py backend/tests/test_share_recognizer_integration.py backend/tests/test_developer_examples.py
```

合成下载器只演示识别，不表示已完成下载监控或启动下载。后续真实下载器的完成监控能力仍按授权范围逐片迁移，不因识别注册扩大执行权限。
