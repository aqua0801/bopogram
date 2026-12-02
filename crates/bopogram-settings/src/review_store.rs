//! The typing-log review database (`prototype/tools/review_log.py`; the
//! files are shared, so either tool can continue what the other started).
//!
//! Files in the engine's `userdata` folder:
//! - `typing_log.jsonl`: written by the engine, one record per commit.
//! - `typing_review.sqlite`: the records imported from it, each with a
//!   decision (pending, approved with or without its left context, rejected).
//! - `typing_export.jsonl`: the default export file.
//!
//! Nothing leaves the folder by itself. The export holds only approved
//! records, without timestamps, and without the left context unless the
//! record was approved together with it.

use std::fmt::Write as _;
use std::fs::File;
use std::io::{BufRead, BufReader, Seek, SeekFrom, Write as _};
use std::path::{Path, PathBuf};

use rusqlite::{params, Connection, OptionalExtension};
use serde_json::Value;
use sha2::{Digest, Sha256};

pub const LOG_NAME: &str = "typing_log.jsonl";
pub const DB_NAME: &str = "typing_review.sqlite";
pub const EXPORT_NAME: &str = "typing_export.jsonl";

pub const PENDING: &str = "pending";
pub const APPROVED: &str = "approved";
pub const APPROVED_NO_CONTEXT: &str = "approved_noctx";
pub const REJECTED: &str = "rejected";

/// The views of the review window: label, SQL condition.
pub const FILTERS: [(&str, &str); 5] = [
    ("待審：選字有修改的", "status = 'pending' AND first <> text"),
    ("待審：全部", "status = 'pending'"),
    ("已核准", "status IN ('approved', 'approved_noctx')"),
    ("已拒絕", "status = 'rejected'"),
    ("全部", "1 = 1"),
];

/// Views that only list pending records: a decided record leaves them.
pub fn pending_view(filter: usize) -> bool {
    FILTERS.get(filter).is_some_and(|(_, condition)| condition.starts_with("status = 'pending'"))
}

pub struct Record {
    pub t: String,
    pub items: Vec<String>,
    pub first: String,
    pub text: String,
    pub context: String,
    pub auto: bool,
    pub count: i64,
    pub status: String,
}

#[derive(Default, Debug, PartialEq)]
pub struct Stats {
    pub pending: i64,
    pub approved: i64,
    pub approved_no_context: i64,
    pub rejected: i64,
}

/// JSON written the way Python's `json.dumps(..., ensure_ascii=False)` writes
/// it (", " and ": " between items), so that the record hashes and the export
/// match the prototype's byte for byte.
struct PythonFormatter;

impl serde_json::ser::Formatter for PythonFormatter {
    fn begin_array_value<W: ?Sized + std::io::Write>(&mut self, writer: &mut W, first: bool) -> std::io::Result<()> {
        if first {
            Ok(())
        } else {
            writer.write_all(b", ")
        }
    }

    fn begin_object_key<W: ?Sized + std::io::Write>(&mut self, writer: &mut W, first: bool) -> std::io::Result<()> {
        if first {
            Ok(())
        } else {
            writer.write_all(b", ")
        }
    }

    fn begin_object_value<W: ?Sized + std::io::Write>(&mut self, writer: &mut W) -> std::io::Result<()> {
        writer.write_all(b": ")
    }
}

pub fn py_json(value: &Value) -> String {
    let mut out = Vec::new();
    let mut ser = serde_json::Serializer::with_formatter(&mut out, PythonFormatter);
    serde::Serialize::serialize(value, &mut ser).expect("JSON values always serialize");
    String::from_utf8(out).expect("JSON is UTF-8")
}

/// The committed text with the characters that differ from the engine's
/// choice in 【】 (unmarked when the lengths differ).
pub fn mark_changes(first: &str, text: &str) -> String {
    if first.chars().count() != text.chars().count() {
        return text.to_owned();
    }
    let mut out = String::new();
    let mut inside = false;
    for (a, b) in first.chars().zip(text.chars()) {
        if (a != b) != inside {
            out.push(if a != b { '【' } else { '】' });
            inside = a != b;
        }
        out.push(b);
    }
    if inside {
        out.push('】');
    }
    out
}

pub struct Store {
    pub userdata: PathBuf,
    log_path: PathBuf,
    db: Connection,
}

