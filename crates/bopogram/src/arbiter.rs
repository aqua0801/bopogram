//! The arbiter: a small general language model (Qwen3 architecture) that
//! re-decides the re-ranker's choice when the engine is unsure
//! (`prototype/docs/arbiter-native.md`; reference `prototype/bopogram/arbiter.py`).
//!
//! The arithmetic follows the reference step by step, with the character
//! model's rules (`charlm.rs`): f32 between steps, f64 inside each step,
//! 8-bit integer products summed exactly. Unlike the character model, each
//! input vector of a linear layer is quantized in groups of 128 values, each
//! with its own scale.
//!
//! The score of a candidate is ln P(candidate tokens | start token + context
//! tokens). Context and candidate are tokenized separately, so the context's
//! keys and values serve every candidate and the next call too (prefix cache).

use std::cell::Cell;
use std::collections::HashMap;
use std::fs::File;
use std::io::{self, Read, Seek, SeekFrom};
use std::ops::Range;
use std::path::{Path, PathBuf};
use std::rc::Rc;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::mpsc::{channel, Receiver, RecvTimeoutError, Sender};
use std::sync::Arc;
use std::time::{Duration, Instant};

use serde_json::Value;

use crate::arbiter_tokenizer::Tokenizer;
use crate::charlm::pairwise_sum;
use crate::int8::{self, Weights};

const MAGIC: &[u8; 8] = b"BPARB\x00\x00\x01";
const ALIGN: u64 = 64;
/// Inputs per activation scale.
pub const GROUP: usize = 128;
/// Sequences whose state is kept, and at most this many bytes of positions.
/// Which are kept changes no score.
const PREFIX_CACHE: usize = 8;
const PREFIX_BYTES: usize = 256 << 20;
/// Outputs a thread computes at a time in a linear layer (its partial sums stay small).
const CHUNK: usize = 1024;

const CONTEXT_MAX: usize = 300;
const CONTEXT_STEP: usize = 150;

/// The part of the earlier text the arbiter reads: all of it up to 300
/// characters; beyond that the cut moves in steps of 150 characters counted
/// from the start of the text, so the kept state stays valid while text is
/// added (150-300 characters are kept).
pub fn context_window(text: &str) -> &str {
    let n = text.chars().count();
    if n <= CONTEXT_MAX {
        return text;
    }
    let skip = (n / CONTEXT_STEP - 1) * CONTEXT_STEP;
    let at = text.char_indices().nth(skip).map_or(text.len(), |(i, _)| i);
    &text[at..]
}

fn invalid(message: String) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, message)
}

/// 8-bit quantization of one group: its scale (f32), the values into `q`.
fn quantize(x: &[f32], q: &mut [i8]) -> f32 {
    let m = x.iter().fold(0.0f32, |a, v| a.max(v.abs()));
    let scale = (m as f64 / 127.0) as f32;
    let safe = if scale == 0.0 { 1.0 } else { scale as f64 };
    for (q, &v) in q.iter_mut().zip(x) {
        let v = v as f64 / safe;
        // 0.5 away from zero.
        let r = (v.abs() + 0.5).floor().copysign(v);
        *q = r.clamp(-127.0, 127.0) as i8;
    }
    scale
}

/// Quantize rows of `n_in` group by group: values into `qx`, scales into `sx`.
fn quantize_rows(x: &[f32], n_in: usize, qx: &mut Vec<i8>, sx: &mut Vec<f64>) {
    qx.resize(x.len(), 0);
    sx.clear();
    for (xs, q) in x.chunks_exact(GROUP).zip(qx.chunks_exact_mut(GROUP)) {
        sx.push(quantize(xs, q) as f64);
    }
    debug_assert_eq!(sx.len(), x.len() / n_in * (n_in / GROUP));
}

/// Run `f` on parts of `0..n` on up to `threads` threads (here and on new
/// ones); the parts are multiples of `unit`.
fn split(n: usize, unit: usize, threads: usize, f: impl Fn(Range<usize>) + Sync) {
    let units = n.div_ceil(unit);
    let threads = threads.clamp(1, units.max(1));
    if threads == 1 {
        f(0..n);
        return;
    }
    let per = units.div_ceil(threads) * unit;
    std::thread::scope(|s| {
        let f = &f;
        let mut start = per;
        while start < n {
            let end = (start + per).min(n);
            s.spawn(move || f(start..end));
            start = end;
        }
        f(0..per.min(n));
    });
}

/// A buffer threads write disjoint parts of.
#[derive(Clone, Copy)]
struct Shared<T>(*mut T);
// SAFETY: only disjoint parts are written, while the owner waits (`split`).
unsafe impl<T> Send for Shared<T> {}
unsafe impl<T> Sync for Shared<T> {}

/// `y = W x` with W as 8-bit rows and a scale per row; x quantized per group.
struct QLinear {
    w: Weights,
    scale: Vec<f32>,
    n_in: usize,
    n_out: usize,
}

