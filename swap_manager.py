#!/usr/bin/env python3
"""スワップマネージャー (xyz.enoki.swapmanager).

Ubuntu 向け。現在のスワップ（容量・使用量・種類）を表示し、
オフ / 500MB / 1GB / 2GB / 4GB から選んで /swapfile を作り直す
（オフでは swapoff し、fstab の行とファイル自体を削除する）。

画面は Web（HTML/CSS/JS, web/ 以下）で、127.0.0.1 だけで待ち受ける
小さな HTTP サーバーから配信し、Qt WebEngine の独立ウィンドウで表示する。
PyQt6 WebEngine が無い環境では既定のブラウザで開く。
実際の変更は pkexec 経由の特権ヘルパー (swap_helper.py) が行う。

開発用: --dry-run（または SWAP_MANAGER_DRY_RUN=1）で起動すると、適用時に
pkexec を使わずヘルパーの --dry-run（計画表示のみ）を実行する。
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import secrets
import subprocess
import sys
import threading
import time
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from swap_common import (  # noqa: E402
    APP_ID,
    APP_NAME,
    HELPER_INSTALLED_PATH,
    MIB,
    SIZE_OPTIONS,
    SWAPFILE_PATH,
    classify_state,
    read_meminfo,
    read_swaps,
)

VERSION = "1.0.0"
CLI_NAME = "swap-manager"

_HERE = Path(os.path.dirname(os.path.abspath(__file__)))
WEB_DIR = Path(
    os.environ.get("SWAP_MANAGER_WEB_DIR")
    or (_HERE / "web" if (_HERE / "web").is_dir() else "/usr/share/swap-manager/web")
)
THEMES = ("system", "light", "dark")

MIME = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
}


# ------------------------------------------------------------- helper
def helper_command(size_mib: int, dry_run: bool) -> list[str]:
    """Command line that runs the privileged helper for `size_mib`."""
    override = os.environ.get("SWAP_MANAGER_HELPER")
    local_helper = str(_HERE / "swap_helper.py")
    if override:
        base = [override]
    elif os.path.isfile(HELPER_INSTALLED_PATH):
        base = [HELPER_INSTALLED_PATH]
    elif os.path.isfile(local_helper):
        base = [sys.executable, local_helper]
    else:  # pragma: no cover - broken install
        base = [HELPER_INSTALLED_PATH]
    args = ["--size-mib", str(size_mib)]
    if dry_run:
        # No privilege needed: the helper only prints its plan.
        return base + args + ["--dry-run"]
    if base[0] == sys.executable:
        # Development checkout: no polkit policy for this path, so let
        # pkexec run python3 with the helper script.
        return ["pkexec", sys.executable, local_helper] + args
    return ["pkexec", base[0]] + args


def status_dict() -> dict:
    entries = read_swaps()
    state = classify_state(entries)
    mem = read_meminfo()
    managed = state["managed_swapfile"]
    return {
        "app_id": APP_ID,
        "swapfile": SWAPFILE_PATH,
        "entries": [e.to_dict() for e in entries],
        "total_size_bytes": state["total_size_bytes"],
        "total_used_bytes": state["total_used_bytes"],
        "partition_only": state["partition_only"],
        "has_partition": state["has_partition"],
        "blocked_by_partition": state["blocked_by_partition"],
        "can_apply": state["can_apply"],
        "can_turn_off": state["can_turn_off"],
        "swapfile_exists": os.path.lexists(SWAPFILE_PATH),
        "managed_size_bytes": managed.size_bytes if managed else None,
        "other_swapfiles": [e.path for e in state["other_swapfiles"]],
        "memory": {
            "total_bytes": mem.get("MemTotal", 0),
            "available_bytes": mem.get("MemAvailable", mem.get("MemFree", 0)),
        },
    }


def parse_helper_output(code: int, stdout: str, stderr: str) -> dict:
    """Turn the helper's exit code and output into a result for the UI."""
    result = None
    for line in reversed(stdout.strip().splitlines()):
        try:
            result = json.loads(line)
            break
        except (ValueError, TypeError):
            continue
    if not isinstance(result, dict):
        result = None
    if code in (126, 127) and not (result and result.get("ok")):
        # pkexec: 126 = not authorized / dialog dismissed, 127 = error.
        return {"ok": False, "cancelled": True,
                "error": "管理者認証がキャンセルされたため、変更しませんでした。"}
    if result and result.get("ok"):
        return result
    if result and result.get("error"):
        error = result["error"]
    elif stderr.strip():
        error = stderr.strip().splitlines()[-1]
    else:
        error = f"ヘルパーが終了コード {code} で失敗しました。"
    out = dict(result or {})
    out.update({"ok": False, "error": error})
    return out


# ------------------------------------------------------------ settings
def settings_path() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    return Path(base) / CLI_NAME / "settings.json"


