"""kb_watch.py — постоянный «сторож» вкладки KB.

Держит уже открытую страницу kb.mob-edu.ru в фокусе и раз в N секунд
имитирует активность (скролл, mousemove, запрос к серверу), чтобы сессия
не завершалась по неактивности.

Отличие от встроенного keep-alive в kb_main.py / kb_login.py:
этот скрипт можно запустить отдельно и оставить в фоне — он подключается
к уже работающему Chrome по debug-порту и не мешает основному сценарию.

Запуск:
    python kb_watch.py                # порт из kb_config.json, интервал 180 с
    python kb_watch.py --port 9222
    python kb_watch.py --interval 120
    python kb_watch.py --no-focus     # не поднимать окно, только активность

Остановка: Ctrl+C.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.request
from pathlib import Path

import kb_keepalive
import kb_login

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = Path(
    os.environ.get("KB_CONFIG") or (ROOT / "kb_config.json")
).expanduser()

PORT_SCAN_LIMIT = 30


def log(message: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] [watch] {message}", flush=True)


def _port_alive(port: int) -> bool:
    try:
        with urllib.request.urlopen(
            f"http://127.0.0.1:{port}/json/version", timeout=1.5
        ):
            return True
    except Exception:
        return False


def _page_url(port: int) -> str | None:
    try:
        with urllib.request.urlopen(
            f"http://127.0.0.1:{port}/json", timeout=2.5
        ) as response:
            targets = json.loads(response.read().decode("utf-8", "replace"))
    except Exception:
        return None
    if not isinstance(targets, list):
        return None
    pages = [t for t in targets if t.get("type") == "page"]
    for target in pages:
        url = str(target.get("url") or "")
        if "kb.mob-edu.ru" in url:
            return url
    return pages[0].get("url") if pages else None


def find_kb_port(preferred: int) -> int | None:
    """Ищет debug-порт, на котором открыт KB."""
    candidates = [preferred] + [
        preferred + offset for offset in range(1, PORT_SCAN_LIMIT)
    ]
    fallback: int | None = None
    for port in candidates:
        if not _port_alive(port):
            continue
        url = _page_url(port)
        if url and "kb.mob-edu.ru" in url:
            return port
        if fallback is None:
            fallback = port
    return fallback


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    parser = argparse.ArgumentParser(description="Keep-alive вкладки KB")
    parser.add_argument("--port", type=int, default=0, help="debug-порт Chrome")
    parser.add_argument("--interval", type=float, default=0, help="секунды между действиями")
    parser.add_argument("--no-focus", action="store_true", help="не поднимать окно")
    parser.add_argument("--once", action="store_true", help="выполнить один раз и выйти")
    args = parser.parse_args()

    try:
        cfg = kb_login.load_config(CONFIG_PATH)
    except SystemExit as exc:
        log(str(exc))
        return 1

    interval = args.interval or float(cfg.get("keepalive_interval") or 180.0)
    focus = (not args.no_focus) and bool(cfg.get("keepalive_focus", True))
    preferred = args.port or int(cfg.get("debug_port_base") or 9222)

    port = find_kb_port(preferred)
    if port is None:
        log("Chrome с KB не найден.")
        log("Сначала запустите kb_login.py или kb_main.py (keep_open=true).")
        return 1

    # Профиль нужен, чтобы находить окно Chrome для поднятия на передний план.
    profile = None
    try:
        accounts = kb_login.parse_accounts(cfg)
        if accounts:
            profile = kb_login.resolve_profile_path(cfg, accounts[0].profile.name)
    except Exception:
        profile = None

    log(f"Подключен к Chrome на порту {port}.")
    log(
        f"Интервал: {interval:.0f} сек. "
        f"Фокус окна: {'да' if focus else 'нет'}."
    )
    if args.once:
        keepalive = kb_keepalive.KbKeepAlive(
            port, interval=interval, profile=profile, focus=focus,
            logger=log,
        )
        ok = keepalive.poke()
        log(f"Один цикл: {'OK' if ok else 'ошибка'}; {keepalive.last_result}")
        return 0 if ok else 1

    keepalive = kb_keepalive.start(
        port,
        interval=interval,
        logger=log,
        profile=profile,
        focus=focus,
    )
    log("Сторож запущен. Ctrl+C — остановить.")
    try:
        while True:
            time.sleep(1.0)
    except KeyboardInterrupt:
        print()
        log("Остановка по Ctrl+C.")
    finally:
        keepalive.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