impl QLinear {
    /// One output row per row of `x`, into `out`:
    /// `y[j] = f32((Σ_g acc[g, j] · sx[g]) · scale[j])`, the groups added in order.
    fn apply(&self, x: &[f32], out: &mut Vec<f32>, threads: usize) {
        let (n_in, n) = (self.n_in, self.n_out);
        let m = x.len() / n_in;
        let groups = n_in / GROUP;
        let (mut qx, mut sx) = (Vec::new(), Vec::new());
        quantize_rows(x, n_in, &mut qx, &mut sx);
        out.resize(m * n, 0.0);
        let out_p = Shared(out.as_mut_ptr());
        let (qx, sx) = (&qx, &sx);
        let kernel = int8::best();
        split(n, 32, threads, |cols| {
            let out_p = &out_p;
            let mut acc = vec![0i32; m * CHUNK];
            let mut y = vec![0.0f64; m * CHUNK];
            let mut c = cols.start;
            while c < cols.end {
                let chunk = c..(c + CHUNK).min(cols.end);
                let w = chunk.len();
                y[..m * w].fill(0.0);
                for g in 0..groups {
                    // SAFETY: acc holds m · CHUNK values; the kernel writes m · w of them.
                    unsafe {
                        int8::matmul_part_raw(kernel, qx, m, &self.w, chunk.clone(), g * GROUP..(g + 1) * GROUP, acc.as_mut_ptr(), w, chunk.start)
                    };
                    for i in 0..m {
                        let s = sx[i * groups + g];
                        for (y, &a) in y[i * w..(i + 1) * w].iter_mut().zip(&acc[i * w..(i + 1) * w]) {
                            *y += a as f64 * s;
                        }
                    }
                }
                for i in 0..m {
                    for (t, j) in chunk.clone().enumerate() {
                        // SAFETY: each thread writes its own columns of out (m · n).
                        unsafe { *out_p.0.add(i * n + j) = (y[i * w + t] * self.scale[j] as f64) as f32 };
                    }
                }
                c = chunk.end;
            }
        });
    }

    /// Output `j` of one row, computed as `apply` computes it.
    fn one(&self, x: &[f32], j: usize, row: &mut [i8]) -> f32 {
        let mut q = [0i8; GROUP];
        self.w.row_into(j, row);
        let mut y = 0.0f64;
        for (xs, ws) in x.chunks_exact(GROUP).zip(row.chunks_exact(GROUP)) {
            let s = quantize(xs, &mut q) as f64;
            y += int8::dot_plain(&q, ws) as f64 * s;
        }
        (y * self.scale[j] as f64) as f32
    }
}

/// RMSNorm of each row of `x` (rows of `w.len()`), in f64, into `out`.
fn rms_norm(x: &[f32], w: &[f32], eps: f64, out: &mut Vec<f32>) {
    let d = w.len();
    out.clear();
    let mut sq = vec![0.0f64; d];
    for xs in x.chunks_exact(d) {
        for (s, &v) in sq.iter_mut().zip(xs) {
            let v = v as f64;
            *s = v * v;
        }
        let div = (pairwise_sum(&sq) / d as f64 + eps).sqrt();
        out.extend(xs.iter().zip(w).map(|(&v, &w)| (v as f64 / div * w as f64) as f32));
    }
}

struct Layer {
    attn_norm: Vec<f32>,
    mlp_norm: Vec<f32>,
    q_norm: Vec<f32>,
    k_norm: Vec<f32>,
    q: QLinear,
    k: QLinear,
    v: QLinear,
    o: QLinear,
    gate: QLinear,
    up: QLinear,
    down: QLinear,
}

/// One position of a sequence: its keys (after RoPE) and values in every
/// layer, the final normalized vector, and the output's log-sum-exp once
/// computed. It depends only on the tokens up to it.
struct Pos {
    k: Box<[f32]>,
    v: Box<[f32]>,
    x: Box<[f32]>,
    lse: Cell<Option<f64>>,
}

struct State {
    seq: Vec<u32>,
    pos: Vec<Rc<Pos>>,
}

#[derive(Clone)]
enum Slot {
    Done(Rc<Pos>),
    New(usize),
}

#[derive(Clone, Copy)]
enum KeyRef {
    Done(*const f32, *const f32),
    New(usize),
}

struct KeyTable(Vec<Vec<KeyRef>>);
// SAFETY: read only, while the positions pointed to are kept alive by the plans.
unsafe impl Sync for KeyTable {}

#[derive(Clone, Copy)]
enum Kept {
    Cache(usize),
    Plan(usize),
}

pub struct Model {
    d: usize,
    n_heads: usize,
    n_kv: usize,
    dh: usize,
    eps: f64,
    pub vocab: usize,
    pub start: u32,
    /// Output layer; its rows are also the input embedding.
    out: QLinear,
    layers: Vec<Layer>,
    norm: Vec<f32>,
    inv_freq: Vec<f64>,
    cache: Vec<State>,
    /// Threads for the linear layers and the attention.
    pub threads: usize,
    /// Asked between layers: true gives the work up (the background worker,
    /// when a newer request is waiting).
    pub abort: Option<Box<dyn Fn() -> bool>>,
    trace_layers: Option<Vec<Vec<f32>>>,
}

