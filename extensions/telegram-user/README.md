# Telegram 个人号插件 1.0.0

独立资源搜索插件。HMS 默认镜像、内置目录和默认插件暂存区不包含此插件；按需导入 ZIP。支持个人号二维码授权、两步验证密码、取消登录、撤销授权，以及已加入广播频道帖子中的资源搜索。Telegram Bot 的通知和对话与本插件相互独立。

## 安装

需要支持 `auth_contract_version=2` 的 HMS。Python 运行环境需另外安装本插件依赖，HMS 默认依赖不包含 Telegram SDK：

```sh
# 在运行 HMS 的 Python 环境中安装（本地源码部署示例）
cd backend
uv pip install --python .venv/bin/python 'Telethon==1.46.0' 'python-socks[asyncio]==2.8.2'
```

Docker 部署建议制作派生镜像，避免重建容器时丢失依赖。将 `your-hms-image` 换成当前 HMS 镜像名称：

```dockerfile
FROM your-hms-image
USER root
RUN uv pip install --python /app/backend/.venv/bin/python \
    'Telethon==1.46.0' 'python-socks[asyncio]==2.8.2'
USER hyperms
```

在「设置 → 插件」导入 `telegram-user.zip`，确认信任插件代码后安装、启用。本源码发布到插件仓库后，也可通过插件源码索引按需安装。此包包含插件代码和说明，不自动下载依赖或修改主程序环境。

## 配置与授权

1. 在 <https://my.telegram.org/apps> 创建自己的应用，获取 API ID 和 API Hash，填入插件配置。API Hash 加密保存，不复用旧版内置应用凭据。
2. 按需设置 Telegram 代理，如 `socks5://127.0.0.1:1080`、`http://proxy.example:8080`。支持 HTTP、SOCKS4、SOCKS5 和 URL 编码后的用户名/密码。代理 URL 整体加密；容器中的 `127.0.0.1` 指容器本身。
3. 保存配置，勾选保存加密会话，点击「生成二维码」。手机 Telegram 打开「设置 → 设备 → 链接桌面设备」，扫码并确认。
4. 账号启用了两步验证时，在 HMS 输入两步密码。错误密码可重新输入；密码不持久化、不进入 URL，验证后立即清空输入框。
5. 授权成功后，在资源搜索中选择「Telegram 个人号」。HMS 使用加密保存的会话，重启后仍可搜索。

二维码到期可重新生成，整个登录尝试最多 120 秒。关闭对话框或点击「取消登录」会停止待完成的授权。重启 HMS 会丢弃未完成的扫码流程，需要重新扫码。

## 搜索范围

只搜索此账号已加入的广播频道帖子；排除私聊、群组、超级群和已退出频道，不加入新频道、不向任何人发送消息。支持关键词、网盘类型筛选、数量限制，识别正文、隐藏超链接及按钮中的链接。单次最多检查 1,200 条匹配消息，返回最多 300 条资源，受 Telegram 搜索结果及约 30 秒请求预算限制。

支持 115、夸克、阿里云盘、百度、天翼、UC、123、移动、迅雷、PikPak、光鸭、Magnet、ED2K。一个帖子中的多个链接分别输出，按链接去重，附带可识别的提取码、频道名称、帖子地址、发布时间和大小。未安装相应网盘处理插件时仍可复制链接；是否可识别、转存或播放由 HMS 已安装的处理插件决定。

## 撤销、失效与配置变更

「撤销授权」先清除 HMS 本地会话，并尝试向 Telegram 撤销该 HMS 设备会话。若 Telegram 未确认，页面会明确提示：到 Telegram「设置 → 设备」终止 HMS 会话。撤销不会退出手机或其他设备。

修改 API ID、API Hash、代理前，建议先撤销授权。修改配置、停用、卸载插件或改变 HMS 账号会使本地认证失效，但不等同于 Telegram 已撤销设备会话；可在 Telegram 中检查并终止旧会话。收到 Telegram 的会话失效响应后，HMS 会要求重新扫码；遇到限流则停止本次请求，稍后手动重试。

旧版 `tg_user_*` 配置与明文会话不自动迁移；重新配置和扫码即可。这属于接入兼容差异，不影响本插件的功能覆盖。

## 独立打包

从 HMS 源码工作区执行：

```sh
backend/.venv/bin/python scripts/build_staging_plugins.py \
    --source-dir extensions --plugins telegram-user \
    --output-dir dist/plugin-releases
```

得到独立 `telegram-user.zip`。默认 Docker 构建只处理 `plugins/`，不会把本插件装入镜像或暂存区。

## 验证范围

本地合成 Telegram 客户端测试覆盖扫码、两步密码重试、撤销失败提示、会话所有权、取消/配置变更/退出时禁止发布凭据、加密持久化、已加入频道过滤、多链接提取及真实 HMS 搜索入口。尚未使用真实 Telegram 个人账号联调。
