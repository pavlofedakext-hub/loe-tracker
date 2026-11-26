"""Тести трекера: python3 -m unittest -v"""

import json
import sys
import unittest
from datetime import date, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import loe_tracker as t  # noqa: E402

FIXTURES = Path(__file__).resolve().parent / "fixtures"
ALL_GROUPS = [f"{a}.{b}" for a in range(1, 7) for b in (1, 2)]
GROUPS = ["3.1"]


def at(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=t.KYIV)


def schedule_html(day: str, as_of: str, groups: dict) -> str:
    """Блок графіка у форматі сайту ЛОЕ; не вказані групи — «Електроенергія є»."""
    lines = [
        f"<div><p><b>Графік погодинних відключень на {day}</b></p>",
        f"<p><b>Інформація станом на {as_of}</b></p>",
    ]
    for g in ALL_GROUPS:
        lines.append(f"<p>Група {g}. {groups.get(g, 'Електроенергія є.')}</p>")
    lines.append("</div>")
    return "\n".join(lines)


def off(*ranges: str) -> str:
    return "Електроенергії немає " + ", ".join(
        "з {} до {}".format(*r.split("-")) for r in ranges
    ) + "."


def payload(today_html: str = "", tomorrow_html: str = "", shape: str = "hydra"):
    items = [
        {"@id": "/api/menu_items/238", "id": 238, "name": "Today",
         "rawHtml": today_html, "rawMobileHtml": today_html, "children": []},
        {"@id": "/api/menu_items/241", "id": 241, "name": "Arhiv", "rawHtml": "",
         "children": [{"id": 248, "name": "Графік передано 18:06 27.07.2024",
                       "parent": "/api/menu_items/241"}]},
        {"@id": "/api/menu_items/256", "id": 256, "name": "Tomorrow",
         "rawHtml": tomorrow_html, "rawMobileHtml": tomorrow_html, "children": []},
    ]
    menu = {"@id": "/api/menus/9", "id": 9, "type": "photo-grafic", "menuItems": items}
    if shape == "hydra":
        return {"@type": "hydra:Collection", "hydra:member": [menu]}
    return [menu]


def run(state, data, now, error=None, groups=GROUPS):
    return t.process(state, data, error, now, groups)


class ParsingTests(unittest.TestCase):
    def test_real_sample_from_site(self):
        data = json.loads((FIXTURES / "menus_2026-11-25.json").read_text(encoding="utf-8"))
        snap = t.build_snapshot(data, date(2026, 11, 25))
        self.assertEqual(list(snap), [date(2026, 11, 25)])
        info = snap[date(2026, 11, 25)]
        self.assertEqual(info["as_of"], datetime(2026, 11, 24, 20, 25))
        self.assertEqual(len(info["groups"]), 12)
        self.assertEqual(t.group_value(info, "3.1")["intervals"], [["09:30", "13:00"]])
        self.assertEqual(t.group_value(info, "1.1")["intervals"], [["20:30", "24:00"]])
        self.assertEqual(t.group_value(info, "4.2")["intervals"], [])

    def test_several_intervals_and_durations(self):
        iv = t.parse_intervals("Електроенергії немає з 00:00 до 02:00, з 10:00 до 14:00 та з 20:30 до 24:00.")
        self.assertEqual(iv, [["00:00", "02:00"], ["10:00", "14:00"], ["20:30", "24:00"]])
        self.assertEqual(t.fmt_duration(t.total_minutes(iv)), "9 год 30 хв")

    def test_unrecognised_text_is_kept(self):
        self.assertIsNone(t.parse_intervals("Можливе застосування графіка."))

    def test_plain_list_shape_and_nbsp(self):
        html = schedule_html("25.11.2026", "20:25 24.11.2026", {"3.1": off("09:30-13:00")})
        html = html.replace("Група 3.1. ", "Група&nbsp;3.1.&nbsp;")
        snap = t.build_snapshot(payload(html, shape="list"), date(2026, 11, 25))
        self.assertEqual(t.group_value(snap[date(2026, 11, 25)], "3.1")["intervals"], [["09:30", "13:00"]])

    def test_past_days_are_ignored(self):
        html = schedule_html("24.11.2026", "20:00 23.11.2026", {"3.1": off("09:30-13:00")})
        self.assertEqual(t.build_snapshot(payload(html), date(2026, 11, 25)), {})

    def test_unexpected_shape_is_an_error(self):
        with self.assertRaises(t.SourceError):
            t.build_snapshot({"detail": "Not found"}, date(2026, 11, 25))

    def test_unrelated_texts_are_not_schedules(self):
        data = payload(schedule_html("25.11.2026", "20:25 24.11.2026", {"3.1": off("09:30-13:00")}))
        data["hydra:member"][0]["menuItems"].append(
            {"id": 300, "name": "Info", "rawHtml": "<p>Планові ремонти 27.11.2026 на вул. Зеленій.</p>"})
        data["hydra:member"].append(
            {"id": 10, "type": "news", "menuItems": [
                {"id": 301, "name": "Today", "rawHtml": schedule_html("26.11.2026", "09:00 25.11.2026", {})}]})
        self.assertEqual(list(t.build_snapshot(data, date(2026, 11, 25))), [date(2026, 11, 25)])


