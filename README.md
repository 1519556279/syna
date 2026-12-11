# 通感 Syna · 本地经验库

[English](README.en.md) · [签名说明](docs/SIGNING.md)

[![CI](https://github.com/1519556279/syna/actions/workflows/release.yml/badge.svg)](https://github.com/1519556279/syna/actions/workflows/release.yml)

> 把踩过的坑变成下次能直接搜到的经验。数据全在本机，Markdown 是真源，不联网也能用。

通感是一个 Windows 桌面经验库：平时把可复用的结论、排障过程、验证过的做法写成卡片；下次遇到类似问题，用大白话说一句，就能找回以前的做法。

- **本地优先**：经验正文是普通 Markdown，索引是本机 SQLite + 向量；不上传、不登录、无遥测。
- **中文检索**：关键词覆盖 + 本地语义模型（BAAI/bge-small-zh-v1.5）+ 词面分混合排序。
- **可信度闸门**：11 道体检项守住卡片质量、索引一致性和备份可恢复性。
- **Agent 接入**：内置 MCP 服务与 Skill 安装器，DSH / Claude Code / Cursor / 任意 MCP 客户端都能查经验、沉淀候选。
- **可搬走**：整个目录复制到另一台电脑即可继续用；备份是普通 zip。

![经验库总览](docs/assets/overview-1440.png)

<p align="center">
  <img src="docs/assets/overview-390.png" width="320" alt="手机尺寸总览">
</p>

作者主页：<https://github.com/1519556279>

---

## 快速开始（普通用户）

1. 到 [Releases](https://github.com/1519556279/syna/releases/latest) 下载 `Syna-Setup-0.2.1.exe` 和 `SHA256SUMS.txt`，先校验：

```powershell
Get-FileHash .\Syna-Setup-0.2.1.exe -Algorithm SHA256
# 与 SHA256SUMS.txt 里的值一致再安装
```

2. 双击安装，向导里可以改安装目录（默认 `%LOCALAPPDATA%\Programs\通感`，不需要管理员权限）。
3. 勾选「创建桌面快捷方式」；需要开机常驻可再勾「开机自动在托盘常驻」。
4. 安装完成后从桌面 / 开始菜单打开「通感」，首次启动在「设置 → Agent 接入」里按需点一次「安装 / 修复 Skill」。

> 安装包已自带 Python 运行时和向量模型，不需要另外装环境。
> Windows 10/11 需要 WebView2 运行时；Win11 自带，Win10 若缺失会提示下载。
> 当前安装包**尚未做 Authenticode 签名**，SmartScreen 可能提示“未知发布者”；校验方式与后续签名计划见 [docs/SIGNING.md](docs/SIGNING.md)。

卸载：Windows「设置 → 应用」里卸载「通感」，或开始菜单里的「卸载 通感」。默认保留 `notes/`、`imports/`、`index/` 数据；要连数据一起删，手动删除安装目录即可。

> 免安装版仍在 Release 里提供：`MemoryBase-0.2.1-win64.zip`，解压后双击 `通感.exe`。

## 从源码运行（开发）

要求：Windows 10/11 x64、Python 3.12、WebView2。

```powershell
git clone https://github.com/1519556279/syna.git
cd <repo>
python -m pip install -r requirements.txt

# 首次拉取本地向量模型（约 100 MB，之后离线可用）
python app/knowledge.py download-model

# 启动桌面端（托盘 + 窗口）
python desktop/tray.py --open
```

只想用命令行：

```powershell
python app/knowledge.py search "虚拟机里文件传不进去" --limit 3
python app/knowledge.py stats
python app/knowledge.py doctor --deep
```

## 日常使用

| 场景 | 做法 |
|---|---|
| 搜经验 | 顶部搜索框输入大白话或报错，回车；`Ctrl+K` 随时聚焦 |
| 看原文 | 点结果卡，右侧打开完整 Markdown；`Esc` 关闭 |
| 沉淀新经验 | 「沉淀」页填写标题、结论、步骤、验证与限制，先进入候选池 |
| 审核候选 | 候选卡确认后再入库；删除只删候选文件，不影响已入库经验 |
| 体检 | 「体检」页看 11 道闸门；也可跑 `python tests/audit_loop.py --seeds 200 --doctor` |
| 备份 / 迁移 | 「设置 → 导出经验」生成 zip；换电脑解压后「导入经验」 |

### 一条经验的写法

```markdown
---
id: reverse-vbox-offline-iso
title: VirtualBox 离线安装增强功能
category: 排障
tags: [virtualbox, iso, offline]
evidence: verified
---

## 结论
...

## 步骤
1. ...

## 验证
...

## 限制
...
```

`notes/` 里的 Markdown 是唯一真源；`index/` 可以随时重建：

```powershell
python app/knowledge.py reindex
```

## 接入 AI Agent

- **MCP（推荐）**：设置页「Agent 接入」可一键写入 DSH / Claude Code / Cursor 配置；也可双击 `接入MCP.cmd` 先预览，再执行 `接入MCP.cmd install`。
- **Skill**：设置页「Agent Skill」检测本机已安装的客户端，只往真实存在的目录写入；支持 DSH、Claude Code、Codex、Cursor、通用 `~/.agents`。
- MCP 提供四个工具：检索、读卡、沉淀候选、体检；默认只读，写入前预览并自动备份。

## 目录结构

```text
app/           检索、索引、闸门、CLI、MCP 服务
desktop/       Windows 托盘、窗口、HTTP 服务、安装与打包
desktop/web/   前端（原生 HTML/CSS/JS，无构建步骤）
tests/         单元测试、审计循环、并发与对抗用例
experiments/   检索基准与实验记录
docs/          设计与验收文档
notes/         你的经验卡（git 忽略，不随仓库分发）
imports/       候选池 / 导入（git 忽略）
index/         SQLite 与向量索引（git 忽略，可重建）
```

## 数据与隐私

- 仓库**不包含**任何个人经验、索引、备份、日志或本机路径。
- 软件运行时不联网；只有你主动点「检查更新」或 GitHub 链接才会发起网络请求。
- 经验正文、候选池、索引、备份都在本地目录，卸载默认保留。
- 真实密钥、Cookie、个人敏感信息不要写进经验卡。

## 支持作者

如果它帮你省下了时间，可以请作者喝杯咖啡。完全自愿，不影响任何功能。

<p align="center">
  <img src="desktop/web/assets/kaka-pay.png" alt="微信 / 支付宝 收款码" width="260">
</p>

## 开发与验证

```powershell
$env:PYTHONIOENCODING = "utf-8"
python -m unittest discover -s tests -v
python tests/audit_loop.py --seeds 200 --doctor
python experiments/retrieval-bench/verify_real.py
```

改检索相关代码后，后两条必须同时通过；参数调整要有扫描依据，不凭直觉改。

## 发版（维护者）

```powershell
# 1) 改 desktop/version.json 的 app_version
# 2) 构建 zip + Setup.exe + 写 update.json + 上传 Release
python desktop/release.py --repo 1519556279/syna --upload --notes "这一版改了什么"
# 3) 提交更新清单，客户端下次检查更新即可看到
git add update.json desktop/version.json && git commit -m "release vX.Y.Z" && git push
```

`release.py` 会调用 `build_installer.py` 用 Inno Setup 生成 `Syna-Setup-X.Y.Z.exe`（找不到 ISCC 时加 `--no-installer` 只发 zip）。安装器给新用户，zip 给自动更新和便携使用。

客户端只读仓库根目录的 `update.json`：版本更高时提示更新，下载 zip 后校验 sha256，再交给内置 applier 停服、备份、替换、健康检查与回滚。

## 代码签名

当前 Release **未做 Authenticode 签名**，SmartScreen 可能提示“未知发布者”。SignPath Foundation 的免费申请未通过（项目公开可见度不足），后续计划与 Certum 开源证书的接入步骤见 [docs/SIGNING.md](docs/SIGNING.md)。

## 隐私

通感是本地优先软件：默认不收集、不上传任何使用数据，不含遥测；只有你主动点击「检查更新」或外部链接时才会联网。经验正文、索引、备份与设置都保存在本机数据目录。完整说明见 [PRIVACY.md](PRIVACY.md)。

## License

MIT © 2026 YG
