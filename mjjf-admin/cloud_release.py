import argparse
import hashlib
from pathlib import Path
from tempfile import NamedTemporaryFile
from zipfile import ZIP_DEFLATED, ZipFile


BASE = Path(__file__).resolve().parent
MODEL = 'models/score_digits.onnx'
MODEL_SHA256 = '6d00c0f6cb49192ab1461778e27772496b408b3502aaac71d1e79be394c5599e'
ADMIN_FILES = (
    '.dockerignore', 'Dockerfile', 'requirements.txt', 'requirements-cloud.txt', 'admin_app.py',
    'competition.py', 'competition_api.py', 'competition_schema.sql', 'mysql_schema.sql', 'database.py', 'ocr_client.py', 'sichuan.py',
    'rulesets.py', 'guobiao.py', 'legacy_archive.py', 'throttle.py', 'web/package.json', 'web/package-lock.json', 'web/index.html',
    'web/vite.config.ts', 'web/tsconfig.json', 'deploy/cloud/.env.example', 'deploy/cloud/compose.yaml',
    'deploy/cloud/app.yaml', 'deploy/cloud/db.yaml', 'deploy/cloud/db.mysql.yaml',
    'deploy/cloud/web.yaml', 'deploy/cloud/web.proxy.yaml',
    'deploy/cloud/Caddyfile', 'deploy/cloud/init_env.py', 'deploy/cloud/deploy.sh', 'deploy/cloud/check_public.py',
)
OCR_FILES = ('.dockerignore', 'Dockerfile', 'requirements.txt', 'ocr_service.py', 'digit_scan.py', 'scanner.py',
             'scores.py', 'static/index.html', 'static/app.js', 'static/style.css', MODEL)
GUOBIAO_FILES = ('index.html', 'app.js', 'fan-picker.js', 'fans.js', 'icons.js', 'score.js',
                 'style.css', 'tiles.svg', 'logo.svg')


def digest(path):
    with path.open('rb') as contents:
        return hashlib.file_digest(contents, 'sha256').hexdigest()


def package(destination, admin=BASE, recognition=BASE.parent / 'mjjf', guobiao=BASE.parents[1] / 'mj-guobiao' / 'public'):
    frontend = tuple(path.relative_to(admin).as_posix() for path in sorted((admin / 'web' / 'src').rglob('*'))
                     if path.suffix in {'.ts', '.vue', '.css'} and not any(part.startswith('.') for part in path.relative_to(admin).parts))
    if 'web/src/App.vue' not in frontend:
        raise ValueError('管理前端源码缺失。')
    files = []
    for root, label, names in ((admin, 'mjjf-admin', (*ADMIN_FILES, *frontend)),
                               (recognition, 'mjjf', OCR_FILES),
                               (guobiao, 'mjjf/static/guobiao', GUOBIAO_FILES)):
        for name in names:
            source = root / name
            if not source.is_file() or source.resolve() != root.resolve() / name:
                raise ValueError(f'发布文件缺失或是外部链接：{source}')
            files.append((source, f'{label}/{name}'))
    if digest(recognition / MODEL) != MODEL_SHA256:
        raise ValueError('FY3 模型 SHA-256 校验失败。')
    destination = destination.resolve()
    destination.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=destination.parent, suffix='.zip', delete=False) as handle:
        temporary = Path(handle.name)
    try:
        with ZipFile(temporary, 'w', compression=ZIP_DEFLATED, compresslevel=6) as archive:
            for source, name in files:
                if name.endswith('.sh'):
                    archive.writestr(name, source.read_bytes().replace(b'\r\n', b'\n'))
                else:
                    archive.write(source, name)
        temporary.replace(destination)
    finally:
        temporary.unlink(missing_ok=True)
    return digest(destination)


def main():
    parser = argparse.ArgumentParser(description='打包统一赛事后台、国标计分工具和川麻识别项目。')
    parser.add_argument('destination', type=Path)
    parser.add_argument('--guobiao', type=Path, default=BASE.parents[1] / 'mj-guobiao' / 'public',
                        help='国标计分工具的 public 目录')
    args = parser.parse_args()
    try:
        checksum = package(args.destination, guobiao=args.guobiao)
    except (OSError, ValueError) as error:
        parser.exit(1, f'{error}\n')
    manifest = args.destination.with_name(args.destination.name + '.sha256')
    manifest.write_text(f'{checksum}  {args.destination.name}\n', encoding='ascii', newline='\n')
    print(f'{checksum}  {args.destination}')


if __name__ == '__main__':
    main()
