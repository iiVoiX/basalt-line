#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 nxtlvltech. B-Line, built on Niluthon's Xenithium; Apache-2.0 (see LICENSE, NOTICE).
#
# bline_basalt_monitor.py - the Requests recorder and the /api/monitor endpoints of the Basalt
# console. The router's _forward() hook calls the recorder's public methods (begin / first_token /
# finish) for every /v1/chat/completions and /v1/completions request; the Requests view in
# scripts/ui-basalt/monitor.js polls the endpoints this module answers:
#
#   GET  api/monitor           {"requests": [Req...], "capacity": int, "in_flight": int}
#   GET  api/monitor?id=<id>   a single Req, or 404
#   POST api/monitor/clear     {"cleared": N}  (N = entries removed; live ones stay, so a request
#                              that is still running comes straight back on the next poll)
#
# The Req dict follows the Basalt contract read off monitor.js: id, state, started_at, wallclock_s,
# http_status, model, path, stream, first_token_s, usage, timings, input (the RAW request body as a
# JSON string), response, output, reasoning, tool_calls, tools, response_format, and the *_truncated
# flags the reader shows. tools[].params is always an array (monitor.js reads t.params.length with
# no null guard).
#
# Loaded by the console (bline_basalt.py) via importlib.util - not a package, stdlib only, and it
# never touches the network: capacity comes from the pool and the per-copy /metrics dicts the
# console already scrapes (console._metrics_of). Python 3.8+.


import collections
import json
import threading
import time
import uuid

RING_LEN = 200                # recorded requests kept (the view polls; 200 covers a busy minute)
INPUT_CAP = 64 * 1024         # ~64 KiB of the request body stored per record (input_truncated flags a cut)
RESPONSE_CAP = 64 * 1024      # ~64 KiB of a plain (non-stream) response body stored per record
OUTPUT_CAP = 64 * 1024        # ~64 KiB of assistant text / reasoning stored per record

LIVE_STATES = ("queued", "generating")

# per-copy slot capacity, in preference order, from the /metrics scrape the console keeps on the
# backend (b.metrics via console._metrics_of). "xenithium:request_slots" is the gauge the state
# frame already reads as the copy's total slots.
_METRIC_CAPACITY_KEYS = ("xenithium:max_num_seqs", "vllm:max_num_seqs", "xenithium:request_slots")


def _num(v):
    """A real number or None (bools are not numbers here)."""
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _text_of(v):
    """Message content as text: a string as-is, a list of content blocks joined by their text."""
    if isinstance(v, str):
        return v
    if isinstance(v, list):
        parts = []
        for p in v:
            if isinstance(p, dict):
                t = p.get("text")
                if isinstance(t, str):
                    parts.append(t)
        return "".join(parts)
    return None


def _parse_json_obj(raw):
    """json.loads to a dict, or None for anything malformed (missing, cut, not an object)."""
    if raw is None:
        return None
    try:
        if isinstance(raw, (bytes, bytearray)):
            obj = json.loads(bytes(raw).decode("utf-8", "replace"))
        elif isinstance(raw, str):
            obj = json.loads(raw)
        else:
            return None
        return obj if isinstance(obj, dict) else None
    except (ValueError, UnicodeDecodeError, RecursionError):
        return None


def _coerce_tail(tail):
    """The finish() tail (buffered SSE data lines or a JSON body) as one bytes blob.

    Tolerates None, str, bytes/bytearray/memoryview, and a list of any of those (the router may
    hand over the chunks it buffered rather than the joined buffer).
    """
    if tail is None:
        return b""
    if isinstance(tail, (bytes, bytearray, memoryview)):
        return bytes(tail)
    if isinstance(tail, str):
        return tail.encode("utf-8", "replace")
    if isinstance(tail, (list, tuple)):
        out = []
        for part in tail:
            if isinstance(part, (bytes, bytearray, memoryview)):
                out.append(bytes(part))
            elif isinstance(part, str):
                out.append(part.encode("utf-8", "replace"))
        return b"".join(out)
    return b""


