//! Command line, the same as the Python prototype's (`prototype/bopogram/cli.py`):
//!
//!     bopogram convert --keys "ji3y94ru8 "
//!     bopogram convert --bopomofo "ㄨㄛˇ ㄗㄞˋ ㄐㄧㄚ" --context "上文" --nbest 5
//!     bopogram eval eval/testset/testset.tsv --readings eval/readings/testset_bopomofo.tsv
//!     bopogram lookup 垃圾 行
//!     bopogram lookup --bopomofo "ㄌㄜˋ ㄙㄜˋ"
//!     bopogram serve [--trace FILE]    # JSON lines on stdin/stdout, see server.rs
//!
//! and, for this engine only:
//!
//!     bopogram build-lm MODEL.arpa MODEL.bglm     # model file from an ARPA file
//!     bopogram convert --batch < lines           # context <Tab> syllables per line; best result per line

use std::io::{self, BufRead, Write};
use std::path::Path;
use std::process::ExitCode;
use std::time::Instant;

use bopogram::decoder::Style;
use bopogram::engine::{config_path, load_lexicon, read_config, Engine};
use bopogram::layout::layout;
use bopogram::lm::build::build;

const USAGE: &str = "usage: bopogram [--config FILE] [--models DIR] {convert|eval|lookup|serve|build-lm|build-dict|pack} ...";

struct Args {
    rest: Vec<String>,
}

impl Args {
    /// The value after `--name`, removed from the arguments.
    fn take(&mut self, name: &str) -> Option<String> {
        let i = self.rest.iter().position(|a| a == name)?;
        if i + 1 >= self.rest.len() {
            self.rest.remove(i);
            return Some(String::new());
        }
        let value = self.rest.remove(i + 1);
        self.rest.remove(i);
        Some(value)
    }

    fn flag(&mut self, name: &str) -> bool {
        match self.rest.iter().position(|a| a == name) {
            Some(i) => {
                self.rest.remove(i);
                true
            }
            None => false,
        }
    }
}

fn fail(message: impl std::fmt::Display) -> ExitCode {
    eprintln!("error: {message}");
    ExitCode::from(2)
}

fn main() -> ExitCode {
    let mut args = Args { rest: std::env::args().skip(1).collect() };
    let config = args.take("--config");
    // Folder of our model files (*.bglm), when not beside the config's models.
    let models = args.take("--models").map(std::path::PathBuf::from);
    if args.rest.is_empty() {
        eprintln!("{USAGE}");
        return ExitCode::from(2);
    }
    let command = args.rest.remove(0);
    let result = match command.as_str() {
        "convert" => convert(&mut args, config.as_deref(), models.as_deref()),
        "lookup" => lookup(&mut args, config.as_deref()),
        "build-dict" => build_dict(&mut args),
        "pack" => pack(&mut args),
        "eval" => eval(&mut args, config.as_deref(), models.as_deref()),
        "serve" => serve(&mut args, config.as_deref(), models.as_deref()),
        "build-lm" => build_lm(&mut args),
        "lm-probe" => lm_probe(&mut args),
        "charlm-check" => charlm_check(&mut args),
        "arbiter-check" => arbiter_check(&mut args),
        "charlm-bench" => charlm_bench(&mut args),
        _ => {
            eprintln!("{USAGE}");
            return ExitCode::from(2);
        }
    };
    match result {
        Ok(code) => code,
        Err(err) => fail(err),
    }
}

