const chatId = "-1005741455682";
const botUsername = "EcosystemNews_gpb_bot";
const reviewCutoff = "16:30";
const publicationTime = "16:39";
// Only the interrupted December 16 edition waits for an explicit operator close.
const manualDay = "2026-12-16";
async function manualClosed(db) {
  return !!(await db.prepare("SELECT day FROM manual_review_closed WHERE day=?").bind(manualDay).first());
}
const webhookUpdates = ["callback_query", "chat_member"];
const probeText = "Проверка подключения канала отбора к Cloudflare.";
const panelText = "Эксперт канала\n\nЧтобы оценивать новости, нажмите «Принять роль эксперта». Когда закончите, нажмите «Освободить роль». Одновременно роль может занимать один участник.";
const panelKeyboard = { inline_keyboard: [
  [{ text: "Принять роль эксперта", callback_data: "digest:claim" }],
  [{ text: "Освободить роль", callback_data: "digest:release" }],
] };
const labels = new Map([
  ["digest:very", "Очень интересно"],
  ["digest:interesting", "Интересно"],
  ["digest:skip", "Неинтересно"],
]);

const page = `<!doctype html><html lang="ru"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Подключение Telegram</title><h1>Подключение Telegram</h1>
<p>@EcosystemNews_gpb_bot · канал отбора новостей</p>
<form method="post" action="/setup" autocomplete="off">
<label>Ключ настройки SETUP_KEY <input type="password" name="key" required></label>
<p><button name="action" value="connect">Проверить канал и подключить webhook</button></p>
<p><button name="action" value="probe">Отправить в канал сообщение с кнопкой проверки</button></p>
<p><button name="action" value="roles">Настроить закреп «Эксперт канала»</button></p>
</form></html>`;

function reply(message, status = 200, html = false) {
  return new Response(message, { status, headers: {
    "Content-Type": (html ? "text/html" : "text/plain") + "; charset=utf-8",
    "Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": "default-src 'none'; form-action 'self'; frame-ancestors 'none'",
  } });
}

async function telegram(env, method, payload = {}) {
  const res = await fetch("https://api.telegram.org/bot" + env.TELEGRAM_BOT_TOKEN + "/" + method, {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload),
  });
  const data = await res.json();
  if (!res.ok || !data.ok) {
    const error = new Error(method + ": " + (data.description || "ошибка Telegram"));
    error.telegramCode = data.error_code;
    throw error;
  }
  return data.result;
}

function hasLeft(member) {
  return member.status === "left" || member.status === "kicked" ||
    (member.status === "restricted" && member.is_member === false);
}

async function releaseDepartedExpert(db, update, receivedAt) {
  const change = update.chat_member;
  if (String(change.chat.id) !== chatId || !hasLeft(change.new_chat_member) || hasLeft(change.old_chat_member)) return;
  const user = String(change.new_chat_member.user.id);
  // A redelivered departure must not release the same person after they return and claim again.
  const receipt = "member-left:" + update.update_id + ":" + change.date;
  await db.batch([
    db.prepare(`DELETE FROM experts WHERE chat_id = ? AND user_id = ?
      AND NOT EXISTS (SELECT 1 FROM telegram_callbacks WHERE callback_id = ?)`).bind(chatId, user, receipt),
    db.prepare("INSERT OR IGNORE INTO telegram_callbacks VALUES (?, ?, ?)").bind(receipt, "chat_member:left", receivedAt),
  ]);
}

async function secret(env) {
  const bytes = new TextEncoder().encode("ecosystem-webhook-v1/" + env.SETUP_KEY);
  const hash = new Uint8Array(await crypto.subtle.digest("SHA-256", bytes));
  return Array.from(hash, n => n.toString(16).padStart(2, "0")).join("");
}

// A row with a NULL message_id arms the next verified probe for conversion.
// Keep the chosen message ID even if editing or pinning needs to be retried.
async function ensurePanelTable(db) {
  await db.prepare("CREATE TABLE IF NOT EXISTS expert_panel (chat_id TEXT PRIMARY KEY NOT NULL, message_id INTEGER)").run();
}

async function configurePanel(env, messageId) {
  const target = { chat_id: chatId, message_id: messageId };
  const link = "https://t.me/c/5741455682/" + messageId;
  try {
    await telegram(env, "editMessageText", { ...target, text: panelText, reply_markup: panelKeyboard });
  } catch (error) {
    if (/editMessageText: .*message to edit not found/i.test(error.message)) {
      await env.DB.prepare("UPDATE expert_panel SET message_id = NULL WHERE chat_id = ? AND message_id = ?")
        .bind(chatId, messageId).run();
      return "Прежнее сообщение недоступно. Отправьте новое сообщение проверки и нажмите «Проверить связь».";
    }
    if (!/editMessageText: .*message is not modified/i.test(error.message)) throw error;
  }
  try {
    await telegram(env, "pinChatMessage", { ...target, disable_notification: true });
  } catch (error) {
    if (!/pinChatMessage: .*already pinned/i.test(error.message))
      return "Кнопки готовы. Закрепите сообщение вручную в Telegram: " + link;
  }
  return "Сообщение «Эксперт канала» закреплено. " + link;
}

async function setupPanel(env) {
  await ensurePanelTable(env.DB);
  const [, selected] = await env.DB.batch([
    env.DB.prepare("INSERT OR IGNORE INTO expert_panel (chat_id) VALUES (?)").bind(chatId),
    env.DB.prepare("SELECT message_id FROM expert_panel WHERE chat_id = ?").bind(chatId),
  ]);
  const messageId = selected.results[0].message_id;
  if (messageId) return configurePanel(env, messageId);
  return "В канале нажмите «Проверить связь» под прежним сообщением проверки. Бот заменит его кнопками роли и закрепит. Если сообщение удалено, отправьте новое сообщение проверки.";
}