def _looks_like_sse(data):
    """True when at least one line of the tail starts with "data:" (an SSE body).

    A plain JSON answer whose text merely contains "data:" is NOT SSE (its lines start with the
    JSON syntax), so this keeps the two readers apart without trusting the stream flag alone.
    """
    for line in data.split(b"\n"):
        if line.strip().startswith(b"data:"):
            return True
    return False


def _sse_data_lines(data):
    """The payload of every "data:" line of an SSE tail, in order.

    Heartbeat comments, event:/id:/retry: lines and the "[DONE]" sentinel are skipped. A tail that
    was cut mid-line yields a payload that simply fails to parse downstream - that is the point of
    the tolerant parser.
    """
    for line in data.split(b"\n"):
        line = line.strip()
        if not line.startswith(b"data:"):
            continue
        payload = line[len(b"data:"):].strip()
        if not payload or payload == b"[DONE]":
            continue
        yield payload


def _error_message(e):
    """The message of an engine error object ({"error": {...}} or a bare {"message": ...})."""
    if isinstance(e, dict):
        m = e.get("message")
        if isinstance(m, str) and m:
            return m
        if m is not None:
            return str(m)
    elif isinstance(e, str) and e:
        return e
    return None


def _merge_tool_calls(calls, tcs):
    """Fold one chunk's tool_calls into the accumulated list.

    Streaming pieces repeat the same slot (by "index", or by "id"); a non-stream message lists each
    call once. Anything unmatched is appended. Each entry: {"id", "name", "arguments"}.
    """
    if not isinstance(tcs, list):
        return
    for tc in tcs:
        if not isinstance(tc, dict):
            continue
        fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
        name = fn.get("name") or tc.get("name")
        args = fn.get("arguments")
        if args is None:
            args = tc.get("arguments")
        tid = tc.get("id")
        idx = tc.get("index")
        target = None
        if isinstance(idx, int) and not isinstance(idx, bool) and 0 <= idx < len(calls):
            cand = calls[idx]
            if not tid or not cand.get("id") or cand.get("id") == tid:
                target = cand
        if target is None and tid:
            for c in calls:
                if c.get("id") == tid:
                    target = c
                    break
        if target is None:
            target = {"id": tid, "name": name, "arguments": ""}
            calls.append(target)
        if name and not target.get("name"):
            target["name"] = name
        if tid and not target.get("id"):
            target["id"] = tid
        if isinstance(args, str) and args:
            target["arguments"] = (target.get("arguments") or "") + args


def parse_response_tail(data, is_stream=False):
    """The tolerant tail parser behind Monitor.finish().

    `data` is the buffered response tail (SSE "data:" lines for a stream, the JSON body otherwise);
    `is_stream` picks the SSE reader. Malformed, missing or half-cut data never raises - unparseable
    lines are counted ("bad") instead. Returns a dict:

      objects          every tail line/body that parsed as a JSON object, in order
      bad              how many lines failed to parse (a stream tail cut mid-line counts as 1)
      usage            the last usage object seen (dict or None; kept as the engine sent it)
      timings          the last timings object seen (dict or None)
      output           assistant text accumulated from the tail (str or None)
      reasoning        reasoning text accumulated from the tail (str or None)
      tool_calls       accumulated [{"id", "name", "arguments"}] list
      error_message    the first engine error message seen (str or None)
      finish_seen      True when a chunk carried a finish_reason
    """
    result = {"objects": [], "bad": 0, "usage": None, "timings": None, "output": None,
              "reasoning": None, "tool_calls": [], "error_message": None, "finish_seen": False}
    data = _coerce_tail(data)
    if not data:
        return result
    payloads = []
    if _looks_like_sse(data):
        for payload in _sse_data_lines(data):
            obj = _parse_json_obj(payload)
            if obj is None:
                result["bad"] += 1
            else:
                payloads.append(obj)
    else:
        obj = _parse_json_obj(data)
        if obj is None:
            result["bad"] += 1
        else:
            payloads.append(obj)
    result["objects"] = payloads
    out_parts = []
    reason_parts = []
    for obj in payloads:
        u = obj.get("usage")
        if isinstance(u, dict):
            result["usage"] = u
        t = obj.get("timings")
        if isinstance(t, dict):
            result["timings"] = t
        if result["error_message"] is None:
            msg = _error_message(obj.get("error"))
            if msg:
                result["error_message"] = msg
        choices = obj.get("choices")
        if isinstance(choices, list):
            for ch in choices:
                if not isinstance(ch, dict):
                    continue
                src = ch.get("delta") if isinstance(ch.get("delta"), dict) else None
                if src is None:
                    src = ch.get("message") if isinstance(ch.get("message"), dict) else None
                if src is not None:
                    piece = _text_of(src.get("content"))
                    if piece:
                        out_parts.append(piece)
                    r = _text_of(src.get("reasoning_content")) or _text_of(src.get("reasoning"))
                    if r:
                        reason_parts.append(r)
                    _merge_tool_calls(result["tool_calls"], src.get("tool_calls"))
                text = ch.get("text")          # the /v1/completions shape
                if isinstance(text, str) and text:
                    out_parts.append(text)
                if ch.get("finish_reason"):
                    result["finish_seen"] = True
    if out_parts:
        result["output"] = "".join(out_parts)
    if reason_parts:
        result["reasoning"] = "".join(reason_parts)
    return result


