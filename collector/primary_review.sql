CREATE VIEW IF NOT EXISTS primary_review_queue AS
SELECT news_id, search_date, source_url, title, summary, published_at
FROM news
WHERE NULLIF(TRIM(news_id), '') IS NOT NULL
  AND NULLIF(TRIM(search_date), '') IS NOT NULL
  AND NULLIF(TRIM(source_url), '') IS NOT NULL
  AND NULLIF(TRIM(title), '') IS NOT NULL
  AND NULLIF(TRIM(summary), '') IS NOT NULL
  AND NULLIF(TRIM(relevance_check), '') IS NULL;

CREATE VIEW IF NOT EXISTS qualification_queue AS
SELECT n.* FROM news n LEFT JOIN delivery_log l USING(news_id)
WHERE n.archive_check IS NULL AND n.rating IS NULL
AND (NULLIF(TRIM(n.relevance_check),'') IS NULL OR n.relevance_check='Требуется проверка')
AND l.review_message_id IS NULL AND l.final_message_id IS NULL
AND TRIM(n.news_id)<>'' AND TRIM(n.search_date)<>'' AND TRIM(n.source_url)<>''
AND TRIM(n.title)<>'' AND TRIM(n.summary)<>'';
