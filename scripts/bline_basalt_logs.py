#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 nxtlvltech. B-Line, built on Niluthon's Xenithium; Apache-2.0 (see LICENSE, NOTICE).
#
# bline_basalt_logs.py - the Basalt console's log tail: GET /api/logs and GET /api/logs/stream.
#
# It watches $BLINE_HOME/logs/*.log (bline-ctl.sh writes copy*.log for the engine copies, plus
# router.log, ui.log and supervisor.log) from a daemon thread, parses every line into the frontend's
# shape {id, t, src, lvl, msg} and keeps a bounded ring of recent lines in memory. The ring is what
# both endpoints answer from:
#
#   GET /api/logs?after=<int>  one JSON object: {lines, next, instance_id, reset, dropped}
#   GET /api/logs/stream       the same object as SSE "data:" frames (plus heartbeats when idle)
#
# The frontend (scripts/ui-basalt/app.js + logs.js) is the contract: it connects to api/logs/stream
# with a Bearer key, re-connects with ?after=<last seen id>&instance=<instance_id>, treats a frame
# as a reset when data.reset is true or data.instance_id changed, filters lines by line.id > last
# seen id, sets lastLog = data.next after every frame, and shows a warning line whenever data.dropped
# is non-zero. So: ids are monotonic and never reused, `next` is the id of the newest line ever
# emitted (0 when nothing was), `dropped` counts lines lost from the ring (buffer overflow, rotation
# or reset) since the client's position, and `reset` is reported once per reset event.
#
# Loaded by the console via importlib.util.spec_from_file_location - stdlib only, no package
# imports, Python 3.8+. One public class: BasaltLogs(console, sec).

import collections
import hashlib
import json
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone

# ---- tunables ----
POLL_INTERVAL_S = 1.5          # the tail thread wakes this often (spec: every 1-2 s)
HEARTBEAT_S = 15.0             # an SSE comment line when idle, like the console's state stream
TAIL_KEEP = 256 * 1024         # keep at most this much per file: the initial window and the
                               # jump-to-tail size after a burst or a rotation (spec: ~256 KiB)
MAX_BURST = 4 * 1024 * 1024    # a single poll never reads more than this; beyond it we jump to
                               # the tail window and count the gap as dropped
PENDING_CAP = 1024 * 1024      # an incomplete trailing line longer than this is discarded
LINE_CAP = 1024 * 1024         # a single emitted line is capped at this many bytes
RING_MAX_LINES = 2000          # the emitted-line ring: at most this many ...
RING_MAX_BYTES = 1024 * 1024   # ... or this many message bytes, oldest first evicted
DROPS_KEEP = 256               # drop events kept for the "since the client's position" arithmetic
RESETS_KEEP = 64               # reset markers kept (id the ring had reached at reset time)

# level words: ERROR/CRITICAL/FATAL -> err, WARN(ING) -> warn, else info (spec section 1 #3)
_RE_ERR = re.compile(rb"(?i)\b(error|critical|fatal)\b")
_RE_WARN = re.compile(rb"(?i)\b(warn|warning)\b")

# leading timestamps: "2026-12-29 12:34:56" / ISO with T, fraction and zone (supervisor.log,
# python logging), and vLLM-style "12-29 12:34:56.123456" (engine copies). No match -> mtime.
_TS_ISO = re.compile(rb"^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}:\d{2})(?:[.,](\d{1,9}))?(Z|[+-]\d{2}:?\d{2})?")
_TS_MD = re.compile(rb"^(\d{2}-\d{2})[ T](\d{2}:\d{2}:\d{2})(?:[.,](\d{1,9}))?")


def _query_first(query, key):
    """parse_qs values are lists; hand back the first one (or None)."""
    if not query:
        return None
    v = query.get(key)
    if isinstance(v, (list, tuple)):
        v = v[0] if v else None
    return v


