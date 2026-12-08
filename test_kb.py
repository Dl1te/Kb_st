from __future__ import annotations

"""
test_kb.py — проверка всех шагов kb_main.py без флагов.

Все занятия считаются активными (статус завершённости игнорируется).
Ждём появления карточек занятий до conferences_timeout секунд.

Режимы:
    login     — только вход в KB.
    confs     — вход + чтение занятий (ждём появления).
    students  — вход + выбор занятия + вкладка «Ученики» + чтение ФИО.
    steps     — отдельно: получить код со steps для указанной фамилии.
    fill      — вход + выбор занятия + вкладка «Ученики» + ввод кода.
    all       — всё сразу.

Примеры:
    python test_kb.py login
    python test_kb.py confs
    python test_kb.py students
    python test_kb.py steps Рулев
    python test_kb.py fill Рулев
    python test_kb.py all
"""

import json
import os
import re
import sys
import time
from pathlib import Path

from selenium.common.exceptions import WebDriverException

import kb_login
import kb_participants
import st_code

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = Path(
    os.environ.get("KB_CONFIG") or (ROOT / "kb_config.json")
).expanduser()

TIME_RANGE_RE = re.compile(r"(\d{1,2}:\d{2})\s*[–—\-−]\s*(\d{1,2}:\d{2})")

# Запущенные сторожа KB — чтобы после теста оставить сессию живой.
_KEEPALIVES: list = []


def log(name: str, message: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] [{name}] {message}", flush=True)


def _normalize(v) -> str:
    return " ".join(str(v or "").split())


# ---------- Конфиг ----------

def load_raw() -> dict:
    if not CONFIG_PATH.is_file():
        raise SystemExit(f"Не найден {CONFIG_PATH}")
    return json.loads(CONFIG_PATH.read_text(encoding="utf-8-sig"))


def kb_cfg(raw: dict) -> dict:
    cfg = {**kb_login.DEFAULTS, **raw}
    if isinstance(raw.get("kb"), dict):
        cfg = {**cfg, **raw["kb"]}
    return cfg


def steps_cfg(raw: dict) -> dict:
    cfg = {**st_code.DEFAULTS, **raw}
    if isinstance(raw.get("steps"), dict):
        cfg = {**cfg, **raw["steps"]}
    return cfg


def steps_accounts(raw: dict) -> list:
    items = raw.get("steps_accounts") or []
    cfg = {**st_code.DEFAULTS, **(raw.get("steps") or {})}
    out = []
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
        out.append(st_code.Account(
            name=name, email=email, password=password,
            code=str(item.get("code") or "").strip(),
            profile=profile_path, surname=surname,
        ))
    return out


# ---------- Занятия (все считаются активными) ----------

def find_all_conferences(driver) -> list[dict]:
    try:
        cards = driver.find_elements(
            "css selector", '[class*="ConferenceBase_root"]'
        )
    except WebDriverException:
        return []

    out = []
    for card in cards:
        try:
            if not card.is_displayed():
                continue
            full = _normalize(card.text)
            name_el = card.find_elements("css selector", '[class*="ConferenceBase_name"]')
            time_el = card.find_elements("css selector", '[class*="ConferenceBase_time"]')
            owner_el = card.find_elements("css selector", '[class*="ConferenceBase_owner"]')
            name = _normalize(name_el[0].text) if name_el else ""
            raw_time = _normalize(time_el[0].text) if time_el else ""
            owner = _normalize(owner_el[0].text) if owner_el else ""
            start = end = ""
            m = TIME_RANGE_RE.search(raw_time)
            if m:
                start, end = m.group(1), m.group(2)
            out.append({
                "name": name,
                "owner": owner,
                "raw_time": raw_time,
                "start": start,
                "end": end,
                "text": full,
                "status": "active",  # ВСЕ активны
            })
        except WebDriverException:
            continue
    return out


def wait_conferences(driver, timeout: float = 30.0, poll: float = 0.7) -> list[dict]:
    """Ждёт появления карточек занятий до timeout секунд."""
    deadline = time.time() + timeout
    last = 0
    while time.time() < deadline:
        items = find_all_conferences(driver)
        if items:
            return items
        # Иногда страница ещё грузится — логируем раз в 3 сек.
        if time.time() - last > 3.0:
            last = time.time()
            log("test", "Жду появления занятий...")
        time.sleep(poll)
    return []


