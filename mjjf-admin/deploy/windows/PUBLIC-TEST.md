# Windows 公网 IP 测试部署

这是独立于现场版和 Linux 云端版的单机测试部署，使用 SQLite，不会连接或替换现有 MySQL，也不会导入本机成绩。安装默认拒绝占用中的端口和已有安装，不能覆盖现有网站。使用公网 IPv4，不需要域名，但仍使用浏览器可验证的 HTTPS。

1. 将 `MJJF-Windows-Public-Test.zip` 和同名 `.sha256` 复制到 Windows 服务器。用 `Get-FileHash -Algorithm SHA256 .\MJJF-Windows-Public-Test.zip` 核对 SHA-256，解压 ZIP。在管理员 PowerShell 中进入解压目录。
2. 确认服务器公网 IPv4 正确，云安全组允许公网 TCP `80`（Let’s Encrypt HTTP 验证和续期，不提供应用页面）和 `32443`（HTTPS 网站）。不需要开放 `443`、`8443`、`8010` 或 `8011`。若 `80` 或 `32443` 已供其他站点使用，请先确认接入方式，勿关闭现有站点。入口可用 `-HttpsPort` 改为其他空闲端口，安全组同步调整。
3. 运行下方命令，把 `PUBLIC_IP` 换成真实 IPv4。默认账号 `organizer` 可通过 `-Administrator` 修改。按提示输入两次管理员密码，不要在命令行或聊天中写密码。

```powershell
powershell.exe -NoProfile -ExecutionPolicy RemoteSigned -File .\deploy_public_test.ps1 -PublicIp PUBLIC_IP -HttpsPort 32443
```

安装目录：`%ProgramData%\MJJF-Public-Test`。后台、OCR 和 HTTPS 代理由三项同名前缀的计划任务启动，以 LocalService 运行，不依赖登录会话。后台和 OCR 只监听环回，证书保存在独立目录。SQLite 是 `data\events.sqlite3`；备份时应使用 SQLite 的在线备份方式，或在测试暂停后停止入口和后台、确认数据库不再写入再备份。也要安全备份 `settings.json`，其中有密钥，不要发给他人。

安装输出网址不等于证书签发成功。用独立网络访问 `https://PUBLIC_IP:32443/manage/` 并确认没有证书警告。先用测试赛事检查手机移动数据扫码、川麻单打识别、提交和后台审核。若证书未签发，查看 `logs\Front.err.log` 并核对云安全组、公网地址路由和服务器出网；不要绕过证书警告。其他服务失败时，先检查同目录的日志和计划任务状态，不要删除数据目录后重装。
