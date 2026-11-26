#!/usr/bin/env python3
"""Трекер графіка погодинних відключень Львівобленерго → Telegram.

Кожен запуск:
  1. забирає графік з API сайту poweron.loe.lviv.ua (блоки «Today» і «Tomorrow»);
  2. бере рядки лише ваших груп (LOE_GROUPS, типово 3.1);
  3. порівнює з попереднім станом у state.json;
  4. пише в Telegram, якщо з'явився графік на новий день, змінився графік
     вашої групи, графік зник із сайту або сайт довго недоступний.

Лише стандартна бібліотека Python 3.9+.

Змінні середовища:
  TELEGRAM_BOT_TOKEN  токен бота від @BotFather
  TELEGRAM_CHAT_ID    ваш chat id (або id групи)
  LOE_GROUPS          групи через кому: "3.1" або "3.1, 1.2" (типово 3.1)
  LOE_STATE_FILE      шлях до файлу стану (типово state.json поруч зі скриптом)

Перевірка без надсилання:  python3 loe_tracker.py --dry-run
"""

from __future__ import annotations

import argparse
import copy
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

API_URL = "https://api.loe.lviv.ua/api/menus?page=1&type=photo-grafic"
SITE_URL = "https://poweron.loe.lviv.ua/"
KYIV = ZoneInfo("Europe/Kyiv")
DEFAULT_GROUPS = "3.1"

FETCH_ATTEMPTS = 3
RETRY_DELAYS_S = (5, 15)
HTTP_TIMEOUT_S = 20
MAX_RESPONSE_BYTES = 5 * 1024 * 1024

# Скільки сайт має бути недоступним, перш ніж попередити в Telegram.
FAILURE_ALERT_AFTER = timedelta(hours=1)
# Скільки графік має бути відсутнім на сайті, щоб вважати його знятим
# (коротші зникнення трапляються, поки ЛОЕ оновлює сторінку).
REMOVAL_CONFIRM_AFTER = timedelta(minutes=25)

STATE_VERSION = 1
WEEKDAYS = ("пн", "вт", "ср", "чт", "пт", "сб", "нд")

_BREAK_TAG_RE = re.compile(r"<\s*(?:br|/p|/div|/li|/tr|/h[1-6])\b[^>]*>", re.IGNORECASE)
_TAG_RE = re.compile(r"<[^>]*>")
_SPACE_RE = re.compile(r"\s+")
_GROUP_RE = re.compile(r"^(?:Група|Підгрупа|Черга)\s+(\d+\.\d+)\s*[.:]?\s*(.*)$", re.IGNORECASE)
_RANGE_RE = re.compile(r"(\d{1,2}):(\d{2})\s*(?:до|-|–|—)\s*(\d{1,2}):(\d{2})")
_POWER_ON_RE = re.compile(r"(?:Електроенергія|Світло)\s+є", re.IGNORECASE)
_DATE_RE = re.compile(r"(\d{1,2})\.(\d{1,2})\.(\d{4})")
_AS_OF_RE = re.compile(r"станом на\s*(\d{1,2}):(\d{2})\s*(\d{1,2})\.(\d{1,2})\.(\d{4})", re.IGNORECASE)
_HEADER_RE = re.compile(
    r"^Графік\s+погодинних\s+(?:відключень|вимкнень)(?:\s+електроенергії)?\s+на\s+"
    r"\d{1,2}\.\d{1,2}\.\d{4}\s*[.:]?$",
    re.IGNORECASE,
)
_GROUP_ID_RE = re.compile(r"^\d+\.\d+$")


class SourceError(Exception):
    """Графік не вдалося отримати або розібрати."""


class TelegramError(Exception):
    """Telegram не прийняв повідомлення."""


# ───────────────────────────── розбір API ─────────────────────────────

def html_to_lines(raw: str) -> list[str]:
    text = _BREAK_TAG_RE.sub("\n", raw)
    text = _TAG_RE.sub("", text)
    text = html.unescape(text).replace("\xa0", " ")
    lines = []
    for line in text.splitlines():
        line = _SPACE_RE.sub(" ", line).strip()
        if line:
            lines.append(line)
    return lines