fn convert(args: &mut Args, config: Option<&str>, models: Option<&Path>) -> io::Result<ExitCode> {
    let keys = args.take("--keys");
    let bopomofo = args.take("--bopomofo");
    let batch = args.flag("--batch");
    let layout_name = args.take("--layout").unwrap_or_else(|| "dachen".into());
    let context = args.take("--context").unwrap_or_default();
    let nbest: usize = args.take("--nbest").map_or(Ok(1), |n| n.parse()).map_err(|_| io::Error::other("--nbest: not a number"))?;
    let style = args.take("--style");
    let Some(layout) = layout(&layout_name) else {
        return Ok(fail(format!("unknown layout {layout_name:?}")));
    };
    let syllables: Vec<String> = match (&keys, &bopomofo, batch) {
        (Some(k), None, false) => match layout.to_syllables(k) {
            Ok(s) => s,
            Err(e) => return Ok(fail(e)),
        },
        (None, Some(b), false) => b.split_whitespace().map(str::to_owned).collect(),
        (None, None, true) => Vec::new(),
        _ => return Ok(fail("give one of --keys, --bopomofo, --batch")),
    };
    let started = Instant::now();
    let mut engine = Engine::load(&config_path(config), false, models)?;
    if let Some(style) = style {
        match Style::parse(&style) {
            Some(s) => engine.set_style(s),
            None => return Ok(fail(format!("unknown style {style:?}"))),
        }
    }
    let stdout = io::stdout();
    let mut out = stdout.lock();
    if batch {
        eprintln!("loaded in {:.1} s, models {} MB", started.elapsed().as_secs_f64(), engine.lm.memory() >> 20);
        for line in io::stdin().lock().lines() {
            let line = line?;
            let (context, syls) = line.split_once('\t').unwrap_or(("", line.as_str()));
            let syls: Vec<String> = syls.split_whitespace().map(str::to_owned).collect();
            let best = engine.convert(&syls, context, 1).into_iter().next().map(|r| r.0).unwrap_or_default();
            writeln!(out, "{best}")?;
        }
        return Ok(ExitCode::SUCCESS);
    }
    for (text, score) in engine.convert(&syllables, &context, nbest) {
        if nbest > 1 {
            writeln!(out, "{text}\t{score:.3}")?;
        } else {
            writeln!(out, "{text}")?;
        }
    }
    Ok(ExitCode::SUCCESS)
}

fn eval(args: &mut Args, config: Option<&str>, models: Option<&Path>) -> io::Result<ExitCode> {
    use bopogram::eval::{run, Options, System};
    for name in ["--neural-model", "--neural-scores", "--neural-mode", "--neural-weight", "--neural-floor", "--dump-nbest", "--beam", "--nbest"] {
        if args.rest.iter().any(|a| a == name) {
            return Ok(fail(format!("{name}: not in this engine (the neural model is not ported); use the prototype")));
        }
    }
    let readings = args.take("--readings");
    let system_name = args.take("--system").unwrap_or_else(|| "bopogram".into());
    let char_freq = args.take("--char-freq");
    let style_name = args.take("--style").unwrap_or_else(|| "formal".into());
    let charlm_model = args.take("--charlm-model");
    // Default: the model's own settings, else 0.5 and 5.
    let charlm_weight = args.take("--charlm-weight").map(|v| v.parse::<f64>()).transpose();
    let charlm_top = args.take("--charlm-top").map(|v| v.parse::<usize>()).transpose();
    let no_charlm = args.flag("--no-charlm");
    let errors = args.take("--errors");
    let json = args.take("--json");
    let (Ok(charlm_weight), Ok(charlm_top)) = (charlm_weight, charlm_top) else {
        return Ok(fail("--charlm-weight / --charlm-top: not a number"));
    };
    let [testset] = args.rest.as_slice() else {
        return Ok(fail("usage: bopogram eval TESTSET --readings READINGS [--system bopogram|word-unigram|char-unigram] [--style casual|formal] ..."));
    };
    let Some(readings) = readings else { return Ok(fail("--readings is required")) };
    let Some(system) = System::parse(&system_name) else { return Ok(fail(format!("unknown system {system_name:?}"))) };
    let Some(style) = Style::parse(&style_name) else { return Ok(fail(format!("unknown style {style_name:?}"))) };
    let mut engine = Engine::load(&config_path(config), false, models)?;
    if let Some(model) = charlm_model {
        match bopogram::engine::load_rerank(Path::new(&model), models, charlm_weight, charlm_top)? {
            Some(r) => engine.set_charlm(Some(r)),
            None => return Ok(fail(format!("{model}: no charlm.bin for it"))),
        }
    }
    if no_charlm {
        engine.set_charlm(None);
    }
    let (testset, readings) = (Path::new(testset), Path::new(&readings));
    let opts = Options {
        testset,
        readings,
        system,
        char_freq: char_freq.as_deref().map(Path::new),
        style,
        errors: errors.as_deref().map(Path::new),
        json: json.as_deref().map(Path::new),
    };
    run(&mut engine, &opts, &mut io::stdout().lock())?;
    Ok(ExitCode::SUCCESS)
}

