-- Existing databases only. Check PRAGMA table_info(news) first and run each missing ALTER once.
-- Do not guess the priority of historical publications or repurpose source_selection_reason.
ALTER TABLE news ADD COLUMN priority INTEGER CHECK (priority BETWEEN 1 AND 4 AND typeof(priority) = 'integer' OR priority IS NULL);
ALTER TABLE news ADD COLUMN relevance_reason TEXT;

CREATE VIEW IF NOT EXISTS qualification_queue AS
SELECT n.* FROM news n LEFT JOIN delivery_log l USING(news_id)
WHERE n.archive_check IS NULL AND n.rating IS NULL
AND (NULLIF(TRIM(n.relevance_check),'') IS NULL OR n.relevance_check='Требуется проверка')
AND l.review_message_id IS NULL AND l.final_message_id IS NULL
AND TRIM(n.news_id)<>'' AND TRIM(n.search_date)<>'' AND TRIM(n.source_url)<>''
AND TRIM(n.title)<>'' AND TRIM(n.summary)<>'';
