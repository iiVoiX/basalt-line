<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/basalt-line-logo-dark.svg">
    <img src="assets/basalt-line-logo.svg" alt="basalt-line" width="480">
  </picture>
</p>

<h3 align="center">B-Line's Intel Arc inference engine, driven by Basalt's console —<br>hot/cold-tuned for 16 GB Arc cards (Pro B50).</h3>

<p align="center">
  <a href="https://github.com/nxtlvlyt/b-line"><img src="https://img.shields.io/badge/engine-b--line-16a34a?style=flat-square&logo=github&logoColor=white" alt="B-Line engine"></a>
  <a href="https://github.com/jesdga95/basalt"><img src="https://img.shields.io/badge/console-basalt-8b5cf6?style=flat-square&logo=github&logoColor=white" alt="Basalt console"></a>
  <a href="https://github.com/Niluthon/xenithium"><img src="https://img.shields.io/badge/built%20on-Xenithium-64748b?style=flat-square" alt="Built on Xenithium"></a>
  <img src="https://img.shields.io/badge/GPU-Intel%20Arc%20Pro%20B50-0071c5?style=flat-square&logo=intel&logoColor=white" alt="Intel Arc Pro B50">
  <img src="https://img.shields.io/badge/model-Qwen4--35B--A3B%20int4-f59e0b?style=flat-square" alt="Qwen4-35B-A3B int4">
  <img src="https://img.shields.io/badge/platform-Linux-fab008?style=flat-square&logo=linux&logoColor=white" alt="Linux only">
</p>

<p align="center">
  <a href="#what-this-is">What this is</a> ·
  <a href="#how-it-fits-together">Architecture</a> ·
  <a href="#quick-start">Quick start</a> ·
  <a href="#migrating-from-b-line">Migration</a> ·
  <a href="#qwen4-on-16-gb-cards">B50 tuning</a> ·
  <a href="#muse-glimmer-15">Muse Glimmer</a> ·
  <a href="#status">Status</a> ·
  <a href="#credits--licenses">Credits</a>
</p>

---

## What this is

Two projects, one stack:

