//! xf-serve: the model held resident, decoding greedy requests until asked to stop.
//!
//! The LAN API server (`tools/serve/server.py`) tokenises and speaks HTTP; this
//! process owns the GPU and streams tokens. One JSON object per line on stdin,
//! responses on stdout, logs on stderr:
//!
//!   in : {"id":1,"ids":[...],"max_new":128,"stop":[248046]}
//!   out: {"ready":true,...}                      once, after load
//!   out: {"id":1,"token":123}                    one per committed token
//!   out: {"id":1,"done":true,"tokens":[...],...} final
//!   out: {"id":1,"error":"..."}
//!
//! Greedy only: the engine has no sampler. With `--mtp K` the MTP block drafts K
//! tokens per cycle and the trunk verifies them, which is bit-identical to plain
//! greedy (see xf-run gen).

use std::io::{self, BufRead, Write};
use std::path::Path;
use std::time::Instant;

use serde_json::{json, Value};
use xeflash_core::{Error, Result};
use xeflash_model::Container;
use xeflash_runtime::engine::Engine;
use xeflash_runtime::Device;

/// Tokens per pass; a pass holds at most 16.
const MAX_PASS: usize = 16;
/// Draft tokens per speculative cycle (16 rows hold `next` plus 15 drafts).
const MAX_DRAFT: usize = 15;

struct Opts {
    model: String,
    ctx: usize,
    k: usize,
}

fn parse_args() -> Result<Opts> {
    let args: Vec<String> = std::env::args().skip(1).collect();
    let opt = |key: &str| args.iter().position(|a| a == key).and_then(|i| args.get(i + 1)).cloned();
    let usage = "usage: xf-serve <model.xfm> [--ctx N] [--mtp K]";
    let model = args.first().cloned().ok_or_else(|| Error::Invalid(usage.into()))?;
    if model.starts_with('-') {
        return Err(Error::Invalid(usage.into()));
    }
    let ctx = opt("--ctx").map_or(Ok(8192), |v| v.parse().map_err(|_| Error::Invalid("bad --ctx".into())))?;
    let k = opt("--mtp").map_or(Ok(6), |v| v.parse().map_err(|_| Error::Invalid("bad --mtp".into())))?;
    if ctx == 0 {
        return Err(Error::Invalid("--ctx must be positive".into()));
    }
    Ok(Opts { model, ctx, k: k.min(MAX_DRAFT) })
}

/// Compile every kernel shape before the first real request, as xf-run does.
fn warmup(e: &mut Engine, dev: &Device, k: usize) -> Result<()> {
    for m in [1usize, 2, MAX_PASS] {
        let ids = vec![1u32; m];
        e.forward(&ids, None)?;
        e.commit(0)?;
        if k > 0 && e.has_mtp() {
            e.mtp_pass(&ids, 0, Some(0), None)?;
        }
    }
    dev.wait()?;
    e.reset()?;
    Ok(())
}

struct Stats {
    tokens: Vec<u32>,
    n_prompt: usize,
    prefill_s: f64,
    decode_s: f64,
    passes: usize,
}

/// Prefill `prompt`, then decode up to `max_new` tokens, streaming each to `out`.
/// Stops early on any id in `stop`; the stop token itself is included.
fn generate(
    e: &mut Engine,
    dev: &Device,
    prompt: &[u32],
    max_new: usize,
    k: usize,
    stop: &[u32],
    id: u64,
    out: &mut impl Write,
) -> Result<Stats> {
    e.reset()?;
    let spec = k > 0 && e.has_mtp();
    let t0 = Instant::now();
    if spec {
        e.mtp_pass(&prompt[..1], 0, None, None)?; // MTP entry of the first token
    }
    let mut next = 0u32;
    let mut fill: Vec<u32> = Vec::new();
    let nchunks = prompt.len().div_ceil(MAX_PASS);
    for (ci, c) in prompt.chunks(MAX_PASS).enumerate() {
        next = e.forward(c, None)?.last().unwrap().0;
        e.commit(c.len())?;
        let start = ci * MAX_PASS;
        fill = (0..c.len()).map(|i| *prompt.get(start + i + 1).unwrap_or(&next)).collect();
        if spec && ci + 1 < nchunks {
            e.spec_draft(&fill, next, 1, None)?; // MTP cache rows of this chunk
        }
    }
    dev.wait()?;
    let prefill_s = t0.elapsed().as_secs_f64();

    let mut tokens: Vec<u32> = Vec::with_capacity(max_new);
    let mut passes = 0usize;
    let mut stop_hit = false;
    let t1 = Instant::now();
    while tokens.len() < max_new && !stop_hit {
        if spec {
            // One submission: draft K tokens on the device, verify with the trunk.
            let (drafts, g) = e.spec_cycle(&fill, next, k)?;
            let mut n = 1;
            while n < drafts.len() && g[n - 1].0 == drafts[n] {
                n += 1;
            }
            e.commit(n)?;
            for &t in &drafts[..n] {
                tokens.push(t);
                writeln!(out, "{}", json!({ "id": id, "token": t }))?;
                out.flush()?;
                if stop.contains(&t) {
                    stop_hit = true;
                    break;
                }
            }
            next = g[n - 1].0;
            fill = (0..n).map(|i| if i + 1 < n { drafts[i + 1] } else { next }).collect();
        } else {
            let g = e.forward(&[next], None)?;
            e.commit(1)?;
            tokens.push(next);
            writeln!(out, "{}", json!({ "id": id, "token": next }))?;
            out.flush()?;
            if stop.contains(&next) {
                stop_hit = true;
            }
            next = g[0].0;
        }
        passes += 1;
    }
    dev.wait()?;
    let decode_s = t1.elapsed().as_secs_f64();
    Ok(Stats { tokens, n_prompt: prompt.len(), prefill_s, decode_s, passes })
}