/// `build-dict MOE_DIR EXTRA_TSV OUT_DIR`: the dictionary from the Ministry of
/// Education's tables (as downloaded, zipped or not) and `dict_extra.tsv`.
fn build_dict(args: &mut Args) -> io::Result<ExitCode> {
    if args.rest.len() != 3 {
        return Ok(fail("usage: bopogram build-dict MOE_DIR EXTRA_TSV OUT_DIR"));
    }
    let started = Instant::now();
    let summary = bopogram::dictbuild::build(
        Path::new(&args.rest[0]),
        Path::new(&args.rest[1]),
        Path::new(&args.rest[2]),
        &mut io::stderr(),
    )?;
    eprintln!(
        "{} entries ({} rejected, {} need a reading) in {:.1} s",
        summary.entries,
        summary.rejected,
        summary.need_reading,
        started.elapsed().as_secs_f64()
    );
    Ok(ExitCode::SUCCESS)
}

const PACK_USAGE: &str = "usage: bopogram pack {verify ZIP | prepare ZIP | switch | install ZIP | rollback | add-tier ZIP | tier off|lite|standard|advanced | add-arbiter ZIP | arbiter on|off | adopt-userdata DIR | status} [--root DIR]";

/// Model packs (`bopogram::pack`). The last line on stdout is a JSON object
/// saying what happened, for the settings program and the installer.
fn pack(args: &mut Args) -> io::Result<ExitCode> {
    use bopogram::pack;
    use serde_json::json;
    let root = args.take("--root").map(std::path::PathBuf::from).unwrap_or_else(pack::default_root);
    if args.rest.is_empty() {
        return Ok(fail(PACK_USAGE));
    }
    let action = args.rest.remove(0);
    let arg = args.rest.first().map(std::path::PathBuf::from);
    let mut progress = io::stderr();
    let done = |value: serde_json::Value| {
        println!("{value}");
        Ok(ExitCode::SUCCESS)
    };
    let prepared = |p: pack::Prepared| json!({"ok": true, "version": p.version, "tier_fell_back": p.tier_fell_back});
    let result: io::Result<ExitCode> = match (action.as_str(), arg) {
        ("verify", Some(z)) => pack::check(&z).and_then(|c| {
            done(json!({"ok": true, "name": c.manifest.name, "version": c.manifest.version, "files": c.manifest.files.len()}))
        }),
        ("prepare", Some(z)) => pack::prepare(&z, &root, &mut progress).and_then(|p| done(prepared(p))),
        ("install", Some(z)) => pack::prepare(&z, &root, &mut progress).and_then(|p| {
            pack::switch(&root)?;
            done(prepared(p))
        }),
        ("switch", None) => pack::switch(&root).and_then(|_| done(json!({"ok": true}))),
        ("rollback", None) => pack::rollback(&root).and_then(|_| done(pack::status(&root))),
        ("add-tier", Some(z)) => pack::add_tier(&z, &root, &mut progress).and_then(|v| done(json!({"ok": true, "version": v}))),
        ("tier", Some(t)) => pack::set_tier(&root, &t.to_string_lossy()).and_then(|_| done(pack::status(&root))),
        ("add-arbiter", Some(z)) => {
            pack::add_arbiter(&z, &root, &mut progress).and_then(|v| done(json!({"ok": true, "version": v})))
        }
        ("arbiter", Some(state)) if state.as_os_str() == "on" || state.as_os_str() == "off" => {
            pack::set_arbiter(&root, state.as_os_str() == "on").and_then(|_| done(pack::status(&root)))
        }
        ("adopt-userdata", Some(dir)) => {
            pack::adopt_userdata(&root, &dir).and_then(|copied| done(json!({"ok": true, "copied": copied})))
        }
        ("status", None) => done(pack::status(&root)),
        _ => return Ok(fail(PACK_USAGE)),
    };
    result.or_else(|e| {
        println!("{}", json!({"ok": false, "error": e.to_string()}));
        Ok(fail(e))
    })
}

