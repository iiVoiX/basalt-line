"""b-line Basalt console: the config editor and the Salty proposal endpoints.

Loaded by bline_basalt.py's dispatcher next to bline_basalt_docs.py (importlib.util, NOT a
package), so there are no package-relative imports here; the sibling bline_settings.py is
loaded the same way from os.path.dirname(os.path.abspath(__file__)).

WHAT THE "CONFIG FILE" IS ON b-line
    Upstream Basalt edits one JSONC file. b-line has no such file: the settings the console can
    own are the shell env files this repo already uses --

      * $BLINE_HOME/copies.env   one XEN_* line per setting, sourced by scripts/start-server.sh
                                 (set -a; source ...) for every copy, mode 0600;
      * models/<id>.env          a per-model override file (the serve scripts write it from the
                                 matching models/presets/<id>.env plus overrides); it replaces
                                 the preset of the same name and is sourced after copies.env.

    So the editor shows copies.env, "engine"/"server" targets edit copies.env, and "entry"/"new"
    targets (a model name, or "new") edit models/<id>.env. All paths come from
    bline_settings._settings_files(bline_home, repo); bline_home is
    getattr(console.args, "bline_home") or $BLINE_HOME or ~/.local/share/bline.

FRONTEND CONTRACT (scripts/ui-basalt/config.js + chat.js are final; shapes were checked there)
    * /api/config/read  {"file", "text", "revision", "why", "keys", "restart"}; keys values are
      always ARRAYS (config.js has no null guard). The 4 s poll sends the last revision; when it
      still matches the file on disk the answer is the fast path {"revision", "restart"} ONLY
      (config.js:149 treats a missing "text" as "nothing changed, just update restart").
    * /api/config/check  (a) {"text"} -> {"problems": [{"line", "message", "by_hand"?}],
      "revision"}; (b) {"target", "changes"|"remove"} -> {"text", "revision"} with NO problems
      key. config.js:247 posts only {"text"} and compares the answer's revision with the last
      read's, so (a) echoes a string revision when one was sent and otherwise answers the
      CURRENT disk sha (that is what makes drift trigger the merge).
    * /api/config/merge  {"base", "text", "picks", "target"?, "changes"?|"remove"?}.
      Clean -> {"base": disk text, "text": merged, "revision"}; config.js:171 takes base as the
      new file text. Conflict -> {"rows", "revision", "base", "text", "picks"}; rows are
      [" "|"-"|"+"|"?", text, tag] where the SECOND element of a "?" row is the string index of
      the UNRESOLVED conflict (config.js:66 shows pick buttons only for "0"); the three-way
      merge is the upstream algorithm from basalt/serve/config_text.py ported verbatim
      (_same/KEY/commas adapted to env lines).
    * /api/config/save  {"text", "revision"} -> 200 {"backup"} only after the file is on disk;
      a stale revision -> 409 {"error": {"message"}} (config.js:275 then merges).
    * /api/salty/config  {"command_line", "config", "config_path", "config_on_disk", "cards",
      "packs", "error"} -- never 500 and never 503 (the Salty probe disables itself on a 503).
    * /api/salty/propose  {"op", "block", "name", "file", "paste", "add", "changes", "notes",
      "revision", "target", "pack"?}; change rows are {"key", "from", "to"} with to===null
      meaning removed and from===null meaning added (chat.js:314).
    * /api/salty/save  200 {"backup"}; a stale revision -> 4xx {"error": {"message"},
      "proposal": <fresh regenerated proposal>} -- "proposal" is a TOP-LEVEL sibling of
      "error" (chat.js:622 reads e.body.proposal), so it is sent with h._send, not h._err.

ADAPTATIONS (each one deviates from upstream Basalt on purpose)
    * revision tokens are plain sha256_file hexes (bline_settings), not upstream's "<sha>.boot".
    * by_hand is the KEY NAME (a string), because config.js:397 interpolates it into
      t("cfg.byHand", {key}); upstream config_text.py:329 does the same.
    * "wait": true is answered when the draft is not env-readable, and when a card for an entry
      target is merged into a dirty draft (applying it would write models/<id>.env, which the
      editor's Save cannot do). Upstream also answers wait while a write is in flight; here every
      read-modify-write holds the module _LOCK, so a mid-write state can never be observed and
      writers simply queue instead.
    * command_line is the console process's own argv (/proc/self/cmdline, else sys.argv) with
      secret-looking words redacted; b-line pool entries carry no per-copy pid/cmdline, so a
      per-copy command line is not available here.
    * packs are the names in repo/models/presets/*.env (bline_settings.preset_sha256s).
    * "pack" is omitted from propose answers: the real pack size (a .gguf/.safetensors tree) is
      not knowable from the settings files, and chat.js:322 guards p.pack && p.pack.gib.
    * API keys and other access settings are refused (chat.js:208: an API key goes only on the
      command line, never in the config file).
"""

import difflib
import importlib.util
import os
import re
import shlex
import tempfile
import threading

try:                                    # tomllib is 3.11+; the guard keeps 3.8-3.10 importable
    import tomllib
except ImportError:
    tomllib = None
# NOTE: the editable file is a sourced shell env file, not TOML, so tomllib has nothing to
# parse here; the line-based validation below is complete for this format. The guarded import
# stays because the module contract asks for it (and for a future JSONC-style file it would
# be the deeper check).

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(_HERE)

_LOCK = threading.Lock()        # serialises every read-modify-write in this module
_CACHE_LOCK = threading.Lock()  # guards the staleness/known-keys caches only

# a sourced env line: "export " is allowed, the name is any shell-legal identifier
_ENV_ASSIGN = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)=")
_XEN_ASSIGN = re.compile(r"^\s*(?:export\s+)?(XEN_[A-Z0-9_]+)=")
# keys that must never be proposed from the chat (chat.js:208)
_SECRET_KEY_RE = re.compile(r"(api[-_]?key|secret|password|passwd|credential|bearer)", re.I)
_SECRET_WORD_RE = re.compile(r"(api[-_]?key|secret|password|passwd|credential|bearer)", re.I)
HIDDEN = "(hidden)"

