//! The arbiter's tokenizer: byte-level BPE, token for token the same as the
//! model's own (`prototype/docs/arbiter-native.md`, "分詞"; reference
//! `Tokenizer` and `pretokenize` in `prototype/bopogram/arbiter.py`).

use std::collections::HashMap;
use std::io;
use std::path::Path;

use serde_json::Value;
use unicode_normalization::UnicodeNormalization;

use crate::unicode_tables::{LETTERS, NUMBERS};

fn in_ranges(ranges: &[(u32, u32)], c: char) -> bool {
    let c = c as u32;
    ranges.binary_search_by(|&(a, b)| if b < c { std::cmp::Ordering::Less } else if a > c { std::cmp::Ordering::Greater } else { std::cmp::Ordering::Equal }).is_ok()
}

fn letter(c: char) -> bool {
    in_ranges(LETTERS, c)
}

fn number(c: char) -> bool {
    in_ranges(NUMBERS, c)
}

/// Unicode White_Space (Python's `str.isspace` without U+001C..U+001F).
fn space(c: char) -> bool {
    matches!(c as u32, 0x9..=0xD | 0x20 | 0x85 | 0xA0 | 0x1680 | 0x2000..=0x200A | 0x2028 | 0x2029 | 0x202F | 0x205F | 0x3000)
}

fn other(c: char) -> bool {
    !(space(c) || letter(c) || number(c))
}

fn newline(c: char) -> bool {
    c == '\r' || c == '\n'
}

const CONTRACTIONS: [&str; 7] = ["'s", "'t", "'re", "'ve", "'m", "'ll", "'d"];

/// Split as the model's regular expression
/// `(?i:'s|'t|'re|'ve|'m|'ll|'d)|[^\r\n\p{L}\p{N}]?\p{L}+|\p{N}| ?[^\s\p{L}\p{N}]+[\r\n]*|\s*[\r\n]+|\s+(?!\S)|\s+`
/// does (the first alternative that matches at each position), written out.
pub fn pretokenize(text: &str) -> Vec<String> {
    let t: Vec<char> = text.chars().collect();
    let n = t.len();
    let mut out = Vec::new();
    let mut i = 0;
    while i < n {
        let c = t[i];
        let mut j = 0;
        // Python lowers the next three characters and compares their start.
        let low: String = t[i..n.min(i + 3)].iter().flat_map(|c| c.to_lowercase()).collect();
        if let Some(con) = CONTRACTIONS.iter().find(|con| low.starts_with(*con)) {
            j = i + con.chars().count();
        }
        if j == 0 && (letter(c) || (!newline(c) && !number(c) && i + 1 < n && letter(t[i + 1]))) {
            j = i + 1;
            while j < n && letter(t[j]) {
                j += 1;
            }
        }
        if j == 0 && number(c) {
            j = i + 1;
        }
        if j == 0 {
            let k = if c == ' ' && i + 1 < n && other(t[i + 1]) { i + 1 } else { i };
            if other(t[k]) {
                j = k + 1;
                while j < n && other(t[j]) {
                    j += 1;
                }
                while j < n && newline(t[j]) {
                    j += 1;
                }
            }
        }
        if j == 0 && space(c) {
            let mut e = i;
            while e < n && space(t[e]) {
                e += 1;
            }
            j = match (i..e).rev().find(|&r| newline(t[r])) {
                Some(last) => last + 1,
                None if e == n || e - i == 1 => e,
                None => e - 1,
            };
        }
        if j == 0 {
            j = i + 1;
        }
        out.push(t[i..j].iter().collect());
        i = j;
    }
    out
}

/// Byte-level BPE's printable stand-in for each byte (GPT-2's table).
fn byte_chars() -> [char; 256] {
    let keep = |b: u32| (0x21..=0x7E).contains(&b) || (0xA1..=0xAC).contains(&b) || (0xAE..=0xFF).contains(&b);
    let mut table = ['\0'; 256];
    let mut extra = 0;
    for b in 0..256u32 {
        table[b as usize] = if keep(b) {
            char::from_u32(b).unwrap()
        } else {
            extra += 1;
            char::from_u32(255 + extra).unwrap()
        };
    }
    table
}

pub struct Tokenizer {
    vocab: HashMap<String, u32>,
    /// "a b" -> priority (smaller merges first). Symbols never hold a space:
    /// the space byte is written as another character.
    rank: HashMap<String, u32>,
    bytes: [char; 256],
    cache: HashMap<String, Vec<u32>>,
}

