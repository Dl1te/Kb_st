from __future__ import annotations

"""
kb_login.py — вход на https://kb.mob-edu.ru/ + поиск ВСЕХ занятий.

Chrome запускается ОТДЕЛЬНЫМ процессом (subprocess.Popen с DETACHED_PROCESS),
Selenium подключается через --remote-debugging-port. Закрытие Python/скрипта
НЕ закрывает Chrome.

После успешного входа собираются ВСЕ карточки занятий (ConferenceBase_root)
с пометкой статуса: active / finished / unknown, и с временем start–end.

Keep-alive: раз в keepalive_interval секунд (по умолчанию 180) вкладка KB
получает действие (скролл, mousemove, запрос к серверу) и фокус окна,
чтобы сессия не завершалась. При keep_open=true скрипт остаётся в режиме
сторожа до Ctrl+C.

Запуск:
    python kb_login.py
"""

import json
import os
import random
import re
import socket
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from selenium import webdriver
from selenium.common.exceptions import (
    ElementClickInterceptedException,
    WebDriverException,
)
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.common.action_chains import ActionChains
from selenium.webdriver.common.by import By

try:
    import kb_conferences
except Exception:
    kb_conferences = None

import kb_keepalive

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = Path(
    os.environ.get("KB_CONFIG") or (ROOT / "kb_config.json")
).expanduser()
CACHE_NAME = ".kb_cookies.json"

USERNAME_SELECTOR = 'input[name="username"]'
PASSWORD_SELECTOR = 'input[name="password"]'

SUBMIT_SELECTORS = (
    'button[type="submit"]',
    'input[type="submit"]',
    'form button',
)

LOGGED_IN_URL_MARKERS = ("/home", "/dashboard", "/courses", "/library", "/profile")

PRINT_LOCK = threading.Lock()


def log(name: str, message: str) -> None:
    with PRINT_LOCK:
        print(f"[{time.strftime('%H:%M:%S')}] [{name}] {message}", flush=True)


@dataclass
class Account:
    name: str
    username: str
    password: str
    profile: Path
    debug_port: int = 0


DEFAULTS = {
    "kb_url": "https://kb.mob-edu.ru/",
    "headless": False,
    "humanize": True,
    "typing_delay": 0.055,
    "typing_jitter": 0.04,
    "action_pause_min": 0.15,
    "action_pause_max": 0.5,
    "start_timeout": 120,
    "login_timeout": 120,
    "page_load_timeout": 90,
    "keep_open": True,
    "window_mode": "half",
    "browser_binary": "",
    "driver_path": "",
    "profiles_dir": "%LOCALAPPDATA%/LeaderIdMultiLogin/profiles",
    "debug_port_base": 9222,
    "find_conferences": True,
    "conferences_timeout": 15.0,
}


class SessionLost(RuntimeError):
    pass


# ---------- Утилиты ----------

def free_port(start: int = 9222) -> int:
    port = start
    while port < start + 200:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", port))
                return port
            except OSError:
                port += 1
    raise RuntimeError("Не удалось найти свободный порт для remote-debugging")


def _profile_process_ids(profile: Path) -> list[int]:
    if os.name != "nt":
        return []
    script = (
        "$p = $env:MX_PROFILE; "
        "Get-CimInstance Win32_Process -Filter \"Name='chrome.exe'\" | "
        "Where-Object { $_.CommandLine -and "
        "$_.CommandLine.IndexOf($p, [System.StringComparison]::OrdinalIgnoreCase) -ge 0 } | "
        "Select-Object -ExpandProperty ProcessId"
    )
    try:
        completed = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True, text=True, timeout=25,
            env={**os.environ, "MX_PROFILE": str(profile)},
        )
    except Exception:
        return []
    pids: list[int] = []
    for token in completed.stdout.split():
        try:
            pids.append(int(token))
        except ValueError:
            continue
    return pids


def _remove_stale_profile_files(profile: Path) -> None:
    for name in (
        "DevToolsActivePort", "SingletonLock", "SingletonCookie",
        "SingletonSocket", "lockfile",
    ):
        try:
            (profile / name).unlink()
        except OSError:
            pass


