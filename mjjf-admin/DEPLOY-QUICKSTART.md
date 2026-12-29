# 三少麻将计分系统 · 一键部署教程

同一套 Web 管理界面，按浏览器地址进入各自实例。不设版本标签或服务器选择器。Windows 现场用 SQLite，云端用 MySQL；账号和成绩各自独立，不自动同步。

## Windows 现场部署

1. 使用 `release/sanshao/MJJF-Site-Setup.exe`。现场电脑不需要另装 Python、Node、Docker 或 MySQL。
2. 双击安装，按提示创建管理员、选择现场网卡及空闲的 HTTPS 端口，再点击「启动比赛后台」。现有安装包需要这一步，尚未实现静默后台自启。
3. 管理员从浏览器进后台。选手连可互访的场馆 Wi-Fi，按现场说明信任公开根证书，再用手机试连页检查连通。现场防火墙只对可信场馆网段开放所选端口。
4. 在网页建赛、导入名单、排座、开赛发码。正赛前用实际手机扫一次码，试交分、审核、锁榜和导出。下次使用相同数据目录和账号，在「历史赛事」查询；赛间及赛后用启动器备份成绩。

证书细节、试连和备份恢复，见 deploy/windows/README.md。

安装器将预先打包的程序与运行环境解包到当前 Windows 用户的程序目录，并检查必要的文件是否齐全。同一版本已装时直接复用。管理页、OCR 程序和模型、HTTPS 代理都在安装包里；它不联网下载，也不安装或运行独立 SQLite 服务。首次创建账号或运行后台时，程序才会创建或打开用户数据目录里的 SQLite 文件。系统不预置账号或密码。

## Linux 云端部署

先安装 Docker Engine、Compose 插件、Python 3 和 unzip。把域名解析到服务器公网 IP，并放行 TCP 80/443。MySQL 和 OCR 的端口不对公网开放。同机已有站点占用 80/443 时，先规划代理接入。首次构建需能拉取镜像和依赖。

把 `release/sanshao/MJJF-Cloud.zip` 和同名校验文件上传到 Linux。核对并解压后，两个项目必须保持同级：

    sha256sum -c MJJF-Cloud.zip.sha256
    unzip MJJF-Cloud.zip -d mjjf-deploy
    cd mjjf-deploy/mjjf-admin/deploy/cloud

首次部署，把示例域名换成实际域名，按顺序执行：

    sh deploy.sh match.example.com
    docker compose exec admin python admin_app.py create-account organizer

每一步成功后再执行下一步。Compose 一次启动 MySQL、赛事后台、OCR 和 HTTPS 代理；按提示设置独立的管理员密码。完成后打开实际域名下的 /manage/。从服务器外使用 check_public.py 检查公网 HTTPS，再用手机移动网络实际扫码、交分和审核。

升级前先备份，在原目录保留 .env 和数据库卷，再运行 sh deploy.sh（不带域名）。如果首次构建失败但 .env 已生成，也这样重试；不要重复初始化密钥或重建已有管理员。数据备份、恢复与排障见 deploy/cloud/README.md。

## 多场地如何选配置

- 多个联网场馆可以共用同一个云端地址，每场比赛独立建赛、授权和发码。断网场馆使用自己的现场实例，成绩不会自动回传或合并。
- 建议现场 SQLite、云端 MySQL。小型、单机云端试用也能用 SQLite，但不要跨机器共享 SQLite 文件。每台现场电脑都安装 MySQL 则增加维护负担。
- 2 核 4 GB 可作为试运行和小规模上线的起点，不是容量保证。当前公开 OCR 每个后台进程同时只受理一单，多个场地同时拍照可能碰到忙提示；增加 CPU 不会自动增加该上限。
- 多场地正式并发拍照，建议先用 4 核 8 GB 做压测基线。按真实峰值同时扫码、交分、拍照，记录交分和 OCR 的 P95 响应时间、忙或超时比例、CPU、内存和带宽，并核对回执和榜单。瓶颈在 OCR 时优先扩容 OCR，不盲目扩容数据库。