async function setup(request, env, url) {
  const fields = await request.formData();
  if (fields.get("key") !== env.SETUP_KEY) return reply("Неверный ключ настройки.", 403);
  if (!/^news-digest-ecosystem-bot\.[a-z0-9-]+\.workers\.dev$/.test(url.hostname) || url.protocol !== "https:")
    return reply("Используйте основной HTTPS-адрес news-digest-ecosystem-bot в workers.dev.", 400);
  const action = fields.get("action");
  if (!["connect", "probe", "roles"].includes(action)) return reply("Неизвестное действие.", 400);
  try {
    const me = await telegram(env, "getMe");
    if (me.username?.toLowerCase() !== botUsername.toLowerCase())
      return reply("Токен принадлежит другому боту.", 409);
    const channel = await telegram(env, "getChat", { chat_id: chatId });
    if (String(channel.id) !== chatId || channel.type !== "channel") return reply("Канал не подтверждён.", 409);
    const member = await telegram(env, "getChatMember", { chat_id: chatId, user_id: me.id });
    if (member.status !== "administrator" || !member.can_post_messages)
      return reply("Боту нужно право администратора на публикацию в основном канале.", 409);
    const checks = ["SELECT rating, review_date FROM news", "SELECT review_message_id FROM delivery_log",
      "SELECT material_id FROM materials", "SELECT user_id FROM experts", "SELECT callback_id FROM telegram_callbacks"];
    await env.DB.batch(checks.map(query => env.DB.prepare(query + " LIMIT 0")));
    const hook = url.origin + "/telegram";
    const current = await telegram(env, "getWebhookInfo");
    if (current.url && current.url !== hook) return reply("У основного бота уже есть другой webhook. Проверьте его назначение перед переключением.", 409);
    if (action === "connect") {
      await telegram(env, "setWebhook", { url: hook, secret_token: await secret(env),
        allowed_updates: webhookUpdates, max_connections: 1 });
      const confirmed = await telegram(env, "getWebhookInfo");
      if (confirmed.url !== hook) return reply("Telegram не подтвердил адрес webhook.", 502);
      if (!webhookUpdates.every(type => confirmed.allowed_updates?.includes(type)))
        return reply("Telegram не подтвердил подписку на кнопки и изменения состава канала.", 502);
      return reply("Telegram подтвердил webhook. Бот @" + me.username + ", канал «" + channel.title + "», D1 доступна.");
    }
    if (current.url !== hook) return reply("Сначала подключите webhook.", 409);
    if (action === "roles") return reply(await setupPanel(env));
    const post = await telegram(env, "sendMessage", { chat_id: chatId, text: probeText,
      reply_markup: { inline_keyboard: [[{ text: "Проверить связь", callback_data: "digest:probe" }]] } });
    return reply("Сообщение отправлено. Нажмите кнопку в канале: https://t.me/c/5741455682/" + post.message_id);
  } catch (error) {
    const info = /^(getMe|getChat|getChatMember|getWebhookInfo|setWebhook|sendMessage|editMessageText): /.test(error.message)
      ? error.message : "Проверьте привязку DB, таблицы D1 и доступность сервисов.";
    return reply("Настройка не завершена. " + info, 502);
  }
}

// D1 serializes each batch. A repeated delivery cannot claim a released role
// or overwrite a rating after a later callback.
async function record(env, q, receivedAt) {
  const db = env.DB;
  const action = q.data;
  const user = String(q.from.id);
  const unseen = "NOT EXISTS (SELECT 1 FROM telegram_callbacks WHERE callback_id = ?)";
  const receipt = db.prepare("INSERT OR IGNORE INTO telegram_callbacks VALUES (?, ?, ?)").bind(q.id, action, receivedAt);
  if (action === "digest:probe") {
    await receipt.run();
    if (q.message.text === probeText) {
      await ensurePanelTable(db);
      const messageId = q.message.message_id;
      const [, selected] = await db.batch([
        db.prepare("UPDATE expert_panel SET message_id = ? WHERE chat_id = ? AND message_id IS NULL")
          .bind(messageId, chatId),
        db.prepare("SELECT message_id FROM expert_panel WHERE chat_id = ?").bind(chatId),
      ]);
      if (selected.results[0]?.message_id === messageId) return configurePanel(env, messageId);
    }
    return "Связь с Cloudflare подтверждена. Нажатие записано в D1.";
  }
  if (action === "digest:claim" || action === "digest:release") {
    await ensurePanelTable(db);
    const panel = await db.prepare("SELECT message_id FROM expert_panel WHERE chat_id = ?").bind(chatId).first();
    if (panel?.message_id !== q.message.message_id) return "Используйте кнопки в закрепе «Эксперт канала».";
  }
  let statement;
  if (action === "digest:claim") {
    const current = await db.prepare("SELECT user_id FROM experts WHERE chat_id = ?").bind(chatId).first();
    let departed = null;
    if (current && current.user_id !== user) {
      const member = await telegram(env, "getChatMember", { chat_id: chatId, user_id: Number(current.user_id) });
      if (hasLeft(member)) departed = current.user_id;
    }
    // Replace only the departed owner we actually checked, and only for a fresh callback.
    statement = db.prepare(`INSERT INTO experts (chat_id, user_id) SELECT ?, ? WHERE ` + unseen +
      " ON CONFLICT(chat_id) DO UPDATE SET user_id = excluded.user_id WHERE experts.user_id = ?")
      .bind(chatId, user, q.id, departed);
  } else if (action === "digest:release") {
    statement = db.prepare("DELETE FROM experts WHERE chat_id = ? AND user_id = ? AND " + unseen).bind(chatId, user, q.id);
  } else if (labels.has(action)) {
    await ensureSchema(db);
    statement = db.prepare(`UPDATE news SET rating = ?
      WHERE news_id = (SELECT news_id FROM delivery_log WHERE review_message_id = ?)
        AND ((review_date = ? AND date(?, '+3 hours') >= review_date
              AND NOT EXISTS (SELECT 1 FROM manual_review_closed WHERE day=review_date))
          OR (review_date <> ? AND review_date = date(?, '+3 hours') AND time(?, '+3 hours') < ?))
        AND EXISTS (SELECT 1 FROM experts WHERE chat_id = ? AND user_id = ?) AND ` + unseen)
      .bind(labels.get(action), q.message.message_id, manualDay, receivedAt, manualDay, receivedAt, receivedAt,
            reviewCutoff + ":00", chatId, user, q.id);
  } else {
    return "Неизвестная кнопка.";
  }
  const [result, logged, owner] = await db.batch([statement, receipt,
    db.prepare("SELECT user_id FROM experts WHERE chat_id = ?").bind(chatId)]);
  if (!logged.meta.changes) return "Это нажатие уже обработано.";
  if (action === "digest:claim") return owner.results[0]?.user_id === user ? "Вы действующий эксперт." : "Роль уже занята.";
  if (action === "digest:release") return result.meta.changes ? "Роль освобождена." : "У вас нет роли эксперта.";
  if (owner.results[0]?.user_id !== user) return "Оценку может менять действующий эксперт.";
  return result.meta.changes ? "Сохранено: " + labels.get(action) : "Карточка отсутствует в журнале или время отбора закрыто.";
}