impl Model {
    pub fn load(path: &Path) -> io::Result<Model> {
        let bad = |what: &str| invalid(format!("{}: {what}", path.display()));
        let mut file = File::open(path).map_err(|e| io::Error::new(e.kind(), format!("{}: {e}", path.display())))?;
        let mut head = [0u8; 12];
        file.read_exact(&mut head).map_err(|_| bad("not an arbiter model in the engine's format"))?;
        if &head[..8] != MAGIC {
            return Err(bad("not an arbiter model in the engine's format"));
        }
        let n = u32::from_le_bytes(head[8..12].try_into().unwrap()) as usize;
        let mut text = vec![0u8; n];
        file.read_exact(&mut text).map_err(|_| bad("unreadable header"))?;
        let head: Value = serde_json::from_slice(&text).map_err(|_| bad("unreadable header"))?;
        let data = (12 + n as u64).div_ceil(ALIGN) * ALIGN;
        let int = |name: &str| head.get(name).and_then(Value::as_u64).map(|v| v as usize).ok_or_else(|| bad(name));
        let (d, n_layers, n_heads, n_kv, dh, d_ff, vocab) = (
            int("d_model")?,
            int("n_layers")?,
            int("n_heads")?,
            int("n_kv_heads")?,
            int("head_dim")?,
            int("d_ff")?,
            int("vocab")?,
        );
        let eps = head.get("rms_eps").and_then(Value::as_f64).ok_or_else(|| bad("rms_eps"))?;
        let theta = head.get("rope_theta").and_then(Value::as_f64).ok_or_else(|| bad("rope_theta"))?;
        let start = int("start")? as u32;
        if n_kv == 0 || n_heads % n_kv != 0 || dh % 2 != 0 || d % GROUP != 0 || (n_heads * dh) % GROUP != 0 || d_ff % GROUP != 0 {
            return Err(bad("unsupported shape"));
        }
        let mut tensors: HashMap<String, (String, Vec<usize>, u64)> = HashMap::new();
        for e in head.get("tensors").and_then(Value::as_array).ok_or_else(|| bad("tensors"))? {
            let name = e.get("name").and_then(Value::as_str).ok_or_else(|| bad("tensor name"))?;
            let dtype = e.get("dtype").and_then(Value::as_str).ok_or_else(|| bad("tensor dtype"))?;
            let shape: Vec<usize> = e
                .get("shape")
                .and_then(Value::as_array)
                .map(|s| s.iter().filter_map(|v| v.as_u64().map(|v| v as usize)).collect())
                .ok_or_else(|| bad("tensor shape"))?;
            let offset = e.get("offset").and_then(Value::as_u64).ok_or_else(|| bad("tensor offset"))?;
            tensors.insert(name.to_owned(), (dtype.to_owned(), shape, offset));
        }
        let file = std::cell::RefCell::new(file);
        let read = |name: &str, dtype: &str, shape: &[usize]| -> io::Result<Vec<u8>> {
            let (dt, sh, offset) = tensors.get(name).ok_or_else(|| bad(&format!("no tensor {name}")))?;
            if dt != dtype || sh != shape {
                return Err(bad(&format!("tensor {name}: {dt} {sh:?}, expected {dtype} {shape:?}")));
            }
            let size = shape.iter().product::<usize>() * if dtype == "i8" { 1 } else { 4 };
            let mut buf = vec![0u8; size];
            let mut file = file.borrow_mut();
            file.seek(SeekFrom::Start(data + offset))?;
            file.read_exact(&mut buf).map_err(|_| bad(&format!("tensor {name} is cut short")))?;
            Ok(buf)
        };
        let f32s = |name: &str, shape: &[usize]| -> io::Result<Vec<f32>> {
            Ok(read(name, "f32", shape)?.chunks_exact(4).map(|c| f32::from_le_bytes(c.try_into().unwrap())).collect())
        };
        let mut layers = Vec::with_capacity(n_layers);
        let qd = n_heads * dh;
        let kvd = n_kv * dh;
        let linear = |name: &str, n_out: usize, n_in: usize| -> io::Result<QLinear> {
            let q: Vec<i8> = read(&format!("{name}.q"), "i8", &[n_out, n_in])?.into_iter().map(|b| b as i8).collect();
            let scale = read(&format!("{name}.scale"), "f32", &[n_out])?
                .chunks_exact(4)
                .map(|c| f32::from_le_bytes(c.try_into().unwrap()))
                .collect();
            Ok(QLinear { w: Weights::new(q, n_out, n_in).grouped(GROUP).packed_only(), scale, n_in, n_out })
        };
        for i in 0..n_layers {
            let (q, k, v, o) = (
                linear(&format!("{i}.q"), qd, d)?,
                linear(&format!("{i}.k"), kvd, d)?,
                linear(&format!("{i}.v"), kvd, d)?,
                linear(&format!("{i}.o"), d, qd)?,
            );
            let (gate, up, down) =
                (linear(&format!("{i}.gate"), d_ff, d)?, linear(&format!("{i}.up"), d_ff, d)?, linear(&format!("{i}.down"), d, d_ff)?);
            layers.push((q, k, v, o, gate, up, down));
        }
        let out = linear("emb", vocab, d)?;
        let mut built = Vec::with_capacity(n_layers);
        for (i, (q, k, v, o, gate, up, down)) in layers.into_iter().enumerate() {
            built.push(Layer {
                attn_norm: f32s(&format!("{i}.attn_norm.w"), &[d])?,
                mlp_norm: f32s(&format!("{i}.mlp_norm.w"), &[d])?,
                q_norm: f32s(&format!("{i}.q_norm.w"), &[dh])?,
                k_norm: f32s(&format!("{i}.k_norm.w"), &[dh])?,
                q,
                k,
                v,
                o,
                gate,
                up,
                down,
            });
        }
        let norm = f32s("norm.w", &[d])?;
        let half = dh / 2;
        let inv_freq = (0..half).map(|j| 1.0 / theta.powf(j as f64 * 2.0 / dh as f64)).collect();
        let threads = std::thread::available_parallelism().map_or(1, |n| n.get()).min(4);
        Ok(Model {
            d,
            n_heads,
            n_kv,
            dh,
            eps,
            vocab,
            start,
            out,
            layers: built,
            norm,
            inv_freq,
            cache: Vec::new(),
            threads,
            abort: None,
            trace_layers: None,
        })
    }

