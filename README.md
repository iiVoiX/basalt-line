# basalt-line

**B-Line's Intel Arc inference engine, driven by Basalt's console — tuned for 16 GB Arc cards (Pro B50).**

`basalt-line` combines two projects into one stack:

- **[B-Line](https://github.com/nxtlvlyt/b-line)** — a C++20/SYCL/XMX LLM inference engine for Intel Arc
  GPUs, built on [Niluthon's Xenithium](https://github.com/Niluthon/xenithium). Headless,
  OpenAI-compatible server (`xenithium-server`) plus CLI tooling.
- **[Basalt](https://github.com/jesdga95/basalt)** — a dependency-free vanilla-JS web console for
  local inference: streaming chat, request inspector, slot and VRAM controls.

The goal is **not** a reskin of B-Line's own dashboard. B-Line's UI is gone; instead, Basalt's
frontend — UI *and* functions — is served verbatim by a small Python adapter on top of B-Line's
backend, so the whole stack keeps B-Line's engine performance and Intel Arc support while presenting
the console Basalt was built to provide.

## How it fits together

```
Browser
  │   Basalt console (static assets, verbatim copy of jesdga95/basalt)
  ▼
scripts/bline-router.py     one port: serves the console + /api-monitor, handles auth
  ▼
scripts/bline_basalt.py     adapter: Basalt's API  ⇄  OpenAI-compatible calls
  ▼
xenithium-server            B-Line engine (SYCL/XMX on Intel Arc), e.g. Qwen4-35B-A3B
```

Both pieces live in B-Line's `scripts/` directory: the adapter (`bline_basalt.py`, class
`BasaltConsole`) and the copied frontend (`ui-basalt/`). The router replaces B-Line's old UI
entirely — start it with `scripts/bline-router.py`, open the console on the same port.

## Qwen4 on 16 GB cards (the B50 work)

Qwen4-35B-A3B int4 does not fit wholly into 16 GB of VRAM. The supported route is the
**smallcard** path, documented in B-Line's `docs/SMALLCARD.md`:

- **Hot/cold expert split** — the hottest ~6,300 experts stay on the card, the rest are pinned in
  host RAM and read over PCIe (`XEN_MOE_CPU=auto`). Entry point:
  `SMALL=16 scripts/b70/serve-smallcard.sh` (Pro B50 class; `SMALL=12` for B580-class cards).
- **DFlash2 drafter** — speculative decoding (~3× accepted tokens per step), auto-located from the
  two folder conventions in the wild.
- **Hot-rank seeding** — a recorded expert ranking ships with the repo, so the *second* start
  already places experts by measured route counts (~85/104 → ~152/215 tok/s chat/code on the
  reference 16 GB-class run).
- **WSL2 support** — under WSL2 the engine cannot read the card's free memory; it estimates it
  from the card's Level Zero total less `XEN_WSL_VRAM_MARGIN_GIB` (`docs/wsl.md`).
  `serve-smallcard.sh` sets a 0.5 GiB margin and an idle keep-alive under WSL2, and drops to
  low-RAM mode (`XEN_PLE_RESIDENT=0`, 3 GiB prefix cache) when the VM has less than ~30 GiB
  available.
- **`scripts/smallcard-budget.py --wsl`** — host-only arithmetic for the fit: ~6,319 hot experts
  native vs ~4,664 (1.0 GiB margin) / ~4,995 (0.5 GiB margin) under WSL2, of 10,240 total.
- **`scripts/bline-setup.py`** — detects a B50/B580 (natively or under WSL2) and prints a NOTE in
  the execution plan pointing at this path; it is never picked or started automatically.

Speed figures are calibrated from one capped B70 run and remain estimates until measured on real
B50 hardware; the tuning knobs (`XEN_MOE_CPU_THREADS`, `XEN_WSL_VRAM_MARGIN_GIB`, `XEN_CONTEXT`,
`XEN_PREFILL_CHUNK`, `XEN_PLE_RESIDENT`, `XEN_WSL_KEEPALIVE_S`) and a bench procedure are
described in `docs/SMALLCARD.md`.

## Status

- **Basalt console over B-Line**: verified end-to-end in a real browser against a stub engine
  (chat streaming, monitors, controls).
- **B50 tuning**: implemented and host-side verified (syntax, budget arithmetic, isolated
  behavior tests); GPU-side numbers await measurement on a real Arc Pro B50.
- **This repository**: the project README and workspace documentation. The code itself lives in
  the B-Line checkout (adapter + tuning changes) and the unmodified Basalt upstream.

## Credits & licenses

- **B-Line** — nxtlvlyt, Apache-2.0. Built on **Xenithium** by Niluthon.
- **Basalt** — jesdga95; the console frontend is used verbatim, unmodified.
- **Xe Serve** — SergioB, Apache-2.0; the idea of running Qwen4 on 10–16 GB cards by keeping most
  experts in host RAM comes from there.
- **DFlash2** — the drafter model used for speculative decoding.