def _query_int(query, key):
    v = _query_first(query, key)
    if v is None:
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _src_of(name):
    """copy*.log -> the engine copies, router.log -> the server, everything else is raw."""
    if name == "router.log":
        return "srv"
    if name.startswith("copy") and name.endswith(".log"):
        return "eng"
    return "raw"


def _level_of(raw):
    if _RE_ERR.search(raw):
        return "err"
    if _RE_WARN.search(raw):
        return "warn"
    return "info"


def _epoch_from_line(raw, mtime):
    """A leading timestamp when the line has one, else the file's mtime (spec section 1 #3)."""
    m = _TS_ISO.match(raw)
    if m:
        try:
            s = m.group(1).decode("ascii") + " " + m.group(2).decode("ascii")
            fmt = "%Y-%m-%d %H:%M:%S"
            if m.group(3):
                s += "." + m.group(3)[:6].decode("ascii").ljust(6, "0")
                fmt += ".%f"
            dt = datetime.strptime(s, fmt)
            tz = m.group(4)
            if tz:
                if tz == b"Z":
                    return dt.replace(tzinfo=timezone.utc).timestamp()
                tzs = tz.decode("ascii")
                sign = -1 if tzs[0] == "-" else 1
                tzs = tzs[1:].replace(":", "")
                dt -= sign * timedelta(hours=int(tzs[:2]), minutes=int(tzs[2:4] or 0))
                return dt.replace(tzinfo=timezone.utc).timestamp()
            return dt.timestamp()
        except (ValueError, OverflowError, OSError):
            pass
    m = _TS_MD.match(raw)
    if m:
        try:
            s = m.group(1).decode("ascii") + " " + m.group(2).decode("ascii")
            fmt = "%m-%d %H:%M:%S"
            if m.group(3):
                s += "." + m.group(3)[:6].decode("ascii").ljust(6, "0")
                fmt += ".%f"
            year = time.localtime().tm_year
            for y in (year, year - 1):     # a MM-DD stamp near the year boundary may belong to
                try:                       # last year; prefer the most recent past reading
                    dt = datetime.strptime("%d %s" % (y, s), "%Y " + fmt)
                except ValueError:
                    continue
                ts = dt.timestamp()
                if ts <= time.time() + 86400:
                    return ts
        except (ValueError, OverflowError, OSError):
            pass
    return mtime