    pub fn clear_cache(&mut self) {
        self.cache.clear();
    }

    fn embed(&self, id: u32, x: &mut Vec<f32>, row: &mut [i8]) {
        let id = id as usize;
        self.out.w.row_into(id, row);
        let scale = self.out.scale[id] as f64;
        x.extend(row.iter().map(|&q| (q as f64 * scale) as f32));
    }

    /// RoPE on each head of each row (rows of `heads · dh`), at the rows' positions.
    fn rope(&self, x: &mut [f32], heads: usize, at: &[usize]) {
        let (dh, half) = (self.dh, self.dh / 2);
        for (row, &p) in x.chunks_exact_mut(heads * dh).zip(at) {
            let angles: Vec<(f64, f64)> = self.inv_freq.iter().map(|&f| (p as f64 * f).sin_cos()).map(|(s, c)| (c, s)).collect();
            for h in row.chunks_exact_mut(dh) {
                for (j, &(cos, sin)) in angles.iter().enumerate() {
                    let (a, b) = (h[j] as f64, h[j + half] as f64);
                    h[j] = (a * cos - b * sin) as f32;
                    h[j + half] = (b * cos + a * sin) as f32;
                }
            }
        }
    }

    /// RMSNorm of each head (rows of `dh`) in place.
    fn head_norm(&self, x: &mut Vec<f32>, w: &[f32]) {
        let mut out = Vec::with_capacity(x.len());
        rms_norm(x, w, self.eps, &mut out);
        *x = out;
    }

