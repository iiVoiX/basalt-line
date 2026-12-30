#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 nxtlvltech. B-Line, built on Niluthon's Xenithium; Apache-2.0 (see LICENSE, NOTICE).
#
# bline_basalt_state.py - Basalt console: state-frame enrichment plus the two POST endpoints
# that complete the Monitor tab (pricing, totals-reset). Standard library only, Python 3.8+.
# Loaded via importlib.util rooted at this file's directory (like bline_basalt.py / bline_ui_lib.py):
# it is NOT a package and imports nothing relatively. The one sibling it needs, bline_settings.py,
# is loaded the same way from this directory.
#
#   StateEnricher(console, sec)
#     enrich(frame)                 Complete the dict built by BasaltConsole.build_frame() in place,
#                                  before serialization. Never raises; robust to any frame shape.
#     handle(h, path, query, body)  POST /api/pricing and POST /api/totals-reset. Returns the HTTP
#                                  status it sent, or None when the path is not ours (the caller
#                                  falls through to its own 404). handle() NEVER raises: any
#                                  exception becomes a 500 through h._err().
#
# Field names follow the frontend (scripts/ui-basalt/*.js), which is the final contract:
#   * models[].basalt.kv / .slots are template-interpolated raw by topbar.js, so they must be
#     STRINGS ("12.3k / 32k tok", "3 / 8") - the objects build_frame sends render as
#     "[object Object]" there.
#   * hardware.gpus[] uses the Monitor panel's names: index/util/power/power_limit/temp/
#     mem_used/mem_total/sm_clock. mem_* are in BYTES because console-kit.js gib() divides by
#     1024^3. ram_bw_gbs is intentionally omitted (the frontend marks it PENDING).
#     hardware.disk_read_mb is always a number (drawHw renders it unconditionally-guarded, but
#     the spec requires a number: delta of /proc/diskstats, else 0).
#   * totals: drawTotals() draws only when requests is a nonzero number; "written" is rendered
#     as the OUTPUT figure (i18n totals.line); reused/prompt_ms/decode_ms degrade to "-" when
#     null; cost_usd shows only when > 0. The cache-aware cost formula mirrors the dialog's
#     pricePreview(): (prompt-reused)*write + reused*hit + written*output, per million, with
#     write/hit defaulting to the input price.
#   * build.version from the repo's VERSION file (fallback "b-line"); build.commit from
#     bline_settings.current_commit(), cached for the process lifetime.
#   * config_restart from bline_settings.check_stale_settings()["stale"], recomputed at most
#     every RESTART_TTL_S seconds.

import collections
import importlib.util
import json
import os
import re
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)                 # the checkout root (scripts/..): VERSION, models/, docs/

HIST_LEN = 240          # mirrors bline_basalt.HIST_LEN (the history deques' maxlen)
DISK_HIST_LEN = 60      # sparkline samples kept for hardware.disk_hist
RESTART_TTL_S = 5.0     # config_restart staleness recheck interval
GIB = 1024 ** 3

PRICE_FIELDS = ("cost_input_per_million", "cost_output_per_million",
                "cost_cache_write_per_million", "cost_cache_hit_per_million")

# Whole-disk names in /proc/diskstats (partitions and device-mapper rows would double count).
_DISKDEV_RE = re.compile(r"^(?:sd[a-z]+|hd[a-z]+|vd[a-z]+|xvd[a-z]+|nvme\d+n\d+|mmcblk\d+)$")

_MAX_MODEL_LEN = 128     # model-name keys in _baselines / pricing.json are length-capped
_MAX_KEYED_ENTRIES = 64  # at most this many model keys kept; oldest evicted first


def _model_key(model):
    """A bounded model key: stripped and length-capped, or None when empty/not a string."""
    if not isinstance(model, str):
        return None
    m = model.strip()
    return m[:_MAX_MODEL_LEN] if m else None


