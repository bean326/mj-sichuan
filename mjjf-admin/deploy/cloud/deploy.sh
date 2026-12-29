#!/bin/sh
set -eu

cd -- "$(dirname -- "$0")"
if [ ! -f .env ]; then
    if [ "$#" -lt 1 ]; then
        printf '%s\n' '首次部署请运行 sh deploy.sh 你的域名 [--database mysql|external|sqlite] [--proxy-port 本机端口]' >&2
        exit 1
    fi
    docker compose version
    python3 init_env.py "$@"
elif [ "$#" -ne 0 ]; then
    printf '%s\n' '已有 .env；为保留域名和密钥，请用 sh deploy.sh 更新。' >&2
    exit 1
fi

docker compose config --quiet
docker compose up --build --wait --wait-timeout 180
printf '%s\n' '服务已启动，首次部署请运行 docker compose exec admin python admin_app.py create-account organizer 创建首位管理员。'