const reviewKeyboard = { inline_keyboard: [[
  { text: "💗 Очень интересно", callback_data: "digest:very" },
  { text: "👍 Интересно", callback_data: "digest:interesting" },
  { text: "👎 Неинтересно", callback_data: "digest:skip" },
]] };

async function enableReviewButtons(env, newsId, messageId) {
  try {
    await telegram(env, "editMessageReplyMarkup", { chat_id: chatId, message_id: messageId, reply_markup: reviewKeyboard });
  } catch (error) {
    if (!/editMessageReplyMarkup: .*message is not modified/i.test(error.message))
      return reply("Карточка " + newsId + " записана в журнал. Проверьте сообщение " + messageId + " и повторите запуск для установки кнопок.", 502);
  }
  return reply("Карточка готова. news_id=" + newsId + ", review_message_id=" + messageId);
}

function validWebLink(value) {
  if (typeof value !== "string" || !value || value.length > 2048) return false;
  try {
    const url = new URL(value);
    return ["http:", "https:"].includes(url.protocol) && !url.username && !url.password;
  } catch { return false; }
}

async function collectedNewsId(source) {
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(source));
  return "pub-" + Array.from(new Uint8Array(digest).slice(0, 16), n => n.toString(16).padStart(2, "0")).join("");
}

const validPriority = value => Number.isInteger(value) && value >= 1 && value <= 4;
const qualified = "n.relevance_check='🟢' AND n.duplicate_check='Основное упоминание' AND n.archive_check='New'";
const pending = "n.archive_check IS NULL AND n.rating IS NULL AND (NULLIF(TRIM(n.relevance_check),'') IS NULL OR n.relevance_check='Требуется проверка')";
const schemaReady = new WeakMap();

async function ensureSchema(db) {
  // Keep a single initialization per binding. Retry after transient D1 errors.
  if (!schemaReady.has(db)) schemaReady.set(db, migrate(db).catch(error => {
    schemaReady.delete(db);
    throw error;
  }));
  return schemaReady.get(db);
}

async function migrate(db) {
  await db.prepare("CREATE TABLE IF NOT EXISTS manual_review_closed (day TEXT PRIMARY KEY, closed_at TEXT NOT NULL)").run();
  const info = await db.prepare("PRAGMA table_info(news)").all();
  const columns = new Set(info.results.map(c => c.name));
  for (const [name, definition] of [
    ["published_at", "TEXT"],
    ["priority", "INTEGER CHECK (priority BETWEEN 1 AND 4 AND typeof(priority) = 'integer' OR priority IS NULL)"],
    ["relevance_reason", "TEXT"],
  ]) {
    if (columns.has(name)) continue;
    try { await db.prepare("ALTER TABLE news ADD COLUMN " + name + " " + definition).run(); }
    catch (error) { if (!/duplicate column name/i.test(error.message)) throw error; }
  }
  await db.prepare("CREATE INDEX IF NOT EXISTS news_source_url ON news(source_url)").run();
  await db.prepare(`CREATE TABLE IF NOT EXISTS qualification_progress (
    news_id TEXT PRIMARY KEY REFERENCES news(news_id) ON DELETE CASCADE,
    fingerprint TEXT NOT NULL, checked_summary TEXT NOT NULL, decision_json TEXT
  )`).run();
  await db.prepare(`CREATE VIEW IF NOT EXISTS qualification_queue AS
SELECT n.* FROM news n LEFT JOIN delivery_log l USING(news_id)
WHERE n.archive_check IS NULL AND n.rating IS NULL
AND (NULLIF(TRIM(n.relevance_check),'') IS NULL OR n.relevance_check='Требуется проверка')
AND l.review_message_id IS NULL AND l.final_message_id IS NULL
AND TRIM(n.news_id)<>'' AND TRIM(n.search_date)<>'' AND TRIM(n.source_url)<>''
AND TRIM(n.title)<>'' AND TRIM(n.summary)<>''`).run();
}

async function collectNews(request, env) {
  if ((env.REVIEW_DISPATCH_KEY || "").length < 32) return reply("Настройте REVIEW_DISPATCH_KEY.", 503);
  if (request.headers.get("Authorization") !== "Bearer " + env.REVIEW_DISPATCH_KEY) return reply("Forbidden", 403);
  const data = await request.json().catch(() => null);
  const end = Date.parse(data?.window_end);
  if (!Number.isFinite(end) || end > Date.now() || new Date(end).toISOString().slice(11) !== "09:42:00.000Z" ||
      !Array.isArray(data.items) || data.items.length > 6)
    return reply("Нужно закрытое окно до 12:42 МСК и не более шести публикаций.", 400);
  const day = new Date(end).toISOString().slice(0, 10);
  const searchDate = day.slice(8) + "." + day.slice(5, 7) + "." + day.slice(2, 4);
  const statements = [], newsIndexes = new Set();
  for (const row of data.items) {
    const pub = Date.parse(row?.published_at);
    if (!row || !validWebLink(row.source_url) || !Number.isFinite(pub) || pub < end - 86400000 || pub >= end ||
        ![["title", 1500], ["summary", 4000], ["category", 1500]].every(([k, max]) =>
          typeof row[k] === "string" && row[k].trim() && row[k].length <= max) ||
        typeof row.companies !== "string" || row.companies.length > 1500 ||
        !Array.isArray(row.materials) || row.materials.length > 4)
      return reply("Неверные поля публикации или дата вне окна.", 400);
    const id = await collectedNewsId(row.source_url);
    newsIndexes.add(statements.length);
    statements.push(env.DB.prepare(`INSERT INTO news
      (news_id,search_date,source_url,title,summary,companies,category,published_at)
      SELECT ?,?,?,?,?,?,?,? WHERE NOT EXISTS (SELECT 1 FROM news WHERE source_url = ?)
      ON CONFLICT(news_id) DO NOTHING`).bind(id, searchDate, row.source_url, row.title, row.summary,
        row.companies || null, row.category, new Date(pub).toISOString(), row.source_url));
    for (const m of row.materials) {
      if (!m || !["image","report"].includes(m.kind) || typeof m.title !== "string" || m.title.length > 1000 ||
          (m.file_url !== null && !validWebLink(m.file_url))) return reply("Неверные поля материала.", 400);
      statements.push(env.DB.prepare(`INSERT INTO materials (news_id,kind,title,source_url,file_url)
        SELECT n.news_id,?,?,n.source_url,? FROM news n WHERE n.source_url = ? AND NOT EXISTS
        (SELECT 1 FROM materials m WHERE m.news_id = n.news_id AND m.kind = ? AND m.file_url IS ?) LIMIT 1`)
        .bind(m.kind, m.title || row.title, m.file_url, row.source_url, m.kind, m.file_url));
    }
  }
  await ensureSchema(env.DB);
  const result = statements.length ? await env.DB.batch(statements) : [];
  let inserted = 0, materials = 0;
  for (const [index, entry] of result.entries()) {
    if (newsIndexes.has(index)) inserted += entry.meta.changes;
    else materials += entry.meta.changes;
  }
  return Response.json({ inserted, existing: data.items.length - inserted, materials });
}