def prepare_profile(account: Account) -> None:
    account.profile.mkdir(parents=True, exist_ok=True)
    pids = _profile_process_ids(account.profile)
    if pids:
        log(account.name, f"Закрываю прошлые процессы Chrome этого профиля: {len(pids)}.")
        for pid in pids:
            try:
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(pid)],
                    capture_output=True, timeout=15,
                )
            except Exception:
                pass
        deadline = time.time() + 6.0
        while time.time() < deadline and _profile_process_ids(account.profile):
            time.sleep(0.3)
    _remove_stale_profile_files(account.profile)


def find_chrome_binary(cfg: dict) -> str:
    custom = str(cfg.get("browser_binary") or "").strip()
    if custom:
        p = Path(os.path.expandvars(os.path.expanduser(custom)))
        if p.is_file():
            return str(p)
        log("chrome", f"browser_binary из конфига не найден: {p}")

    if os.name == "nt":
        candidates = [
            Path(os.environ.get("PROGRAMFILES", "")) / "Google/Chrome/Application/chrome.exe",
            Path(os.environ.get("PROGRAMFILES(X86)", "")) / "Google/Chrome/Application/chrome.exe",
            Path(os.environ.get("LOCALAPPDATA", "")) / "Google/Chrome/Application/chrome.exe",
        ]
    elif sys.platform == "darwin":
        candidates = [Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")]
    else:
        candidates = [Path("/usr/bin/google-chrome"), Path("/usr/bin/chromium")]

    for c in candidates:
        if c and c.is_file():
            return str(c)
    raise SystemExit("Не найден chrome.exe. Укажите browser_binary в kb_config.json.")


# ---------- Запуск Chrome отдельным процессом ----------

def start_chrome_detached(
    account: Account, cfg: dict, chrome_binary: str, debug_port: int
) -> None:
    args = [
        chrome_binary,
        f"--user-data-dir={account.profile}",
        "--profile-directory=Default",
        f"--remote-debugging-port={debug_port}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-notifications",
        "--disable-popup-blocking",
        "--disable-infobars",
        "--disable-session-crashed-bubble",
        "--hide-crash-restore-bubble",
        "--disable-backgrounding-occluded-windows",
        "--disable-renderer-backgrounding",
        "--lang=ru-RU",
        "--window-position=0,0",
    ]
    if cfg.get("headless"):
        args.append("--headless=new")

    creationflags = 0
    if os.name == "nt":
        creationflags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP

    subprocess.Popen(
        args, close_fds=True,
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        creationflags=creationflags,
        start_new_session=(os.name != "nt"),
    )
    log(account.name, f"Chrome запущен отдельным процессом (debug port {debug_port}).")


def wait_debug_port(port: int, timeout: float = 30.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                return
        except OSError:
            time.sleep(0.3)
    raise SessionLost(f"Chrome не открыл debug-порт {port} за {timeout} сек.")


def attach_driver(
    account: Account, cfg: dict, chrome_binary: str, debug_port: int
) -> webdriver.Chrome:
    options = Options()
    options.binary_location = chrome_binary
    options.add_argument(f"--user-data-dir={account.profile}")
    options.add_argument("--profile-directory=Default")
    options.add_experimental_option("debuggerAddress", f"127.0.0.1:{debug_port}")
    driver = webdriver.Chrome(options=options)
    driver.set_page_load_timeout(int(cfg.get("page_load_timeout") or 90))
    return driver


# ---------- Окно ----------

def set_window_mode(driver: webdriver.Chrome, mode: str = "half") -> None:
    mode = (mode or "half").strip().lower()
    if mode == "full":
        try:
            driver.maximize_window()
        except WebDriverException:
            pass
        return
    try:
        width = int(driver.execute_script("return window.screen.availWidth;"))
        height = int(driver.execute_script("return window.screen.availHeight;"))
    except WebDriverException:
        width, height = 1920, 1080
    if width <= 0:
        width = 1920
    if height <= 0:
        height = 1080
    half_w = width // 2
    x = 0 if mode != "right" else width // 2
    try:
        driver.set_window_rect(x=x, y=0, width=half_w, height=height)
        return
    except WebDriverException:
        pass
    try:
        driver.set_window_size(half_w, height)
        driver.set_window_position(x, 0)
    except WebDriverException:
        pass


# ---------- Человекоподобные действия ----------

def _human_enabled(cfg: dict | None) -> bool:
    return bool((cfg or {}).get("humanize", True))


def human_pause(cfg, low_key, high_key, default_low, default_high) -> None:
    if not _human_enabled(cfg):
        return
    raw_low = (cfg or {}).get(low_key, default_low)
    raw_high = (cfg or {}).get(high_key, default_high)
    try:
        low = float(raw_low)
        high = float(raw_high)
    except (TypeError, ValueError):
        low, high = default_low, default_high
    if high < low:
        low, high = high, low
    if high <= 0:
        return
    time.sleep(random.uniform(max(0.0, low), high))


def human_click(driver, element, cfg=None, *, scroll=True) -> None:
    if scroll:
        try:
            driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", element)
        except WebDriverException:
            pass
    if not _human_enabled(cfg):
        try:
            element.click()
        except WebDriverException:
            driver.execute_script("arguments[0].click();", element)
        return
    human_pause(cfg, "action_pause_min", "action_pause_max", 0.15, 0.5)
    try:
        actions = ActionChains(driver)
        actions.move_to_element(element)
        actions.pause(random.uniform(0.05, 0.18))
        actions.click()
        actions.perform()
    except WebDriverException:
        try:
            element.click()
        except WebDriverException:
            driver.execute_script("arguments[0].click();", element)
    human_pause(cfg, "action_pause_min", "action_pause_max", 0.15, 0.5)


def human_type(driver, element, text: str, cfg=None) -> None:
    if not _human_enabled(cfg):
        element.send_keys(text)
        return
    try:
        base = float((cfg or {}).get("typing_delay", 0.055))
    except (TypeError, ValueError):
        base = 0.055
    try:
        jitter = abs(float((cfg or {}).get("typing_jitter", 0.04)))
    except (TypeError, ValueError):
        jitter = 0.04
    for index, char in enumerate(text):
        element.send_keys(char)
        delay = base + random.uniform(-jitter, jitter)
        if random.random() < 0.035:
            delay += random.uniform(0.12, 0.3)
        time.sleep(max(0.005, delay))
        if index and index % random.randint(7, 12) == 0:
            time.sleep(random.uniform(0.08, 0.22))


# ---------- Куки ----------

def export_session_cookies(driver, account: Account, *, quiet=False) -> int:
    try:
        raw = driver.get_cookies()
    except WebDriverException:
        return 0
    cookies = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        domain = str(item.get("domain") or "").strip()
        if not name or not domain:
            continue
        try:
            expiry = int(float(item.get("expiry") or 0))
        except (TypeError, ValueError):
            expiry = 0
        cookies.append({
            "name": name, "value": str(item.get("value") or ""),
            "domain": domain, "path": str(item.get("path") or "/"),
            "expiry": expiry, "secure": bool(item.get("secure", False)),
            "httpOnly": bool(item.get("httpOnly", False)),
        })
    if not cookies:
        return 0
    try:
        account.profile.mkdir(parents=True, exist_ok=True)
        path = account.profile / CACHE_NAME
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(
            json.dumps({"saved_at": time.time(), "cookies": cookies},
                       ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        tmp.replace(path)
    except Exception as exc:
        log(account.name, f"Не удалось сохранить сессию: {exc}")
        return 0
    if not quiet:
        log(account.name, f"Сессия сохранена ({len(cookies)} куки).")
    return len(cookies)


# ---------- Конфиг ----------

def load_config(path: Path) -> dict:
    if not path.is_file():
        raise SystemExit(f"Не найден конфиг: {path}")
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as exc:
        raise SystemExit(f"Ошибка в kb_config.json: {exc}") from exc
    if not isinstance(raw, dict):
        raise SystemExit("kb_config.json должен содержать объект JSON.")
    cfg = {**DEFAULTS, **raw}
    kb = raw.get("kb")
    if isinstance(kb, dict):
        cfg = {**cfg, **kb}
    url = str(cfg.get("kb_url") or "").strip()
    if not url.startswith(("http://", "https://")):
        raise SystemExit("В kb_config.json не задан корректный kb_url.")
    return cfg


def get_profiles_dir(cfg: dict) -> Path:
    raw = os.environ.get("MAXIMUM_PROFILES_DIR", "").strip()
    if not raw:
        raw = str(cfg.get("profiles_dir") or "profiles")
    p = Path(os.path.expandvars(raw)).expanduser()
    if not p.is_absolute():
        p = ROOT / p
    return p


def resolve_profile_path(cfg: dict, name: str) -> Path:
    path = Path(name)
    if not path.is_absolute():
        path = get_profiles_dir(cfg) / path
    return path.resolve()


def parse_accounts(cfg: dict) -> list[Account]:
    raw_accounts = cfg.get("accounts") or []
    if not isinstance(raw_accounts, list):
        raise SystemExit("Поле accounts в kb_config.json должно быть массивом.")
    accounts: list[Account] = []
    seen_profiles: set[str] = set()
    for index, item in enumerate(raw_accounts, start=1):
        if not isinstance(item, dict):
            log("config", f"Аккаунт #{index} пропущен: это не объект JSON.")
            continue
        if not item.get("enabled", True):
            continue
        name = str(item.get("name") or f"Аккаунт {index}").strip()
        username = str(item.get("username") or item.get("email") or "").strip()
        password = str(item.get("password") or "")
        if not username or not password:
            log(name, "пропущен: не заполнены username/password в kb_config.json.")
            continue
        if password.startswith("CHANGE_ME"):
            log(name, "пропущен: замените тестовый пароль в kb_config.json.")
            continue
        profile_name = str(item.get("profile") or f"kb_account{index}").strip()
        profile_path = resolve_profile_path(cfg, profile_name)
        key = os.path.normcase(str(profile_path))
        if key in seen_profiles:
            raise SystemExit(f"Профиль {profile_path} указан у нескольких аккаунтов.")
        seen_profiles.add(key)
        accounts.append(Account(name, username, password, profile_path))
    return accounts


# ---------- Поля ----------

def field_value(driver, element) -> str:
    try:
        return str(driver.execute_script("return arguments[0].value;", element) or "")
    except WebDriverException:
        return ""


def set_field_value_js(driver, element, value: str) -> None:
    driver.execute_script(
        """
        const el = arguments[0];
        const proto = el instanceof HTMLTextAreaElement
            ? window.HTMLTextAreaElement.prototype
            : window.HTMLInputElement.prototype;
        const setter = Object.getOwnPropertyDescriptor(proto, 'value').set;
        setter.call(el, arguments[1]);
        el.dispatchEvent(new Event('input',  {bubbles: true}));
        el.dispatchEvent(new Event('change', {bubbles: true}));
        """,
        element, value,
    )


def fill_field(driver, element, value: str, cfg) -> bool:
    try:
        driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", element)
        time.sleep(0.1)
    except WebDriverException:
        pass
    try:
        human_click(driver, element, cfg)
    except (ElementClickInterceptedException, WebDriverException):
        driver.execute_script("arguments[0].click();", element)
    try:
        element.clear()
    except WebDriverException:
        pass
    if field_value(driver, element):
        try:
            set_field_value_js(driver, element, "")
        except WebDriverException:
            pass
    human_type(driver, element, value, cfg)
    try:
        driver.execute_script(
            """
            const el = arguments[0];
            el.dispatchEvent(new Event('input',  {bubbles: true}));
            el.dispatchEvent(new Event('change', {bubbles: true}));
            el.dispatchEvent(new Event('blur',   {bubbles: true}));
            """, element,
        )
    except WebDriverException:
        pass
    for attempt in range(2):
        deadline = time.time() + 3.0
        while time.time() < deadline:
            if field_value(driver, element) == value:
                return True
            time.sleep(0.2)
        if attempt == 0:
            try:
                set_field_value_js(driver, element, value)
            except WebDriverException:
                return False
    return False


# ---------- Скриншоты и DOM ----------

def save_debug_artifacts(driver, account: Account) -> None:
    try:
        logs_dir = ROOT / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d_%H%M%S")
        safe = re.sub(r"[^\w.-]+", "_", account.name).strip("_") or "account"
        base = logs_dir / f"kb_{stamp}_{safe}"
        try:
            driver.save_screenshot(str(base.with_suffix(".png")))
            log(account.name, f"Скриншот: {base.with_suffix('.png')}")
        except Exception:
            pass
        try:
            base.with_suffix(".html").write_text(driver.page_source, encoding="utf-8")
        except Exception:
            pass
    except Exception:
        pass


def body_text(driver, limit=3000) -> str:
    try:
        return (driver.find_element(By.TAG_NAME, "body").text or "")[:limit]
    except WebDriverException:
        return ""


def visible_error(driver) -> str | None:
    selectors = (
        ".Text_error__", "[class*='error']", "[class*='Error']",
        ".error", ".alert-danger", "[role='alert']",
    )
    for selector in selectors:
        try:
            for el in driver.find_elements(By.CSS_SELECTOR, selector):
                if not el.is_displayed():
                    continue
                text = (el.text or "").strip()
                if text and len(text) < 300:
                    return text
        except WebDriverException:
            pass
    return None


def login_form_present(driver) -> bool:
    try:
        for el in driver.find_elements(By.CSS_SELECTOR, USERNAME_SELECTOR):
            if el.is_displayed():
                return True
    except WebDriverException:
        pass
    return False


def is_logged_in(driver) -> bool:
    try:
        url = driver.current_url
    except WebDriverException:
        return False
    if login_form_present(driver):
        return False
    if any(marker in url for marker in LOGGED_IN_URL_MARKERS):
        return True
    text = body_text(driver, 2000).lower()
    markers = ("выход", "профиль", "мои курсы", "библиотека", "личный кабинет")
    return any(m in text for m in markers)


def find_submit_button(driver):
    for sel in SUBMIT_SELECTORS:
        try:
            for el in driver.find_elements(By.CSS_SELECTOR, sel):
                if el.is_displayed() and el.is_enabled():
                    return el
        except WebDriverException:
            continue
    try:
        for el in driver.find_elements(By.CSS_SELECTOR, "button, [role='button'], input[type='submit']"):
            try:
                if not el.is_displayed():
                    continue
                label = (el.text or el.get_attribute("value") or "").strip().lower()
                if label in ("войти", "вход", "login", "sign in", "signin"):
                    return el
            except WebDriverException:
                continue
    except WebDriverException:
        pass
    return None


# ---------- Форматирование занятий ----------

def _format_status(conf: dict) -> str:
    return {
        "active": "АКТИВНО",
        "finished": "ЗАВЕРШЕНО",
        "unknown": "СТАТУС ?",
    }.get(conf.get("status", ""), "?")


def _format_time(conf: dict) -> str:
    start = conf.get("start") or ""
    end = conf.get("end") or ""
    if start and end:
        return f"{start}–{end}"
    return conf.get("time_clean") or "—"


def log_conferences(account_name: str, conferences: list[dict]) -> None:
    if not conferences:
        log(account_name, "Занятий не найдено.")
        return
    finished = [c for c in conferences if c["status"] == "finished"]
    active = [c for c in conferences if c["status"] == "active"]
    unknown = [c for c in conferences if c["status"] == "unknown"]
    log(account_name,
        f"Всего занятий: {len(conferences)} "
        f"(активных: {len(active)}, "
        f"завершённых: {len(finished)}, "
        f"неизвестных: {len(unknown)})")
    for idx, conf in enumerate(conferences, start=1):
        log(
            account_name,
            f"  {idx}. [{_format_status(conf)}] {conf['name']} | "
            f"{_format_time(conf)} | {conf['owner'] or '—'}",
        )


def print_conferences_summary(conferences: list[dict]) -> None:
    if not conferences:
        print("       занятий не найдено")
        return
    finished = [c for c in conferences if c["status"] == "finished"]
    active = [c for c in conferences if c["status"] == "active"]
    unknown = [c for c in conferences if c["status"] == "unknown"]
    print(f"       всего занятий: {len(conferences)} "
          f"(активных: {len(active)}, "
          f"завершённых: {len(finished)}, "
          f"неизвестных: {len(unknown)})")
    for idx, conf in enumerate(conferences, start=1):
        print(f"       {idx}. [{_format_status(conf)}] {conf['name']}")
        print(f"          время: {_format_time(conf)}")
        print(f"          владелец: {conf['owner'] or '—'}")


# ---------- Основной вход ----------

def login_flow(driver, account: Account, cfg) -> bool:
    target = str(cfg["kb_url"])
    log(account.name, f"Открываю {target} ...")
    try:
        driver.get(target)
    except WebDriverException as exc:
        log(account.name, f"ОШИБКА открытия: {str(exc).splitlines()[0]}")
        return False
    time.sleep(0.8)

    if is_logged_in(driver) and not login_form_present(driver):
        log(account.name, "OK: сессия уже активна (профиль с куками).")
        return True

    deadline = time.time() + int(cfg.get("start_timeout") or 120)
    login_timeout = int(cfg.get("login_timeout") or 120)

    username_field = None
    while time.time() < deadline:
        try:
            for el in driver.find_elements(By.CSS_SELECTOR, USERNAME_SELECTOR):
                if el.is_displayed() and el.is_enabled():
                    username_field = el
                    break
        except WebDriverException:
            pass
        if username_field is not None:
            break
        if is_logged_in(driver):
            log(account.name, "OK: вход уже выполнен.")
            return True
        time.sleep(0.5)

    if username_field is None:
        log(account.name, "ОШИБКА: не нашёл поле логина.")
        save_debug_artifacts(driver, account)
        return False

    log(account.name, f"Ввожу логин: {account.username}")
    if not fill_field(driver, username_field, account.username, cfg):
        log(account.name, "ОШИБКА: логин не попал в поле.")
        save_debug_artifacts(driver, account)
        return False
    human_pause(cfg, "action_pause_min", "action_pause_max", 0.15, 0.5)

    password_field = None
    try:
        for el in driver.find_elements(By.CSS_SELECTOR, PASSWORD_SELECTOR):
            if el.is_displayed() and el.is_enabled():
                password_field = el
                break
    except WebDriverException:
        pass
    if password_field is None:
        log(account.name, "ОШИБКА: не нашёл поле пароля.")
        save_debug_artifacts(driver, account)
        return False

    log(account.name, "Ввожу пароль...")
    if not fill_field(driver, password_field, account.password, cfg):
        log(account.name, "ОШИБКА: пароль не попал в поле.")
        save_debug_artifacts(driver, account)
        return False
    human_pause(cfg, "action_pause_min", "action_pause_max", 0.15, 0.5)

    submit = find_submit_button(driver)
    if submit is None:
        log(account.name, "Кнопка «Войти» не найдена — Enter.")
        try:
            password_field.send_keys("\n")
        except WebDriverException:
            log(account.name, "ОШИБКА: Enter не сработал.")
            save_debug_artifacts(driver, account)
            return False
    else:
        log(account.name, "Нажимаю «Войти»...")
        human_click(driver, submit, cfg)

    deadline = time.time() + login_timeout
    last_note = time.time()
    while time.time() < deadline:
        if is_logged_in(driver):
            log(account.name, "OK: вход на kb.mob-edu.ru выполнен.")
            return True
        if not login_form_present(driver):
            text = body_text(driver, 1500).lower()
            if "неверн" not in text and "ошиб" not in text:
                log(account.name, "OK: форма логина исчезла — вход выполнен.")
                return True
        err = visible_error(driver)
        if err and any(w in err.lower() for w in ("неверн", "ошиб", "invalid", "incorrect", "не найден")):
            log(account.name, f"ОШИБКА входа: {err}")
            save_debug_artifacts(driver, account)
            return False
        if time.time() - last_note > 15:
            last_note = time.time()
            left = max(0, int(deadline - time.time()))
            log(account.name, f"Жду результата входа... осталось ~{left} сек.")
        time.sleep(0.5)

    log(account.name, "ОШИБКА: вход не завершился за отведённое время.")
    save_debug_artifacts(driver, account)
    return False


# ---------- Точка входа ----------

def run() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    cfg = load_config(CONFIG_PATH)
    accounts = parse_accounts(cfg)
    if not accounts:
        raise SystemExit("Нет готовых аккаунтов. Заполните username/password в kb_config.json.")

    window_mode = str(cfg.get("window_mode") or "half").lower()
    keep_open = bool(cfg.get("keep_open", True))
    port_base = int(cfg.get("debug_port_base") or 9222)
    find_conf = bool(cfg.get("find_conferences", True))
    conf_timeout = float(cfg.get("conferences_timeout") or 15.0)

    print("=" * 68)
    print("KB.MOB-EDU.RU: вход + все занятия")
    print(f"Цель: {cfg['kb_url']}")
    print(f"Режим окна: {window_mode}")
    print(f"Оставлять окно открытым: {'да' if keep_open else 'нет'}")
    print(f"Искать занятия: {'да' if find_conf else 'нет'}")
    print(f"Аккаунтов: {len(accounts)}")
    for number, account in enumerate(accounts, start=1):
        print(f"  {number}. {account.name}  [логин: {account.username}]")
    print("=" * 68)

    chrome_binary = find_chrome_binary(cfg)
    log("chrome", f"Chrome: {chrome_binary}")

    if find_conf and kb_conferences is None:
        log("config", "kb_conferences.py не найден — поиск занятий отключён.")

    results: list[dict] = []
    keepalives: list = []
    watch_after = bool(cfg.get("watch_after", True)) and keep_open

    for number, account in enumerate(accounts, start=1):
        print("\n" + "=" * 68)
        print(f"Аккаунт {number}/{len(accounts)}: {account.name}")
        print("=" * 68)

        result = {
            "name": account.name,
            "ok": False,
            "error": None,
            "conferences": [],
        }
        driver = None
        debug_port = 0
        try:
            prepare_profile(account)
            debug_port = free_port(port_base + (number - 1) * 10)
            start_chrome_detached(account, cfg, chrome_binary, debug_port)
            wait_debug_port(debug_port, timeout=30)
            driver = attach_driver(account, cfg, chrome_binary, debug_port)
            set_window_mode(driver, window_mode)

            interval = float(cfg.get("keepalive_interval") or 180.0)
            focus = bool(cfg.get("keepalive_focus", True))
            keepalives.append(
                kb_keepalive.start(
                    debug_port,
                    interval=interval,
                    logger=lambda message, name=account.name: log(name, message),
                    profile=account.profile,
                    focus=focus,
                )
            )
            log(
                account.name,
                f"Keep-alive включён: действие раз в {interval:.0f} сек."
                + ("" if focus else " (без поднятия окна)"),
            )

            if not login_flow(driver, account, cfg):
                log(account.name, "Вход не выполнен.")
                save_debug_artifacts(driver, account)
                result["error"] = "вход не выполнен"
            else:
                log(account.name, "OK: сессия создана/активна.")
                export_session_cookies(driver, account)
                result["ok"] = True

                if find_conf and kb_conferences is not None:
                    try:
                        log(account.name, "Ищу все занятия...")
                        conferences = kb_conferences.wait_conferences(
                            driver, timeout=conf_timeout
                        )
                        result["conferences"] = conferences
                        log_conferences(account.name, conferences)
                    except Exception as exc:
                        log(account.name,
                            f"Ошибка поиска занятий: "
                            f"{type(exc).__name__}: {exc}")

        except SessionLost as exc:
            log(account.name, f"ОШИБКА: {str(exc).splitlines()[0]}")
            result["error"] = str(exc).splitlines()[0]
        except WebDriverException as exc:
            message = str(exc).splitlines()[0]
            log(account.name, f"ОШИБКА Chrome/Selenium: {message}")
            result["error"] = message
        except Exception as exc:
            log(account.name, f"ОШИБКА: {type(exc).__name__}: {exc}")
            result["error"] = f"{type(exc).__name__}: {exc}"

        if keep_open:
            log(account.name, "Браузер НЕ закрывается (keep_open=true).")
        else:
            if keepalives:
                keepalives[-1].stop()
            log(account.name, "Закрываю Chrome (keep_open=false).")
            try:
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(debug_port)],
                    capture_output=True, timeout=10,
                )
            except Exception:
                pass

        results.append(result)

        if number < len(accounts):
            log(account.name, "Перехожу к следующему аккаунту.")

    print("\n" + "=" * 68)
    print("ИТОГ ПО АККАУНТАМ")
    print("=" * 68)
    for item in results:
        if item["ok"]:
            print(f"  OK   {item['name']}: вход выполнен")
            if find_conf:
                print_conferences_summary(item.get("conferences") or [])
        else:
            print(f"  НЕТ  {item['name']}: {item.get('error') or 'вход не выполнен'}")
    print("=" * 68)

    if keep_open:
        print()
        print("Chrome-окна оставлены открытыми.")
        print("Закрыть: taskkill /F /IM chrome.exe")
        print("или перезапуском скрипта — он сам закроет старые процессы профиля.")

    if keep_open and keepalives and watch_after:
        interval = float(cfg.get("keepalive_interval") or 180.0)
        print()
        print(
            f"Keep-alive работает раз в {interval:.0f} сек: страница в фокусе, "
            f"сессия не завершится."
        )
        print("Ctrl+C — остановить keep-alive и выйти.")
        try:
            while True:
                time.sleep(1.0)
        except KeyboardInterrupt:
            print()
            log("kb", "Ctrl+C — останавливаю keep-alive.")
        finally:
            for keepalive in keepalives:
                keepalive.stop()
    elif keepalives:
        for keepalive in keepalives:
            keepalive.stop()

    return 0 if all(r["ok"] for r in results) else 1


if __name__ == "__main__":
    raise SystemExit(run())