def parse_intervals(text: str) -> list[list[str]] | None:
    """[["09:30", "13:00"], ...]; [] — світло є весь день; None — текст не розпізнано."""
    ranges = [
        [f"{int(h1):02d}:{m1}", f"{int(h2):02d}:{m2}"]
        for h1, m1, h2, m2 in _RANGE_RE.findall(text)
    ]
    if ranges:
        return ranges
    if _POWER_ON_RE.search(text):
        return []
    return None


def _safe_date(d: str, m: str, y: str) -> date | None:
    try:
        return date(int(y), int(m), int(d))
    except ValueError:
        return None


def parse_item(item: dict, today: date) -> dict | None:
    """Розбирає один блок графіка (Today/Tomorrow). None — блок порожній."""
    raw = item.get("rawHtml") or item.get("rawMobileHtml") or ""
    if not isinstance(raw, str) or not raw.strip():
        return None
    day: date | None = None
    as_of: datetime | None = None
    groups: dict[str, str] = {}
    notes: list[str] = []
    for line in html_to_lines(raw):
        m = _AS_OF_RE.search(line)
        if m:
            hh, mm, d, mo, y = m.groups()
            try:
                as_of = datetime(int(y), int(mo), int(d), int(hh), int(mm))
            except ValueError:
                pass
            continue
        m = _GROUP_RE.match(line)
        if m:
            groups[m.group(1)] = m.group(2).strip()
            continue
        if day is None:
            m = _DATE_RE.search(line)
            if m:
                day = _safe_date(*m.groups())
        if _HEADER_RE.match(line):
            continue
        notes.append(line)
    name = str(item.get("name") or "").strip().lower()
    if not groups and (not notes or name not in ("today", "tomorrow")):
        # Без рядків груп враховуємо лише блоки Today/Tomorrow (там може бути
        # оголошення про скасування), а не будь-який інший текст сайту.
        return None
    if day is None:
        if name == "today":
            day = today
        elif name == "tomorrow":
            day = today + timedelta(days=1)
        else:
            return None
    return {"date": day, "as_of": as_of, "groups": groups, "notes": notes}


def iter_schedule_items(payload) -> list[dict]:
    if isinstance(payload, dict):
        menus = payload.get("hydra:member")
        if menus is None:
            menus = payload.get("member")
        if menus is None and isinstance(payload.get("menuItems"), list):
            menus = [payload]
    elif isinstance(payload, list):
        menus = payload
    else:
        menus = None
    if not isinstance(menus, list):
        raise SourceError("неочікувана структура відповіді API")
    items = []
    for menu in menus:
        if not isinstance(menu, dict) or menu.get("type") not in (None, "photo-grafic"):
            continue
        if isinstance(menu.get("menuItems"), list):
            items.extend(
                i for i in menu["menuItems"] if isinstance(i, dict) and not i.get("parent")
            )
    if not items:
        raise SourceError("у відповіді API немає блоків графіка")
    return items


def build_snapshot(payload, today: date) -> dict[date, dict]:
    """{дата: розібраний графік} для сьогодні й наступних днів."""
    snapshot: dict[date, dict] = {}
    for item in iter_schedule_items(payload):
        parsed = parse_item(item, today)
        if parsed is None or parsed["date"] < today:
            continue
        prev = snapshot.get(parsed["date"])
        if prev is None or (parsed["as_of"] or datetime.min) > (prev["as_of"] or datetime.min):
            snapshot[parsed["date"]] = parsed
    return snapshot


def group_value(info: dict, group: str) -> dict:
    if info["groups"]:
        if group not in info["groups"]:
            raise SourceError(
                f"у графіку на {info['date']:%d.%m} немає рядка для групи {group} "
                "(можливо, змінився формат сайту)"
            )
        text = info["groups"][group]
        return {"text": text, "intervals": parse_intervals(text)}
    # Графік без рядків груп — оголошення (наприклад, про скасування).
    return {"text": " ".join(info["notes"]), "intervals": None}


# ─────────────────────────── форматування ───────────────────────────

def _to_min(t: str) -> int:
    h, m = t.split(":")
    return int(h) * 60 + int(m)


def total_minutes(intervals: list[list[str]]) -> int:
    total = 0
    for start, end in intervals:
        a, b = _to_min(start), _to_min(end)
        if b <= a:
            b += 24 * 60
        total += b - a
    return total


def fmt_duration(minutes: int) -> str:
    h, m = divmod(max(int(minutes), 0), 60)
    if h and m:
        return f"{h} год {m} хв"
    if h:
        return f"{h} год"
    return f"{m} хв"


