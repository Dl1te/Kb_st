from __future__ import annotations

"""
st_code.py — вход на steps.2035.university + чтение кода ученика.

Отличия от старой версии:
  * Chrome запускается отдельным процессом (DETACHED_PROCESS),
    Selenium подключается через --remote-debugging-port.
  * get_student_code имеет общий таймаут (timeout, по умолчанию 120 сек).
  * Каждый переход URL логируется — видно, на чём зависает.
  * Чтение кода из <p class="verify-code">76-12-68</p>.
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
from selenium.common.exceptions import WebDriverException
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.common.action_chains import ActionChains
from selenium.webdriver.common.by import By

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = Path(
    os.environ.get("MAXIMUM_CONFIG") or (ROOT / "config.json")
).expanduser()

CODE_TEXT_SELECTORS = (
    'p.verify-code',
    'p[class*="verify-code"]',
    '[class*="verify-code"]',
    '[class*="VerifyCode"]',
)
CODE_INPUT_SELECTORS = (
    'input[name="code"][title="Код ученика"]',
    'input[name="code"]',
    '[class*="CodeInput"] input[name="code"]',
    '[class*="CodeInput"] input',
)
CODE_TEXT_RE = re.compile(r"(\d{2})\s*[-–—]\s*(\d{2})\s*[-–—]\s*(\d{2})")
CODE_PLAIN_RE = re.compile(r"^(\d{6})$")

EMAIL_SELECTOR = 'input[dataqa="loginEmail"]'
PASSWORD_SELECTOR = 'input[data-qa="loginPassword"]'
SUBMIT_SELECTOR = 'button[data-qa="loginSubmitBtn"]'

CONSENT_LABELS = (
    "авторизоваться",
    "разрешить",
    "продолжить",
    "войти через leader-id",
    "войти через leader id",
    "войти через 20.35",
    "принять",
)
CONSENT_SKIP_LABELS = (
    "сменить аккаунт",
    "выйти",
    "отмена",
    "назад",
)

PRINT_LOCK = threading.Lock()


def log(name: str, message: str) -> None:
    with PRINT_LOCK:
        print(f"[{time.strftime('%H:%M:%S')}] [{name}] {message}", flush=True)


@dataclass
class Account:
    name: str
    email: str
    password: str
    code: str
    profile: Path
    surname: str = ""


DEFAULTS = {
    "steps_url": "https://steps.2035.university/account/verify-code?context=kb-2026",
    "headless": False,
    "humanize": True,
    "typing_delay": 0.055,
    "typing_jitter": 0.04,
    "action_pause_min": 0.15,
    "action_pause_max": 0.5,
    "refresh_before_login": 2,
    "refresh_delay": 2.0,
    "start_timeout": 90,
    "login_timeout": 90,
    "captcha_timeout": 180,
    "page_load_timeout": 60,
    "code_timeout": 20.0,
    "total_timeout": 120.0,     # ← новый общий таймаут
    "keep_open": False,          # ← по умолчанию закрывать steps-браузер
    "window_mode": "right",
    "browser_binary": "",
    "profiles_dir": "%LOCALAPPDATA%/LeaderIdMultiLogin/profiles",
}


class SessionLost(RuntimeError):
    pass


# ---------- Профиль ----------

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
    pids = []
    for token in completed.stdout.split():
        try:
            pids.append(int(token))
        except ValueError:
            continue
    return pids


def _remove_stale(profile: Path) -> None:
    for name in ("DevToolsActivePort", "SingletonLock", "SingletonCookie",
                 "SingletonSocket", "lockfile"):
        try:
            (profile / name).unlink()
        except OSError:
            pass


def prepare_profile(account: Account) -> None:
    account.profile.mkdir(parents=True, exist_ok=True)
    pids = _profile_process_ids(account.profile)
    if pids:
        log(account.name, f"Закрываю зависшие Chrome этого профиля: {len(pids)}.")
        for pid in pids:
            try:
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)],
                               capture_output=True, timeout=15)
            except Exception:
                pass
        deadline = time.time() + 6.0
        while time.time() < deadline and _profile_process_ids(account.profile):
            time.sleep(0.3)
    _remove_stale(account.profile)


def _kill_profile_chrome(profile: Path, wait: float = 4.0) -> None:
    """Добивает оставшиеся процессы Chrome этого профиля."""
    pids = _profile_process_ids(profile)
    if not pids:
        return
    for pid in pids:
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                capture_output=True, timeout=15,
            )
        except Exception:
            pass
    deadline = time.time() + wait
    while time.time() < deadline and _profile_process_ids(profile):
        time.sleep(0.25)


def _close_browser(driver, account: Account) -> None:
    """Закрывает браузер steps и добивает detached-процессы профиля."""
    try:
        driver.quit()
    except Exception:
        pass
    time.sleep(0.4)
    _kill_profile_chrome(account.profile)


# ---------- Окно ----------

def set_window_mode(driver, mode: str = "right") -> None:
    mode = (mode or "right").strip().lower()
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
    half_w = max(1, width // 2)
    x = 0 if mode != "right" else width // 2
    try:
        driver.set_window_rect(x=x, y=0, width=half_w, height=height)
    except WebDriverException:
        pass


# ---------- Запуск Chrome ----------

def _find_chrome(cfg: dict) -> str:
    custom = str(cfg.get("browser_binary") or "").strip()
    if custom:
        p = Path(os.path.expandvars(os.path.expanduser(custom)))
        if p.is_file():
            return str(p)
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
    raise SystemExit("Не найден chrome.exe")


def _free_port(start: int = 9300) -> int:
    port = start
    while port < start + 200:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", port))
                return port
            except OSError:
                port += 1
    raise RuntimeError("Нет свободного порта")


def _start_detached(profile: Path, chrome_binary: str, port: int) -> None:
    args = [
        chrome_binary,
        f"--user-data-dir={profile}",
        "--profile-directory=Default",
        f"--remote-debugging-port={port}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-notifications",
        "--disable-popup-blocking",
        "--disable-infobars",
        "--disable-session-crashed-bubble",
        "--hide-crash-restore-bubble",
        "--lang=ru-RU",
        "--window-position=0,0",
    ]
    creationflags = 0
    if os.name == "nt":
        creationflags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    subprocess.Popen(
        args, close_fds=True,
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        creationflags=creationflags,
        start_new_session=(os.name != "nt"),
    )


def _wait_port(port: int, timeout: float = 20.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                return
        except OSError:
            time.sleep(0.3)
    raise SessionLost(f"Chrome не открыл порт {port} за {timeout} сек")


def _attach(profile: Path, chrome_binary: str, port: int):
    options = Options()
    options.binary_location = chrome_binary
    options.add_argument(f"--user-data-dir={profile}")
    options.add_argument("--profile-directory=Default")
    options.add_experimental_option("debuggerAddress", f"127.0.0.1:{port}")
    return webdriver.Chrome(options=options)


# ---------- Человекоподобные действия ----------

def _human_enabled(cfg) -> bool:
    return bool((cfg or {}).get("humanize", True))


def human_type(driver, element, text: str, cfg=None) -> None:
    if not _human_enabled(cfg):
        element.send_keys(text)
        return
    try:
        base = float((cfg or {}).get("typing_delay", 0.055))
        jitter = abs(float((cfg or {}).get("typing_jitter", 0.04)))
    except (TypeError, ValueError):
        base, jitter = 0.055, 0.04
    for ch in text:
        element.send_keys(ch)
        time.sleep(max(0.005, base + random.uniform(-jitter, jitter)))


def human_click(driver, element, cfg=None) -> None:
    try:
        driver.execute_script("arguments[0].scrollIntoView({block:'center'});", element)
    except WebDriverException:
        pass
    try:
        actions = ActionChains(driver)
        actions.move_to_element(element)
        actions.click()
        actions.perform()
    except WebDriverException:
        try:
            element.click()
        except WebDriverException:
            driver.execute_script("arguments[0].click();", element)


# ---------- Поля ----------

def _fill_field(driver, element, value: str, cfg) -> bool:
    try:
        human_click(driver, element, cfg)
    except WebDriverException:
        pass
    try:
        element.clear()
    except WebDriverException:
        pass
    human_type(driver, element, value, cfg)
    try:
        return (element.get_attribute("value") or "") == value
    except WebDriverException:
        return False


# ---------- Login ----------

def _norm(text) -> str:
    return " ".join(str(text or "").split())


def _is_verify_page(driver) -> bool:
    try:
        return "/account/verify-code" in driver.current_url
    except WebDriverException:
        return False


def _extract_code(text: str) -> str | None:
    """Достаёт код подтверждения вида 12-34-56 из текста."""
    text = _norm(text)
    if not text:
        return None
    m = CODE_TEXT_RE.search(text)
    if m:
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    m = CODE_PLAIN_RE.match(text.replace(" ", ""))
    if m:
        value = m.group(1)
        return f"{value[:2]}-{value[2:4]}-{value[4:]}"
    return None


def _find_code_text(driver) -> str | None:
    for sel in CODE_TEXT_SELECTORS:
        try:
            for el in driver.find_elements(By.CSS_SELECTOR, sel):
                if not el.is_displayed():
                    continue
                code = _extract_code(el.text)
                if code:
                    return code
        except WebDriverException:
            continue
    return None


def _find_code_input(driver):
    for sel in CODE_INPUT_SELECTORS:
        try:
            for el in driver.find_elements(By.CSS_SELECTOR, sel):
                if el.is_displayed():
                    return el
        except WebDriverException:
            continue
    return None


def _page_problem(driver) -> str | None:
    """Возвращает описание проблемы на странице (нет прав / ошибка кода)."""
    try:
        text = (driver.find_element(By.TAG_NAME, "body").text or "").lower()
    except WebDriverException:
        return None
    if "нет прав для просмотра" in text:
        return "у аккаунта нет доступа к странице (нужен тег kb-kod-2026)"
    if "не удалось получить код подтверждения" in text:
        return "платформа не выдала код подтверждения"
    return None


def _login_form_present(driver) -> bool:
    try:
        for el in driver.find_elements(By.CSS_SELECTOR, EMAIL_SELECTOR):
            if el.is_displayed():
                return True
    except WebDriverException:
        pass
    return False


def _visible_error(driver) -> str | None:
    selectors = (
        ".app-validate.is-error",
        ".el-message--error",
        ".el-notification--error",
        ".app-notification--error",
    )
    for selector in selectors:
        try:
            for el in driver.find_elements(By.CSS_SELECTOR, selector):
                if el.is_displayed():
                    text = _norm(el.text)
                    if text:
                        return text
        except WebDriverException:
            pass
    return None


def _captcha_snapshot(driver) -> dict:
    try:
        return driver.execute_script(
            """
            const frames = [];
            const containers = [];
            const visit = (root) => {
              root.querySelectorAll('iframe').forEach((f) => {
                const r = f.getBoundingClientRect();
                const s = getComputedStyle(f);
                frames.push({
                  src: f.src || '',
                  w: Math.round(r.width),
                  h: Math.round(r.height),
                  display: s.display,
                  visibility: s.visibility
                });
              });
              root.querySelectorAll(
                '.smart-captcha, [data-testid="smartCaptcha-container"]'
              ).forEach((el) => {
                const r = el.getBoundingClientRect();
                const s = getComputedStyle(el);
                containers.push({
                  w: Math.round(r.width),
                  h: Math.round(r.height),
                  display: s.display,
                  visibility: s.visibility,
                  opacity: s.opacity
                });
              });
              root.querySelectorAll('*').forEach((el) => {
                if (el.shadowRoot) visit(el.shadowRoot);
              });
            };
            visit(document);
            const findToken = (root) => {
              const direct = root.querySelector(
                'input[name="smart-token"], input[data-testid="smart-token"]'
              );
              if (direct) return direct;
              for (const el of root.querySelectorAll('*')) {
                if (!el.shadowRoot) continue;
                const found = findToken(el.shadowRoot);
                if (found) return found;
              }
              return null;
            };
            const tokenEl = findToken(document);
            const text = (document.body ? document.body.innerText : '').toLowerCase();
            return {
              frames: frames,
              containers: containers,
              token: tokenEl ? (tokenEl.value || '') : '',
              text: text
            };
            """
        )
    except WebDriverException:
        return {"frames": [], "containers": [], "token": "", "text": ""}


def _snapshot_has_captcha(data: dict) -> bool:
    for container in data.get("containers", []):
        if (
            container.get("w", 0) > 0
            and container.get("h", 0) > 20
            and container.get("display") != "none"
            and container.get("visibility") != "hidden"
            and container.get("opacity") != "0"
        ):
            return True
    for frame in data.get("frames", []):
        src = (frame.get("src") or "").lower()
        if "captcha" not in src and "smartcaptcha" not in src:
            continue
        if (
            frame.get("w", 0) > 0
            and frame.get("h", 0) > 0
            and frame.get("display") != "none"
            and frame.get("visibility") != "hidden"
        ):
            return True
    text = data.get("text", "")
    markers = (
        "подтвердите, что вы не робот",
        "я не робот",
        "капча",
        "smartcaptcha",
        "captcha",
    )
    return any(marker in text for marker in markers)


def _scroll_to_captcha(driver) -> None:
    try:
        driver.execute_script(
            """
            const el = document.querySelector(
              '.smart-captcha, [data-testid="smartCaptcha-container"]'
            );
            if (el) el.scrollIntoView({block: 'center', behavior: 'smooth'});
            """
        )
    except WebDriverException:
        pass


def _notify_captcha() -> None:
    print("\a", end="", flush=True)
    if os.name == "nt":
        try:
            import winsound

            winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
        except Exception:
            pass


def _handle_leader_login(
    driver, account: Account, cfg: dict, deadline: float
) -> bool:
    """Заполняет форму Leader-ID и ждёт капчу/переход."""
    try:
        email_field = next(
            (
                el
                for el in driver.find_elements(By.CSS_SELECTOR, EMAIL_SELECTOR)
                if el.is_displayed()
            ),
            None,
        )
    except WebDriverException:
        email_field = None
    if email_field is None:
        return False

    if not _fill_field(driver, email_field, account.email, cfg):
        log(account.name, "ОШИБКА: email не попал в поле.")
        return False
    time.sleep(0.3)

    try:
        password_field = next(
            (
                el
                for el in driver.find_elements(By.CSS_SELECTOR, PASSWORD_SELECTOR)
                if el.is_displayed()
            ),
            None,
        )
    except WebDriverException:
        password_field = None
    if password_field is None:
        log(account.name, "ОШИБКА: не нашёл поле пароля.")
        return False

    if not _fill_field(driver, password_field, account.password, cfg):
        log(account.name, "ОШИБКА: пароль не попал в поле.")
        return False
    time.sleep(0.3)

    try:
        submit = driver.find_element(By.CSS_SELECTOR, SUBMIT_SELECTOR)
        human_click(driver, submit, cfg)
    except WebDriverException:
        log(account.name, "ОШИБКА: не нашёл кнопку «Войти».")
        return False

    captcha_seen = False
    captcha_submitted = False
    captcha_deadline = 0.0
    last_note = 0.0

    while time.time() < deadline:
        if not _login_form_present(driver):
            return True

        snap = _captcha_snapshot(driver)
        if _snapshot_has_captcha(snap):
            now = time.time()
            if not captcha_seen:
                captcha_seen = True
                captcha_deadline = now + float(cfg.get("captcha_timeout") or 180)
                _scroll_to_captcha(driver)
                _notify_captcha()
                log(
                    account.name,
                    "ВНИМАНИЕ: появилась капча. Пройдите её ВРУЧНУЮ "
                    "(галочка «Я не робот») — скрипт продолжит сам.",
                )
                last_note = now
            elif now - last_note > 30:
                last_note = now
                left = max(0, int(captcha_deadline - now))
                log(account.name, f"Жду решения капчи... осталось ~{left} сек.")

            token = str(snap.get("token") or "").strip()
            if not captcha_submitted and token:
                log(account.name, "Капча решена — нажимаю «Войти» ещё раз.")
                time.sleep(0.6)
                try:
                    submit_again = driver.find_element(
                        By.CSS_SELECTOR, SUBMIT_SELECTOR
                    )
                    human_click(driver, submit_again, cfg)
                    captcha_submitted = True
                except WebDriverException:
                    pass

            if captcha_seen and now > captcha_deadline:
                log(account.name, "ОШИБКА: капча не решена за отведённое время.")
                return False
        else:
            error = _visible_error(driver)
            if error:
                lowered = error.lower()
                if not any(
                    word in lowered for word in ("капч", "captcha", "робот")
                ):
                    log(account.name, f"ОШИБКА: {error}")
                    return False

        time.sleep(1.0)

    return False


def _click_consent(driver, cfg: dict, clicked_urls: set[str]) -> bool:
    try:
        url = driver.current_url
    except WebDriverException:
        return False
    if url in clicked_urls:
        return False

    try:
        elements = driver.find_elements(
            By.CSS_SELECTOR, "button, [role='button'], a"
        )
    except WebDriverException:
        return False

    for el in elements:
        try:
            if not el.is_displayed():
                continue
            label = _norm(el.text).lower()
            if not label or len(label) > 60:
                continue
            if any(x in label for x in CONSENT_SKIP_LABELS):
                continue
            if any(x in label for x in CONSENT_LABELS):
                human_click(driver, el, cfg)
                clicked_urls.add(url)
                log("steps", f"Нажата кнопка «{label}».")
                return True
        except WebDriverException:
            continue
    return False


def _click_login_through(driver, cfg: dict) -> bool:
    try:
        clicked = driver.execute_script(
            """
            const norm = (v) => String(v||'').replace(/\\s+/g,' ').trim().toLowerCase();
            const btns = [...document.querySelectorAll('button,[role="button"],a')];
            const b = btns.find((el) => norm(el.textContent).includes('войти через'));
            if (b) { b.click(); return true; }
            return false;
            """
        )
    except WebDriverException:
        return False
    if clicked:
        log("steps", "Нажал «Войти через ...».")
    return bool(clicked)


def _login_flow(driver, account: Account, cfg: dict, deadline: float) -> bool:
    target = str(cfg["steps_url"])
    try:
        driver.get(target)
    except WebDriverException as exc:
        log(account.name, f"Ошибка открытия: {str(exc).splitlines()[0]}")
        return False

    login_timeout = float(cfg.get("login_timeout") or 180)
    last_url = ""
    last_note = 0.0
    leader_started = False
    consent_urls: set[str] = set()
    reentered = False
    steps_since = 0.0

    while time.time() < deadline:
        try:
            url = driver.current_url
        except WebDriverException:
            log(account.name, "Браузер закрыт — вход прерван.")
            return False

        if url != last_url:
            log(account.name, f"URL: {url}")
            last_url = url
            steps_since = time.time() if "steps.2035.university" in url else 0.0
            if "leader-id.ru" in url or "sso.2035.university" in url:
                deadline = max(deadline, time.time() + login_timeout)

        # 1) Страница кода.
        if _is_verify_page(driver):
            code = _find_code_text(driver)
            if code:
                log(account.name, f"Код на странице: {code}")
                return True
            problem = _page_problem(driver)
            if problem:
                log(account.name, f"ОШИБКА: {problem}")
                return False

        # 2) Нет прав / ошибка платформы.
        problem = _page_problem(driver)
        if problem:
            log(account.name, f"ОШИБКА: {problem}")
            return False

        # 3) Форма Leader-ID.
        if _login_form_present(driver):
            if not leader_started:
                leader_started = True
                log(account.name, "Форма Leader-ID: ввожу email и пароль.")
                if not _handle_leader_login(driver, account, cfg, deadline):
                    return False
                deadline = max(deadline, time.time() + login_timeout)
            time.sleep(0.5)
            continue

        # 4) Согласие OAuth на Leader-ID.
        if "leader-id.ru/oauth/authorize" in url:
            if _click_consent(driver, cfg, consent_urls):
                deadline = max(deadline, time.time() + login_timeout)
            time.sleep(0.5)
            continue

        # 5) SSO 2035 / страницы согласия.
        if "2035.university" in url and "steps.2035.university" not in url:
            if _click_consent(driver, cfg, consent_urls):
                deadline = max(deadline, time.time() + login_timeout)
            time.sleep(0.5)
            continue

        # 6) Кнопка «Войти через ...».
        if _click_login_through(driver, cfg):
            deadline = max(deadline, time.time() + login_timeout)
            time.sleep(1.0)
            continue

        # 7) Если после входа выкинуло на главную steps — ещё раз на целевую.
        if (
            not reentered
            and steps_since
            and time.time() - steps_since > 5.0
            and "steps.2035.university" in url
        ):
            reentered = True
            log(account.name, "Возвращаюсь на страницу кода...")
            try:
                driver.get(target)
            except WebDriverException:
                pass
            continue

        time.sleep(0.5)
        if time.time() - last_note > 20:
            last_note = time.time()
            left = max(0, int(deadline - time.time()))
            log(account.name, f"Жду перенаправление... осталось ~{left} сек.")

    log(account.name, "ОШИБКА: вход не завершился за отведённое время.")
    return False


def _read_code(driver, timeout: float) -> str | None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        code = _find_code_text(driver)
        if code:
            return code
        inp = _find_code_input(driver)
        if inp is not None:
            try:
                code = _extract_code(inp.get_attribute("value") or "")
                if code:
                    return code
            except WebDriverException:
                pass
        time.sleep(0.4)
    return None


def _save_debug(driver, account: Account) -> None:
    try:
        logs = ROOT / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d_%H%M%S")
        safe = re.sub(r"[^\w.-]+", "_", account.name).strip("_") or "account"
        base = logs / f"steps_{stamp}_{safe}"
        try:
            driver.save_screenshot(str(base.with_suffix(".png")))
        except Exception:
            pass
        try:
            base.with_suffix(".html").write_text(
                driver.page_source, encoding="utf-8"
            )
        except Exception:
            pass
    except Exception:
        pass


# ---------- Публичный API ----------

def resolve_profile_path(cfg: dict, name: str) -> Path:
    raw = os.environ.get("MAXIMUM_PROFILES_DIR", "").strip()
    if not raw:
        raw = str(cfg.get("profiles_dir") or "profiles")
    base = Path(os.path.expandvars(raw)).expanduser()
    if not base.is_absolute():
        base = ROOT / base
    return (base / name).resolve()


def load_config(path: Path) -> dict:
    if not path.is_file():
        raise SystemExit(f"Не найден конфиг: {path}")
    raw = json.loads(path.read_text(encoding="utf-8-sig"))
    cfg = {**DEFAULTS, **raw}
    if isinstance(raw.get("steps"), dict):
        cfg = {**cfg, **raw["steps"]}
    return cfg


def parse_accounts(cfg: dict, include_disabled: bool = False) -> list[Account]:
    """Читает accounts из config.json и собирает Account с путями профилей."""
    raw_accounts = cfg.get("accounts") or []
    if not isinstance(raw_accounts, list):
        raise SystemExit("Поле accounts в config.json должно быть массивом.")
    accounts: list[Account] = []
    seen: set[str] = set()
    for index, item in enumerate(raw_accounts, start=1):
        if not isinstance(item, dict):
            log("config", f"Аккаунт #{index} пропущен: это не объект JSON.")
            continue
        if not item.get("enabled", True) and not include_disabled:
            continue
        name = str(item.get("name") or f"Аккаунт {index}").strip()
        email = str(item.get("email") or "").strip()
        password = str(item.get("password") or "")
        if not email or not password:
            log(name, "пропущен: не заполнены email/password в config.json.")
            continue
        if password.startswith("CHANGE_ME"):
            log(name, "пропущен: замените тестовый пароль в config.json.")
            continue
        profile_name = str(item.get("profile") or f"steps_account{index}").strip()
        profile_path = resolve_profile_path(cfg, profile_name)
        key = os.path.normcase(str(profile_path))
        if key in seen:
            raise SystemExit(f"Профиль {profile_path} указан у нескольких аккаунтов.")
        seen.add(key)
        accounts.append(Account(
            name=name,
            email=email,
            password=password,
            code=str(item.get("code") or "").strip(),
            profile=profile_path,
            surname=str(item.get("surname") or "").strip() or name.split(" ")[0],
        ))
    return accounts


def get_student_code(account: Account, cfg: dict, timeout: float | None = None) -> str | None:
    """Полный цикл: запуск Chrome → вход на steps → чтение кода.

    Общий таймаут (timeout, по умолчанию cfg['total_timeout']) — по истечении
    возвращает None и закрывает браузер.
    """
    timeout = float(timeout or cfg.get("total_timeout") or 120.0)
    deadline = time.time() + timeout
    driver = None
    try:
        log(account.name, f"Запускаю Chrome для steps ({account.email})...")
        prepare_profile(account)
        binary = _find_chrome(cfg)
        port = _free_port(9300)
        _start_detached(account.profile, binary, port)
        _wait_port(port, timeout=min(float(cfg.get("start_timeout") or 20.0), timeout))
        driver = _attach(account.profile, binary, port)
        set_window_mode(driver, str(cfg.get("window_mode") or "right"))
        try:
            driver.set_page_load_timeout(float(cfg.get("page_load_timeout") or 60))
        except WebDriverException:
            pass

        if not _login_flow(driver, account, cfg, deadline):
            log(account.name, "Вход на steps не выполнен.")
            _save_debug(driver, account)
            return None

        log(account.name, "Жду появления кода ученика...")
        code = _read_code(driver, timeout=max(5.0, deadline - time.time()))
        if code:
            log(account.name, f"Код ученика: {code}")
            if not cfg.get("keep_open"):
                _close_browser(driver, account)
                driver = None
                log(account.name, "Браузер steps закрыт.")
        else:
            log(account.name, "Код не появился.")
            _save_debug(driver, account)
        return code
    except SessionLost as exc:
        log(account.name, f"ОШИБКА: {exc}")
        return None
    except WebDriverException as exc:
        log(account.name, f"ОШИБКА Chrome: {str(exc).splitlines()[0]}")
        return None
    except Exception as exc:
        log(account.name, f"ОШИБКА: {type(exc).__name__}: {exc}")
        return None
    finally:
        if driver is not None and not cfg.get("keep_open"):
            _close_browser(driver, account)