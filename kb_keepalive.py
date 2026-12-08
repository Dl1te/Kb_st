from __future__ import annotations

"""
kb_keepalive.py — держит вкладку KB в фокусе и «шевелит» её раз в N секунд,
чтобы сервер не завершил сессию по неактивности.

Работает через CDP (websocket к Chrome), а не через Selenium-драйвер,
поэтому может спокойно работать в фоновом потоке параллельно с основным
сценарием.

Что делает на каждом «пинке»:
  * Page.bringToFront — активная вкладка KB;
  * лёгкий скролл вниз-вверх и mousemove — имитация активности;
  * fetch(location.href) с cookies — реальный запрос к серверу;
  * поднимает окно Chrome поверх остальных (Windows, SetForegroundWindow).

Публичный API:
    keepalive = start(port, interval=180, profile=..., logger=...)
    keepalive.poke()          # выполнить действие сейчас
    keepalive.stop()
"""

import ctypes
import json
import sys
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any, Callable

try:
    import websocket  # websocket-client (ставится вместе с Selenium)
except Exception:  # pragma: no cover
    websocket = None

DEFAULT_INTERVAL = 180.0  # 3 минуты

KEEPALIVE_JS = r"""
(() => {
  try {
    const x = window.scrollX, y = window.scrollY;
    window.scrollBy({top: 140, left: 0, behavior: 'smooth'});
    setTimeout(() => window.scrollTo({top: y, left: x, behavior: 'smooth'}), 600);
    document.dispatchEvent(new MouseEvent('mousemove', {
      bubbles: true,
      clientX: Math.round(window.innerWidth / 2),
      clientY: Math.round(window.innerHeight / 2)
    }));
  } catch (e) {}
  try {
    fetch(window.location.href, {
      credentials: 'include',
      cache: 'no-store'
    }).catch(() => {});
  } catch (e) {}
  return {url: window.location.href, title: document.title};
})()
"""


class KbKeepAlive:
    """Фоновый «сторож» вкладки KB."""

    def __init__(
        self,
        port: int,
        interval: float = DEFAULT_INTERVAL,
        logger: Callable[[str], None] | None = None,
        profile: str | Path | None = None,
        focus: bool = True,
    ) -> None:
        self.port = int(port)
        self.interval = max(20.0, float(interval))
        self.logger = logger
        self.profile = Path(profile) if profile else None
        self.focus = bool(focus)
        self.last_result: dict[str, Any] | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # ---------- Управление ----------

    def start(self) -> "KbKeepAlive":
        if self._thread is not None and self._thread.is_alive():
            return self
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, name="kb-keepalive", daemon=True
        )
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=5.0)

    def _run(self) -> None:
        self.poke()
        while not self._stop.wait(self.interval):
            self.poke()

    # ---------- Один «пинок» ----------

    def poke(self) -> bool:
        try:
            target = self._find_page()
            if target is None:
                return False
            self._cdp_poke(target)
            if self.focus:
                self._focus_window()
            return True
        except Exception as exc:
            self._log(f"не удалось: {type(exc).__name__}: {str(exc).splitlines()[0]}")
            return False

    def _log(self, message: str) -> None:
        if self.logger is not None:
            self.logger(message)
        else:
            print(f"[keepalive] {message}", flush=True)

    # ---------- CDP ----------

    def _targets(self) -> list[dict[str, Any]]:
        url = f"http://127.0.0.1:{self.port}/json"
        with urllib.request.urlopen(url, timeout=5) as response:
            data = json.loads(response.read().decode("utf-8", "replace"))
        return data if isinstance(data, list) else []

    def _find_page(self) -> dict[str, Any] | None:
        try:
            targets = self._targets()
        except Exception:
            return None
        pages = [t for t in targets if t.get("type") == "page"]
        for target in pages:
            if "kb.mob-edu.ru" in str(target.get("url") or ""):
                return target
        for target in pages:
            if str(target.get("url") or "").startswith("http"):
                return target
        return pages[0] if pages else None

    def _cdp_poke(self, target: dict[str, Any]) -> None:
        if websocket is None:
            return
        ws_url = target.get("webSocketDebuggerUrl")
        if not ws_url:
            return
        ws = websocket.create_connection(
            ws_url, timeout=8, suppress_origin=True
        )
        try:
            ws.send(json.dumps({"id": 1, "method": "Page.bringToFront"}))
            ws.send(json.dumps({
                "id": 2,
                "method": "Runtime.evaluate",
                "params": {"expression": KEEPALIVE_JS, "returnByValue": True},
            }))
            ws.settimeout(3)
            deadline = time.time() + 5
            while time.time() < deadline:
                try:
                    raw = ws.recv()
                except Exception:
                    break
                try:
                    message = json.loads(raw)
                except (TypeError, ValueError):
                    continue
                if message.get("id") == 2:
                    result = message.get("result") or {}
                    value = (result.get("result") or {}).get("value")
                    if isinstance(value, dict):
                        self.last_result = value
                    break
        finally:
            try:
                ws.close()
            except Exception:
                pass

    # ---------- Фокус окна (Windows) ----------

    def _focus_window(self) -> bool:
        if sys.platform != "win32":
            return False
        try:
            user32 = ctypes.windll.user32
        except Exception:
            return False

        pids: set[int] = set()
        if self.profile is not None:
            try:
                import kb_login

                pids = set(kb_login._profile_process_ids(self.profile))
            except Exception:
                pids = set()

        found: list[int] = []
        enum_proc = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

        def callback(hwnd, _lparam):
            try:
                if not user32.IsWindowVisible(hwnd):
                    return True
                pid = ctypes.c_ulong()
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                if pids and pid.value not in pids:
                    return True
                length = user32.GetWindowTextLengthW(hwnd)
                if length <= 0:
                    return True
                buf = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(hwnd, buf, length + 1)
                title = buf.value
                if not pids:
                    low = title.lower()
                    if not any(
                        hint in low
                        for hint in ("мэо", "kb.mob-edu", "конференции")
                    ):
                        return True
                found.append(hwnd)
            except Exception:
                pass
            return True

        try:
            user32.EnumWindows(enum_proc(callback), 0)
        except Exception:
            return False

        if not found:
            return False

        hwnd = found[0]
        try:
            user32.AllowSetForegroundWindow(-1)  # ASFW_ANY
            user32.ShowWindow(hwnd, 9)           # SW_RESTORE
            user32.BringWindowToTop(hwnd)
            user32.SetForegroundWindow(hwnd)

            # Кратковременно поверх всех и обратно — помогает с фокусом.
            hwnd_topmost = -1
            hwnd_notopmost = -2
            flags = 0x0001 | 0x0002 | 0x0040  # NOSIZE | NOMOVE | SHOWWINDOW
            user32.SetWindowPos(hwnd, hwnd_topmost, 0, 0, 0, 0, flags)
            user32.SetWindowPos(hwnd, hwnd_notopmost, 0, 0, 0, 0, flags)
            user32.SetForegroundWindow(hwnd)
        except Exception:
            return False
        return True


def start(
    port: int,
    interval: float = DEFAULT_INTERVAL,
    logger: Callable[[str], None] | None = None,
    profile: str | Path | None = None,
    focus: bool = True,
) -> KbKeepAlive:
    """Создаёт и сразу запускает фоновый сторож."""
    return KbKeepAlive(
        port=port, interval=interval, logger=logger, profile=profile, focus=focus
    ).start()