def _esc(text: str) -> str:
    """Екранування для Telegram HTML (лише &, <, >)."""
    return html.escape(text, quote=False)


def short(val: dict) -> str:
    iv = val.get("intervals")
    if iv is None:
        return _esc(val.get("text") or "")
    if not iv:
        return "світло є весь день"
    return ", ".join(f"{a}–{b}" for a, b in iv)


def _with_total(val: dict) -> str:
    iv = val.get("intervals")
    if iv:
        return f"{short(val)} (разом {fmt_duration(total_minutes(iv))})"
    return short(val)


def _inline(val: dict) -> str:
    iv = val.get("intervals")
    if iv is None:
        return short(val)
    if not iv:
        return "світло є весь день ✅"
    return f"без світла {_with_total(val)}"


def _detailed(val: dict) -> str:
    iv = val.get("intervals")
    if iv is None:
        return "ℹ️ " + short(val)
    if not iv:
        return "✅ Світло є весь день"
    return f"🔌 Без світла: {_with_total(val)}"


def _day_label(day: date, today: date) -> str:
    wd = WEEKDAYS[day.weekday()]
    if day == today:
        return f"сьогодні, {wd} {day:%d.%m}"
    if day == today + timedelta(days=1):
        return f"завтра, {wd} {day:%d.%m}"
    return f"{wd} {day:%d.%m}"


def _as_of_line(as_of: datetime | None) -> str:
    return f"\n<i>станом на {as_of:%H:%M %d.%m}</i>" if as_of else ""


SITE_LINK = f'<a href="{SITE_URL}">poweron.loe.lviv.ua</a>'


def msg_new_schedule(group, day, today, val, as_of) -> str:
    return (
        f"📅 <b>Графік на {_day_label(day, today)}</b> · група {group}\n"
        f"{_detailed(val)}{_as_of_line(as_of)}"
    )


def msg_changed(group, day, today, old, new, as_of) -> str:
    return (
        f"⚡ <b>Зміна графіка на {_day_label(day, today)}</b> · група {group}\n"
        f"Було: {short(old)}\n"
        f"Стало: {_with_total(new)}{_as_of_line(as_of)}\n"
        f"{SITE_LINK}"
    )


def msg_removed(group, day, today, old) -> str:
    return (
        f"❔ <b>Графік на {_day_label(day, today)} зник із сайту</b> · група {group}\n"
        f"Можливо, його скасували. Останній відомий: {short(old)}.\n"
        f"Перевірте {SITE_LINK}"
    )


def msg_reappeared(group, day, today, old, new, as_of) -> str:
    text = (
        f"📅 <b>Графік на {_day_label(day, today)} знову на сайті</b> · група {group}\n"
        f"{_detailed(new)}"
    )
    if not same(old, new):
        text += f"\nДо зникнення було: {short(old)}"
    return text + _as_of_line(as_of)


def _schedule_lines(groups, values, today) -> list[str]:
    """Рядки «• Сьогодні, ср 26.11: ...» для кожної групи на сьогодні й завтра."""
    lines = []
    tomorrow = today + timedelta(days=1)
    for g in groups:
        lines.append(f"\nГрупа {g}:")
        days = sorted(set(values[g]) | {today, tomorrow})
        for day in days:
            label = _day_label(day, today)
            label = label[:1].upper() + label[1:]
            val = values[g].get(day)
            lines.append(f"• {label}: {_inline(val) if val else 'графік ще не опубліковано'}")
    return lines


def msg_welcome(groups, values, today) -> str:
    lines = ["✅ <b>Трекер графіків Львівобленерго запущено</b>"]
    lines += _schedule_lines(groups, values, today)
    lines.append("\nНапишу, коли з’явиться графік на новий день або зміниться чинний.")
    return "\n".join(lines)


def msg_report(groups, values, today, as_of: datetime | None = None) -> str:
    """Відповідь на ручний запит: поточний графік без порівняння зі станом."""
    lines = ["📊 <b>Поточний графік</b>"]
    lines += _schedule_lines(groups, values, today)
    if as_of:
        lines.append(f"\n<i>станом на {as_of:%H:%M %d.%m}</i> · {SITE_LINK}")
    else:
        lines.append(f"\n{SITE_LINK}")
    return "\n".join(lines)


