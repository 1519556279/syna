# Privacy Policy / 隐私政策

通感 Syna is a local-first desktop application. It does not operate a server and does not collect, transmit, sell, or share personal data.

通感 Syna 是本地优先的桌面应用，不运营服务器，不收集、不上传、不出售、不共享个人数据。

## What stays on your device / 留在本机的内容

- Experience cards, notes, imports, exports, indexes, backups, logs, and settings are stored in the application data directory you choose.
- The local HTTP service binds to `127.0.0.1` only. Requests from other origins are rejected; write operations require a per-launch token.
- No analytics, crash reporting, advertising SDK, or user account is used.

- 经验卡、笔记、导入、导出、索引、备份、日志与设置均保存在你选择的本地数据目录。
- 本地 HTTP 服务只监听 `127.0.0.1`；跨源请求被拒绝，写操作需要每次启动生成的令牌。
- 不使用统计、崩溃上报、广告 SDK 或用户账号。

## Network access / 网络访问

The app may access the network only for:

1. Checking `update.json` and downloading a new release from GitHub when you ask it to update.
2. Downloading the local embedding model on first build or when the model is missing.

These requests go to GitHub / Hugging Face and are subject to their policies. No experience content is included.

应用仅在以下情况访问网络：

1. 你主动检查更新时，读取 `update.json` 并从 GitHub 下载新版本。
2. 首次构建或模型缺失时，下载本地嵌入模型。

请求发往 GitHub / Hugging Face，受其隐私政策约束；不会包含任何经验内容。

## Data deletion / 删除数据

Uninstalling removes the program. Your data directory (`notes/`, `imports/`, `index/`, `backups/`) is intentionally preserved; delete that directory manually to remove all data.

卸载会移除程序；数据目录（`notes/`、`imports/`、`index/`、`backups/`）会被保留，如需彻底删除请手动删除该目录。

## Contact / 联系

Open an issue at <https://github.com/1519556279/syna/issues>.

请在 <https://github.com/1519556279/syna/issues> 提交 issue。