fn lookup(args: &mut Args, config: Option<&str>) -> io::Result<ExitCode> {
    let bopomofo = args.take("--bopomofo");
    let layout_name = args.take("--layout").unwrap_or_else(|| "dachen".into());
    let Some(layout) = layout(&layout_name) else {
        return Ok(fail(format!("unknown layout {layout_name:?}")));
    };
    let path = config_path(config);
    let cfg = read_config(&path)?;
    let lexicon = load_lexicon(&cfg, path.parent().unwrap_or(Path::new(".")))?;
    let stdout = io::stdout();
    let mut out = stdout.lock();
    if let Some(b) = bopomofo {
        let syls: Vec<&str> = b.split_whitespace().collect();
        let words = lexicon.candidates(&syls);
        if words.is_empty() {
            writeln!(out, "(the dictionary has no word with this reading)")?;
        } else {
            writeln!(out, "{}", words.iter().map(|w| &**w).collect::<Vec<_>>().join(" "))?;
        }
    }
    let show = |out: &mut dyn Write, word: &str, indent: &str| -> io::Result<bool> {
        let readings = lexicon.readings(word);
        for (syls, tag) in &readings {
            let note = match tag.split_once(':').map(|(_, t)| t) {
                Some("var") => "  (variant reading)",
                Some("alt") => "  (citation-tone spelling)",
                _ => "",
            };
            writeln!(out, "{indent}{word}\t{}\tkeys: {:?}{note}", syls.join(" "), layout.to_keys(syls))?;
        }
        Ok(!readings.is_empty())
    };
    for word in args.rest.clone() {
        if !show(&mut out, &word, "")? {
            writeln!(out, "{word}\t(not in the dictionary as a word)")?;
        }
        if word.chars().count() > 1 {
            let mut seen = Vec::new();
            for ch in word.chars() {
                if seen.contains(&ch) {
                    continue;
                }
                seen.push(ch);
                let ch = ch.to_string();
                if !show(&mut out, &ch, "  ")? {
                    writeln!(out, "  {ch}\t(not in the dictionary: this character cannot be typed)")?;
                }
            }
        }
    }
    Ok(ExitCode::SUCCESS)
}

fn serve(args: &mut Args, config: Option<&str>, models: Option<&Path>) -> io::Result<ExitCode> {
    let layout_name = args.take("--layout").unwrap_or_else(|| "dachen".into());
    let trace = args.take("--trace");
    // As the input method's host runs it (for testing): the arbiter answers
    // later, and responses say "arbitrating" meanwhile.
    let background = args.flag("--background-arbiter");
    let Some(layout) = layout(&layout_name) else {
        return Ok(fail(format!("unknown layout {layout_name:?}")));
    };
    let engine = std::rc::Rc::new(Engine::load(&config_path(config), true, models)?);
    if let Some(arbiter) = &engine.arbiter {
        arbiter.background.set(background);
    }
    let trace: Option<Box<dyn Write>> = match trace {
        Some(path) => Some(Box::new(std::fs::OpenOptions::new().create(true).append(true).open(path)?)),
        None => None,
    };
    bopogram::server::serve(engine, layout, io::stdin().lock(), io::stdout().lock(), trace)?;
    Ok(ExitCode::SUCCESS)
}