class BasaltLogs:
    """The log tail for the Basalt console: one instance, wired into the console's dispatch.

    Public surface (what the console author needs):
      BasaltLogs(console, sec)   sec is the SECURITY_HEADERS dict from bline_basalt.py; it is
                                 copied into every response via extra=dict(sec).
      .handle(h, path, query, body)   route "/api/logs" and "/api/logs/stream"; returns the HTTP
                                 status sent, or None for any other path (the console falls
                                 through to its 404). Never raises.
      .stream_logs(h, query=None)     the full SSE stream itself (headers + frames + heartbeats),
                                 for a dispatch that wants to delegate directly; returns the
                                 status (200, or 503 when the console's stream semaphore is full).
      .stop()                     wake the tail thread and join it (the thread also exits on
                                 console._stop).

    A daemon thread named "basalt-logs" polls the log directory every ~1.5 s. All mutable state
    lives under one lock (the tail thread, the JSON endpoint and every SSE stream share it).
    """

    def __init__(self, console, sec):
        self._console = console
        self._sec = dict(sec) if sec else {}
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._own_stop = threading.Event()

        # where the logs live: args.bline_home, else $BLINE_HOME, else ~/.local/share/bline
        home = getattr(getattr(console, "args", None), "bline_home", None) \
            or os.environ.get("BLINE_HOME") \
            or os.path.expanduser(os.path.join("~", ".local", "share", "bline"))
        self._log_dir = os.path.join(str(home), "logs")

        # instance_id: stable for this console process (hash of the log-dir path + start time).
        # The frontend treats a changed instance_id as a server restart, so it must not wobble.
        started = getattr(console, "_started", None) or time.time()
        base = self._log_dir
        try:
            if os.path.isdir(base):
                base = os.path.realpath(base)
        except OSError:
            pass
        self._instance_id = hashlib.sha256(
            ("%s|%s" % (base, started)).encode("utf-8", "replace")).hexdigest()[:16]

        # ring of emitted lines (dicts with exactly id/t/src/lvl/msg) + the bookkeeping around it
        self._ring = collections.deque()
        self._ring_bytes = 0
        self._next_id = 1               # ids are assigned from 1 and never reused or reset
        self._drops = []                # [(highest evicted id, count)] - what a client at position
        self._resets = []               # [last id emitted before the reset] - for the GET reset flag
        self._reset_epoch = 0           # bumped on every reset event; SSE streams watch it
        self._files = {}                # path -> {ident, pos, pending}
        self._dir_id = None             # (st_dev, st_ino) of the log dir, None until first seen

        self._thread = threading.Thread(target=self._poll_loop, daemon=True, name="basalt-logs")
        self._thread.start()

    # ---- lifecycle ----

    def stop(self):
        self._own_stop.set()
        with self._cond:
            self._cond.notify_all()
        try:
            self._thread.join(timeout=3)
        except RuntimeError:
            pass

    def _stopping(self):
        ev = getattr(self._console, "_stop", None)
        if ev is not None and ev.is_set():
            return True
        return self._own_stop.is_set()

    # ---- routing (the console's dispatch calls handle) ----

    def handle(self, h, path, query, body):
        try:
            if path == "/api/logs":
                return self._handle_get(h, query)
            if path == "/api/logs/stream":
                return self.stream_logs(h, query)
            return None
        except Exception:
            try:
                h._err(500, "log tail failed", "InternalServerError")
            except Exception:
                pass
            return 500

    def _handle_get(self, h, query):
        after = _query_int(query, "after")
        pos = after if (after is not None and after >= 0) else 0
        # a client starting from the beginning (after absent/0) has missed nothing yet: past drop
        # events are not its loss, so it only hears about drops recorded from now on
        fresh = after is None or after <= 0
        with self._lock:
            lines = [r for r in self._ring if r["id"] > pos]
            if fresh:
                dropped = 0
            else:
                # evicted ids are contiguous, so what THIS client missed is min(count, last-pos):
                # a client far behind the marker does not hear about the whole event, only its loss
                dropped = sum(min(n, last_id - pos)
                              for (last_id, n) in self._drops if last_id > pos)
            reset = (not fresh) and any(pos < rid for rid in self._resets)
            obj = {"lines": lines,
                   "next": self._next_id - 1,
                   "instance_id": self._instance_id,
                   "reset": reset,
                   "dropped": dropped}
        h._send(200, obj, extra=dict(self._sec))
        return 200

    # ---- the SSE stream ----

    def stream_logs(self, h, query=None):
        """The full log SSE: headers, one frame immediately, then each change, heartbeats when
        idle. Returns the status sent (200, 503 when the console's stream cap is hit, 500 when
        something failed before the headers went out). Never raises."""
        headers_sent = False
        sem = getattr(self._console, "_clients", None)
        got_sem = False
        try:
            if sem is not None and not sem.acquire(blocking=False):
                h._err(503, "too many open streams", "server_error")
                return 503
            got_sem = True
            h.send_response(200)
            for k, v in self._sec.items():
                h.send_header(k, v)
            h.send_header("Content-Type", "text/event-stream")
            h.send_header("Connection", "close")
            h.end_headers()
            h.close_connection = True
            headers_sent = True
        except Exception:
            if got_sem and sem is not None:
                try:
                    sem.release()
                except Exception:
                    pass
            if not headers_sent:
                try:
                    h._err(500, "log stream failed", "InternalServerError")
                except Exception:
                    pass
                return 500
            return 200
        try:
            self._sse_loop(h, query)
        except (OSError, ValueError):
            pass                       # the client went away
        except Exception:
            if not headers_sent:
                try:
                    h._err(500, "log stream failed", "InternalServerError")
                except Exception:
                    pass
                return 500
        finally:
            if sem is not None:
                try:
                    sem.release()
                except Exception:
                    pass
        return 200

    def _sse_loop(self, h, query):
        after = _query_int(query, "after")
        sent_id = after if (after is not None and after >= 0) else 0
        # drop-event watermark: a drop marker is reported to this connection once, not on every
        # frame (the frontend appends a warning line per non-zero dropped, and re-reporting the
        # same marker would also spin this loop). A brand-new client (no after) starts behind
        # nothing, so its watermark begins at the newest marker that exists when it connects.
        drop_wm = None
        epoch = self._reset_epoch
        first = True
        idle_at = time.monotonic() + HEARTBEAT_S
        while not self._stopping():
            data = None
            reset = False
            with self._lock:
                if drop_wm is None:
                    drop_wm = sent_id if after is not None and after > 0 else \
                        max((lid for (lid, _n) in self._drops), default=0)
                counted = [(lid, n) for (lid, n) in self._drops
                           if lid > sent_id and lid > drop_wm]
                # this connection's own loss per marker, not the whole event (sent_id is still
                # the pre-advance position here, so a frame carrying lines also carries its drops)
                dropped = sum(min(n, lid - sent_id) for (lid, n) in counted)
                if counted:
                    drop_wm = max(lid for (lid, _n) in counted)
                lines = [r for r in self._ring if r["id"] > sent_id]
                if lines:
                    sent_id = lines[-1]["id"]
                if self._reset_epoch != epoch:
                    reset = True
                    epoch = self._reset_epoch
                was_first = first
                if first:
                    # a reconnecting client that is behind a reset must be told to start over;
                    # a brand-new connection (no after) has an empty log anyway
                    if after is not None and after > 0 and any(after < rid for rid in self._resets):
                        reset = True
                    first = False
                if was_first or lines or reset or dropped:
                    obj = {"lines": lines,
                           "next": self._next_id - 1,
                           "instance_id": self._instance_id,
                           "reset": reset,
                           "dropped": dropped}
                    data = json.dumps(obj, separators=(",", ":")).encode("utf-8", "replace")
            if data is not None:
                h.wfile.write(b"data: " + data + b"\n\n")
                idle_at = time.monotonic() + HEARTBEAT_S
                continue
            # idle: wait for the tail thread to publish new lines, heartbeat when the wait runs out
            with self._cond:
                left = idle_at - time.monotonic()
                if left > 0 and not self._stopping():
                    self._cond.wait(min(left, 1.0))
            if time.monotonic() >= idle_at and not self._stopping():
                h.wfile.write(b": heartbeat\n\n")
                idle_at = time.monotonic() + HEARTBEAT_S

    # ---- the tail thread ----

    def _poll_loop(self):
        while not self._stopping():
            try:
                self._poll_once()
            except Exception:
                pass                   # a bad poll must not kill the tail
            if self._own_stop.wait(POLL_INTERVAL_S):
                break

    def _poll_once(self):
        dir_id = None
        names = []
        try:
            st = os.stat(self._log_dir)
            dir_id = (st.st_dev, st.st_ino)
            try:
                names = sorted(n for n in os.listdir(self._log_dir) if n.endswith(".log"))
            except OSError:
                names = []
        except OSError:
            dir_id = None
        with self._cond:
            if self._dir_id is not None and dir_id != self._dir_id:
                # the log dir was removed or replaced: the tail starts over
                self._do_reset()
                self._dir_id = dir_id
                self._cond.notify_all()
                if dir_id is None:
                    return
            elif dir_id is not None:
                self._dir_id = dir_id
            new = False
            seen = set()
            for name in names:
                seen.add(name)
                if self._poll_file(name):
                    new = True
            for name in [n for n in self._files if n not in seen]:
                del self._files[name]
            if new:
                self._cond.notify_all()

    def _do_reset(self):
        # everything still in the ring was never necessarily delivered: count it as dropped,
        # then clear. Ids keep climbing (they are never reused), so a client that resets its
        # position simply re-reads the fresh ring.
        n = len(self._ring)
        if n:
            self._drops.append((self._next_id - 1, n))
            del self._drops[:-DROPS_KEEP]
        self._ring.clear()
        self._ring_bytes = 0
        self._files.clear()
        self._resets.append(self._next_id - 1)
        del self._resets[:-RESETS_KEEP]
        self._reset_epoch += 1

    def _record_drop(self, last_id, n):
        if n > 0:
            self._drops.append((last_id, n))
            del self._drops[:-DROPS_KEEP]

    def _poll_file(self, name):
        """One file's new bytes -> parsed lines in the ring. Returns True when lines were added.
        Caller holds the lock."""
        path = os.path.join(self._log_dir, name)
        try:
            st = os.stat(path)
        except OSError:
            return False
        if not os.path.isfile(path):
            return False
        prev = self._files.get(name)
        ident = (st.st_dev, st.st_ino)
        if prev is not None and prev["ident"] != ident:
            prev = None                       # rotated under us: treat the new file as fresh
        if prev is None:
            # first sighting: the tail window only (a huge history is not the console's job);
            # the skipped head is the initial window, not a loss, so it is not counted
            prev = {"ident": ident, "pos": max(0, st.st_size - TAIL_KEEP), "pending": b""}
            self._files[name] = prev
        elif st.st_size < prev["pos"]:
            # truncated in place: the gap is gone and its size is unknown - one drop marker
            self._record_drop(self._next_id - 1, 1)
            prev["pos"] = 0
            prev["pending"] = b""
            prev["ident"] = ident
        if st.st_size <= prev["pos"]:
            return False
        start = prev["pos"]
        want = st.st_size - start
        if want > MAX_BURST:
            # a burst far bigger than one poll: keep the tail window, mark the gap as dropped
            self._record_drop(self._next_id - 1, 1)
            start = max(0, st.st_size - TAIL_KEEP)
            want = st.st_size - start
        try:
            with open(path, "rb") as f:
                f.seek(start)
                chunk = f.read(want)
        except OSError:
            return False
        if not chunk:
            return False
        prev["pos"] = st.st_size
        prev["ident"] = ident
        data = prev["pending"] + chunk
        parts = data.split(b"\n")
        prev["pending"] = parts.pop()
        if len(prev["pending"]) > PENDING_CAP:
            # an incomplete line that never ends: discard it rather than grow forever
            self._record_drop(self._next_id - 1, 1)
            prev["pending"] = b""
        new = False
        for lb in parts:
            if not lb.strip():
                continue
            if len(lb) > LINE_CAP:
                lb = lb[:LINE_CAP]
            raw = lb.rstrip(b"\r")
            rec = {"id": self._next_id,
                   "t": _epoch_from_line(raw, st.st_mtime),
                   "src": _src_of(name),
                   "lvl": _level_of(raw),
                   "msg": raw.decode("utf-8", errors="replace")}
            self._next_id += 1
            self._ring.append(rec)
            self._ring_bytes += len(rec["msg"])
            new = True
        # evict the oldest lines beyond the ring caps; the highest evicted id is what a client
        # behind that id can no longer be served
        k = 0
        last_evicted = 0
        while self._ring and (len(self._ring) > RING_MAX_LINES or self._ring_bytes > RING_MAX_BYTES):
            old = self._ring.popleft()
            self._ring_bytes -= len(old["msg"])
            last_evicted = old["id"]
            k += 1
        if k:
            self._record_drop(last_evicted, k)
        return new