def _extract_tools(req):
    """The tools the request offered, as the Tools tab reads them.

    OpenAI shape {"type":"function","function":{name, description, parameters}} and the flat /
    Anthropic shape {name, description, input_schema} both land here. params is ALWAYS an array of
    {"name", "type", "required" (bool), "description"} - monitor.js reads t.params.length directly.
    """
    tools = req.get("tools") if isinstance(req, dict) else None
    if not isinstance(tools, list):
        return []
    out = []
    for t in tools:
        if not isinstance(t, dict):
            continue
        fn = t.get("function") if isinstance(t.get("function"), dict) else t
        name = fn.get("name") or t.get("name")
        if not isinstance(name, str) or not name:
            continue
        desc = fn.get("description") or t.get("description") or ""
        if not isinstance(desc, str):
            desc = ""
        schema = fn.get("parameters")
        if not isinstance(schema, dict):
            schema = t.get("input_schema")
        params = []
        if isinstance(schema, dict):
            props = schema.get("properties")
            required = schema.get("required")
            required = set(required) if isinstance(required, list) else set()
            if isinstance(props, dict):
                for pname, pdef in props.items():
                    if not isinstance(pname, str):
                        continue
                    if not isinstance(pdef, dict):
                        pdef = {}
                    ptype = pdef.get("type")
                    params.append({"name": pname,
                                   "type": ptype if isinstance(ptype, str) else "",
                                   "required": pname in required,
                                   "description": pdef.get("description") if isinstance(pdef.get("description"), str) else ""})
        out.append({"name": name, "description": desc, "params": params})
    return out


def _response_format_of(req):
    """The response_format as a short string for the detail pane ("json_object", ...), or None."""
    rf = req.get("response_format") if isinstance(req, dict) else None
    if isinstance(rf, str) and rf:
        return rf
    if isinstance(rf, dict):
        t = rf.get("type")
        if isinstance(t, str) and t:
            return t
        try:
            return json.dumps(rf, separators=(",", ":"))[:200]
        except (ValueError, TypeError):
            return None
    return None


def _usage_tokens(usage, *names):
    """The first integer-valued token count under any of `names`, or None."""
    if not isinstance(usage, dict):
        return None
    for n in names:
        v = _num(usage.get(n))
        if v is not None:
            try:
                return int(v)
            except (TypeError, ValueError, OverflowError):
                pass
    return None