// Dispatch accepts one manually selected publication. Telegram and D1 secrets stay in this Worker.
function editorialLine(line) {
  // Keep product names and abbreviations in Latin script, but reject English sentences.
  const words = line.match(/[а-яё]{2,}/giu) || [];
  if (!words.length || (/\b(?:the|has|have|launch(?:ed|es)|introduce[ds]|announce[ds]|will|for|with|from|is|are)\b/iu.test(line)
      && (line.match(/[a-z]{2,}/giu) || []).length > words.length)) return false;
  if (/итогов[а-яё]* заголов|(?:заголовок|пояснение|комментарий|статус|приоритет|обоснование)\s*:|(?:заголовок|новость|событие|факт|информация|источник) не подтвержд|требует(?:ся)? (?:дополнительн[а-яё]* )?проверк|карточк[а-яё]* (?:для )?эксперт|правил[а-яё]* (?:текущего )?этапа|не удалось (?:подтвердить|проверить)|служебн[а-яё]* (?:комментарий|пометк)|недостаточно (?:данных|информации)|news_id|review_date|archive_check|relevance_check|blocked|headline|[<>{}\p{Cf}\p{Cc}\u2028\u2029]/iu.test(line)) return false;
  if (/^(?:Минфин|Кабмин|Магазин) /u.test(line)) return true;
  return !/^(?:[А-ЯЁ][а-яё-]+ )?[А-ЯЁ][а-яё-]+(?:ов|ев|ин|ова|ева|ина|ский|ская|енко|чук|ян) (?:допустил|заявил|рассказал|сказал|отметил|сообщил|предложил|оценил|предупредил|спрогнозировал|считает|объяснил|назвал|анонсировал)/u.test(line);
}

function validHeadline(value) {
  return typeof value === "string" && value.length <= 500 && value.split("\n").length <= 2 &&
    value.split("\n").every(line => line.trim() === line && editorialLine(line)) &&
    !/\r|https?:\/\/|<\/?(?:b|i|u)>|\*\*|\p{Extended_Pictographic}/iu.test(value);
}

