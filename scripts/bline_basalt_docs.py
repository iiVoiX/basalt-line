#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 nxtlvltech. B-Line, built on Niluthon's Xenithium; Apache-2.0 (see LICENSE, NOTICE).
#
# bline_basalt_docs.py - the Basalt console's docs endpoints (spec section 1, items 9-10):
#
#   GET /api/docs/search?q=<str>   -> {"results": [{"path": str, "heading": str, "snippet": str}]}
#   GET /api/docs/read?path=<str>&section=<str>  -> {"content": str}   (markdown text)
#
# The frontend (scripts/ui-basalt/chat.js) is the contract: chatSearchText() renders each search
# result as `path#heading\nsnippet`, and the read_doc tool returns the `content` string to the
# model. Salty (the chat) probes `api/docs/search?q=basalt` at startup and ONLY an HTTP 503 with
# {"error":{"message"}} disables it - so this module never answers 503, and a search that matches
# nothing is a 200 with {"results": []}. An unexpected internal error in the search degrades to
# that same 200-with-empty shape; the read answers 404 {"error":{"message"}} for a missing doc.
#
# Docs root: the b-line repo checkout's docs/ directory (this file's directory's parent, plus
# "/docs"; a docs/ next to the scripts dir is the fallback). The repo's README.md is indexed as a
# virtual "README.md" doc so the startup probe (q=basalt) finds something even when docs/ itself
# never says "basalt" - the spec asks for exactly that seed. If no docs root exists at all, the
# README alone is the inline fallback corpus.
#
# Index: a walk of the docs root for .md files, cached under one lock; every scan re-stats the
# tree (at most once per RESCAN_MIN_S) and re-reads only the files whose mtime/size changed, so
# edits show up without a restart and a stat storm cannot happen. Search is a case-insensitive
# substring match over heading + body (whole query first, then per-word terms for multi-word
# queries), ranked, with a snippet window of +/-100 chars around the match. Read slices an
# optional section: from the named heading to the next same-or-higher-level heading; a section
# that is not found yields the whole file. Paths are docs-root-relative with a traversal guard
# (os.path.realpath must stay inside the root) and a .md-only extension check.
#
# Loaded by the console via importlib.util.spec_from_file_location - stdlib only, no package
# imports, Python 3.8+. One public class: BasaltDocs(console, sec). No background threads.

import os
import re
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
REPO_DIR = os.path.dirname(HERE)

# ---- tunables ----
MAX_RESULTS = 10           # results returned per search
PER_FILE_CAP = 3           # at most this many sections per file, so one long doc cannot flood
SNIPPET_WINDOW = 100       # +/- chars around the match inside the matching line (spec #9)
RESCAN_MIN_S = 1.0         # the tree is re-walked at most this often per request burst
MAX_DOC_BYTES = 4 * 1024 * 1024   # a "markdown" file larger than this is skipped, not indexed

# markdown headings: 1-6 '#' then optional text; a run of '```' / '~~~' toggles a code fence and
# headings inside fences are not headings (shell examples in the docs are full of '#' lines).
_RE_HEADING = re.compile(r"^(#{1,6})\s*(.*?)\s*#*\s*$")
_RE_FENCE = re.compile(r"^\s*(?:```|~~~)")
_RE_WS = re.compile(r"\s+")


def _query_first(query, key):
    """parse_qs values are lists; hand back the first one as a string (or None)."""
    if not query:
        return None
    v = query.get(key)
    if isinstance(v, (list, tuple)):
        v = v[0] if v else None
    if v is None:
        return None
    return str(v)


def _clean_heading(text):
    return _RE_WS.sub(" ", text).strip()


def _terms(q):
    """The query as weighted search terms: every word (len >= 2) weighs 1, and the whole query
    (when it has more than one word) weighs 3 so a phrase hit outranks loose word hits."""
    q = (q or "").strip()
    if not q:
        return []
    full = _RE_WS.sub(" ", q).casefold()
    toks = []
    for t in re.split(r"\s+", q):
        t = re.sub(r"[^\w\-/.]", "", t, flags=re.UNICODE).casefold()
        if len(t) >= 2:
            toks.append(t)
    out = [(t, 1) for t in toks]
    if len(toks) > 1 and full not in toks:
        out.append((full, 3))
    # de-duplicate, keeping the highest weight and the original order
    seen = {}
    for t, w in out:
        if t not in seen or w > seen[t]:
            seen[t] = w
    return [(t, w) for t, w in seen.items()]


