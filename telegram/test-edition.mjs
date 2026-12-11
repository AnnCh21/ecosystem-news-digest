import assert from "node:assert/strict";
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
  async function call(action, input={}) {
    const result = await worker.fetch(new Request("https://example.org/edition", {method:"POST",
      headers:{Authorization:"Bearer "+key},body:JSON.stringify({action,day,...input})}),env);
    const body = await result.text();
    assert.equal(result.status,200,body);
    return JSON.parse(body);
  }
  let sends = 0;
  t.mock.method(globalThis,"fetch",async (address,options) => {
    if (address.endsWith("/getMe")) return Response.json({ok:true,result:{username:"EcosystemNews_gpb_bot"}});
    if (address.endsWith("/getWebhookInfo")) return Response.json({ok:true,result:{url:"https://example.org/telegram"}});
    if (address.endsWith("/sendMessage")) {
      sends++;
      if (sends === 1) assert.match(JSON.parse(options.body).text, /Заголовок карточки/);
    }
    return Response.json({ok:true,result:{message_id:77,chat:{id:"-1005741455682"}}});
  });
  for (const id of ["a","b","c"]) {
    sql.prepare("INSERT INTO news(news_id,search_date,source_url,title,summary) VALUES (?,'10.01.20',?,'title','summary')")
      .run(id,"https://example.org/"+id);
    await call("decision",{row:{news_id:id,main_id:id,country:"Россия",companies:"банк",category:"платежи",
      event_type:"запуск",source_type:"СМИ",summary:"новость",reason:"источник",relevant:true,review_date:day}});
  }
  assert.equal((await call("queue",{queue:"pending"})).rows.length,0);
  const clock = t.mock.method(Date,"now",()=>Date.parse(day+"T12:00:00Z"));
  await call("card",{news_id:"a",headline:"Заголовок карточки"});
  await call("card",{news_id:"a",headline:"Заголовок карточки"});
  assert.equal(sends,1);
  clock.mock.restore();
  sql.exec("UPDATE news SET rating='Интересно' WHERE news_id IN ('a','b')");
  await call("close");
  assert.deepEqual((await call("queue",{queue:"final"})).rows.map(r=>r.news_id),["a","b"]);
  const post = {ids:["a","b"],rating:"Интересно",html:"дайджест",attachments:[],corrections:{a:"исправлено"}};
  assert.deepEqual((await call("plan",{posts:[post]})).posts,[post]);
  assert.equal((await call("publish",post)).message_id,77);
  assert.equal((await call("publish",post)).already_sent,true);
  assert.equal(sends,2);
  assert.equal(sql.prepare("SELECT count(*) n FROM delivery_log WHERE final_message_id=77").get().n,2);
  assert.equal(sql.prepare("SELECT summary FROM news WHERE news_id='a'").get().summary,"исправлено");
});
