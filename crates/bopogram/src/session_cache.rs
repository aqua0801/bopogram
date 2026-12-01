//! Session cache: words of the text committed recently, in memory only
//! (`prototype/bopogram/session_cache.py`; keep the two in step).
//!
//! A page is about one thing: once 程式 or 她 has been typed, the same word is
//! likely again a few sentences later, but the n-gram model only sees the
//! current clause and the character model the last 40 characters. The cache
//! remembers the words of the last `chars` committed characters and adds to
//! the score of each of them
//!
//! ```text
//! ln(1 + strength * P_cache(word) / P_unigram(word))
//! ```
//!
//! where P_cache is the word's share of the remembered words.
//!
//! Privacy: nothing is written to disk. The cache is emptied when the engine
//! process ends, after `idle_minutes` without a commit, and on request (the
//! `clear_recent` op). Text is only added while learning is on, so password
//! fields never reach it. Spec: `prototype/docs/session-cache.md`.

use std::cell::RefCell;
use std::collections::{HashMap, VecDeque};
use std::rc::Rc;
use std::time::Instant;

use serde_json::Value;

use crate::context::segment;
use crate::lexicon::Lexicon;
use crate::lm::MixtureLM;

/// Seconds on a monotonic clock (replaceable in tests).
pub type Clock = Box<dyn Fn() -> f64>;

fn monotonic() -> Clock {
    let start = Instant::now();
    Box::new(move || start.elapsed().as_secs_f64())
}

pub struct SessionCache {
    lexicon: Rc<RefCell<Lexicon>>,
    lm: Rc<MixtureLM>,
    strength: f64,
    chars: usize,
    /// Seconds without a commit after which everything is forgotten.
    idle: f64,
    clock: Clock,
    words: VecDeque<String>,
    count: HashMap<String, usize>,
    /// word -> strength / P_unigram(word)
    inv_p: HashMap<String, f64>,
    /// Characters remembered.
    size: usize,
    last: f64,
}

impl SessionCache {
    pub fn new(lexicon: Rc<RefCell<Lexicon>>, lm: Rc<MixtureLM>, strength: f64, chars: usize, idle_minutes: f64) -> SessionCache {
        SessionCache::with_clock(lexicon, lm, strength, chars, idle_minutes, monotonic())
    }

    pub fn with_clock(
        lexicon: Rc<RefCell<Lexicon>>,
        lm: Rc<MixtureLM>,
        strength: f64,
        chars: usize,
        idle_minutes: f64,
        clock: Clock,
    ) -> SessionCache {
        let last = clock();
        SessionCache {
            lexicon,
            lm,
            strength,
            chars,
            idle: idle_minutes * 60.0,
            clock,
            words: VecDeque::new(),
            count: HashMap::new(),
            inv_p: HashMap::new(),
            size: 0,
            last,
        }
    }

    /// From the config's `"session_cache"` object; `None` if absent, null or empty.
    pub fn from_config(cfg: &Value, lexicon: &Rc<RefCell<Lexicon>>, lm: &Rc<MixtureLM>) -> Option<SessionCache> {
        let c = cfg.get("session_cache")?.as_object().filter(|c| !c.is_empty())?;
        let strength = c.get("strength").and_then(Value::as_f64).unwrap_or(0.1);
        let chars = c.get("chars").and_then(Value::as_u64).map_or(2000, |v| v as usize);
        let idle_minutes = c.get("idle_minutes").and_then(Value::as_f64).unwrap_or(30.0);
        Some(SessionCache::new(Rc::clone(lexicon), Rc::clone(lm), strength, chars, idle_minutes))
    }

    /// Number of words remembered.
    pub fn len(&self) -> usize {
        self.words.len()
    }

    pub fn is_empty(&self) -> bool {
        self.words.is_empty()
    }

    pub fn clear(&mut self) {
        self.words.clear();
        self.count.clear();
        self.inv_p.clear();
        self.size = 0;
    }

    /// Forget everything when nothing was committed for `idle_minutes`.
    pub fn expire(&mut self) {
        if !self.words.is_empty() && (self.clock)() - self.last > self.idle {
            self.clear();
        }
    }