def _parse_doc(rel, src, mtime, size, text):
    """Split a markdown file into heading sections. Returns the cache entry dict."""
    lines = text.splitlines()
    headings = []          # (start_line, end_line, level, text)
    in_fence = False
    for i, ln in enumerate(lines):
        if _RE_FENCE.match(ln):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        m = _RE_HEADING.match(ln)
        if m:
            htext = _clean_heading(m.group(2))
            if htext:
                headings.append([i, len(lines), len(m.group(1)), htext])
    # each section ends at the next heading of the same or a higher level (smaller number)
    for idx in range(len(headings)):
        start, _end, level, _ht = headings[idx]
        end = len(lines)
        for j in range(idx + 1, len(headings)):
            if headings[j][2] <= level:
                end = headings[j][0]
                break
        headings[idx][1] = end
    # the doc's title: the first H1, else the first heading, else the file name
    title = os.path.splitext(os.path.basename(rel))[0]
    for _s, _e, level, htext in headings:
        if level == 1:
            title = htext
            break
    if not title and headings:
        title = headings[0][3]
    return {"rel": rel, "src": src, "mtime": mtime, "size": size,
            "lines": lines, "headings": headings, "title": title}


def _snippet(lines, start, end, pos_in_body, term):
    """The matching line, windowed to +/- SNIPPET_WINDOW chars around the match (spec #9)."""
    if pos_in_body is None:
        # nothing positional (heading-only hit): the first non-empty line of the section
        for i in range(start, min(end, start + 5)):
            if lines[i].strip():
                return _RE_WS.sub(" ", lines[i]).strip()[:2 * SNIPPET_WINDOW]
        return ""
    # pos_in_body is a character offset into the joined section body; map it to a line
    off = 0
    line_no = start
    for i in range(start, end):
        line = lines[i]
        if off + len(line) >= pos_in_body:
            line_no = i
            col = pos_in_body - off
            break
        off += len(line) + 1
    else:
        line_no = min(start, len(lines) - 1)
        col = 0
    line = lines[line_no] if 0 <= line_no < len(lines) else ""
    s = max(0, col - SNIPPET_WINDOW)
    e = min(len(line), col + max(len(term), 1) + SNIPPET_WINDOW)
    snip = line[s:e].strip()
    if s > 0:
        snip = "..." + snip
    if e < len(line):
        snip = snip + "..."
    return _RE_WS.sub(" ", snip).strip()