impl Store {
    pub fn open(userdata: &Path) -> rusqlite::Result<Store> {
        let db = Connection::open(userdata.join(DB_NAME))?;
        db.execute_batch(
            "CREATE TABLE IF NOT EXISTS records (
                id INTEGER PRIMARY KEY, hash TEXT UNIQUE, t TEXT, items TEXT, first TEXT, text TEXT,
                picked TEXT, context TEXT, style TEXT, auto INTEGER, count INTEGER DEFAULT 1,
                status TEXT DEFAULT 'pending');
             CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);",
        )?;
        Ok(Store { userdata: userdata.to_path_buf(), log_path: userdata.join(LOG_NAME), db })
    }

    fn offset(&self) -> rusqlite::Result<u64> {
        let value: Option<String> =
            self.db.query_row("SELECT value FROM meta WHERE key = 'offset'", [], |row| row.get(0)).optional()?;
        Ok(value.and_then(|v| v.parse().ok()).unwrap_or(0))
    }

    fn set_offset(&self, offset: u64) -> rusqlite::Result<()> {
        self.db.execute("INSERT OR REPLACE INTO meta VALUES ('offset', ?1)", [offset.to_string()])?;
        Ok(())
    }

    /// Read the lines the engine appended since the last import; returns how
    /// many were read. Identical records (same input, result and context) are
    /// stored once, with a count.
    pub fn import_new(&mut self) -> Result<usize, String> {
        let Ok(file) = File::open(&self.log_path) else { return Ok(0) };
        let size = file.metadata().map_err(|e| e.to_string())?.len();
        let mut offset = self.offset().map_err(|e| e.to_string())?;
        if size < offset {
            offset = 0; // the log was emptied or replaced
        }
        let mut reader = BufReader::new(file);
        reader.seek(SeekFrom::Start(offset)).map_err(|e| e.to_string())?;
        let tx = self.db.transaction().map_err(|e| e.to_string())?;
        let mut read = 0;
        let mut raw = Vec::new();
        loop {
            raw.clear();
            let n = reader.read_until(b'\n', &mut raw).map_err(|e| e.to_string())?;
            if n == 0 || raw.last() != Some(&b'\n') {
                break; // the end, or a line still being written
            }
            offset += n as u64;
            let Some(rec) = std::str::from_utf8(&raw).ok().and_then(|s| serde_json::from_str::<Value>(s).ok()) else {
                continue;
            };
            let (Some(items), Some(text)) = (rec.get("items"), rec.get("text").and_then(Value::as_str)) else {
                continue;
            };
            let field = |name: &str| rec.get(name).and_then(Value::as_str);
            let first = field("first").unwrap_or(text);
            let context = field("context").unwrap_or("");
            let picked = py_json(rec.get("picked").unwrap_or(&Value::Array(Vec::new())));
            let key = py_json(&Value::Array(vec![
                items.clone(),
                first.into(),
                text.into(),
                picked.clone().into(),
                context.into(),
            ]));
            let digest = Sha256::digest(key.as_bytes()).iter().fold(String::new(), |mut hex, b| {
                let _ = write!(hex, "{b:02x}");
                hex
            });
            let updated = tx
                .execute("UPDATE records SET count = count + 1 WHERE hash = ?1", [&digest])
                .map_err(|e| e.to_string())?;
            if updated == 0 {
                let auto = rec.get("auto").is_some_and(truthy);
                tx.execute(
                    "INSERT INTO records (hash, t, items, first, text, picked, context, style, auto) \
                     VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9)",
                    params![
                        digest,
                        field("t").unwrap_or(""),
                        py_json(items),
                        first,
                        text,
                        picked,
                        context,
                        field("style").unwrap_or(""),
                        auto as i64
                    ],
                )
                .map_err(|e| e.to_string())?;
            }
            read += 1;
        }
        tx.execute("INSERT OR REPLACE INTO meta VALUES ('offset', ?1)", [offset.to_string()])
            .map_err(|e| e.to_string())?;
        tx.commit().map_err(|e| e.to_string())?;
        Ok(read)
    }

    /// Empty the engine's log file after importing it (the database keeps the records).
    pub fn clear_raw_log(&mut self) -> Result<(), String> {
        self.import_new()?;
        if self.log_path.exists() {
            std::fs::write(&self.log_path, b"").map_err(|e| e.to_string())?;
        }
        self.set_offset(0).map_err(|e| e.to_string())
    }

    pub fn ids(&self, filter: usize) -> rusqlite::Result<Vec<i64>> {
        let condition = FILTERS.get(filter).map_or("1 = 1", |f| f.1);
        let mut statement = self.db.prepare(&format!("SELECT id FROM records WHERE {condition} ORDER BY id"))?;
        let ids = statement.query_map([], |row| row.get(0))?.collect();
        ids
    }

    pub fn get(&self, id: i64) -> rusqlite::Result<Record> {
        self.db.query_row(
            "SELECT t, items, first, text, context, auto, count, status FROM records WHERE id = ?1",
            [id],
            |row| {
                let items: String = row.get::<_, Option<String>>(1)?.unwrap_or_default();
                let items = serde_json::from_str::<Vec<Value>>(&items)
                    .unwrap_or_default()
                    .into_iter()
                    .map(|v| v.as_str().map_or_else(|| v.to_string(), str::to_owned))
                    .collect();
                let text = |i: usize| -> rusqlite::Result<String> { Ok(row.get::<_, Option<String>>(i)?.unwrap_or_default()) };
                Ok(Record {
                    t: text(0)?,
                    items,
                    first: text(2)?,
                    text: text(3)?,
                    context: text(4)?,
                    auto: row.get::<_, Option<i64>>(5)?.unwrap_or(0) != 0,
                    count: row.get::<_, Option<i64>>(6)?.unwrap_or(1),
                    status: text(7)?,
                })
            },
        )
    }

    pub fn decide(&self, id: i64, status: &str) -> rusqlite::Result<()> {
        self.db.execute("UPDATE records SET status = ?1 WHERE id = ?2", params![status, id])?;
        Ok(())
    }

    /// Reject every record (whatever its status) whose text, choice or
    /// context contains `needle`. Returns how many.
    pub fn reject_containing(&self, needle: &str) -> rusqlite::Result<usize> {
        if needle.is_empty() {
            return Ok(0);
        }
        let like = format!("%{}%", needle.replace('\\', "\\\\").replace('%', "\\%").replace('_', "\\_"));
        self.db.execute(
            "UPDATE records SET status = 'rejected' WHERE status <> 'rejected' AND \
             (text LIKE ?1 ESCAPE '\\' OR context LIKE ?1 ESCAPE '\\' OR first LIKE ?1 ESCAPE '\\')",
            [like],
        )
    }

    /// Remove rejected records from the database for good.
    pub fn delete_rejected(&self) -> rusqlite::Result<usize> {
        let n = self.db.execute("DELETE FROM records WHERE status = 'rejected'", [])?;
        self.db.execute_batch("VACUUM")?;
        Ok(n)
    }

    pub fn stats(&self) -> rusqlite::Result<Stats> {
        let mut stats = Stats::default();
        let mut statement = self.db.prepare("SELECT status, COUNT(*) FROM records GROUP BY status")?;
        let rows = statement.query_map([], |row| Ok((row.get::<_, String>(0)?, row.get::<_, i64>(1)?)))?;
        for row in rows {
            let (status, n) = row?;
            match status.as_str() {
                PENDING => stats.pending = n,
                APPROVED => stats.approved = n,
                APPROVED_NO_CONTEXT => stats.approved_no_context = n,
                REJECTED => stats.rejected = n,
                _ => {}
            }
        }
        Ok(stats)
    }

    /// Write the approved records to `path`: no timestamps, the context only
    /// where it was approved. Returns how many.
    pub fn export(&self, path: &Path) -> Result<usize, String> {
        let mut statement = self
            .db
            .prepare(
                "SELECT items, first, text, picked, context, style, count, status FROM records \
                 WHERE status IN ('approved', 'approved_noctx') ORDER BY id",
            )
            .map_err(|e| e.to_string())?;
        let mut out = String::new();
        let mut n = 0;
        let mut rows = statement.query([]).map_err(|e| e.to_string())?;
        while let Some(row) = rows.next().map_err(|e| e.to_string())? {
            let text = |i: usize| row.get::<_, Option<String>>(i).ok().flatten().unwrap_or_default();
            let parsed = |s: String| serde_json::from_str::<Value>(&s).unwrap_or(Value::Array(Vec::new()));
            let context = if text(7) == APPROVED { text(4) } else { String::new() };
            let count = row.get::<_, Option<i64>>(6).ok().flatten().unwrap_or(1);
            // Key order as the prototype writes it.
            let fields: [(&str, Value); 7] = [
                ("items", parsed(text(0))),
                ("first", text(1).into()),
                ("text", text(2).into()),
                ("picked", parsed(text(3))),
                ("context", context.into()),
                ("style", text(5).into()),
                ("count", count.into()),
            ];
            out.push('{');
            for (i, (key, value)) in fields.iter().enumerate() {
                if i > 0 {
                    out.push_str(", ");
                }
                let _ = write!(out, "{}: {}", py_json(&Value::from(*key)), py_json(value));
            }
            out.push_str("}\n");
            n += 1;
        }
        let mut tmp = path.as_os_str().to_owned();
        tmp.push(".tmp");
        let tmp = PathBuf::from(tmp);
        let mut file = File::create(&tmp).map_err(|e| e.to_string())?;
        file.write_all(out.as_bytes()).map_err(|e| e.to_string())?;
        drop(file);
        std::fs::rename(&tmp, path).map_err(|e| e.to_string())?;
        Ok(n)
    }
}

