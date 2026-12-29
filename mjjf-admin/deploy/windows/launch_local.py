import argparse
import errno
import hashlib
import ipaddress
import json
import os
import secrets
import socket
import sqlite3
import ssl
import subprocess
import sys
import threading
import time
import tkinter as tk
import webbrowser
from contextlib import closing
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog, ttk
from urllib.error import URLError
from urllib.request import ProxyHandler, build_opener, HTTPSHandler


PRIVATE_NETWORKS = [ipaddress.ip_network(network) for network in ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16')]
DEFAULT_DATA = Path(os.environ.get('LOCALAPPDATA', Path.home())) / 'MJJF' / 'site'
STARTUP_FLAGS = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
WINDOWS_LAN_QUERY = '''
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$adapters = @{}
Get-NetAdapter -Physical | Where-Object Status -eq Up | ForEach-Object {
    $adapters[[int]$_.ifIndex] = [int]$_.InterfaceType -eq 71 -or [int]$_.NdisPhysicalMedium -in 1,9
}
$addresses = @(Get-NetIPAddress -AddressFamily IPv4 -AddressState Preferred | ForEach-Object {
    $index = [int]$_.InterfaceIndex
    if ($adapters.ContainsKey($index) -and -not $_.SkipAsSource) {
        @{ address = $_.IPAddress; wifi = $adapters[$index] }
    }
})
ConvertTo-Json -InputObject $addresses -Compress
'''


def private_address(value):
    if not isinstance(value, str):
        return None
    try:
        address = ipaddress.IPv4Address(value)
    except ValueError:
        return None
    return address if any(address in network for network in PRIVATE_NETWORKS) else None


def local_addresses():
    if os.name != 'nt':
        return ()
    powershell = Path(os.environ.get('SystemRoot', r'C:\Windows')) / 'System32/WindowsPowerShell/v1.0/powershell.exe'
    try:
        result = subprocess.run([str(powershell), '-NoProfile', '-NonInteractive', '-Command', WINDOWS_LAN_QUERY],
                                timeout=12, check=True, capture_output=True, encoding='utf-8', creationflags=STARTUP_FLAGS)
        entries = json.loads(result.stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        return ()
    if not isinstance(entries, list):
        return ()
    found = {}
    for entry in entries:
        if isinstance(entry, dict) and (address := private_address(entry.get('address'))) is not None:
            priority = 0 if entry.get('wifi') is True else 1
            found[address] = min(priority, found.get(address, priority))
    return tuple(str(address) for address in sorted(found, key=lambda address: (found[address], address)))


def default_address(previous, addresses):
    saved = previous.get('lan_ip')
    if saved == '' or saved in addresses:
        return saved
    return next(iter(addresses), '')


def quoted(path):
    return json.dumps(Path(path).resolve().as_posix(), ensure_ascii=False)


def existing_accounts(database):
    if not database.is_file():
        return False
    with closing(sqlite3.connect(database.resolve().as_uri() + '?mode=ro', uri=True)) as connection:
        return bool(connection.execute('SELECT 1 FROM accounts LIMIT 1').fetchone())


def backup_database(source, target):
    with target.open('xb'):
        pass
    try:
        with closing(sqlite3.connect(source.resolve().as_uri() + '?mode=ro', uri=True)) as original, \
                closing(sqlite3.connect(target)) as copy:
            original.backup(copy)
    except Exception:
        target.unlink()
        raise


def pending_notices(database, after):
    with closing(sqlite3.connect(database.resolve().as_uri() + '?mode=ro', uri=True, timeout=0.15)) as connection:
        return connection.execute('''SELECT COALESCE(MAX(id), 0), COUNT(*), COUNT(CASE WHEN id > ? THEN 1 END)
            FROM submissions WHERE state = 'pending' ''', (after,)).fetchone()


def entrance_port(value):
    value = str(value).strip()
    if len(value) <= 5 and value.isascii() and value.isdecimal():
        port = int(value)
        if 1024 <= port <= 65535:
            return port
    raise ValueError('扫码 HTTPS 端口应为 1024 到 65535 之间的整数。')


class EntranceConflict(RuntimeError):
    def __init__(self, address, port, reason, alternative):
        self.alternative = alternative
        action = (f'可更换 HTTPS 端口为 {alternative} 后重试。'
                  if alternative else '请更换 HTTPS 端口后重试。')
        super().__init__(f'扫码地址 {address}:{port} {reason}。{action}')


def export_phone_certificate(source, destination):
    pem = source.read_text(encoding='ascii').strip()
    if pem.count('-----BEGIN ') != 1 or pem.count('-----END ') != 1:
        raise ValueError('现场证书文件必须只包含一个公开根证书。')
    certificate = ssl.PEM_cert_to_DER_cert(pem)
    if not certificate:
        raise ValueError('现场证书文件为空。')
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    try:
        context.load_verify_locations(cadata=certificate)
    except ssl.SSLError as error:
        raise ValueError('现场证书不是有效的 X.509 证书。') from error
    if certificate not in context.get_ca_certs(binary_form=True):
        raise ValueError('现场证书不是 CA 证书。')
    destination.write_bytes(certificate)
    return hashlib.sha256(certificate).hexdigest().upper()


def bind_entrance(address, port):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as tcp, socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
        for probe in (tcp, udp):
            if hasattr(socket, 'SO_EXCLUSIVEADDRUSE'):
                probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            probe.bind((address, port))


def check_entrance(address, port, excluded=()):
    try:
        bind_entrance(address, port)
    except OSError as error:
        winerror = getattr(error, 'winerror', None)
        if error.errno == errno.EADDRNOTAVAIL or winerror == 10049:
            raise RuntimeError(f'本机当前没有 Wi-Fi 地址 {address}。请连接现场 Wi-Fi，再选择当前 IPv4 地址。') from error
        if error.errno == errno.EADDRINUSE or winerror == 10048:
            reason = '已被占用'
        elif error.errno == errno.EACCES or winerror == 10013:
            reason = '无法绑定（可能已被占用或被系统保留）'
        else:
            raise RuntimeError(f'无法使用扫码地址 {address}:{port}。请确认 Wi-Fi 地址和 HTTPS 端口。') from error
        for candidate in (*range(port + 1, min(port + 13, 65536)), *range(port - 1, max(port - 13, 1023), -1)):
            if candidate in excluded:
                continue
            try:
                bind_entrance(address, candidate)
            except OSError:
                continue
            raise EntranceConflict(address, port, reason, candidate) from error
        raise EntranceConflict(address, port, reason, None) from error


class DesktopNotices:
    def __init__(self, root, services):
        self.root = root
        self.services = services
        self.status = tk.StringVar(master=root, value='桌面提醒待启动。')
        self.after = 0
        self.popup = None
        self.timer = None

    def poll(self):
        self.timer = None
        try:
            latest, pending, added = pending_notices(self.services.database, self.after)
        except sqlite3.Error:
            self.status.set('桌面提醒暂时无法读取，正在重试。')
        else:
            self.after = max(self.after, latest)
            self.status.set(f'桌面提醒在线 · {pending} 条待审核')
            if added:
                self.show(added)
        self.timer = self.root.after(2000, self.poll)

    def stop(self):
        if self.timer is not None:
            self.root.after_cancel(self.timer)
            self.timer = None
        self.dismiss()

    def dismiss(self):
        if self.popup is not None:
            self.popup.destroy()
            self.popup = None

    def open_manager(self):
        webbrowser.open(self.services.manager_url)
        self.dismiss()

    def show(self, added):
        if self.popup is None:
            self.popup = tk.Toplevel(self.root)
            self.popup.title('三少麻将计分系统 · 成绩待审核')
            self.popup.attributes('-topmost', True)
            self.popup.resizable(False, False)
            self.popup.protocol('WM_DELETE_WINDOW', self.dismiss)
            body = ttk.Frame(self.popup, padding=18)
            body.pack(fill='both', expand=True)
            self.headline = ttk.Label(body, font=('Microsoft YaHei UI', 13, 'bold'))
            self.headline.pack(anchor='w')
            ttk.Label(body, textvariable=self.status).pack(anchor='w', pady=(4, 12))
            ttk.Button(body, text='打开后台审核', command=self.open_manager).pack(side='left', padx=(0, 8))
            ttk.Button(body, text='关闭提醒', command=self.dismiss).pack(side='left')
        self.headline.configure(text=f'收到 {added} 条待审核成绩')
        self.popup.deiconify()
        self.popup.lift()
        self.root.bell()


class LocalServices:
    def __init__(self, install, data, admin_port=8010, ocr_port=8011, https_port=8443):
        self.install = install.resolve()
        self.data = data.resolve()
        self.data.mkdir(parents=True, exist_ok=True)
        self.admin_port = admin_port
        self.ocr_port = ocr_port
        self.https_port = https_port
        self.database = self.data / 'events.sqlite3'
        self.admin = self.install / 'admin' / 'mjjf-admin.exe'
        self.worker = self.install / 'ocr' / 'mjjf-ocr.exe'
        self.proxy = self.install / 'proxy' / 'caddy.exe'
        self.player_web = self.install / 'ocr' / 'player-web'
        self.settings = self.data / 'settings.json'
        self.log = self.data / 'runtime.log'
        self.ca_directory = self.data / 'caddy-storage'
        self.ca = self.ca_directory / 'pki' / 'authorities' / 'local' / 'root.crt'
        self.children = []
        self.ocr_process = None
        self.handle = None
        self.address = ''

    @property
    def manager_url(self):
        return f'http://127.0.0.1:{self.admin_port}/manage/'

    @property
    def local_url(self):
        return f'https://{self.address}:{self.https_port}' if self.address else ''

    @property
    def network_check_url(self):
        return self.local_url + '/connect' if self.local_url else ''

    def provision(self, username, password):
        result = subprocess.run([str(self.admin), '--db', str(self.database), 'create-account', username, '--password-stdin'],
                                input=(password + '\n').encode('utf-8'), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                timeout=30, creationflags=STARTUP_FLAGS)
        if result.returncode:
            raise RuntimeError('无法创建账号。账号须为 3–40 位，密码须为 6–12 个字符；请检查账号是否重复。')

    def configuration(self, address):
        if self.settings.exists():
            values = json.loads(self.settings.read_text(encoding='utf-8'))
        else:
            values = {'admin_secret': secrets.token_urlsafe(36), 'ocr_token': secrets.token_urlsafe(36)}
        values['lan_ip'] = address
        values['https_port'] = self.https_port
        temporary = self.settings.with_suffix('.tmp')
        temporary.write_text(json.dumps(values), encoding='utf-8')
        temporary.replace(self.settings)
        return values

    def start(self, address, https_port=None):
        if self.children:
            raise RuntimeError('现场服务已运行。')
        port = entrance_port(self.https_port if https_port is None else https_port)
        address = address.strip()
        if address:
            ip = private_address(address)
            if ip is None:
                raise ValueError('只能绑定现场 Wi-Fi 的私有 IPv4 地址。')
            address = str(ip)
        if not self.admin.is_file() or (address and not self.proxy.is_file()) or not self.player_web.is_dir():
            raise RuntimeError('安装文件不完整，请重新安装。')
        if address:
            check_entrance(address, port, (self.admin_port, self.ocr_port))
        self.address = address
        self.https_port = port
        settings = self.configuration(address)
        environment = dict(os.environ, MJJF_ADMIN_SECRET=settings['admin_secret'], MJJF_OCR_TOKEN=settings['ocr_token'],
                           MJJF_OCR_ORIGIN=f'http://127.0.0.1:{self.ocr_port}', MJJF_PUBLIC_ORIGIN=self.local_url,
                           PYTHONUTF8='1')
        self.handle = self.log.open('ab')
        self.handle.write(b'\n--- starting venue ---\n')
        self.handle.flush()
        try:
            if address:
                config = self.data / 'Caddyfile'
                config.write_text(self.proxy_config(), encoding='utf-8')
            try:
                self.ocr_process = self.spawn([str(self.worker), '--port', str(self.ocr_port)], environment)
            except OSError as error:
                self.handle.write(f'OCR unavailable: {error}\n'.encode('utf-8', errors='replace'))
                self.handle.flush()
            required = [self.spawn([str(self.admin), '--db', str(self.database), 'serve', '--dev-http', '--behind-proxy',
                                    '--port', str(self.admin_port), '--player-web', str(self.player_web)], environment)]
            if address:
                required.append(self.spawn([str(self.proxy), 'run', '--config', str(config), '--adapter', 'caddyfile'], environment))
            self.wait_until_serving(required)
        except Exception:
            self.stop()
            raise

    def proxy_config(self):
        assets = quoted(self.install)
        pages = ('connect.html', 'connect.js', 'connect.css')
        if not any((self.install / name).exists() for name in pages):
            connection_check = '''        header Content-Type "text/plain; charset=utf-8"
        header Cache-Control "no-store"
        respond "三少麻将计分系统：此设备已连通现场 HTTPS。此地址不交分，请扫描管理员发放的当轮二维码。" 200'''
        elif all((self.install / name).is_file() for name in pages):
            connection_check = f'''        header {{
            Cache-Control "no-store"
            Content-Security-Policy "default-src 'none'; script-src 'self'; style-src 'self'; media-src 'self' blob:; connect-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'"
            Permissions-Policy "camera=(self), microphone=()"
            Referrer-Policy "no-referrer"
        }}
        root * {assets}
        rewrite * /connect.html
        file_server'''
        else:
            raise RuntimeError('手机试连文件不完整，请重新安装。')
        return f'''{{
    admin off
    skip_install_trust
    auto_https disable_redirects
    storage file_system {{
        root {quoted(self.ca_directory)}
    }}
}}

{self.local_url} {{
    bind {self.address}
    tls internal
    @connect {{
        method GET HEAD
        path /connect
    }}
    handle @connect {{
{connection_check}
    }}
    @connectAssets {{
        method GET HEAD
        path /connect.js /connect.css
    }}
    handle @connectAssets {{
        header Cache-Control "no-store"
        header X-Content-Type-Options "nosniff"
        root * {assets}
        file_server
    }}
    @player path /submit/ /submit/assets/* /api/submit/*
    handle @player {{
        reverse_proxy 127.0.0.1:{self.admin_port}
    }}
    handle {{
        respond 404
    }}
}}
'''

    def spawn(self, command, environment):
        process = subprocess.Popen(command, env=environment, cwd=self.data, stdin=subprocess.DEVNULL,
                                   stdout=self.handle, stderr=subprocess.STDOUT, creationflags=STARTUP_FLAGS)
        self.children.append(process)
        return process

    def wait_until_serving(self, required):
        deadline = time.monotonic() + 25
        local = build_opener(ProxyHandler({}))
        while time.monotonic() < deadline and all(process.poll() is None for process in required):
            try:
                with local.open(self.manager_url, timeout=1) as response:
                    if response.status != 200:
                        raise OSError('管理页未就绪。')
                if self.address:
                    context = ssl.create_default_context(cafile=str(self.ca))
                    secured = build_opener(ProxyHandler({}), HTTPSHandler(context=context))
                    with secured.open(self.local_url + '/submit/', timeout=1) as response:
                        if response.status != 200:
                            raise OSError('选手入口未就绪。')
                return
            except (OSError, URLError):
                time.sleep(0.2)
        raise RuntimeError('服务启动失败或端口被占用，请查看运行日志。')

    def stop(self):
        while self.children:
            process = self.children.pop()
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
        if self.handle:
            self.handle.close()
            self.handle = None
        self.ocr_process = None


def window(services, running_title='三少麻将计分系统'):
    root = tk.Tk()
    root.title(running_title)
    root.minsize(550, 240)
    notices = DesktopNotices(root, services)
    main = ttk.Frame(root, padding=18)
    main.pack(fill='both', expand=True)
    main.columnconfigure(0, weight=1)
    ttk.Label(main, text=running_title, font=('Microsoft YaHei UI', 17, 'bold')).grid(sticky='w')
    ttk.Label(main, text='扫码上传成绩的选手必须和运行本软件的电脑连接同一个 Wi-Fi。', wraplength=510).grid(sticky='w', pady=7)
    previous = json.loads(services.settings.read_text(encoding='utf-8')) if services.settings.exists() else {}
    addresses = (services.address,) if services.children else local_addresses()
    selected = services.address if services.children else default_address(previous, addresses)
    lan_address = tk.StringVar(value=selected)
    https_port = tk.StringVar(value=previous.get('https_port', services.https_port))
    saved = previous.get('lan_ip')
    changed = isinstance(saved, str) and bool(saved) and saved != selected
    if not selected:
        initial_status = '未启用手机交分。请确认电脑已连上现场 Wi-Fi，必要时到「高级设置」检查。'
    elif changed:
        initial_status = '现场网络已变更，启动后请重新生成交分二维码。'
    else:
        initial_status = '尚未启动。'
    status = tk.StringVar(value=initial_status)
    recognition_status = tk.StringVar(value='')
    recognition_timer = None
    controls = ttk.Frame(main)
    controls.grid(sticky='w')
    options = ttk.Frame(main)
    options.grid(sticky='w', pady=(8, 0))
    ttk.Label(main, textvariable=status, wraplength=510).grid(sticky='w', pady=9)
    ttk.Label(main, textvariable=recognition_status, wraplength=510).grid(sticky='w')
    ttk.Label(main, textvariable=notices.status).grid(sticky='w', pady=(0, 6))
    advanced = ttk.Frame(main)
    advanced.columnconfigure(0, weight=1)
    advanced.grid(sticky='ew', pady=(4, 0))
    advanced.grid_remove()
    ttk.Label(advanced, text='局域网 IPv4（优先自动选择 Wi-Fi；留空为仅本机）').grid(sticky='w')
    address_input = ttk.Combobox(advanced, textvariable=lan_address, values=addresses)
    address_input.grid(sticky='ew', pady=(2, 8))
    ttk.Label(advanced, text='扫码 HTTPS 端口（默认 8443）').grid(sticky='w')
    port_input = ttk.Entry(advanced, textvariable=https_port, width=12)
    port_input.grid(sticky='w', pady=(2, 8))
    diagnostics = ttk.Frame(advanced)
    diagnostics.grid(sticky='w')
    ttk.Label(advanced, text='服务运行时，关闭本窗口只会最小化；比赛结束后再停止服务。', wraplength=510).grid(sticky='w', pady=(7, 0))
    ttk.Label(advanced, text=f'运行日志：{services.log}', wraplength=510).grid(sticky='w', pady=(5, 0))
    starting = False

    def show_advanced(expanded):
        if expanded:
            advanced.grid()
        else:
            advanced.grid_remove()
        advanced_button.configure(text='收起高级设置' if expanded else '高级设置')
        root.update_idletasks()
        root.geometry(f'{root.winfo_width()}x{max(240, root.winfo_reqheight())}')

    def show_recognition_status():
        nonlocal recognition_timer
        process = services.ocr_process
        if process is None or process.poll() is not None:
            recognition_status.set('照片识别进程未运行，选手仍可手填。请查看运行日志。')
        else:
            recognition_status.set('')
        recognition_timer = root.after(2000, show_recognition_status)

    def finish(error=None):
        nonlocal starting
        starting = False
        start_button.configure(state='normal' if error else 'disabled')
        open_button.configure(state='disabled' if error else 'normal')
        check_button.configure(state='normal' if not error and services.network_check_url else 'disabled')
        address_input.configure(state='normal' if error else 'disabled')
        port_input.configure(state='normal' if error else 'disabled')
        if error:
            status.set('启动未完成。')
            message = str(error)
            if isinstance(error, EntranceConflict) and error.alternative is not None:
                https_port.set(str(error.alternative))
                status.set('已填入备选端口，请重新启动比赛后台。')
                message += '\n\n已填入备选端口，请再次点击「启动比赛后台」。启动后请重新发放扫码二维码。'
            messagebox.showerror('无法启动', message, parent=root)
        else:
            status.set('后台已启动。请在比赛管理页生成交分二维码。' if services.local_url else '后台已启动（仅本机），手机暂不能扫码交分。')
            show_recognition_status()
            notices.poll()
            webbrowser.open(services.manager_url)

    def create_local_account():
        title = '首次设置 · 系统管理员账号'
        name = simpledialog.askstring(title, '请设置系统管理员账号（3–40 位小写字母、数字、点、下划线或连字符）。\n'
                                      '其他工作人员账号请登录管理后台后创建。', initialvalue='organizer', parent=root)
        if name is None:
            return False
        password = simpledialog.askstring(title, '设置系统管理员密码（6–12 个字符）', show='*', parent=root)
        if password is None:
            return False
        repeated = simpledialog.askstring(title, '再输入一次系统管理员密码', show='*', parent=root)
        if repeated is None:
            return False
        if repeated != password:
            messagebox.showerror('密码不一致', '请重新创建并填写密码。', parent=root)
            return False
        try:
            services.provision(name.strip(), password)
        except Exception as error:
            messagebox.showerror('创建账号失败', str(error), parent=root)
            return False
        return True

    def start():
        nonlocal starting
        try:
            port = entrance_port(https_port.get())
        except ValueError as error:
            messagebox.showerror('扫码端口无效', str(error), parent=root)
            show_advanced(True)
            port_input.focus_set()
            return
        try:
            if not existing_accounts(services.database) and not create_local_account():
                return
        except (OSError, sqlite3.Error) as error:
            messagebox.showerror('首次设置失败', str(error), parent=root)
            return
        status.set('正在启动后台和识别服务……')
        starting = True
        start_button.configure(state='disabled')
        address_input.configure(state='disabled')
        port_input.configure(state='disabled')
        address = lan_address.get()

        def start_services():
            try:
                services.start(address, port)
            except Exception as error:
                root.after(0, finish, error)
            else:
                root.after(0, finish)

        threading.Thread(target=start_services, daemon=True).start()

    def save_certificate():
        if not services.ca.is_file():
            messagebox.showinfo('尚没有证书', '请连接现场 Wi-Fi 并启动比赛后台。', parent=root)
            return
        destination = filedialog.asksaveasfilename(initialfile='MJJF-venue-root.cer', defaultextension='.cer',
                                                   filetypes=[('X.509 certificate', '*.cer')], parent=root)
        if destination:
            try:
                fingerprint = export_phone_certificate(services.ca, Path(destination))
            except (OSError, ValueError) as error:
                messagebox.showerror('证书导出失败', str(error), parent=root)
            else:
                messagebox.showinfo('证书已导出', '请通过可信方式分发给选手。只分享此公开证书，不分享现场数据目录。\n\n'
                                    f'SHA-256 指纹：\n{fingerprint}', parent=root)

    def save_backup():
        if not services.database.is_file():
            return
        destination = filedialog.asksaveasfilename(initialfile=f'mjjf-{time.strftime("%Y%m%d-%H%M")}.sqlite3',
                                                    defaultextension='.sqlite3', parent=root)
        if destination:
            try:
                backup_database(services.database, Path(destination))
                messagebox.showinfo('备份完成', destination, parent=root)
            except (OSError, sqlite3.Error) as error:
                messagebox.showerror('备份失败', str(error), parent=root)

    def close_window():
        if starting or services.children:
            root.iconify()
        else:
            root.destroy()

    def copy_network_check():
        root.clipboard_clear()
        root.clipboard_append(services.network_check_url)
        messagebox.showinfo('手机试连', f'已复制试连地址：\n{services.network_check_url}\n\n'
                            '请在连接现场 Wi-Fi 的手机浏览器打开，可检查相机预览。超时先查 Wi-Fi 互访和防火墙；'
                            '提示证书不受信任时，请从启动器导出并核对现场证书，不要跳过浏览器警告。', parent=root)

    def stop_and_exit():
        if starting:
            return
        if not services.children or messagebox.askyesno('停止比赛服务', '退出会关闭手机扫码交分和桌面提醒。确定停止服务并退出吗？', parent=root):
            if recognition_timer is not None:
                root.after_cancel(recognition_timer)
            notices.stop()
            root.destroy()

    start_button = ttk.Button(controls, text='启动比赛后台', command=start)
    start_button.pack(side='left', padx=(0, 6))
    open_button = ttk.Button(controls, text='打开管理页', command=lambda: webbrowser.open(services.manager_url), state='disabled')
    open_button.pack(side='left', padx=(0, 6))
    ttk.Button(controls, text='备份成绩', command=save_backup).pack(side='left')
    ttk.Button(options, text='停止服务并退出', command=stop_and_exit).pack(side='left', padx=(0, 6))
    advanced_button = ttk.Button(options, text='高级设置', command=lambda: show_advanced(not advanced.winfo_ismapped()))
    advanced_button.pack(side='left')
    check_button = ttk.Button(diagnostics, text='复制手机试连地址', command=copy_network_check, state='disabled')
    check_button.pack(side='left', padx=(0, 6))
    ttk.Button(diagnostics, text='导出现场证书', command=save_certificate).pack(side='left')
    root.protocol('WM_DELETE_WINDOW', close_window)
    if services.children:
        root.after_idle(finish)
    try:
        root.mainloop()
    finally:
        services.stop()


def recover_admin(services):
    root = tk.Tk()
    root.withdraw()
    title = '本机恢复 · 系统管理员密码'
    try:
        if not existing_accounts(services.database):
            messagebox.showinfo(title, '尚未设置系统管理员，请正常启动软件进行首次设置。', parent=root)
            return
        password = simpledialog.askstring(title, '设置新的系统管理员密码（6–12 个字符）。旧登录将失效，比赛和成绩不变。', show='*', parent=root)
        if password is None:
            return
        repeated = simpledialog.askstring(title, '请再次输入新密码。', show='*', parent=root)
        if repeated is None:
            return
        if repeated != password:
            messagebox.showerror(title, '两次输入的密码不一致。', parent=root)
            return
        result = subprocess.run([str(services.admin), '--db', str(services.database), 'reset-admin-password', '--password-stdin'],
                                input=(password + '\n').encode('utf-8'), capture_output=True, env={**os.environ, 'PYTHONUTF8': '1'},
                                timeout=30, creationflags=STARTUP_FLAGS)
        if result.returncode:
            messagebox.showerror(title, '重置失败，请确认密码为 6–12 个字符，并使用原来的 Windows 用户运行。', parent=root)
        else:
            account = result.stdout.decode('ascii', errors='replace').strip()
            messagebox.showinfo(title, f'系统管理员账号 {account} 的密码已重置。请重新登录。', parent=root)
    except (OSError, sqlite3.Error, subprocess.SubprocessError):
        messagebox.showerror(title, '无法打开本机数据库或恢复程序，请检查安装和数据目录。', parent=root)
    finally:
        root.destroy()


def main():
    parser = argparse.ArgumentParser(description='三少麻将计分系统启动器')
    parser.add_argument('--data', default=DEFAULT_DATA, type=Path)
    parser.add_argument('--reset-admin-password', action='store_true')
    args = parser.parse_args()
    install = Path(sys.executable).parent if getattr(sys, 'frozen', False) else Path.cwd()
    services = LocalServices(install, args.data)
    if args.reset_admin_password:
        recover_admin(services)
    else:
        window(services)


if __name__ == '__main__':
    main()