/// Development: scores and state classes for token sequences, to compare a
/// model file with the KenLM binary it came from. Each input line is `S` or
/// `N` (start of sentence or no context), a Tab, and tokens separated by spaces;
/// each output line has `score:class` per token, the class numbering the
/// distinct states in the order they first appear.
fn lm_probe(args: &mut Args) -> io::Result<ExitCode> {
    use bopogram::lm::{Model, State};
    let [model, seqs, out] = args.rest.as_slice() else {
        return Ok(fail("usage: bopogram lm-probe MODEL.bglm SEQUENCES OUT"));
    };
    let model = Model::load(Path::new(model))?;
    let begin = model.id("<s>").unwrap_or(0);
    let mut classes: std::collections::HashMap<State, usize> = std::collections::HashMap::new();
    let mut out = io::BufWriter::new(std::fs::File::create(out)?);
    for line in std::fs::read_to_string(seqs)?.lines() {
        let (start, words) = line.split_once('\t').unwrap_or(("N", line));
        let mut state = if start == "S" { model.begin_sentence(begin) } else { State::EMPTY };
        let mut parts = Vec::new();
        for w in words.split(' ') {
            let (p, next) = model.score(&state, model.id(w).unwrap_or(0));
            let n = classes.len();
            let class = *classes.entry(next).or_insert(n);
            parts.push(format!("{:?}:{class}", p as f64));
            state = next;
        }
        writeln!(out, "{}", parts.join(" "))?;
    }
    Ok(ExitCode::SUCCESS)
}

/// Development: check the character model against the reference's test
/// vectors (`prototype/tools/charlm_vectors.py`): the encoding, and the scores
/// computed from scratch, which must be the same to the last bit; then the
/// same scores again through the prefix cache, timed.
fn charlm_check(args: &mut Args) -> io::Result<ExitCode> {
    use bopogram::charlm::CharLM;
    let [model, vectors] = args.rest.as_slice() else {
        return Ok(fail("usage: bopogram charlm-check MODEL VECTORS.jsonl"));
    };
    let file = bopogram::charlm::model_in(Path::new(model));
    let mut lm = CharLM::load(&file, &bopogram::charlm::table_path(&file))?;
    let (mut calls, mut seqs, mut bad_seq, mut exact, mut worst) = (0, 0, 0, 0, 0.0f64);
    let mut cached_bad = 0;
    let mut all = Vec::new();
    let started = Instant::now();
    for (n, line) in std::fs::read_to_string(vectors)?.lines().enumerate() {
        let rec: serde_json::Value = serde_json::from_str(line).map_err(io::Error::other)?;
        let context = rec["context"].as_str().unwrap_or("");
        let texts: Vec<String> = rec["texts"].as_array().into_iter().flatten().filter_map(|t| t.as_str().map(str::to_owned)).collect();
        calls += 1;
        if let Some(trace) = rec.get("trace").and_then(|t| t.as_array()) {
            // Hidden vectors after the embedding and each block, to 6 digits (numpy's round).
            let want_seq: Vec<u32> = rec["seqs"][0].as_array().into_iter().flatten().filter_map(|v| v.as_u64().map(|v| v as u32)).collect();
            let got = lm.model.trace(&want_seq);
            let d = got.first().map_or(1, |x| x.len() / want_seq.len().max(1));
            let mut differ = 0;
            for (step, (g, w)) in got.iter().zip(trace).enumerate() {
                let w: Vec<f64> = w.as_array().into_iter().flatten().flat_map(|row| row.as_array().into_iter().flatten().filter_map(|v| v.as_f64())).collect();
                let g: Vec<f64> = g.iter().map(|&v| (v as f64 * 1e6).round_ties_even() / 1e6).collect();
                if g.len() != w.len() || g.iter().zip(&w).any(|(a, b)| a != b) {
                    differ += 1;
                    eprintln!("line {}: trace differs at step {step} (d {d})", n + 1);
                }
            }
            println!("trace: {} steps compared, {differ} differ", got.len().min(trace.len()));
        }
        for (i, text) in texts.iter().enumerate() {
            seqs += 1;
            let (seq, first) = lm.sequence(context, text);
            let want_seq: Vec<u32> = rec["seqs"][i].as_array().into_iter().flatten().filter_map(|v| v.as_u64().map(|v| v as u32)).collect();
            if seq != want_seq || Some(first as u64) != rec["firsts"][i].as_u64() {
                bad_seq += 1;
                eprintln!("line {}: encoding of {text:?} differs", n + 1);
                continue;
            }
            lm.model.clear_cache();
            let got = lm.model.logp(&seq, first);
            let want = rec["logp"][i].as_f64().unwrap_or(f64::NAN);
            if got.to_bits() == want.to_bits() {
                exact += 1;
            } else if (got - want).abs() > 1e-9 {
                eprintln!("line {}: {text:?} {got:?} != {want:?} ({:.3e})", n + 1, got - want);
            }
            worst = worst.max((got - want).abs());
            all.push((seq, first, want));
        }
    }
    let fresh = started.elapsed().as_secs_f64();
    lm.model.clear_cache();
    let started = Instant::now();
    for (seq, first, want) in &all {
        if lm.model.logp(seq, *first).to_bits() != want.to_bits() {
            cached_bad += 1;
        }
    }
    let cached = started.elapsed().as_secs_f64();
    println!(
        "{calls} calls, {seqs} sequences: encoding differs {bad_seq}, scores exact {exact}, largest difference {worst:.3e} ({})",
        if worst <= 1e-9 { "within 1e-9" } else { "OVER 1e-9" }
    );
    println!("through the prefix cache: {cached_bad} differ from the reference");
    println!("from scratch {:.1} ms per sequence; with the cache {:.1} ms", fresh * 1e3 / seqs as f64, cached * 1e3 / all.len().max(1) as f64);
    Ok(ExitCode::SUCCESS)
}