def find_card(driver, name: str):
    for card in driver.find_elements("css selector", '[class*="ConferenceBase_root"]'):
        try:
            if not card.is_displayed():
                continue
            name_el = card.find_elements("css selector", '[class*="ConferenceBase_name"]')
            text = _normalize(name_el[0].text) if name_el else ""
            if text == name:
                return card
        except WebDriverException:
            continue
    return None


# ---------- Presence ----------

def check_presence(driver, student: dict | None = None, timeout: float = 5.0) -> bool:
    if student is not None:
        return kb_participants.student_is_present(driver, student, timeout=timeout)

    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            roots = driver.find_elements("css selector", "[class*='PresenceSelect_root']")
        except WebDriverException:
            roots = []
        for root in roots:
            try:
                for el in root.find_elements("css selector", "[class*='SelectLabel_label']"):
                    if _normalize(el.text).lower() == "да":
                        return True
            except WebDriverException:
                continue
        time.sleep(0.4)
    return False


# ---------- Поле кода ----------

def find_code_input(driver):
    for sel in (
        'input[name="code"][title="Код ученика"]',
        'input[name="code"]',
        '[class*="CodeInput"] input[name="code"]',
        '[class*="CodeInput"] input',
    ):
        try:
            for el in driver.find_elements("css selector", sel):
                return el
        except WebDriverException:
            continue
    return None


def verify_code_in_field(driver, student: dict, expected: str, timeout: float = 5.0) -> bool:
    """Проверяет поле кода именно этого ученика (цифры без разделителей)."""
    deadline = time.time() + timeout
    exp = "".join(ch for ch in expected if ch.isdigit())
    while time.time() < deadline:
        el = kb_participants._find_code_input(driver, student)
        if el is not None:
            try:
                value = "".join(
                    ch for ch in (el.get_attribute("value") or "") if ch.isdigit()
                )
                if value == exp:
                    return True
            except WebDriverException:
                pass
        time.sleep(0.3)
    return False


def find_steps_acc(accs, fio: str):
    surname = _normalize(fio).split(" ")[0].lower()
    for acc in accs:
        if (acc.surname or acc.name.split(" ")[0]).lower() == surname:
            return acc
    return None


# ---------- Запуск ----------

def launch_kb(raw: dict):
    cfg = kb_cfg(raw)
    accounts = kb_login.parse_accounts(cfg)
    if not accounts:
        raise SystemExit("Нет KB-аккаунтов.")
    acc = accounts[0]
    binary = kb_login.find_chrome_binary(cfg)
    kb_login.prepare_profile(acc)
    port = kb_login.free_port(int(cfg.get("debug_port_base") or 9222))
    kb_login.start_chrome_detached(acc, cfg, binary, port)
    kb_login.wait_debug_port(port, timeout=30)
    driver = kb_login.attach_driver(acc, cfg, binary, port)
    kb_login.set_window_mode(driver, str(cfg.get("window_mode") or "full"))

    try:
        import kb_keepalive

        interval = float(cfg.get("keepalive_interval") or 180.0)
        focus = bool(cfg.get("keepalive_focus", True))
        keepalive = kb_keepalive.start(
            port,
            interval=interval,
            logger=lambda message: log("keepalive", message),
            profile=acc.profile,
            focus=focus,
        )
        _KEEPALIVES.append(keepalive)
        log(
            "test",
            f"Keep-alive KB: действие раз в {interval:.0f} сек."
            + ("" if focus else " (без поднятия окна)"),
        )
    except Exception as exc:
        log("test", f"Keep-alive не запущен: {type(exc).__name__}: {exc}")

    return driver, acc, cfg, port


def login_kb(driver, acc, cfg) -> bool:
    if not kb_login.login_flow(driver, acc, cfg):
        log("test", "Вход не выполнен.")
        return False
    log("test", "OK: вход в KB выполнен.")
    return True


# ---------- Тесты ----------

def test_login(raw: dict) -> bool:
    log("test", "=== login: вход в KB ===")
    driver, acc, cfg, port = launch_kb(raw)
    ok = login_kb(driver, acc, cfg)
    log("test", f"Браузер оставлен на порту {port}.")
    return ok