    /// The positions of every sequence of `seqs`, computing what no kept
    /// sequence has, all together layer by layer (as `charlm.rs`). `None`
    /// if `abort` said so (nothing is kept then).
    fn positions(&mut self, seqs: &[&[u32]]) -> Option<Vec<Vec<Rc<Pos>>>> {
        let (d, dh) = (self.d, self.dh);
        let (qd, kvd) = (self.n_heads * dh, self.n_kv * dh);
        let group = self.n_heads / self.n_kv;
        let threads = self.threads;
        // -- plan
        let mut kept: Vec<Kept> = (0..self.cache.len()).map(Kept::Cache).collect();
        let mut plans: Vec<(usize, Vec<Slot>)> = Vec::new();
        let mut result: Vec<Kept> = Vec::with_capacity(seqs.len());
        let mut rows: Vec<(usize, usize)> = Vec::new();
        for (q, seq) in seqs.iter().enumerate() {
            let seq_of = |k: Kept| -> &[u32] {
                match k {
                    Kept::Cache(i) => &self.cache[i].seq,
                    Kept::Plan(j) => seqs[plans[j].0],
                }
            };
            let (mut best, mut n) = (None, 0);
            for &k in &kept {
                let shared = seq_of(k).iter().zip(seq.iter()).take_while(|(a, b)| a == b).count();
                if shared > n {
                    best = Some(k);
                    n = shared;
                }
            }
            if let Some(k) = best {
                if n == seq.len() && seq_of(k).len() == n {
                    result.push(k);
                    continue;
                }
            }
            let mut slots: Vec<Slot> = match best {
                Some(Kept::Cache(i)) => self.cache[i].pos[..n].iter().map(|p| Slot::Done(Rc::clone(p))).collect(),
                Some(Kept::Plan(j)) => plans[j].1[..n].to_vec(),
                None => Vec::new(),
            };
            let plan = plans.len();
            for at in n..seq.len() {
                slots.push(Slot::New(rows.len()));
                rows.push((plan, at));
            }
            plans.push((q, slots));
            kept.push(Kept::Plan(plan));
            if kept.len() > PREFIX_CACHE {
                kept.remove(0);
            }
            result.push(Kept::Plan(plan));
        }

        // -- compute the new rows
        let m = rows.len();
        let at: Vec<usize> = rows.iter().map(|&(_, at)| at).collect();
        let mut x = Vec::with_capacity(m * d);
        let mut row = vec![0i8; d];
        for &(plan, p) in &rows {
            self.embed(seqs[plans[plan].0][p], &mut x, &mut row);
        }
        if let Some(t) = self.trace_layers.as_mut() {
            t.push(x.clone());
        }
        let n_layers = self.layers.len();
        let mut new_k = vec![0.0f32; m * n_layers * kvd];
        let mut new_v = vec![0.0f32; m * n_layers * kvd];
        let keys = KeyTable(
            plans
                .iter()
                .map(|(_, slots)| {
                    slots
                        .iter()
                        .map(|s| match s {
                            Slot::Done(p) => KeyRef::Done(p.k.as_ptr(), p.v.as_ptr()),
                            Slot::New(r) => KeyRef::New(*r),
                        })
                        .collect()
                })
                .collect(),
        );
        let (mut h, mut q, mut k, mut v, mut tmp, mut g, mut u) =
            (Vec::new(), Vec::new(), Vec::new(), Vec::new(), Vec::new(), Vec::new(), Vec::new());
        let mut a = vec![0.0f32; m * qd];
        for li in 0..n_layers {
            if self.abort.as_ref().is_some_and(|abort| abort()) {
                return None;
            }
            let layer = &self.layers[li];
            rms_norm(&x, &layer.attn_norm, self.eps, &mut h);
            layer.q.apply(&h, &mut q, threads);
            layer.k.apply(&h, &mut k, threads);
            layer.v.apply(&h, &mut v, threads);
            self.head_norm(&mut q, &layer.q_norm);
            self.head_norm(&mut k, &layer.k_norm);
            self.rope(&mut q, self.n_heads, &at);
            self.rope(&mut k, self.n_kv, &at);
            for r in 0..m {
                let to = (r * n_layers + li) * kvd;
                new_k[to..to + kvd].copy_from_slice(&k[r * kvd..(r + 1) * kvd]);
                new_v[to..to + kvd].copy_from_slice(&v[r * kvd..(r + 1) * kvd]);
            }
            let (new_k, new_v, q, keys, rows) = (&new_k, &new_v, &q, &keys, &rows);
            let a_p = Shared(a.as_mut_ptr());
            let attend = |range: Range<usize>| {
                let a_p = &a_p;
                let kv = |key: &KeyRef| -> (*const f32, *const f32) {
                    match *key {
                        // SAFETY: k and v hold n_layers · kvd values (see Pos).
                        KeyRef::Done(k, v) => unsafe { (k.add(li * kvd), v.add(li * kvd)) },
                        KeyRef::New(r) => {
                            let at = (r * n_layers + li) * kvd;
                            (new_k[at..at + kvd].as_ptr(), new_v[at..at + kvd].as_ptr())
                        }
                    }
                };
                let longest = range.clone().map(|r| keys.0[rows[r].0].len()).max().unwrap_or(0);
                let (mut scores, mut e, mut acc) = (vec![0.0f64; longest], vec![0.0f64; longest], vec![0.0f64; dh]);
                let sqrt_dh = (dh as f64).sqrt();
                for r in range {
                    let (plan, at) = rows[r];
                    // Row `at` sees positions 0 ..= at; the softmax sums over the
                    // whole sequence (zeros after `at`), as the reference.
                    let slots = &keys.0[plan];
                    let len = slots.len();
                    // SAFETY: each row writes only its own qd values of `a`.
                    let out_row = unsafe { std::slice::from_raw_parts_mut(a_p.0.add(r * qd), qd) };
                    for hd in 0..self.n_heads {
                        let kvh = hd / group;
                        let qh = &q[r * qd + hd * dh..r * qd + (hd + 1) * dh];
                        let mut top = f64::NEG_INFINITY;
                        for (j, slot) in slots[..=at].iter().enumerate() {
                            // SAFETY: dh values inside the slot's kvd.
                            let kh = unsafe { std::slice::from_raw_parts(kv(slot).0.add(kvh * dh), dh) };
                            let mut dot = 0.0f64;
                            for t in 0..dh {
                                dot += qh[t] as f64 * kh[t] as f64;
                            }
                            let s = ((dot as f32) as f64 / sqrt_dh) as f32 as f64;
                            scores[j] = s;
                            top = top.max(s);
                        }
                        for j in 0..len {
                            e[j] = if j <= at { (scores[j] - top).exp() as f32 as f64 } else { 0.0 };
                        }
                        let total = pairwise_sum(&e[..len]);
                        acc.fill(0.0);
                        for (j, slot) in slots[..=at].iter().enumerate() {
                            let p = (e[j] / total) as f32 as f64;
                            // SAFETY: as above.
                            let vh = unsafe { std::slice::from_raw_parts(kv(slot).1.add(kvh * dh), dh) };
                            for t in 0..dh {
                                acc[t] += p * vh[t] as f64;
                            }
                        }
                        for t in 0..dh {
                            out_row[hd * dh + t] = acc[t] as f32;
                        }
                    }
                }
            };
            split(m, 1, threads, attend);
            layer.o.apply(&a, &mut tmp, threads);
            for (xv, &y) in x.iter_mut().zip(&tmp) {
                *xv += y;
            }
            rms_norm(&x, &layer.mlp_norm, self.eps, &mut h);
            layer.gate.apply(&h, &mut g, threads);
            layer.up.apply(&h, &mut u, threads);
            for (gv, &uv) in g.iter_mut().zip(&u) {
                let gd = *gv as f64;
                *gv = (gd / (1.0 + (-gd).exp()) * uv as f64) as f32;
            }
            layer.down.apply(&g, &mut tmp, threads);
            for (xv, &y) in x.iter_mut().zip(&tmp) {
                *xv += y;
            }
            if let Some(t) = self.trace_layers.as_mut() {
                t.push(x.clone());
            }
        }
        rms_norm(&x, &self.norm, self.eps, &mut h);
        let done: Vec<Rc<Pos>> = (0..m)
            .map(|r| {
                let span = r * n_layers * kvd..(r + 1) * n_layers * kvd;
                Rc::new(Pos {
                    k: new_k[span.clone()].into(),
                    v: new_v[span].into(),
                    x: h[r * d..(r + 1) * d].into(),
                    lse: Cell::new(None),
                })
            })
            .collect();
        let finish = |slots: &[Slot]| -> Vec<Rc<Pos>> {
            slots
                .iter()
                .map(|s| match s {
                    Slot::Done(p) => Rc::clone(p),
                    Slot::New(r) => Rc::clone(&done[*r]),
                })
                .collect()
        };
        let planned: Vec<Vec<Rc<Pos>>> = plans.iter().map(|(_, slots)| finish(slots)).collect();
        let out = result
            .iter()
            .map(|&k| match k {
                Kept::Cache(i) => self.cache[i].pos.clone(),
                Kept::Plan(j) => planned[j].clone(),
            })
            .collect();
        for ((q, _), pos) in plans.iter().zip(planned) {
            self.cache.push(State { seq: seqs[*q].to_vec(), pos });
            if self.cache.len() > PREFIX_CACHE {
                self.cache.remove(0);
            }
        }
        while self.cache.len() > 1 && self.prefix_bytes() > PREFIX_BYTES {
            self.cache.remove(0);
        }
        Some(out)
    }