async function dispatchReview(request, env, automatic = false) {
  if ((env.REVIEW_DISPATCH_KEY || "").length < 32) return reply("Настройте секрет REVIEW_DISPATCH_KEY.", 503);
  if (request.headers.get("Authorization") !== "Bearer " + env.REVIEW_DISPATCH_KEY) return reply("Forbidden", 403);
  const input = await request.json().catch(() => null);
  const fields = ["source_url", "title", "summary", "companies", "category"];
  if (fields.some(k => typeof input?.[k] !== "string" || !input[k].trim()))
    return reply("Заполните ссылку, заголовок, краткое описание, компании и направления.", 400);
  const [source, title, summary, companies, category] = fields.map(k => input[k].trim());
  let url;
  try { url = new URL(source); } catch { return reply("Проверьте URL исходной публикации.", 400); }
  if (!["http:", "https:"].includes(url.protocol) || url.username || url.password)
    return reply("Нужна открытая ссылка на исходную публикацию.", 400);
  if (!validHeadline(input.headline ?? title)) return reply("Нужен заголовок и не более одной строки пояснения.",400);
  if (source.length > 2048 || title.length > 1500 || summary.length > 4000 || companies.length > 1500 || category.length > 1500)
    return reply("Слишком длинное поле карточки.", 400);

  const db = env.DB;
  await ensureSchema(db);
  const matches = await db.prepare("SELECT news_id FROM news WHERE source_url = ? LIMIT 2").bind(source).all();
  if (matches.results.length > 1) return reply("В реестре несколько новостей с этим URL. Проверьте дубли.", 409);
  const newsId = matches.results[0]?.news_id ?? await collectedNewsId(source);
  const stamp = new Date(Date.now() + 3 * 3600000).toISOString();
  const day = stamp.slice(0, 10);
  if (day === manualDay ? await manualClosed(db) : stamp.slice(11, 16) >= reviewCutoff)
    return reply(`Сегодня отбор уже закрыт. Запустите в день отбора до ${reviewCutoff} МСК.`, 409);
  const previous = await db.prepare("SELECT review_message_id FROM delivery_log WHERE news_id = ?").bind(newsId).first();
  if (previous?.review_message_id) return enableReviewButtons(env, newsId, previous.review_message_id);
  const me = await telegram(env, "getMe");
  const hook = await telegram(env, "getWebhookInfo");
  if (me.username?.toLowerCase() !== botUsername.toLowerCase() || hook.url !== new URL("/telegram", request.url).href)
    return reply("Проверьте рабочего бота и подключение webhook для этого Worker.", 409);

  if (!automatic && validPriority(input.priority) && typeof input.relevance_reason === "string"
      && input.relevance_reason.trim() && input.relevance_reason.length <= 4000) {
    const searchDate = day.slice(8) + "." + day.slice(5, 7) + "." + day.slice(2, 4);
    // Only an explicit manual qualification can create a new row through the manual workflow.
    await db.prepare("INSERT OR IGNORE INTO news (news_id,search_date,source_url,title,summary,companies,category,"
      + "archive_check,source_selection_reason,review_date,relevance_check,duplicate_check,priority,relevance_reason) "
      + "VALUES (?,?,?,?,?,?,?,'New','Ручной отбор',?,'🟢','Основное упоминание',?,?)")
      .bind(newsId,searchDate,source,title,summary,companies,category,day,input.priority,input.relevance_reason).run();
    await db.prepare("UPDATE news AS n SET companies=?,category=?,archive_check='New',source_selection_reason='Ручной отбор',"
      + "review_date=?,relevance_check='🟢',duplicate_check='Основное упоминание',priority=?,relevance_reason=? "
      + "WHERE n.news_id=? AND n.source_url=? AND n.review_date IS NULL AND n.relevance_check IS NULL AND "
      + pending + " AND n.duplicate_check IS NULL")
      .bind(companies,category,day,input.priority,input.relevance_reason,newsId,source).run();
  }
  const row = await db.prepare("SELECT * FROM news n WHERE news_id=? AND " + qualified).bind(newsId).first();
  if (!row || row.source_url !== source || row.review_date !== day || row.rating !== null || !validPriority(row.priority))
    return reply("Запись не прошла квалификацию или не ожидает сегодняшнего отбора.", 409);
  const list = value => (value || "").split("/").map(s => s.trim()).filter(Boolean).join(", ");
  const html = value => value.replaceAll("&", "&amp;").replaceAll("<", "&lt;").replaceAll(">", "&gt;");
  const text = html(input.headline || row.title) + "\n" + html(row.source_url) +
    "\n\n<i>Компания: " + html(list(row.companies)) + "</i>\n<i>Направление: " + html(list(row.category)) + "</i>";
  if (!row.companies || !row.category || text.length > 4096) return reply("Проверьте поля карточки в реестре.", 409);

  // Telegram sendMessage has no idempotency key. Keep the reservation after an uncertain outcome.
  await db.prepare("CREATE TABLE IF NOT EXISTS review_send_locks (news_id TEXT PRIMARY KEY REFERENCES news(news_id), reserved_at TEXT NOT NULL)").run();
  const [, lock] = await db.batch([
    db.prepare("INSERT OR IGNORE INTO delivery_log (news_id) VALUES (?)").bind(newsId),
    db.prepare(`INSERT OR IGNORE INTO review_send_locks SELECT news_id, datetime('now') FROM delivery_log
      WHERE news_id = ? AND review_message_id IS NULL`).bind(newsId),
  ]);
  if (!lock.meta.changes) {
    const saved = await db.prepare("SELECT review_message_id FROM delivery_log WHERE news_id = ?").bind(newsId).first();
    if (saved?.review_message_id) return enableReviewButtons(env, newsId, saved.review_message_id);
    return reply("Есть незавершённая отправка для " + newsId + ". Сверьте канал с журналом по инструкции.", 409);
  }

  let post;
  try {
    post = await telegram(env, "sendMessage", { chat_id: chatId, text, parse_mode: "HTML", link_preview_options: { is_disabled: true } });
  } catch (error) {
    if (error.telegramCode >= 400 && error.telegramCode < 500) {
      await db.prepare("DELETE FROM review_send_locks WHERE news_id = ?").bind(newsId).run();
      return reply("Telegram отклонил отправку: " + error.message, 502);
    }
    return reply("Telegram не подтвердил результат для " + newsId + ". Проверьте канал перед повтором.", 502);
  }
  if (!Number.isSafeInteger(post?.message_id) || post.message_id <= 0 || String(post.chat?.id) !== chatId)
    return reply("Нет подтверждённого ID сообщения для " + newsId + ". Проверьте канал.", 502);
  try {
    const [saved] = await db.batch([
      db.prepare("UPDATE delivery_log SET review_message_id = ? WHERE news_id = ? AND review_message_id IS NULL")
        .bind(post.message_id, newsId),
      db.prepare(`DELETE FROM review_send_locks WHERE news_id = ? AND EXISTS
        (SELECT 1 FROM delivery_log WHERE news_id = ? AND review_message_id = ?)`).bind(newsId, newsId, post.message_id),
    ]);
    if (!saved.meta.changes) return reply("Сверьте журнал вручную: news_id=" + newsId + ", review_message_id=" + post.message_id, 409);
  } catch {
    return reply("Карточка отправлена. Сверьте журнал: news_id=" + newsId + ", review_message_id=" + post.message_id, 502);
  }
  return enableReviewButtons(env, newsId, post.message_id);
}

const isoSearchDate = "('20'||substr(n.search_date,7,2)||'-'||substr(n.search_date,4,2)||'-'||substr(n.search_date,1,2))";
const finalEligible = qualified + " AND n.review_date=? AND n.rating IN ('Интересно','Очень интересно') AND l.final_message_id IS NULL";

