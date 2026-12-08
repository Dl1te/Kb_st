from __future__ import annotations


import json
import time
from typing import Any

from selenium.common.exceptions import (
    ElementClickInterceptedException,
    StaleElementReferenceException,
    WebDriverException,
)

TAB_BUTTON_SELECTOR = "button.Tabs_item__nb8WB, button[class*='Tabs_item']"
TAB_ACTIVE_CLASS_MARKER = "Tabs_active"
TAB_LABEL_SELECTOR = "span[class*='Tabs_label']"

STUDENT_NAME_SELECTOR = "[class*='DetailsParticipants_name']"

CODE_INPUT_SELECTORS = (
    'input[name="code"][title="Код ученика"]',
    'input[name="code"]',
    '[class*="CodeInput_root"] input[name="code"]',
    '[class*="CodeInput"] input',
)

CODE_FILLED_ATTR = "data-mx-code-filled"


def _normalize(value: Any) -> str:
    return " ".join(str(value or "").split())


def _human_click(driver, element, cfg=None):
    try:
        driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", element)
    except WebDriverException:
        pass
    try:
        element.click()
    except (ElementClickInterceptedException, WebDriverException):
        try:
            driver.execute_script("arguments[0].click();", element)
        except WebDriverException:
            return False
    return True


def _human_type(driver, element, text: str, cfg=None):
    try:
        import kb_login
        kb_login.human_type(driver, element, text, cfg)
    except Exception:
        for ch in text:
            element.send_keys(ch)
            time.sleep(0.06)



def find_students_tab(driver):
    try:
        buttons = driver.find_elements(
            "css selector", TAB_BUTTON_SELECTOR
        )
    except WebDriverException:
        return None

    for btn in buttons:
        try:
            if not btn.is_displayed():
                continue
            label_el = btn.find_elements("css selector", TAB_LABEL_SELECTOR)
            label = _normalize(label_el[0].text) if label_el else _normalize(btn.text)
            if label.lower().startswith("ученик"):
                return btn
        except WebDriverException:
            continue
    return None


def open_students_tab(driver, cfg=None) -> bool:
    btn = find_students_tab(driver)
    if btn is None:
        return False

    try:
        classes = btn.get_attribute("class") or ""
        if TAB_ACTIVE_CLASS_MARKER in classes:
            return True
    except WebDriverException:
        pass

    if not _human_click(driver, btn, cfg):
        return False

    deadline = time.time() + 10.0
    while time.time() < deadline:
        try:
            if driver.find_elements("css selector", STUDENT_NAME_SELECTOR):
                return True
        except WebDriverException:
            pass
        time.sleep(0.4)
    return False



def read_students(driver) -> list[dict[str, Any]]:
    try:
        nodes = driver.find_elements("css selector", STUDENT_NAME_SELECTOR)
    except WebDriverException:
        return []

    students: list[dict[str, Any]] = []
    for idx, node in enumerate(nodes):
        try:
            if not node.is_displayed():
                continue
            name = _normalize(node.text)
            if not name:
                continue
            container = node
            try:
                container = node.find_element(
                    "xpath",
                    "ancestor::*[contains(@class,'DetailsParticipants_item')][1]",
                )
            except WebDriverException:
                try:
                    container = node.find_element(
                        "xpath",
                        "ancestor::*[contains(@class,'DetailsParticipants') "
                        "or contains(@class,'Participant') "
                        "or contains(@class,'Student')][1]",
                    )
                except WebDriverException:
                    container = node

            students.append(
                {
                    "index": idx,
                    "name": name,
                    "name_element": node,
                    "container": container,
                }
            )
        except WebDriverException:
            continue
    return students


def _find_code_input(driver, student: dict):
    container = student.get("container")
    if container is not None:
        for sel in CODE_INPUT_SELECTORS:
            try:
                found = container.find_elements("css selector", sel)
                if found:
                    return found[0]
            except WebDriverException:
                break

    name = _normalize(student.get("name"))
    if name:
        try:
            return driver.execute_script(
                """
                const name = String(arguments[0] || '').trim();
                const inputs = [...document.querySelectorAll('input[name="code"]')];
                for (const el of inputs) {
                  const row = el.closest("[class*='DetailsParticipants_item']");
                  if (row && (row.innerText || '').trim().startsWith(name)) {
                    return el;
                  }
                }
                return null;
                """,
                name,
            )
        except WebDriverException:
            pass

    for sel in CODE_INPUT_SELECTORS:
        try:
            found = driver.find_elements("css selector", sel)
            if found:
                return found[0]
        except WebDriverException:
            continue
    return None


def _enable_code_input(driver, element) -> None:
    try:
        driver.execute_script(
            """
            const el = arguments[0];
            el.removeAttribute('disabled');
            el.disabled = false;
            el.readOnly = false;
            el.focus();
            el.dispatchEvent(new Event('input', {bubbles: true}));
            """,
            element,
        )
    except WebDriverException:
        pass


def _clear_code_input(driver, element) -> None:
    try:
        element.clear()
    except WebDriverException:
        pass
    try:
        driver.execute_script(
            """
            const el = arguments[0];
            const proto = el instanceof HTMLTextAreaElement
                ? window.HTMLTextAreaElement.prototype
                : window.HTMLInputElement.prototype;
            const setter = Object.getOwnPropertyDescriptor(proto, 'value').set;
            setter.call(el, '');
            el.dispatchEvent(new Event('input',  {bubbles: true}));
            el.dispatchEvent(new Event('change', {bubbles: true}));
            """,
            element,
        )
    except WebDriverException:
        pass


