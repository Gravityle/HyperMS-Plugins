# 合成认证资源源示例

本示例展示 [认证合同 v1](../../plugin-auth.md) 的 `format_version=2` 导入包。仅用于本地合同验收：不联网、不读取真实账号、不提供真实资源，不代表任何目标站已接通。

在仓库根目录，使用已安装后端依赖的 Python 环境执行：

```sh
python docs/developers/examples/plugin_auth_demo/build_package.py /local-fixture/work
```

通过现有插件导入入口选择该 ZIP，启用插件，在插件配置内输入合成账号 `demo`、密码 `synthetic-password`，明确勾选保存加密会话后登录。正常搜索返回空列表，用于证明已认证 provider 分派，不生成虚构资源。退出按钮只清除本地认证。

`mode` 配置用于合成验收；修改后保存配置会使认证失效，需重新登录：

| mode | 行为 |
|---|---|
| 空字符串 | 正常登录，空搜索结果 |
| `reject` | 抛出包含合成秘密的上游错误，宿主应只公开安全消息 |
| `reflect` | 把提交密码作为凭据返回，宿主应拒绝保存 |
| `invalid` | 返回合同外字段，宿主应拒绝 |
| `expired` | 登录成功后搜索抛出 `PluginAuthenticationExpired`，只使插件会话过期 |

包代码是同进程可信 Python，不是沙箱。只在已准备好 current20 数据库与独立凭据密钥的本地验收环境导入；不要为演示修改当前 NAS。该账号与密码仅为源码内的合成常量。