async function edition(request, env) {
  if ((env.REVIEW_DISPATCH_KEY || "").length < 32 ||
      request.headers.get("Authorization") !== "Bearer " + env.REVIEW_DISPATCH_KEY) return reply("Forbidden", 403);
  const input = await request.json();
  const db = env.DB;
  const {action, day, news_id: id} = input;
  const now = new Date(Date.now() + 3 * 3600000).toISOString();
  const today = now.slice(0, 10);
  const localTime = now.slice(11, 16);
  if (!["materials", "short"].includes(action) && (!/^\d{4}-\d{2}-\d{2}$/.test(day) || day > today))
    return reply("Проверьте дату выпуска.", 400);
  await ensureSchema(db);
  const closed = day === manualDay ? await manualClosed(db) :
    day < today || (day === today && localTime >= reviewCutoff);
  const canPublish = day === manualDay ? closed :
    day < today || (day === today && localTime >= publicationTime);
  if (action === "manual-status" && day === manualDay) {
    const counts = await db.prepare(`SELECT count(*) AS total,
      count(p.checked_summary) AS summaries, count(p.decision_json) AS decisions,
      count(n.archive_check) AS completed, count(n.review_date) AS selected,
      count(l.review_message_id) AS delivered, count(n.rating) AS rated,
      count(l.final_message_id) AS published
      FROM news n LEFT JOIN delivery_log l USING(news_id)
      LEFT JOIN qualification_progress p USING(news_id) WHERE ${isoSearchDate}=?`).bind(day).first();
    return Response.json({manual_day:day, manual_open:!closed, counts});
  }
  if (action === "manual-close" && day === manualDay && input.confirm === manualDay) {
    const [, result] = await db.batch([
      db.prepare("INSERT OR IGNORE INTO manual_review_closed(day,closed_at) VALUES (?,datetime('now'))").bind(day),
      db.prepare("UPDATE news SET rating='Неинтересно' WHERE review_date=? AND rating IS NULL AND archive_check='New'").bind(day),
    ]);
    return Response.json({closed:result.meta.changes, manual_closed:true});
  }
  if (action === "queue") {
    const conditions = {
      pending: isoSearchDate + "=?",
      archive: isoSearchDate + "<=? AND n.archive_check='New'",
      cards: qualified + " AND n.review_date=? AND n.rating IS NULL AND l.review_message_id IS NULL AND l.final_message_id IS NULL",
      final: finalEligible,
    };
    if (!Object.hasOwn(conditions, input.queue)) return reply("Неизвестная очередь.", 400);
    if (input.queue === "final" && !closed) return reply("Отбор ещё открыт.", 409);
    const fields = input.queue === "archive" ? "n.news_id,n.source_url,n.title,n.companies,n.summary" :
      input.queue === "pending" ? "n.*,p.fingerprint,p.checked_summary,p.decision_json" : "n.*";
    const from = input.queue === "pending" ? "qualification_queue n LEFT JOIN qualification_progress p USING(news_id)" :
      "news n LEFT JOIN delivery_log l USING(news_id)";
    const {results} = await db.prepare("SELECT " + fields + " FROM " + from + " WHERE "
      + conditions[input.queue] + " AND n.news_id>? ORDER BY n.news_id LIMIT 100").bind(day, input.after || "").all();
    return Response.json({rows: results, qualification_version: 2, progress_version: 1,
      manual_day:manualDay, manual_open:day === manualDay && !closed});
  }
  if (action === "checkpoint") {
    const rows = input.rows;
    if (!Array.isArray(rows) || !rows.length || rows.length > 12 ||
        rows.some(r => !r || typeof r.news_id !== "string" || !/^[a-f0-9]{64}$/.test(r.fingerprint) ||
          typeof r.summary !== "string" || !r.summary.trim() || r.summary.length > 4000 ||
          (r.decision != null && (typeof r.decision.relevant !== "boolean" ||
            typeof r.decision.is_original !== "boolean" || JSON.stringify(r.decision).length > 40000))) ||
        new Set(rows.map(r => r.news_id)).size !== rows.length)
      return reply("Некорректные промежуточные данные.",400);
    // Never reopen a completed, delivered or manually rated row.
    const saved = await db.batch(rows.map(r => db.prepare(`
      INSERT INTO qualification_progress(news_id,fingerprint,checked_summary,decision_json)
      SELECT n.news_id,?,?,? FROM qualification_queue n WHERE n.news_id=? AND ${isoSearchDate}=?
      ON CONFLICT(news_id) DO UPDATE SET fingerprint=excluded.fingerprint,
        checked_summary=excluded.checked_summary,decision_json=excluded.decision_json
      WHERE qualification_progress.fingerprint<>excluded.fingerprint
        OR qualification_progress.decision_json IS NULL OR excluded.decision_json IS NOT NULL`)
      .bind(r.fingerprint,r.summary,r.decision == null ? null : JSON.stringify(r.decision),r.news_id,day)));
    return Response.json({changed:saved.reduce((n, s) => n+s.meta.changes, 0)});
  }
  if (action === "recheck") {
    if (typeof input.reason !== "string" || !input.reason.trim() || input.reason.length > 4000)
      return reply("Укажите причину повторной проверки.",400);
    const result = await db.prepare("UPDATE news AS n SET relevance_check='Требуется проверка',relevance_reason=?,priority=NULL "
      + "WHERE n.news_id=? AND " + isoSearchDate + "=? AND " + pending
      + " AND NOT EXISTS (SELECT 1 FROM delivery_log WHERE news_id=n.news_id AND (review_message_id IS NOT NULL OR final_message_id IS NOT NULL))")
      .bind(input.reason,id,day).run();
    return Response.json({changed:result.meta.changes});
  }
  if (action === "decision") {
    const r = input.row;
    const fields = ["news_id","country","companies","category","event_type","source_type","summary","relevance_reason","main_id"];
    if (!r || fields.some(k => typeof r[k] !== "string" || r[k].length > 4000) ||
        !r.relevance_reason.trim() || !r.summary.trim() || (r.priority != null && !validPriority(r.priority)) ||
        (r.relevant && (!validPriority(r.priority) || !r.event_type.trim() || !r.companies.trim() || !r.category.trim() ||
          typeof r.source_selection_reason !== "string" || !r.source_selection_reason.trim() || r.source_selection_reason.length > 4000)) ||
        typeof r.relevant !== "boolean" || !/^\d{4}-\d{2}-\d{2}$/.test(r.review_date) || r.review_date < day)
      return reply("Неверные поля решения.", 400);
    const primary = r.main_id === r.news_id;
    const duplicate = "Дубль " + r.main_id;
    const isNew = primary && r.relevant;
    const [changed] = await db.batch([
      db.prepare("UPDATE news AS n SET country=?,companies=?,category=?,event_type=?,source_type=?,summary=?,"
        + "relevance_check=?,relevance_reason=?,priority=?,source_selection_reason=?,duplicate_check=?,archive_check=?,review_date=? WHERE n.news_id=? AND "
        + isoSearchDate + "=? AND " + pending + " AND NOT EXISTS "
        + "(SELECT 1 FROM delivery_log WHERE news_id=n.news_id AND (review_message_id IS NOT NULL OR final_message_id IS NOT NULL))")
        .bind(r.country,r.companies,r.category,r.event_type,r.source_type,r.summary,r.relevant?"🟢":"🔴",
          r.relevance_reason,r.priority ?? null,r.relevant?r.source_selection_reason:null,
          r.relevant?(primary?"Основное упоминание":duplicate):null, isNew?"New":(r.relevant?duplicate:"Отклонено"),
          isNew?r.review_date:null,r.news_id,day),
      db.prepare("INSERT OR IGNORE INTO delivery_log(news_id) SELECT news_id FROM news WHERE news_id=? AND archive_check='New'").bind(r.news_id),
      db.prepare("DELETE FROM qualification_progress WHERE news_id=? AND EXISTS (SELECT 1 FROM news WHERE news_id=? AND archive_check IS NOT NULL)").bind(r.news_id,r.news_id),
    ]);
    return Response.json({changed: changed.meta.changes});
  }
  if (action === "card") {
    if (day !== today || closed || !validHeadline(input.headline))
      return reply("Неверное время или заголовок карточки.", 409);
    const row = await db.prepare("SELECT * FROM news n WHERE news_id=? AND review_date=? AND n.rating IS NULL AND " + qualified).bind(id,day).first();
    if (!validPriority(row?.priority)) return reply("Проверьте квалификацию и приоритет карточки.", 409);
    const result = await dispatchReview(new Request(request.url, {method:"POST",headers:request.headers,
      body:JSON.stringify({...row,headline:input.headline})}),env,true);
    return result.ok ? Response.json({ok:true}) : result;
  }
  if (action === "close" && closed) {
    const result = await db.prepare("UPDATE news SET rating='Неинтересно' WHERE review_date=? AND rating IS NULL AND archive_check='New'").bind(day).run();
    return Response.json({closed:result.meta.changes});
  }
  if (action === "materials") {
    const {results} = await db.prepare("SELECT kind,title,author,source_url,file_url,caption FROM materials WHERE news_id=?").bind(id).all();
    return Response.json({rows:results});
  }
  if (action === "short" && /^https:\/\/clck\.ru\/[A-Za-z0-9]+$/.test(input.url)) {
    const row = await db.prepare("SELECT review_date FROM news n WHERE news_id=? AND " + qualified).bind(id).first();
    if (!row?.review_date || row.review_date > today ||
        (row.review_date === manualDay ? !(await manualClosed(db)) : row.review_date === today && localTime < reviewCutoff))
      return reply("Ссылка доступна после закрытия отбора.", 409);
    const [_, found] = await db.batch([
      db.prepare("UPDATE news SET short_url=? WHERE news_id=? AND rating IN ('Интересно','Очень интересно') AND coalesce(short_url,'')=''").bind(input.url,id),
      db.prepare("SELECT short_url FROM news WHERE news_id=?").bind(id)]);
    return Response.json({url:found.results[0]?.short_url});
  }
  if (action === "plan" && closed) {
    await db.prepare("CREATE TABLE IF NOT EXISTS edition_plans (day TEXT PRIMARY KEY, posts TEXT NOT NULL)").run();
    if (Array.isArray(input.posts)) {
      const keys = input.posts.flatMap(p => p.ids);
      if (!keys.length || new Set(keys).size !== keys.length || input.posts.some(p =>
        !p.html || p.html.length > 18000 || !p.ids.length || (p.rating === "Очень интересно" && p.ids.length !== 1)))
        return reply("Неверный план выпуска.",400);
      const eligible = await db.prepare("SELECT n.news_id,n.rating,n.priority FROM news n LEFT JOIN delivery_log l USING(news_id) WHERE "
        + finalEligible).bind(day).all();
      const expected = new Map(eligible.results.map(r => [r.news_id,r]));
      if (keys.length !== expected.size || input.posts.some(p => p.ids.some(id =>
          !validPriority(expected.get(id)?.priority) || expected.get(id).rating !== p.rating)))
        return reply("Проверьте состав выпуска, оценки и приоритеты.",409);
      await db.prepare("INSERT OR IGNORE INTO edition_plans(day,posts) VALUES (?,?)")
        .bind(day, JSON.stringify(input.posts)).run();
    }
    const row = await db.prepare("SELECT posts FROM edition_plans WHERE day=?").bind(day).first();
    return Response.json({posts:row ? JSON.parse(row.posts) : null});
  }
  if (action === "publish" && canPublish) return publishEdition(env, input);
  if (action === "summary" && canPublish) {
    const stats = await db.prepare("SELECT count(*) news, count(DISTINCT l.final_message_id) posts, "
      + "count(*)-count(l.final_message_id) remaining FROM news n LEFT JOIN delivery_log l USING(news_id) "
      + "WHERE " + qualified + " AND n.review_date=? AND n.rating IN ('Интересно','Очень интересно')").bind(day).first();
    if (stats.remaining) return reply("Выпуск ещё не завершён.",409);
    // Older collectors still request this check. Never post service messages.
    return Response.json(stats);
  }
  return reply("Недопустимое действие или время.", 409);
}

