-- transNote schema v1
-- 设计原则：job 表达"意图"，artifact 表达"事实"；恢复时以事实为准。

PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;
PRAGMA synchronous = NORMAL;

CREATE TABLE IF NOT EXISTS meta (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS courses (
  id          TEXT PRIMARY KEY,
  source_url  TEXT NOT NULL,
  bvid        TEXT,
  title       TEXT NOT NULL,
  up_name     TEXT,
  cover_url   TEXT,
  structure   TEXT NOT NULL,
  created_at  TEXT NOT NULL,
  updated_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS episodes (
  id              TEXT PRIMARY KEY,
  course_id       TEXT NOT NULL REFERENCES courses(id) ON DELETE CASCADE,
  idx             INTEGER NOT NULL,
  bvid            TEXT NOT NULL,
  cid             INTEGER NOT NULL,
  title           TEXT NOT NULL,
  duration_ms     INTEGER,
  page_url        TEXT NOT NULL,
  status          TEXT NOT NULL DEFAULT 'pending',
  subtitle_source TEXT,
  coverage        REAL,
  created_at      TEXT NOT NULL,
  UNIQUE (course_id, idx)
);

CREATE INDEX IF NOT EXISTS idx_episodes_course ON episodes(course_id, idx);

CREATE TABLE IF NOT EXISTS jobs (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  episode_id   TEXT NOT NULL REFERENCES episodes(id) ON DELETE CASCADE,
  stage        TEXT NOT NULL,
  status       TEXT NOT NULL DEFAULT 'pending',
  attempts     INTEGER NOT NULL DEFAULT 0,
  lease_until  TEXT,
  worker_id    TEXT,
  error_code   TEXT,
  error_msg    TEXT,
  updated_at   TEXT NOT NULL,
  UNIQUE (episode_id, stage)
);

CREATE INDEX IF NOT EXISTS idx_jobs_claim ON jobs(status, stage, lease_until);

CREATE TABLE IF NOT EXISTS artifacts (
  key         TEXT PRIMARY KEY,
  episode_id  TEXT NOT NULL REFERENCES episodes(id) ON DELETE CASCADE,
  stage       TEXT NOT NULL,
  path        TEXT NOT NULL,
  bytes       INTEGER,
  sha256      TEXT,
  config_fp   TEXT NOT NULL,
  created_at  TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_artifacts_ep ON artifacts(episode_id, stage);

-- 实测性能数据。用途单一：让 estimate 用"这台机器上次的真实速度"，
-- 而不是拍脑袋的经验值。
CREATE TABLE IF NOT EXISTS metrics (
  key        TEXT PRIMARY KEY,
  value      REAL NOT NULL,
  updated_at TEXT NOT NULL
);

INSERT OR IGNORE INTO meta(key, value) VALUES ('schema_version', '1');
