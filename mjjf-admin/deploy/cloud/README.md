# 云端部署

快速部署：完成 DNS、80/443 和 Docker Compose 准备并解压后，在本目录运行 `sh deploy.sh match.example.com`（换成实际域名）。然后运行 `docker compose exec admin python admin_app.py create-account organizer` 创建首个管理员。若已有 `.env`，在原目录改用 `sh deploy.sh`，不带域名，保留原密钥及数据卷。以下为分步操作和维护说明。

校验 `MJJF-Cloud.zip.sha256` 后，在服务器空目录解压 `MJJF-Cloud.zip`。解压后是两个同级项目 `mjjf-admin`、`mjjf`；不要把其中一个移入另一个。云端包不含 `.env`、现场成绩、证书和构建缓存，内含已校验的 OCR 模型，不再需要在 Docker 构建时临时下载模型。

1. 为域名设置指向云服务器的 DNS 记录，只在外部开放反向代理所需的 80/443。确认服务器安装 Docker 和 Compose 插件，构建仍需能访问镜像及依赖仓库。进入 `mjjf-admin/deploy/cloud`，执行 `python3 init_env.py match.example.com`（替换为实际域名，填域名即可，不填协议或端口）。脚本创建只允许当前用户读写的 `.env`，分别生成 MySQL 应用账号、MySQL root、后台会话和 OCR 的四个秘密值，不会输出或覆盖已有 `.env`。服务器没有 Python 3 时可复制 `.env.example`，填入域名和四个独立的 32 字节随机十六进制值，再执行 `chmod 600 .env`。
2. 先运行 `docker compose config --quiet` 验证配置，再运行 `docker compose up --build --wait --wait-timeout 180`。部署失败时运行 `docker compose ps -a` 与 `docker compose logs --tail 60 mysql admin ocr front` 查看是哪项服务未就绪。服务通过后运行 `docker compose exec admin python admin_app.py create-account organizer` 创建首个管理员，再访问管理页。
3. 云端使用独立的 MySQL 8.4，后台只用 `mjjf` 账号访问自己的数据库，不使用 root。MySQL 可由应用账号成功连接后，后台才启动；后台检查数据库和网页文件；OCR 启动前校验模型并进行一次 CPU 推理，之后才监听回环端口。代理只等后台就绪，OCR 启动失败或运行中退出不会阻断手填和审核。`up --wait` 仍要求 OCR 健康才算完整部署；若比赛必须先恢复手填，可运行 `docker compose up -d --wait --wait-timeout 180 front` 启动数据库、后台和代理，再独立处理 OCR。选手页从识别项目只读挂载，二维码默认使用配置的 HTTPS 域名。MySQL 和 OCR 端口不发布，内部健康检查路径从公网访问应返回 `404`。通过 `curl --fail https://你的域名/manage/` 确认公网证书与管理入口可用，再用移动网络扫码，完成上传、提醒、审核和锁榜。

部署后在服务器外的电脑运行 `python3 check_public.py match.example.com`，把示例换成实际域名。脚本使用系统证书库直连，不跟随跳转，不需要账号，不会创建比赛或写入成绩。它检查 HTTPS、管理页和选手页、静态资源、二维码默认域名、会话保护、未授权入口及内部路径。另在服务器用 `docker compose ps` 确认只有代理发布端口，并检查主机防火墙；脚本不扫描数据库端口，也不替代移动网络真机演练。

新设的后台账号密码须为 6–12 个字符。公网部署建议使用独立随机的 12 字符密码，不要与其他系统共用。`create-account` 仅用于首次设置系统管理员。工作人员账号由系统管理员登录网页后，在「系统管理 → 账号管理」新建或重置密码；赛事协管须由负责人对单个赛事授权。管理员忘记密码时，在 Compose 部署目录运行 `docker compose exec admin python admin_app.py reset-admin-password` 并按提示输入两次新密码。旧密码不可查看；重置只更新密码并使该账号旧登录失效，不影响赛事数据。

生产备份（在 Linux shell 中执行）：

```sh
umask 077
docker compose exec -T mysql sh -c 'MYSQL_PWD="$MYSQL_PASSWORD" exec mysqldump -u "$MYSQL_USER" --single-transaction --no-tablespaces --set-gtid-purged=OFF "$MYSQL_DATABASE"' > mjjf.sql
```

只在另一套 Compose 项目的空 MySQL 实例上恢复演练，先停止该实例的后台写入，再执行 `docker compose exec -T mysql sh -c 'MYSQL_PWD="$MYSQL_PASSWORD" exec mysql -u "$MYSQL_USER" "$MYSQL_DATABASE"' < mjjf.sql`。将备份加密存放。不要用 `docker compose down -v` 做常规重启或升级。更换会话密钥会让管理员重新登录；更换 OCR 服务密钥时同时更新两个服务。修改 `.env` 不会自动修改已有 MySQL 卷中的数据库密码。

异机恢复时，SQL 备份与 `.env` 要分别安全保管。若要继续使用原二维码及后台的「显示当前二维码」，接管时须保留原 HTTPS 域名和 `MJJF_ADMIN_SECRET`。正式切换前先停旧后台写入、制作最后一份备份，确认旧后台不再接收交分，再恢复到新实例并开放原域名。只用于测试的恢复实例不要接管正式域名。新实例应验证账号登录、待审回执和已确认的榜单；只有确实需要撤销旧码时才轮换。

此前如试部署过 PostgreSQL 版，保留旧卷和备份。本发行包不会自动迁移旧数据库；现场 SQLite 成绩也不会自动同步到云端。

本机回归：在 `mjjf-admin` 中安装 `requirements-cloud.txt`，将 `MJJF_SMOKE_MYSQL_URL` 指向一个空的、仅回环可访问的 MySQL 8.4 测试数据库（名字以 `mjjf_smoke_` 开头），连接格式为 `mysql://账号:密码@127.0.0.1:端口/数据库`，密码中的 URL 保留字符须转义。用 `python smoke_browser.py --cloud-caddy <Caddy 可执行文件路径>` 测真实 Caddy、HTTPS、浏览器 Secure Cookie、MySQL、私有 OCR 与两轮交分。此测试不替代构建容器后在公网域名、真实手机和移动网络上的验收。

在开发源码中可另运行 `python rehearsal/check_cloud_recovery.py --mysql-bin <MySQL 8.4 的 bin 目录> --caddy <Caddy 路径>`。它只启动两个全新的回环 MySQL 进程，不连接既有库；停止旧后台、用应用账号导出并恢复 SQL，在旧 MySQL 已退出的情况下通过相同 HTTPS 地址完成三种赛制的第二轮及榜单对账。此项不替代目标服务器上的 Compose 和公网验收。

重新打包：在开发机的后台源码目录运行 `python cloud_release.py release/MJJF-Cloud.zip`，使用同级识别源码目录中的已校验模型。源码准备模型时可在识别项目目录执行 `python app.py --prepare-ocr`。
