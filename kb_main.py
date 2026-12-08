from __future__ import annotations

"""
kb_main.py — ПОЛНЫЙ скрипт автоматизации.

Шаги:
  1. Запуск Chrome (KB) на весь экран.
  2. Вход в KB (логин/пароль из kb_config.json → accounts).
  3. Чтение ВСЕХ занятий из DOM (ConferenceBase_root).
  4. Вывод: завершённые — строкой, активные — с номерами.
  5. Запрос номера занятия в консоли.
  6. Клик по карточке занятия.
  7. Вкладка «Ученики» (Tabs_item → «Ученики»).
  8. Чтение ФИО (DetailsParticipants_name).
  9. Для каждого ученика:
       - поиск steps-аккаунта по фамилии (steps_accounts);
       - st_code.get_student_code(...) → вход на steps → чтение p.verify-code;
       - kb_participants.fill_student_code(...) → ввод кода посимвольно;
       - проверка, что код реально попал в поле (input[name="code"].value);
       - проверка PresenceSelect = «Да».
  10. Keep-alive: пока скрипт работает (и после, при keep_open=true),
      вкладка KB раз в keepalive_interval секунд (по умолчанию 180)
      получает действие: скролл, mousemove, запрос к серверу и фокус окна.
      Это не даёт сессии завершиться по неактивности.
      Отключить: "keepalive_focus": false, "watch_after": false.

Запуск:
    python kb_main.py
"""

import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

from selenium.common.exceptions import WebDriverException
from selenium.webdriver.common.by import By

import kb_login
import kb_keepalive
import kb_participants
import st_code

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = Path(
    os.environ.get("KB_CONFIG") or (ROOT / "kb_config.json")
).expanduser()

PRINT_LOCK = threading.Lock()


def log(name: str, message: str) -> None:
    with PRINT_LOCK:
        print(f"[{time.strftime('%H:%M:%S')}] [{name}] {message}", flush=True)


def _normalize(value: Any) -> str:
    return " ".join(str(value or "").split())


# ---------- Конфиг ----------

def load_raw_config() -> dict:
    if not CONFIG_PATH.is_file():
        raise SystemExit(f"Не найден конфиг: {CONFIG_PATH}")
    try:
        raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as exc:
        raise SystemExit(f"Ошибка в kb_config.json: {exc}") from exc
    if not isinstance(raw, dict):
        raise SystemExit("kb_config.json должен содержать объект JSON.")
    return raw


def kb_cfg_from_raw(raw: dict) -> dict:
    cfg = {**kb_login.DEFAULTS, **raw}
    kb = raw.get("kb")
    if isinstance(kb, dict):
        cfg = {**cfg, **kb}
    return cfg


def steps_cfg_from_raw(raw: dict) -> dict:
    cfg = {**st_code.DEFAULTS, **raw}
    steps = raw.get("steps")
    if isinstance(steps, dict):
        cfg = {**cfg, **steps}
    return cfg


def parse_steps_accounts(raw: dict) -> list:
    """Парсит steps_accounts из kb_config.json."""
    items = raw.get("steps_accounts") or []
    if not isinstance(items, list):
        return []
    cfg = {**st_code.DEFAULTS, **(raw.get("steps") or {})}
    accounts = []
    seen = set()
    for index, item in enumerate(items, start=1):
        if not isinstance(item, dict) or not item.get("enabled", True):
            continue
        email = str(item.get("email") or "").strip()
        password = str(item.get("password") or "")
        if not email or not password:
            continue
        name = str(item.get("name") or f"Ученик {index}").strip()
        surname = str(item.get("surname") or "").strip() or name.split(" ")[0]
        profile_name = str(item.get("profile") or f"steps_{index}").strip()
        profile_path = st_code.resolve_profile_path(cfg, profile_name)
        key = os.path.normcase(str(profile_path))
        if key in seen:
            continue
        seen.add(key)
        accounts.append(st_code.Account(
            name=name, email=email, password=password,
            code=str(item.get("code") or "").strip(),
            profile=profile_path, surname=surname,
        ))
    return accounts


