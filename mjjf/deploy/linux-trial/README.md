# Linux 部署指南：让测试者用手机访问计分台

**没有 Docker、还没买服务器？** 选纯净 Debian 12 x86_64，不需要宝塔，直接看[免 Docker 部署](NATIVE.md)。下文是 Docker 方案，两种选一种即可。

部署的是独立计分台（扫描、复核、替换成绩、实时总榜），不是赛事管理后台。使用一台可联网的 Linux x86_64 服务器即可，无需 GPU、MySQL 或付费 OCR API。照片会上传到自己的服务器识别；试用站使用独立的 SQLite 数据卷，不带本机成绩和证书。每个持链接者均可扫描、录入、查看和替换成绩，没有只读权限，请勿用于正式比赛或把邀请链接发到公开群。

## 1. 准备服务器和域名

1. 准备一个公网子域名，把 A 记录指向服务器公网 IPv4；如果有 AAAA 记录，也必须指向能连通的本机 IPv6。初次测试使用直接 DNS 解析。云安全组和主机防火墙放行入站 TCP 80、443；无需对外开放 8000、8011 或数据库端口。系统要能下载 Docker 镜像、Debian 软件包和 Python 依赖。
2. 准备 Python 3、Docker Engine 和较新的 Docker Compose v2（支持 `docker compose up --wait`，建议 v2.20+）。Ubuntu 的安装步骤见 [Docker 官方说明](https://docs.docker.com/engine/install/ubuntu/)。运行下面命令的用户需要有权使用 Docker。**如果 80/443 已被宝塔、Nginx 或其他站点占用，不要停止它们或直接启动此配置**；需要改用现有反代并保留邀请校验。
在 Linux 服务器上检查环境：

```sh
uname -m
python3 --version
docker compose version
docker info >/dev/null && echo "Docker 可用"
ss -ltn '( sport = :80 or sport = :443 )'
```

预期架构是 `x86_64`，终端显示“Docker 可用”，最后一条命令只有表头、没有监听记录。

## 2. 从 Windows 上传部署包

在**自己电脑的 PowerShell** 中执行。将下面两行的“用户名”和“服务器公网IP”换成实际值：

```powershell
scp "E:\project\app\mjjf\mjjf-linux-trial.tar.gz" 用户名@服务器公网IP:~/
ssh 用户名@服务器公网IP
```

也可以用 SFTP 将同一个压缩包传到服务器用户的主目录（`~`）。只传这个包，不用上传整个项目、Windows 虚拟环境、成绩库或证书。

## 3. 在 Linux 解压并启动

登录服务器后执行，把示例域名 `score.example.com` 换成第 1 步解析好的实际域名。启动命令只填域名，不加 `https://` 或路径：

```sh
mkdir -p ~/mjjf-trial
tar -xzf ~/mjjf-linux-trial.tar.gz -C ~/mjjf-trial
cd ~/mjjf-trial
python3 deploy/linux-trial/start.py score.example.com
```

**启动成功的标志**是终端最后打印“仅发给测试者：”及一个形如 `https://你的域名/invite/随机密钥` 的链接。复制终端里的完整链接，不要复制本文的示例。第一次构建需下载依赖；容器启动后，首次签发 HTTPS 证书可能还需稍等。脚本自动在 `deploy/linux-trial/.env` 保存邀请配置，不要公开此文件。

## 4. 用两部手机验收

1. 手机 A 关闭 Wi-Fi，用移动网络在 Safari 或 Chrome 打开**完整邀请链接**，确认没有证书警告。测试者不需要注册账号、输入密码或安装证书；浏览器中的邀请凭证保留 7 天，到期可再次点原链接。
2. 允许使用摄像头，对准一张测试计分表；复核后确认录入。手机 B 打开同一邀请链接，进入「积分排名」，确认新成绩自动出现。
3. 再次录入同局同桌，确认弹出新旧成绩对比。选择「取消录入」，核对原成绩未变。
4. 在未使用过邀请链接的无痕窗口中单独打开域名首页，应提示“请使用组织者发来的完整测试邀请链接”。这是预期的访问限制，不是部署失败。

## 停止、更新与排查

在服务器上进入 `~/mjjf-trial/deploy/linux-trial`：

- `docker compose ps` 查看服务状态，预期 `gateway` 正在运行、`app` 为 `healthy`。`docker compose logs --tail=80 gateway app` 查看证书签发或应用启动错误；分享日志时勿贴邀请密钥。
- `docker compose down` 关闭试用，保留成绩和证书。不要加 `-v`，它会删除数据卷。若只想换邀请链接，先关闭试用，将本目录的 `.env` 移到安全备份位置，再用相同域名运行 `python3 start.py 域名`。旧链接和已有浏览器的旧授权会失效，成绩不变。
- 更新：先备份成绩，把新版包解压到原项目目录，再执行原来的启动命令。包不含 `.env`，重复启动不会换链接。
- 备份：运行 `docker compose exec -T app python -c "import sqlite3; src=sqlite3.connect('/scores/scores.sqlite3'); dst=sqlite3.connect('/tmp/scores-backup.sqlite3'); src.backup(dst); dst.close(); src.close()"`，再用 `docker compose cp app:/tmp/scores-backup.sqlite3 ./scores-backup.sqlite3` 把一致的数据库副本取回，妥善保管。
- 手机打不开：先检查 DNS、公网 IP、80/443 端口占用及安全组；勿向测试者分发旧的 192.168 局域网地址。公信证书的签发与续期条件见 [Caddy 官方说明](https://caddyserver.com/docs/automatic-https)。