fn invalid(message: String) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, message)
}

impl Tokenizer {
    /// `arbiter-tokenizer.json`: {"vocab": {token: id}, "merges": ["a b", ...]}.
    pub fn load(path: &Path) -> io::Result<Tokenizer> {
        let text = std::fs::read_to_string(path).map_err(|e| io::Error::new(e.kind(), format!("{}: {e}", path.display())))?;
        let v: Value = serde_json::from_str(&text).map_err(|e| invalid(format!("{}: {e}", path.display())))?;
        let bad = |what: &str| invalid(format!("{}: {what}", path.display()));
        let vocab = v
            .get("vocab")
            .and_then(Value::as_object)
            .ok_or_else(|| bad("no \"vocab\""))?
            .iter()
            .map(|(k, id)| Some((k.clone(), id.as_u64()? as u32)))
            .collect::<Option<HashMap<_, _>>>()
            .ok_or_else(|| bad("a token id is not a number"))?;
        let rank = v
            .get("merges")
            .and_then(Value::as_array)
            .ok_or_else(|| bad("no \"merges\""))?
            .iter()
            .enumerate()
            .map(|(r, m)| Some((m.as_str()?.to_owned(), r as u32)))
            .collect::<Option<HashMap<_, _>>>()
            .ok_or_else(|| bad("a merge is not text"))?;
        Ok(Tokenizer { vocab, rank, bytes: byte_chars(), cache: HashMap::new() })
    }

    fn bpe(&mut self, piece: &str) -> Vec<u32> {
        if let Some(hit) = self.cache.get(piece) {
            return hit.clone();
        }
        let mut word: Vec<String> = piece.bytes().map(|b| self.bytes[b as usize].to_string()).collect();
        let mut key = String::new();
        while word.len() > 1 {
            let mut best: Option<(u32, usize)> = None;
            for k in 0..word.len() - 1 {
                key.clear();
                key.push_str(&word[k]);
                key.push(' ');
                key.push_str(&word[k + 1]);
                if let Some(&r) = self.rank.get(&key) {
                    if best.is_none_or(|(b, _)| r < b) {
                        best = Some((r, k));
                    }
                }
            }
            let Some((_, at)) = best else { break };
            let (a, b) = (word[at].clone(), word[at + 1].clone());
            let mut merged = Vec::with_capacity(word.len());
            let mut k = 0;
            while k < word.len() {
                if k + 1 < word.len() && word[k] == a && word[k + 1] == b {
                    merged.push(format!("{a}{b}"));
                    k += 2;
                } else {
                    merged.push(std::mem::take(&mut word[k]));
                    k += 1;
                }
            }
            word = merged;
        }
        // Every single byte is in the vocabulary, so nothing is ever missing.
        let ids: Vec<u32> = word.iter().filter_map(|w| self.vocab.get(w).copied()).collect();
        if self.cache.len() > 100_000 {
            self.cache.clear();
        }
        self.cache.insert(piece.to_owned(), ids.clone());
        ids
    }

    pub fn encode(&mut self, text: &str) -> Vec<u32> {
        let text: String = text.nfc().collect();
        let mut out = Vec::new();
        for piece in pretokenize(&text) {
            out.extend(self.bpe(&piece));
        }
        out
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn pieces() {
        assert_eq!(pretokenize("我在家等你，你呢？"), ["我在家等你", "，你呢", "？"]);
        assert_eq!(pretokenize("Hello world  ok\n\n  x"), ["Hello", " world", " ", " ok", "\n\n", " ", " x"]);
        // As the reference splits them (arbiter_vectors.jsonl).
        assert_eq!(pretokenize("It'S\tA  test\r\n\r\n"), ["It", "'S", "\tA", " ", " test", "\r\n\r\n"]);
        assert_eq!(pretokenize("I'm 3.14 好的!!  "), ["I", "'m", " ", "3", ".", "1", "4", " 好的", "!!", "  "]);
        assert_eq!(pretokenize("a  b   c"), ["a", " ", " b", "  ", " c"]);
    }

    #[test]
    fn byte_table() {
        let t = byte_chars();
        assert_eq!(t[b'!' as usize], '!');
        assert_eq!(t[b' ' as usize], 'Ġ');
        assert_eq!(t[b'\n' as usize], 'Ċ');
        assert_eq!(t[0], 'Ā');
    }
}
