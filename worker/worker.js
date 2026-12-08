/**
 * Cloudflare Worker: миттєва відповідь бота на ручний запит графіка.
 *
 * Telegram шле сюди webhook. Worker НЕ розбирає сайт ЛОЕ — він читає
 * state.json, який loe_tracker.py уже розібрав і закомітив у репозиторій.
 * Тому тут немає жодної копії логіки парсингу: лише форматування.
 *
 * Дані відстають щонайбільше на один цикл cron (~10 хв), тоді як сам графік
 * ЛОЕ оновлюється раз на кілька годин — у відповіді є позначка «станом на».
 *
 * Секрети (wrangler secret put):
 *   TELEGRAM_BOT_TOKEN  токен бота
 *   TELEGRAM_CHAT_ID    єдиний чат, якому дозволено відповідати
 *   WEBHOOK_SECRET      збігається з secret_token у setWebhook
 * Змінна у wrangler.toml:
 *   STATE_URL           raw-посилання на state.json
 */

const WEEKDAYS = ["пн", "вт", "ср", "чт", "пт", "сб", "нд"];
const SITE_LINK = '<a href="https://poweron.loe.lviv.ua/">poweron.loe.lviv.ua</a>';
const COMMANDS = ["/зараз", "/now", "/status", "/graphic", "/start", "/help"];

// ───────────────────────────── форматування ─────────────────────────────

function kyivToday() {
  return new Intl.DateTimeFormat("en-CA", {
    timeZone: "Europe/Kyiv",
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
  }).format(new Date());
}

function shiftDay(iso, days) {
  const d = new Date(`${iso}T12:00:00Z`);
  d.setUTCDate(d.getUTCDate() + days);
  return d.toISOString().slice(0, 10);
}

function dayLabel(iso, today) {
  const d = new Date(`${iso}T12:00:00Z`);
  // getUTCDay(): 0 — неділя, а в WEEKDAYS тиждень починається з понеділка.
  const wd = WEEKDAYS[(d.getUTCDay() + 6) % 7];
  const dm = `${iso.slice(8, 10)}.${iso.slice(5, 7)}`;
  if (iso === today) return `Сьогодні, ${wd} ${dm}`;
  if (iso === shiftDay(today, 1)) return `Завтра, ${wd} ${dm}`;
  return `${wd.toUpperCase().slice(0, 1)}${wd.slice(1)} ${dm}`;
}

function toMin(t) {
  const [h, m] = t.split(":").map(Number);
  return h * 60 + m;
}

function fmtDuration(minutes) {
  const total = Math.max(Math.trunc(minutes), 0);
  const h = Math.floor(total / 60);
  const m = total % 60;
  if (h && m) return `${h} год ${m} хв`;
  if (h) return `${h} год`;
  return `${m} хв`;
}

function totalMinutes(intervals) {
  return intervals.reduce((sum, [start, end]) => {
    let b = toMin(end);
    const a = toMin(start);
    if (b <= a) b += 24 * 60; // інтервал через північ
    return sum + (b - a);
  }, 0);
}

function esc(text) {
  return String(text ?? "").replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
}

/** Той самий вигляд, що й у _inline() в loe_tracker.py. */
function inlineValue(entry) {
  const iv = entry?.intervals;
  if (iv === null || iv === undefined) return esc(entry?.text || "");
  if (iv.length === 0) return "світло є весь день ✅";
  const ranges = iv.map(([a, b]) => `${a}–${b}`).join(", ");
  return `без світла ${ranges} (разом ${fmtDuration(totalMinutes(iv))})`;
}

function buildReport(state, today) {
  const groups = state?.groups || {};
  const names = Object.keys(groups).sort();
  if (names.length === 0) {
    return "📊 <b>Поточний графік</b>\n\nЩе немає збережених даних — трекер не встиг " +
      `зробити жодної перевірки.\n\n${SITE_LINK}`;
  }

  const lines = ["📊 <b>Поточний графік</b>"];
  const tomorrow = shiftDay(today, 1);
  let freshest = null;

  for (const g of names) {
    lines.push(`\nГрупа ${g}:`);
    const days = groups[g] || {};
    const keys = [...new Set([...Object.keys(days), today, tomorrow])]
      .filter((d) => d >= today)
      .sort();
    for (const iso of keys) {
      const entry = days[iso];
      let value = entry ? inlineValue(entry) : "графік ще не опубліковано";
      // Графік зник із сайту, але Python чекає підтвердження перед сповіщенням.
      if (entry?.missing_since) value += " (зник із сайту, перевіряю)";
      lines.push(`• ${dayLabel(iso, today)}: ${value}`);
      if (entry?.as_of && (freshest === null || entry.as_of > freshest)) freshest = entry.as_of;
    }
  }

  const stamp = freshest
    ? `станом на ${freshest.slice(11, 16)} ${freshest.slice(8, 10)}.${freshest.slice(5, 7)}`
    : null;
  lines.push(`\n${stamp ? `<i>${stamp}</i> · ` : ""}${SITE_LINK}`);
  return lines.join("\n");
}

// ───────────────────────────── введення/виведення ─────────────────────────────