def _cap_keyed(d, protect=None):
    """Evict the oldest keys of dict d until it holds at most _MAX_KEYED_ENTRIES; protect is kept."""
    while len(d) > _MAX_KEYED_ENTRIES:
        old = next(iter(d), None)
        if old is None or old == protect:
            break
        d.pop(old)


def _load_settings():
    """bline_settings.py from this script's own directory, via importlib.util (same rooting as
    the router's sibling loads). None when it is not installed or fails to load - every caller
    degrades without it."""
    try:
        path = os.path.join(HERE, "bline_settings.py")
        spec = importlib.util.spec_from_file_location("bline_settings", path)
        if spec is None or spec.loader is None:
            return None
        module = importlib.util.module_from_spec(spec)
        sys.modules["bline_settings"] = module
        spec.loader.exec_module(module)
        return module
    except Exception:
        return None


def _num(v):
    """A finite float, else None. Booleans are never numbers here."""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        f = float(v)
        if f != f or f in (float("inf"), float("-inf")):
            return None
        return f
    return None


def _as_int(v):
    n = _num(v)
    return int(n) if n is not None else None


def _fmt_tok(n):
    """12345 -> "12.3k"; 950 -> "950"; None -> "0" (the topbar fact-line abbreviation)."""
    if n is None:
        return "0"
    n = float(n)
    if n >= 1000.0:
        return "%.1fk" % (n / 1000.0)
    return str(int(n))


def _kv_str(used, cap):
    if used is None and cap is None:
        return ""                       # falsy: the topbar hides the fact instead of guessing
    return "%s / %s tok" % (_fmt_tok(used), _fmt_tok(cap))


def _slots_str(active, total):
    if active is None and total is None:
        return ""
    return "%s / %s" % (_as_int(active) or 0, _as_int(total) or 0)


def _bline_home(console):
    """args.bline_home -> $BLINE_HOME -> ~/.local/share/bline (same order as the rest of b-line)."""
    args = getattr(console, "args", None)
    home = getattr(args, "bline_home", None) if args is not None else None
    if not home:
        home = os.environ.get("BLINE_HOME") or ""
    if not home:
        home = os.path.expanduser(os.path.join("~", ".local", "share", "bline"))
    return home