    fn prefix_bytes(&self) -> usize {
        let per = (2 * self.layers.len() * self.n_kv * self.dh + self.d) * std::mem::size_of::<f32>();
        let distinct: std::collections::HashSet<*const Pos> =
            self.cache.iter().flat_map(|s| s.pos.iter().map(Rc::as_ptr)).collect();
        distinct.len() * per
    }

    /// ln Σ exp(logits) of each row of `x` (rows of d), the sum in numpy's
    /// pairwise order.
    fn log_sum_exp(&self, x: &[f32]) -> Vec<f64> {
        let mut logits = Vec::new();
        self.out.apply(x, &mut logits, self.threads);
        let n = self.out.n_out;
        let m = x.len() / self.d;
        let mut lse = vec![0.0f64; m];
        let lse_p = Shared(lse.as_mut_ptr());
        let logits = &logits;
        split(m, 1, self.threads, |range| {
            let lse_p = &lse_p;
            let mut exps = vec![0.0f64; n];
            for i in range {
                let row = &logits[i * n..(i + 1) * n];
                let top = row.iter().fold(f32::NEG_INFINITY, |t, &v| t.max(v)) as f64;
                for (e, &l) in exps.iter_mut().zip(row) {
                    *e = (l as f64 - top).exp();
                }
                // SAFETY: each row's own value.
                unsafe { *lse_p.0.add(i) = pairwise_sum(&exps).ln() + top };
            }
        });
        lse
    }