class BasaltDocs:
    """The docs search/read endpoints for the Basalt console: one instance, wired into dispatch.

    Public surface (what the console author needs):
      BasaltDocs(console, sec)   sec is the SECURITY_HEADERS dict from bline_basalt.py; it is
                                 copied into every response via extra=dict(sec).
      .handle(h, path, query, body)   route "/api/docs/search" and "/api/docs/read"; returns the
                                 HTTP status sent, or None for any other path (the console falls
                                 through to its 404). Never raises.

    No background threads: the index is built on demand under one lock and re-validated by mtime
    on each request (at most one walk per RESCAN_MIN_S).
    """

    def __init__(self, console, sec):
        self._console = console          # kept for the contract; nothing here needs the pool
        self._sec = dict(sec) if sec else {}
        self._lock = threading.Lock()

        # docs root candidates: <repo>/docs (this file lives in <repo>/scripts), then docs/ next
        # to the scripts dir. The first that is a directory wins; none -> README-only fallback.
        self._root = None
        for cand in (os.path.join(REPO_DIR, "docs"), os.path.join(HERE, "docs")):
            try:
                if os.path.isdir(cand):
                    self._root = os.path.realpath(cand)
                    break
            except OSError:
                continue
        # the repo README seeds the corpus (spec: "seed with README.md if the probe finds
        # nothing"); it is indexed as the virtual path "README.md" unless docs/ has its own.
        self._readme = os.path.join(REPO_DIR, "README.md")
        if not os.path.isfile(self._readme):
            self._readme = None

        self._docs = {}                  # rel path (forward slashes) -> parsed entry
        self._scanned_at = 0.0

    # ---- routing (the console's dispatch calls handle) ----

    def handle(self, h, path, query, body):
        try:
            p = (path or "").lstrip("/")
            if p == "api/docs/search":
                return self._search(h, query)
            if p == "api/docs/read":
                return self._read(h, query)
            return None
        except Exception:
            try:
                h._err(500, "docs endpoint failed", "InternalServerError", dict(self._sec))
            except Exception:
                pass
            return 500

    # ---- GET /api/docs/search ----

    def _search(self, h, query):
        # the Salty probe only disables on a 503, and this endpoint must never send one: an
        # unexpected failure degrades to the same 200 + empty-results shape as "no matches".
        try:
            q = _query_first(query, "q") or ""
            results = self._run_search(q)
        except Exception:
            results = []
        h._send(200, {"results": results}, extra=dict(self._sec))
        return 200

    def _run_search(self, q):
        terms = _terms(q)
        if not terms:
            return []
        docs = self._scan()
        cands = []
        for rel in sorted(docs):
            d = docs[rel]
            lines = d["lines"]
            headings = d["headings"]
            sections = []
            if headings:
                if headings[0][0] > 0:
                    # text before the first heading belongs to the doc title section
                    sections.append((0, headings[0][0], d["title"]))
                sections.extend((s, e, ht) for s, e, _lv, ht in headings)
            else:
                sections.append((0, len(lines), d["title"]))
            per_file = 0
            for (start, end, htext) in sections:
                if per_file >= PER_FILE_CAP:
                    break
                body = "\n".join(lines[start:end])
                if not body.strip() and not htext:
                    continue
                ht = htext.casefold()
                bt = body.casefold()
                score = 0
                first_pos = None
                first_term = ""
                for (t, w) in terms:
                    if t in ht:
                        score += 3 * w
                    if t in bt:
                        score += w
                        pos = bt.find(t)
                        if pos >= 0 and (first_pos is None or pos < first_pos):
                            first_pos = pos
                            first_term = t
                if score <= 0:
                    continue
                per_file += 1
                cands.append((score, rel, htext or d["title"],
                              _snippet(lines, start, end, first_pos, first_term)))
        cands.sort(key=lambda c: (-c[0], c[1], c[2]))
        out = []
        seen_per_file = {}
        for (score, rel, htext, snip) in cands:
            n = seen_per_file.get(rel, 0)
            if n >= PER_FILE_CAP:
                continue
            seen_per_file[rel] = n + 1
            out.append({"path": rel, "heading": htext, "snippet": snip})
            if len(out) >= MAX_RESULTS:
                break
        return out

    # ---- GET /api/docs/read ----

    def _read(self, h, query):
        rel = _query_first(query, "path")
        if rel is None or not rel.strip():
            h._err(400, "a path query parameter is required", "invalid_request_error",
                   dict(self._sec))
            return 400
        rel = rel.strip().replace("\\", "/")
        while rel.startswith("./"):
            rel = rel[2:]
        rel = rel.lstrip("/")
        # traversal guard: no ".." component, .md only, and the realpath must stay in the root
        if not rel or any(part == ".." for part in rel.split("/")) \
                or not rel.lower().endswith(".md"):
            h._err(404, "no such doc", "NotFoundError", dict(self._sec))
            return 404
        entry = self._resolve(rel)
        if entry is None:
            h._err(404, "no such doc: %s" % rel, "NotFoundError", dict(self._sec))
            return 404
        text = self._doc_text(entry)
        if text is None:
            h._err(404, "no such doc: %s" % rel, "NotFoundError", dict(self._sec))
            return 404
        section = _query_first(query, "section")
        if section and section.strip():
            sliced = self._slice_section(entry, text, section)
            if sliced is not None:
                text = sliced
        h._send(200, {"content": text}, extra=dict(self._sec))
        return 200

    def _resolve(self, rel):
        """Find the index entry for a docs-relative path, with the realpath containment check.
        Returns the entry dict or None. The virtual README.md falls back to the repo file."""
        docs = self._scan()
        entry = docs.get(rel)
        if entry is None:
            low = rel.lower()
            for k, v in docs.items():
                if k.lower() == low:
                    entry = v
                    break
        if entry is None and rel.lower() == "readme.md" and self._readme:
            # the seed doc, read straight from the repo (the index may not carry it)
            try:
                st = os.stat(self._readme)
            except OSError:
                return None
            try:
                with open(self._readme, "rb") as f:
                    raw = f.read(MAX_DOC_BYTES + 1)
            except OSError:
                return None
            if len(raw) > MAX_DOC_BYTES:
                return None
            text = raw.decode("utf-8", errors="replace")
            ent = _parse_doc("README.md", self._readme, st.st_mtime, st.st_size, text)
            ent["text"] = text
            return ent
        if entry is None:
            return None
        # containment: the entry's source must realpath inside the docs root. The only exempt
        # source is the repo README seed itself (it lives in the repo root by construction);
        # matching on the resolved seed path - not on the rel name - keeps a symlinked
        # docs/readme.md that points outside the root out.
        src = entry.get("src") or ""
        if src and self._root:
            real = os.path.realpath(src)
            seed = os.path.realpath(self._readme) if self._readme else None
            if real != seed and not (real == self._root
                                     or real.startswith(self._root + os.sep)):
                return None
        return entry

    def _doc_text(self, entry):
        """The entry's markdown text, re-read (and re-parsed) when the file changed since the
        scan. The re-parse matters: stamping the fresh mtime/size without refreshing
        lines/headings would make _scan's freshness check reuse a half-updated entry, so a
        search after any doc edit would serve stale sections forever. dict.update() is a
        single atomic call under the GIL, so concurrent _scan reuse of this entry is safe."""
        src = entry.get("src")
        if not src:
            return None
        try:
            st = os.stat(src)
        except OSError:
            return None
        if st.st_size > MAX_DOC_BYTES:
            return None
        if st.st_mtime == entry.get("mtime") and st.st_size == entry.get("size") \
                and entry.get("text") is not None:
            return entry["text"]
        try:
            with open(src, "rb") as f:
                raw = f.read(MAX_DOC_BYTES + 1)
        except OSError:
            return None
        if len(raw) > MAX_DOC_BYTES:
            return None
        text = raw.decode("utf-8", errors="replace")
        fresh = _parse_doc(entry.get("rel") or os.path.basename(src), src,
                           st.st_mtime, st.st_size, text)
        fresh["text"] = text
        entry.update(fresh)
        return text

    def _slice_section(self, entry, text, section):
        """Slice from the named heading to the next same-or-higher-level heading; the whole
        file when the heading is not found (spec item 10)."""
        want = _RE_WS.sub(" ", section).strip().casefold()
        if not want:
            return None
        lines = text.splitlines()
        # re-derive headings from the (possibly fresher) text so the slice matches what we send
        headings = []
        in_fence = False
        for i, ln in enumerate(lines):
            if _RE_FENCE.match(ln):
                in_fence = not in_fence
                continue
            if in_fence:
                continue
            m = _RE_HEADING.match(ln)
            if m:
                htext = _clean_heading(m.group(2))
                if htext:
                    headings.append([i, len(lines), len(m.group(1)), htext.casefold()])
        target = None
        for hd in headings:
            if hd[3] == want:
                target = hd
                break
        if target is None:
            for hd in headings:
                if want in hd[3] or hd[3] in want:
                    target = hd
                    break
        if target is None:
            return None
        start, level = target[0], target[2]
        end = len(lines)
        for hd in headings:
            if hd[0] > start and hd[2] <= level:
                end = hd[0]
                break
        sliced = "\n".join(lines[start:end]).strip("\n")
        return sliced + "\n" if sliced else sliced

    # ---- the index ----

    def _scan(self):
        """The cached doc index, re-validated by mtime/size. Caller-safe from any thread; the
        walk happens at most once per RESCAN_MIN_S and only changed files are re-read."""
        now = time.monotonic()
        with self._lock:
            if self._docs and now - self._scanned_at < RESCAN_MIN_S:
                return self._docs
            old = self._docs
            entries = {}
            if self._root and os.path.isdir(self._root):
                for dirpath, dirnames, filenames in os.walk(self._root):
                    dirnames[:] = sorted(d for d in dirnames
                                         if not d.startswith(".") and d != "__pycache__")
                    for fn in sorted(filenames):
                        if not fn.lower().endswith(".md"):
                            continue
                        full = os.path.join(dirpath, fn)
                        try:
                            rel = os.path.relpath(full, self._root).replace("\\", "/")
                            st = os.stat(full)
                        except (OSError, ValueError):
                            continue
                        if st.st_size > MAX_DOC_BYTES:
                            continue
                        prev = old.get(rel)
                        if prev is not None and prev.get("mtime") == st.st_mtime \
                                and prev.get("size") == st.st_size and prev.get("text") is not None:
                            entries[rel] = prev
                            continue
                        try:
                            with open(full, "rb") as f:
                                raw = f.read(MAX_DOC_BYTES + 1)
                        except OSError:
                            continue
                        if len(raw) > MAX_DOC_BYTES:
                            continue
                        text = raw.decode("utf-8", errors="replace")
                        entries[rel] = _parse_doc(rel, full, st.st_mtime, st.st_size, text)
                        entries[rel]["text"] = text
            # the README seed: a virtual "README.md" unless docs/ carries one of its own
            if self._readme and not any(k.lower() == "readme.md" for k in entries):
                try:
                    st = os.stat(self._readme)
                    if st.st_size <= MAX_DOC_BYTES:
                        with open(self._readme, "rb") as f:
                            raw = f.read()
                        text = raw.decode("utf-8", errors="replace")
                        ent = _parse_doc("README.md", self._readme, st.st_mtime, st.st_size, text)
                        ent["text"] = text
                        entries["README.md"] = ent
                except OSError:
                    pass
            self._docs = entries
            self._scanned_at = now
            return entries