MAX_CHANGES = 64          # upstream config_edit._checked_changes
MAX_VALUE_LEN = 4096      # upstream: a value string may not exceed 4096 characters


def _load_settings_module():
    """importlib-load the sibling bline_settings.py (this file is not a package)."""
    try:
        spec = importlib.util.spec_from_file_location(
            "bline_settings", os.path.join(_HERE, "bline_settings.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    except Exception:
        return None


_S = _load_settings_module()


# --------------------------------------------------------------------------- env-file helpers

def _norm(text):
    return text.replace("\r\n", "\n")


def _sha_of(path):
    """sha256 hex of path via bline_settings.sha256_file, or "" when it is missing/unreadable."""
    if _S is None or not path or not os.path.isfile(path):
        return ""
    try:
        return _S.sha256_file(path)
    except OSError:
        return ""


def _read_text(path):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return _norm(f.read())
    except OSError:
        return ""


def _env_reads(text):
    """True when every non-blank, non-comment line is a KEY=VALUE assignment. Upstream's _reads
    asks "can this JSON be parsed"; for env files the equivalent is "is this sourceable"."""
    for line in text.split("\n"):
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        if not (_XEN_ASSIGN.match(line) or _ENV_ASSIGN.match(line)):
            return False
    return True


def _fmt_value(v):
    """JSON value -> the right-hand side of a sourced env line (None means "remove")."""
    if v is None:
        return None
    if isinstance(v, bool):
        return "1" if v else "0"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        return repr(v)
    return str(v)


def _assign_line(key, value):
    """KEY=<shell-quoted value>: start-server.sh does `set -a; source file`, so values with
    spaces or shell metacharacters must be quoted (shlex.quote is the POSIX rule)."""
    v = _fmt_value(value)
    if v is None:
        return None
    return "%s=%s" % (key, shlex.quote(v))


def _apply_to_text(text, changes):
    """Apply {key: value|None} to env text: replace the existing line, drop None-valued keys,
    append new keys at the end (file order preserved)."""
    lines = text.split("\n")
    pending = dict(changes)
    out = []
    for line in lines:
        m = _XEN_ASSIGN.match(line) or _ENV_ASSIGN.match(line)
        if m and m.group(1) in pending:
            v = pending.pop(m.group(1))
            if v is not None:
                out.append(_assign_line(m.group(1), v))
            continue
        out.append(line)
    for k, v in pending.items():
        line = _assign_line(k, v)
        if line is not None:
            out.append(line)
    return "\n".join(out)


def _parse_env(text):
    """{key: raw right-hand side} in file order (last wins, like the shell)."""
    out = {}
    for line in text.split("\n"):
        m = _XEN_ASSIGN.match(line) or _ENV_ASSIGN.match(line)
        if m:
            out[m.group(1)] = line[m.end():].strip()
    return out


# ------------------------------------------------------------------- three-way merge (ported)
# Ported verbatim from basalt/serve/config_text.py (the upstream Basalt editor) with three
# adaptations: _same() no longer strips JSON commas, KEY matches env assignment lines, and
# commas() (a re-join of the lines) is a plain "\n".join. The algorithm itself is unchanged.

def _same(lines):
    return list(lines)


def _hunks(base, new, side):
    out = []

    def differ(i, i2, j, j2):
        if i2 - i == j2 - j:
            out.extend((i + k, i + k + 1, side, new[j + k:j + k + 1]) for k in range(i2 - i))
        elif i < i2 or j < j2:
            out.append((i, i2, side, new[j:j2]))

    def keys(lines):
        return [(m.group(1) if (m := _ENV_ASSIGN.match(x)) else object()) for x in lines]

    for op, i, i2, j, j2 in difflib.SequenceMatcher(None, _same(base), _same(new),
                                                    autojunk=False).get_opcodes():
        if op == "equal":
            continue
        a, b = i, j
        for m in difflib.SequenceMatcher(None, keys(base[i:i2]), keys(new[j:j2]),
                                         autojunk=False).get_matching_blocks():
            differ(a, i + m.a, b, j + m.b)
            differ(i + m.a, i + m.a + m.size, j + m.b, j + m.b + m.size)
            a, b = i + m.a + m.size, j + m.b + m.size
    return out


def _applied(base, hunks, start, stop):
    out, at = [], start
    for i, i2, _, lines in hunks:
        out += base[at:i] + lines
        at = i2
    return out + base[at:stop]


def _merge3(base, mine, disk):
    a = base.split("\n")
    hunks = sorted(_hunks(a, disk.split("\n"), 0) + _hunks(a, mine.split("\n"), 1),
                   key=lambda h: h[:3])
    out, at = [], 0
    while hunks:
        start, stop = hunks[0][:2]
        group = [hunks.pop(0)]
        while hunks and (hunks[0][0] < stop or hunks[0][:2] == (start, stop)):
            stop = max(stop, hunks[0][1])
            group.append(hunks.pop(0))
        out.append(("", a[at:start]))
        theirs, ours = (_applied(a, [h for h in group if h[2] == side], start, stop)
                        for side in (0, 1))
        sides = {h[2] for h in group}
        if len(sides) == 1:
            out.append(("", ours if sides == {1} else theirs))
        elif _same(ours) == _same(theirs):
            out.append(("", theirs))
        elif start == stop:
            out.append(("", theirs + ours))
        else:
            out.append(("?", theirs, ours))
        at = stop
    return [*out, ("", a[at:])]


def _settled(parts, picks):
    left, lines, view, open_ = list(picks), [], [], 0
    for part in parts:
        if part[0] and not left:
            view += [["-", x] for x in part[1]] + [["+", x] for x in part[2]] + [["?", str(open_)]]
            open_ += 1
            continue
        got = part[2 if left.pop(0) else 1] if part[0] else part[1]
        lines += got
        view += [[" ", x] for x in got]
    return ("", view) if open_ else ("\n".join(lines), None)


# --------------------------------------------------------------------------- command line

def _proc_cmdline(procfs=None):
    """The console process's own argv. b-line pool entries carry no pid/cmdline (checked in
    bline-router.py's Pool.Backend), so a per-copy command line is not available; this is the
    command line the console/router itself was started with. procfs defaults to /proc and the
    words fall back to sys.argv where /proc does not exist (Windows, containers)."""
    words = []
    try:
        with open(os.path.join(procfs or "/proc", "self", "cmdline"), "rb") as f:
            words = [w.decode("utf-8", "replace") for w in f.read().split(b"\0") if w]
    except OSError:
        pass
    if not words:
        import sys
        words = [sys.executable or "python"] + list(sys.argv[1:])
    return words


def _redact(words):
    """Mask secret-looking values: `--api-key SK-...`, `--api-key=SK-...`, or the word after a
    secret-looking flag becomes HIDDEN. Never echoes the real value."""
    out, hide_next = [], False
    for w in words:
        if hide_next:
            out.append(HIDDEN)
            hide_next = False
            continue
        if w.startswith("-") and _SECRET_WORD_RE.search(w):
            out.append(w)
            if "=" not in w:
                hide_next = True
            continue
        if "=" in w and _SECRET_WORD_RE.search(w.split("=", 1)[0]):
            out.append(w.split("=", 1)[0] + "=" + HIDDEN)
            continue
        if _SECRET_WORD_RE.search(w) and not w.startswith("-"):
            out.append(HIDDEN)
            continue
        out.append(w)
    return out


# =================================================================================================
# the module's one public class
# =================================================================================================

class BasaltConfig:
    """handle(h, path, query, body) -> int|None, following the sibling-module contract
    (bline_basalt_docs.py): path is matched with the leading "/" stripped, None means "not
    mine, let the console fall through to its 404", and the returned int is the status already
    sent (the console logs it). h._log is never called from here."""

    def __init__(self, console, sec):
        self._console = console
        self._sec = dict(sec) if sec else {}
        args = getattr(console, "args", None)
        self._procfs = getattr(args, "procfs", "/proc") or "/proc"
        self._bline_home = (getattr(args, "bline_home", None)
                            or os.environ.get("BLINE_HOME")
                            or os.path.join(os.path.expanduser("~"), ".local", "share", "bline"))
        # what the running server started with (the "config" half of /api/salty/config)
        self._init_snapshot = self._parse_copies()
        self._stale_cache = None       # (key, result) of check_stale_settings, guarded by _CACHE_LOCK
        self._known_cache = None

    # ---------------------------------------------------------------- plumbing

    def handle(self, h, path, query, body):
        """Route one request. Never raises; returns the status sent, or None for other paths."""
        try:
            p = (path or "").lstrip("/")
            if p == "api/config/read":
                return self._api_read(h, body)
            if p == "api/config/check":
                return self._api_check(h, body)
            if p == "api/config/merge":
                return self._api_merge(h, body)
            if p == "api/config/save":
                return self._api_save(h, body)
            if p == "api/salty/config":
                return self._api_salty_config(h)
            if p == "api/salty/propose":
                return self._api_salty_propose(h, body)
            if p == "api/salty/save":
                return self._api_salty_save(h, body)
            return None
        except Exception:
            try:
                h._err(500, "the config endpoint failed", "InternalServerError", dict(self._sec))
            except Exception:
                pass
            return 500

    def _ok(self, h, obj):
        h._send(200, obj, extra=dict(self._sec))
        return 200

    def _bad(self, h, msg, status=400):
        typ = {400: "BadRequestError", 409: "ConflictError"}.get(status, "InternalServerError")
        h._err(status, msg, typ, dict(self._sec))
        return status

    # ---------------------------------------------------------------- paths and caches

    def _paths(self):
        """(copies.env path, [models/<id>.env paths]); ("", []) when bline_settings is missing."""
        if _S is None:
            return "", []
        try:
            return _S._settings_files(self._bline_home, _REPO)
        except Exception:
            return "", []

    def _copies_path(self):
        return self._paths()[0]

    def _model_files(self):
        return self._paths()[1]

    def _parse_copies(self):
        path = self._copies_path()
        if not path or not os.path.isfile(path):
            return {}
        try:
            return _parse_env(_read_text(path))
        except Exception:
            return {}

    def _known_keys(self):
        """The XEN_* keys this version knows (bline_settings.collect_known_xen_keys), cached."""
        with _CACHE_LOCK:
            if self._known_cache is None:
                known = set()
                if _S is not None:
                    try:
                        known = set(_S.collect_known_xen_keys(_REPO))
                    except Exception:
                        known = set()
                self._known_cache = known
            return set(self._known_cache)

    def _stale(self):
        """check_stale_settings, cached per file-content fingerprint (it spawns git via
        current_commit, so it must not run on every 4 s poll)."""
        if _S is None:
            return None
        try:
            copies = self._copies_path()
            key = (_sha_of(copies), tuple(_sha_of(p) for p in self._model_files()))
            with _CACHE_LOCK:
                if self._stale_cache is not None and self._stale_cache[0] == key:
                    return self._stale_cache[1]
            res = _S.check_stale_settings(self._bline_home, _REPO)
            with _CACHE_LOCK:
                self._stale_cache = (key, res)
            return res
        except Exception:
            return None

    def _restart(self):
        """True when the settings on disk differ from the ones the server runs with, or when the
        staleness check warns (the console then shows "restart needed")."""
        try:
            if _parse_env(_read_text(self._copies_path())) != self._init_snapshot:
                return True
            stale = self._stale()
            return bool(stale and stale.get("stale"))
        except Exception:
            return False

    def _writable(self, path):
        """Upstream config_edit.writable(): the file exists and both it and its directory are
        writable (the directory check is what makes an atomic replace possible)."""
        try:
            real = os.path.realpath(path)
            return (os.path.isfile(real) and os.access(real, os.W_OK)
                    and os.access(os.path.dirname(real), os.W_OK))
        except OSError:
            return False

    # ---------------------------------------------------------------- key/value validation

    def _norm_key(self, raw):
        """-> (XEN key, None) or (None, error message). The model may send its own vocabulary
        ("max-context"); it is accepted only when it maps onto a key this version knows."""
        if not isinstance(raw, str) or not raw.strip():
            return None, "a setting key must be a non-empty string"
        k = raw.strip()
        if _SECRET_KEY_RE.search(k):
            return None, ("API keys and other access settings can't be changed here: an API key "
                          "goes only on the command line (--api-key or --api-key-file), never in "
                          "the config file.")
        known = self._known_keys()
        if _XEN_ASSIGN.fullmatch(k + "="):
            if k in known or k.startswith(("XEN_PF_", "XEN_TRAINED_QSA_")):
                return k, None
            return None, ('"%s" is not a setting this version knows. b-line settings are XEN_* '
                          'keys listed in docs/server-env.md and scripts/start-server.sh; look '
                          'the key up with read_doc before proposing it.' % k)
        for cand in (k.upper().replace("-", "_").replace(" ", "_"),
                     "XEN_" + k.upper().replace("-", "_").replace(" ", "_")):
            if cand in known:
                return cand, None
        return None, ('"%s" is not a b-line setting. Settings are XEN_* keys (see '
                      'docs/server-env.md); look the key up with read_doc before proposing it.'
                      % k)

    def _check_value(self, key, v):
        """-> (value, None) or (None, error). None value means "remove the key"."""
        if v is None:
            return None, None
        if isinstance(v, bool):
            return v, None
        if isinstance(v, int):
            return v, None
        if isinstance(v, float):
            if v != v or v in (float("inf"), float("-inf")):
                return None, "%s: the value must be a finite number" % key
            return v, None
        if isinstance(v, str):
            if len(v) > MAX_VALUE_LEN:
                return None, "%s: the value is too long (max %d characters)" % (key, MAX_VALUE_LEN)
            if "\n" in v or "\r" in v:
                return None, "%s: the value must not contain line breaks" % key
            return v, None
        return None, "%s: the value must be a string, a number, a boolean or null" % key

    def _collect_changes(self, body):
        """-> (changes dict, remove bool, error). changes is {key: value|None}; an error message
        or None. Mirrors upstream _checked_changes (dict, <= MAX_CHANGES, validated values)."""
        changes_raw, remove_raw = body.get("changes"), body.get("remove")
        remove = remove_raw is True
        if changes_raw is None:
            changes_raw = {}
        if not isinstance(changes_raw, dict):
            return {}, False, 'send {"changes": {KEY: value}} (an object), or {"remove": true}'
        if len(changes_raw) > MAX_CHANGES:
            return {}, False, "at most %d changes in one call" % MAX_CHANGES
        out = {}
        for raw_key, v in changes_raw.items():
            key, err = self._norm_key(raw_key)
            if err:
                return {}, False, err
            if key in out:
                return {}, False, "%s is set twice in the same call" % key
            val, err = self._check_value(key, v)
            if err:
                return {}, False, err
            out[key] = val
        if remove and out:
            return {}, False, 'remove replaces the whole entry: leave "changes" out'
        return out, remove, None

    # ---------------------------------------------------------------- target resolution

    def _model_stems(self):
        stems = []
        for path in self._model_files():
            name = os.path.basename(path)
            if name.endswith(".env"):
                name = name[:-4]
            stems.append(name)
        return stems

    def _resolve_target(self, target):
        """-> (kind, name, path, error). kind is "engine" | "server" | "entry" | "new"."""
        t = target.strip() if isinstance(target, str) else ""
        low = t.lower()
        if low in ("", "engine", "server", "copies", "copy", "global", "all"):
            kind = "server" if low == "server" else "engine"
            return kind, "", self._copies_path(), None
        if low == "new":
            return "new", "", self._copies_path(), None
        for path in self._model_files():
            stem = os.path.basename(path)
            if stem.endswith(".env"):
                stem = stem[:-4]
            if stem.lower() == low:
                return "entry", stem, path, None
        names = self._model_stems()
        return None, "", None, ('no model is called "%s". Use one of these as target: engine, '
                                'server, %s, or "new" to add one.'
                                % (t, ", ".join(names) if names else "(no model files yet)"))

    def _new_entry_name(self, changes):
        """The name for a "new" target: an explicit name/model, else the basename of the model
        path (upstream: "A new model needs model, the path of its .basalt file"). The key may
        already be normalized to XEN_MODEL by _norm_key, so both spellings are checked."""
        cand = None
        for k in ("name", "alias", "model", "XEN_MODEL", "XEN_SERVED_NAME"):
            v = changes.get(k)
            if isinstance(v, str) and v.strip():
                cand = v.strip()
                break
        if cand is None:
            return None
        stem = os.path.basename(cand.replace("\\", "/"))
        if stem.endswith(".env"):
            stem = stem[:-4]
        for ext in (".gguf", ".safetensors", ".basalt", ".bin"):
            if stem.lower().endswith(ext):
                stem = stem[:-len(ext)]
        stem = re.sub(r"[^A-Za-z0-9._-]+", "-", stem).strip("-.")
        return stem or None

    # ---------------------------------------------------------------- file writes

    def _atomic_write(self, path, text, mode=0o600):
        """Write text to path atomically (temp file in the same directory + os.replace), keeping
        the file's mode when it exists (copies.env is 0600). The caller holds _LOCK."""
        d = os.path.dirname(path) or "."
        os.makedirs(d, exist_ok=True)
        try:
            old_mode = oct(os.stat(path).st_mode & 0o777)
            mode = int(old_mode, 8)
        except OSError:
            pass
        fd, tmp = tempfile.mkstemp(prefix=".bline-cfg-", dir=d)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
                f.write(text)
            os.chmod(tmp, mode)
            os.replace(tmp, path)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def _backup(self, files, note):
        """bline_settings._backup_snapshot: the directory is complete BEFORE anything is
        mutated. Returns the backup directory path ("" on failure -- a failed backup must not
        block the save the user asked for; the note is logged inside reset.log)."""
        if _S is None:
            return ""
        log = [note]
        try:
            bdir, _entries = _S._backup_snapshot(self._bline_home, files, log)
            return bdir
        except Exception:
            return ""

    # ============================================================ /api/config/read

    def _api_read(self, h, body):
        body = body if isinstance(body, dict) else {}
        rev = body.get("revision")
        copies = self._copies_path()
        now = _sha_of(copies)
        if now and isinstance(rev, str) and rev == now:
            # fast path: the file did not change; config.js:149 only updates "restart"
            return self._ok(h, {"revision": now, "restart": self._restart()})
        keys = sorted(self._known_keys())
        if not copies or not os.path.isfile(copies):
            return self._ok(h, {"file": "", "text": "", "revision": "", "why": "no-file",
                                "keys": {"server": keys, "engine": keys, "entry": keys},
                                "restart": False})
        why = "" if self._writable(copies) else "read-only"
        return self._ok(h, {"file": os.path.basename(copies), "text": _read_text(copies),
                            "revision": now, "why": why,
                            "keys": {"server": keys, "engine": keys, "entry": keys},
                            "restart": self._restart()})

    # ============================================================ /api/config/check

    def _problems(self, text):
        """Line-based validation of a draft (upstream config_text._problems adapted to env
        lines): duplicates, non-XEN assignments (by_hand, a KEY NAME string), garbage lines."""
        out, seen = [], {}
        for i, line in enumerate(text.split("\n"), 1):
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            m = _XEN_ASSIGN.match(line)
            if m:
                k = m.group(1)
                if k in seen:
                    out.append({"line": i,
                                "message": "%s is already set in this file; the shell keeps the "
                                           "last one -- remove one of the two lines" % k})
                else:
                    seen[k] = i
                continue
            m2 = _ENV_ASSIGN.match(line)
            if m2:
                # a valid shell assignment that is not a XEN_* setting: it belongs to the
                # server's machine, not to this editor (config.js:397 interpolates the name)
                out.append({"line": i, "by_hand": m2.group(1),
                            "message": "%s can only be changed on the server's machine"
                                       % m2.group(1)})
                continue
            out.append({"line": i, "message": "this line is not a KEY=VALUE setting"})
        out.sort(key=lambda p: p["line"])
        return out

    def _api_check(self, h, body):
        body = body if isinstance(body, dict) else {}
        if _S is None:
            return self._bad(h, "bline_settings.py could not be loaded; the config editor is "
                                "unavailable on this server", 500)
        # (a) problems in a draft text
        if isinstance(body.get("text"), str) and "target" not in body:
            rev = body.get("revision")
            if not isinstance(rev, str):
                rev = _sha_of(self._copies_path())
            return self._ok(h, {"problems": self._problems(body["text"]), "revision": rev})
        # (b) preview of a proposal: {"target", "changes"|"remove"} -> {"text", "revision"}
        with _LOCK:
            target = body.get("target")
            kind, name, path, err = self._resolve_target(target)
            if err:
                return self._bad(h, err)
            changes, remove, err = self._collect_changes(body)
            if err:
                return self._bad(h, err)
            copies_text = _read_text(self._copies_path()) if os.path.isfile(self._copies_path()) else ""
            if kind in ("engine", "server"):
                if remove:
                    return self._bad(h, 'remove only applies to a model entry: name a model as '
                                        'target, or reset the settings with '
                                        'scripts/bline-ctl.sh reset-settings')
                if not changes:
                    return self._bad(h, "nothing to change: send the keys with their new values "
                                        'in "changes" (null removes one key)')
                text = _apply_to_text(copies_text, changes)
            else:
                # entry / new: the proposal lands in models/<name>.env, which the editor does
                # not show; the preview appends the proposed lines as comments to copies.env
                if kind == "new":
                    name = self._new_entry_name(changes)
                    if not name:
                        return self._bad(h, 'a new model needs "model" (the path of its weights) '
                                            'or "name" in changes')
                if remove and not os.path.isfile(path or ""):
                    return self._bad(h, "there is nothing to remove: models/%s.env does not exist"
                                    % name)
                text = self._entry_preview(copies_text, name, changes, remove)
            return self._ok(h, {"text": text, "revision": _sha_of(self._copies_path())})

    def _entry_preview(self, copies_text, name, changes, remove):
        head = "# ---- proposed models/%s.env (Apply writes the file; nothing is saved yet) ----" % name
        lines = [head]
        if remove:
            lines.append("# the whole entry would be removed (the file is deleted after a backup)")
        else:
            for k, v in changes.items():
                line = _assign_line(k, v)
                lines.append(("# " + line) if line else ("# remove %s" % k))
            preset = os.path.join(_REPO, "models", "presets", name + ".env")
            if not os.path.isfile(self._entry_path(name) or "") and os.path.isfile(preset):
                lines.append("# the file does not exist yet: it would come from models/presets/%s.env"
                             % (name + ".env"))
        lines.append("# ---- end proposal ----")
        block = "\n".join(lines)
        if copies_text and not copies_text.endswith("\n"):
            copies_text += "\n"
        return (copies_text + ("\n" if copies_text else "") + block + "\n")

    def _entry_path(self, name):
        for path in self._model_files():
            stem = os.path.basename(path)
            if stem.endswith(".env"):
                stem = stem[:-4]
            if stem.lower() == (name or "").lower():
                return path
        return os.path.join(_REPO, "models", (name or "") + ".env")

    # ============================================================ /api/config/merge

    def _api_merge(self, h, body):
        body = body if isinstance(body, dict) else {}
        text = body.get("text")
        raw_base = body.get("base")
        if not isinstance(text, str) or (raw_base is not None and not isinstance(raw_base, str)):
            return self._bad(h, 'send {"base": TEXT, "text": TEXT}')
        raw_picks = body.get("picks")
        echoed = raw_picks if isinstance(raw_picks, list) else []
        picks = [p == "mine" for p in echoed]
        with _LOCK:
            copies = self._copies_path()
            if not os.path.isfile(copies):
                # nothing on disk to merge into; the draft stands as it is
                return self._ok(h, {"revision": "", "base": "", "text": text, "picks": echoed})
            disk_text = _read_text(copies)
            revision = _sha_of(copies)
            # "base" omitted means: the current file on disk is the merge base
            base = disk_text if raw_base is None else raw_base
            # a card being merged into a dirty draft
            if isinstance(body.get("target"), str) and body.get("target").strip():
                kind, name, path, err = self._resolve_target(body["target"])
                if err:
                    return self._bad(h, err)
                if kind in ("entry", "new"):
                    # Apply would write models/<name>.env, which the editor's Save cannot do;
                    # config.js:164 then says cfg.waits and the card stays open in the chat
                    return self._ok(h, {"revision": revision, "wait": True})
                changes, remove, err = self._collect_changes(body)
                if err:
                    return self._bad(h, err)
                theirs = _apply_to_text(disk_text, changes)
            else:
                if not _env_reads(text):
                    # the draft is not a sourceable env file; merging it into anything would
                    # produce a file the server cannot read (upstream: JSON not readable -> wait)
                    return self._ok(h, {"revision": revision, "wait": True})
                theirs = disk_text
            parts = _merge3(base, text, theirs)
            out, view = _settled(parts, picks)
            if view is None and not _env_reads(out):
                # merged draft is not sourceable: fall back to one whole-file conflict
                left = picks[sum(1 for p in parts if p[0]):]
                out, view = _settled([("?", theirs.split("\n"), text.split("\n"))], left)
            if view is not None:
                return self._ok(h, {"rows": view, "revision": revision, "base": disk_text,
                                    "text": text, "picks": echoed})
            return self._ok(h, {"revision": revision, "base": disk_text, "text": out})

    # ============================================================ /api/config/save

    def _api_save(self, h, body):
        body = body if isinstance(body, dict) else {}
        text = body.get("text")
        if not isinstance(text, str):
            return self._bad(h, 'send {"text": TEXT, "revision": REVISION}')
        revision = body.get("revision")
        with _LOCK:
            copies = self._copies_path()
            if not os.path.isfile(copies):
                return self._bad(h, "there is no config file to save into ($BLINE_HOME/copies.env "
                                    "does not exist)")
            now = _sha_of(copies)
            if not isinstance(revision, str) or revision != now:
                return self._bad(h, "the config file changed on disk", 409)
            new = _norm(text)
            found = self._problems(new)
            if found:
                first = found[0]
                msg = first["message"]
                if first.get("line"):
                    msg = "line %d: %s" % (first["line"], msg)
                return self._bad(h, msg)
            backup = self._backup([copies], "console save: %s" % copies)
            self._atomic_write(copies, new)
            # the server now runs with the old settings; the editor shows "restart" again
            return self._ok(h, {"backup": backup, "status": "saved",
                                "file": os.path.basename(copies)})

    # ============================================================ /api/salty/config

    def _api_salty_config(self, h):
        """Never raises and never 503 (the Salty probe disables itself on a 503): every part is
        computed on its own and falls back to a sensible default."""
        out = {"command_line": [], "config": {}, "config_path": None, "config_on_disk": None,
               "cards": [], "packs": [], "error": None}
        try:
            out["command_line"] = _redact(_proc_cmdline(self._procfs))
        except Exception:
            pass
        try:
            out["config"] = dict(self._init_snapshot)
            copies = self._copies_path()
            if copies:
                out["config_path"] = copies if os.path.isfile(copies) else None
                if os.path.isfile(copies):
                    disk = _parse_env(_read_text(copies))
                    if disk != self._init_snapshot:
                        out["config_on_disk"] = disk
        except Exception:
            pass
        try:
            out["cards"] = self._cards()
        except Exception:
            pass
        try:
            if _S is not None:
                out["packs"] = sorted(_S.preset_sha256s(_REPO).keys())
        except Exception:
            pass
        return self._ok(h, out)

    def _cards(self):
        """[{index, name, gib}] like bline_basalt._hardware_static, plus the VRAM total when the
        kernel exposes one (mem_info_vram_total); gib is omitted when it cannot be read."""
        ui = getattr(self._console, "ui", None)
        sysfs = getattr(getattr(self._console, "args", None), "sysfs", "/sys") or ""
        if ui is None or not sysfs:
            return []
        cards = []
        for g in ui.read_gpu_hwmon(sysfs, skip_suspended=True):
            card = g.get("card")
            try:
                index = int(card) if card is not None else len(cards)
            except (TypeError, ValueError):
                index = len(cards)
            name = "Intel Arc (card %s)" % (card if card is not None else "?")
            gib = None
            try:
                with open(os.path.join(sysfs, "class", "drm", "card%s" % card,
                                       "mem_info_vram_total"), "rb") as f:
                    gib = round(int(f.read().strip()) / (1024.0 ** 3), 1)
            except Exception:
                gib = None
            entry = {"index": index, "name": name}
            if gib:
                entry["gib"] = gib
            cards.append(entry)
        return cards

    # ============================================================ /api/salty/propose

    def _api_salty_propose(self, h, body):
        body = body if isinstance(body, dict) else {}
        with _LOCK:
            target = body.get("target")
            kind, name, path, err = self._resolve_target(target)
            if err:
                return self._bad(h, err)
            changes, remove, err = self._collect_changes(body)
            if err:
                return self._bad(h, err)
            if kind in ("engine", "server") and remove:
                return self._bad(h, 'remove only applies to a model entry: name a model as '
                                    'target, or reset the settings with '
                                    'scripts/bline-ctl.sh reset-settings')
            if kind == "new":
                name = self._new_entry_name(changes)
                if not name:
                    return self._bad(h, 'a new model needs "model" (the path of its weights) or '
                                        '"name" in changes')
                path = self._entry_path(name)
            if kind == "entry":
                if remove and not os.path.isfile(path):
                    return self._bad(h, "there is nothing to remove: models/%s.env does not exist"
                                    % name)
                if not remove and not changes:
                    return self._bad(h, "nothing to change: send the keys with their new values "
                                        'in "changes" (null removes one key)')
            elif kind in ("engine", "server") and not changes:
                return self._bad(h, "nothing to change: send the keys with their new values "
                                    'in "changes" (null removes one key)')

            # current values of the keys, for the change rows
            base_text = _read_text(path) if path and os.path.isfile(path) else ""
            have = _parse_env(base_text) if base_text else {}
            rows = []
            for k, v in changes.items():
                frm = have.get(k)
                if frm is not None:
                    frm = _unquote(frm)
                rows.append({"key": k, "from": frm, "to": v})
            # a no-op check: every row already says exactly this
            if rows and all(r["from"] is not None and _values_equal(r["from"], r["to"])
                            for r in rows):
                return self._bad(h, "nothing to change: the config file already says so")

            if kind in ("engine", "server"):
                block = "server" if kind == "server" else "engine"
                file_name = os.path.basename(path) if path else "copies.env"
            else:
                block = "entry"
                file_name = "models/%s.env" % name
            op = "remove" if remove else ("add" if (kind == "new" or not os.path.isfile(path or ""))
                                          else "set")
            paste = self._paste_for(path)
            proposal = {
                "op": op,
                "block": block,
                "name": name if kind == "entry" else (name if kind == "new" else ""),
                "file": file_name,
                "paste": paste,
                "add": self._add_text(kind, name, changes, remove) if paste else None,
                "changes": rows if not remove else [],
                "notes": self._notes(kind, changes, path),
                "target": target if isinstance(target, str) else (kind),
                "revision": _sha_of(path) if path else "",
            }
            if paste:
                # upstream config_edit.propose deletes "revision" when a paste is set: the card
                # then only offers a copy button (config.js:345) and can never be applied
                proposal.pop("revision", None)
            return self._ok(h, proposal)

    def _paste_for(self, path):
        """null when the file can be written from here, else the reason the card must be
        pasted by hand (chat.js:317 maps "no-file"/"read-only"; anything else reads as
        "this browser may not save")."""
        if not path or not os.path.isfile(path):
            if path and os.access(os.path.dirname(path) or ".", os.W_OK):
                return None      # a new entry file can be created in a writable models/ dir
            return "no-file"
        return None if self._writable(path) else "read-only"

    def _add_text(self, kind, name, changes, remove):
        """The text a paste card tells the user to add by hand (config.js:344 shows p.add)."""
        if remove:
            return ""
        if kind in ("engine", "server"):
            lines = [_assign_line(k, v) for k, v in changes.items() if v is not None]
            for k in changes:
                if changes[k] is None:
                    lines.append("# remove this line from $BLINE_HOME/copies.env: %s" % k)
            return "\n".join(lines)
        lines = ["# models/%s.env" % name]
        lines += [_assign_line(k, v) for k, v in changes.items() if v is not None]
        return "\n".join(lines)

    def _notes(self, kind, changes, path):
        """Upstream config_edit._notes: "own" when another entry sets the same key, plus a
        b-line-specific "command-line" note when the key is also given on the console's own
        command line (a command-line flag wins over the file)."""
        out = []
        if not changes:
            return out
        stems = [os.path.basename(p)[:-4] if os.path.basename(p).endswith(".env")
                 else os.path.basename(p) for p in self._model_files()]
        for k in changes:
            others = [s for s in stems
                      if s.lower() != (os.path.basename(path)[:-4].lower()
                                       if path and os.path.basename(path).endswith(".env") else "")
                      and k in _parse_env(_read_text(
                          os.path.join(_REPO, "models", s + ".env")))]
            if others:
                out.append({"kind": "own", "key": k, "names": others})
            try:
                words = _redact(_proc_cmdline(self._procfs))
                dashed = k.lower().replace("_", "-")
                if any(k in w or dashed in w for w in words):
                    out.append({"kind": "command-line", "names": [], "key": k})
            except Exception:
                pass
        return out

    # ============================================================ /api/salty/save

    def _api_salty_save(self, h, body):
        body = body if isinstance(body, dict) else {}
        with _LOCK:
            target = body.get("target")
            kind, name, path, err = self._resolve_target(target)
            if err:
                return self._bad(h, err)
            changes, remove, err = self._collect_changes(body)
            if err:
                return self._bad(h, err)
            if kind == "new":
                # resolve the entry name/path BEFORE the revision check: a proposal for a new
                # entry carries the revision of the (not yet existing) entry file, which is ""
                name = name or self._new_entry_name(changes)
                if not name:
                    return self._bad(h, 'a new model needs "model" or "name" in changes')
                path = self._entry_path(name)
            revision = body.get("revision")
            now = _sha_of(path) if path else ""
            if not isinstance(revision, str) or revision != now:
                # chat.js:622 reads e.body.proposal as a TOP-LEVEL sibling of "error", so this
                # cannot go through h._err: a fresh proposal is regenerated and sent together
                fresh = self._regenerate(target, kind, name, path, changes, remove)
                payload = {"error": {"message": "the config file changed since this was "
                                                "proposed; the proposal was refreshed",
                                     "type": "ConflictError", "code": 409},
                           "proposal": fresh}
                h._send(409, payload, extra=dict(self._sec))
                return 409
            have = {}   # the file's current values, for the response's change rows
            if kind in ("engine", "server"):
                if remove:
                    return self._bad(h, 'remove only applies to a model entry')
                if not changes:
                    return self._bad(h, "nothing to change")
                copies = self._copies_path()
                if not os.path.isfile(copies):
                    return self._bad(h, "there is no config file to save into "
                                        "($BLINE_HOME/copies.env does not exist)")
                # no whole-file _problems() validation here (the editor's Save does that): a
                # pre-existing by_hand line in copies.env must not block a key-scoped change,
                # and every rendered line is a validated XEN KEY=<quoted value> assignment
                base_text = _read_text(copies)
                have = _parse_env(base_text)
                text = _apply_to_text(base_text, changes)
                backup = self._backup([copies], "console salty save: %s" % copies)
                self._atomic_write(copies, text)
                file_name = os.path.basename(copies)
            else:
                if not os.path.isfile(path or ""):
                    if remove:
                        return self._bad(h, "there is nothing to remove: models/%s.env does not exist"
                                        % name)
                    # a new entry: start from its preset when one exists (the serve scripts do
                    # the same: preset lines minus the identity keys, plus the overrides)
                    preset = os.path.join(_REPO, "models", "presets", name + ".env")
                    text = ""
                    if os.path.isfile(preset):
                        keep = [l for l in _read_text(preset).split("\n")
                                if not (_XEN_ASSIGN.match(l) and
                                        _XEN_ASSIGN.match(l).group(1) in
                                        ("XEN_MODEL", "XEN_Q38_TP", "XEN_SERVED_NAME"))]
                        text = "\n".join(keep).rstrip("\n")
                    new_lines = [_assign_line(k, v) for k, v in changes.items() if v is not None]
                    text = (text + "\n" if text else "") + "\n".join(new_lines) + "\n"
                else:
                    if remove:
                        backup = self._backup([path], "console salty save: removed %s" % path)
                        try:
                            os.unlink(path)
                        except OSError as e:
                            return self._bad(h, "the entry file could not be removed: %s" % e)
                        return self._ok(h, {"backup": backup, "status": "saved",
                                            "file": "models/%s.env" % name, "changes": []})
                    base_text = _read_text(path)
                    have = _parse_env(base_text)
                    text = _apply_to_text(base_text, changes)
                # no whole-file _problems() validation here either: the entry file may legitimately
                # carry by_hand lines, and every rendered line is a validated XEN KEY=<quoted value>
                backup = self._backup([path], "console salty save: %s" % path)
                self._atomic_write(path, text)
                file_name = "models/%s.env" % name
            rows = [{"key": k, "from": (_unquote(have[k]) if k in have else None),
                     "to": v} for k, v in changes.items()]
            return self._ok(h, {"backup": backup, "status": "saved", "file": file_name,
                                "changes": rows})

    def _regenerate(self, target, kind, name, path, changes, remove):
        """A fresh proposal for the 409 body of /api/salty/save: same shape as /api/salty/propose,
        regenerated against the CURRENT file (chat.js re-renders the card with it)."""
        try:
            base_text = _read_text(path) if path and os.path.isfile(path) else ""
            have = _parse_env(base_text) if base_text else {}
            rows = []
            for k, v in changes.items():
                frm = have.get(k)
                if frm is not None:
                    frm = _unquote(frm)
                rows.append({"key": k, "from": frm, "to": v})
            if kind in ("engine", "server"):
                block = "server" if kind == "server" else "engine"
                file_name = os.path.basename(path) if path else "copies.env"
                out_name = ""
            else:
                block = "entry"
                file_name = "models/%s.env" % name
                out_name = name
            paste = self._paste_for(path)
            proposal = {"op": "remove" if remove else ("add" if not os.path.isfile(path or "")
                                                      else "set"),
                        "block": block, "name": out_name, "file": file_name,
                        "paste": paste,
                        "add": self._add_text(kind, name, changes, remove) if paste else None,
                        "changes": rows if not remove else [],
                        "notes": [], "target": target, "revision": _sha_of(path) if path else ""}
            if paste:
                # same as /api/salty/propose: a paste card only offers the copy button, so the
                # regenerated card must not carry an applyable revision either
                proposal.pop("revision", None)
            return proposal
        except Exception:
            return {"op": "set", "block": "engine", "name": "", "file": "copies.env",
                    "paste": None, "add": None, "changes": [], "notes": [],
                    "target": target, "revision": _sha_of(self._copies_path())}


def _unquote(raw):
    """The raw right-hand side of an env line -> the value as JSON (quotes stripped when the
    line was written quoted, so a card's "from" shows the value, not the shell syntax)."""
    s = raw.strip()
    if len(s) >= 2 and s[0] == "'" and s[-1] == "'":
        return s[1:-1].replace("'\\''", "'")
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        return s[1:-1]
    return s


def _values_equal(frm, to):
    """Compare an existing raw value with a proposed one for the no-op check."""
    if to is None:
        return False
    if isinstance(to, bool):
        return frm in ("1", "0", "true", "false") and frm.lower() in (
            ("1", "true") if to else ("0", "false"))
    if isinstance(to, (int, float)):
        try:
            return float(frm) == float(to)
        except (TypeError, ValueError):
            return False
    return str(to) == str(frm)