def load_settings() -> dict:
    try:
        data = json.loads(settings_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    if data.get("theme") not in THEMES:
        data["theme"] = "system"
    return data


def save_settings(data: dict) -> None:
    path = settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


# ----------------------------------------------------------------- job
class Job:
    """特権ヘルパーを 1 本だけ走らせ、結果を保持する。"""

    def __init__(self, dry_run: bool):
        self.dry_run = dry_run
        self.lock = threading.Lock()
        self.running = False
        self.seq = 0
        self.result = None
        self.size_mib = None

    def start(self, size_mib: int) -> bool:
        with self.lock:
            if self.running:
                return False
            self.running = True
            self.seq += 1
            self.result = None
            self.size_mib = size_mib
        threading.Thread(target=self._run, args=(size_mib,), daemon=True).start()
        return True

    def _run(self, size_mib: int):
        command = helper_command(size_mib, self.dry_run)
        try:
            proc = subprocess.run(command, capture_output=True, text=True, timeout=900)
            code, stdout, stderr = proc.returncode, proc.stdout, proc.stderr
        except FileNotFoundError:
            code, stdout, stderr = -1, "", "pkexec が見つかりません（policykit-1 が必要です）"
        except subprocess.TimeoutExpired:
            code, stdout, stderr = -1, "", "ヘルパーがタイムアウトしました"
        result = parse_helper_output(code, stdout, stderr)
        with self.lock:
            self.result = result
            self.running = False

    def snapshot(self) -> dict:
        with self.lock:
            return {
                "running": self.running,
                "seq": self.seq,
                "size_mib": self.size_mib,
                "result": self.result,
            }


# -------------------------------------------------------------- server
class Handler(BaseHTTPRequestHandler):
    server_version = "SwapManager/" + VERSION
    token = ""
    port = 0
    job: Job = None  # type: ignore[assignment]
    last_ping = time.monotonic()

    def log_message(self, fmt, *args):
        if os.environ.get("SWAP_MANAGER_DEBUG"):
            sys.stderr.write("[http] " + fmt % args + "\n")

    def _host_ok(self) -> bool:
        host = self.headers.get("Host", "")
        return host in (f"127.0.0.1:{self.port}", f"localhost:{self.port}")

    def _token_ok(self, query) -> bool:
        t = self.headers.get("X-Swap-Token") or query.get("token", [""])[0]
        return secrets.compare_digest(t, self.token)

    def _send(self, code, body=b"", ctype="application/json; charset=utf-8"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _json(self, code, obj):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode())

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0 or n > 65536:
            return {}
        try:
            data = json.loads(self.rfile.read(n))
        except (ValueError, UnicodeDecodeError):
            return {}
        return data if isinstance(data, dict) else {}

    def do_GET(self):
        if not self._host_ok():
            return self._send(HTTPStatus.FORBIDDEN)
        u = urlparse(self.path)
        q = parse_qs(u.query)
        if u.path.startswith("/api/"):
            if not self._token_ok(q):
                return self._send(HTTPStatus.FORBIDDEN)
            Handler.last_ping = time.monotonic()
            if u.path == "/api/status":
                st = status_dict()
                st["app"] = {"name": APP_NAME, "version": VERSION, "dry_run": self.job.dry_run}
                st["options"] = [
                    {"label": label, "size_mib": size // MIB, "recommended": "推奨" in label}
                    for label, size in SIZE_OPTIONS
                ]
                st["theme"] = load_settings()["theme"]
                st["job"] = self.job.snapshot()
                return self._json(200, st)
            if u.path == "/api/job":
                return self._json(200, self.job.snapshot())
            return self._send(HTTPStatus.NOT_FOUND)
        return self._static(u.path)

    def do_POST(self):
        if not self._host_ok():
            return self._send(HTTPStatus.FORBIDDEN)
        u = urlparse(self.path)
        if not self._token_ok(parse_qs(u.query)):
            return self._send(HTTPStatus.FORBIDDEN)
        body = self._body()
        if u.path == "/api/apply":
            allowed = {size // MIB for _label, size in SIZE_OPTIONS}
            size_mib = body.get("size_mib")
            if not isinstance(size_mib, int) or isinstance(size_mib, bool) or size_mib not in allowed:
                return self._json(400, {"error": "unknown size"})
            if not self.job.start(size_mib):
                return self._json(409, {"error": "busy"})
            return self._json(202, {"ok": True})
        if u.path == "/api/theme":
            theme = body.get("theme")
            if theme not in THEMES:
                return self._json(400, {"error": "unknown theme"})
            data = load_settings()
            data["theme"] = theme
            try:
                save_settings(data)
            except OSError as exc:
                return self._json(500, {"error": str(exc)})
            return self._json(200, {"ok": True, "theme": theme})
        if u.path == "/api/quit":
            if self.job.snapshot()["running"]:
                return self._json(409, {"error": "busy"})
            self._json(200, {"ok": True})
            threading.Thread(target=request_quit, daemon=True).start()
            return None
        return self._send(HTTPStatus.NOT_FOUND)

    def _static(self, path):
        if path in ("", "/"):
            path = "/index.html"
        root = WEB_DIR.resolve()
        target = (root / path.lstrip("/")).resolve()
        if root not in target.parents or not target.is_file():
            return self._send(HTTPStatus.NOT_FOUND)
        data = target.read_bytes()
        if target.name == "index.html":
            # 画面が一瞬違う色で光らないよう、保存済みのテーマを最初から埋め込む
            theme = load_settings()["theme"]
            data = data.replace(b'data-theme="system"', f'data-theme="{theme}"'.encode())
        return self._send(200, data, MIME.get(target.suffix, "application/octet-stream"))


# ----------------------------------------------------------- lifecycle
_quit_hooks: list = []


def request_quit():
    for hook in _quit_hooks:
        try:
            hook()
        except Exception:  # noqa: BLE001
            pass
    time.sleep(0.2)
    os._exit(0)


def single_instance_lock():
    rundir = os.environ.get("XDG_RUNTIME_DIR") or "/tmp"
    path = os.path.join(rundir, f"{CLI_NAME}.lock")
    fh = open(path, "w")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        return None
    return fh


def start_server(port: int, dry_run: bool):
    Handler.token = secrets.token_urlsafe(24)
    Handler.job = Job(dry_run)
    httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    httpd.daemon_threads = True
    Handler.port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, f"http://127.0.0.1:{Handler.port}/?token={Handler.token}"


def run_qt(url: str, dry_run: bool) -> int:
    from PyQt6.QtCore import QUrl
    from PyQt6.QtGui import QColor, QIcon
    from PyQt6.QtWebEngineCore import QWebEnginePage
    from PyQt6.QtWebEngineWidgets import QWebEngineView
    from PyQt6.QtWidgets import QApplication, QMainWindow, QMessageBox

    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    app.setDesktopFileName(APP_ID)
    app.setWindowIcon(QIcon.fromTheme(APP_ID))

    class Window(QMainWindow):
        def closeEvent(self, ev):
            if Handler.job.snapshot()["running"]:
                QMessageBox.warning(
                    self, APP_NAME,
                    "スワップの変更中です。\n途中で止めないよう、完了までお待ちください。",
                )
                ev.ignore()
                return
            ev.accept()

    class Page(QWebEnginePage):
        def acceptNavigationRequest(self, qurl, nav_type, is_main):
            # 外部リンクは既定のブラウザで開く
            if qurl.host() not in ("127.0.0.1", "localhost"):
                webbrowser.open(qurl.toString())
                return False
            return super().acceptNavigationRequest(qurl, nav_type, is_main)

    win = Window()
    win.setWindowTitle(APP_NAME + ("（ドライラン）" if dry_run else ""))
    win.resize(760, 820)
    view = QWebEngineView(win)
    page = Page(view)
    page.setBackgroundColor(QColor("#101614" if load_settings()["theme"] == "dark" else "#eef3f1"))
    view.setPage(page)
    view.setUrl(QUrl(url))
    win.setCentralWidget(view)
    win.show()
    _quit_hooks.append(app.quit)
    return app.exec()


def run_browser(url: str) -> int:
    """Qt WebEngine が無い環境向け: 既定ブラウザで開き、画面が閉じられたら終了する。"""
    print(f"ブラウザで開きます: {url}", flush=True)
    webbrowser.open(url)
    while True:
        time.sleep(5)
        idle = time.monotonic() - Handler.last_ping
        if idle > 30 and not Handler.job.snapshot()["running"]:
            return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog=CLI_NAME, description=f"{APP_NAME} ({APP_ID})")
    parser.add_argument("--check", action="store_true",
                        help="画面を開かず、現在のスワップ状態をJSONで表示する")
    parser.add_argument("--dry-run", action="store_true",
                        help="適用時に実際には変更せず、実行計画だけ表示する")
    parser.add_argument("--browser", action="store_true",
                        help="専用ウィンドウではなく、既定のブラウザで開く")
    parser.add_argument("--server-only", action="store_true",
                        help="サーバーだけ起動してURLを表示する（開発用）")
    parser.add_argument("--port", type=int, default=0, help="待ち受けポート（既定: 自動）")
    parser.add_argument("--version", action="version", version=f"{APP_NAME} {VERSION}")
    args = parser.parse_args(argv)

    if args.check:
        print(json.dumps(status_dict(), ensure_ascii=False, indent=2))
        return 0

    dry_run = args.dry_run or os.environ.get("SWAP_MANAGER_DRY_RUN") == "1"

    lock = single_instance_lock()
    if lock is None:
        print("すでに起動しています。", file=sys.stderr)
        return 1

    _, url = start_server(args.port, dry_run)

    if args.server_only:
        print(url, flush=True)
        try:
            while True:
                time.sleep(3600)
        except KeyboardInterrupt:
            return 0
    if args.browser:
        return run_browser(url)
    try:
        return run_qt(url, dry_run)
    except ImportError:
        print("PyQt6 WebEngine が見つからないため、ブラウザで開きます。", file=sys.stderr)
        return run_browser(url)


if __name__ == "__main__":
    raise SystemExit(main())
