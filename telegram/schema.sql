CREATE TABLE IF NOT EXISTS news (
  news_id TEXT PRIMARY KEY NOT NULL,
  search_date TEXT NOT NULL,
  source_url TEXT NOT NULL,
  title TEXT NOT NULL,
  summary TEXT NOT NULL,
  country TEXT,
  companies TEXT,
  category TEXT,
  event_type TEXT,
  source_type TEXT,
  relevance_check TEXT,
  relevance_reason TEXT,
  priority INTEGER CHECK (priority BETWEEN 1 AND 4 AND typeof(priority) = 'integer' OR priority IS NULL),
  duplicate_check TEXT,
  source_selection_reason TEXT,
  archive_check TEXT,
  review_date TEXT,
  rating TEXT CHECK (rating IN ('Неинтересно', 'Интересно', 'Очень интересно')),
  short_url TEXT,
  published_at TEXT
);

CREATE INDEX IF NOT EXISTS news_source_url ON news(source_url);

CREATE TABLE IF NOT EXISTS manual_review_closed (day TEXT PRIMARY KEY, closed_at TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS qualification_progress (
  news_id TEXT PRIMARY KEY REFERENCES news(news_id) ON DELETE CASCADE,
  fingerprint TEXT NOT NULL,
  checked_summary TEXT NOT NULL,
  decision_json TEXT
);

CREATE TABLE IF NOT EXISTS delivery_log (
  news_id TEXT PRIMARY KEY NOT NULL REFERENCES news(news_id),
  review_message_id INTEGER UNIQUE,
  final_message_id INTEGER
);

CREATE TABLE IF NOT EXISTS review_send_locks (
  news_id TEXT PRIMARY KEY REFERENCES news(news_id),
  reserved_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS materials (
  material_id INTEGER PRIMARY KEY,
  news_id TEXT NOT NULL REFERENCES news(news_id),
  kind TEXT NOT NULL,
  title TEXT NOT NULL,
  author TEXT,
  source_url TEXT NOT NULL,
  file_url TEXT,
  caption TEXT
);

CREATE TABLE IF NOT EXISTS experts (
  chat_id TEXT PRIMARY KEY NOT NULL,
  user_id TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS expert_panel (
  chat_id TEXT PRIMARY KEY NOT NULL,
  message_id INTEGER
);

CREATE TABLE IF NOT EXISTS telegram_callbacks (
  callback_id TEXT PRIMARY KEY NOT NULL,
  action TEXT NOT NULL,
  received_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS news_open_review ON news(review_date) WHERE rating IS NULL;

CREATE VIEW IF NOT EXISTS qualification_queue AS
SELECT n.* FROM news n LEFT JOIN delivery_log l USING(news_id)
WHERE n.archive_check IS NULL AND n.rating IS NULL
AND (NULLIF(TRIM(n.relevance_check),'') IS NULL OR n.relevance_check='Требуется проверка')
AND l.review_message_id IS NULL AND l.final_message_id IS NULL
AND TRIM(n.news_id)<>'' AND TRIM(n.search_date)<>'' AND TRIM(n.source_url)<>''
AND TRIM(n.title)<>'' AND TRIM(n.summary)<>'';
