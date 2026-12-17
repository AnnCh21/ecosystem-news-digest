import assert from "node:assert/strict";
import {createHash} from "node:crypto";
import {readFileSync} from "node:fs";
import {DatabaseSync} from "node:sqlite";
import test from "node:test";
import worker from "./worker.mjs";

test("editorial queues, expert rating, final reservation and replay", async t => {
  const sql = new DatabaseSync(":memory:");
  t.after(() => sql.close());
  sql.exec(readFileSync(new URL("schema.sql", import.meta.url), "utf8"));
  const db = {
    prepare(statement) {
      function bound(values) {
        const query = sql.prepare(statement);
        return {
          bind: (...args) => bound(args),
          run: () => ({meta: {changes: query.run(...values).changes}}),
          first: () => query.get(...values),
          all: () => ({results:query.all(...values)}),
          execute: () => query.columns().length ? {results:query.all(...values)} : {meta:{changes:query.run(...values).changes}},
        };
      }
      return bound([]);
    },
    batch(statements) {
      sql.exec("BEGIN");
      try {
        const result = statements.map(s=>s.execute());
        sql.exec("COMMIT");
        return result;
      } catch (error) { sql.exec("ROLLBACK"); throw error; }
    },
  };
  const key = "k".repeat(32);
  const env = {DB:db, SETUP_KEY:key, REVIEW_DISPATCH_KEY:key, TELEGRAM_BOT_TOKEN:"local"};
  const day = "2020-01-10";
  async function call(action, input={}, expected=200) {
    const result = await worker.fetch(new Request("https://example.org/edition", {method:"POST",
      headers:{Authorization:"Bearer "+key},body:JSON.stringify({action,day,...input})}),env);
    const body = await result.text();
    assert.equal(result.status,expected,body);
    if (expected !== 200) return;
    return JSON.parse(body);
  }
  let sends = 0;
  const publications = [];
  let rejectRich = false;
  // Exercise the upgrade path on a database predating progress storage.
  sql.exec("DROP TABLE qualification_progress");
  t.mock.method(globalThis,"fetch",async (address,options) => {
    const method = address.split("/").pop();
    if (method.startsWith("send")) publications.push({method, ...JSON.parse(options.body)});
    if (method === "sendRichMessage" && rejectRich)
      return Response.json({ok:false,error_code:400,description:"invalid attachment"}, {status:400});
    if (address.endsWith("/getMe")) return Response.json({ok:true,result:{username:"EcosystemNews_gpb_bot"}});
    if (address.endsWith("/getChatMember")) return Response.json({ok:true,result:{status:"member"}});
    if (address.endsWith("/getWebhookInfo")) return Response.json({ok:true,result:{url:"https://example.org/telegram"}});
    if (address.endsWith("/sendMessage")) {
      sends++;
      if (sends === 1) assert.equal(JSON.parse(options.body).text,
        "Заголовок карточки\nУсловие подписки.\nhttps://example.org/a\n\n<i>Компания: банк</i>\n<i>Направление: платежи</i>");
    }
    return Response.json({ok:true,result:{message_id:sends > 2 ? 78 : 77,chat:{id:"-1005741455682"}}});
  });
  for (const id of ["a","b","c","d"]) {
    sql.prepare("INSERT INTO news(news_id,search_date,source_url,title,summary) VALUES (?,'10.01.20',?,'title','summary')")
      .run(id,"https://example.org/"+id);
    const row = {news_id:id,main_id:id,country:"Россия",companies:"банк",category:"платежи",
      event_type:"Запуск нового продукта или сервиса",source_type:"СМИ",summary:"новость",
      priority:1,relevance_reason:"новая услуга",source_selection_reason:"источник",relevant:true,review_date:day};
    if (id === "d") {
      const progress = {news_id:id,fingerprint:"a".repeat(64),summary:"Проверено"};
      const save = (data, date=day) => call("checkpoint",{day:date,rows:[data]});
      assert.equal((await save(progress,"2020-01-09")).changed,0);
      assert.equal((await save(progress)).changed,1);
      await call("checkpoint",{rows:[progress,progress]},400);
      await call("checkpoint",{rows:[{...progress,decision:{relevant:"true"}}]},400);
      const decision = {relevant:true,is_original:false};
      assert.equal((await save({...progress,decision})).changed,1);
      assert.equal((await save(progress)).changed,0);
      const queue = await call("queue",{queue:"pending"});
      assert.equal(queue.progress_version,1);
      assert.equal(queue.rows[0].checked_summary,progress.summary);
      assert.deepEqual(JSON.parse(queue.rows[0].decision_json),decision);
      assert.equal(queue.rows[0].summary,"summary");
      assert.equal(queue.rows[0].review_date,null);
      await call("recheck",{news_id:id,reason:"Нужно подтвердить стадию"});
      assert.equal((await call("queue",{queue:"pending"})).rows[0].relevance_check,"Требуется проверка");
      assert.ok(!(await call("queue",{queue:"cards"})).rows.some(r=>r.news_id===id));
      await call("decision",{row:{...row,relevant:false,priority:null,relevance_reason:"Только намерение"}});
      const rejected = sql.prepare("SELECT * FROM news WHERE news_id='d'").get();
      assert.equal(rejected.priority,null);
      assert.equal(rejected.source_selection_reason,null);
      assert.equal(rejected.relevance_check,"🔴");
      assert.equal(rejected.review_date,null);
      assert.equal((await save(progress)).changed,0);
      assert.equal(sql.prepare("SELECT COUNT(*) AS n FROM qualification_progress").get().n,0);
      continue;
    }
    for (const priority of [0,5,null,true,1.5]) await call("decision",{row:{...row,priority}},400);
    await call("decision",{row});
    const saved = sql.prepare("SELECT * FROM news WHERE news_id=?").get(id);
    assert.equal(saved.priority,1);
    assert.equal(saved.relevance_reason,"новая услуга");
    assert.equal(saved.source_selection_reason,"источник");
    assert.equal((await call("recheck",{news_id:id,reason:"Повтор"})).changed,0);
  }
  assert.equal((await call("queue",{queue:"pending"})).rows.length,0);
  let now = Date.parse(day+"T13:29:59Z");
  t.mock.method(Date,"now",()=>now);
  async function collectAt(end) {
    const response = await worker.fetch(new Request("https://example.org/collect", {method:"POST",
      headers:{Authorization:"Bearer "+key},body:JSON.stringify({window_end:day+"T"+end+"Z",items:[]})}),env);
    return response.status;
  }
  assert.equal(await collectAt("09:42:00"),200);
  assert.equal(await collectAt("09:42:01"),400);
  for (const headline of ["Тест\n\nУсловие","Заголовок\nЕщё\nТекст","🔹 Карточка","а".repeat(501),
    "Korean government launched a free national AI service for citizens",
    "Южная Корея открыла доступ к ИИ\nИтоговый заголовок не подтверждён для карточки эксперту",
    "Банк открыл сервис\nThis is an English explanation", "Шохин допустил переток средств",
    "Александр Шохин допустил переток средств", "Банк открыл сервис\nТребуется проверка"])
    await call("card",{news_id:"a",headline},409);
  await call("card",{news_id:"a",headline:"Заголовок карточки\nУсловие подписки."});
  await call("card",{news_id:"a",headline:"Заголовок карточки"});
  await call("card",{news_id:"a",headline:"Заголовок карточки"});
  assert.equal(sends,1);
  await call("close",{},409);
  await call("queue",{queue:"final"},409);
  await call("short",{news_id:"a",url:"https://clck.ru/test"},409);
  await worker.scheduled({scheduledTime:now},env);
  assert.equal(sql.prepare("SELECT rating FROM news WHERE news_id='c'").get().rating,null);
  sql.exec("UPDATE news SET rating='Интересно' WHERE news_id IN ('a','b')");
  now = Date.parse(day+"T13:30:00Z");
  await call("card",{news_id:"c",headline:"Карточка"},409);
  await worker.scheduled({scheduledTime:now},env);
  assert.equal(sql.prepare("SELECT rating FROM news WHERE news_id='c'").get().rating,"Неинтересно");
  await call("close");
  assert.equal((await call("short",{news_id:"a",url:"https://clck.ru/test"})).url,"https://clck.ru/test");
  assert.deepEqual((await call("queue",{queue:"final"})).rows.map(r=>r.news_id),["a","b"]);
  const post = {ids:["a","b"],rating:"Интересно",html:"дайджест",attachments:[],corrections:{a:"исправлено"}};
  await call("plan",{posts:[{...post,ids:["a"]}]},409);
  await call("plan",{posts:[{...post,rating:"Очень интересно"}]},400);
  assert.deepEqual((await call("plan",{posts:[post]})).posts,[post]);
  now = Date.parse(day+"T13:38:59Z");
  await call("publish",post,409);
  await call("summary",{},409);
  assert.equal(sends,1);
  now = Date.parse(day+"T13:39:00Z");
  await call("summary",{},409);
  assert.equal((await call("publish",post)).message_id,77);
  assert.equal((await call("publish",post)).already_sent,true);
  assert.deepEqual((await call("queue",{queue:"final"})).rows,[]);
  assert.deepEqual(await call("summary"),{news:2,posts:1,remaining:0});
  assert.equal(sends,2);
  assert.equal(sql.prepare("SELECT count(*) n FROM delivery_log WHERE final_message_id=77").get().n,2);
  assert.equal(sql.prepare("SELECT summary FROM news WHERE news_id='a'").get().summary,"исправлено");
  assert.deepEqual(publications.map(p=>p.method),["sendMessage","sendMessage"]);

  const manual = "2026-12-16";
  now = Date.parse(manual+"T14:30:00Z");
  sql.exec(`INSERT INTO experts VALUES ('-1005741455682','42');
    INSERT INTO news(news_id,search_date,source_url,title,summary,companies,category,priority,
      relevance_check,duplicate_check,archive_check,review_date)
    VALUES ('m','16.12.26','https://example.org/m','Тема','Текст','Банк','Платежи',1,
      '🟢','Основное упоминание','New','2026-12-16')`);
  await worker.scheduled({scheduledTime:now},env);
  assert.equal(sql.prepare("SELECT rating FROM news WHERE news_id='m'").get().rating,null);
  await call("close",{day:manual},409);
  await call("manual-close",{day:manual,confirm:day},409);
  await call("queue",{day:manual,queue:"final"},409);
  await call("plan",{day:manual},409);
  await call("summary",{day:manual},409);
  await call("card",{day:manual,news_id:"m",headline:"Новость банка"});
  assert.equal(sends,3);
  const status = await call("manual-status",{day:manual});
  assert.equal(status.manual_open,true);
  assert.equal(status.counts.delivered,1);
  const hash = createHash("sha256").update("ecosystem-webhook-v1/"+key).digest("hex");
  const realDate = globalThis.Date;
  t.mock.method(globalThis,"Date",class extends realDate {
    constructor(...args) { super(...(args.length ? args : [now])); }
    static now() { return now; }
  });
  async function rate(data) {
    const callback_query = {data,id:data,from:{id:42},message:{message_id:78,chat:{id:"-1005741455682"}}};
    const reply = await worker.fetch(new Request("https://example.org/telegram",{method:"POST",
      headers:{"X-Telegram-Bot-Api-Secret-Token":hash},body:JSON.stringify({callback_query})}),env);
    assert.equal(reply.status,200);
    return sql.prepare("SELECT rating FROM news WHERE news_id='m'").get().rating;
  }
  assert.equal(await rate("digest:interesting"),"Интересно");
  assert.equal(await rate("digest:very"),"Очень интересно");
  await call("manual-close",{day:manual,confirm:manual});
  assert.equal((await call("manual-status",{day:manual})).manual_open,false);
  assert.equal(await rate("digest:skip"),"Очень интересно");
  assert.deepEqual((await call("queue",{day:manual,queue:"final"})).rows.map(r=>r.news_id),["m"]);
  await call("card",{day:manual,news_id:"m",headline:"Новость банка"},409);

  // A long feature with mixed media must never turn into a text post plus replies.
  const photo = {news_id:"m",kind:"image",file_url:"https://example.org/screen.png?a=1&b=2",caption:"Экран <оплаты> & тарифы"};
  const report = {news_id:"m",kind:"report",file_url:"https://example.org/study.pdf",caption:"Отчёт банка"};
  const addFile = file => sql.prepare("INSERT INTO materials(news_id,kind,title,source_url,file_url) VALUES (?,?,'title','https://example.org',?)")
    .run(file.news_id,file.kind,file.file_url);
  addFile(photo);
  addFile(report);
  await call("short",{day:manual,news_id:"m",url:"https://clck.ru/manual"});
  const feature = {day:manual,ids:["m"],rating:"Очень интересно",
    html:"<b><u>Тема</u></b>\n\n<b>🔹 Банк</b>\n\n"+"Описание ".repeat(140)+"\nУсловия\n\nhttps://clck.ru/manual",
    attachments:[photo,report,photo]};
  publications.length = 0;
  await call("publish",{...feature,html:"https://clck.ru/wrong"},400);
  await call("publish",{...feature,attachments:[{...photo,news_id:"b"}]},400);
  assert.equal(publications.length,0);
  rejectRich = true;
  await call("publish",feature,502);
  assert.deepEqual(publications.map(p=>p.method),["sendRichMessage"]);
  assert.equal(sql.prepare("SELECT final_message_id FROM delivery_log WHERE news_id='m'").get().final_message_id,null);
  rejectRich = false;
  publications.length = 0;
  assert.equal((await call("publish",feature)).message_id,78);
  assert.equal((await call("publish",feature)).already_sent,true);
  assert.deepEqual(publications.map(p=>p.method),["sendRichMessage"]);
  const rich = publications[0].rich_message;
  assert.deepEqual(rich.media,[{id:"file0",media:{type:"photo",media:photo.file_url}},
    {id:"file1",media:{type:"document",media:report.file_url}}]);
  assert.ok(rich.html.includes("<br>Условия</p>"));
  assert.ok(rich.html.includes('<figure><img src="tg://photo?id=file0"/><figcaption>Экран &lt;оплаты&gt; &amp; тарифы</figcaption></figure>'));
  assert.ok(rich.html.includes('<tg-document src="tg://document?id=file1"></tg-document>'));

  // The order of files in a saved plan must not move them to another story.
  sql.exec("UPDATE delivery_log SET final_message_id=NULL WHERE news_id IN ('a','b'); UPDATE news SET short_url='https://clck.ru/second' WHERE news_id='b'");
  const digest = {...post,html:"<b>Первая</b>\n\nhttps://clck.ru/test\n\n<b>Вторая</b>\n\nhttps://clck.ru/second",
    attachments:[{...report,news_id:"b"},{...photo,news_id:"a"}]};
  digest.attachments.forEach(addFile);
  publications.length = 0;
  await call("publish",{...digest,ids:["b","a"]},400);
  await call("publish",digest);
  assert.deepEqual(publications.map(p=>p.method),["sendRichMessage"]);
  const message = publications[0].rich_message;
  assert.match(message.html,/Первая.*clck\.ru\/test.*<img .*Вторая.*clck\.ru\/second.*<tg-document /s);
  assert.deepEqual(message.media.map(m=>m.media.media),[photo.file_url,report.file_url]);
  assert.equal(sql.prepare("SELECT count(*) n FROM delivery_log WHERE news_id IN ('a','b') AND final_message_id=78").get().n,2);
});