// The collector ends every story with its own short URL, including in saved plans.
// Keep each figure inside that story, and send the entire post in one API call.
async function richPublication(db, ids, html, attachments) {
  if (html.replace(/<\/?[bu]>/g, "").includes("<")) return null;
  const slots = ids.map(() => "?").join(",");
  const {results} = await db.prepare("SELECT news_id,short_url FROM news WHERE news_id IN ("+slots+")")
    .bind(...ids).all();
  const links = new Map(results.map(row => [row.news_id, row.short_url]));
  const blocks = [], media = [], used = new Set();
  let story = 0;
  for (const paragraph of html.split(/\n{2,}/)) {
    if (!/^https:\/\/clck\.ru\/[A-Za-z0-9]+$/.test(paragraph)) {
      blocks.push("<p>" + paragraph.replaceAll("\n", "<br>") + "</p>");
      continue;
    }
    const newsId = ids[story++];
    if (paragraph !== links.get(newsId)) return null;
    blocks.push(`<p><a href="${paragraph}">${paragraph}</a></p>`);
    for (const file of attachments) {
      if (file.news_id !== newsId || used.has(file.file_url)) continue;
      used.add(file.file_url);
      const type = file.kind === "image" ? "photo" : "document";
      const id = "file" + media.length;
      media.push({id, media:{type, media:file.file_url}});
      const tag = type === "photo" ? `<img src="tg://photo?id=${id}"/>`
        : `<tg-document src="tg://document?id=${id}"></tg-document>`;
      const caption = file.caption.replaceAll("&", "&amp;").replaceAll("<", "&lt;").replaceAll(">", "&gt;");
      blocks.push(`<figure>${tag}<figcaption>${caption}</figcaption></figure>`);
    }
  }
  if (story !== ids.length || !media.length) return null;
  return {html:blocks.join("\n"), media};
}