async function fetchState(url) {
  // cache-bust: raw.githubusercontent.com віддає відповідь із CDN на кілька хвилин.
  const resp = await fetch(`${url}?t=${Date.now()}`, {
    cf: { cacheTtl: 0 },
    headers: { "Cache-Control": "no-cache" },
  });
  if (resp.status === 404) return {}; // стану ще немає — покажемо це користувачу
  if (!resp.ok) throw new Error(`HTTP ${resp.status} від GitHub`);
  return await resp.json();
}

async function sendMessage(token, chatId, text) {
  await fetch(`https://api.telegram.org/bot${token}/sendMessage`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      chat_id: chatId,
      text,
      parse_mode: "HTML",
      disable_web_page_preview: true,
    }),
  });
}

// ───────────────────────── планувальник (cron) ─────────────────────────
//
// GitHub виконує `schedule:` у workflow за залишковим принципом: з 144 запланованих
// запусків на добу реально відбувалося 1–4, з медіанним проміжком ~9 годин.
// Тому розклад тримає Cloudflare, а GitHub лише виконує роботу на вимогу —
// запуски через workflow_dispatch стартують одразу.

/** Повертає [url, init] для POST /actions/workflows/{file}/dispatches. */
function dispatchRequest(env) {
  const url = `https://api.github.com/repos/${env.GITHUB_REPO}` +
    `/actions/workflows/${env.WORKFLOW_FILE}/dispatches`;
  return [url, {
    method: "POST",
    headers: {
      Authorization: `Bearer ${env.GITHUB_TOKEN}`,
      Accept: "application/vnd.github+json",
      "X-GitHub-Api-Version": "2022-11-28",
      "User-Agent": "loe-tracker-cron",
      "Content-Type": "application/json",
    },
    body: JSON.stringify({ ref: env.GITHUB_REF || "main", inputs: { mode: "check" } }),
  }];
}

/**
 * Чи можна зараз слати попередження про поломку планувальника.
 * Worker не має пам'яті між запусками, тож обмежуємо частоту за годинником:
 * інакше неправильний токен слав би 288 однакових повідомлень на добу.
 */
function shouldAlert(scheduledTime) {
  return new Date(scheduledTime).getUTCMinutes() === 0;
}

async function runScheduled(scheduledTime, env) {
  const [url, init] = dispatchRequest(env);
  let resp;
  try {
    resp = await fetch(url, init);
  } catch (e) {
    return reportFailure(`мережева помилка: ${e.message}`, scheduledTime, env);
  }
  if (resp.status === 204) return; // GitHub підтверджує dispatch саме так
  const detail = (await resp.text().catch(() => "")).slice(0, 300);
  await reportFailure(`HTTP ${resp.status} від GitHub API ${detail}`, scheduledTime, env);
}

async function reportFailure(reason, scheduledTime, env) {
  console.error(`dispatch не вдався: ${reason}`);
  if (!shouldAlert(scheduledTime) || !env.TELEGRAM_BOT_TOKEN) return;
  await sendMessage(
    env.TELEGRAM_BOT_TOKEN,
    env.TELEGRAM_CHAT_ID,
    "⚠️ <b>Планувальник не зміг запустити перевірку</b>\n" +
      `${esc(reason)}\n\nПоки це триває, сповіщення про зміни графіка не приходитимуть.`
  );
}

export default {
  // Cloudflare викликає це за розкладом із [triggers] у wrangler.toml.
  async scheduled(event, env, ctx) {
    ctx.waitUntil(runScheduled(event.scheduledTime, env));
  },

  async fetch(request, env) {
    if (request.method !== "POST") return new Response("ok");

    // Telegram підписує кожен запит — без цього webhook-адресу міг би смикати будь-хто.
    if (request.headers.get("X-Telegram-Bot-Api-Secret-Token") !== env.WEBHOOK_SECRET) {
      return new Response("forbidden", { status: 403 });
    }

    let update;
    try {
      update = await request.json();
    } catch {
      return new Response("ok"); // не JSON — просто ігноруємо, щоб Telegram не повторював
    }

    const message = update.message || update.edited_message;
    const chatId = message?.chat?.id;
    const text = (message?.text || "").trim();

    // Відповідаємо лише власнику: бот публічний, знайти його може будь-хто.
    if (!chatId || String(chatId) !== String(env.TELEGRAM_CHAT_ID)) return new Response("ok");

    const command = text.split(/[\s@]/)[0].toLowerCase();
    if (!COMMANDS.includes(command)) return new Response("ok");

    let reply;
    if (command === "/help" || command === "/start") {
      reply =
        "🔌 <b>Трекер графіків Львівобленерго</b>\n\n" +
        "Сам повідомлю, коли графік зміниться або з’явиться на новий день.\n" +
        "/зараз — показати поточний графік";
    } else {
      try {
        reply = buildReport(await fetchState(env.STATE_URL), kyivToday());
      } catch (e) {
        reply = `⚠️ <b>Не вдалося прочитати збережений графік</b>\n${esc(e.message)}`;
      }
    }

    await sendMessage(env.TELEGRAM_BOT_TOKEN, chatId, reply);
    return new Response("ok");
  },
};

// Для test.mjs: перевіряє, що форматування збігається з loe_tracker.py.
export { buildReport, inlineValue, fmtDuration, dayLabel, shiftDay, dispatchRequest, shouldAlert };