    /// Sum of ln P(seq[i + 1] | seq[..= i]) for i = first .. len - 2, for each
    /// (seq, first), computed together; added in order in f64. `None` if
    /// `abort` gave the work up.
    pub fn logp_batch(&mut self, items: &[(&[u32], usize)]) -> Option<Vec<f64>> {
        let seqs: Vec<&[u32]> = items.iter().map(|(s, _)| *s).collect();
        let all = self.positions(&seqs)?;
        let mut todo: Vec<Rc<Pos>> = Vec::new();
        for ((seq, first), pos) in items.iter().zip(&all) {
            for p in &pos[*first..seq.len().saturating_sub(1)] {
                if p.lse.get().is_none() && !todo.iter().any(|t| Rc::ptr_eq(t, p)) {
                    todo.push(Rc::clone(p));
                }
            }
        }
        if !todo.is_empty() {
            let rows: Vec<f32> = todo.iter().flat_map(|p| p.x.iter().copied()).collect();
            for (p, lse) in todo.iter().zip(self.log_sum_exp(&rows)) {
                p.lse.set(Some(lse));
            }
        }
        let mut row = vec![0i8; self.d];
        let scores = items
            .iter()
            .zip(&all)
            .map(|((seq, first), pos)| {
                let mut total = 0.0;
                for i in *first..seq.len().saturating_sub(1) {
                    let logit = self.out.one(&pos[i].x, seq[i + 1] as usize, &mut row);
                    total += logit as f64 - pos[i].lse.get().unwrap_or(f64::NAN);
                }
                total
            })
            .collect();
        Some(scores)
    }

    pub fn logp(&mut self, seq: &[u32], first: usize) -> f64 {
        self.logp_batch(&[(seq, first)]).map_or(f64::NAN, |s| s[0])
    }

    /// x after the embedding and after each layer for `seq`, from scratch
    /// (the test vectors' "trace").
    pub fn trace(&mut self, seq: &[u32]) -> Vec<Vec<f32>> {
        self.clear_cache();
        self.trace_layers = Some(Vec::new());
        self.positions(&[seq]);
        let out = self.trace_layers.take().unwrap_or_default();
        self.clear_cache();
        out
    }

    pub fn d_model(&self) -> usize {
        self.d
    }
}

/// The model with its tokenizer: candidate scores after a context.
pub struct Arbiter {
    pub model: Model,
    pub tok: Tokenizer,
}

/// The tokenizer beside a model file.
pub fn tokenizer_path(model: &Path) -> PathBuf {
    model.with_file_name("arbiter-tokenizer.json")
}

impl Arbiter {
    pub fn load(model: &Path) -> io::Result<Arbiter> {
        let tok = Tokenizer::load(&tokenizer_path(model))?;
        Ok(Arbiter { model: Model::load(model)?, tok })
    }

    /// Token sequences [start] + context + candidate, and the index of the
    /// last context token (candidate tokens are predicted from there on).
    pub fn sequences(&mut self, context: &str, texts: &[String]) -> (Vec<Vec<u32>>, usize) {
        let mut ctx = vec![self.model.start];
        ctx.extend(self.tok.encode(context_window(context)));
        let first = ctx.len() - 1;
        let seqs = texts
            .iter()
            .map(|t| {
                let mut s = ctx.clone();
                s.extend(self.tok.encode(t));
                s
            })
            .collect();
        (seqs, first)
    }

    /// ln P(text | context) for each text; `None` if the model's `abort`
    /// gave the work up.
    pub fn score(&mut self, context: &str, texts: &[String]) -> Option<Vec<f64>> {
        let (seqs, first) = self.sequences(context, texts);
        let items: Vec<(&[u32], usize)> = seqs.iter().map(|s| (s.as_slice(), first)).collect();
        self.model.logp_batch(&items)
    }
}

// -- the worker thread --------------------------------------------------------------

/// What an arbiter call depends on: the context window and the candidates.
pub type Key = (String, Vec<String>);

struct Job {
    seq: u64,
    key: Key,
    /// Only to compute the context ahead (no candidates, no answer): not
    /// given up for newer requests, whose work it is anyway.
    warm: bool,
}

/// Results kept for asking again (a composition shown, then committed).
const KEPT_RESULTS: usize = 32;

/// The arbiter on a thread of its own, so that the engine can go on while it
/// works (`prototype/docs/arbiter-native.md`, "執行方式"). The model lives on
/// that thread only. Requests are handled newest first: one that is not the
/// newest when the worker gets to it is dropped, and one being computed is
/// given up (between layers) as soon as a newer one arrives.
pub struct Worker {
    jobs: Sender<Job>,
    results: Receiver<(Key, Vec<f64>)>,
    /// The number of the newest request.
    latest: Arc<AtomicU64>,
    done: std::cell::RefCell<std::collections::VecDeque<(Key, Vec<f64>)>>,
    /// The newest request sent (not sent again while it is being computed).
    asked: std::cell::RefCell<Option<Key>>,
}

