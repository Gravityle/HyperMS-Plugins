# 自有文件原地址与必要请求头

此能力用于管理员在网盘浏览中显式选择已登录账号及文件后，获取客户端可使用的原始地址和必要头。它与[媒体关联分享目录](share-readonly.md)独立，仅有效Admin会话可调用本接口。登录仍在插件设置页。

## 实际接口与消费者

`GET /api/v1/drive/{drive_type}/file-resource?account_id=...&parent_id=...&file_id=...`：三个参数必填，拒绝重复、未知、空白和越界值。初始生产catalog只有115；不接受客户端URL、pickcode、分享地址或访问码，不回退默认账号。成功响应的data：

```json
{
  "drive_type": "115", "account_id": "explicit-account", "transport": "direct", "resolved_at": 1800000000,
  "file_id": "21", "parent_id": "0", "name": "Synthetic file.mkv", "size_bytes": 1024,
  "url": "https://download.example.com/original?f=1&t=2000000000",
  "headers": {"User-Agent": "Example direct client"}, "expires_at": 2000000000
}
```

这是合成示例，地址不能取文件。`expires_at=null`表示期限未知；已知到期在返回前重新检查，过期失败。成功解析不保证客户端在其它出口IP或稍后仍可访问。直链本身是短时访问能力，不应记录或持久存储。

Web沿用[网盘浏览弹窗](../../frontend/src/components/DriveBrowseDialog.vue)旧式文件行及表单样式。管理员选择非目录文件后才出现“获取文件访问资料”；点击才请求，结果可查看或显式复制完整JSON。不会自动打开URL、媒体标签预加载、HEAD、Range预读或下载。切换文件、目录、账号、关闭、失效和卸载会清除资料及取消旧请求，迟到结果不显示。SPlayer唤起协议与播放会话仍未实现。

## 真实扩展合同

[`file_contracts.py`](../../backend/hms/drives/file_contracts.py)定义严格、冻结、禁止额外字段的`FileResource`及`ReadFileResource.resolve(self, *, parent_id: str, file_id: str)`异步协议。FileResource含上述file_id/parent_id/name/size_bytes/url/headers/expires_at，不含core追加的账号、transport和resolved_at。

[`FileResourceProvider`](../../backend/hms/drives/file_contracts.py)包含key、drive_type、plugin_id、factory(cookie)。[`file_resource_catalog.py`](../../backend/hms/drives/file_resource_catalog.py)显式注册审核过的工厂，生产115由`P115Plugin.file_resource_adapter(cookie)`创建。reader支持异步上下文；注入HTTP客户端仍由调用方拥有，自己创建的客户端必须关闭。不通过读取构造PluginRegistry或初始化持久化状态，不是外部插件动态安装合同。

当前必要头合同仅允许`User-Agent`这一精确名称或空字典，拒绝Cookie、Authorization及其它字段。core再次重建DTO，检查选定file/parent身份、HTTPS、无用户信息/片段/控制字符和公网IP字面量规则。core不对返回URL做DNS或请求；平台特有查询语义由适配器校验。未来需要其它访问头时必须明确扩展合同与测试，不能直接复制登录Cookie或客户端全部headers。PLAN-08完整凭据桥接不属于本能力。

## 115协议差异

[`p115_file.py`](../../backend/hms/drives/p115_file.py)先用同一账号读取**完整当前目录层**，全部分页、路径、数量和重复身份校验完成后，定位唯一非目录文件及该行原pc；不递归或在找到首项后提前结束。原pc不进入公开目录DTO。

仅请求固定`POST https://proapi.115.com/app/chrome/downurl?t=秒时间戳`，表单data为当前pickcode的RSA封装；不轮换app、账号、AES变体或SDK端点。解密结果必须是仅含选定file_id的映射，pick_code、file_name及file_size必须与本次目录一致。URL按原字符串返回，不重签、不改host、不代理文件。

| URL查询 | 当前行为 |
|---|---|
| 单个`f=` | 返回空headers |
| 单个`f=1` | 仅返回解析请求实际使用的User-Agent |
| `f=3` | 需要额外下载Cookie，当前拒绝 |
| 缺失、重复、字面`f=0`及其它值 | 缺明确支持合同，拒绝 |

解析保留空查询值。可选单个t须为有界未来秒时间戳；未知期限为null。登录Cookie仅向固定平台端点发送，响应Set-Cookie不导出。拒绝非JSON、非预期密文、错误MIME、压缩/重定向、异常身份和大小；错误使用固定文本。

[`p115_rsa.py`](../../backend/hms/drives/p115_rsa.py)按许可清楚的[115driver v1.2.0固定提交](https://github.com/SheltonZhu/115driver/tree/0a9f052ab84ebe6d9f1303147a73a6e19974926f/pkg/crypto/m115)移植RSA/异或/反转/分块，仅标准库，无新增依赖；完整MIT版权许可见[第三方声明](../../THIRD_PARTY_NOTICES.md)，也随镜像携带。协议端点及f语义另核[固定p115client主源码](https://github.com/ChenyangGao/p115client/blob/856e4f8f09ce034534bd458f06d3dee4474a1698/p115client/client.py)。未复制许可标注冲突的p115cipher模块。

## 授权、预算与验证

core在解密、工厂、进入reader、resolve、退出及最终投影前后，从新事务重查当前会话、Admin、插件状态/配置、所选账号启停/删除/凭据generation；变更即拒绝旧结果，不持锁跨网络await，不写读取记录。默认账号变化不改变已显式选定账号。

解析预算30秒、进程内全局4/每用户1、无等待队列；115每层最多100页/20000项、单HTTP响应4MiB，密文和明文另有严格上限。取消/断连会等待reader清理，槽位在清理完成后释放；清理可以延长总耗时，不承诺任意第三方reader的死锁可被强制终止。生产P115只做本地HTTP连接关闭，没有额外远端清理调用。

[第九个可执行示例](examples/file_resource.py)在内存库使用独立泛型drive_type、真实认证API和合成reader，展示未认证401、显式上下文、原URL＋头、no-store与关闭；不是生产115协议或外部安装演示。

```sh
PYTHONPATH=backend backend/.venv/bin/python docs/developers/examples/file_resource.py
backend/.venv/bin/python -m pytest -q backend/tests/test_developer_examples.py backend/tests/test_file_resource_api.py backend/tests/test_p115_file_protocol.py
node --test frontend/tests/drive-file-resource.test.mjs
```

RSA测试使用独立合成测试密钥签发的响应及固定异或算术向量，并非已知真实服务器固定向量。实际115扫码、不同app Cookie、RSA服务兼容及跨出口IP/UA读取仍待真实联调；本片没有调用真实平台或请求文件内容。验收证据见[本片记录](../refactor/P115_FILE_RESOURCE.md)。
