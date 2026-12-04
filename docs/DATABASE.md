## 2. `DATABASE.md`

```markdown
# 数据库设计规范 (SQLite 3)

## 1. 运行约束
- 开启外键约束：`PRAGMA foreign_keys = ON;`
- 开启 WAL 模式提升读写并发：`PRAGMA journal_mode = WAL;`
- 所有时间字段统一存储 ISO-8601 字符串（本地时区 `+08:00`），例如 `2026-12-04T10:30:00+08:00`。

## 2. 完整建表 DDL (`app/db/schema.sql`)

```sql
-- 1. 家庭成员表
CREATE TABLE IF NOT EXISTS members (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    phone_number TEXT UNIQUE NOT NULL,        -- WhatsApp 手机号 (纯数字含区号, 如 60123456789)
    name TEXT NOT NULL,                       -- 姓名或称呼 (如: 妈妈, 爸爸, 我)
    aliases TEXT DEFAULT '[]',                -- JSON 数组，用于代记识别 (如: ["我妈", "老妈"])
    birth_year INTEGER,
    gender TEXT CHECK(gender IN ('M', 'F', 'O')),
    chronic_conditions TEXT DEFAULT '[]',     -- JSON 数组: 基础慢病 (如: ["高血压"])
    allergies TEXT DEFAULT '[]',              -- JSON 数组: 药物/食物过敏史
    created_at TEXT NOT NULL
);

-- 2. 短期会话上下文表 (仅保留用于连续聊天，定期清理或只取最近 N 条)
CREATE TABLE IF NOT EXISTS conversations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    member_id INTEGER NOT NULL,
    role TEXT NOT NULL CHECK(role IN ('user', 'assistant', 'tool')),
    content TEXT NOT NULL,
    media_type TEXT DEFAULT 'text',           -- text / audio / image / pdf
    created_at TEXT NOT NULL,
    FOREIGN KEY (member_id) REFERENCES members(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_conv_member_time ON conversations(member_id, created_at DESC);

-- 3. 日常不适症状流水表
CREATE TABLE IF NOT EXISTS symptom_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    member_id INTEGER NOT NULL,               -- 记录归属人
    reported_by INTEGER NOT NULL,             -- 实际发送消息的成员 ID (支持代记)
    occurred_at TEXT NOT NULL,                -- 症状发生时间
    symptoms TEXT NOT NULL,                   -- JSON 数组: 标准化症状标签 (如: ["头晕", "失眠"])
    severity TEXT DEFAULT 'mild' CHECK(severity IN ('mild', 'moderate', 'severe')),
    metrics TEXT DEFAULT '{}',                -- JSON 对象: 体征数据 (如: {"bp": "145/90", "temp_c": 37.8})
    raw_summary TEXT NOT NULL,                -- 保留原始口语语境摘要
    status TEXT DEFAULT 'ongoing' CHECK(status IN ('ongoing', 'resolved')),
    created_at TEXT NOT NULL,
    FOREIGN KEY (member_id) REFERENCES members(id) ON DELETE CASCADE,
    FOREIGN KEY (reported_by) REFERENCES members(id)
);
CREATE INDEX IF NOT EXISTS idx_symptom_member_time ON symptom_logs(member_id, occurred_at DESC);

-- 4. 体检报告主表
CREATE TABLE IF NOT EXISTS checkup_reports (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    member_id INTEGER NOT NULL,
    report_date TEXT NOT NULL,                -- 报告日期 (YYYY-MM-DD)
    hospital TEXT DEFAULT '',                 -- 体检机构/医院名称
    file_paths TEXT NOT NULL,                 -- JSON 数组: 本地原图/PDF相对路径
    ai_summary TEXT DEFAULT '',               -- 生成的大白话总结
    status TEXT DEFAULT 'completed' CHECK(status IN ('processing', 'completed', 'failed')),
    created_at TEXT NOT NULL,
    FOREIGN KEY (member_id) REFERENCES members(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_report_member_date ON checkup_reports(member_id, report_date DESC);

-- 5. 体检单项指标表 (跨年趋势对比核心表)
CREATE TABLE IF NOT EXISTS checkup_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    report_id INTEGER NOT NULL,
    member_id INTEGER NOT NULL,
    report_date TEXT NOT NULL,                -- 冗余存储报告日期，方便直接按时间线查询
    item_code TEXT DEFAULT '',                -- 标准化英文缩写 (如: LDL-C, HbA1c, ALT, GLU)
    item_name TEXT NOT NULL,                  -- 中文/原始项目名 (如: 低密度脂蛋白胆固醇)
    value_num REAL,                           -- 数值型结果 (用于画趋势/比大小，非数值项为 NULL)
    value_text TEXT NOT NULL,                 -- 原始字符串结果 (如: "3.8", "阴性", "+")
    unit TEXT DEFAULT '',                     -- 单位 (如: mmol/L, U/L)
    ref_range TEXT DEFAULT '',                -- 参考范围 (如: "0 - 3.4")
    flag TEXT DEFAULT 'normal' CHECK(flag IN ('normal', 'high', 'low', 'abnormal')),
    FOREIGN KEY (report_id) REFERENCES checkup_reports(id) ON DELETE CASCADE,
    FOREIGN KEY (member_id) REFERENCES members(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_items_trend ON checkup_items(member_id, item_code, report_date DESC);
CREATE INDEX IF NOT EXISTS idx_items_name_trend ON checkup_items(member_id, item_name, report_date DESC);

-- 6. 用药记录表
CREATE TABLE IF NOT EXISTS medications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    member_id INTEGER NOT NULL,
    drug_name TEXT NOT NULL,                  -- 药品名称
    dosage TEXT DEFAULT '',                   -- 剂量频次 (如: 每次1片，每日早晚)
    purpose TEXT DEFAULT '',                  -- 用途 (如: 降压)
    start_date TEXT,
    end_date TEXT,
    is_active INTEGER DEFAULT 1 CHECK(is_active IN (0, 1)),
    created_at TEXT NOT NULL,
    FOREIGN KEY (member_id) REFERENCES members(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_med_member_active ON medications(member_id, is_active);