/// Python's `bool()` of a JSON value.
fn truthy(value: &Value) -> bool {
    match value {
        Value::Null => false,
        Value::Bool(b) => *b,
        Value::Number(n) => n.as_f64() != Some(0.0),
        Value::String(s) => !s.is_empty(),
        Value::Array(a) => !a.is_empty(),
        Value::Object(o) => !o.is_empty(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn folder(name: &str) -> PathBuf {
        let dir = std::env::temp_dir().join(format!("bopogram-review-test-{}-{name}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        dir
    }

    const LINE: &str = r#"{"t": "2026-12-01T10:00:00", "items": ["ㄨㄛˇ", "ㄗㄞˋ", "ㄐㄧㄚ"], "first": "我再家", "text": "我在家", "picked": [[1, 1, "在"]], "context": "今天", "style": "casual", "auto": false}"#;

    #[test]
    fn python_json_layout() {
        let value: Value = serde_json::from_str(r#"[["ㄅ", "=a\n"], {"k": [1, 2]}, "\u0001\"\\"]"#).unwrap();
        assert_eq!(py_json(&value), r#"[["ㄅ", "=a\n"], {"k": [1, 2]}, "\u0001\"\\"]"#);
    }

    #[test]
    fn marks_the_changed_characters() {
        assert_eq!(mark_changes("我再家", "我在家"), "我【在】家");
        assert_eq!(mark_changes("我在", "我在"), "我在");
        assert_eq!(mark_changes("ab", "xy"), "【xy】");
        assert_eq!(mark_changes("a", "ab"), "ab");
    }

    #[test]
    fn import_review_export() {
        let dir = folder("flow");
        let other = LINE.replace("今天", "昨天");
        let partial = r#"{"items": ["ㄅ"], "text": "#;
        std::fs::write(dir.join(LOG_NAME), format!("{LINE}\n{LINE}\nnot json\n{other}\n{partial}")).unwrap();
        let mut store = Store::open(&dir).unwrap();
        assert_eq!(store.import_new().unwrap(), 3); // the line that is not JSON is skipped
        assert_eq!(store.import_new().unwrap(), 0);
        let ids = store.ids(0).unwrap();
        assert_eq!(ids.len(), 2);
        let rec = store.get(ids[0]).unwrap();
        assert_eq!((rec.count, rec.first.as_str(), rec.context.as_str()), (2, "我再家", "今天"));
        assert_eq!(rec.items, ["ㄨㄛˇ", "ㄗㄞˋ", "ㄐㄧㄚ"]);

        store.decide(ids[0], APPROVED).unwrap();
        store.decide(ids[1], APPROVED_NO_CONTEXT).unwrap();
        let out = dir.join("out.jsonl");
        assert_eq!(store.export(&out).unwrap(), 2);
        let text = std::fs::read_to_string(&out).unwrap();
        let mut lines = text.lines();
        assert_eq!(
            lines.next().unwrap(),
            r#"{"items": ["ㄨㄛˇ", "ㄗㄞˋ", "ㄐㄧㄚ"], "first": "我再家", "text": "我在家", "picked": [[1, 1, "在"]], "context": "今天", "style": "casual", "count": 2}"#
        );
        assert!(lines.next().unwrap().contains(r#""context": "", "#));

        // The partial line is read once it is finished.
        let mut log = std::fs::OpenOptions::new().append(true).open(dir.join(LOG_NAME)).unwrap();
        log.write_all("\"我\", \"first\": \"我\"}\n".as_bytes()).unwrap();
        assert_eq!(store.import_new().unwrap(), 1);
        assert_eq!(store.reject_containing("昨").unwrap(), 1);
        assert_eq!(store.reject_containing("%").unwrap(), 0);
        let stats = store.stats().unwrap();
        assert_eq!(stats, Stats { pending: 1, approved: 1, approved_no_context: 0, rejected: 1 });

        store.clear_raw_log().unwrap();
        assert_eq!(std::fs::read_to_string(dir.join(LOG_NAME)).unwrap(), "");
        assert_eq!(store.delete_rejected().unwrap(), 1);
        assert_eq!(store.ids(4).unwrap().len(), 2);
        std::fs::remove_dir_all(&dir).ok();
    }

    /// The hash the prototype computes for `LINE`, so that the two tools
    /// count the same records as one.
    #[test]
    fn hash_matches_the_prototype() {
        let dir = folder("hash");
        std::fs::write(dir.join(LOG_NAME), format!("{LINE}\n")).unwrap();
        let mut store = Store::open(&dir).unwrap();
        store.import_new().unwrap();
        let hash: String = store.db.query_row("SELECT hash FROM records", [], |row| row.get(0)).unwrap();
        assert_eq!(hash, "7b8314e79ca2d2e96fa8bb8d4afe8b543032d82243ecfd5478497d484803dba9");
        drop(store);
        std::fs::remove_dir_all(&dir).ok();
    }
}
