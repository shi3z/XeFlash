# XeFlash

An LLM inference engine for Qwen3.8-27B built for one GPU: the Intel Arc Pro
B60 (Xe2, 24 GB). Rust host, C++20 SYCL/ESIMD kernels.

XeFlash is a reconstruction of [YASAKANI](https://github.com/yasakani-dev/yasakani)
for the Intel Xe architecture: it starts from the YASAKANI engine and rebuilds
it around what the Xe2 GPU does well. It follows YASAKANI's licence (Apache
License 2.0); see `LICENSE` and `NOTICE`.

The engine is designed around a property of the Xe2 systolic array: `dpas`
consumes packed 4-bit and 2-bit integer operands directly. Weights are stored
in the order DPAS reads them, so decoding a token is a memory stream feeding
XMX with no unpacking, no table lookups and no shared local memory.

**Status.** The whole model runs on the B60 and is verified against the
official layer code. Greedy decode, mean of four benchmark prompts, output and
state identical in every mode: 22.4 tok/s without speculation; 61.8 tok/s with
the checkpoint's own MTP block as drafter; 86.6 tok/s with YASAKANI's bdraft2
drafter attached through an optional experimental backend (level with the
YASAKANI engine's reported 86.3 on the same card, not above it).
With the shared-K/V attention (PERFORMANCE.md Part E) the 8K-context decode with bdraft2 is 53 tok/s
(35 before) and 30K fits at 31.5 tok/s; 60K does not fit in 24 GB with an FP32 KV cache. 16.3 GiB
resident with an 8192-token cache, 19.1 GiB with both drafters. Fidelity to
the original model (KL 0.069 on a held-out chat) is not yet at YASAKANI's
published level. No tokenizer in Rust, no sampling other than greedy. An
OpenAI-compatible HTTP API is served by `tools/serve` — see
[HTTP API](#http-api). See `docs/PERFORMANCE.md` first.

## Layout

```
crates/xeflash-core      errors, weight formats, small utilities
crates/xeflash-runtime   safe wrapper over the kernel library (device, RAII buffers, GEMM)
crates/xeflash-quant     XMX tile packing, quantiser
crates/xeflash-model     safetensors reader, .xfm container
kernels/                 libxfk.so: C ABI runtime + ESIMD kernels; probe/ holds the DPAS experiments
tools/benchmark          xf-bench     GEMM benchmark with CPU cross-check
tools/convert            xf-convert   inspect / analyze / convert / verify
tools/validation         xf-validate  converted weights on the GPU vs the original; isa_report.py
tools/serve              xf-serve     OpenAI-compatible HTTP API (server.py + engine; see HTTP API below)
scripts/b60run           run a command on the B60 under the machine-wide GPU lock
docs/                    ARCHITECTURE, QUANTIZATION, PERFORMANCE, EXPERIMENTS
benchmarks/results/      raw outputs behind every number in the docs
```

## Build

Needs the oneAPI DPC++ compiler (`icpx`, tested with 2026.2) and Rust 1.85+
(2024 edition). `cargo build` runs `kernels/build.sh`, which finds `icpx` on
`PATH` or sources `/opt/intel/oneapi/setvars.sh`.

```sh
cargo build --release
cargo test --release
```

## Run

Everything that touches the GPU goes through `scripts/b60run`. It sets up the
runtime library path and holds `/tmp/b60.lock` for the duration, so two jobs
never share the card.

```sh
# GEMM benchmark (add --quick, --shape gate|down|qkv, --format s4|s3|s2|s8|bf16)
scripts/b60run target/release/xf-bench --json benchmarks/results/run.json

# inspect and convert the original checkpoint (CPU only)
target/release/xf-convert inspect  /path/to/Qwen3.8-27B
target/release/xf-convert convert  /path/to/Qwen3.8-27B model-s4.xfm
target/release/xf-convert verify   /path/to/Qwen3.8-27B model-s4.xfm

# converted matrices on the GPU against the original weights
scripts/b60run target/release/xf-validate gemm /path/to/Qwen3.8-27B model-s4.xfm layers.3.

# calibrated conversion and a run
python tools/validation/calib_stats.py /path/to/Qwen3.8-27B benchmarks/calib/chats.json stats/
target/release/xf-convert convert /path/to/Qwen3.8-27B model.xfm --stats stats/ --merge
python tools/validation/make_ids.py /path/to/Qwen3.8-27B benchmarks/prompts
scripts/b60run target/release/xf-run mem model.xfm
scripts/b60run target/release/xf-run gen model.xfm benchmarks/prompts/explain.json 512 --mtp 0,6

# draft sources compared on the same main model (needs ~/yasakani-src and its model files)
cargo build --release --features xf-run/bdraft2
scripts/b60run timeout 360 target/release/xf-run cmp model.xfm benchmarks/prompts/code.json 512 --block 0 \\
  --sketch /path/to/head_sketch_dir --bdraft main.yskn,bdraft2_k8.yskn

# ISA dump and summary
NEO_CACHE_PERSISTENT=0 SYCL_CACHE_PERSISTENT=0 IGC_ShaderDumpEnable=1 IGC_DumpToCustomDir=$PWD/isa/ \
  scripts/b60run target/release/xf-bench --quick --format s4
tools/validation/isa_report.py isa/
```

Keep GPU runs short or wrap them in `timeout`: the lock is shared, and a
stuck kernel holds it until the process is killed.

Benchmark on an idle host: a CPU-heavy job starves the submitting thread and
inflates kernel times.

## HTTP API

An OpenAI-compatible HTTP API, served by `tools/serve`: one `xf-serve`
engine resident on the GPU, with `server.py` rendering the Qwen3.8 chat
template, tokenising, and proxying. There is no authentication — bind to a
trusted interface only.

```sh
python3 tools/serve/server.py --model /path/to/model.xfm \
    --tokenizer /path/to/tokenizer.json --host 127.0.0.1 --port 8080
```

Build the engine first (`cargo build --release -p xf-serve`), and give the
environment the kernels need: `LD_LIBRARY_PATH` pointing at `build/`
(with `libxfk.so`), the oneAPI environment (`icpx` on `PATH` or source
`/opt/intel/oneapi/setvars.sh`), `ONEAPI_DEVICE_SELECTOR` and
`ZES_ENABLE_SYSMAN`, and the machine-wide GPU lock (`scripts/b60run`) for
the server's lifetime. `server.py` accepts `--model`, `--engine`
(default `target/release/xf-serve`), `--tokenizer`, `--host`, `--port`,
`--ctx` (default 8192), `--mtp` (default 6) and `--model-id`, each also
via the `MODEL`, `TOKENIZER`, `HOST`, `PORT`, `CTX`, `MTP` and
`MODEL_ID` environment variables. On this machine a local, uncommitted
`run.sh` wraps all of that — build, venv, lock, model paths — which is
deliberately kept out of the repo.

| Method | Path | Request | What it does |
| --- | --- | --- | --- |
| GET | `/health` | — | `{"status": "ok", "model": ..., "context": ...}` (also `/` and `/healthz`) |
| GET | `/v1/models` | — | OpenAI model list (one model) |
| POST | `/v1/chat/completions` | `{"messages": [...], "max_tokens": N, "stream": bool, "stop": [...], "enable_thinking": bool}` | Chat completions; messages render through the Qwen3.8 chat template (thinking off by default) |
| POST | `/v1/completions` | `{"prompt": "..." \| [token ids], "max_tokens": N, "stream": bool, "stop": [...]}` | Text completions; `prompt` is a string or a list of token ids |
| POST | `/generate` | `{"prompt": "...", "max_new_tokens": N}` | Raw text, token ids and counts back |

With `"stream": true`, both POST endpoints speak server-sent events:
`chat.completion.chunk` or `text_completion` chunks, then `data: [DONE]`.

- Greedy only: `temperature` and `top_p` are accepted but ignored.
- With `--mtp K`, the checkpoint's MTP block drafts K tokens per cycle and the
  trunk verifies them — bit-identical to plain greedy.
- Responses carry `usage` (prompt / completion / total tokens) and a
  `xeflash` timing block (`prefill_ms`, `decode_ms`, `prefill_tok_s`,
  `decode_tok_s`, `passes`). `/generate` returns the same timing at the top
  level plus the raw tokens.
- New tokens are capped at 4096; a prompt that leaves less than 16 tokens of
  room in `--ctx` (default 8192) is rejected.
- Unknown paths return 404; malformed JSON returns 400; engine or template
  failures return 500 with `{"error": {"message": ...}}`.

## Licence

Apache License 2.0, the same as YASAKANI, on which this project is based.
`NOTICE` says what derives from YASAKANI and how model files are treated.