def msg_report_failed(error: str) -> str:
    return (
        "⚠️ <b>Не вдалося отримати графік</b>\n"
        f"Помилка: {_esc(error)}\n"
        f"Спробуйте ще раз за кілька хвилин або гляньте {SITE_LINK}."
    )


def msg_first_run_failed(error: str) -> str:
    return (
        "⚠️ <b>Трекер запущено, але графік отримати не вдалося</b>\n"
        f"Помилка: {_esc(error)}\n"
        "Спробую знову під час наступних перевірок. Якщо так буде й далі, "
        "див. розділ «Якщо щось не працює» в README."
    )


def msg_failing(error: str, duration: timedelta) -> str:
    return (
        "⚠️ <b>Не вдається отримати графік Львівобленерго</b> "
        f"вже {fmt_duration(duration.total_seconds() // 60)}.\n"
        f"Остання помилка: {_esc(error)}\n"
        f"Поки що перевіряйте {SITE_LINK} вручну."
    )


def msg_recovered() -> str:
    return "✅ Зв’язок із сайтом Львівобленерго відновлено, стежу за графіком далі."


# ───────────────────────────── логіка стану ─────────────────────────────

def _norm(text) -> str:
    return _SPACE_RE.sub(" ", str(text or "")).strip().rstrip(".").lower()


def same(a: dict, b: dict) -> bool:
    if a.get("intervals") is not None and b.get("intervals") is not None:
        return a["intervals"] == b["intervals"]
    return _norm(a.get("text")) == _norm(b.get("text"))


def _entry(val: dict, as_of: datetime | None) -> dict:
    return {
        "intervals": val["intervals"],
        "text": val["text"],
        "as_of": as_of.isoformat(timespec="minutes") if as_of else None,
    }


def _parse_dt(value) -> datetime | None:
    try:
        return datetime.fromisoformat(value) if value else None
    except (TypeError, ValueError):
        return None


def _parse_date(value) -> date | None:
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        return None


def _handle_failure(state: dict, health: dict, error: str, now: datetime, messages: list[str]):
    since = _parse_dt(health.get("failing_since"))
    if since is None:
        # Стан змінюємо лише на початку збою та при попередженні,
        # щоб не комітити state.json кожні 10 хвилин.
        health["failing_since"] = now.isoformat(timespec="seconds")
        health["error"] = error
        if not state.get("initialized") and not health.get("init_notified"):
            messages.append(msg_first_run_failed(error))
            health["init_notified"] = True
    elif not health.get("alerted") and now - since >= FAILURE_ALERT_AFTER:
        messages.append(msg_failing(error, now - since))
        health["alerted"] = True
        health["error"] = error


def process(state: dict | None, payload, error: str | None, now: datetime, groups: list[str]):
    """Чиста функція: повертає (новий стан, повідомлення для Telegram, рядки логу)."""
    state = copy.deepcopy(state) if state else {}
    state["version"] = STATE_VERSION
    today = now.date()
    messages: list[str] = []
    log: list[str] = []

    # Раз на місяць стан змінюється сам: workflow робить коміт, і GitHub
    # не вимикає розклад через 60 днів без активності в репозиторії.
    state["keepalive"] = now.strftime("%Y-%m")

    snapshot: dict[date, dict] = {}
    values: dict[str, dict[date, dict]] = {}
    if error is None:
        try:
            snapshot = build_snapshot(payload, today)
            values = {g: {d: group_value(info, g) for d, info in snapshot.items()} for g in groups}
        except SourceError as e:
            error = str(e)

    health = state.setdefault("health", {})
    if error is not None:
        log.append(f"ПОМИЛКА: {error}")
        _handle_failure(state, health, error, now, messages)
        return state, messages, log

    first_run = not state.get("initialized")
    if health:
        if health.get("alerted") and not first_run:
            messages.append(msg_recovered())
        health.clear()

    if not snapshot:
        log.append("на сайті зараз немає графіків на сьогодні чи завтра")

    gstate = state.setdefault("groups", {})
    for g in list(gstate):
        if g not in groups:
            del gstate[g]

    for g in groups:
        days = gstate.setdefault(g, {})
        for key in list(days):
            d = _parse_date(key)
            if d is None or d < today:
                del days[key]

        for day in sorted(values[g]):
            val = values[g][day]
            as_of = snapshot[day]["as_of"]
            key = day.isoformat()
            old = days.get(key)
            log.append(
                f"група {g}, {day:%d.%m}: {short(val)}"
                + (f" (станом на {as_of:%H:%M %d.%m})" if as_of else "")
            )

            if old is None:
                days[key] = _entry(val, as_of)
                if not first_run:
                    messages.append(msg_new_schedule(g, day, today, val, as_of))
                continue

            if old.get("missing_since"):
                notified = old.pop("removed_notified", False)
                old.pop("missing_since", None)
                if notified:
                    messages.append(msg_reappeared(g, day, today, old, val, as_of))
                    days[key] = _entry(val, as_of)
                    continue

            old_as_of = _parse_dt(old.get("as_of"))
            if as_of and old_as_of and as_of < old_as_of:
                log.append("  ↳ сайт віддав старішу публікацію, ігнорую")
                continue

            if not same(old, val):
                messages.append(msg_changed(g, day, today, old, val, as_of))
                days[key] = _entry(val, as_of)

        for key, old in days.items():
            day = _parse_date(key)
            if day in values[g]:
                continue
            missing_since = _parse_dt(old.get("missing_since"))
            if missing_since is None:
                old["missing_since"] = now.isoformat(timespec="seconds")
                log.append(f"група {g}, {day:%d.%m}: графік зник із сайту, чекаю підтвердження")
            elif not old.get("removed_notified") and now - missing_since >= REMOVAL_CONFIRM_AFTER:
                messages.append(msg_removed(g, day, today, old))
                old["removed_notified"] = True

    if first_run:
        messages.insert(0, msg_welcome(groups, values, today))
        state["initialized"] = True
    return state, messages, log


