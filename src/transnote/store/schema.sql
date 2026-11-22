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

-- 任务历史：一次「开始处理 / 继续处理 / 重试 / 单集重跑」一行。
-- config_json 保存本次请求的选项（不含密钥），用于按原配置重跑。
CREATE TABLE IF NOT EXISTS runs (
  id             INTEGER PRIMARY KEY AUTOINCREMENT,
  course_id      TEXT NOT NULL DEFAULT '',
  source_url     TEXT NOT NULL DEFAULT '',
  title          TEXT NOT NULL DEFAULT '',
  kind           TEXT NOT NULL DEFAULT 'grab',
  status         TEXT NOT NULL DEFAULT 'running',
  quality        TEXT NOT NULL DEFAULT '',
  course_profile TEXT NOT NULL DEFAULT '',
  config_json    TEXT NOT NULL DEFAULT '{}',
  total          INTEGER NOT NULL DEFAULT 0,
  done           INTEGER NOT NULL DEFAULT 0,
  failed         INTEGER NOT NULL DEFAULT 0,
  error          TEXT,
  log_path       TEXT,
  created_at     TEXT NOT NULL,
  finished_at    TEXT
);

CREATE INDEX IF NOT EXISTS idx_runs_course ON runs(course_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_runs_created ON runs(created_at DESC);

-- 删除回收站：记录被删掉的行、移走的文件，以及删除前的整库备份。
-- 恢复时优先回插 records_json；备份用于人工兜底。
CREATE TABLE IF NOT EXISTS trash (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  kind         TEXT NOT NULL,
  course_id    TEXT NOT NULL DEFAULT '',
  episode_idx  INTEGER,
  title        TEXT NOT NULL DEFAULT '',
  trash_dir    TEXT NOT NULL,
  records_json TEXT NOT NULL DEFAULT '{}',
  files_json   TEXT NOT NULL DEFAULT '[]',
  backup_path  TEXT,
  created_at   TEXT NOT NULL,
  expires_at   TEXT,
  restored_at  TEXT
);

CREATE INDEX IF NOT EXISTS idx_trash_created ON trash(created_at DESC);

INSERT OR IGNORE INTO meta(key, value) VALUES ('schema_version', '1');
