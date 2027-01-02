#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 nxtlvltech. B-Line, built on Niluthon's Xenithium; Apache-2.0 (see LICENSE, NOTICE).
#
# bline_basalt.py - the Basalt-style console (the frontend copied from Basalt's serve/web into
# scripts/ui-basalt/) served by the B-Line router. One origin: the page at "/", the Requests view at
# "/api-monitor", its assets under "/web/" and "/fonts/", and the API the frontend speaks:
#
#   GET  api/state/stream   the one state SSE (basalt's frame shape, rebuilt from the pool, the
#                           MetricsTracker and the per-copy /metrics scrapes)
#   GET  api/health         alias of the router's /health
#   GET  api/monitor        the Requests ring (the live request table, built by the monitor module)
#   GET  api/logs, api/logs/stream   the log tail (tail + SSE stream, built by the logs module)
#   POST v1/load, v1/unload, sleep, wake    the top bar's model controls, mapped onto the pool's
#                           sleep/wake lifecycle (no-op answers when lifecycle management is off)
#
# v1/chat/completions and v1/models keep going to the engine through the router's own proxy - the
# frontend's relative paths land there unchanged. Python 3 standard library only; loaded by
# bline-router.py (and bline-ui.py) via importlib.util rooted at this file's directory.
#
# The state frame follows Basalt's serve/service_status.py + router_status.py contract closely
# enough for scripts/ui-basalt to render: engine, live, models[], history, hardware, best, totals,
# replicas. Fields Basalt fills from engine internals that B-Line does not have (the slot table,
# per-request transcripts, KV spill) stay null/empty; the frontend renders those as
# "-", which is honest rather than wrong. The MoE expert map is filled: an up copy's open /experts
# endpoint is polled and aggregated onto the UI's cell grid (see _experts_map).

import collections
import http.client
import importlib.util
import json
import os
import re
import sys
import threading
import time
import urllib.parse

HERE = os.path.dirname(os.path.abspath(__file__))
UI_DIR = os.path.join(HERE, "ui-basalt")

# what may be served from scripts/ui-basalt, by extension
ASSET_TYPES = {
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".html": "text/html; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".webp": "image/webp",
    ".ico": "image/x-icon",
    ".woff2": "font/woff2",
    ".woff": "font/woff",
    ".json": "application/json",
    ".txt": "text/plain; charset=utf-8",
    ".md": "text/plain; charset=utf-8",
}

# the same security headers as bline_ui_lib.UI_SECURITY_HEADERS plus font-src 'self' (the Geist
# woff2 files); the page itself carries no inline script any more (locale-files.js).
SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
        "connect-src 'self'; img-src 'self' data: blob:; font-src 'self'; "
        "frame-ancestors 'none'; base-uri 'none'; form-action 'none'"),
}

SSE_CLIENTS = 8          # Basalt's BoundedSemaphore(8); a ninth stream gets a 503
HIST_LEN = 240           # samples kept for the hero charts (~4 minutes at 1 s)
STATE_INTERVAL_S = 1.0   # the frame is rebuilt at most once per second
HEARTBEAT_S = 15.0       # a comment line so an idle stream is not dropped by a proxy

_PAGE_PATHS = ("/", "/api-monitor", "/api-monitor/")
_CONTROL_PATHS = ("/v1/load", "/v1/unload", "/sleep", "/wake")