/// Development: check the arbiter against the reference's test vectors
/// (`prototype/tools/arbiter_vectors.py`): the tokenizer, the context window,
/// the token sequences, and the scores computed from scratch (within 1e-6);
/// then the same scores again through the prefix cache, timed.
fn arbiter_check(args: &mut Args) -> io::Result<ExitCode> {
    use bopogram::arbiter::{context_window, Arbiter};
    use bopogram::arbiter_tokenizer::pretokenize;
    use serde_json::Value;
    let threads = args.take("--threads").map(|t| t.parse::<usize>()).transpose().map_err(|_| io::Error::other("--threads: not a number"))?;
    let [model, vectors] = args.rest.as_slice() else {
        return Ok(fail("usage: bopogram arbiter-check MODEL.bin VECTORS.jsonl [--threads N]"));
    };
    let started = Instant::now();
    let mut arb = Arbiter::load(Path::new(model))?;
    if let Some(t) = threads {
        arb.model.threads = t;
    }
    println!("loaded in {:.1} s, {} threads", started.elapsed().as_secs_f64(), arb.model.threads);
    let ids = |v: &Value| -> Vec<u32> { v.as_array().into_iter().flatten().filter_map(|x| x.as_u64().map(|x| x as u32)).collect() };
    let (mut tokens, mut tokens_bad, mut windows_bad, mut seqs, mut seq_bad, mut over, mut worst) = (0, 0, 0, 0, 0, 0, 0.0f64);
    let mut all = Vec::new();
    let mut fresh = 0.0;
    for (n, line) in std::fs::read_to_string(vectors)?.lines().enumerate() {
        let rec: Value = serde_json::from_str(line).map_err(io::Error::other)?;
        match rec["kind"].as_str() {
            Some("tokens") => {
                tokens += 1;
                let text = rec["text"].as_str().unwrap_or("");
                let pieces: Vec<String> = rec["pieces"].as_array().into_iter().flatten().filter_map(|p| p.as_str().map(str::to_owned)).collect();
                let (got_pieces, got_ids) = (pretokenize(text), arb.tok.encode(text));
                if got_pieces != pieces || got_ids != ids(&rec["ids"]) {
                    tokens_bad += 1;
                    eprintln!("line {}: {text:?}: pieces {got_pieces:?} ids {got_ids:?}", n + 1);
                }
            }
            Some("window") => {
                let len = rec["text_len"].as_u64().unwrap_or(0) as usize;
                let text: String = "字".repeat(len);
                let start = len - context_window(&text).chars().count();
                if Some(start as u64) != rec["start"].as_u64() {
                    windows_bad += 1;
                    eprintln!("line {}: window of {len} starts at {start}", n + 1);
                }
            }
            Some("call") => {
                let context = rec["context"].as_str().unwrap_or("");
                let texts: Vec<String> = rec["texts"].as_array().into_iter().flatten().filter_map(|t| t.as_str().map(str::to_owned)).collect();
                if Some(context_window(context)) != rec["window"].as_str() {
                    windows_bad += 1;
                    eprintln!("line {}: context window differs", n + 1);
                }
                let (got, first) = arb.sequences(context, &texts);
                if let Some(trace) = rec.get("trace").and_then(Value::as_array) {
                    let seq = ids(&rec["seqs"][0]);
                    let layers = arb.model.trace(&seq);
                    let d = arb.model.d_model();
                    let mut differ = 0;
                    for (step, (g, w)) in layers.iter().zip(trace).enumerate() {
                        let w: Vec<f64> = w.as_array().into_iter().flatten().flat_map(|row| row.as_array().into_iter().flatten().filter_map(Value::as_f64)).collect();
                        let g: Vec<f64> = g[..w.len().min(g.len())].iter().map(|&v| (v as f64 * 1e6).round_ties_even() / 1e6).collect();
                        let worst_step = g.iter().zip(&w).map(|(a, b)| (a - b).abs()).fold(0.0, f64::max);
                        if g.len() != w.len() || worst_step > 0.0 {
                            differ += 1;
                            if differ <= 5 {
                                eprintln!("line {}: trace differs at step {step} (largest {worst_step:.2e}, d {d})", n + 1);
                            }
                        }
                    }
                    println!("trace: {} steps compared, {differ} differ", layers.len().min(trace.len()));
                }
                for (i, seq) in got.iter().enumerate() {
                    seqs += 1;
                    if *seq != ids(&rec["seqs"][i]) || Some(first as u64) != rec["first"].as_u64() {
                        seq_bad += 1;
                        eprintln!("line {}: tokens of {:?} differ", n + 1, texts[i]);
                        continue;
                    }
                    arb.model.clear_cache();
                    let t = Instant::now();
                    let score = arb.model.logp(seq, first);
                    fresh += t.elapsed().as_secs_f64();
                    let want = rec["logp"][i].as_f64().unwrap_or(f64::NAN);
                    let diff = (score - want).abs();
                    if diff.is_nan() || diff > 1e-6 {
                        over += 1;
                        eprintln!("line {}: {:?} {score:?} != {want:?} ({:.3e})", n + 1, texts[i], score - want);
                    }
                    worst = worst.max(diff);
                    all.push((seq.clone(), first, want));
                }
            }
            _ => {}
        }
    }
    arb.model.clear_cache();
    let started = Instant::now();
    let mut cached_over = 0;
    for (seq, first, want) in &all {
        if (arb.model.logp(seq, *first) - want).abs() > 1e-6 {
            cached_over += 1;
        }
    }
    let cached = started.elapsed().as_secs_f64();
    println!("tokenizer: {tokens} cases, {tokens_bad} differ; context windows: {windows_bad} differ");
    println!("{seqs} sequences: tokens differ {seq_bad}, scores over 1e-6 {over}, largest difference {worst:.3e}");
    println!("through the prefix cache: {cached_over} over 1e-6");
    println!(
        "from scratch {:.0} ms per sequence; with the cache {:.0} ms",
        fresh * 1e3 / seqs.max(1) as f64,
        cached * 1e3 / all.len().max(1) as f64
    );
    Ok(ExitCode::SUCCESS)
}

