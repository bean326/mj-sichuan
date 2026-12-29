"""供本机启动器复用的选手网页和独立识别服务。"""

import multiprocessing
import secrets
import sys
from contextlib import contextmanager
from pathlib import Path
from threading import Thread


ROOT = Path(__file__).resolve().parent
PLAYER_WEB = ROOT / 'static'


def _serve_ocr(ready, token):
    # 只在识别子进程加载模型和图像依赖，沿用独立发布时的模块路径。
    sys.path.insert(0, str(ROOT))
    from waitress import create_server
    from ocr_service import MAX_IMAGE_BYTES, create_ocr_app

    with ready:
        app = create_ocr_app(token, preflight=True)
        server = create_server(app, host='127.0.0.1', port=0, threads=4, max_request_body_size=MAX_IMAGE_BYTES)
        Thread(target=server.run, daemon=True).start()
        ready.send(f'http://127.0.0.1:{server.effective_port}')
    # 后台被强制关闭时也退出，避免遗留占用模型的进程。
    multiprocessing.parent_process().join()


@contextmanager
def local_ocr():
    """启动专用的本机 OCR，模型预热并绑定端口后返回地址和临时令牌。"""
    context = multiprocessing.get_context('spawn')
    token = secrets.token_urlsafe(32)
    reader, writer = context.Pipe(duplex=False)
    worker = context.Process(target=_serve_ocr, args=(writer, token), daemon=True)
    try:
        with reader, writer:
            worker.start()
            writer.close()
            if not reader.poll(30):
                raise TimeoutError('识别服务启动超时。')
            try:
                origin = reader.recv()
            except EOFError as error:
                raise RuntimeError('识别服务启动失败，请检查模型和依赖。') from error
        yield origin, token
    finally:
        if worker.pid is not None:
            if worker.is_alive():
                worker.terminate()
            worker.join()
        worker.close()
