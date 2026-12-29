"""常驻的轻量守护进程。

只依赖 Python 标准库，空闲时只有 ~15-25MB 内存。首次访问才唤醒真正的
FastAPI 后端（uvicorn）；连续空闲 IDLE_TIMEOUT_MINUTES 分钟后把后端停掉，
把内存还给系统。IDLE_TIMEOUT_MINUTES=0 可关闭休眠，后端常驻。
"""
from __future__ import annotations

import gc
import http.client
import http.server
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

LISTEN_PORT = int(os.getenv('WEB_PORT', '8000'))
BACKEND_PORT = int(os.getenv('BACKEND_PORT', '8001'))
IDLE_MINUTES = float(os.getenv('IDLE_TIMEOUT_MINUTES', '5'))
START_TIMEOUT = float(os.getenv('BACKEND_START_TIMEOUT', '40'))
CHECK_INTERVAL = max(0.5, float(os.getenv('IDLE_CHECK_SECONDS', '10')))

HOP_BY_HOP = {
    'connection', 'keep-alive', 'proxy-authenticate', 'proxy-authorization',
    'te', 'trailer', 'transfer-encoding', 'upgrade', 'content-length',
}
REQUEST_SKIP = {'host', 'connection', 'content-length', 'keep-alive', 'accept-encoding'}


def rss_mb() -> float:
    try:
        with open('/proc/self/statm') as handle:
            pages = int(handle.read().split()[1])
        return round(pages * os.sysconf('SC_PAGE_SIZE') / 1048576, 1)
    except Exception:
        return -1.0


def trim_memory() -> None:
    gc.collect()
    try:
        import ctypes
        libc = ctypes.CDLL('libc.so.6')
        if hasattr(libc, 'malloc_trim'):
            libc.malloc_trim(0)
    except Exception:
        pass


class Backend:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.proc: subprocess.Popen | None = None
        self.last_activity = time.monotonic()

    def touch(self) -> None:
        self.last_activity = time.monotonic()

    def _health_ok(self) -> bool:
        conn = http.client.HTTPConnection('127.0.0.1', BACKEND_PORT, timeout=1)
        try:
            conn.request('GET', '/api/health')
            resp = conn.getresponse()
            resp.read(256)
            return resp.status == 200
        except Exception:
            return False
        finally:
            conn.close()

    def ensure(self) -> None:
        with self.lock:
            if self.proc is not None and self.proc.poll() is None:
                self.touch()
                return
            self.proc = None
            cmd = [
                sys.executable, '-m', 'uvicorn', 'app.main:app',
                '--host', '127.0.0.1', '--port', str(BACKEND_PORT),
                '--workers', '1', '--no-access-log',
            ]
            cwd = str(Path(__file__).resolve().parent.parent)
            self.proc = subprocess.Popen(cmd, cwd=cwd)
            deadline = time.monotonic() + START_TIMEOUT
            while time.monotonic() < deadline:
                if self.proc.poll() is not None:
                    self.proc = None
                    raise RuntimeError('后端进程启动失败，请查看容器日志')
                if self._health_ok():
                    self.touch()
                    return
                time.sleep(0.2)
            self.stop()
            raise RuntimeError('后端启动超时，请查看容器日志')

    def has_active_job(self) -> bool:
        conn = http.client.HTTPConnection('127.0.0.1', BACKEND_PORT, timeout=2)
        try:
            conn.request('GET', '/api/jobs')
            resp = conn.getresponse()
            if resp.status != 200:
                return False
            data = json.loads(resp.read() or b'[]')
            return any(j.get('status') in ('queued', 'running') for j in data)
        except Exception:
            return False
        finally:
            conn.close()

    def stop(self) -> None:
        with self.lock:
            proc = self.proc
            if proc is None:
                return
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=2)
            self.proc = None
            trim_memory()

    def monitor(self) -> None:
        last_restart = 0.0
        while True:
            time.sleep(CHECK_INTERVAL)
            # 后端意外退出时主动自愈重启，避免用户下次访问看到白屏
            if self.proc is not None and self.proc.poll() is not None:
                if time.monotonic() - last_restart >= 30:
                    last_restart = time.monotonic()
                    self.proc = None
                    trim_memory()
                    try:
                        self.ensure()
                    except Exception as exc:
                        print(f'[supervisor] 后端重启失败：{exc}', flush=True)
                        self.proc = None
                continue
            if IDLE_MINUTES <= 0 or self.proc is None:
                continue
            if time.monotonic() - self.last_activity < IDLE_MINUTES * 60:
                continue
            if self.has_active_job():  # 下载中即使浏览器关掉也不休眠
                self.touch()
                continue
            self.stop()


backend = Backend()


class ProxyHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'
    server_version = 'JMWatch/1.0'

    def log_message(self, fmt: str, *args) -> None:
        pass

    def _plain(self, code: int, msg: str) -> None:
        payload = msg.encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', 'text/plain; charset=utf-8')
        self.send_header('Content-Length', str(len(payload)))
        self.send_header('Connection', 'close')
        self.end_headers()
        self.wfile.write(payload)

    def _meta(self) -> None:
        payload = json.dumps({
            'backend_pid': backend.proc.pid if backend.proc else None,
            'sleeping': backend.proc is None,
            'idle_minutes': IDLE_MINUTES,
            'rss_mb': rss_mb(),
        }).encode('utf-8')
        self.send_response(200)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _proxy(self) -> None:
        if self.path.split('?', 1)[0] == '/__meta':
            self._meta()
            return
        backend.touch()
        body = None
        length = self.headers.get('Content-Length')
        if length:
            try:
                body = self.rfile.read(int(length))
            except Exception:
                body = None
        try:
            backend.ensure()
        except Exception as exc:
            self._plain(503, str(exc))
            return

        conn = http.client.HTTPConnection('127.0.0.1', BACKEND_PORT, timeout=3600)
        try:
            headers = {}
            for key, value in self.headers.items():
                if key.lower() not in REQUEST_SKIP:
                    headers[key] = value
            headers['Host'] = f'127.0.0.1:{BACKEND_PORT}'
            conn.request(self.command, self.path, body=body, headers=headers)
            resp = conn.getresponse()
            self.send_response(resp.status)
            for key, value in resp.getheaders():
                if key.lower() not in HOP_BY_HOP:
                    self.send_header(key, value)

            content_length = resp.getheader('Content-Length')
            if content_length is None:
                payload = resp.read()
                self.send_header('Content-Length', str(len(payload)))
                self.send_header('Connection', 'close')
                self.end_headers()
                if self.command != 'HEAD':
                    self.wfile.write(payload)
            else:
                self.send_header('Content-Length', content_length)
                self.end_headers()
                if self.command != 'HEAD':
                    remaining = int(content_length)
                    while remaining > 0:
                        chunk = resp.read(min(65536, remaining))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass  # 用户取消下载
        except Exception as exc:
            try:
                self._plain(502, f'代理请求失败：{exc}')
            except Exception:
                pass
        finally:
            conn.close()

    do_GET = _proxy
    do_HEAD = _proxy
    do_POST = _proxy
    do_PUT = _proxy
    do_PATCH = _proxy
    do_DELETE = _proxy
    do_OPTIONS = _proxy


class WatchServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def main() -> None:
    threading.Thread(target=backend.monitor, name='idle-monitor', daemon=True).start()

    def on_signal(_signum, _frame) -> None:
        backend.stop()
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)

    httpd = WatchServer(('0.0.0.0', LISTEN_PORT), ProxyHandler)
    try:
        httpd.serve_forever()
    finally:
        httpd.server_close()
        backend.stop()


if __name__ == '__main__':
    main()