fn run() -> Result<()> {
    let o = parse_args()?;
    let dev = Device::open()?;
    let xfm = Container::open(Path::new(&o.model))?;
    let mut e = Engine::load_with_mtp(&dev, &xfm, None, o.ctx)?;
    let mut k = o.k;
    if k > 0 && !e.has_mtp() {
        eprintln!("xf-serve: container has no usable MTP block; greedy only");
        k = 0;
    }
    warmup(&mut e, &dev, k)?;

    let mut stdout = io::stdout().lock();
    writeln!(
        stdout,
        "{}",
        json!({"ready": true, "model": o.model, "ctx": o.ctx, "mtp": k, "has_mtp": e.has_mtp()})
    )?;
    stdout.flush()?;
    eprintln!("xf-serve: ready (ctx {}, mtp {})", o.ctx, k);

    let stdin = io::stdin();
    for line in stdin.lock().lines() {
        let line = line?;
        if line.trim().is_empty() {
            continue;
        }
        let req: Value = match serde_json::from_str(&line) {
            Ok(v) => v,
            Err(err) => {
                writeln!(stdout, "{}", json!({"error": format!("bad json: {err}")}))?;
                stdout.flush()?;
                continue;
            }
        };
        let id = req.get("id").and_then(Value::as_u64).unwrap_or(0);
        let result = (|| -> Result<Stats> {
            let ids: Vec<u32> = req
                .get("ids")
                .and_then(Value::as_array)
                .ok_or_else(|| Error::Invalid("missing ids".into()))?
                .iter()
                .map(|v| v.as_u64().map(|x| x as u32).ok_or_else(|| Error::Invalid("bad token id".into())))
                .collect::<Result<Vec<_>>>()?;
            if ids.is_empty() {
                return Err(Error::Invalid("empty prompt".into()));
            }
            if ids.len() >= o.ctx {
                return Err(Error::Invalid(format!("prompt {} tokens exceeds context {}", ids.len(), o.ctx)));
            }
            let max_new = req.get("max_new").and_then(Value::as_u64).unwrap_or(128) as usize;
            // Leave room for a speculative pass (next + K drafts).
            let room = o.ctx.saturating_sub(ids.len()).saturating_sub(k + 1);
            let max_new = max_new.min(room);
            let stop: Vec<u32> = req
                .get("stop")
                .and_then(Value::as_array)
                .map(|a| a.iter().filter_map(|v| v.as_u64().map(|x| x as u32)).collect())
                .unwrap_or_default();
            generate(&mut e, &dev, &ids, max_new, k, &stop, id, &mut stdout)
        })();
        match result {
            Ok(s) => {
                let n_new = s.tokens.len();
                let prefill_tok_s = if s.prefill_s > 0.0 { s.n_prompt as f64 / s.prefill_s } else { 0.0 };
                let decode_tok_s = if s.decode_s > 0.0 { n_new as f64 / s.decode_s } else { 0.0 };
                let done = json!({
                    "id": id,
                    "done": true,
                    "tokens": s.tokens,
                    "n_prompt": s.n_prompt,
                    "n_new": n_new,
                    "passes": s.passes,
                    "prefill_ms": s.prefill_s * 1e3,
                    "decode_ms": s.decode_s * 1e3,
                    "prefill_tok_s": prefill_tok_s,
                    "decode_tok_s": decode_tok_s,
                });
                writeln!(stdout, "{done}")?;
            }
            Err(err) => {
                let _ = e.reset();
                writeln!(stdout, "{}", json!({"id": id, "error": err.to_string()}))?;
            }
        }
        stdout.flush()?;
    }
    Ok(())
}

fn main() {
    if let Err(e) = run() {
        eprintln!("xf-serve: {e}");
        std::process::exit(1);
    }
}