class Monitor:
    """The Requests recorder and the /api/monitor endpoints.

    Constructor: Monitor(console, sec) where `console` is the BasaltConsole (pool, _metrics_of are
    read for the capacity figure) and `sec` the SECURITY_HEADERS dict copied onto every response.

    The recorder side (begin / first_token / finish) is called from the router's _forward hook on
    its own threads; the endpoint side (handle) from the HTTP threads. One threading.Lock guards
    the ring, the id index and the per-request timing metadata. No background threads, no network.
    """

    def __init__(self, console, sec):
        self._console = console
        self._sec = dict(sec) if isinstance(sec, dict) else {}
        self._lock = threading.Lock()
        self._ring = collections.deque(maxlen=RING_LEN)   # oldest first
        self._index = {}                                  # rid -> record (kept in sync with the ring)
        self._meta = {}                                   # rid -> {"t0": float, "t_first": float|None}

    # ---- the recorder (router-side hook) ----

    def begin(self, rid, method, path, model, stream, input_body, backend):
        """Record the start of a request. Called by the router once a copy has the request.

        `input_body` is the raw request bytes; ~64 KiB of it is stored (input_truncated flags a
        cut). The full body is parsed only to lift the tools / response_format for the view.
        """
        try:
            rid = str(rid) if rid else uuid.uuid4().hex
        except Exception:
            rid = uuid.uuid4().hex
        try:
            path = str(path or "")
        except Exception:
            path = ""
        model = model if isinstance(model, str) else ""
        stream = bool(stream)
        raw = input_body if isinstance(input_body, (bytes, bytearray)) else (
            input_body.encode("utf-8", "replace") if isinstance(input_body, str) else b"")
        raw = bytes(raw)
        truncated = len(raw) > INPUT_CAP
        text = raw[:INPUT_CAP].decode("utf-8", "replace")
        req = None if truncated else _parse_json_obj(raw)
        tools = _extract_tools(req)
        response_format = _response_format_of(req)
        t0 = time.time()
        rec = {
            "id": rid,
            "state": "generating",
            "started_at": t0,
            "wallclock_s": None,
            "http_status": None,
            "model": model,
            "path": path,
            "stream": stream,
            "first_token_s": None,
            "usage": None,
            "timings": None,
            "input": text,
            "input_truncated": truncated,
            "response": None,
            "response_truncated": False,
            "output": None,
            "output_truncated": False,
            "reasoning": None,
            "reasoning_truncated": False,
            "tool_calls": [],
            "tool_calls_truncated": False,
            "error": None,
            "tools": tools,
            "response_format": response_format,
        }
        with self._lock:
            if rid in self._index:
                return                      # a duplicate begin for a live id changes nothing
            if len(self._ring) >= RING_LEN:
                evicted = self._ring[0]     # the deque is full: the oldest goes, with its metadata
                self._index.pop(evicted["id"], None)
                self._meta.pop(evicted["id"], None)
            self._ring.append(rec)
            self._index[rid] = rec
            self._meta[rid] = {"t0": t0, "t_first": None}

    def first_token(self, rid):
        """Note the first streamed chunk: first_token_s is the seconds from begin() to now."""
        try:
            rid = str(rid)
        except Exception:
            return
        with self._lock:
            rec = self._index.get(rid)
            meta = self._meta.get(rid)
            if rec is None or meta is None or rec["state"] not in LIVE_STATES:
                return
            if rec["first_token_s"] is None:
                rec["first_token_s"] = round(max(0.0, time.time() - meta["t0"]), 3)
                meta["t_first"] = rec["first_token_s"]

    def finish(self, rid, http_status, ok, chunks_or_tail, reason=None, truncated=False):
        """Complete a record: state completed/error, wallclock_s, usage, timings, output.

        `http_status` is the response status (None when the copy never answered), `ok` False on any
        router-side failure, `chunks_or_tail` the buffered tail: the SSE data lines of a stream or
        the JSON body of a plain answer (bytes, str, or a list of either - all tolerated). Calling
        finish() twice for one id is a no-op the second time (the router may reach the success path
        and the finally block for the same request). `reason` names a router-side failure in a few
        words ("the client disconnected") and replaces the generic error message when the tail
        carries no in-band error of its own. `truncated` True when the router dropped bytes while
        buffering (the answer was larger than the tail window): the record's output/response are
        then marked truncated even when the kept fragment parses cleanly on its own.
        """
        try:
            rid = str(rid) if rid is not None else ""
        except Exception:
            return
        status = None
        try:
            if http_status is not None:
                status = int(http_status)
        except (TypeError, ValueError):
            status = None
        with self._lock:
            rec = self._index.get(rid)
            if rec is None or rec["state"] not in LIVE_STATES:
                return
            meta = self._meta.pop(rid, None)
            t0 = meta["t0"] if meta else rec["started_at"]
            end = time.time()
            rec["wallclock_s"] = round(max(0.0, end - t0), 3)
            rec["http_status"] = status
            failed = (not ok) or (status is not None and status >= 400)
            rec["state"] = "error" if failed else "completed"
            if failed and reason:
                rec["error"] = {"message": str(reason)}
            self._apply_tail(rec, chunks_or_tail, truncated)

    def requests(self):
        """The recorded requests as fresh dicts, newest first (the view opens records[0])."""
        with self._lock:
            return [dict(r) for r in reversed(self._ring)]

    def find(self, rid):
        """One request by id as a fresh dict, or None."""
        try:
            rid = str(rid)
        except Exception:
            return None
        with self._lock:
            rec = self._index.get(rid)
            return dict(rec) if rec is not None else None

    def clear(self):
        """Drop the finished records; the ones still running stay (they come back on the next poll).

        Returns the number of entries removed.
        """
        with self._lock:
            keep = [r for r in self._ring if r["state"] in LIVE_STATES]
            removed = len(self._ring) - len(keep)
            self._ring.clear()
            for r in keep:
                self._ring.append(r)
            self._index = {r["id"]: r for r in keep}
            for dead in [k for k in self._meta if k not in self._index]:
                self._meta.pop(dead, None)
            return removed

    def capacity(self):
        """The pool's request capacity: sum of the per-copy slot gauges, pool slots as the floor."""
        pool = getattr(self._console, "pool", None)
        if pool is None:
            return 0
        backends = list(getattr(pool, "backends", None) or [])
        if not backends:
            # Mirror the build_frame floor: pool slots are the capacity while no copy is up.
            try:
                return int(getattr(pool, "max_inflight", 1) or 1)
            except (TypeError, ValueError):
                return 1
        try:
            per_copy_fallback = int(getattr(pool, "max_inflight", 0) or 0)
        except (TypeError, ValueError):
            per_copy_fallback = 0
        total = 0
        for b in backends:
            cap = None
            m = self._metrics_of(b)
            for key in _METRIC_CAPACITY_KEYS:
                v = _num(m.get(key))
                if v is not None:
                    try:
                        iv = int(v)
                    except (TypeError, ValueError, OverflowError):
                        continue
                    if iv > 0:
                        cap = iv
                        break
            if cap is None:
                cap = max(0, per_copy_fallback)
            total += cap
        return total

    def _metrics_of(self, b):
        """The per-copy /metrics dict the console scrapes, or {} (never raises)."""
        get = getattr(self._console, "_metrics_of", None)
        m = None
        if callable(get):
            try:
                m = get(b)
            except Exception:
                m = None
        if not isinstance(m, dict):
            m = getattr(b, "metrics", None)
        return m if isinstance(m, dict) else {}

    # ---- tail parsing (finish) ----

    def _apply_tail(self, rec, chunks_or_tail, truncated=False):
        """Fold the buffered response tail into a finished record. Called with the lock held."""
        parsed = parse_response_tail(chunks_or_tail, rec["stream"])
        usage = parsed["usage"] if isinstance(parsed["usage"], dict) else None
        timings_src = parsed["timings"] if isinstance(parsed["timings"], dict) else {}
        rec["usage"] = usage

        # timings: whatever the engine sent, plus the two the view always likes to have
        prompt_ms = _num(timings_src.get("prompt_ms"))
        rate = _num(timings_src.get("predicted_per_second"))
        cache_n = _num(timings_src.get("cache_n"))
        if prompt_ms is None and rec["first_token_s"] is not None:
            prompt_ms = round(rec["first_token_s"] * 1000.0)
        if rate is None:
            out_tokens = _usage_tokens(usage, "completion_tokens", "output_tokens")
            first = rec["first_token_s"]
            wall = rec["wallclock_s"]
            if out_tokens and first is not None and wall is not None and wall - first > 0.05:
                rate = round(out_tokens / (wall - first), 2)
        timings = {}
        if cache_n is not None:
            timings["cache_n"] = int(cache_n)
        if rate is not None:
            timings["predicted_per_second"] = rate
        if prompt_ms is not None:
            timings["prompt_ms"] = prompt_ms
        rec["timings"] = timings or None

        # output / reasoning / tool calls
        output = parsed["output"]
        reasoning = parsed["reasoning"]
        calls = parsed["tool_calls"]
        cut = parsed["bad"] > 0            # a tail line that did not parse: the buffer was cut
        if truncated:                      # the router dropped bytes while buffering: partial answer
            cut = True
        if isinstance(output, str) and len(output) > OUTPUT_CAP:
            output = output[:OUTPUT_CAP]
            cut = True
        if isinstance(reasoning, str) and len(reasoning) > OUTPUT_CAP:
            reasoning = reasoning[:OUTPUT_CAP]
            cut = True
        rec["output"] = output if output else None
        rec["output_truncated"] = bool(cut and output)
        rec["reasoning"] = reasoning if reasoning else None
        rec["reasoning_truncated"] = bool(cut and reasoning)
        rec["tool_calls"] = calls
        rec["tool_calls_truncated"] = bool(cut and calls)

        # the raw body: a plain answer keeps it whole (capped); a stream has no single body
        if not rec["stream"]:
            data = _coerce_tail(chunks_or_tail)
            if data:
                if len(data) > RESPONSE_CAP:
                    data = data[:RESPONSE_CAP]
                    rec["response_truncated"] = True
                elif truncated:
                    rec["response_truncated"] = True
                rec["response"] = data.decode("utf-8", "replace")

        # the error turn: an in-band engine error, or the failure the router reported
        if parsed["error_message"]:
            rec["error"] = {"message": parsed["error_message"]}
            if rec["state"] == "completed":
                rec["state"] = "error"
        elif rec["state"] == "error" and not rec.get("error"):
            status = rec["http_status"]
            rec["error"] = {"message": ("the copy answered HTTP %d" % status) if status is not None
                            else "the copy failed before answering"}

    # ---- the endpoints ----

    def handle(self, h, path, query, body):
        """Answer /api/monitor and /api/monitor/clear; None means "not mine" (the console 404s).

        h is the router's handler (uses h._send / h._err), path has no query, query is the
        parse_qs dict, body the request bytes (or b""). Never raises: any failure is a 500.
        """
        try:
            if path == "/api/monitor" or path == "/api/monitor/":
                return self._handle_monitor(h, query)
            if path == "/api/monitor/clear":
                if getattr(h, "command", "GET") != "POST":
                    h._err(405, "use POST", "invalid_request_error", {"Allow": "POST"})
                    return 405
                n = self.clear()
                h._send(200, {"cleared": n}, extra=dict(self._sec))
                return 200
            return None
        except Exception:
            try:
                h._err(500, "the monitor failed to answer", "InternalServerError")
            except Exception:
                pass
            return 500

    def _handle_monitor(self, h, query):
        rid = None
        if isinstance(query, dict):
            v = query.get("id")
            if isinstance(v, list):
                v = v[0] if v else None
            if isinstance(v, str) and v:
                rid = v
        if rid is not None:
            rec = self.find(rid)
            if rec is None:
                h._err(404, "no such request", "NotFoundError")
                return 404
            h._send(200, rec, extra=dict(self._sec))
            return 200
        reqs = self.requests()
        in_flight = sum(1 for r in reqs if r["state"] == "generating")
        h._send(200, {"requests": reqs, "capacity": self.capacity(), "in_flight": in_flight},
                extra=dict(self._sec))
        return 200