impl Worker {
    /// Load the model on a new thread; returns once it is loaded.
    pub fn start(model: &Path) -> io::Result<Worker> {
        let (jobs, job_rx) = channel::<Job>();
        let (result_tx, results) = channel();
        let (loaded_tx, loaded) = channel::<io::Result<()>>();
        let latest = Arc::new(AtomicU64::new(0));
        let newest = Arc::clone(&latest);
        let model = model.to_path_buf();
        std::thread::Builder::new()
            .name("bopogram-arbiter".into())
            .spawn(move || {
                let mut arbiter = match Arbiter::load(&model) {
                    Ok(a) => {
                        let _ = loaded_tx.send(Ok(()));
                        a
                    }
                    Err(e) => {
                        let _ = loaded_tx.send(Err(e));
                        return;
                    }
                };
                while let Ok(mut job) = job_rx.recv() {
                    while let Ok(newer) = job_rx.try_recv() {
                        job = newer;
                    }
                    let (seq, check) = (job.seq, Arc::clone(&newest));
                    arbiter.model.abort =
                        if job.warm { None } else { Some(Box::new(move || check.load(Ordering::Relaxed) != seq)) };
                    if job.warm {
                        // The context alone: its positions stay in the prefix cache.
                        let _ = arbiter.score(&job.key.0, &[String::new()]);
                        continue;
                    }
                    if let Some(scores) = arbiter.score(&job.key.0, &job.key.1) {
                        if result_tx.send((job.key, scores)).is_err() {
                            return;
                        }
                    }
                }
            })?;
        loaded.recv().map_err(|_| io::Error::other("the arbiter thread failed while loading"))??;
        Ok(Worker {
            jobs,
            results,
            latest,
            done: Default::default(),
            asked: Default::default(),
        })
    }

    pub fn key(context: &str, texts: &[String]) -> Key {
        (context_window(context).to_owned(), texts.to_vec())
    }

    fn keep(&self, key: Key, scores: Vec<f64>) {
        let mut done = self.done.borrow_mut();
        if self.asked.borrow().as_ref() == Some(&key) {
            *self.asked.borrow_mut() = None;
        }
        done.push_back((key, scores));
        if done.len() > KEPT_RESULTS {
            done.pop_front();
        }
    }

    /// The scores for `key` if they are known (results that arrived are taken in).
    pub fn get(&self, key: &Key) -> Option<Vec<f64>> {
        while let Ok((k, scores)) = self.results.try_recv() {
            self.keep(k, scores);
        }
        self.done.borrow().iter().rev().find(|(k, _)| k == key).map(|(_, s)| s.clone())
    }

    /// Ask for `key` (unless it is the request being worked on).
    pub fn submit(&self, key: &Key) {
        if self.asked.borrow().as_ref() == Some(key) {
            return;
        }
        let seq = self.latest.fetch_add(1, Ordering::Relaxed) + 1;
        *self.asked.borrow_mut() = Some(key.clone());
        let _ = self.jobs.send(Job { seq, key: key.clone(), warm: false });
    }

    /// Compute the context's state ahead, while nothing is asked: the
    /// requests of the composition that follows then only compute their
    /// candidates. Changes no score.
    pub fn prepare(&self, context: &str) {
        let seq = self.latest.fetch_add(1, Ordering::Relaxed) + 1;
        *self.asked.borrow_mut() = None;
        let _ = self.jobs.send(Job { seq, key: (context_window(context).to_owned(), Vec::new()), warm: true });
    }

    /// Wait for the scores of `key` (asked for before), at most `limit`
    /// (`None`: as long as it takes). `None` if they did not come in time
    /// or the worker is gone.
    pub fn wait(&self, key: &Key, limit: Option<Duration>) -> Option<Vec<f64>> {
        if let Some(scores) = self.get(key) {
            return Some(scores);
        }
        self.submit(key);
        let deadline = limit.map(|l| Instant::now() + l);
        loop {
            let got = match deadline {
                None => self.results.recv().map_err(|_| RecvTimeoutError::Disconnected),
                Some(d) => self.results.recv_timeout(d.saturating_duration_since(Instant::now())),
            };
            match got {
                Ok((k, scores)) => {
                    let mine = k == *key;
                    self.keep(k, scores.clone());
                    if mine {
                        return Some(scores);
                    }
                }
                Err(_) => return None,
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn window() {
        let text: String = "一".repeat(299);
        assert_eq!(context_window(&text).chars().count(), 299);
        let text: String = "一".repeat(301);
        // (301 / 150 - 1) * 150 = 150 characters cut.
        assert_eq!(context_window(&text).chars().count(), 151);
        let text: String = "一".repeat(450);
        assert_eq!(context_window(&text).chars().count(), 150);
    }

    #[test]
    fn group_quantization() {
        let x: Vec<f32> = (0..256).map(|i| if i < 128 { i as f32 / 10.0 } else { 0.0 }).collect();
        let (mut q, mut s) = (Vec::new(), Vec::new());
        quantize_rows(&x, 256, &mut q, &mut s);
        assert_eq!(s, [((127.0f32 / 10.0) as f64 / 127.0) as f32 as f64, 0.0]);
        assert_eq!(q[127], 127);
        assert!(q[128..].iter().all(|&v| v == 0));
    }
}