class StateEnricher:
    """Completes Basalt state frames and serves POST /api/pricing and POST /api/totals-reset.

    console: the BasaltConsole instance (pool, key, args, ui, tracker, _metrics_of, ...).
    sec:     the SECURITY_HEADERS dict from bline_basalt.py, copied into every response.

    One threading.Lock guards all mutable state (baselines, pricing cache, history deques,
    caches). enrich() runs on the console's own "basalt-state" thread; handle() runs on HTTP
    threads. No background threads are started here.
    """

    def __init__(self, console, sec):
        self.console = console
        self.sec = dict(sec) if isinstance(sec, dict) else {}
        self._lock = threading.Lock()

        self.repo = REPO
        self.home = _bline_home(console)
        self._settings = _load_settings()

        # totals baselines: {model: [prompt_base, gen_base, req_base, cache_base, since_epoch]}
        # MetricsTracker has no reset, so the reset endpoint re-baselines these snapshots and
        # every frame reports delta-from-baseline (the Basalt-side accumulation, spec §1 #15).
        self._baselines = {}

        # pricing.json cache: {model: {cost_*_per_million: float|None}}
        self._pricing = {}
        self._pricing_path = os.path.join(self.home, "pricing.json")
        self._pricing_stamp = None
        self._load_pricing()

        # build.version / build.commit, computed once (git HEAD never changes under a running console)
        self._build = None
        # config_restart: (checked_at, stale)
        self._restart = (0.0, False)

        # per-slot tok/s history, one deque per slot, aligned to live.slots.total
        self._slot_hist = []
        # per-card GPU history: {index: {"util"|"power"|"power_limit"|"temp": deque}}
        self._gpu_hist = {}
        # disk read delta state: (monotonic, sectors_read) and the sparkline samples
        self._disk_prev = None
        self._disk_hist = collections.deque(maxlen=DISK_HIST_LEN)

        # GpuLive keeps its own interval state between reads (power %, idle residency), so it is
        # instantiated once and read at the frame rate.
        self._gpu_live = None
        try:
            ui = getattr(console, "ui", None)
            if ui is not None and hasattr(ui, "GpuLive"):
                args = getattr(console, "args", None)
                sysfs = (getattr(args, "sysfs", None) if args is not None else None) or "/sys"
                procfs = (getattr(args, "procfs", None) if args is not None else None) or "/proc"
                self._gpu_live = ui.GpuLive(sysfs_root=sysfs, proc_root=procfs)
        except Exception:
            self._gpu_live = None

    # ------------------------------------------------------------------ public API

    def enrich(self, frame):
        """Complete/fix up a build_frame() dict in place. Never raises; a broken sub-step is
        skipped so the rest of the frame still ships."""
        if not isinstance(frame, dict):
            return frame
        for step in (self._enrich_build, self._enrich_models, self._enrich_live,
                     self._enrich_totals, self._enrich_hardware, self._enrich_history,
                     self._enrich_config_restart):
            try:
                step(frame)
            except Exception:
                pass
        return frame

    def handle(self, h, path, query, body):
        """POST /api/pricing, POST /api/totals-reset. Returns the status sent, or None when the
        path is not ours (fallthrough). Never raises - the whole body is wrapped."""
        try:
            p = path if isinstance(path, str) else ""
            p = p.split("?", 1)[0].split("#", 1)[0]
            if isinstance(body, (bytes, bytearray)):
                try:
                    body = json.loads(bytes(body).decode("utf-8", "replace"))
                except Exception:
                    body = None
            elif isinstance(body, str):
                try:
                    body = json.loads(body)
                except Exception:
                    body = None
            if getattr(h, "command", "GET") != "POST":
                h._err(405, "use POST", "invalid_request_error", {"Allow": "POST"})
                return 405
            if p == "/api/pricing":
                return self._h_pricing(h, body)
            if p == "/api/totals-reset":
                return self._h_totals_reset(h, body)
            return None
        except Exception as exc:
            try:
                h._err(500, "internal error: %s" % (exc,), "InternalServerError", extra=dict(self.sec))
            except Exception:
                try:
                    h._err(500, "internal error", "InternalServerError")
                except Exception:
                    pass
            return 500

    # ------------------------------------------------------------------ endpoints

    def _h_pricing(self, h, body):
        if not isinstance(body, dict):
            h._err(400, "a JSON body is required", "BadRequestError", extra=dict(self.sec))
            return 400
        model = body.get("model")
        if not isinstance(model, str) or not model.strip():
            h._err(400, "model is required", "BadRequestError", extra=dict(self.sec))
            return 400
        model = model.strip()[:_MAX_MODEL_LEN]
        prices = {}
        for field in PRICE_FIELDS:
            if field not in body:
                continue
            v = body[field]
            if v is None:
                # the dialog sends plain (possibly null) values for the two cache prices
                prices[field] = None
                continue
            n = _num(v)
            if n is None or n < 0:
                h._err(400, "%s must be a number >= 0" % field, "BadRequestError", extra=dict(self.sec))
                return 400
            prices[field] = n
        with self._lock:
            merged = dict(self._pricing)
            entry = dict(merged.get(model) or {})
            entry.update(prices)
            for field in PRICE_FIELDS:
                entry.setdefault(field, None)
            merged[model] = entry
            _cap_keyed(merged, protect=model)
            text = json.dumps(merged, indent=1, sort_keys=True) + "\n"
        try:
            self._write_atomic(self._pricing_path, text)
        except Exception as exc:
            h._err(500, "could not save pricing.json: %s" % (exc,), "InternalServerError",
                   extra=dict(self.sec))
            return 500
        with self._lock:
            self._pricing = merged
            self._pricing_stamp = self._stat_pricing()
        h._send(200, {"ok": True, "model": model}, extra=dict(self.sec))
        return 200

    def _h_totals_reset(self, h, body):
        model = None
        if isinstance(body, dict):
            m = body.get("model")
            if isinstance(m, str) and m.strip():
                model = m.strip()[:_MAX_MODEL_LEN]
        now = time.time()
        prompt_c, gen_c, req_c, cache_c = self._counters()
        with self._lock:
            if model is None:
                # no model named: drop every baseline; the next frame re-baselines at the
                # current counters, so totals show 0 and "since" is the reset time
                self._baselines.clear()
            else:
                self._baselines[model] = [prompt_c, gen_c, req_c, cache_c, now]
                _cap_keyed(self._baselines, protect=model)
        h._send(200, {"ok": True, "model": model}, extra=dict(self.sec))
        return 200

    # ------------------------------------------------------------------ pricing.json

    def _stat_pricing(self):
        try:
            st = os.stat(self._pricing_path)
            return (st.st_mtime_ns, st.st_size)
        except OSError:
            return None

    def _load_pricing(self):
        try:
            with open(self._pricing_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                with self._lock:
                    self._pricing = {str(k): (v if isinstance(v, dict) else {})
                                     for k, v in data.items()}
                    self._pricing_stamp = self._stat_pricing()
        except Exception:
            pass                     # absent or corrupt: start empty, never auto-overwrite

    def _maybe_reload_pricing(self):
        """Pick up external edits (another tab, a tool) by stat; the common case is one stat."""
        stamp = self._stat_pricing()
        if stamp is None:
            return
        with self._lock:
            if stamp == self._pricing_stamp:
                return
            self._pricing_stamp = stamp
        try:
            with open(self._pricing_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                with self._lock:
                    self._pricing = {str(k): (v if isinstance(v, dict) else {})
                                     for k, v in data.items()}
        except Exception:
            pass

    @staticmethod
    def _write_atomic(path, text):
        """temp file in the same directory + os.replace: readers never see a partial file."""
        d = os.path.dirname(path) or "."
        os.makedirs(d, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=d, prefix=".pricing-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(text)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    # ------------------------------------------------------------------ frame: build

    def _enrich_build(self, frame):
        build = frame.get("build")
        if not isinstance(build, dict):
            build = {}
            frame["build"] = build
        with self._lock:
            cached = self._build
        if cached is None:
            # the VERSION file wins over build_frame's hardcoded "b-line"; the frame value is
            # the fallback when the file is missing
            version = None
            try:
                with open(os.path.join(self.repo, "VERSION"), "r", encoding="utf-8") as f:
                    v = f.read().strip()
                if v:
                    version = v
            except OSError:
                pass
            if not version:
                cur = build.get("version")
                version = cur if isinstance(cur, str) and cur else "b-line"
            commit = None
            if self._settings is not None:
                try:
                    c = self._settings.current_commit(self.repo)
                    if isinstance(c, str) and c:
                        commit = c
                except Exception:
                    commit = None
            cached = (version, commit)
            with self._lock:
                if self._build is None:
                    self._build = cached
                cached = self._build
        if cached[0]:
            build["version"] = cached[0]      # the VERSION file wins over the hardcoded default
        if build.get("commit") is None and cached[1]:
            build["commit"] = cached[1]

    # ------------------------------------------------------------------ frame: models

    def _enrich_models(self, frame):
        """topbar.js interpolates basalt.kv / basalt.slots into the fact line as raw strings:
        convert the objects build_frame sends into pre-formatted text (the [object Object] fix).
        context_length and parked_mib have no source and stay null."""
        models = frame.get("models")
        if not isinstance(models, list):
            return
        for m in models:
            if not isinstance(m, dict):
                continue
            b = m.get("basalt")
            if not isinstance(b, dict):
                continue
            kv = b.get("kv")
            if isinstance(kv, dict):
                b["kv"] = _kv_str(_as_int(kv.get("used_tokens")), _as_int(kv.get("capacity_tokens")))
            sl = b.get("slots")
            if isinstance(sl, dict):
                b["slots"] = _slots_str(sl.get("active"), sl.get("total"))

    # ------------------------------------------------------------------ frame: live

    def _enrich_live(self, frame):
        """live.queue rows and elapsed_s/phase, when a request recorder is exposed on the
        console (spec §4.1 RequestLog); otherwise the frame's empty defaults stay - the frontend
        degrades (queuePane draws only what the rows give it, reqRows falls back to elapsed_s 0).
        preempted has no b-line concept and stays null."""
        live = frame.get("live")
        if not isinstance(live, dict):
            return
        entries = self._recorder_entries()
        if not entries:
            return
        now = time.time()
        queue = []
        oldest = None
        oldest_started = None
        for e in entries:
            if not isinstance(e, dict):
                continue
            state = e.get("state")
            started = _num(e.get("started_at"))
            if started is None:
                started = _num(e.get("t_start"))
            if state == "queued":
                queue.append({"api": e.get("path") if isinstance(e.get("path"), str) else "",
                              "prompt_tokens": None,
                              "waited_s": round(now - started, 1) if started is not None else None})
            elif state == "generating":
                if started is not None and (oldest_started is None or started < oldest_started):
                    oldest, oldest_started = e, started
        if queue:
            live["queue"] = queue
        if oldest is not None and oldest_started is not None:
            live["elapsed_s"] = round(max(0.0, now - oldest_started), 1)
            phase = oldest.get("phase")
            if isinstance(phase, str) and phase:
                live["phase"] = phase

    def _recorder_entries(self):
        """The RequestLog entries, if the console exposes one (probed defensively: the recorder
        lands in bline_basalt.py separately). None when there is no recorder."""
        mon = getattr(self.console, "monitor", None)
        if mon is None:
            return None
        for name in ("entries", "requests", "items", "_entries", "log"):
            try:
                v = getattr(mon, name, None)
            except Exception:
                continue
            if isinstance(v, (list, tuple, collections.deque)):
                try:
                    return list(v)
                except Exception:
                    return None
        return None

    # ------------------------------------------------------------------ frame: totals

    def _counters(self):
        """(prompt_total, gen_total, requests_total, cache_tokens_total) summed over the up
        backends; each None when no backend exposes it. The two token counters are the exact
        names build_frame already scrapes; request/cache counters are probed by name shape
        (the xenithium engine's export is unverified). A recorder count wins for requests."""
        prompt = gen = req = cache = None
        try:
            console = self.console
            pool = getattr(console, "pool", None)
            backends = getattr(pool, "backends", None) or []
            metrics_of = getattr(console, "_metrics_of", None)
            for b in backends:
                if not getattr(b, "up", False):
                    continue
                if callable(metrics_of):
                    try:
                        m = metrics_of(b)
                    except Exception:
                        m = None
                else:
                    m = getattr(b, "metrics", None)
                if not isinstance(m, dict):
                    continue
                for key, val in m.items():
                    if not isinstance(key, str) or not key.endswith("_total"):
                        continue
                    n = _as_int(val)
                    if n is None:
                        continue
                    kl = key.lower()
                    if kl.endswith("prompt_tokens_total"):
                        prompt = (prompt or 0) + n
                    elif kl.endswith("generation_tokens_total"):
                        gen = (gen or 0) + n
                    elif "cache" in kl and ("hit" in kl or "read" in kl or "cached" in kl):
                        cache = (cache or 0) + n
                    elif "request" in kl:
                        req = (req or 0) + n
        except Exception:
            pass
        mon = getattr(self.console, "monitor", None)
        if mon is not None:
            r = self._recorder_count(mon)
            if r is not None:
                req = r
        return prompt, gen, req, cache

    @staticmethod
    def _recorder_count(mon):
        """A cumulative request count from the recorder, if it exposes one."""
        for name in ("total", "count", "seen", "served"):
            try:
                v = getattr(mon, name, None)
            except Exception:
                continue
            if isinstance(v, int) and not isinstance(v, bool):
                return v
        return None

    def _enrich_totals(self, frame):
        """Accumulated usage since the baseline (or the reset), plus the pricing columns.
        Basalt-side baselines because MetricsTracker has no reset: {model: [prompt, gen, req,
        cache, since]}; a counter that DECREASES (engine restart, backend sleep) re-baselines
        and reports 0 from then on. "since" is always sent (epoch seconds)."""
        live = frame.get("live")
        live = live if isinstance(live, dict) else {}
        engine = frame.get("engine")
        model = engine.get("model") if isinstance(engine, dict) else None
        model = _model_key(model) or ""
        now = time.time()

        prompt_c, gen_c, req_c, cache_c = self._counters()
        if prompt_c is None:
            prompt_c = _as_int(live.get("prompt_tokens"))
        if gen_c is None:
            gen_c = _as_int(live.get("generated"))
        self._maybe_reload_pricing()

        with self._lock:
            base = self._baselines.get(model)
            if base is None:
                base = [prompt_c, gen_c, req_c, cache_c, now]
                self._baselines[model] = base
                _cap_keyed(self._baselines)

            def delta(cur, idx):
                old = base[idx]
                if cur is None or old is None:
                    return None
                d = cur - old
                if d < 0:                      # counter reset: re-baseline, count from now
                    base[idx] = cur
                    base[4] = now
                    d = 0
                return d

            prompt_d = delta(prompt_c, 0)
            gen_d = delta(gen_c, 1)
            req_d = delta(req_c, 2)
            cache_d = delta(cache_c, 3)
            since = base[4]
            pricing = dict(self._pricing.get(model) or {})

        totals = frame.get("totals")
        totals = {} if not isinstance(totals, dict) else totals
        frame["totals"] = totals
        totals["requests"] = int(req_d) if req_d is not None else 0
        totals["prompt"] = int(prompt_d) if prompt_d is not None else 0
        totals["written"] = int(gen_d) if gen_d is not None else 0     # rendered as "output"
        totals["reused"] = int(cache_d) if cache_d is not None else None
        totals["prompt_ms"] = None                                     # no in-band source
        totals["decode_ms"] = None                                     # no in-band source
        totals["since"] = float(since)

        cin = _num(pricing.get("cost_input_per_million"))
        cout = _num(pricing.get("cost_output_per_million"))
        cw = _num(pricing.get("cost_cache_write_per_million"))
        ch = _num(pricing.get("cost_cache_hit_per_million"))
        totals["cost_input_per_million"] = cin
        totals["cost_output_per_million"] = cout
        totals["cost_cache_write_per_million"] = cw
        totals["cost_cache_hit_per_million"] = ch

        cost = None
        if cin is not None or cout is not None:
            p = float(totals["prompt"] or 0)
            g = float(totals["written"] or 0)
            reused = totals["reused"]
            held = min(float(reused), p) if reused is not None else 0.0
            rate_in = cw if cw is not None else (cin if cin is not None else 0.0)
            rate_hit = ch if ch is not None else (cin if cin is not None else 0.0)
            cost = ((p - held) * rate_in + held * rate_hit + g * (cout if cout is not None else 0.0)) / 1e6
        totals["cost_usd"] = round(cost, 6) if cost is not None else None

    # ------------------------------------------------------------------ frame: hardware

    def _proc_root(self):
        args = getattr(self.console, "args", None)
        return (getattr(args, "procfs", None) if args is not None else None) or "/proc"

    def _read_proc(self, name):
        try:
            with open(os.path.join(self._proc_root(), name), "r", encoding="utf-8",
                      errors="replace") as f:
                return f.read()
        except OSError:
            return None

    def _enrich_hardware(self, frame):
        hw = frame.get("hardware")
        if not isinstance(hw, dict):
            hw = {}
            frame["hardware"] = hw
        self._enrich_hw_gpus(frame, hw)
        self._enrich_hw_system(hw)

    def _enrich_hw_gpus(self, frame, hw):
        """Per-card rows for the Monitor panel, from GpuLive.read(): {index, util, power,
        power_limit, temp, mem_used, mem_total (BYTES - gib() divides by 1024^3), sm_clock}.
        The raw GpuLive names (power_w/busy_pct/freq_mhz/temp_c/vram_used_gib) ride along as
        extra keys; the frontend ignores unknown keys. vram_parts has no source -> null."""
        gpus = []
        if self._gpu_live is not None:
            try:
                info, live = self._gpu_live.read(time.time())
            except Exception:
                info, live = [], []
            info_by = {}
            for it in info or []:
                if isinstance(it, dict) and it.get("card") is not None:
                    info_by[it.get("card")] = it
            for lv in live or []:
                if not isinstance(lv, dict):
                    continue
                card = lv.get("card")
                inf = info_by.get(card) or {}
                index = card if card is not None else len(gpus)
                used_gib = _num(lv.get("vram_used_gib"))
                total_gib = _num(inf.get("vram_total_gib"))
                g = {"index": index,
                     "util": _num(lv.get("busy_pct")),
                     "power": _num(lv.get("power_w")),
                     "power_limit": _num(inf.get("cap_w")),
                     "temp": _num(lv.get("temp_c")),
                     "mem_used": used_gib * GIB if used_gib is not None else None,
                     "mem_total": total_gib * GIB if total_gib is not None else None,
                     "sm_clock": _num(lv.get("freq_mhz")),
                     "mem_clock": None,
                     "vram_parts": None,
                     "power_w": _num(lv.get("power_w")),
                     "busy_pct": _num(lv.get("busy_pct")),
                     "freq_mhz": _num(lv.get("freq_mhz")),
                     "temp_c": _num(lv.get("temp_c")),
                     "vram_used_gib": used_gib}
                gpus.append(g)
                self._note_gpu_hist(index, g)
        hw["gpus"] = gpus

    def _note_gpu_hist(self, index, g):
        """Per-index series for history.gpus[] (sbGpu/gpuRich sparklines, sbTable averages)."""
        with self._lock:
            h = self._gpu_hist.get(index)
            if h is None:
                h = {k: collections.deque(maxlen=HIST_LEN)
                     for k in ("util", "power", "power_limit", "temp")}
                self._gpu_hist[index] = h
            for k in h:
                h[k].append(g.get(k))

    def _enrich_hw_system(self, hw):
        """RAM from /proc/meminfo (bytes), CPU % from /proc/loadavg, disk MB/s from the
        /proc/diskstats read-sector delta. ram_parts/cpu_ccd have no source -> null/omitted;
        ram_bw_gbs is intentionally absent (frontend PENDING). disk_read_mb is ALWAYS a number."""
        mem = self._read_meminfo()
        if mem is not None:
            total = mem.get("MemTotal")
            avail = mem.get("MemAvailable")
            if avail is None:
                avail = mem.get("MemFree")
            if total is not None:
                hw["ram_total"] = total
                hw["ram_used"] = max(0.0, total - (avail or 0.0))
        hw["ram_parts"] = None
        hw["cpu"] = self._read_cpu_percent()
        hw["disk_read_mb"] = self._read_disk_read_mb()
        hw["disk_hist"] = list(self._disk_hist)

    def _read_meminfo(self):
        text = self._read_proc("meminfo")
        if text is None:
            return None
        out = {}
        for line in text.splitlines():
            k, _, rest = line.partition(":")
            v = _num(rest.strip().split(" ")[0] if rest.strip() else None)
            if v is not None:
                out[k.strip()] = v * 1024.0          # meminfo reports kB
        return out or None

    def _read_cpu_percent(self):
        text = self._read_proc("loadavg")
        if text is None:
            return None
        load1 = _num(text.split(" ")[0])
        if load1 is None:
            return None
        try:
            ncpu = os.cpu_count() or 1
        except Exception:
            ncpu = 1
        return max(0.0, min(100.0, load1 / max(1, ncpu) * 100.0))

    def _read_disk_read_mb(self):
        """MB/s of whole-disk reads: delta of the /proc/diskstats sector counters. First call
        (or no diskstats) has no interval to measure over -> 0.0, never None."""
        text = self._read_proc("diskstats")
        now = time.monotonic()
        if text is None:
            with self._lock:
                self._disk_prev = None
            return 0.0
        sectors = 0
        found = False
        for line in text.splitlines():
            parts = line.split()
            if len(parts) < 6:
                continue
            if not _DISKDEV_RE.match(parts[2]):
                continue
            n = _as_int(parts[5])
            if n is None:
                continue
            found = True
            sectors += n
        if not found:
            return 0.0
        with self._lock:
            prev = self._disk_prev
            self._disk_prev = (now, sectors)
            if prev is None:
                rate = 0.0
            else:
                dt = now - prev[0]
                dsect = sectors - prev[1]
                rate = (dsect * 512.0) / dt / 1e6 if dt > 0 and dsect >= 0 else 0.0
        rate = max(0.0, rate)
        self._disk_hist.append(rate)
        return rate

    # ------------------------------------------------------------------ frame: history

    def _enrich_history(self, frame):
        """history.slot_tok_s: the frontend indexes it per slot ((hist.slot_tok_s||[])[s.id],
        then tail()), so it is a LIST OF PER-SLOT SERIES aligned to live.slots.total. Per-slot
        rates have no source: the same aggregate number (tracker ext_rates tok_per_step mean,
        else live.tok_s) is appended to every series. slots[] stays empty (no per-slot source).
        history.gpus: the per-index GPU series noted during hardware enrichment."""
        hist = frame.get("history")
        if not isinstance(hist, dict):
            hist = {}
            frame["history"] = hist
        live = frame.get("live")
        live = live if isinstance(live, dict) else {}
        slots = live.get("slots")
        slots = slots if isinstance(slots, dict) else {}
        total = _as_int(slots.get("total"))
        val = self._slot_rate(frame, live)

        with self._lock:
            n = total if total is not None and total > 0 else len(self._slot_hist)
            while len(self._slot_hist) < n:
                self._slot_hist.append(collections.deque(maxlen=HIST_LEN))
            if len(self._slot_hist) > n:
                del self._slot_hist[n:]
            if val is not None:
                for dq in self._slot_hist:
                    dq.append(val)
            hist["slot_tok_s"] = [list(dq) for dq in self._slot_hist]
            hist["gpus"] = [{"index": idx,
                             "util": list(h["util"]),
                             "power": list(h["power"]),
                             "power_limit": list(h["power_limit"]),
                             "temp": list(h["temp"])}
                            for idx, h in sorted(self._gpu_hist.items())]

    def _slot_rate(self, frame, live):
        tracker = getattr(self.console, "tracker", None)
        if tracker is not None:
            try:
                pool = getattr(self.console, "pool", None)
                backends = getattr(pool, "backends", None) or []
                vals = []
                for b in backends:
                    if not getattr(b, "up", False):
                        continue
                    name = getattr(b, "name", None)
                    if not isinstance(name, str) or not name:
                        continue
                    r = tracker.ext_rates(name)
                    if not isinstance(r, dict):
                        continue
                    v = _num(r.get("tok_per_step"))
                    if v is not None:
                        vals.append(v)
                if vals:
                    return sum(vals) / len(vals)
            except Exception:
                pass
        return _num(live.get("tok_s"))

    # ------------------------------------------------------------------ frame: config_restart

    def _enrich_config_restart(self, frame):
        """bline_settings.check_stale_settings()["stale"], recomputed at most every ~5 s
        (cheap stat/read pass; cached between). Any failure keeps the last value (False first)."""
        now = time.time()
        with self._lock:
            checked, stale = self._restart
        if now - checked < RESTART_TTL_S:
            frame["config_restart"] = bool(stale)
            return
        value = False
        if self._settings is not None:
            try:
                res = self._settings.check_stale_settings(self.home, self.repo)
                if isinstance(res, dict):
                    value = bool(res.get("stale"))
            except Exception:
                value = False
        with self._lock:
            self._restart = (now, value)
        frame["config_restart"] = value