- **[B-Line](https://github.com/nxtlvlyt/b-line)** — a C++20/SYCL/XMX LLM inference engine for
  Intel Arc GPUs, built on [Niluthon's Xenithium](https://github.com/Niluthon/xenithium). Headless,
  OpenAI-compatible server (`xenithium-server`) plus CLI tooling.
- **[Basalt](https://github.com/jesdga95/basalt)** — a dependency-free vanilla-JS web console for
  local inference: streaming chat, request inspector, slot and VRAM controls.

The goal is **not a reskin**. B-Line's own dashboard is gone; instead, **Basalt's frontend — UI
*and* functions — is served verbatim** by a small Python adapter on top of B-Line's backend. You
keep B-Line's engine performance and Intel Arc support, and get the console Basalt was built to
provide, in front of it.

> **Linux only.** This stack targets native Linux — the engine (SYCL/XMX), the router and every
> script are POSIX. There is no Windows build.

---

## How it fits together

```mermaid
flowchart LR
    browser(["🖥️ Browser<br/>Basalt console"]) -->|"HTTP · one port"| router["scripts/bline-router.py<br/>static assets · /api-monitor · auth"]
    router --> adapter["scripts/bline_basalt.py<br/>Basalt API ⇄ OpenAI"]
    adapter --> engine["xenithium-server<br/>B-Line engine · SYCL / XMX"]
    engine --> gpu[("Intel Arc Pro B50<br/>Qwen4-35B-A3B int4")]
```

| Piece | What it does |
|---|---|
| `scripts/ui-basalt/` | verbatim copy of Basalt's web console (`serve/web/`), unmodified |
| `scripts/bline_basalt.py` | the adapter: translates Basalt's API into OpenAI-compatible calls (class `BasaltConsole`) |
| `scripts/bline-router.py` | one port: serves the console **and** the adapter, `/api-monitor`, auth; replaces B-Line's old UI entirely |
| `xenithium-server` | B-Line's engine — SYCL/XMX on Intel Arc, OpenAI-compatible |

---

## Quick start

**One command (recommended)** — starts the engine *and* the Basalt console as
background processes, so you can close SSH afterwards and both keep running:

```bash
scripts/bline-stack.sh start     # engine :8097 + Basalt console :8098, daemonized
scripts/bline-stack.sh status    # are they up?
scripts/bline-stack.sh logs      # follow both logs
scripts/bline-stack.sh stop
```

Logs and pid files land in `.stack/`. Every knob — bind address, ports, served
model name, card class, API key — is an environment variable; the script header
lists them all (`HOST`, `ENGINE_PORT`, `UI_PORT`, `SERVED_NAME`, `SMALL`,
`KEY_FILE`).

**By hand**, the same two processes:

```bash
# 1) engine on a 16 GB card (Pro B50 class; SMALL=12 for B580-class cards)
SMALL=16 scripts/b70/serve-smallcard.sh

# 2) Basalt console in front of it — it serves the UI on the port it prints
python3 scripts/bline-router.py        # Linux only
```

The router *is* the UI: one port serves the Basalt console, the adapter and the
monitor API — there is no separate web-server step.

Curious how many experts fit on your card? The budget is host-only arithmetic — no GPU needed:

```bash
python3 scripts/smallcard-budget.py         # host-only arithmetic, no GPU needed
```

---

## Migrating from B-Line

Already running `nxtlvlyt/b-line`? The tree is the same — this repository is B-Line v1.5.12 plus
the console and the tuning. What changes day-to-day:

| Before (b-line) | Now (basalt-line) |
|---|---|
| B-Line's own web UI | `python3 scripts/bline-router.py` — the Basalt console on one port; the old `/ui` is retired (`/ui*` returns 404) |
| Starting the server by hand on a 16 GB card | `SMALL=16 scripts/b70/serve-smallcard.sh` — the `small16` preset |
| Hand-tuned `models/<id>.env` | Start from `models/presets/qwen4-35b-a3b-small16.env`; `scripts/smallcard-budget.py` tells you what fits |
| `scripts/bline-setup.py` | Same script, plus a NOTE in the plan when it spots a 12–16 GB Arc card |

Nothing else changes: `models/` (weights, your own per-model `.env` files), the CLI tooling and
the OpenAI-compatible API all keep working — the adapter speaks OpenAI to the engine, so existing
scripts and clients are unaffected. The recorded expert ranking (`models/hot-rank/`) ships with
the repo, so the second start is already seeded.

---

## Qwen4 on 16 GB cards

Qwen4-35B-A3B int4 does not fit wholly into 16 GB of VRAM. The supported route is the
**smallcard** path (B-Line's `docs/SMALLCARD.md`): the hottest experts live on the card, the rest
are pinned in host RAM and read over PCIe. What makes it fast on a 16 GB card:

<details>
<summary><b>Hot / cold expert split</b> · <code>XEN_MOE_CPU=auto</code> — the hottest ~6,300 of 10,240 experts on the card, the rest pinned in host RAM</summary>

<br>

Entry point: `SMALL=16 scripts/b70/serve-smallcard.sh`. The hot set follows the traffic; the cold
experts' share is computed by the CPU when it helps. `scripts/bline-setup.py` detects a B50/B580
and prints a NOTE pointing at this path — it is never picked or started automatically.
</details>

<details>
<summary><b>DFlash2 drafter</b> · speculative decoding — <code>1.01 → 3.59</code> accepted tokens per step, roughly <b>3×</b></summary>

<br>

`XEN_DRAFTER=1` with the drafter auto-located from the two folder conventions in the wild
(`~/models-qwen4/…`, `~/models-src/…`). Costs ~0.33 GiB of VRAM — worth ~330 hot experts back.
</details>

<details>
<summary><b>Hot-rank seeding</b> — the <i>second</i> start already places experts by measured route counts</summary>

<br>

A recorded expert ranking ships with the repo: ~<code>85/104 → ~152/215 tok/s</code> chat/code on
the reference 16 GB-class run.
</details>

<details>
<summary><b>The fit</b> · ~6,300 of 10,240 hot experts on the card — <code>scripts/smallcard-budget.py</code></summary>

<br>

On native Linux the card keeps about **6,319** hot experts (62 % of 10,240); the cold remainder is
pinned in host RAM (~5.9 GiB). <code>scripts/smallcard-budget.py</code> recomputes this for your
exact machine — host-only arithmetic, no GPU needed.
</details>

<details>
<summary><b>The knobs</b> · everything <code>serve-smallcard.sh</code> writes into the env file</summary>

<br>

| Knob | Value | What it buys |
|---|---|---|
| `XEN_CONTEXT` | `131072` | 128K context; every GiB more is ~660 hot experts less |
| `XEN_KV` | `int8-v4` | KV pool 1.1 GiB (int8 keys, int4 values) |
| `XEN_RESERVE` | `0.75` | VRAM headroom floor (OUT_OF_RESOURCES below ~100 MiB) |
| `XEN_PREFILL_CHUNK` | `1024` | the 4,096 default costs 1.6 GiB more scratch |
| `XEN_MOE_CPU_THREADS` | auto (cores − 2, floor 6) | PCIe read threads for the cold experts |
| `XEN_PLE_RESIDENT` | `1`, `0` under ~30 GiB RAM | the 21.1 GB engram table stays resident in RAM |
| `XEN_DRAFTER` / `XEN_DRAFTER_MODEL` | on / DFlash2 | speculative decoding (~3×) |

</details>

> [!NOTE]
> Speed figures are calibrated from one capped B70 run and remain **estimates** until measured on
> real B50 hardware. The bench procedure (`scripts/b70/bench.sh`, one knob at a time, correctness
> gate against `XEN_MOE_CPU=off`) is described in `docs/SMALLCARD.md`.

---

## Muse Glimmer 1.5

This stack also serves **Muse Glimmer 1.5** (Meta Superintelligence Labs, 30B dense, Apache-2.0;
no weights are distributed here). The full guide — the official INT4 QAT `g256` fast path, TP1/2/4
multi-card, rotated int4 KV, vision, DFlash speculative drafting, and the verified benchmarks
(up to ~390 tok/s decode on 4× B70) — lives in [docs/muse-gpu-preview.md](docs/muse-gpu-preview.md).

> [!IMPORTANT]
> **Not a drop-in for the 16 GB B50.** Muse Glimmer is *dense* — unlike the Qwen4 MoE it has no
> cold experts to push into host RAM. Its INT4 weights alone need ~14.4 GB of VRAM; with KV cache
> and activations a 16 GB card has no room. The supported GPU path targets 32 GB B70-class cards
> (single or multi-card); on a B50, the Qwen4 smallcard route above remains the fit.

Switching over is a model swap behind the same API: router, console and monitor are
model-agnostic. Point the engine at a Muse checkpoint following the launch examples in the guide,
and the Basalt console keeps working unchanged — same OpenAI-compatible endpoint, same UI.

---

## Status

- **Basalt console over B-Line** — ✅ verified end-to-end in a real browser against a stub engine
  (chat streaming, monitors, controls).
- **B50 tuning** — implemented and host-side verified (syntax, budget arithmetic, isolated
  behavior tests); 🔬 GPU-side numbers await measurement on a real Arc Pro B50.
- **Platform** — Linux only, by construction: CI runs on `ubuntu-latest`, all scripts are
  POSIX, no Windows-specific file exists in this repository.
- **This repository** — the full stack: a snapshot of [B-Line](https://github.com/nxtlvlyt/b-line)
  v1.5.12 (Apache-2.0, upstream `8ae57c1`) with the Basalt console adapter and the B50 tuning on
  top. The console frontend is a verbatim copy of [Basalt](https://github.com/jesdga95/basalt).

---

## Credits & licenses

| Project | Credit |
|---|---|
| [B-Line](https://github.com/nxtlvlyt/b-line) | nxtlvlyt, Apache-2.0 — the Intel Arc engine |
| [Xenithium](https://github.com/Niluthon/xenithium) | Niluthon — what B-Line is built on |
| [Basalt](https://github.com/jesdga95/basalt) | jesdga95 — the console frontend, used verbatim, unmodified |
| Xe Serve | SergioB, Apache-2.0 — the idea of running Qwen4 on 10–16 GB cards by keeping most experts in host RAM |
| DFlash2 | the drafter model used for speculative decoding |