# ---------- Занятия ----------

CONF_ROOT_PREFIX = "ConferenceBase_root"
CONF_NAME_PREFIX = "ConferenceBase_name"
CONF_TIME_PREFIX = "ConferenceBase_time"
CONF_OWNER_PREFIX = "ConferenceBase_owner"

FINISHED_MARKERS = (
    "завершена", "завершено", "завершён", "завершен",
    "закончена", "закончено", "прошла", "прошло",
)
TIME_RANGE_RE = re.compile(r"(\d{1,2}:\d{2})\s*[–—\-−]\s*(\d{1,2}:\d{2})")


def find_all_conferences(driver) -> list[dict]:
    try:
        cards = driver.find_elements(
            "css selector", f'[class*="{CONF_ROOT_PREFIX}"]'
        )
    except WebDriverException:
        return []

    result: list[dict] = []
    for card in cards:
        try:
            if not card.is_displayed():
                continue
            full_text = _normalize(card.text)
            name_el = card.find_elements("css selector", f'[class*="{CONF_NAME_PREFIX}"]')
            time_el = card.find_elements("css selector", f'[class*="{CONF_TIME_PREFIX}"]')
            owner_el = card.find_elements("css selector", f'[class*="{CONF_OWNER_PREFIX}"]')
            name = _normalize(name_el[0].text) if name_el else ""
            raw_time = _normalize(time_el[0].text) if time_el else ""
            owner = _normalize(owner_el[0].text) if owner_el else ""

            low = (raw_time or full_text).lower()
            status = "finished" if any(m in low for m in FINISHED_MARKERS) else "active"

            start = end = ""
            m = TIME_RANGE_RE.search(raw_time)
            if m:
                start, end = m.group(1), m.group(2)

            result.append({
                "name": name,
                "owner": owner,
                "raw_time": raw_time,
                "start": start,
                "end": end,
                "status": status,
                "text": full_text,
            })
        except WebDriverException:
            continue
    return result


def wait_conferences(driver, timeout: float = 15.0) -> list[dict]:
    deadline = time.time() + timeout
    while time.time() < deadline:
        items = find_all_conferences(driver)
        if items:
            return items
        time.sleep(0.5)
    return []


def find_conference_card(driver, name: str):
    try:
        cards = driver.find_elements(
            "css selector", f'[class*="{CONF_ROOT_PREFIX}"]'
        )
    except WebDriverException:
        return None
    for card in cards:
        try:
            if not card.is_displayed():
                continue
            name_el = card.find_elements("css selector", f'[class*="{CONF_NAME_PREFIX}"]')
            text = _normalize(name_el[0].text) if name_el else ""
            if text == name:
                return card
        except WebDriverException:
            continue
    return None


def open_conference(driver, conf: dict, cfg: dict) -> bool:
    card = find_conference_card(driver, conf["name"])
    if card is None:
        log("main", f"Карточка «{conf['name']}» не найдена.")
        return False
    try:
        kb_login.human_click(driver, card, cfg)
    except WebDriverException as exc:
        log("main", f"Ошибка клика: {exc}")
        return False

    deadline = time.time() + 15.0
    while time.time() < deadline:
        try:
            if kb_participants.find_students_tab(driver) is not None:
                return True
        except WebDriverException:
            pass
        time.sleep(0.5)
    log("main", "Вкладка «Ученики» не появилась после клика.")
    return False


# ---------- PresenceSelect ----------

PRESENCE_ROOT_SELECTOR = "[class*='PresenceSelect_root']"
PRESENCE_LABEL_SELECTOR = "[class*='SelectLabel_label']"


