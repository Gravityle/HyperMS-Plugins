# 离线检查和打包插件

本工具配合当前 HMS 宿主使用，入口为 `python -m hms.plugin_tools`。它复用宿主真实导入解析器，仅处理 `format_version=1` 的单模块海报、资源搜索和元数据包。预检和打包不执行 `plugin.py`、`verify.py` 或插件工厂，不建立数据库或网络连接；不是独立 SDK 或插件沙箱。

本版依赖 POSIX 文件语义，支持范围按 macOS 与 NAS Linux 验证；Windows 主机尚未验证。使用项目的锁定依赖环境，不把 Python 版本相符等同于跨平台兼容。

## 命令

当前根开发目录还包含独立的 auth/browser 候选。虽然根 `backend/hms/plugin_tools.py` 与本版工具逐字节一致，下面仍明确选择**已验收候选源码**，依赖环境复用根工程已有的 Python 3.12.13 venv；候选目录自身没有 `.venv`。从本工作区根目录运行：

```sh
cd /workspace/HyperMS
hms_tools_candidate=artifacts/acceptance/plugin-package-tools-20261024/candidate

PYTHONPATH="$hms_tools_candidate/backend" backend/.venv/bin/python -B -m hms.plugin_tools pack \
  --manifest "$hms_tools_candidate/docs/developers/examples/offline_home_demo/manifest.json" \
  --source "$hms_tools_candidate/docs/developers/examples/offline_home_demo/plugin.py" \
  --output /local-fixture/work

PYTHONPATH="$hms_tools_candidate/backend" backend/.venv/bin/python -B -m hms.plugin_tools check \
  /local-fixture/work
```

输出路径必须尚不存在。如果该示例路径已存在，请换一个新的路径；工具会拒绝覆盖。候选内的 manifest 与 plugin.py 均已实际打包和校验。

也可对开发者已有的 ZIP 直接执行 `check`。工具无需启动 Web 服务、提供 HMS 账号或读取 NAS 数据。在 NAS 镜像内 Python 位于 `/app/backend/.venv/bin/python`；命令面向开发者及离线验证脚本，HMS 网页、SPlayer、浏览器扩展和 Emby 插件均不直接调用它。

`pack` 只包含所选 `manifest.json` 与 `plugin.py`，不搜索目录、不自动收集依赖或其他文件。相同两个输入的原始字节产生相同 ZIP；固定文件顺序、时间、权限与不压缩格式，结果不受源文件时间戳影响。修改 JSON 空白也会改变包摘要。`check` 沿用宿主允许的附带文件和单层包装目录合同。

## 输出与退出码

成功时标准输出为一行 JSON，`report_version=1`，`status` 为 `valid` 或 `packed`。报告包括 `plugin_id`、`version`、`kind`、`archive_sha256`、`archive_bytes`、`source_sha256`、`source_bytes`，以及：

```json
{
  "checks": ["archive", "manifest", "static_declaration", "syntax"],
  "not_checked": ["runtime", "configuration", "instance_conflicts", "remote"]
}
```

失败时标准错误为一行 JSON，含 `report_version`、`status=error`、固定 `code` 和中文 `message`，不回显源码、配置值或底层异常。退出码：`0` 完成静态检查/打包，`1` 校验或文件操作失败，`2` 命令参数错误；`--help` 显示普通帮助文本。

错误码为 `arguments`、`input_io`、`input_size`、`invalid_package`、`output_exists`、`output_io`、`output_incomplete`。`invalid_package` 不暴露上传内容，也不提供未经验证的自动修复。

## 文件和验证范围

ZIP 最多 1 MiB，manifest 最多 64 KiB，源码最多 256 KiB。输入只读取普通文件，末段符号链接、目录和 FIFO 拒绝；读取始终有限量。输出以排他方式创建，权限最多 0600；已存在文件或符号链接保持原样。创建后写入或同步失败会返回 `output_incomplete`，该路径可能留有部分输出，应先检查后自行处理；工具不自动覆盖、重试或删除。

静态检查通过仅证明当前封装、声明一致性和语法满足本版解析合同。不证明方法实现齐全、描述符可运行、配置正确、实例内 ID/来源/权限不冲突，或远端可访问。声明存在但运行缺方法的包可能通过静态检查，安装时仍会被宿主拒绝。完整验证继续使用合成契约测试，以及隔离实例中显式安装和运行。

本版工具主动拒绝 format2/format3；通用认证、交互浏览器候选不因开发树支持其他格式而自动成为本工具的能力。生成的可信包仍由管理员在原“设置中心 → 插件管理”导入、安装及启用，参见[导入合同](plugin-packages.md)。安装和运行会执行受信任 Python，离线预检不代替代码审查。

## 本版交付

2026-10-24 最终后端 7181 项及 NAS Python 3.13.16 隔离检查通过，已同步测试实例；界面、插件类型语义与既有数据保持。完整范围见[迁移验收](../refactor/PLUGIN_PACKAGE_TOOLS.md)。本机与 NAS 对同一示例生成相同字节，示例 ZIP 见离线演示包（本地档案 `offline-home-demo-1.0.0.zip`）。

已有同 ID/版本的实例仍受原导入冲突规则约束；打包工具不会覆盖实例内已导入插件。生成 ZIP 之后由管理员沿原插件管理入口决定是否导入和安装。
