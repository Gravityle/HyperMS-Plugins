# qBittorrent 下载器插件 (SDK v1)

标准外部 `downloader_adapter` 插件包，打通 HyperMS 泛化下载链路：
- 支持接收 `magnet`（URI）与 `torrent`（`.torrent` 二进制 Blob 或下载链接）两种资源载荷；
- 支持为 `default` / `movie` / `tv` / `music` / `book` 配置不同的容器映射保存目录（`savepath`）；
- 支持 `task_queue` 统一任务队列（进度、速率、暂停、继续、删除及清空）；
- 支持可选配置 `local_mount_root`，直接在 HyperMS 媒体库中只读浏览已下载的容器映射目录。
