import argparse
import shutil
import tarfile
from pathlib import Path


OUTPUT = Path(__file__).resolve().parents[1] / '更新包'


def archive_update(source, edition):
    with tarfile.open(source, 'r:gz') as package:
        roots = {Path(item.name).parts[0] for item in package if item.isfile()}
    if not roots or (edition == '后台版') != bool(roots & {'mjjf', 'mjjf-admin'}):
        raise ValueError('更新包内容与所选版本不符。')

    OUTPUT.mkdir(exist_ok=True)
    # 两个版本共用一套编号，上传到同一目录时也不会重名。
    prefixes = (entry.name.partition('-')[0] for entry in OUTPUT.iterdir() if entry.is_dir())
    number = max((int(p) for p in prefixes if p.isdecimal()), default=0) + 1
    folder = OUTPUT / f'{number:03d}-{edition}'
    folder.mkdir()
    target = folder / f'{number:03d}.tar.gz'
    try:
        shutil.copyfile(source, target)
    except OSError:
        target.unlink(missing_ok=True)
        folder.rmdir()
        raise
    return target


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='为 Linux 更新包分配独立目录和递增编号。')
    parser.add_argument('edition', choices=['独立版', '后台版'])
    parser.add_argument('source', type=Path, help='已打好的更新压缩包')
    args = parser.parse_args()
    print(archive_update(args.source, args.edition))
