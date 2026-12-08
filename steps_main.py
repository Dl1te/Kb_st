from __future__ import annotations

"""
steps_main.py — только коды учеников со steps.2035.university.

Что делает:
  1. Читает аккаунты из config.json (accounts).
  2. Для каждого аккаунта по очереди:
       - запускает Chrome с его постоянным профилем;
       - при необходимости логинится через Leader-ID (капча — вручную);
       - открывает https://steps.2035.university/account/verify-code?context=kb-2026;
       - читает код вида XX-XX-XX;
       - закрывает браузер.
  3. Печатает итоговую таблицу и сохраняет её в codes.json.

Запуск:
    python steps_main.py                 # все включённые аккаунты
    python steps_main.py --only Якушкин  # один аккаунт (по ФИО/email)
    python steps_main.py --list          # показать аккаунты
    python steps_main.py --keep-open     # не закрывать браузеры
    python steps_main.py --timeout 180   # таймаут на аккаунт, сек.
"""

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

import st_code

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = st_code.CONFIG_PATH
RESULTS_PATH = ROOT / "codes.json"


def _reconfigure_stdout() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


def _match(account: st_code.Account, query: str) -> bool:
    needle = query.strip().lower()
    if not needle:
        return True
    haystack = " ".join(
        (account.name, account.surname, account.email)
    ).lower()
    return needle in haystack


def _print_header(cfg: dict, accounts: list[st_code.Account]) -> None:
    print("=" * 68)
    print("STEPS: чтение кодов подтверждения")
    print(f"Страница: {cfg['steps_url']}")
    print(f"Аккаунтов: {len(accounts)}")
    for number, account in enumerate(accounts, start=1):
        print(f"  {number}. {account.name} <{account.email}>")
    print("=" * 68)


def _save_results(results: list[dict[str, Any]]) -> None:
    payload = {
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "accounts": results,
    }
    try:
        RESULTS_PATH.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        print(f"\nРезультаты сохранены: {RESULTS_PATH}")
    except OSError as exc:
        print(f"\nНе удалось сохранить {RESULTS_PATH}: {exc}")


def _print_summary(results: list[dict[str, Any]]) -> None:
    print("\n" + "=" * 68)
    print("ИТОГИ")
    print("=" * 68)
    for item in results:
        if item.get("ok"):
            print(f"  OK   {item['name']}: {item['code']}")
        else:
            reason = item.get("error") or "код не получен"
            print(f"  --   {item['name']}: {reason}")
    print("=" * 68)

    failed = [item["name"] for item in results if not item.get("ok")]
    if not failed:
        print("Все коды получены.")
    else:
        print("Без кода: " + ", ".join(failed))
        print("Повторите запуск: python steps_main.py --only \"Фамилия\"")


def main(argv: list[str] | None = None) -> int:
    _reconfigure_stdout()

    parser = argparse.ArgumentParser(
        description="Чтение кодов учеников со steps.2035.university",
    )
    parser.add_argument(
        "-o", "--only", default="",
        help="ФИО или email одного аккаунта (подстрока, без учёта регистра)",
    )
    parser.add_argument(
        "--list", action="store_true",
        help="только показать аккаунты из config.json",
    )
    parser.add_argument(
        "--keep-open", action="store_true",
        help="не закрывать браузеры после чтения кода",
    )
    parser.add_argument(
        "--timeout", type=float, default=None,
        help="таймаут на один аккаунт в секундах",
    )
    args = parser.parse_args(argv)

    cfg = st_code.load_config(CONFIG_PATH)
    include_disabled = bool(args.only.strip())
    accounts = st_code.parse_accounts(cfg, include_disabled=include_disabled)

    if args.only.strip():
        accounts = [a for a in accounts if _match(a, args.only)]
        if not accounts:
            print(f"Аккаунт по запросу «{args.only}» не найден в config.json.")
            return 2

    if not accounts:
        print("В config.json нет включённых аккаунтов с email/password.")
        return 2

    if args.list:
        _print_header(cfg, accounts)
        return 0

    cfg["keep_open"] = bool(args.keep_open)
    timeout = args.timeout or float(cfg.get("total_timeout") or 120.0)

    _print_header(cfg, accounts)

    results: list[dict[str, Any]] = []
    for number, account in enumerate(accounts, start=1):
        print("\n" + "=" * 68)
        print(f"Аккаунт {number}/{len(accounts)}: {account.name}")
        print("=" * 68)

        started = time.time()
        code = st_code.get_student_code(account, cfg, timeout=timeout)
        elapsed = round(time.time() - started, 1)

        results.append({
            "name": account.name,
            "email": account.email,
            "profile": str(account.profile),
            "code": code or "",
            "ok": bool(code),
            "seconds": elapsed,
        })
        _save_results(results)

    _print_summary(results)
    return 0 if all(item["ok"] for item in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
