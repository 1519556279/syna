# Windows 代码签名

## 现状（2026-12-11）

- SignPath Foundation 申请被拒。理由不是代码质量，而是项目缺少公开可见度信号：GitHub stars/forks/contributors、外部文章、独立引用或讨论、持续活跃记录。
- 当前 Release 的 `Syna-Setup-0.2.1.exe` 与 zip 内 `通感.exe` **没有 Authenticode 签名**，Windows SmartScreen 可能提示“未知发布者”。
- 仓库里的 `.github/workflows/signpath.yml` 保留但不会生效（缺 Foundation 的 org/project/policy 参数）；不要把它当成已签名。

## 可选路线

| 路线 | 适用 | 成本 | 备注 |
|---|---|---|---|
| Certum Open Source Code Signing | 个人 + 开源项目 | 约 €25–30/年（以购买页为准） | 最贴合当前项目；需公开仓库、开源许可证、身份验证 |
| SignPath 付费订阅 | 团队 / 需要 CI 托管签名 | 明显高于 Certum | CI 集成最省事，个人项目不划算 |
| Microsoft Store | 想绕过 SmartScreen 的普通用户 | 个人开发者账号 | 商店会重新签名；需要 MSIX 打包与审核 |
| 不签名 | 内测 / 自用 | 0 | 必须提供 SHA256，用户需手动放行 |

## 推荐：Certum Open Source Code Signing

1. 在 Certum 商店选 **Open Source Code Signing**（不是普通 OV/EV），证书主体写个人姓名。
2. 准备：护照/身份证、公开 GitHub 仓库地址、开源许可证、项目说明。审核会看仓库是否真实、是否持续维护。
3. 签发后使用 **SimplySign** 云证书（不需要插卡），在本机登录一次。
4. 签名顺序：
   - 先签 `dist/MemoryBase/通感.exe`（zip 里的主程序）。
   - 再打包 zip。
   - 最后签 `dist/Syna-Setup-X.Y.Z.exe`（安装器）。
5. 校验：

```powershell
signtool verify /pa /v "dist\MemoryBase\通感.exe"
signtool verify /pa /v "dist\Syna-Setup-0.2.1.exe"
```

6. 时间戳必须带，否则证书过期后旧安装包会失效：

```powershell
signtool sign /fd sha256 /tr http://timestamp.digicert.com /td sha256 /a "dist\MemoryBase\通感.exe"
```

7. CI 接入时把证书与 SimplySign 凭据放 GitHub Secrets，签名步骤放在 `release.py` 打包前/后；不要把证书或密码提交进仓库。

## 重新申请 SignPath Foundation

不是现在。先把可见度做出来，再申请：

- 公开仓库有 README、截图、Release、LICENSE、Topics。
- 至少几十个 stars / forks，有外部 issue、PR 或使用者反馈。
- 有一篇外部文章或视频（知乎/掘金/Reddit/HN 均可），能被独立检索到。
- 连续几个月有提交与 Release，不是一次性上传。

达到后再走 Foundation 申请页；即使满足也不保证通过。

## 未签名版本的发布要求

- Release 附 `SHA256SUMS.txt`，至少覆盖 Setup.exe 与 zip。
- README 明确写“暂未签名，SmartScreen 可能提示”，并给校验命令。
- 不把“已签名/可信发布者”写进任何文案。
