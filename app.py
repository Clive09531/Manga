from __future__ import annotations

import argparse
import socket
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path
from typing import Any

import uvicorn

from backend.config import BASE_DIR
from backend.exporter import export_anki_csv, export_anki_zip, export_markdown
from backend.server import create_app


DEFAULT_PORT = 18765


def _find_free_port(preferred: int = DEFAULT_PORT) -> int:
    if preferred > 0:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind(("127.0.0.1", preferred))
                return preferred
            except OSError:
                pass
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _wait_for_server(url: str, timeout: float = 10.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"{url}/api/health", timeout=0.5) as resp:
                if resp.status == 200:
                    return
        except Exception:
            time.sleep(0.1)
    raise RuntimeError("本機後端伺服器啟動逾時。")


class DesktopBridge:
    """Native macOS dialog bridge exposed to JS via window.pywebview.api."""

    def __init__(self, fastapi_app: Any) -> None:
        self._app = fastapi_app
        self.window: Any = None

    def pick_manga_file(self) -> str | None:
        import webview

        if not self.window:
            return None
        file_types = ("漫畫檔案 (*.pdf;*.cbz;*.zip)", "所有檔案 (*.*)")
        result = self.window.create_file_dialog(
            webview.FileDialog.OPEN,
            directory=str(BASE_DIR.parent),
            allow_multiple=False,
            file_types=file_types,
        )
        if result and len(result) > 0:
            return str(result[0])
        return None

    def pick_manga_folder(self) -> str | None:
        import webview

        if not self.window:
            return None
        result = self.window.create_file_dialog(
            webview.FileDialog.FOLDER,
            directory=str(BASE_DIR.parent),
        )
        if result and len(result) > 0:
            return str(result[0])
        return None

    def save_export_file(
        self, export_format: str, book_hash: str = "", item_type: str = ""
    ) -> dict[str, Any]:
        import webview

        if not self.window:
            return {"saved": False, "message": "視窗尚未就緒"}

        default_names = {
            "anki_csv": ("manga_notebook_anki.csv", ("CSV 檔案 (*.csv)",)),
            "anki_zip": ("manga_notebook_anki_media.zip", ("ZIP 壓縮檔 (*.zip)",)),
            "markdown": ("manga_notebook.md", ("Markdown 檔案 (*.md)",)),
        }
        if export_format not in default_names:
            return {"saved": False, "message": f"不支援的匯出格式：{export_format}"}

        filename, file_types = default_names[export_format]
        save_path = self.window.create_file_dialog(
            webview.FileDialog.SAVE,
            directory=str(Path.home() / "Desktop"),
            save_filename=filename,
            file_types=file_types,
        )
        if not save_path:
            return {"saved": False, "cancelled": True}

        target = Path(save_path[0] if isinstance(save_path, (list, tuple)) else save_path)
        items = self._app.state.db.list_notebook_items(
            item_type=item_type, book_hash=book_hash
        )
        if export_format == "anki_csv":
            target.write_bytes(export_anki_csv(items, include_image_tag=False))
        elif export_format == "anki_zip":
            target.write_bytes(export_anki_zip(items, self._app.state.crops_dir))
        else:
            target.write_text(export_markdown(items), encoding="utf-8")

        return {"saved": True, "path": str(target), "count": len(items)}


def main() -> None:
    parser = argparse.ArgumentParser(description="日文漫畫即時文法翻譯閱讀器")
    parser.add_argument("--web", action="store_true", help="改以系統預設瀏覽器開啟（除錯模式）")
    parser.add_argument("--headless", action="store_true", help="僅啟動背景服務供 Chrome 擴充功能連線（不開桌面視窗）")
    parser.add_argument("--port", type=int, default=0, help="指定本機連接埠（預設優先使用 18765）")
    parser.add_argument("--open", dest="open_path", default="", help="啟動時自動開啟的漫畫檔案或資料夾路徑")
    args = parser.parse_args()

    port = args.port or _find_free_port(DEFAULT_PORT)
    fastapi_app = create_app()

    config = uvicorn.Config(
        fastapi_app,
        host="127.0.0.1",
        port=port,
        log_level="warning",
    )
    server = uvicorn.Server(config)
    server_thread = threading.Thread(target=server.run, name="fastapi-server", daemon=True)
    server_thread.start()

    base_url = f"http://127.0.0.1:{port}"
    _wait_for_server(base_url)

    query = ""
    if args.open_path:
        from urllib.parse import quote

        resolved = str(Path(args.open_path).expanduser().resolve())
        query = f"?open={quote(resolved)}"

    target_url = f"{base_url}/{query}"

    if args.headless:
        print(f"日文漫畫伴讀背景服務已啟動：{base_url}（可供 Chrome 擴充功能連線，按 Ctrl+C 結束）")
        try:
            while server_thread.is_alive():
                time.sleep(0.5)
        except KeyboardInterrupt:
            pass
    elif args.web:
        print(f"日文漫畫閱讀器已啟動：{target_url}")
        webbrowser.open(target_url)
        try:
            while server_thread.is_alive():
                time.sleep(0.5)
        except KeyboardInterrupt:
            pass
    else:
        import webview

        bridge = DesktopBridge(fastapi_app)
        window = webview.create_window(
            title="日文漫畫即時文法翻譯閱讀器",
            url=target_url,
            width=1440,
            height=920,
            min_size=(1024, 680),
            resizable=True,
            js_api=bridge,
        )
        bridge.window = window
        webview.start(debug=False)

    if hasattr(fastapi_app.state, "web_companion"):
        fastapi_app.state.web_companion.shutdown()
    fastapi_app.state.coordinator.shutdown()
    server.should_exit = True


if __name__ == "__main__":
    main()