def test_confs(raw: dict) -> bool:
    log("test", "=== confs: вход + чтение занятий ===")
    driver, acc, cfg, port = launch_kb(raw)
    if not login_kb(driver, acc, cfg):
        return False
    timeout = float(cfg.get("conferences_timeout") or 30.0)
    confs = wait_conferences(driver, timeout=timeout)
    if not confs:
        log("test", f"Занятия не появились за {timeout} сек.")
        return False
    log("test", f"Найдено занятий: {len(confs)}")
    for i, c in enumerate(confs, 1):
        t = f"{c['start']}–{c['end']}" if c["start"] and c["end"] else (c["raw_time"] or "—")
        log("test", f"  {i}. {c['name']} | {t} | {c['owner'] or '—'}")
    return True


def _pick_active(driver, timeout: float) -> dict | None:
    confs = wait_conferences(driver, timeout=timeout)
    if not confs:
        log("test", "Занятия не появились.")
        return None
    log("test", "Занятия:")
    for i, c in enumerate(confs, 1):
        t = f"{c['start']}–{c['end']}" if c["start"] and c["end"] else (c["raw_time"] or "—")
        log("test", f"  {i}. {c['name']} | {t}")
    try:
        raw = input("Номер занятия (Enter — первое): ").strip()
    except EOFError:
        raw = ""
    try:
        idx = 0 if not raw else int(raw) - 1
    except ValueError:
        log("test", f"Номер «{raw}» не распознан — беру первое занятие.")
        idx = 0
    if idx < 0 or idx >= len(confs):
        idx = 0
    return confs[idx]


def _open_and_students(driver, cfg, conf) -> list[dict] | None:
    card = find_card(driver, conf["name"])
    if card is None:
        log("test", "Карточка не найдена.")
        return None
    kb_login.human_click(driver, card, cfg)
    time.sleep(2.0)
    if not kb_participants.open_students_tab(driver, cfg):
        log("test", "Вкладка «Ученики» не открылась.")
        return None
    students = kb_participants.read_students(driver)
    if not students:
        log("test", "Ученики не найдены.")
        return None
    log("test", f"Учеников: {len(students)}")
    for s in students:
        log("test", f"  - {s['name']}")
    return students


def test_students(raw: dict) -> bool:
    log("test", "=== students: занятие + ученики ===")
    driver, acc, cfg, port = launch_kb(raw)
    if not login_kb(driver, acc, cfg):
        return False
    conf = _pick_active(driver, float(cfg.get("conferences_timeout") or 30.0))
    if conf is None:
        return False
    students = _open_and_students(driver, cfg, conf)
    return bool(students)


def test_steps(raw: dict, surname: str) -> bool:
    log("test", f"=== steps: код для «{surname}» ===")
    accs = steps_accounts(raw)
    target = None
    for acc in accs:
        if (acc.surname or acc.name.split(" ")[0]).lower() == surname.lower():
            target = acc
            break
    if target is None:
        log("test", f"Аккаунт с фамилией «{surname}» не найден. Доступны:")
        for acc in accs:
            log("test", f"  - {acc.surname or acc.name.split(' ')[0]}")
        return False
    log("test", f"Аккаунт: {target.name} ({target.email})")
    code = st_code.get_student_code(target, steps_cfg(raw))
    if code:
        log("test", f"Код получен: {code}")
        return True
    log("test", "Код не получен.")
    return False


def _process_student(driver, cfg, accs, s_cfg, student) -> dict:
    fio = student["name"]
    acc = find_steps_acc(accs, fio)
    if acc is None:
        log("test", f"  {fio}: нет steps-аккаунта.")
        return {"fio": fio, "code": None, "filled": False, "verified": False, "presence": False}
    code = st_code.get_student_code(acc, s_cfg)
    if not code:
        log("test", f"  {fio}: код не получен.")
        return {"fio": fio, "code": None, "filled": False, "verified": False, "presence": False}
    log("test", f"  {fio}: код {code}")
    filled = kb_participants.fill_student_code(driver, student, code, cfg)
    log("test", f"  {fio}: ввод {'OK' if filled else 'ERR'}")
    # fill_student_code возвращает True только когда сервер подтвердил код.
    verified = filled
    log("test", f"  {fio}: сервер {'ПОДТВЕРДИЛ' if verified else 'НЕ подтвердил'}")
    presence = kb_participants.student_is_present(driver, student) if verified else False
    log("test", f"  {fio}: Presence {'ДА' if presence else 'НЕ ДА'}")
    return {"fio": fio, "code": code, "filled": filled, "verified": verified, "presence": presence}