async function publishEdition(env, input) {
  const {day, ids, html, attachments} = input;
  if (!Array.isArray(ids) || !ids.length || ids.length > 90 || ids.length !== new Set(ids).size ||
      (input.rating === "Очень интересно" && ids.length !== 1) || !Array.isArray(attachments) || typeof html !== "string" || !html.trim() ||
      html.replace(/<\/?(b|u)>/g,"").replace(/&(amp|lt|gt|quot|#x27);/g,"x").length > 4096)
    return reply("Проверьте состав и длину поста.",400);
  const db = env.DB, slots = ids.map(()=>"?").join(",");
  const delivered = await db.prepare("SELECT count(*) AS count, count(DISTINCT final_message_id) AS messages "
    + "FROM delivery_log JOIN news USING(news_id) WHERE news_id IN ("+slots+") AND review_date=? AND final_message_id IS NOT NULL")
    .bind(...ids,day).first();
  if (delivered.count === ids.length && delivered.messages === 1) return Response.json({already_sent:true});
  const fixes = Object.entries(input.corrections || {});
  if (fixes.some(([id, text])=>!ids.includes(id) || typeof text !== "string" || !text.trim() || text.length > 4000))
    return reply("Проверьте исправления кратких описаний.",400);
  for (const file of attachments) {
    if (!ids.includes(file?.news_id) || !["image","report"].includes(file.kind) || !validWebLink(file.file_url) || typeof file.caption !== "string" || !file.caption.trim() || file.caption.length > 1024 ||
        !await db.prepare("SELECT 1 FROM materials WHERE kind=? AND file_url=? AND news_id=? LIMIT 1")
          .bind(file.kind,file.file_url,file.news_id).first()) return reply("Вложение не подтверждено.",400);
  }
  const rich = attachments.length ? await richPublication(db, ids, html, attachments) : null;
  if (attachments.length && !rich) return reply("Проверьте порядок новостей и ссылки для вложений.",400);
  await db.prepare("CREATE TABLE IF NOT EXISTS final_send_locks (news_id TEXT PRIMARY KEY, reservation TEXT NOT NULL)").run();
  const ticket = crypto.randomUUID();
  // A single INSERT obtains every reservation or none. Uncertain Telegram results retain the lock.
  const ready = "SELECT n.news_id FROM news n JOIN delivery_log l USING(news_id) WHERE " + finalEligible +
    " AND n.rating=? AND n.news_id IN (" + slots + ") AND NOT EXISTS (SELECT 1 FROM final_send_locks x WHERE x.news_id=n.news_id)";
  const locked = await db.prepare("WITH ready AS (" + ready + ") INSERT INTO final_send_locks SELECT news_id,? FROM ready "
    + "WHERE (SELECT count(*) FROM ready)=?").bind(day,input.rating,...ids,ticket,ids.length).run();
  if (locked.meta.changes !== ids.length) return reply("Публикация уже отправлена или требует сверки.",409);
  let post;
  try {
    post = rich ? await telegram(env, "sendRichMessage", {chat_id:chatId, rich_message:rich})
      : await telegram(env,"sendMessage",{chat_id:chatId,text:html,parse_mode:"HTML",link_preview_options:{is_disabled:true}});
  } catch (e) {
    if (e.telegramCode >= 400 && e.telegramCode < 500)
      await db.prepare("DELETE FROM final_send_locks WHERE reservation=?").bind(ticket).run();
    throw e;
  }
  if (!Number.isSafeInteger(post?.message_id) || String(post.chat?.id) !== chatId) throw Error("Telegram message ID");
  await db.batch([
    ...fixes.map(([id, text])=>db.prepare("UPDATE news SET summary=? WHERE news_id=?").bind(text,id)),
    db.prepare("UPDATE delivery_log SET final_message_id=? WHERE news_id IN (SELECT news_id FROM final_send_locks WHERE reservation=?)")
      .bind(post.message_id,ticket),
    db.prepare("DELETE FROM final_send_locks WHERE reservation=?").bind(ticket),
  ]);
  return Response.json({message_id:post.message_id});
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    if (!env.DB || !env.TELEGRAM_BOT_TOKEN || (env.SETUP_KEY || "").length < 32)
      return reply("Для подключения задайте DB, TELEGRAM_BOT_TOKEN и SETUP_KEY (от 32 символов).", 503);
    if (request.method === "GET" && url.pathname === "/") return reply(page, 200, true);
    if (request.method === "POST" && url.pathname === "/setup") return setup(request, env, url);
    if (request.method === "POST" && url.pathname === "/edition") {
      try { return await edition(request, env); }
      catch { return reply("Не удалось завершить этап. Сверьте журнал D1 перед повтором.", 502); }
    }
    if (request.method === "POST" && url.pathname === "/collect") {
      try { return await collectNews(request, env); }
      catch { return reply("Сбой записи кандидатов в D1. Можно повторить то же окно.", 503); }
    }
    if (request.method === "POST" && url.pathname === "/review-card") {
      try { return await dispatchReview(request, env); }
      catch { return reply("Не удалось завершить отправку. Проверьте привязку DB и доступность Telegram, затем повторите для того же URL.", 502); }
    }
    if (request.method !== "POST" || url.pathname !== "/telegram") return reply("Not found", 404);
    if (request.headers.get("X-Telegram-Bot-Api-Secret-Token") !== await secret(env)) return reply("Forbidden", 403);
    const receivedAt = new Date().toISOString();
    const update = await request.json();
    try {
      if (update.chat_member) {
        await releaseDepartedExpert(env.DB, update, receivedAt);
        return reply("OK");
      }
      const q = update.callback_query;
      if (!q || String(q.message?.chat?.id) !== chatId || !q.data?.startsWith("digest:")) return reply("OK");
      const member = await telegram(env, "getChatMember", { chat_id: chatId, user_id: q.from.id });
      const allowed = ["creator", "administrator", "member"].includes(member.status);
      const text = allowed ? await record(env, q, receivedAt) : "Доступно участникам канала.";
      try { await telegram(env, "answerCallbackQuery", { callback_query_id: q.id, text }); }
      catch { console.warn("Telegram callback acknowledgement unavailable"); }
      return reply("OK");
    } catch { return reply("Повторите доставку.", 503); }
  },
  async scheduled(event, env) {
    await env.DB.prepare(`UPDATE news SET rating = 'Неинтересно' WHERE rating IS NULL AND review_date <> ? AND
      datetime(review_date || ' ' || ?, '-3 hours') <= datetime(?)`)
      .bind(manualDay, reviewCutoff + ":00", new Date(event.scheduledTime).toISOString()).run();
  },
};