/// The process's working set and its peak, in bytes (Windows only).
#[cfg(windows)]
fn working_set() -> (usize, usize) {
    #[repr(C)]
    #[derive(Default)]
    struct Counters {
        cb: u32,
        page_fault_count: u32,
        peak_working_set: usize,
        working_set: usize,
        rest: [usize; 6],
    }
    #[link(name = "kernel32")]
    extern "system" {
        fn GetCurrentProcess() -> isize;
        fn K32GetProcessMemoryInfo(process: isize, counters: *mut Counters, cb: u32) -> i32;
    }
    let mut c = Counters { cb: std::mem::size_of::<Counters>() as u32, ..Default::default() };
    // SAFETY: a plain query into a struct of the documented layout.
    unsafe { K32GetProcessMemoryInfo(GetCurrentProcess(), &mut c, c.cb) };
    (c.working_set, c.peak_working_set)
}

#[cfg(not(windows))]
fn working_set() -> (usize, usize) {
    (0, 0)
}

/// Development: replay recorded re-ranking calls (JSON lines {"context",
/// "texts"}) and time each. `--cold` evicts the CPU caches before every call
/// (a pause in typing); `--scores FILE` writes every score, to check that an
/// optimization changes no number.
fn charlm_bench(args: &mut Args) -> io::Result<ExitCode> {
    use bopogram::charlm::CharLM;
    let cold = args.flag("--cold");
    let scores_out = args.take("--scores");
    let [model, calls] = args.rest.as_slice() else {
        return Ok(fail("usage: bopogram charlm-bench MODEL CALLS.jsonl [--cold] [--scores OUT]"));
    };
    let mut calls_v = Vec::new();
    for line in std::fs::read_to_string(calls)?.lines() {
        let rec: serde_json::Value = serde_json::from_str(line).map_err(io::Error::other)?;
        let context = rec["context"].as_str().unwrap_or("").to_owned();
        let texts: Vec<String> = rec["texts"].as_array().into_iter().flatten().filter_map(|t| t.as_str().map(str::to_owned)).collect();
        calls_v.push((context, texts));
    }
    let before = working_set().0;
    let file = bopogram::charlm::model_in(Path::new(model));
    let started = Instant::now();
    let mut lm = CharLM::load(&file, &bopogram::charlm::table_path(&file))?;
    let loaded = started.elapsed().as_secs_f64();
    let after_load = working_set().0;
    let mut flush = if cold { vec![0u8; 512 << 20] } else { Vec::new() };
    let mut times = Vec::with_capacity(calls_v.len());
    let mut scores = String::new();
    for (i, (context, texts)) in calls_v.iter().enumerate() {
        if cold {
            flush.fill(i as u8);
            std::hint::black_box(&flush);
        }
        let t0 = Instant::now();
        let got = lm.score(context, texts);
        times.push(t0.elapsed().as_secs_f64() * 1000.0);
        for s in got {
            scores.push_str(&format!("{s:?}\n"));
        }
    }
    drop(flush);
    let (now, peak) = working_set();
    let mut sorted = times.clone();
    sorted.sort_by(f64::total_cmp);
    let pct = |q: f64| sorted[((q * (sorted.len() - 1) as f64).round() as usize).min(sorted.len() - 1)];
    println!(
        "{} calls ({}, {:?}): P50 {:.2} ms, P95 {:.2} ms, mean {:.2} ms, max {:.1} ms; load {:.2} s",
        times.len(),
        if cold { "cold" } else { "warm" },
        bopogram::int8::best(),
        pct(0.5),
        pct(0.95),
        times.iter().sum::<f64>() / times.len().max(1) as f64,
        sorted.last().copied().unwrap_or(0.0),
        loaded
    );
    println!(
        "working set: {} MB before loading, +{} MB after loading, +{} MB at the end (peak {} MB, includes the flush buffer when cold)",
        before >> 20,
        (after_load.saturating_sub(before)) >> 20,
        (now.saturating_sub(before)) >> 20,
        peak >> 20
    );
    if let Some(path) = scores_out {
        std::fs::write(path, scores)?;
    }
    Ok(ExitCode::SUCCESS)
}

fn build_lm(args: &mut Args) -> io::Result<ExitCode> {
    let [arpa, out] = args.rest.as_slice() else {
        return Ok(fail("usage: bopogram build-lm MODEL.arpa MODEL.bglm"));
    };
    let started = Instant::now();
    let report = build(Path::new(arpa), Path::new(out), &mut |message| {
        eprintln!("{:>6.1} s  {message}", started.elapsed().as_secs_f64());
    })?;
    eprintln!(
        "done in {:.1} s: n-grams {:?}; back-off without children {}, children without back-off {}",
        started.elapsed().as_secs_f64(),
        report.counts,
        report.extends_without_children,
        report.children_without_backoff
    );
    Ok(ExitCode::SUCCESS)
}