class FlowTests(unittest.TestCase):
    today_html = schedule_html("25.11.2026", "20:25 24.11.2026", {"3.1": off("09:30-13:00"), "1.1": off("20:30-24:00")})

    def started(self):
        state, msgs, _ = run(None, payload(self.today_html), at("2026-11-25T10:00"))
        self.assertEqual(len(msgs), 1)
        self.assertIn("Трекер графіків Львівобленерго запущено", msgs[0])
        self.assertIn("без світла 09:30–13:00", msgs[0])
        self.assertIn("графік ще не опубліковано", msgs[0])
        return state

    def test_rerun_without_changes_is_silent_and_stable(self):
        state = self.started()
        state2, msgs, _ = run(state, payload(self.today_html), at("2026-11-25T10:10"))
        self.assertEqual(msgs, [])
        self.assertEqual(state2, state)

    def test_tomorrow_published(self):
        state = self.started()
        tomorrow = schedule_html("26.11.2026", "19:42 25.11.2026", {"3.1": off("13:00-16:30", "20:00-23:30")})
        _, msgs, _ = run(state, payload(self.today_html, tomorrow), at("2026-11-25T19:50"))
        self.assertEqual(len(msgs), 1)
        self.assertIn("Графік на завтра, чт 26.11", msgs[0])
        self.assertIn("13:00–16:30, 20:00–23:30 (разом 7 год)", msgs[0])
        self.assertIn("станом на 19:42 25.11", msgs[0])

    def test_tomorrow_without_outages(self):
        state = self.started()
        tomorrow = schedule_html("26.11.2026", "19:42 25.11.2026", {})
        _, msgs, _ = run(state, payload(self.today_html, tomorrow), at("2026-11-25T19:50"))
        self.assertIn("Світло є весь день", msgs[0])

    def test_change_during_the_day(self):
        state = self.started()
        changed = schedule_html("25.11.2026", "10:39 25.11.2026", {"3.1": off("10:00-14:00", "18:00-20:00")})
        _, msgs, _ = run(state, payload(changed), at("2026-11-25T10:44"))
        self.assertEqual(len(msgs), 1)
        self.assertIn("Зміна графіка на сьогодні, ср 25.11", msgs[0])
        self.assertIn("Було: 09:30–13:00", msgs[0])
        self.assertIn("Стало: 10:00–14:00, 18:00–20:00 (разом 6 год)", msgs[0])

    def test_change_only_in_other_groups_is_silent(self):
        state = self.started()
        other = schedule_html("25.11.2026", "11:05 25.11.2026", {"3.1": off("09:30-13:00"), "1.1": off("18:00-24:00")})
        _, msgs, _ = run(state, payload(other), at("2026-11-25T11:10"))
        self.assertEqual(msgs, [])

    def test_stale_publication_is_ignored(self):
        state = self.started()
        newer = schedule_html("25.11.2026", "12:00 25.11.2026", {"3.1": off("12:00-15:00")})
        state, msgs, _ = run(state, payload(newer), at("2026-11-25T12:05"))
        self.assertEqual(len(msgs), 1)
        _, msgs, _ = run(state, payload(self.today_html), at("2026-11-25T12:15"))  # кеш віддав стару версію
        self.assertEqual(msgs, [])

    def test_midnight_rollover_is_silent(self):
        state = self.started()
        tomorrow = schedule_html("26.11.2026", "19:42 25.11.2026", {"3.1": off("13:00-16:30")})
        state, _, _ = run(state, payload(self.today_html, tomorrow), at("2026-11-25T19:50"))
        # Після півночі ЛОЕ переносить «завтра» у «сьогодні», а Tomorrow порожній.
        state, msgs, _ = run(state, payload(tomorrow), at("2026-11-26T00:05"))
        self.assertEqual(msgs, [])
        self.assertEqual(list(state["groups"]["3.1"]), ["2026-11-26"])
        # А якщо ЛОЕ ще не оновив Today (там учорашній день) — теж тиша.
        _, msgs, _ = run(state, payload(self.today_html, tomorrow), at("2026-11-26T00:15"))
        self.assertEqual(msgs, [])

    def test_removed_schedule_after_confirmation(self):
        state = self.started()
        tomorrow = schedule_html("26.11.2026", "19:42 25.11.2026", {"3.1": off("13:00-16:30")})
        state, _, _ = run(state, payload(self.today_html, tomorrow), at("2026-11-25T19:50"))
        state, msgs, _ = run(state, payload(self.today_html), at("2026-11-25T21:00"))
        self.assertEqual(msgs, [])  # чекаємо підтвердження
        state, msgs, _ = run(state, payload(self.today_html), at("2026-11-25T21:10"))
        self.assertEqual(msgs, [])
        state, msgs, _ = run(state, payload(self.today_html), at("2026-11-25T21:30"))
        self.assertEqual(len(msgs), 1)
        self.assertIn("Графік на завтра, чт 26.11 зник із сайту", msgs[0])
        self.assertIn("13:00–16:30", msgs[0])
        state, msgs, _ = run(state, payload(self.today_html), at("2026-11-25T21:40"))
        self.assertEqual(msgs, [])  # без повторів
        state, msgs, _ = run(state, payload(self.today_html, tomorrow), at("2026-11-25T22:00"))
        self.assertEqual(len(msgs), 1)
        self.assertIn("знову на сайті", msgs[0])

    def test_brief_disappearance_is_silent(self):
        state = self.started()
        state, msgs, _ = run(state, payload(""), at("2026-11-25T10:10"))
        self.assertEqual(msgs, [])
        state, msgs, _ = run(state, payload(self.today_html), at("2026-11-25T10:20"))
        self.assertEqual(msgs, [])
        self.assertNotIn("missing_since", state["groups"]["3.1"]["2026-11-25"])

    def test_cancellation_notice_replaces_schedule(self):
        state = self.started()
        notice = ("<p><b>Графік погодинних відключень на 25.11.2026</b></p>"
                  "<p><b>Інформація станом на 14:10 25.11.2026</b></p>"
                  "<p>Розпорядження НЕК «Укренерго» про застосування графіка скасовано.</p>")
        _, msgs, _ = run(state, payload(notice), at("2026-11-25T14:15"))
        self.assertEqual(len(msgs), 1)
        self.assertIn("Було: 09:30–13:00", msgs[0])
        self.assertIn("скасовано", msgs[0])

    def test_notice_text_is_escaped_for_telegram(self):
        state = self.started()
        notice = ("<p><b>Інформація станом на 14:10 25.11.2026</b></p>"
                  "<p>Графік &lt;тимчасово&gt; не застосовується, а «Укренерго» &amp; ЛОЕ уточнюють.</p>")
        _, msgs, _ = run(state, payload(notice), at("2026-11-25T14:15"))
        self.assertIn("&lt;тимчасово&gt;", msgs[0])
        self.assertIn("&amp; ЛОЕ", msgs[0])
        self.assertNotIn("&#x27;", msgs[0])

    def test_outage_alert_and_recovery(self):
        state = self.started()
        state, msgs, _ = run(state, None, at("2026-11-25T11:00"), error="HTTP 403")
        self.assertEqual(msgs, [])
        failing_state = state
        state, msgs, _ = run(state, None, at("2026-11-25T11:30"), error="HTTP 403")
        self.assertEqual(msgs, [])
        self.assertEqual(state, failing_state)  # без зайвих комітів під час збою
        state, msgs, _ = run(state, None, at("2026-11-25T12:01"), error="HTTP 403")
        self.assertEqual(len(msgs), 1)
        self.assertIn("Не вдається отримати графік", msgs[0])
        self.assertIn("HTTP 403", msgs[0])
        state, msgs, _ = run(state, None, at("2026-11-25T12:30"), error="HTTP 403")
        self.assertEqual(msgs, [])
        state, msgs, _ = run(state, payload(self.today_html), at("2026-11-25T12:40"))
        self.assertEqual(msgs, [t.msg_recovered()])
        self.assertEqual(state["health"], {})

    def test_short_outage_recovers_silently(self):
        state = self.started()
        state, _, _ = run(state, None, at("2026-11-25T11:00"), error="HTTP 503")
        state, msgs, _ = run(state, payload(self.today_html), at("2026-11-25T11:10"))
        self.assertEqual(msgs, [])

    def test_first_run_failure_is_reported_once(self):
        state, msgs, _ = run(None, None, at("2026-11-25T10:00"), error="HTTP 403")
        self.assertEqual(len(msgs), 1)
        self.assertIn("графік отримати не вдалося", msgs[0])
        state, msgs, _ = run(state, None, at("2026-11-25T10:10"), error="HTTP 403")
        self.assertEqual(msgs, [])
        state, msgs, _ = run(state, payload(self.today_html), at("2026-11-25T10:20"))
        self.assertEqual(len(msgs), 1)
        self.assertIn("запущено", msgs[0])

    def test_missing_group_line_is_treated_as_source_error(self):
        state = self.started()
        broken = self.today_html.replace("Група 3.1.", "Група З.1.")
        state, msgs, log = run(state, payload(broken), at("2026-11-25T10:10"))
        self.assertEqual(msgs, [])
        self.assertTrue(any("немає рядка для групи 3.1" in line for line in log))
        self.assertIn("failing_since", state["health"])

    def test_several_groups(self):
        html = schedule_html("25.11.2026", "20:25 24.11.2026", {"3.1": off("09:30-13:00"), "1.2": off("08:00-09:30")})
        state, msgs, _ = run(None, payload(html), at("2026-11-25T10:00"), groups=["3.1", "1.2"])
        self.assertIn("Група 1.2", msgs[0])
        changed = html.replace("з 08:00 до 09:30", "з 08:00 до 11:00")
        _, msgs, _ = run(state, payload(changed), at("2026-11-25T10:10"), groups=["3.1", "1.2"])
        self.assertEqual(len(msgs), 1)
        self.assertIn("група 1.2", msgs[0])

    def test_monthly_keepalive_changes_state_silently(self):
        state = self.started()
        state2, msgs, _ = run(state, payload(""), at("2026-12-01T00:04"))
        self.assertEqual(msgs, [])
        self.assertEqual(state2["keepalive"], "2026-12")


