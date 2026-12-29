import argparse
import hashlib
import os
import shutil
import sys
import threading
import tkinter as tk
from pathlib import Path
from tempfile import mkdtemp
from tkinter import filedialog, messagebox, ttk
from zipfile import ZipFile


DEFAULT_ROOT = Path(os.environ.get('LOCALAPPDATA', Path.home())) / 'Programs' / 'MJJF'
INSTALL_LOCATION = DEFAULT_ROOT.parent.parent / 'MJJF' / 'install-location.txt'
LAUNCHER = 'mjjf-launcher.exe'


def remembered_install_root(location=INSTALL_LOCATION, fallback=DEFAULT_ROOT):
    try:
        saved = Path(location.read_text(encoding='utf-8').strip())
        if saved.is_absolute():
            return saved
    except (OSError, ValueError):
        pass
    return fallback


def remember_install_root(root, location=INSTALL_LOCATION):
    location.parent.mkdir(parents=True, exist_ok=True)
    location.write_text(str(root), encoding='utf-8')


def direct_child(root, candidate):
    resolved = candidate.resolve()
    if resolved.parent != root:
        raise RuntimeError('安装或清理路径不在预期位置。')
    return resolved


def install_package(archive, root):
    root.mkdir(parents=True, exist_ok=True)
    root = root.resolve(strict=True)
    with archive.open('rb') as stream:
        revision = hashlib.file_digest(stream, 'sha256').hexdigest()[:16]
    target = direct_child(root, root / f'version-{revision}')
    if (target / LAUNCHER).is_file():
        return target / LAUNCHER
    if target.exists():
        raise RuntimeError('版本安装目录已存在但内容不完整，请检查安装路径。')
    staging = direct_child(root, Path(mkdtemp(prefix='install-', dir=root)))
    try:
        with ZipFile(archive) as payload:
            for member in payload.infolist():
                output = (staging / member.filename).resolve()
                if not output.is_relative_to(staging):
                    raise RuntimeError('安装包内的文件名无效。')
                if member.is_dir():
                    output.mkdir(parents=True, exist_ok=True)
                else:
                    output.parent.mkdir(parents=True, exist_ok=True)
                    with payload.open(member) as source, output.open('xb') as sink:
                        shutil.copyfileobj(source, sink)
        expected = (LAUNCHER, 'admin/mjjf-admin.exe', 'ocr/mjjf-ocr.exe', 'proxy/caddy.exe', 'ocr/player-web/index.html',
                    'connect.html', 'connect.js', 'connect.css')
        if not all((staging / name).is_file() for name in expected):
            raise RuntimeError('安装包缺少启动文件。')
        try:
            staging.rename(target)
        except FileExistsError:
            if not (target / LAUNCHER).is_file():
                raise
    finally:
        if staging.exists():
            shutil.rmtree(direct_child(root, staging))
    return target / LAUNCHER


def installer_window(archive, install_root):
    root = tk.Tk()
    root.title('三少麻将计分系统 · 安装程序')
    root.minsize(565, 285)
    group = ttk.Frame(root, padding=20)
    group.pack(fill='both', expand=True)
    ttk.Label(group, text='安装三少麻将计分系统', font=('Microsoft YaHei UI', 17, 'bold')).pack(anchor='w')
    ttk.Label(group, text='用于麻将赛事的赛程和成绩管理。管理员可录入选手、安排座位；选手可扫码上传纸质计分表，管理员审核后生成排名。',
              wraplength=515).pack(anchor='w', pady=(8, 14))
    ttk.Label(group, text='程序安装目录').pack(anchor='w')
    folder = ttk.Frame(group)
    folder.pack(fill='x', pady=(4, 7))
    directory = tk.StringVar(value=str(install_root))
    entry = ttk.Entry(folder, textvariable=directory)
    entry.pack(side='left', fill='x', expand=True)

    def browse():
        current = Path(directory.get().strip())
        selected = filedialog.askdirectory(parent=root, title='选择程序安装目录', initialdir=str(current if current.is_dir() else Path.home()))
        if selected:
            directory.set(str(Path(selected)))

    browse_button = ttk.Button(folder, text='浏览…', command=browse)
    browse_button.pack(side='left', padx=(8, 0))
    ttk.Label(group, text='在同一目录运行同一个安装包会直接打开已安装的版本，不会重复解包。已有比赛和备份不受影响。',
              wraplength=515).pack(anchor='w', pady=(0, 6))
    status = tk.StringVar(value='')
    ttk.Label(group, textvariable=status, wraplength=515).pack(anchor='w', pady=(0, 6))

    def install():
        chosen = Path(directory.get().strip())
        if not chosen.is_absolute():
            messagebox.showerror('请选择安装目录', '请选择目录，或输入完整路径，例如 D:\\三少麻将计分系统。', parent=root)
            entry.focus_set()
            return
        for control in (button, entry, browse_button):
            control.configure(state='disabled')
        status.set('正在准备打开软件，请稍候。')

        def finish(error=None, launcher=None):
            if error is None:
                try:
                    os.startfile(launcher)
                except OSError as launch_error:
                    error = launch_error
                else:
                    root.destroy()
                    return
            status.set('未能打开软件。')
            messagebox.showerror('操作失败', str(error), parent=root)
            for control in (button, entry, browse_button):
                control.configure(state='normal')

        def worker():
            try:
                launcher = install_package(archive, chosen)
            except Exception as error:
                root.after(0, finish, error)
            else:
                try:
                    remember_install_root(launcher.parent.parent)
                except OSError:
                    pass
                root.after(0, finish, None, launcher)

        threading.Thread(target=worker, daemon=True).start()

    button = ttk.Button(group, text='安装并打开', command=install)
    button.pack(anchor='w')
    root.protocol('WM_DELETE_WINDOW', lambda: root.destroy() if button.instate(['!disabled']) else None)
    root.mainloop()


def main():
    parser = argparse.ArgumentParser(description='三少麻将计分系统安装程序')
    parser.add_argument('--install-root', type=Path)
    parser.add_argument('--install-only', action='store_true')
    args = parser.parse_args()
    archive = Path(__file__).resolve().with_name('payload.zip')
    if args.install_only:
        install_package(archive, args.install_root or DEFAULT_ROOT)
    else:
        installer_window(archive, args.install_root or remembered_install_root())


if __name__ == '__main__':
    main()