def test_fill(raw: dict, surname: str | None) -> bool:
    log("test", "=== fill: ввод кода ===")
    driver, acc, cfg, port = launch_kb(raw)
    if not login_kb(driver, acc, cfg):
        return False
    conf = _pick_active(driver, float(cfg.get("conferences_timeout") or 30.0))
    if conf is None:
        return False
    students = _open_and_students(driver, cfg, conf)
    if not students:
        return False
    if surname:
        target = next(
            (s for s in students if s["name"].split(" ")[0].lower() == surname.lower()),
            None,
        )
        if target is None:
            log("test", f"Ученик «{surname}» не найден.")
            return False
        students = [target]

    accs = steps_accounts(raw)
    r = _process_student(driver, cfg, accs, steps_cfg(raw), students[0])
    return r["filled"] and r["verified"] and r["presence"]


def test_all(raw: dict) -> bool:
    log("test", "=== all: полный сценарий ===")
    driver, acc, cfg, port = launch_kb(raw)
    if not login_kb(driver, acc, cfg):
        return False
    conf = _pick_active(driver, float(cfg.get("conferences_timeout") or 30.0))
    if conf is None:
        return False
    students = _open_and_students(driver, cfg, conf)
    if not students:
        return False
    accs = steps_accounts(raw)
    cfg_steps = steps_cfg(raw)
    results = [_process_student(driver, cfg, accs, cfg_steps, st) for st in students]
    log("test", "=== ИТОГ ===")
    for r in results:
        ok = r["filled"] and r["verified"] and r["presence"]
        log("test", f"  [{'OK' if ok else 'ПРОБЛЕМА'}] {r['fio']} | код: {r['code'] or '—'} "
                    f"| сервер: {'ДА' if r['verified'] else 'НЕТ'} "
                    f"| Presence: {'ДА' if r['presence'] else 'НЕТ'}")
    return all(r["filled"] and r["verified"] and r["presence"] for r in results)


# ---------- main ----------

USAGE = """
Использование: python test_kb.py <режим> [аргумент]

Режимы:
  login             — вход в KB
  confs             — вход + чтение занятий (ждёт появления)
  students          — вход + выбор занятия + вкладка «Ученики» + ФИО
  steps <Фамилия>   — получить код со steps для указанной фамилии
  fill [Фамилия]    — вход + занятие + ученики + ввод кода
  all               — полный сценарий

После любого режима, где открывался KB, скрипт остаётся в режиме
keep-alive (если keep_open=true и watch_after=true): страница KB
раз в keepalive_interval секунд получает действие и фокус окна.
Выход — Ctrl+C.
"""


def _watch_after_test(raw: dict) -> None:
    """Оставляет вкладку KB в фокусе после теста (keep_open + watch_after)."""
    if not _KEEPALIVES:
        return
    cfg = kb_cfg(raw)
    if not bool(cfg.get("keep_open", True)) or not bool(cfg.get("watch_after", True)):
        for keepalive in _KEEPALIVES:
            keepalive.stop()
        return

    interval = float(cfg.get("keepalive_interval") or 180.0)
    print()
    log(
        "test",
        f"Браузер KB оставлен открытым. Keep-alive раз в {interval:.0f} сек.",
    )
    log("test", "Страница в фокусе, сессия не завершится. Ctrl+C — выход.")
    try:
        while True:
            time.sleep(1.0)
    except KeyboardInterrupt:
        print()
        log("test", "Ctrl+C — останавливаю keep-alive.")
    finally:
        for keepalive in _KEEPALIVES:
            keepalive.stop()


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    if len(sys.argv) < 2:
        print(USAGE)
        return 1

    mode = sys.argv[1].lower()
    arg = sys.argv[2] if len(sys.argv) > 2 else ""
    raw = load_raw()

    if mode == "login":
        ok = test_login(raw)
    elif mode == "confs":
        ok = test_confs(raw)
    elif mode == "students":
        ok = test_students(raw)
    elif mode == "steps":
        if not arg:
            print("Укажите фамилию: python test_kb.py steps Рулев")
            return 1
        ok = test_steps(raw, arg)
    elif mode == "fill":
        ok = test_fill(raw, arg or None)
    elif mode == "all":
        ok = test_all(raw)
    else:
        print(USAGE)
        return 1

    _watch_after_test(raw)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())