class CliTests(unittest.TestCase):
    def test_parse_groups(self):
        self.assertEqual(t.parse_groups("3.1, 1.2;3.1"), ["3.1", "1.2"])
        with self.assertRaises(SystemExit):
            t.parse_groups("3")

    def test_dry_run_with_fixture(self):
        rc = t.main(["--dry-run", "--fixture", str(FIXTURES / "menus_2026-11-25.json"),
                     "--state", "/nonexistent/state.json", "--now", "2026-11-25T10:45"])
        self.assertEqual(rc, 0)

    def _main_with_sender(self, sender, state_path):
        import os
        from unittest import mock
        env = {"TELEGRAM_BOT_TOKEN": "123:abc", "TELEGRAM_CHAT_ID": "42", "LOE_GROUPS": "3.1"}
        with mock.patch.dict(os.environ, env), mock.patch.object(t, "send_telegram", sender):
            return t.main(["--fixture", str(FIXTURES / "menus_2026-11-25.json"),
                           "--state", str(state_path), "--now", "2026-11-25T10:45"])

    def test_state_saved_after_successful_send(self):
        import tempfile
        sent = []
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            rc = self._main_with_sender(lambda token, chat, text: sent.append(text), path)
            self.assertEqual(rc, 0)
            self.assertEqual(len(sent), 1)
            self.assertTrue(json.loads(path.read_text(encoding="utf-8"))["initialized"])

    def test_state_not_saved_when_telegram_fails(self):
        import tempfile

        def failing(token, chat, text):
            raise t.TelegramError("HTTP 401 Unauthorized")

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            self.assertEqual(self._main_with_sender(failing, path), 1)
            self.assertFalse(path.exists())

    def test_save_state_only_when_changed(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            self.assertTrue(t.save_state(path, {"a": 1}))
            self.assertFalse(t.save_state(path, {"a": 1}))
            self.assertTrue(t.save_state(path, {"a": 2}))


class ReportTests(unittest.TestCase):
    """Ручний запит (--report): показує поточний графік, стану не торкається."""

    def _report(self, data, error=None, now="2026-11-25T10:45"):
        return t.build_report(data, error, at(now), GROUPS)

    def test_report_shows_today_and_tomorrow(self):
        data = payload(
            schedule_html("25.11.2026", "20:25 24.11.2026", {"3.1": off("09:30-13:00")}),
            schedule_html("26.11.2026", "09:10 25.11.2026", {"3.1": off("13:00-17:00")}),
        )
        message, log = self._report(data)
        self.assertIn("Поточний графік", message)
        self.assertIn("Сьогодні, ср 25.11: без світла 09:30–13:00", message)
        self.assertIn("Завтра, чт 26.11: без світла 13:00–17:00", message)
        # Позначка свіжості — найновіша з опублікованих.
        self.assertIn("станом на 09:10 25.11", message)
        self.assertEqual(len(log), 2)

    def test_report_without_tomorrow(self):
        data = payload(schedule_html("25.11.2026", "20:25 24.11.2026", {"3.1": off("09:30-13:00")}))
        message, _ = self._report(data)
        self.assertIn("Завтра, чт 26.11: графік ще не опубліковано", message)

    def test_report_when_source_fails(self):
        message, log = self._report(None, error="HTTP 403 Forbidden")
        self.assertIn("Не вдалося отримати графік", message)
        self.assertIn("HTTP 403 Forbidden", message)
        self.assertIn("ПОМИЛКА: HTTP 403 Forbidden", log[0])

    def test_report_does_not_touch_state(self):
        """Головна гарантія: звіт не глушить і не дублює сповіщення про зміни."""
        import os
        import tempfile
        from unittest import mock

        sent = []
        env = {"TELEGRAM_BOT_TOKEN": "123:abc", "TELEGRAM_CHAT_ID": "42", "LOE_GROUPS": "3.1"}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            args = ["--report", "--fixture", str(FIXTURES / "menus_2026-11-25.json"),
                    "--state", str(path), "--now", "2026-11-25T10:45"]
            with mock.patch.dict(os.environ, env), \
                    mock.patch.object(t, "send_telegram",
                                      lambda token, chat, text: sent.append(text)):
                self.assertEqual(t.main(args), 0)
                self.assertEqual(len(sent), 1)
                self.assertFalse(path.exists(), "ручний запит не повинен створювати стан")
                # Повторний запит так само мовчки повертає графік.
                self.assertEqual(t.main(args), 0)
                self.assertEqual(len(sent), 2)
                self.assertFalse(path.exists())

    def test_report_returns_1_when_telegram_fails(self):
        import os
        from unittest import mock

        def failing(token, chat, text):
            raise t.TelegramError("HTTP 403 Forbidden")

        env = {"TELEGRAM_BOT_TOKEN": "123:abc", "TELEGRAM_CHAT_ID": "42", "LOE_GROUPS": "3.1"}
        with mock.patch.dict(os.environ, env), mock.patch.object(t, "send_telegram", failing):
            rc = t.main(["--report", "--fixture", str(FIXTURES / "menus_2026-11-25.json"),
                         "--state", "/nonexistent/state.json", "--now", "2026-11-25T10:45"])
        self.assertEqual(rc, 1)


if __name__ == "__main__":
    unittest.main()