def build_report(payload, error: str | None, now: datetime, groups: list[str]):
    """Чиста функція ручного запиту: повертає (повідомлення, рядки логу).

    Стан не читається й не змінюється — звіт показує те, що на сайті просто зараз,
    тож він не глушить і не дублює звичайні сповіщення про зміни.
    """
    today = now.date()
    snapshot: dict[date, dict] = {}
    values: dict[str, dict[date, dict]] = {}
    if error is None:
        try:
            snapshot = build_snapshot(payload, today)
            values = {g: {d: group_value(info, g) for d, info in snapshot.items()} for g in groups}
        except SourceError as e:
            error = str(e)
    if error is not None:
        return msg_report_failed(error), [f"ПОМИЛКА: {error}"]

    log = [
        f"група {g}, {day:%d.%m}: {short(values[g][day])}"
        for g in groups
        for day in sorted(values[g])
    ]
    if not snapshot:
        log.append("на сайті зараз немає графіків на сьогодні чи завтра")
    as_of = max((i["as_of"] for i in snapshot.values() if i["as_of"]), default=None)
    return msg_report(groups, values, today, as_of), log


# ───────────────────────────── введення/виведення ─────────────────────────────

def fetch_payload():
    request = urllib.request.Request(
        API_URL,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
            ),
            "Accept": "application/ld+json, application/json;q=0.9",
            "Referer": SITE_URL,
        },
    )
    last_error = "невідома помилка"
    for attempt in range(FETCH_ATTEMPTS):
        if attempt:
            time.sleep(RETRY_DELAYS_S[min(attempt - 1, len(RETRY_DELAYS_S) - 1)])
        try:
            with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT_S) as resp:
                body = resp.read(MAX_RESPONSE_BYTES + 1)
            if len(body) > MAX_RESPONSE_BYTES:
                raise SourceError("відповідь API завелика")
            try:
                return json.loads(body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                raise SourceError("API повернуло не JSON (можливо, сторінку захисту від ботів)")
        except urllib.error.HTTPError as e:
            last_error = f"HTTP {e.code}"
        except SourceError as e:
            last_error = str(e)
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            last_error = f"мережева помилка: {getattr(e, 'reason', e)}"
    raise SourceError(last_error)


def load_fixture(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        raise SourceError(f"не вдалося прочитати {path}: {e}")


def load_state(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        print(f"Попередження: {path} пошкоджений, починаю з чистого стану", file=sys.stderr)
        return {}


def save_state(path: Path, state: dict) -> bool:
    text = json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    if path.exists() and path.read_text(encoding="utf-8") == text:
        return False
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)
    return True


def send_telegram(token: str, chat_id: str, text: str) -> None:
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    body = json.dumps(
        {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
            "link_preview_options": {"is_disabled": True},
        }
    ).encode("utf-8")
    last = "невідома помилка"
    for _ in range(3):
        request = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT_S) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            if data.get("ok"):
                return
            last = str(data.get("description") or data)
        except urllib.error.HTTPError as e:
            try:
                data = json.loads(e.read().decode("utf-8"))
            except (ValueError, OSError):
                data = {}
            last = f"HTTP {e.code} {data.get('description', '')}".strip()
            retry_after = (data.get("parameters") or {}).get("retry_after")
            if e.code == 429 and retry_after:
                time.sleep(min(int(retry_after), 30))
                continue
            if 400 <= e.code < 500:
                break  # неправильний токен чи chat id — повтор не допоможе
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
            last = f"мережева помилка: {getattr(e, 'reason', e)}"
        time.sleep(3)
    raise TelegramError(f"Telegram не прийняв повідомлення: {last}")


def parse_groups(raw: str) -> list[str]:
    groups: list[str] = []
    for part in raw.replace(";", ",").split(","):
        g = part.strip()
        if not g:
            continue
        if not _GROUP_ID_RE.match(g):
            raise SystemExit(f"Неправильна група «{g}» у LOE_GROUPS: очікую формат на кшталт 3.1")
        if g not in groups:
            groups.append(g)
    if not groups:
        raise SystemExit("LOE_GROUPS порожній: вкажіть хоча б одну групу, напр. 3.1")
    return groups


def _now(override: str | None) -> datetime:
    if override:
        dt = datetime.fromisoformat(override)
        return dt.replace(tzinfo=KYIV) if dt.tzinfo is None else dt.astimezone(KYIV)
    return datetime.now(KYIV)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Трекер графіка відключень Львівобленерго → Telegram")
    parser.add_argument("--dry-run", action="store_true",
                        help="нічого не надсилати й не зберігати, лише показати повідомлення")
    parser.add_argument("--fixture", type=Path, help="взяти відповідь API з JSON-файлу")
    parser.add_argument("--state", type=Path, help="шлях до файлу стану")
    parser.add_argument("--now", help="поточний час для перевірок, ISO 8601 (київський час)")
    parser.add_argument("--report", action="store_true",
                        help="ручний запит: надіслати поточний графік, не змінюючи стан")
    args = parser.parse_args(argv)

    groups = parse_groups(os.environ.get("LOE_GROUPS") or DEFAULT_GROUPS)
    state_path = args.state or Path(
        os.environ.get("LOE_STATE_FILE") or Path(__file__).resolve().with_name("state.json")
    )
    now = _now(args.now)
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not args.dry_run and not (token and chat_id):
        print("Не задано TELEGRAM_BOT_TOKEN і/або TELEGRAM_CHAT_ID "
              "(Settings → Secrets and variables → Actions).", file=sys.stderr)
        return 2

    payload, error = None, None
    try:
        payload = load_fixture(args.fixture) if args.fixture else fetch_payload()
    except SourceError as e:
        error = str(e)

    if args.report:
        message, log = build_report(payload, error, now, groups)
        print(f"[{now:%Y-%m-%d %H:%M} Київ] ручний запит; групи: {', '.join(groups)}")
        for line in log:
            print("  " + line)
        if args.dry_run:
            print("\n--- повідомлення ---\n" + message)
            print("\n(dry-run: нічого не надіслано)")
            return 0
        try:
            send_telegram(token, chat_id, message)
        except TelegramError as e:
            print(f"ПОМИЛКА: {e}", file=sys.stderr)
            return 1
        print("Звіт надіслано; стан не змінювався")
        return 0

    new_state, messages, log = process(load_state(state_path), payload, error, now, groups)

    print(f"[{now:%Y-%m-%d %H:%M} Київ] групи: {', '.join(groups)}")
    for line in log:
        print("  " + line)

    if args.dry_run:
        for message in messages:
            print("\n--- повідомлення ---\n" + message)
        print(f"\nПовідомлень: {len(messages)} (dry-run: нічого не надіслано, стан не збережено)")
        return 0

    try:
        for message in messages:
            send_telegram(token, chat_id, message)
    except TelegramError as e:
        # Стан не зберігаємо — наступний запуск спробує надіслати ще раз.
        print(f"ПОМИЛКА: {e}", file=sys.stderr)
        return 1

    changed = save_state(state_path, new_state)
    print(f"Надіслано повідомлень: {len(messages)}; стан {'оновлено' if changed else 'без змін'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