def check_presence_yes(driver, timeout: float = 5.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            roots = driver.find_elements("css selector", PRESENCE_ROOT_SELECTOR)
        except WebDriverException:
            roots = []
        for root in roots:
            try:
                for el in root.find_elements("css selector", PRESENCE_LABEL_SELECTOR):
                    if _normalize(el.text).lower() == "да":
                        return True
            except WebDriverException:
                continue
        time.sleep(0.4)
    return False


# ---------- Проверка поля кода ученика ----------

CODE_INPUT_SELECTORS = (
    'input[name="code"][title="Код ученика"]',
    'input[name="code"]',
    '[class*="CodeInput"] input[name="code"]',
    '[class*="CodeInput"] input',
)


def find_code_input(driver):
    for sel in CODE_INPUT_SELECTORS:
        try:
            for el in driver.find_elements("css selector", sel):
                return el
        except WebDriverException:
            continue
    return None


def verify_student_code(driver, expected: str, timeout: float = 5.0) -> bool:
    """Проверяет, что код реально попал в поле input[name='code']."""
    deadline = time.time() + timeout
    expected_norm = _normalize(expected)
    while time.time() < deadline:
        el = find_code_input(driver)
        if el is not None:
            try:
                value = _normalize(el.get_attribute("value") or "")
                if value == expected_norm:
                    return True
            except WebDriverException:
                pass
        time.sleep(0.3)
    return False


# ---------- Выбор ----------

def prompt(message: str, default: str = "") -> str:
    try:
        return input(message).strip() or default
    except EOFError:
        return default


def prompt_choice(valid: set[int], message: str) -> int | None:
    while True:
        raw = prompt(message)
        if not raw:
            return None
        try:
            num = int(raw)
        except ValueError:
            num = -1
        if num in valid:
            return num
        print(f"  Неверный номер «{raw}». Доступно: {sorted(valid)}")


# ---------- ФИО → steps ----------

def first_word(fio: str) -> str:
    return _normalize(fio).split(" ")[0].lower() if fio else ""


def find_steps_account(steps_accounts, fio: str):
    surname = first_word(fio)
    if not surname:
        return None
    for acc in steps_accounts:
        acc_surname = (acc.surname or first_word(acc.name)).lower()
        if acc_surname == surname:
            return acc
    for acc in steps_accounts:
        acc_surname = (acc.surname or first_word(acc.name)).lower()
        if acc_surname and (acc_surname in surname or surname in acc_surname):
            return acc
    return None


# ---------- Основной сценарий ----------

def process_account(driver, kb_account, kb_cfg: dict, steps_accounts, steps_cfg: dict) -> None:
    name = getattr(kb_account, "name", "kb")

    # 1. Вход в KB.
    if not kb_login.login_flow(driver, kb_account, kb_cfg):
        log(name, "Вход в KB не выполнен.")
        return
    log(name, "OK: вход в KB выполнен.")
    kb_login.export_session_cookies(driver, kb_account)

    # 2. Чтение занятий.
    log(name, "Ищу занятия...")
    conferences = wait_conferences(
        driver, timeout=float(kb_cfg.get("conferences_timeout") or 15.0)
    )
    if not conferences:
        print("Занятий не найдено.")
        return

    # 3. Вывод.
    print("\n" + "=" * 68)
    print("ЗАНЯТИЯ")
    print("=" * 68)
    active: list[dict] = []
    for conf in conferences:
        status = conf["status"]
        time_str = (
            f"{conf['start']}–{conf['end']}"
            if conf["start"] and conf["end"]
            else (conf.get("raw_time") or "—")
        )
        if status == "finished":
            print(f"  [ЗАВЕРШЕНО] {conf['name']} | {time_str} | {conf['owner'] or '—'}")
        else:
            active.append(conf)
            idx = len(active)
            print(f"  {idx}. [АКТИВНО] {conf['name']} | {time_str} | {conf['owner'] or '—'}")
    print("=" * 68)

    if not active:
        print("Нет незавершённых занятий.")
        return

    # 4. Запрос номера.
    valid = set(range(1, len(active) + 1))
    num = prompt_choice(valid, f"Введите номер занятия (1–{len(active)}, пусто — выход): ")
    if num is None:
        print("Выход без выбора.")
        return

    conf = active[num - 1]
    print(f"\nВыбрано: {conf['name']}")

    # 5. Открыть карточку.
    if not open_conference(driver, conf, kb_cfg):
        return
    log(name, "Занятие открыто. Открываю вкладку «Ученики»...")

    # 6. Вкладка «Ученики».
    if not kb_participants.open_students_tab(driver, kb_cfg):
        log(name, "Не удалось открыть вкладку «Ученики».")
        return

    students = kb_participants.read_students(driver)
    if not students:
        log(name, "Ученики не найдены на вкладке.")
        return

    log(name, f"Учеников на занятии: {len(students)}")

    # 7. Обход учеников.
    results: list[dict] = []
    for st in students:
        fio = st["name"]
        log(name, f"— {fio}")

        steps_acc = find_steps_account(steps_accounts, fio)
        if steps_acc is None:
            log(name, f"  Не найден steps-аккаунт по фамилии «{first_word(fio)}». Пропуск.")
            results.append({
                "fio": fio, "code": None, "filled": False,
                "verified": False, "presence": None, "error": "no_steps_account",
            })
            continue

        log(name, f"  steps-аккаунт: {steps_acc.name} ({steps_acc.email})")
        code = None
        try:
            code = st_code.get_student_code(steps_acc, steps_cfg)
        except Exception as exc:
            log(name, f"  Ошибка получения кода: {exc}")

        if not code:
            log(name, "  Код не получен — пропуск.")
            results.append({
                "fio": fio, "code": None, "filled": False,
                "verified": False, "presence": None, "error": "no_code",
            })
            continue

        # Ввод кода.
        ok = kb_participants.fill_student_code(driver, st, code, kb_cfg)
        log(name, f"  {'OK' if ok else 'ERR'}: ввод кода ({code})")

        # fill_student_code возвращает True только после подтверждения сервером.
        verified = bool(ok)
        log(name, f"  Проверка кода сервером: {'ДА' if verified else 'НЕТ'}")

        # Проверка PresenceSelect конкретного ученика.
        presence = (
            kb_participants.student_is_present(driver, st) if verified else False
        )
        log(name, f"  PresenceSelect = {'ДА' if presence else 'НЕ ДА'}")

        error = None
        if not ok:
            error = "fill_failed"
        elif not verified:
            error = "code_not_in_field"
        elif not presence:
            error = "presence_not_yes"

        results.append({
            "fio": fio, "code": code, "filled": ok,
            "verified": verified, "presence": presence, "error": error,
        })
        time.sleep(0.3)

    # 8. Итог.
    print("\n" + "=" * 68)
    print("РЕЗУЛЬТАТ")
    print("=" * 68)
    for r in results:
        all_ok = r["filled"] and r["verified"] and r["presence"]
        status = "OK" if all_ok else "ПРОБЛЕМА"
        presence = "ДА" if r["presence"] else ("—" if r["presence"] is None else "НЕТ")
        verified = "ДА" if r["verified"] else "НЕТ"
        print(
            f"  [{status}] {r['fio']} | код: {r['code'] or '—'} | "
            f"сервер: {verified} | Presence: {presence}"
            + (f" | {r['error']}" if r.get("error") else "")
        )
    print("=" * 68)


# ---------- Точка входа ----------

def run() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    raw = load_raw_config()
    kb_cfg = kb_cfg_from_raw(raw)
    steps_cfg = steps_cfg_from_raw(raw)

    kb_accounts = kb_login.parse_accounts(kb_cfg)
    if not kb_accounts:
        raise SystemExit("Нет KB-аккаунтов в kb_config.json.")

    steps_accounts = parse_steps_accounts(raw)
    if not steps_accounts:
        log("config", "steps_accounts пуст — коды получить не удастся.")

    window_mode = str(kb_cfg.get("window_mode") or "full").lower()
    keep_open = bool(kb_cfg.get("keep_open", True))
    port_base = int(kb_cfg.get("debug_port_base") or 9222)

    print("=" * 68)
    print("KB.MOB-EDU.RU: занятия → ученики → steps-код → проверка")
    print(f"Цель: {kb_cfg['kb_url']}")
    print(f"Режим окна KB: {window_mode}")
    print(f"KB-аккаунтов: {len(kb_accounts)}")
    print(f"Steps-аккаунтов: {len(steps_accounts)}")
    print("=" * 68)

    chrome_binary = kb_login.find_chrome_binary(kb_cfg)
    log("chrome", f"Chrome: {chrome_binary}")

    results: list[dict] = []
    keepalives: list = []
    watch_after = bool(kb_cfg.get("watch_after", True)) and keep_open

    for number, account in enumerate(kb_accounts, start=1):
        print("\n" + "=" * 68)
        print(f"Аккаунт {number}/{len(kb_accounts)}: {account.name}")
        print("=" * 68)

        result = {"name": account.name, "ok": False, "error": None}
        driver = None
        debug_port = 0
        keepalive = None
        try:
            kb_login.prepare_profile(account)
            debug_port = kb_login.free_port(port_base + (number - 1) * 10)
            kb_login.start_chrome_detached(account, kb_cfg, chrome_binary, debug_port)
            kb_login.wait_debug_port(debug_port, timeout=30)
            driver = kb_login.attach_driver(account, kb_cfg, chrome_binary, debug_port)
            kb_login.set_window_mode(driver, window_mode)

            interval = float(kb_cfg.get("keepalive_interval") or 180.0)
            focus = bool(kb_cfg.get("keepalive_focus", True))
            keepalive = kb_keepalive.start(
                debug_port,
                interval=interval,
                logger=lambda message, name=account.name: log(name, message),
                profile=account.profile,
                focus=focus,
            )
            keepalives.append(keepalive)
            log(
                account.name,
                f"Keep-alive включён: действие раз в {interval:.0f} сек."
                + ("" if focus else " (без поднятия окна)"),
            )

            process_account(driver, account, kb_cfg, steps_accounts, steps_cfg)
            result["ok"] = True

        except kb_login.SessionLost as exc:
            log(account.name, f"ОШИБКА: {str(exc).splitlines()[0]}")
            result["error"] = str(exc).splitlines()[0]
        except WebDriverException as exc:
            message = str(exc).splitlines()[0]
            log(account.name, f"ОШИБКА Chrome/Selenium: {message}")
            result["error"] = message
        except Exception as exc:
            log(account.name, f"ОШИБКА: {type(exc).__name__}: {exc}")
            result["error"] = f"{type(exc).__name__}: {exc}"

        if not keep_open:
            if keepalive is not None:
                keepalive.stop()
            log(account.name, "Закрываю Chrome (keep_open=false).")
            try:
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(debug_port)],
                    capture_output=True, timeout=10,
                )
            except Exception:
                pass
        else:
            log(account.name, "Окно KB оставлено открытым (keep_open=true).")

        results.append(result)

    print("\n" + "=" * 68)
    print("ИТОГ")
    print("=" * 68)
    for item in results:
        if item["ok"]:
            print(f"  OK   {item['name']}: обработан")
        else:
            print(f"  НЕТ  {item['name']}: {item.get('error') or 'ошибка'}")
    print("=" * 68)

    if keep_open and keepalives:
        if watch_after:
            interval = float(kb_cfg.get("keepalive_interval") or 180.0)
            print()
            print(
                f"Браузер KB оставлен открытым. Keep-alive работает "
                f"раз в {interval:.0f} сек."
            )
            print("Страница остаётся в фокусе, сессия не завершится.")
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
        else:
            for keepalive in keepalives:
                keepalive.stop()

    return 0 if all(r["ok"] for r in results) else 1


if __name__ == "__main__":
    raise SystemExit(run())