def _num(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _as_int(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _first_int(path):
    """The first integer in a small sysfs file, or None (missing, unreadable, not a number)."""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return int(f.read(32).strip())
    except (OSError, ValueError):
        return None


def _pcie_gen_of(path):
    """The PCIe generation from a sysfs link-speed file ("8.0 GT/s" -> 3), or None."""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            gt = float(f.read(32).split("GT/s")[0].strip())
    except (OSError, ValueError):
        return None
    for limit, gen in ((2.5, 1), (5.0, 2), (8.0, 3), (16.0, 4), (32.0, 5), (64.0, 6)):
        if abs(gt - limit) < 0.1:
            return gen
    return None


# a partition name in /proc/diskstats: counted by its whole device (sda1, nvme0n1p1, mmcblk0p2), skipped
_DISK_PART_RE = re.compile(r"^(?:sd|vd|xvd)[a-z]+\d+$|^(?:nvme\d+n\d+|mmcblk\d+)p\d+$")

# PCI device ID -> marketing name, mirroring bline_models_lib.CARD_TABLE (and its Panther Lake iGPU row);
# the hardware tab reads the card's sysfs "device" file and maps it here.
_GPU_NAMES = {
    "e223": "Intel Arc Pro B70",
    "e222": "Intel Arc Pro B65",
    "e211": "Intel Arc Pro B60",
    "e212": "Intel Arc Pro B50",
    "e20b": "Intel Arc B580",
    "e20c": "Intel Arc B570",
}
_PTL_IGPU_PCIS = frozenset(("b080", "b081", "b082", "b083", "b084", "b085", "b086", "b087",
                            "b08f", "b090", "b0a0", "b0b0"))


def _gpu_pci_name(sysfs, card):
    """The marketing name from a card's PCI device ID (sysfs class/drm/cardN/device/device), or None."""
    try:
        with open(os.path.join(sysfs, "class", "drm", "card%s" % card, "device", "device"),
                  "r", encoding="utf-8", errors="replace") as f:
            pci = f.read().strip().lower().removeprefix("0x")
    except (OSError, ValueError):
        return None
    if pci in _GPU_NAMES:
        return _GPU_NAMES[pci]
    if pci in _PTL_IGPU_PCIS:
        return "Intel Arc B390 iGPU (Panther Lake)"
    return None


def _load_sibling(filename):
    """Import a sibling module from this file's directory (an optional feature module), or None."""
    try:
        spec = importlib.util.spec_from_file_location(
            os.path.splitext(os.path.basename(filename))[0], os.path.join(HERE, filename))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    except Exception as e:
        sys_stderr("bline_basalt: %s failed to load: %s" % (filename, type(e).__name__))
        return None


class BasaltConsole:
    """The Basalt console adapter: one instance per router, built in make_handler().

    `h` (the router's request-handler class instance) is passed to dispatch() for every request;
    the adapter answers through its _send/_err/_log helpers so logging and the key check stay the
    router's. The state frame is rebuilt on a daemon thread and published over a version counter;
    each SSE client waits on the condition and writes the frame (or a heartbeat) itself.
    """

    def __init__(self, pool, key, args, ui=None, tracker=None):
        self.pool = pool
        self.key = key
        self.args = args
        self.ui = ui                  # the bline_ui_lib module (read_gpu_hwmon and friends)
        self.tracker = tracker        # MetricsTracker or None
        self._cv = threading.Condition()
        self._frame = None
        self._packed = None
        self._version = 0
        self._stop = threading.Event()
        self._clients = threading.BoundedSemaphore(SSE_CLIENTS)
        self._hist = {"tok_s": collections.deque(maxlen=HIST_LEN),
                      "prefill_tok_s_mean": collections.deque(maxlen=HIST_LEN)}
        # hardware tab: the live per-GPU reader (bline_ui_lib.GpuLive, the Metrics tab's reader) plus
        # the per-card history rings, the disk ring and the /proc delta baselines (cpu %, disk MB/s)
        self._gpu_live = None
        self._hw_hist = {}      # card -> {"util"/"power"/"temp": deque(maxlen=HIST_LEN)}
        self._disk_hist = collections.deque(maxlen=HIST_LEN)
        self._prev_cpu = None   # (monotonic, total jiffies, idle jiffies)
        self._prev_disk = None  # (monotonic, sectors read)
        self._started = time.time()
        self._ids_cache = []
        self._ids_at = 0.0
        self._exp = {}   # the expert-map state: the last /experts answer, the per-cell rate EMA, the last map
        # counter baselines (name -> (ts, value)) for the rates derived between frame builds: the PCIe
        # spillover MB/s (xenithium:host_xfer_bytes_total) and the realized DFlash draft window
        # (the vllm:spec_decode_*_total pair)
        self._ctr = {}
        # optional feature modules: a module that fails to load or init is skipped (the console
        # keeps serving state, assets and the control endpoints); order matters - state probes monitor
        self.monitor = None
        self.logs = None
        self.config = None
        self.docs = None
        self.state = None
        for _attr, _file, _cls in (("monitor", "bline_basalt_monitor.py", "Monitor"),
                                   ("logs", "bline_basalt_logs.py", "BasaltLogs"),
                                   ("config", "bline_basalt_config.py", "BasaltConfig"),
                                   ("docs", "bline_basalt_docs.py", "BasaltDocs"),
                                   ("state", "bline_basalt_state.py", "StateEnricher")):
            try:
                _mod = _load_sibling(_file)
                if _mod is not None:
                    setattr(self, _attr, getattr(_mod, _cls)(self, SECURITY_HEADERS))
            except Exception as e:
                sys_stderr("bline_basalt: %s unavailable: %s" % (_file, type(e).__name__))
        self._thread = threading.Thread(target=self._run, daemon=True, name="basalt-state")
        self._thread.start()

    def stop(self):
        self._stop.set()
        with self._cv:
            self._cv.notify_all()
        if self.logs is not None:
            try:
                self.logs.stop()
            except Exception:
                pass
        self._thread.join(timeout=3)

    # ---- the state frame ----

    def _run(self):
        due = 0.0
        while not self._stop.is_set():
            now = time.monotonic()
            if now < due:
                self._stop.wait(min(0.5, due - now))
                continue
            due = now + STATE_INTERVAL_S
            try:
                frame = self.build_frame()
                if self.state is not None:
                    self.state.enrich(frame)
                packed = json.dumps(frame, separators=(",", ":"))
            except Exception as e:      # a bad frame is skipped, the stream keeps the last good one
                sys_stderr("bline_basalt: state build failed: %s" % type(e).__name__)
                continue
            if packed != self._packed:
                with self._cv:
                    self._frame = frame
                    self._packed = packed
                    self._version += 1
                    self._cv.notify_all()

    def _metrics_of(self, b):
        m = b.metrics
        return m if isinstance(m, dict) else {}

    def _ctr_delta(self, name, val, now):
        """(delta, elapsed_s) for a cumulative counter between frame builds, or (None, dt) with no
        previous sample. The engine resets its counters during warm-up, so a backwards jump reads as
        no delta; callers then report nothing for that tick."""
        prev = self._ctr.get(name)
        self._ctr[name] = (now, val)
        if prev is None:
            return None, 0.0
        d = val - prev[1]
        return (d if d >= 0 else None), max(0.05, now - prev[0])

    EXP_CELLS_MAX = 576    # the UI's full-block cell count (MAP_CELLS in app.js); bigger maps aggregate onto this many
    EXP_STALE_S = 10.0     # a cached /experts answer older than this is dropped (its rates would be phantom)
    EXP_RATE_A = 0.5       # the EMA weight of the newest per-second rate

    def _experts_poll(self, b):
        """One copy's /experts (open like /metrics): {"counting":true,"layers":L,"experts":E,
        "delta":[L*E],"hot":[L*E]}, or None when the copy does not answer or does not count."""
        try:
            u = urllib.parse.urlsplit(b.url)
            c = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=0.4)
            try:
                c.request("GET", "/experts")
                r = c.getresponse()
                body = r.read(1 << 20)
            finally:
                c.close()
            if r.status != 200:
                return None
            d = json.loads(body)
            return d if isinstance(d, dict) and d.get("counting") else None
        except Exception:
            return None

    def _experts_map(self, up):
        """The MoE expert map for the frame. Poll the up copies' /experts, aggregate the per-(layer, expert)
        decode deltas onto cells in layer-band order (one cell per pair while there are at most 576 of them,
        576 proportional slices above), smooth each cell's lookups-per-second with an EMA, and keep the last
        good answer briefly. Identical delta sums mean no step refreshed the counters (the engine only
        refreshes between steps): the rates then read 0 instead of replaying the last ones. Returns
        (experts_map, engine_fields); both empty when no copy counts."""
        now = time.time()
        data = None
        for b in up:
            data = self._experts_poll(b)
            if data is not None:
                break
        st = self._exp
        if data is None:
            if st.get("data") is not None and now - st.get("ts", 0.0) <= self.EXP_STALE_S:
                return st.get("map"), st.get("engine", {})
            self._exp = {}
            return None, {}
        st["data"] = data
        st["ts"] = now
        layers = _as_int(data.get("layers")) or 0
        experts = _as_int(data.get("experts")) or 0
        delta = data.get("delta") or []
        hot = data.get("hot") or []
        pairs = layers * experts
        if pairs <= 0 or len(delta) < pairs or len(hot) < pairs:
            return None, {}
        n = pairs if pairs <= self.EXP_CELLS_MAX else self.EXP_CELLS_MAX
        dt = max(0.05, now - st.get("last_ts", now - 1.0))
        st["last_ts"] = now
        rates = st.get("rates")
        rates = list(rates) if isinstance(rates, list) and len(rates) == n else [0.0] * n
        dsum_total = sum(_as_int(v) or 0 for v in delta[:pairs])
        idle = st.get("sum") == dsum_total   # no refresh since the last poll: the counters did not move
        st["sum"] = dsum_total
        tier = [None] * n
        recent = [0.0] * n
        routed = [0.0] * n
        dhot = 0   # of the routing deltas seen this poll, the share whose expert was in the hot set
        for i in range(n):
            lo = i * pairs // n
            hi = (i + 1) * pairs // n
            dsum = hsum = 0
            for j in range(lo, hi):
                dj = _as_int(delta[j]) or 0
                dsum += dj
                if hot[j] == 1 or hot[j] is True:
                    hsum += 1
                    dhot += dj
            if idle:
                rates[i] = 0.0
            else:
                inst = dsum / dt
                rates[i] = rates[i] + self.EXP_RATE_A * (inst - rates[i])
            tier[i] = 0 if hsum * 2 >= (hi - lo) else 2   # most of the cell resident: VRAM, else host RAM
            recent[i] = float(dsum)
            routed[i] = max(0.0, rates[i])
        st["rates"] = rates
        amap = {"total": pairs, "tier": tier, "recent": recent, "routed": routed}
        if not idle:
            # the hot-expert hit rate is cumulative since startup: of the routing deltas seen so far, the
            # share whose expert was resident (hot) at the time. An idle poll repeats the same delta; it
            # must not be counted twice.
            st["hit_hot"] = (st.get("hit_hot") or 0) + dhot
            st["hit_all"] = (st.get("hit_all") or 0) + dsum_total
        engine = {"expert_slots": sum(1 for v in hot[:pairs] if v == 1 or v is True), "expert_total": pairs}
        hit_all = st.get("hit_all") or 0
        if hit_all > 0:
            engine["expert_hot_hit_pct"] = round(100.0 * (st.get("hit_hot") or 0) / hit_all, 1)
        st["map"] = amap
        st["engine"] = engine
        return amap, engine

    def build_frame(self):
        pool = self.pool
        backends = pool.backends
        up = [b for b in backends if b.up]
        waking = [b for b in backends if b.state == "waking"]
        unloading = [b for b in backends if b.state == "unloading"]
        sleeping = [b for b in backends if b.state == "sleeping"]
        down = [b for b in backends if not b.up and b.state not in ("sleeping", "waking", "unloading")]

        # rates: decode across the up copies, prefill from the counter-derived ext rates
        tps = None
        prefill = None
        if self.tracker is not None and up:
            tps = round(self.tracker.total_decode_tps(), 1) or None
            pre = [ _num(self.tracker.ext_rates(b.name).get("prefill_tps")) for b in up ]
            pre = [p for p in pre if p is not None and p > 0]
            prefill = round(max(pre), 1) if pre else None

        running = waiting_m = 0
        kv_used = kv_cap = slots_total = None
        prompt_total = gen_total = None
        prefix_q = prefix_h = xfer_total = drafts_total = dtoks_total = None
        for b in up:
            m = self._metrics_of(b)
            running += _as_int(m.get("vllm:num_requests_running")) or 0
            waiting_m += _as_int(m.get("vllm:num_requests_waiting")) or 0
            u = _as_int(m.get("xenithium:kv_used_tokens"))
            c = _as_int(m.get("xenithium:kv_pool_tokens"))
            s = _as_int(m.get("xenithium:request_slots"))
            if u is not None:
                kv_used = (kv_used or 0) + u
            if c is not None:
                kv_cap = (kv_cap or 0) + c
            if s is not None:
                slots_total = (slots_total or 0) + s
            p = _as_int(m.get("vllm:prompt_tokens_total"))
            g = _as_int(m.get("vllm:generation_tokens_total"))
            if p is not None:
                prompt_total = (prompt_total or 0) + p
            if g is not None:
                gen_total = (gen_total or 0) + g
            # the 1M-context telemetry: prefix-cache token counters, the PCIe VRAM <-> host-RAM transfer
            # gauge, and the spec-decode counters the realized DFlash draft window derives from
            for key, acc in (("vllm:prefix_cache_queries_total", "pq"), ("vllm:prefix_cache_hits_total", "ph"),
                             ("xenithium:host_xfer_bytes_total", "x"),
                             ("vllm:spec_decode_num_drafts_total", "dd"),
                             ("vllm:spec_decode_num_draft_tokens_total", "dt")):
                v = _as_int(m.get(key))
                if v is None:
                    continue
                if acc == "pq":
                    prefix_q = (prefix_q or 0) + v
                elif acc == "ph":
                    prefix_h = (prefix_h or 0) + v
                elif acc == "x":
                    xfer_total = (xfer_total or 0) + v
                elif acc == "dd":
                    drafts_total = (drafts_total or 0) + v
                else:
                    dtoks_total = (dtoks_total or 0) + v
        if slots_total is None:
            slots_total = (getattr(pool, "max_inflight", 1) or 1) * max(1, len(up))

        # live state, Basalt's LIVE_ORDER vocabulary
        if waking or unloading:
            state = "loading"
        elif up:
            if running > 0 or (tps or 0) > 0:
                state = "generating"
            elif waiting_m > 0 or pool.waiting > 0 or (prefill or 0) > 0:
                state = "reading"
            else:
                state = "idle"
        elif sleeping:
            state = "asleep"
        elif down:
            state = "unloaded"
        else:
            state = "unloaded"

        # history ring
        with self._cv:
            hist = {"tok_s": list(self._hist["tok_s"]), "prefill_tok_s_mean": list(self._hist["prefill_tok_s_mean"])}
        self._hist["tok_s"].append(tps if tps is not None else 0.0)
        self._hist["prefill_tok_s_mean"].append(prefill if prefill is not None else 0.0)

        ids = self._model_ids()
        loaded_any = bool(up)
        asleep_all = bool(sleeping) and not up
        models = []
        for mid in ids:
            if loaded_any:
                status = {"value": "loaded", "error": None}
                asleep = False
            elif waking:
                status = {"value": "loading", "error": None}
                asleep = False
            elif asleep_all:
                # parked: the load button wakes it (Basalt's "asleep" semantics fit B-Line's sleep)
                status = {"value": "loaded", "error": None}
                asleep = True
            elif down:
                status = {"value": "failed", "error": (down[0].last_error or "down")[:200]}
                asleep = False
            else:
                status = {"value": "unloaded", "error": None}
                asleep = False
            models.append({
                "id": mid,
                "status": status,
                "asleep": asleep,
                "parked_mib": None,
                "context_length": None,
                "architecture": {"input_modalities": ["text"]},
                "basalt": {"gpu_ids": [], "kv": {"used_tokens": kv_used, "capacity_tokens": kv_cap},
                           "slots": {"total": slots_total, "active": sum(b.inflight for b in up)},
                           "gpus": len(up), "video": None},
                "running": running if loaded_any else 0,
                "queued": (waiting_m + pool.waiting) if loaded_any else 0,
                "parent": None,
            })

        # the MoE expert map: polled from an up copy's /experts (open like /metrics); None when the
        # model does not count (dense, or an engine without expert counters)
        experts_map, eng_expert = self._experts_map(up)

        engine = {"model": (ids[0] if ids else self._served_fallback()),
                  "max_context": None}
        if eng_expert:
            engine.update(eng_expert)

        # the rates derived between frame builds:
        # - PCIe KV-spillover MB/s: the prefix cache's VRAM <-> pinned host-RAM transfers (host_xfer_bytes)
        now = time.monotonic()
        dx, dt = self._ctr_delta("xfer", xfer_total, now) if xfer_total is not None else (None, 0.0)
        if dx is not None and dt > 0:
            engine["kv_pcie_mbps"] = round(dx / dt / 1048576.0, 1)
        # - the realized DFlash2 window: draft tokens per speculative step (the window XEN_DRAFTER_MAX_WINDOW
        #   caps is a startup setting; this is what the adaptive depth actually drafts right now)
        dd, _ = self._ctr_delta("drafts", drafts_total, now) if drafts_total is not None else (None, 0.0)
        dk, _ = self._ctr_delta("dtoks", dtoks_total, now) if dtoks_total is not None else (None, 0.0)
        if dd is not None and dk is not None and dd > 0:
            engine["draft_window"] = round(dk / dd, 2)
        # - prefix-cache hit/miss (prompt-token counters from the server)
        if prefix_q is not None and prefix_q > 0:
            hits = prefix_h or 0
            engine["prefix_hit_pct"] = round(100.0 * hits / prefix_q, 1)
            engine["prefix_hits"] = hits
            engine["prefix_misses"] = prefix_q - hits

        frame = {
            "engine": engine,
            "live": {
                "state": state,
                "tok_s": tps,
                "prompt_tokens": prompt_total,
                "generated": gen_total,
                "elapsed_s": None,
                "phase": None,
                "prefill_tok_s_mean": prefill,
                "load": ({"percent": 0, "kind": "wake"} if state == "loading" else None),
                "queued": pool.waiting,
                "slots": {"total": slots_total,
                          "active": sum(b.inflight for b in up),
                          "queue_depth": pool.waiting},
                "queue": [],
                "kv": {"used_tokens": kv_used, "capacity_tokens": kv_cap},
                "preempted": None,
            },
            "requests": [],
            "best": {},
            "models": models,
            "hardware": self._hardware(),
            "hardware_static": self._hardware_static(),
            "history": hist,
            "replicas": [{"gpu": (b.url), "model": (ids[0] if ids else self._served_fallback())} for b in up],
            "build": {"version": "b-line", "commit": None},
            "totals": {},
            "started": int(self._started),
            "experts_map": experts_map,
            "gaps": None,
            "conversation": {},
            "startup": None,
            "swap": None,
            "config_restart": False,
        }
        hist["gpus"] = self._gpu_history()   # _hardware() above appended this tick's samples to the rings
        return frame

    def _served_fallback(self):
        """The served model name without asking anything: the lifecycle object when the router runs
        with lifecycle flags, else the --served-model flag (the stack script passes it), else the
        BLINE_SERVED_NAME env var, else "". Never empty when the stack script started the router."""
        life = getattr(self.pool, "lifecycle", None)
        sm = getattr(life, "served_model", None) if life is not None else None
        if not sm:
            sm = getattr(self.args, "served_model", None) or os.environ.get("BLINE_SERVED_NAME")
        return sm or ""

    def _model_ids(self):
        life = getattr(self.pool, "lifecycle", None)
        ids = []
        body = getattr(life, "_models_body", None) if life is not None else None
        if body:
            try:
                data = json.loads(body.decode("utf-8")).get("data") or []
                ids = [d.get("id") for d in data if isinstance(d, dict) and d.get("id")]
            except (ValueError, AttributeError, UnicodeDecodeError):
                ids = []
        if not ids:
            ids = self._ids_from_engine()
        if not ids:
            sm = self._served_fallback()
            if sm:
                ids = [sm]
        return ids

    def _ids_from_engine(self):
        """The served model ids straight from a copy's /v1/models, cached 30 s (a miss included, so
        a copy that does not answer is not re-hit every second). The engine gates every /v1/* path
        behind its API key (server.cpp: `!cfg.api_key.empty() && p.rfind("/v1/", 0) == 0`), so the
        router's key is sent as a Bearer token; without it a keyed engine answers 401 and the
        model list stays empty."""
        now = time.monotonic()
        if now - self._ids_at < 30.0:
            return list(self._ids_cache)
        self._ids_at = now
        self._ids_cache = []
        up = [b for b in self.pool.backends if b.up]
        if not up:
            return self._ids_cache
        b = up[0]
        try:
            c = http.client.HTTPConnection(b.host, b.port, timeout=1.5)
            hdrs = {"Authorization": "Bearer " + self.key} if self.key else None
            c.request("GET", "/v1/models", headers=hdrs)
            r = c.getresponse()
            raw = r.read()
            c.close()
            if r.status == 200:
                data = json.loads(raw.decode("utf-8")).get("data") or []
                self._ids_cache = [d.get("id") for d in data if isinstance(d, dict) and d.get("id")]
        except Exception:
            pass
        return list(self._ids_cache)

    def _hardware(self):
        """Live readings for the hardware tab: per-GPU util/power/temp/VRAM/clock from GpuLive (the
        Metrics tab's reader, its own counter state) plus the host counters (CPU %, RAM, disk MB/s).
        Every field the UI cannot get on this machine is left out - it renders its own "-". The
        per-card rings and the disk ring are appended here and shipped as history["gpus"]."""
        hw = {}
        now = time.monotonic()
        sysfs = getattr(self.args, "sysfs", "/sys") or ""
        procfs = getattr(self.args, "procfs", "/proc") or ""

        # ---- per-GPU ----
        gpus = []
        if sysfs and self.ui is not None:
            try:
                if self._gpu_live is None:
                    self._gpu_live = self.ui.GpuLive(sysfs, procfs or "/proc")
                info, live = self._gpu_live.read(now, max_gap_s=10.0)
                for inf, lv in zip(info, live):
                    idx = _as_int(inf.get("card"))
                    if idx is None:
                        continue
                    util = lv.get("busy_pct")
                    power = lv.get("power_w")
                    temp = lv.get("temp_c")
                    ring = self._hw_hist.get(idx)
                    if ring is None:
                        ring = {"util": collections.deque(maxlen=HIST_LEN),
                                "power": collections.deque(maxlen=HIST_LEN),
                                "temp": collections.deque(maxlen=HIST_LEN)}
                        self._hw_hist[idx] = ring
                    for key, val in (("util", util), ("power", power), ("temp", temp)):
                        if val is not None:
                            ring[key].append(round(val, 1))
                    g = {"index": idx}
                    if util is not None:
                        g["util"] = round(util, 1)
                    if power is not None:
                        g["power"] = round(power, 1)
                    if inf.get("cap_w") is not None:
                        g["power_limit"] = inf["cap_w"]
                    if temp is not None:
                        g["temp"] = round(temp, 1)
                    if lv.get("vram_used_gib") is not None:
                        g["mem_used"] = int(lv["vram_used_gib"] * 1024 ** 3)
                    if inf.get("vram_total_gib"):
                        g["mem_total"] = int(inf["vram_total_gib"] * 1024 ** 3)
                    freq = lv.get("freq_mhz")
                    if freq:
                        g["sm_clock"] = freq
                    dev = os.path.join(sysfs, "class", "drm", "card%d" % idx, "device")
                    gen = _pcie_gen_of(os.path.join(dev, "current_link_speed"))
                    if gen is not None:
                        g["pcie_gen"] = gen
                    gen = _pcie_gen_of(os.path.join(dev, "max_link_speed"))
                    if gen is not None:
                        g["pcie_gen_max"] = gen
                    width = _first_int(os.path.join(dev, "current_link_width"))
                    if width:
                        g["pcie_width"] = width
                    gpus.append(g)
            except Exception:
                pass
        if gpus:
            hw["gpus"] = gpus

        # ---- host: CPU %, RAM, disk ----
        cpu = self._cpu_pct(procfs, now)
        if cpu is not None:
            hw["cpu"] = cpu
        ram = self._ram(procfs)
        if ram is not None:
            used, total, cached = ram
            hw["ram_used"] = used
            hw["ram_total"] = total
            if cached > 0:
                hw["ram_parts"] = {"other": max(0, used - cached), "page_cache": cached}
        disk = self._disk_read_mb(procfs, now)
        if disk is not None:
            hw["disk_read_mb"] = round(disk, 1)
            hw["disk_hist"] = list(self._disk_hist)
        return hw

    def _gpu_history(self):
        """history["gpus"]: one {index, util[], power[], temp[]} entry per card, oldest first."""
        return [{"index": idx, "util": list(r["util"]), "power": list(r["power"]), "temp": list(r["temp"])}
                for idx, r in sorted(self._hw_hist.items())]

    def _cpu_pct(self, procfs, now):
        """Total CPU busy % from the /proc/stat "cpu" line, delta against the previous call."""
        parts = None
        try:
            with open(os.path.join(procfs, "stat"), "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    if line.startswith("cpu "):
                        parts = [int(x) for x in line.split()[1:9]]
                        break
        except (OSError, ValueError):
            return None
        if parts is None or len(parts) < 8:
            return None
        total = sum(parts)
        idle = parts[3] + parts[4]      # idle + iowait
        prev = self._prev_cpu
        self._prev_cpu = (now, total, idle)
        if prev is None:
            return None
        dt = total - prev[1]
        if dt <= 0:
            return None
        busy = max(0.0, min(1.0, 1.0 - (idle - prev[2]) / dt))
        return round(busy * 100.0, 1)

    def _ram(self, procfs):
        """(used bytes, total bytes, page-cache bytes) from /proc/meminfo, or None."""
        vals = {}
        try:
            with open(os.path.join(procfs, "meminfo"), "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    key, _, rest = line.partition(":")
                    if key in ("MemTotal", "MemAvailable", "Cached") and rest.split():
                        vals[key] = int(rest.split()[0]) * 1024
        except (OSError, ValueError):
            return None
        total = vals.get("MemTotal")
        if not total:
            return None
        avail = vals.get("MemAvailable") or 0
        used = max(0, total - avail)
        cached = min(vals.get("Cached", 0), used)
        return used, total, cached

    def _disk_read_mb(self, procfs, now):
        """Read throughput in MB/s from the /proc/diskstats sectors-read delta, summed over the whole
        devices (partitions are counted by their device and skipped). Appends to the disk ring."""
        sectors = 0
        found = False
        try:
            with open(os.path.join(procfs, "diskstats"), "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    parts = line.split()
                    if len(parts) < 6:
                        continue
                    name = parts[2]
                    if name.startswith(("loop", "ram", "dm-", "sr", "zram", "fd")):
                        continue
                    if _DISK_PART_RE.match(name):
                        continue
                    sectors += int(parts[5])
                    found = True
        except (OSError, ValueError):
            return None
        if not found:
            return None
        prev = self._prev_disk
        self._prev_disk = (now, sectors)
        if prev is None:
            return None
        dt = now - prev[0]
        if dt <= 0:
            return None
        mb = (sectors - prev[1]) * 512.0 / dt / 1e6
        mb = max(0.0, mb)
        self._disk_hist.append(round(mb, 1))
        return mb

    def _hardware_static(self):
        gpus = []
        sysfs = getattr(self.args, "sysfs", "/sys") or ""
        if sysfs and self.ui is not None:
            try:
                for g in self.ui.read_gpu_hwmon(sysfs, skip_suspended=True):
                    card = _as_int(g.get("card"))
                    name = None
                    if card is not None:
                        name = _gpu_pci_name(sysfs, card)
                    gpus.append({"name": name or "Intel Arc (card %s)" % (g.get("card") or "?"),
                                 "bus": g.get("bdf") or "",
                                 "index": card if card is not None else len(gpus)})
            except Exception:
                pass
        cpu = ""
        try:
            with open(os.path.join(getattr(self.args, "procfs", "/proc") or "/proc", "cpuinfo"),
                      "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    if line.startswith("model name"):
                        cpu = line.split(":", 1)[1].strip()
                        break
        except OSError:
            pass
        return {"gpus": gpus, "cpu_name": cpu}

    # ---- SSE ----

    def _wait_version(self, last, timeout):
        """Waits until the frame version moves past `last`; returns it, or None on timeout."""
        end = time.monotonic() + timeout
        with self._cv:
            while self._version == last and not self._stop.is_set():
                left = end - time.monotonic()
                if left <= 0:
                    return None
                self._cv.wait(min(left, 1.0))
            if self._version != last:
                return self._version
            return None

    def _stream_sse(self, h, t0, pack):
        """The shared SSE loop: one frame now, then each change, heartbeats when idle."""
        if not self._clients.acquire(blocking=False):
            h._err(503, "too many open streams", "server_error")
            return h._log(503, None, t0)
        try:
            h.send_response(200)
            for k, v in SECURITY_HEADERS.items():
                h.send_header(k, v)
            h.send_header("Content-Type", "text/event-stream")
            h.send_header("Connection", "close")
            h.end_headers()
            h.close_connection = True
            last = -1
            while not self._stop.is_set():
                v = self._wait_version(last, HEARTBEAT_S)
                if v is None:
                    h.wfile.write(b": heartbeat\n\n")
                    continue
                data = pack()
                if data is None:
                    continue
                h.wfile.write(b"event: state\ndata: " + data + b"\n\n")
                last = v
        except (OSError, ValueError):
            pass                     # the client went away
        finally:
            self._clients.release()

    def _pack_state(self):
        with self._cv:
            frame = self._frame
        if frame is None:
            return None
        return json.dumps(frame).encode()

    # ---- routing ----

    def owns(self, path, command):
        if command in ("GET", "HEAD"):
            if path in _PAGE_PATHS or path.startswith("/api/") \
                    or path.startswith("/web/") or path.startswith("/fonts/"):
                return True
        if command == "POST" and (path in _CONTROL_PATHS or path == "/api/monitor/clear"
                                  or path in ("/api/pricing", "/api/totals-reset")
                                  or path.startswith("/api/config/") or path.startswith("/api/salty/")):
            return True
        return False

    def dispatch(self, h, path, n, keep_close, t0):
        if path.startswith("/web/") or path.startswith("/fonts/"):
            return self._serve_asset(h, path, t0)
        if path in _PAGE_PATHS and h.command in ("GET", "HEAD"):
            return self._serve_index(h, t0)
        if h.command == "POST" and path in _CONTROL_PATHS:
            return self._control(h, path, n, keep_close, t0)
        if not h._authorized():
            h._err(401, "invalid or missing API key", "authentication_error", {"WWW-Authenticate": "Bearer"})
            return h._log(401, None, t0)
        if path == "/api/state/stream":
            return self._stream_state(h, t0)
        if path == "/api/health" or path == "/api/ping":
            up = any(b.up for b in self.pool.backends)
            h._send(200 if up else 503, {"status": "ok" if up else "no healthy copy"},
                    extra=dict(SECURITY_HEADERS))
            return h._log(200 if up else 503, None, t0)
        query = urllib.parse.parse_qs(urllib.parse.urlparse(h.path).query)
        if self.monitor is not None and path in ("/api/monitor", "/api/monitor/clear"):
            st = self.monitor.handle(h, path, query, b"")
            if st is not None:
                return h._log(st, None, t0)
        if self.logs is not None and path in ("/api/logs", "/api/logs/stream"):
            st = self.logs.handle(h, path, query, b"")   # the stream variant writes its own SSE headers
            if st is not None:
                return h._log(st, None, t0)
        if self.config is not None and (path.startswith("/api/config/") or path.startswith("/api/salty/")):
            st, raw = self._read_body(h, n, keep_close, t0, 1048576)
            if st is not None:
                return h._log(st, None, t0)
            body = {}
            if raw:
                try:
                    body = json.loads(raw.decode("utf-8"))
                except (ValueError, UnicodeDecodeError):
                    h._err(400, "invalid JSON body", "invalid_request_error")
                    return h._log(400, None, t0)
            st = self.config.handle(h, path, query, body)
            if st is not None:
                return h._log(st, None, t0)
        if self.state is not None and path in ("/api/pricing", "/api/totals-reset"):
            st, raw = self._read_body(h, n, keep_close, t0, 65536)
            if st is not None:
                return h._log(st, None, t0)
            st = self.state.handle(h, path, query, raw)   # the module JSON-parses the bytes itself
            if st is not None:
                return h._log(st, None, t0)
        if self.docs is not None and path.startswith("/api/docs/"):
            st = self.docs.handle(h, path, query, b"")
            if st is not None:
                return h._log(st, None, t0)
        h._err(404, "not available in this build", "NotFoundError")
        return h._log(404, None, t0)

    def _stream_state(self, h, t0):
        self._stream_sse(h, t0, self._pack_state)
        return h._log(200, None, t0)

    def _serve_index(self, h, t0):
        try:
            with open(os.path.join(UI_DIR, "index.html"), "rb") as f:
                raw = f.read()
        except OSError:
            h._err(404, "the Basalt UI is not installed at scripts/ui-basalt", "NotFoundError")
            return h._log(404, None, t0)
        h._send(200, raw=raw, ctype="text/html; charset=utf-8", extra=dict(SECURITY_HEADERS))
        return h._log(200, None, t0)

    def _serve_asset(self, h, path, t0):
        # directory-based asset server: the name is resolved inside UI_DIR only (no traversal),
        # the extension must be on the whitelist, O_NOFOLLOW where the platform has it.
        rel = path[len("/web/"):] if path.startswith("/web/") else path[len("/fonts/"):]
        if not rel or ".." in rel.split("/") or "\\" in rel:
            h._err(404, "not found", "NotFoundError")
            return h._log(404, None, t0)
        root = os.path.join(UI_DIR, "fonts") if path.startswith("/fonts/") else UI_DIR
        full = os.path.join(root, rel)
        ext = os.path.splitext(full)[1].lower()
        ctype = ASSET_TYPES.get(ext)
        if ctype is None or os.path.commonpath([os.path.realpath(root), os.path.realpath(full)]) != os.path.realpath(root):
            h._err(404, "not found", "NotFoundError")
            return h._log(404, None, t0)
        try:
            with open(full, "rb") as f:
                raw = f.read()
        except OSError:
            h._err(404, "not found", "NotFoundError")
            return h._log(404, None, t0)
        h._send(200, raw=raw, ctype=ctype, extra=dict(SECURITY_HEADERS))
        return h._log(200, None, t0)

    def _read_body(self, h, n, keep_close, t0, cap):
        """Read a capped POST body like _control does. (None, raw) on success; (status, None)
        when the request was answered (400 too-large / client-gone) and dispatch must stop."""
        if n > cap:
            h._err(400, "send a small JSON body", "invalid_request_error")
            return 400, None
        if n == 0:
            h.close_connection = keep_close
            return None, b""
        raw = h.rfile.read(n)
        if len(raw) != n:
            h.close_connection = True
            return "client-gone", None
        h.close_connection = keep_close
        return None, raw

    def _control(self, h, path, n, keep_close, t0):
        # the body is read only after the key check and capped small; {model: id} is accepted and
        # ignored (B-Line's copies are named, not modelled - one copy serves the served model).
        if not h._authorized():
            h._err(401, "invalid or missing API key", "authentication_error", {"WWW-Authenticate": "Bearer"})
            return h._log(401, None, t0)
        if n > 4096:
            h._err(400, "send a small JSON body ({\"model\": ...} is fine)", "invalid_request_error")
            return h._log(400, None, t0)
        if n > 0:
            raw = h.rfile.read(n)
            if len(raw) != n:
                h.close_connection = True
                return h._log("client-gone", None, t0)
            try:
                json.loads(raw.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                h._err(400, "invalid JSON body", "invalid_request_error")
                return h._log(400, None, t0)
        # an empty body is fine too: {model: id} is only Basalt's way of naming the model
        h.close_connection = keep_close
        life = getattr(self.pool, "lifecycle", None)
        life_on = life is not None and life.enabled
        if path in ("/v1/load", "/wake"):
            if not life_on:
                h._send(200, {"status": "ready"}, extra=dict(SECURITY_HEADERS))
                return h._log(200, None, t0)
            threading.Thread(target=self._wake_bg, daemon=True, name="basalt-wake").start()
            h._send(202, {"status": "waking"}, extra=dict(SECURITY_HEADERS))
            return h._log(202, None, t0)
        # /v1/unload and /sleep: park the copy (Basalt's unload/sleep both mean "not on the GPU")
        if not life_on:
            h._send(200, {"unloaded": {}}, extra=dict(SECURITY_HEADERS))
            return h._log(200, None, t0)
        res = self.pool.sleep_all(reason="manual")
        h._send(200, {"unloaded": res}, extra=dict(SECURITY_HEADERS))
        return h._log(200, None, t0)

    def _wake_bg(self):
        try:
            self.pool.wake_any()
        except Exception:
            pass                     # the state frame reports the outcome (waking -> ready/failed)


def sys_stderr(msg):
    sys.stderr.write("bline_basalt: %s\n" % msg)
    sys.stderr.flush()