# 免 Docker、免宝塔：Debian 12 试用机

购买时选「系统镜像 → Debian 12 → x86_64（amd64）」。2 核 4 GB 可作为少量测试者的起点，无需 GPU；OCR 在服务器 CPU 上运行，几桌同时扫的耗时需用真机测，建议先月付试用。本方案使用系统 Python 3.11、SQLite、systemd 和 Caddy，不装面板、PHP、MySQL 或 Docker。

本指南只适用于**全新专用服务器**。如果已有宝塔、Nginx、Caddy 站点或其他业务，不要套用这里的网关配置或停止原站点。先准备一个指向公网 IP 的域名，安全组和防火墙允许 TCP 80、443，SSH 仅对管理员开放。不要开放 8000。

## 1. 上传并检查环境

在 Windows 的 PowerShell 运行（替换用户名和 IP）：

```powershell
scp "E:\project\app\mjjf\mjjf-linux-trial.tar.gz" 用户名@公网IP:~/
ssh 用户名@公网IP
```

在服务器上运行 `cat /etc/os-release`、`uname -m` 和 `ss -ltn '( sport = :80 or sport = :443 or sport = :8000 )'`。确认是 Debian 12、x86_64，且最后一条只有表头，再继续。以下命令需要 sudo；如果已用 root 登录，可以去掉 sudo。

## 2. 安装依赖和程序

```sh
sudo apt-get update
sudo apt-get install -y python3-venv libgl1 libglib2.0-0 caddy curl
sudo install -d -m 0755 /opt/mjjf-trial
sudo sh -c 'umask 022; tar --no-same-owner --no-same-permissions -xzf "$1" -C /opt/mjjf-trial' sh "$HOME/mjjf-linux-trial.tar.gz"
cd /opt/mjjf-trial
sudo python3 -m venv .venv
sudo .venv/bin/python -m pip install --only-binary=:all: -r requirements.txt
sudo .venv/bin/python -c "from scanner import recognizer; recognizer(); print('OCR 模型加载成功')"
```

只使用本项目生成的可信压缩包。模型已随包附带，首次安装 Python 依赖仍需联网。看到“模型加载成功”后再继续。

## 3. 生成邀请并启动

下面的 `score.example.com` 要换成你已经解析好的域名。使用新版部署包里的 `--invite-only`，**不加这个参数会走 Docker 方案**。

```sh
cd /opt/mjjf-trial
sudo python3 deploy/linux-trial/start.py --invite-only score.example.com
sudo install -m 0644 deploy/linux-trial/mjjf-trial.service /etc/systemd/system/mjjf-trial.service
sudo install -D -m 0644 deploy/linux-trial/caddy-native.conf /etc/systemd/system/caddy.service.d/mjjf-trial.conf
sudo systemctl daemon-reload
sudo systemctl enable --now mjjf-trial
sudo systemctl enable caddy
sudo systemctl restart caddy
```

这会让系统 Caddy 专门为此试用站提供 HTTPS。邀请链接只交给测试者，持有者可以查看、录入和更正成绩。不要把 `.env` 或完整链接贴到公开群。重复运行同一域名的邀请命令不会更换密钥。

## 4. 验收与停用

- 在服务器执行 `curl -fsS http://127.0.0.1:8000/api/standings`，应返回排名 JSON；再用 `curl -sS -o /dev/null -w '%{http_code}\n' https://score.example.com/api/standings`（换成真实域名），证书就绪后应返回 **403**。一个是本机检查，一个是公网无邀请检查。
- 手机断开 Wi-Fi，用流量打开第 3 步打印的**完整 HTTPS 邀请链接**，允许相机、录入一桌；另一部手机打开同一链接查看排名。不需要登录、安装证书或付费 OCR API。
- 日志：`sudo journalctl -u mjjf-trial -u caddy -n 80 --no-pager`。返回 502 时检查计分服务，证书错误时检查 DNS 和 80/443。分享日志时不要附上邀请密钥。
- 本方式的成绩库在 `/var/lib/mjjf-trial/scores.sqlite3`，不是 Docker 数据卷；升级前先停止计分服务并备份整个状态目录。关闭这台专用试用站可执行 `sudo systemctl disable --now caddy mjjf-trial`，不会删除成绩。