    /// Remember the dictionary words of committed `text`.
    pub fn add(&mut self, text: &str) {
        self.expire();
        self.last = (self.clock)();
        let lexicon = self.lexicon.borrow();
        for w in segment(text, &lexicon, &self.lm) {
            if !lexicon.contains(&w) {
                continue;
            }
            self.size += w.chars().count();
            if !self.inv_p.contains_key(&w) {
                let inv = self.strength / self.lm.unigram(&w).exp();
                self.inv_p.insert(w.clone(), inv);
            }
            *self.count.entry(w.clone()).or_insert(0) += 1;
            self.words.push_back(w);
        }
        while self.size > self.chars {
            let Some(old) = self.words.pop_front() else { break };
            self.size -= old.chars().count();
            let n = self.count.get_mut(&old).map_or(0, |n| {
                *n -= 1;
                *n
            });
            if n == 0 {
                self.count.remove(&old);
                self.inv_p.remove(&old);
            }
        }
    }

    /// `word` is among the remembered words.
    pub fn contains(&self, word: &str) -> bool {
        self.count.contains_key(word)
    }

    /// Added log score for `word` (the previous word does not matter).
    pub fn bonus(&self, word: &str) -> f64 {
        match self.count.get(word) {
            Some(&c) if c > 0 => (self.inv_p[word] * c as f64 / self.words.len() as f64).ln_1p(),
            _ => 0.0,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::cell::Cell;

    /// A cache over a tiny dictionary and model; `chars` = 20, idle 30 minutes.
    fn make(name: &str) -> (SessionCache, Rc<Cell<f64>>, Rc<MixtureLM>) {
        let arpa = [
            r"\data\",
            "ngram 1=7",
            "ngram 2=1",
            "",
            r"\1-grams:",
            "-7\t<unk>",
            "-99\t<s>\t-0.5",
            "-1\t</s>",
            "-2\t加\t-0.1",
            "-1\t家\t-0.1",
            "-1\t我\t-0.1",
            "-3\t加油\t-0.1",
            "",
            r"\2-grams:",
            "-0.5\t我 家",
            "",
            r"\end\",
            "",
        ]
        .join("\n");
        let dict = "加\tㄐㄧㄚ\n家\tㄐㄧㄚ\n我\tㄨㄛˇ\n加油\tㄐㄧㄚ ㄧㄡˊ\n油\tㄧㄡˊ\n";
        let dir = std::env::temp_dir().join(format!("bopogram-cache-test-{}-{name}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let (src, out, dict_file) = (dir.join("t.arpa"), dir.join("t.bglm"), dir.join("dict.tsv"));
        std::fs::write(&src, arpa).unwrap();
        std::fs::write(&dict_file, dict).unwrap();
        crate::lm::build::build(&src, &out, &mut |_| {}).unwrap();
        let lm = Rc::new(MixtureLM::load(&[out], &[1.0]).unwrap());
        let lexicon = Rc::new(RefCell::new(Lexicon::load(&dict_file).unwrap()));
        std::fs::remove_dir_all(&dir).ok();
        let t = Rc::new(Cell::new(0.0));
        let clock = {
            let t = Rc::clone(&t);
            Box::new(move || t.get()) as Clock
        };
        (SessionCache::with_clock(lexicon, Rc::clone(&lm), 0.1, 20, 30.0, clock), t, lm)
    }

    #[test]
    fn bonus_follows_the_formula() {
        let (mut cache, _, lm) = make("formula");
        assert_eq!(cache.bonus("加"), 0.0);
        cache.add("我加加油X"); // X is not a dictionary word: not kept
        let words: Vec<&str> = cache.words.iter().map(String::as_str).collect();
        assert_eq!(words, ["我", "加", "加油"]);
        for w in &words {
            let c = words.iter().filter(|x| *x == w).count() as f64;
            let want = (0.1 / lm.unigram(w).exp() * c / words.len() as f64).ln_1p();
            assert_eq!(cache.bonus(w), want);
        }
        assert_eq!(cache.bonus("家"), 0.0);
    }

    #[test]
    fn oldest_words_drop_out() {
        let (mut cache, _, _) = make("window");
        cache.add(&format!("家{}", "我".repeat(20)));
        assert_eq!(cache.bonus("家"), 0.0);
        assert_eq!(cache.len(), 20);
        assert!(cache.bonus("我") > 0.0);
    }

    #[test]
    fn idle_cache_is_emptied() {
        let (mut cache, t, _) = make("idle");
        cache.add("家");
        t.set(29.0 * 60.0);
        cache.expire();
        assert_eq!(cache.len(), 1);
        t.set(29.0 * 60.0 + 31.0 * 60.0);
        cache.expire();
        assert!(cache.is_empty());
        // add() checks too, before remembering the new text.
        cache.add("家");
        t.set(t.get() + 31.0 * 60.0);
        cache.add("我");
        assert_eq!(cache.len(), 1);
        assert_eq!(cache.bonus("家"), 0.0);
    }
}
