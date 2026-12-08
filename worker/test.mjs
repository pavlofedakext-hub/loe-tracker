/**
 * Тести Worker: node --test worker/test.mjs
 *
 * Головна мета — не дати форматуванню на JS розійтися з loe_tracker.py.
 * Очікувані рядки не вписані руками: їх обчислює сам Python під час тесту.
 */

import { test } from "node:test";
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import { dirname, resolve } from "node:path";

import {
  buildReport, inlineValue, fmtDuration, dayLabel, shiftDay,
  dispatchRequest, shouldAlert,
} from "./worker.js";

const ROOT = resolve(dirname(fileURLToPath(import.meta.url)), "..");

/** Запускає loe_tracker.py і повертає те, що він вважає правильним. */
function fromPython(code) {
  const out = execFileSync("python3", ["-c", code], { cwd: ROOT, encoding: "utf-8" });
  return JSON.parse(out);
}

const VALUES = [
  { intervals: [["09:30", "13:00"]], text: "Електроенергії немає з 09:30 до 13:00." },
  { intervals: [["13:00", "17:00"], ["20:00", "22:30"]], text: "дві черги" },
  { intervals: [], text: "Електроенергія є." },
  { intervals: null, text: "Відключення скасовано <до> вечора" },
  { intervals: [["22:00", "01:30"]], text: "через північ" },
];

test("inlineValue збігається з _inline() у Python", () => {
  const expected = fromPython(
    "import json,loe_tracker as t;" +
    `print(json.dumps([t._inline(v) for v in json.loads('''${JSON.stringify(VALUES)}''')]))`
  );
  assert.deepEqual(VALUES.map(inlineValue), expected);
});

test("fmtDuration збігається з fmt_duration() у Python", () => {
  const minutes = [0, 1, 30, 60, 90, 210, 275, 1440];
  const expected = fromPython(
    `import json,loe_tracker as t;print(json.dumps([t.fmt_duration(m) for m in ${JSON.stringify(minutes)}]))`
  );
  assert.deepEqual(minutes.map(fmtDuration), expected);
});

test("dayLabel: сьогодні, завтра, післязавтра", () => {
  assert.equal(dayLabel("2026-11-26", "2026-11-26"), "Сьогодні, чт 26.11");
  assert.equal(dayLabel("2026-11-27", "2026-11-26"), "Завтра, пт 27.11");
  assert.equal(dayLabel("2026-11-28", "2026-11-26"), "Сб 28.11");
});

test("shiftDay переходить через межу місяця", () => {
  assert.equal(shiftDay("2026-11-30", 1), "2026-12-01");
  assert.equal(shiftDay("2026-12-31", 1), "2027-01-01");
});

test("buildReport показує сьогодні й завтра", () => {
  const state = {
    groups: {
      "3.1": {
        "2026-11-26": {
          intervals: [["13:00", "17:00"]],
          text: "Електроенергії немає з 13:00 до 17:00.",
          as_of: "2026-11-26T12:34",
        },
      },
    },
  };
  const out = buildReport(state, "2026-11-26");
  assert.match(out, /Сьогодні, чт 26\.11: без світла 13:00–17:00 \(разом 4 год\)/);
  assert.match(out, /Завтра, пт 27\.11: графік ще не опубліковано/);
  assert.match(out, /станом на 12:34 26\.11/);
});

test("buildReport ховає вчорашні дні", () => {
  const state = {
    groups: { "3.1": { "2026-11-25": { intervals: [["09:30", "13:00"]], text: "вчора" } } },
  };
  const out = buildReport(state, "2026-11-26");
  assert.doesNotMatch(out, /25\.11/);
});

test("buildReport без збережених даних не падає", () => {
  assert.match(buildReport({}, "2026-11-26"), /Ще немає збережених даних/);
});

test("buildReport екранує HTML у тексті оголошення", () => {
  const state = {
    groups: { "3.1": { "2026-11-26": { intervals: null, text: "скасовано <b>усе</b>" } } },
  };
  assert.match(buildReport(state, "2026-11-26"), /скасовано &lt;b&gt;усе&lt;\/b&gt;/);
});

// ───────────────────────── планувальник ─────────────────────────

const ENV = {
  GITHUB_REPO: "pavlofedakext-hub/loe-tracker",
  WORKFLOW_FILE: "loe-tracker.yml",
  GITHUB_REF: "main",
  GITHUB_TOKEN: "ghp_test",
};

test("dispatchRequest б'є в правильний endpoint GitHub", () => {
  const [url, init] = dispatchRequest(ENV);
  assert.equal(
    url,
    "https://api.github.com/repos/pavlofedakext-hub/loe-tracker" +
      "/actions/workflows/loe-tracker.yml/dispatches"
  );
  assert.equal(init.method, "POST");
  assert.equal(init.headers.Authorization, "Bearer ghp_test");
  assert.equal(init.headers["X-GitHub-Api-Version"], "2022-11-28");
});

test("dispatchRequest просить звичайну перевірку, а не звіт", () => {
  const [, init] = dispatchRequest(ENV);
  // mode: report надіслав би повідомлення щоп'ять хвилин.
  assert.deepEqual(JSON.parse(init.body), { ref: "main", inputs: { mode: "check" } });
});

test("dispatchRequest без GITHUB_REF типово бере main", () => {
  const [, init] = dispatchRequest({ ...ENV, GITHUB_REF: undefined });
  assert.equal(JSON.parse(init.body).ref, "main");
});

test("shouldAlert пропускає не більше одного попередження на годину", () => {
  // Worker не має пам'яті між запусками, тож частоту обмежує годинник.
  const fired = [];
  for (let m = 0; m < 60; m += 5) {
    const t = `2026-12-08T14:${String(m).padStart(2, "0")}:00Z`;
    if (shouldAlert(Date.parse(t))) fired.push(m);
  }
  assert.deepEqual(fired, [0]);
});