def read_presence(driver, student: dict) -> str | None:
    name = _normalize(student.get("name"))
    try:
        rows = driver.find_elements(
            "css selector", "[class*='DetailsParticipants_item']"
        )
    except WebDriverException:
        return None
    for row in rows:
        try:
            name_el = row.find_elements("css selector", STUDENT_NAME_SELECTOR)
            if name_el and _normalize(name_el[0].text) != name:
                continue
            labels = row.find_elements(
                "css selector", "[class*='SelectLabel_label']"
            )
            if labels:
                return _normalize(labels[0].text)
        except WebDriverException:
            continue
    return None


def student_is_present(driver, student: dict, timeout: float = 4.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        value = read_presence(driver, student)
        if value is not None:
            return value.strip().lower() == "да"
        time.sleep(0.25)
    return False


def _digits(value: Any) -> str:
    return "".join(ch for ch in str(value or "") if ch.isdigit())


_API_WATCH_JS = """
if (!window.__mxVerifyLog) {
  window.__mxVerifyLog = [];
  const origFetch = window.fetch;
  window.fetch = async function(...args) {
    const res = await origFetch.apply(this, args);
    try {
      const url = String((args[0] && args[0].url) || args[0]);
      if (url.indexOf('/verification-code') !== -1) {
        const text = await res.clone().text();
        let data = null;
        try { data = JSON.parse(text); } catch (e) {}
        let success = null;
        if (data && typeof data === 'object') {
          if ('verification-success' in data) success = data['verification-success'];
          else if ('verificationSuccess' in data) success = data.verificationSuccess;
        }
        window.__mxVerifyLog.push({
          url: url, status: res.status, body: text,
          success: success, ts: Date.now()
        });
      }
    } catch (e) {}
    return res;
  };
}
"""


def _install_api_watch(driver) -> None:
    try:
        driver.execute_script(_API_WATCH_JS)
    except WebDriverException:
        pass


def _read_verify_results(driver, since_ms: int) -> list[dict]:
    try:
        items = driver.execute_script("return window.__mxVerifyLog || [];") or []
    except WebDriverException:
        return []
    out = []
    for item in items:
        try:
            if int(item.get("ts") or 0) >= since_ms:
                out.append(item)
        except (TypeError, ValueError):
            continue
    return out


def _mark_filled(driver, student: dict, code: str) -> None:
    element = _find_code_input(driver, student)
    if element is None:
        return
    try:
        driver.execute_script(
            "arguments[0].setAttribute(arguments[1], arguments[2]);",
            element, CODE_FILLED_ATTR, code,
        )
    except WebDriverException:
        pass


def fill_student_code(driver, student: dict, code: str, cfg=None) -> bool:
    if not code:
        return False

    element = _find_code_input(driver, student)
    if element is None:
        return False

    try:
        driver.execute_script(
            "arguments[0].scrollIntoView({block: 'center'});", element
        )
    except WebDriverException:
        pass

    try:
        if element.get_attribute(CODE_FILLED_ATTR) == code:
            return True
    except WebDriverException:
        pass

    _install_api_watch(driver)
    started_ms = int(time.time() * 1000)

    _enable_code_input(driver, element)
    _clear_code_input(driver, element)
    time.sleep(0.1)
    _human_type(driver, element, code, cfg)

    verified: bool | None = None
    deadline = time.time() + 8.0
    while time.time() < deadline:
        for item in _read_verify_results(driver, started_ms):
            success = item.get("success")
            if success is True:
                verified = True
                break
            if success is False:
                verified = False
                break
        if verified is not None:
            break
        time.sleep(0.25)

    if verified is True:
        _mark_filled(driver, student, code)
        return True
    if verified is False:
        return False

    try:
        value = element.get_attribute("value") or ""
    except (StaleElementReferenceException, WebDriverException):
        _mark_filled(driver, student, code)
        return True
    if _digits(value) == _digits(code):
        _mark_filled(driver, student, code)
        return True
    return False



def process_students(
    driver,
    codes: dict[str, str],
    cfg=None,
    logger=None,
) -> list[dict[str, Any]]:
    def _log(msg: str) -> None:
        if logger is not None:
            logger(msg)
        else:
            print(msg, flush=True)

    if not open_students_tab(driver, cfg):
        _log("Не удалось открыть вкладку «Ученики».")
        return []

    students = read_students(driver)
    if not students:
        _log("Ученики не найдены на вкладке.")
        return []

    _log(f"Учеников на занятии: {len(students)}")
    report: list[dict[str, Any]] = []

    for st in students:
        name = st["name"]
        code = codes.get(name)
        if not code:
            _log(f"  — {name}: кода нет, пропуск")
            report.append({"name": name, "code": None, "filled": False, "error": "no_code"})
            continue
        ok = fill_student_code(driver, st, code, cfg)
        _log(f"  {'OK' if ok else 'ERR'} {name}: код введён"
             if ok else f"  ERR {name}: не удалось ввести код")
        report.append({"name": name, "code": code, "filled": ok, "error": None if ok else "fill_failed"})
        time.sleep(0.3)

    return report
