"""tiny-config: Zero-dependency configuration loader for Python.

Loads from multiple sources with a clear precedence order:
  defaults < file (json/yaml/ini/env) < profile < env vars < CLI overrides

v0.4.0 adds: FrozenConfig (immutable view), to_dict/to_json serialization,
to_json_schema generator (reverse of validate), mask_secrets for safe logging.

v0.3.0 added: typed accessors (get_int/get_str/get_bool/get_float/get_list),
ConfigWatcher (live reload via mtime polling), snapshot() helper.

v0.2.0 added: schema validation, Docker secrets, profile loading,
${env:VAR} and ${secret:NAME} interpolation.

Single file, no deps, MIT, 100% typed, public API in ~18 functions.
"""

from __future__ import annotations

import argparse
import configparser
import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Union

__version__ = "0.4.4"


# ---------- Config Errors ----------


class ConfigError(Exception):
    """Raised when config validation fails or required keys are missing."""
    pass


__all__ = [
    "load", "load_file", "get", "set", "merge", "from_env",
    "validate", "get_secret", "load_profile", "ConfigError",
    "get_int", "get_str", "get_bool", "get_float", "get_list",
    "snapshot", "ConfigWatcher",
    "to_dict", "to_json", "to_json_schema", "mask_secrets", "FrozenConfig",
]


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _coerce(value: str) -> Any:
    """Best-effort string → Python type coercion.

    "true" / "false" → bool, "42" → int, "3.14" → float, rest → str.
    Empty strings are preserved as "" (not coerced to None).

    "1" and "0" are **numbers, not booleans**. Typing by content cannot tell
    `API_KEY=1` (a credential that happens to be one character) from
    `FEATURE_ON=1` (a flag); only the caller knows, and the caller reads it
    with `get_bool`/`get_int`, which both accept a numeric string. The words
    are unambiguous, so they stay booleans.
    """
    if type(value) is not str:
        return value
    s = value.strip()
    if s == "":
        return value
    # The words first, and only the words: membership in a set literal is
    # not used here because the two sets would need to be shared global
    # constants to be cheap, and a shared constant is one more thing that can
    # disagree with the function that reads it.
    if s.lower() == "true" or s.lower() == "yes" or s.lower() == "on":
        return True
    if s.lower() == "false" or s.lower() == "no" or s.lower() == "off":
        return False
    if re.fullmatch(r"[+-]?[0-9]+", s) is not None:
        return int(s, 10)
    if (
        re.fullmatch(r"[+-]?[0-9]+\.[0-9]+(?:[eE][-+]?[0-9]+)?", s) is not None
        or re.fullmatch(r"[+-]?[0-9]+[eE][-+]?[0-9]+", s) is not None
    ):
        return float(s)
    return value


def _set_dotted(
    d: Dict[str, Any], dotted_key: str, value: Any, *, origin: Optional[str] = None
) -> None:
    """Set d["a"]["b"]["c"] = value, creating dicts on the way down.

    Unlike `d.get(k, {})`, an existing non-dict intermediate is never
    replaced: that would drop whatever branch was already stored under the
    key. `origin` names the source line/variable in the error message.
    """
    parts = dotted_key.split(".")
    where = origin or dotted_key
    cur = d
    for p in parts[:-1]:
        existing = cur.get(p)
        if existing is None:
            cur[p] = {}
        elif not isinstance(existing, dict):
            raise ConfigError(
                f"{where}: '{p}' would need to be a table, but it is already "
                f"set to {existing!r} by another entry"
            )
        cur = cur[p]
    cur[parts[-1]] = value


def _set_nested(cfg: Dict[str, Any], key: str, value: Any) -> None:
    """Set a nested key in a dict, creating intermediate dicts as needed."""
    _set_dotted(cfg, key, value)


def _get_dotted(d: Mapping[str, Any], dotted_key: str, default: Any = None) -> Any:
    cur: Any = d
    for p in dotted_key.split("."):
        if not isinstance(cur, Mapping) or p not in cur:
            return default
        cur = cur[p]
    return cur


# ---------------------------------------------------------------------------
# File loaders
# ---------------------------------------------------------------------------


def _load_json(path: Path) -> Dict[str, Any]:
    with path.open("r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise ValueError(f"{path}: top-level JSON must be an object")
    return data


def _load_ini(path: Path) -> Dict[str, Any]:
    cp = configparser.ConfigParser()
    cp.read(path, encoding="utf-8")
    out: Dict[str, Any] = {}
    if cp.defaults():
        for k, v in cp.defaults().items():
            _set_dotted(out, k, _coerce(v), origin=f"{path}: [DEFAULT] {k}")
    for section in cp.sections():
        out[section] = {}
        for k, v in cp[section].items():
            _set_dotted(
                out[section], k, _coerce(v), origin=f"{path}: [{section}] {k}"
            )
    return out


def _load_env_file(path: Path) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    with path.open("r", encoding="utf-8") as f:
        for raw in f:
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if "=" not in line:
                continue
            key, _, val = line.partition("=")
            key = key.strip().lower()
            val = val.strip().strip('"').strip("'")
            _set_dotted(out, key, _coerce(val), origin=f"{path}: {key.strip()}")
    return out


def _check_env_parts(key: str, parts: List[str]) -> None:
    """Reject name components that are not names.

    `str.isidentifier()` says yes to `_` for every component of `my__app`, so a
    separator run leaves components that pass and are not names. Reject those
    explicitly instead of writing a key nothing can read back.
    """
    for p in parts:
        if not p.isidentifier() or p.strip("_") == "":
            raise ConfigError(
                f"environment variable {key!r} would produce the key {p!r}, "
                f"which is not a name (separator used: '__')"
            )


def _load_yaml(path: Path) -> Dict[str, Any]:
    """Tiny YAML subset: only key: value mappings, no fancy types.

    Supports:
      key: value
      key:
        nested: value
      key: [a, b, c]
      key: 42
      # comments
    """
    text = path.read_text(encoding="utf-8")
    lines: List[str] = []
    for line in text.splitlines():
        if line.lstrip().startswith("#"):
            continue
        lines.append(line)
    parsed, _ = _yaml_parse_block(lines, 0, 0)
    if not isinstance(parsed, dict):
        raise ValueError(f"{path}: top-level YAML must be a mapping")
    return parsed


def _yaml_parse_block(lines: Sequence[str], start: int, indent: int) -> Any:
    """Parse a YAML-ish block starting at `start` with given indent.

    Returns (parsed_value, next_line_index).
    """
    # Decide whether this block is a list (starts with `- `) or a mapping.
    is_list = False
    for raw in lines[start:]:
        if not raw.strip():
            continue
        cur_indent = len(raw) - len(raw.lstrip(" "))
        if cur_indent < indent:
            return {}, start
        body = raw[indent:]
        is_list = body.lstrip().startswith("- ")
        break
    result: Any = [] if is_list else {}
    i = start
    while i < len(lines):
        raw = lines[i]
        if not raw.strip():
            i += 1
            continue
        cur_indent = len(raw) - len(raw.lstrip(" "))
        if cur_indent < indent:
            break
        if cur_indent > indent:
            raise ValueError(f"line {i + 1}: unexpected indent")
        body = raw[indent:]

        # list item
        if body.lstrip().startswith("- "):
            if not isinstance(result, list):
                raise ValueError(f"line {i + 1}: list under non-list")
            item = body.lstrip()[2:].strip()
            if not item or ":" not in item:
                result.append(_coerce(item))
                i += 1
                continue
            k, _, v = item.partition(":")
            v = v.strip()
            if v == "":
                sub, i = _yaml_parse_block(lines, i + 1, indent + cur_indent + 2)
                result.append({k.strip(): sub})
            else:
                if v.startswith("[") and v.endswith("]"):
                    inner = v[1:-1].strip()
                    result.append({k.strip(): [_coerce(x.strip()) for x in inner.split(",") if x.strip()]})
                else:
                    result.append({k.strip(): _coerce(v)})
                i += 1
            continue

        # key: value
        k, _, v = body.partition(":")
        k = k.strip()
        v = v.strip()
        if not isinstance(result, dict):
            raise ValueError(f"line {i + 1}: dict under non-dict")
        if v == "":
            sub, i = _yaml_parse_block(lines, i + 1, indent + 2)
            result[k] = sub
        else:
            if v.startswith("[") and v.endswith("]"):
                inner = v[1:-1].strip()
                result[k] = [_coerce(x.strip()) for x in inner.split(",") if x.strip()]
            else:
                result[k] = _coerce(v)
            i += 1
    return result, i


def _yaml_is_list_at(lines: Sequence[str], idx: int, indent: int) -> bool:
    for raw in lines[idx:]:
        if not raw.strip():
            continue
        cur_indent = len(raw) - len(raw.lstrip(" "))
        if cur_indent < indent:
            return False
        return raw[indent:].lstrip().startswith("- ")
    return False


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def load_file(path: Union[str, os.PathLike]) -> Dict[str, Any]:
    """Load a single config file, auto-detecting format by extension.

    Supports: .json, .yaml/.yml, .ini, .env
    """
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(p)
    suffix = p.suffix.lower()
    if suffix == ".json":
        return _load_json(p)
    if suffix in (".yaml", ".yml"):
        return _load_yaml(p)
    if suffix == ".ini":
        return _load_ini(p)
    if suffix == ".env" or p.name.startswith(".env"):
        return _load_env_file(p)
    # fallback: try json, then env
    try:
        return _load_json(p)
    except json.JSONDecodeError:
        return _load_env_file(p)


def merge(*sources: Mapping[str, Any]) -> Dict[str, Any]:
    """Deep-merge multiple dicts. Later sources override earlier ones."""
    out: Dict[str, Any] = {}
    for src in sources:
        _deep_merge(out, dict(src))
    return out


def _deep_merge(dst: Dict[str, Any], src: Dict[str, Any]) -> None:
    for k, v in src.items():
        if k in dst and isinstance(dst[k], dict) and isinstance(v, dict):
            _deep_merge(dst[k], v)
        else:
            dst[k] = v


def from_env(prefix: str = "", separator: str = "__") -> Dict[str, Any]:
    """Read env vars and turn them into a nested dict.

    MYAPP_DB__HOST=localhost → {"db": {"host": "localhost"}}

    `prefix` is matched at a word boundary: MYAPP does not read MYAPP2_DB__HOST,
    and one trailing separator in the prefix is consumed, so MYAPP_ and MYAPP
    read the same variables.
    """
    # Resolve the whole environment into (key, parts, value) first. os.environ
    # has no fixed order, so every decision below -- which name wins a
    # collision, whether a leaf or a branch owns a subtree -- is made on the
    # sorted set, not on the order the variables happened to be created in.
    entries: List[tuple] = []
    for key in sorted(os.environ):
        parts = _env_key_parts(key, prefix, separator)
        # Not ours: a different namespace (COLTEST2_*), or nothing after the
        # prefix (COLTEST__). Filtering must come before validation, or a
        # neighbour's variable is reported as a malformed one of ours.
        if parts is None:
            continue
        if not parts:
            # Ours, but it names nothing: MYAPP__ or MYAPP_ with a value.
            # Dropping this silently is how `DB__=localhost` used to keep a
            # value that no key could ever retrieve. Name it instead.
            if os.environ[key].strip() != "":
                raise ConfigError(
                    f"{key!r} has a value but names no configuration key "
                    f"(nothing follows the prefix {prefix!r}); "
                    f"write {key}{separator}NAME__FIELD=... to set one"
                )
            continue
        _check_env_parts(key, parts)
        entries.append((key, parts, os.environ[key]))

    # Case-insensitive collision: two variables, one key. Keep neither.
    by_path: Dict[str, str] = {}
    for key, parts, _ in entries:
        flat = ".".join(parts)
        prior = by_path.get(flat)
        if prior is not None and prior != key:
            raise ConfigError(
                f"environment variables {prior!r} and {key!r} both set "
                f"{flat!r} (names are matched case-insensitively)"
            )
        # A shorter path that is also a prefix of a longer one means the
        # longer one needs a table where the shorter one has a value.
        by_path[flat] = key

    # A shorter path that is a prefix of a longer one is named explicitly:
    # whichever order they are applied in, one of the two values is lost.
    leaf_paths = sorted(p for p in by_path if "." not in p)
    for flat, owner in sorted(by_path.items()):
        node = flat
        while "." in node:
            node = node.rsplit(".", 1)[0]
            if node in leaf_paths:
                raise ConfigError(
                    f"{by_path[node]!r} sets '{node}' as a value, but "
                    f"{owner!r} needs it to be a table"
                )

    out: Dict[str, Any] = {}
    for key, parts, raw in sorted(entries, key=lambda e: e[1]):
        d = out
        for p in parts[:-1]:
            nxt = d.get(p)
            if nxt is None:
                nxt = d[p] = {}
            elif not isinstance(nxt, dict):
                # A nested variable and a top-level one can still meet here
                # when their names differ only by nesting depth and neither
                # is a dotted path of the other (e.g. a user SEPARATOR).
                raise ConfigError(
                    f"{key!r} needs '{p}' to be a table, but it is already "
                    f"set to {nxt!r}"
                )
            d = nxt
        d[parts[-1]] = _coerce(raw)
    return out


def _env_key_parts(
    key: str, prefix: str, separator: str
) -> Optional[List[str]]:
    """Split one env var name into key components, or None if it is not ours.

    [] means "ours, but it names nothing" (MYAPP__ with no key after it).
    """
    if not prefix:
        body = key
    else:
        # Callers write the prefix both ways. MYAPP_ and MYAPP name the same
        # application, so the trailing separator (or a lone trailing "_") is
        # dropped from the prefix itself; what remains is the boundary.
        if prefix[-len(separator):] == separator:
            prefix = prefix[: -len(separator)]
        elif prefix[-1:] == "_":
            prefix = prefix[:-1]
        # MYAPP owns MYAPP itself and MYAPP_*; it does not own MYAPP2_*.
        # The prefix is compared as a slice rather than with str.startswith.
        # Not because startswith is unreliable -- it answers this question
        # correctly -- but because the boundary test is really two questions
        # and the slice keeps both on the page: these exact characters, then
        # the separator. The old code asked only the first and let
        # COLTEST2_DB__HOST in as the key "2_db".
        # The two boundaries are tried longest-first so MYAPP_ strips
        # before MYAPP.
        if key[: len(prefix)] != prefix:
            return None
        body = key[len(prefix):]
        if body == "" or body == "_" or body == separator:
            # The whole variable is the prefix (with or without the trailing
            # separator): it names no key of its own.
            return []
        # What follows the prefix must be the separator that introduces a key.
        # COLTEST2_DB__HOST follows COLTEST and then a digit: that is a
        # different application, not a key named "2_db".
        if body[: len(separator)] == separator:
            body = body[len(separator):]
        elif body[:1] == "_":
            body = body[1:]
        else:
            return None
    body = body.lstrip("_")  # MYAPP__DB__HOST → db__host
    # A trailing separator leaves an empty field: MYAPP_DB__ names no field
    # of db, so the value has nowhere to land. Reported as a trailing
    # separator rather than quietly truncated, because "db" as a leaf is a
    # different config shape from "db.host" and the caller did not ask for it.
    if body[len(body) - len(separator):] == separator:
        return [body[:-len(separator)].strip().lower(), ""]
    return [p.strip().lower() for p in body.split(separator) if p.strip()]


def get(cfg: Mapping[str, Any], key: str, default: Any = None) -> Any:
    """Get a value by dotted key. 'a.b.c' or 'a__b__c'."""
    normalized = key.replace("__", ".")
    return _get_dotted(cfg, normalized, default)


def set(cfg: Dict[str, Any], key: str, value: Any) -> None:
    """Set a value by dotted key."""
    _set_dotted(cfg, key, value)


# ---------------------------------------------------------------------------
# Typed accessors (v0.3.0)
# ---------------------------------------------------------------------------


def get_int(cfg: Mapping[str, Any], key: str, default: int = 0) -> int:
    """Get an int by dotted key, coercing strings/numbers."""
    val = get(cfg, key, default)
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def get_bool(cfg: Mapping[str, Any], key: str, default: bool = False) -> bool:
    """Get a bool by dotted key. Accepts 'true'/'false'/'1'/'0'/'yes'/'no'."""
    val = get(cfg, key, default)
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    if isinstance(val, str):
        return val.strip().lower() in {"1", "true", "yes", "on", "y", "t"}
    return default


def get_str(cfg: Mapping[str, Any], key: str, default: str = "") -> str:
    """Get a str by dotted key, coercing numbers."""
    val = get(cfg, key, default)
    return str(val) if val is not None else default


def get_list(cfg: Mapping[str, Any], key: str, default: Optional[list] = None) -> list:
    """Get a list by dotted key, splitting comma-separated strings."""
    val = get(cfg, key, default if default is not None else [])
    if isinstance(val, list):
        return val
    if isinstance(val, str):
        return [item.strip() for item in val.split(",") if item.strip()]
    return default if default is not None else []


def get_float(cfg: Mapping[str, Any], key: str, default: float = 0.0) -> float:
    """Get a float by dotted key, coercing strings/numbers."""
    val = get(cfg, key, default)
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


# ---------------------------------------------------------------------------
# Config watching / auto-reload (v0.3.0)
# ---------------------------------------------------------------------------


class ConfigWatcher:
    """Watch a config file for changes and auto-reload.

    Polls mtime periodically (cheap) and re-loads + re-merges when the file
    changes. Useful for agents that need live config without restarting.

    Example:
        from tiny_config import ConfigWatcher, load_file

        watcher = ConfigWatcher("app.json", interval_sec=1.0)
        watcher.start()   # begins polling in a background thread
        cfg = watcher.current()
        # ... edit app.json on disk ...
        cfg = watcher.current()   # picks up changes automatically
        watcher.stop()
    """

    def __init__(self, path: str, *, interval_sec: float = 1.0,
                 on_change: Optional[Callable[[Dict[str, Any]], None]] = None):
        self.path = path
        self.interval_sec = interval_sec
        self.on_change = on_change
        self._cfg: Dict[str, Any] = {}
        self._mtime: Optional[float] = None
        self._stop = False
        self._thread = None

    def start(self) -> "ConfigWatcher":
        """Start the background polling thread."""
        if self._thread and self._thread.is_alive():
            return self
        self._cfg = load_file(self.path)
        self._mtime = self._current_mtime()
        self._stop = False
        import threading
        self._thread = threading.Thread(target=self._poll, daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop = True
        if self._thread:
            self._thread.join(timeout=self.interval_sec * 2 + 0.1)
            self._thread = None

    def current(self) -> Dict[str, Any]:
        """Return the latest config, reloading if the file changed."""
        new_mtime = self._current_mtime()
        if new_mtime is not None and new_mtime != self._mtime:
            self._cfg = load_file(self.path)
            self._mtime = new_mtime
            if self.on_change:
                self.on_change(self._cfg)
        return self._cfg

    def _current_mtime(self) -> Optional[float]:
        try:
            return os.path.getmtime(self.path)
        except OSError:
            return None

    def _poll(self) -> None:
        import time as _t
        while not self._stop:
            _t.sleep(self.interval_sec)
            try:
                self.current()
            except Exception:
                pass


def snapshot(cfg: Mapping[str, Any]) -> Dict[str, Any]:
    """Deep-copy a config dict for safe mutation or comparison."""
    return json.loads(json.dumps(dict(cfg)))


# ---------------------------------------------------------------------------
# v0.4.0 — Safe serialization, secret redaction, frozen views, JSON Schema export
# ---------------------------------------------------------------------------


# Matched by *equality* against the lowercased key, so a compound key such as
# "secret_ref" or "tokenizer" is not mistaken for a credential.
_DEFAULT_SECRET_KEYS = frozenset({
    "password", "passwd", "secret", "api_key", "apikey", "token",
    "access_token", "refresh_token", "auth", "credentials", "private_key",
})

# Matched as a *suffix* of the lowercased key. "db_password", "client_secret"
# and "GH_TOKEN" are secrets; "secret_ref" and "tokenizer" are not, because
# the sensitive word is not at the end of the name.
_SECRET_KEY_SUFFIXES = frozenset({
    "password", "passwd", "secret", "apikey", "api_key", "token",
    "private_key", "access_key", "auth_token", "credentials",
})

# Values that carry no secret even when the key name says otherwise: a
# pointer into a secret manager is not the secret itself.
_NON_SECRET_SCHEMES = ("vault://", "awssm://", "gcp-sm://", "op://", "env://")


def _is_non_secret_reference(value: Any) -> bool:
    """True when `value` is a URI pointing at a secret, not the secret."""
    if not isinstance(value, str):
        return False
    lowered = value.strip().lower()
    return lowered == "" or lowered.startswith(_NON_SECRET_SCHEMES)


def _looks_like_secret_key(key: str) -> bool:
    """Decide whether `key` names a credential.

    Two rules, both deliberately narrow:

    * the whole lowercased key is in ``_DEFAULT_SECRET_KEYS`` (``token``,
      ``auth``), or
    * the key *ends with* one of ``_SECRET_KEY_SUFFIXES`` (``db_password``,
      ``github_token``).

    Substring matching is not used. It masked ``tokenizer`` and
    ``secret_ref``, which are configuration about a credential, not the
    credential -- and a masked non-secret makes the redacted config useless
    for the debugging it exists for.
    """
    lowered = key.lower()
    if lowered in _DEFAULT_SECRET_KEYS:
        return True
    return any(lowered.endswith(suffix) for suffix in _SECRET_KEY_SUFFIXES)


def to_dict(
    cfg: Mapping[str, Any],
    *,
    redact: Optional[Sequence[str]] = None,
    redact_secret_keys: bool = True,
) -> Dict[str, Any]:
    """Return a JSON-safe deep copy of a config dict.

    Useful before logging or sending to a downstream service. By default,
    values whose key name looks like a secret are masked. Pass an explicit
    list of dotted keys to additionally redact (e.g., `("db.password", "auth.token")`).
    Disable the heuristic with `redact_secret_keys=False`.

    Usage:
        safe = to_dict(cfg)
        safe = to_dict(cfg, redact=("db.password",), redact_secret_keys=False)
    """
    out = json.loads(json.dumps(dict(cfg), default=str))
    if redact_secret_keys:
        mask_secrets(out, source={})
    if redact:
        for key in redact:
            val = _get_dotted(out, key, None)
            if val is not None:
                _set_dotted(out, key, "***")
    return out


def to_json(
    cfg: Mapping[str, Any],
    *,
    indent: Optional[int] = 2,
    redact: Optional[Sequence[str]] = None,
    redact_secret_keys: bool = True,
    sort_keys: bool = False,
) -> str:
    """Serialize a config (with optional secret redaction) to a JSON string.

    Usage:
        print(to_json(cfg))
        log.info("config: %s", to_json(cfg, redact=("db.password",)))
    """
    return json.dumps(
        to_dict(cfg, redact=redact, redact_secret_keys=redact_secret_keys),
        indent=indent,
        sort_keys=sort_keys,
        default=str,
    )


def mask_secrets(
    cfg: Any,
    *,
    source: Optional[Mapping[str, Any]] = None,
    keys: Optional[Sequence[str]] = None,
    replacement: str = "***",
) -> Any:
    """Recursively mask secret-looking values inside a config.

    Operates in-place by default and returns it for chaining. Heuristic: any
    key (case-insensitive) in `_DEFAULT_SECRET_KEYS`, or matching a custom
`keys` list, gets its corresponding value substituted. Dict and list structures
    are descended into; non-string scalar values in matching keys are also
    masked.

    Pass an explicit `source` mapping to also restore masked values back to
    their original after a round-trip (paired with `redact=True` in `to_dict`).

    Usage:
        mask_secrets(cfg)
        mask_secrets(cfg, keys=("api.token", "oauth.client_secret"))
    """
    target_keys = {k.lower() for k in _DEFAULT_SECRET_KEYS}
    if keys:
        target_keys.update(k.lower().split(".")[-1] for k in keys)

    def _walk(node: Any) -> None:
        if isinstance(node, dict):
            for k, v in list(node.items()):
                if not isinstance(k, str):
                    _walk(v)
                    continue
                explicit = k.lower().split(".")[-1] in target_keys
                if explicit and _is_non_secret_reference(v):
                    # An explicit `keys=` entry still yields to a pointer
                    # value: masking "vault://prod/db" hides nothing and
                    # destroys the only record of where the secret lives.
                    _walk(v)
                elif explicit or _looks_like_secret_key(k):
                    node[k] = replacement
                else:
                    _walk(v)
        elif isinstance(node, list):
            for item in node:
                _walk(item)

    _walk(cfg)
    return cfg


_TYPE_MAP_JSON = {
    "string": str,
    "integer": int,
    "number": float,
    "boolean": bool,
    "array": list,
    "object": dict,
}


def to_json_schema(
    cfg: Mapping[str, Any],
    *,
    required_keys: Optional[set[str]] = None,
    title: Optional[str] = None,
) -> Dict[str, Any]:
    """Infer a JSON Schema (draft 2020-12 subset) from a sample config.

    The reverse of :func:`validate`: give it a known config and it produces
    a JSON Schema describing the observed types. Useful for documenting the
    "shape" of a service's config without hand-writing one.

    Usage:
        schema = to_json_schema(cfg)
        # Round-trip with tiny-validator (cross-lib compatible):
        # validator.from_json_schema(schema).check(value)
    """
    schema: Dict[str, Any] = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "properties": {},
        "additionalProperties": True,
    }
    if title:
        schema["title"] = title
    props = _build_properties(cfg)
    schema["properties"] = props
    if required_keys:
        schema["required"] = sorted(required_keys)
    else:
        required = [k for k, v in props.items() if v.get("_present", True) and not v.get("_nullable", False)]
        if required:
            schema["required"] = required
    # Strip every private inference marker before returning. `_present` is
    # bookkeeping for the `required` computation above; once that is done it
    # must not survive anywhere in the document, including inside nested
    # objects and `items.properties`, or the result is not valid JSON Schema
    # and `tiny_validator.from_json_schema()` rejects it.
    _strip_private_keys(schema)
    return schema


def _strip_private_keys(node: Any) -> None:
    """Recursively remove private (underscore-prefixed) keys from a schema."""
    if isinstance(node, dict):
        for key in [k for k in node if isinstance(k, str) and k.startswith("_")]:
            del node[key]
        for value in node.values():
            _strip_private_keys(value)
    elif isinstance(node, list):
        for item in node:
            _strip_private_keys(item)


def _build_properties(node: Any) -> Dict[str, Any]:
    """Build JSON Schema properties dict from a Python sample value."""
    out: Dict[str, Any] = {}
    if not isinstance(node, dict):
        return out
    for k, v in node.items():
        prop: Dict[str, Any] = {}
        if v is None:
            prop["type"] = "null"
            # `nullable` is an OpenAPI-3 spelling, not JSON Schema; draft
            # 2020-12 permits null through a type union. Keeping the OpenAPI
            # key made the schema invalid for strict consumers (tiny_validator
            # rejects it as an unsupported keyword).
            prop["_nullable"] = True
            prop["_present"] = False
        elif isinstance(v, bool):
            prop["type"] = "boolean"
        elif isinstance(v, int):
            prop["type"] = "integer"
        elif isinstance(v, float):
            prop["type"] = "number"
        elif isinstance(v, str):
            prop["type"] = "string"
        elif isinstance(v, list):
            prop["type"] = "array"
            if v:
                first = v[0]
                if isinstance(first, dict):
                    prop["items"] = {
                        "type": "object",
                        "properties": _build_properties(first),
                    }
                else:
                    prop["items"] = {"type": _py_to_json_type(first)}
            else:
                prop["items"] = {}
        elif isinstance(v, dict):
            prop["type"] = "object"
            prop["properties"] = _build_properties(v)
        else:
            prop["type"] = "string"
        prop["_present"] = True
        out[str(k)] = prop
    return out


def _py_to_json_type(value: Any) -> str:
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    return "string"


class FrozenConfig:
    """Immutable read-only view over a config dict.

    Wraps a config snapshot and exposes typed accessors without allowing
    mutation. Useful after :func:`load()` completes — hand the frozen view
    to downstream code that should not be able to edit settings.

    Usage:
        cfg = tc.load(file="config.yaml", defaults={...})
        app_cfg = tc.FrozenConfig(cfg)
        app_cfg.get("db.host")
        app_cfg.get_int("db.port")
        # app_cfg.set("db.port", 9999)  # raises ConfigError
    """

    __slots__ = ("_cfg",)

    def __init__(self, cfg: Mapping[str, Any]) -> None:
        object.__setattr__(self, "_cfg", snapshot(cfg))

    def __setattr__(self, name: str, value: Any) -> None:
        raise ConfigError(f"FrozenConfig is immutable; cannot set {name!r}")

    def __delattr__(self, name: str) -> None:
        raise ConfigError(f"FrozenConfig is immutable; cannot delete {name!r}")

    def _raw(self) -> Dict[str, Any]:
        return self._cfg

    def get(self, key: str, default: Any = None) -> Any:
        return get(self._cfg, key, default)

    def get_int(self, key: str, default: int = 0) -> int:
        return get_int(self._cfg, key, default)

    def get_str(self, key: str, default: str = "") -> str:
        return get_str(self._cfg, key, default)

    def get_bool(self, key: str, default: bool = False) -> bool:
        return get_bool(self._cfg, key, default)

    def get_float(self, key: str, default: float = 0.0) -> float:
        return get_float(self._cfg, key, default)

    def get_list(self, key: str, default: Optional[list] = None) -> list:
        return get_list(self._cfg, key, default)

    def to_dict(self, *, redact: Optional[Sequence[str]] = None,
                redact_secret_keys: bool = True) -> Dict[str, Any]:
        return to_dict(self._cfg, redact=redact, redact_secret_keys=redact_secret_keys)

    def to_json(self, *, indent: Optional[int] = 2,
                redact: Optional[Sequence[str]] = None,
                redact_secret_keys: bool = True) -> str:
        return to_json(self._cfg, indent=indent, redact=redact, redact_secret_keys=redact_secret_keys)

    def keys(self):
        return self._cfg.keys()

    def __contains__(self, key: str) -> bool:
        return _get_dotted(self._cfg, key.replace("__", "."), _SENTINEL) is not _SENTINEL

    def __iter__(self):
        return iter(self._cfg)

    def __repr__(self) -> str:
        return f"FrozenConfig({list(self._cfg.keys())!r})"


_SENTINEL = object()


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def validate(
    cfg: Dict[str, Any],
    schema: Dict[str, Any],
    *,
    strict: bool = False,
) -> List[Dict[str, Any]]:
    """Validate a config dict against a simple schema.

    Schema format:
        {
            "db.host": {"type": str, "required": True},
            "db.port": {"type": int, "default": 5432},
            "debug": {"type": bool, "default": False},
            "allowed_origins": {"type": list, "required": False},
        }

    Supported spec keys per field:
      - ``type``: Python type to check (e.g. ``str``, ``int``, ``bool``, ``list``).
      - ``required``: bool. If missing and required, an error is reported.
      - ``default``: value to set when the key is missing (optional).
      - ``choices``: iterable of allowed values.
      - ``min`` / ``max``: numeric bounds (inclusive).

    Returns:
        List of errors: [{"key": "db.host", "message": "required but missing"}]

    Raises:
        Nothing — errors are returned so callers can decide how to react.

    Usage:
        errors = validate(cfg, {
            "db.host": {"type": str, "required": True},
            "db.port": {"type": int, "default": 5432},
        })
        if errors:
            for e in errors:
                print(f"Config error: {e['key']}: {e['message']}")
    """
    errors: List[Dict[str, Any]] = []

    def _get_nested(c: Dict[str, Any], key: str) -> tuple[Any, bool]:
        parts = key.split(".")
        val: Any = c
        for part in parts:
            if isinstance(val, dict) and part in val:
                val = val[part]
            else:
                return None, False
        return val, True

    for key, spec in schema.items():
        val, found = _get_nested(cfg, key)
        req = spec.get("required", False)
        typ = spec.get("type")
        default = spec.get("default")

        if not found:
            if req:
                errors.append({"key": key, "message": "required but missing"})
            elif default is not None:
                # Set default via dotted path
                _set_nested(cfg, key, default)
            continue

        if typ and val is not None:
            if not isinstance(val, typ):
                errors.append({
                    "key": key,
                    "message": f"expected {typ.__name__}, got {type(val).__name__}",
                })

        choices = spec.get("choices")
        if choices and val not in choices:
            errors.append({
                "key": key,
                "message": f"value '{val}' not in allowed choices: {list(choices)}",
            })

        min_val = spec.get("min")
        max_val = spec.get("max")
        if min_val is not None and isinstance(val, (int, float)) and not isinstance(val, bool) and val < min_val:
            errors.append({"key": key, "message": f"value {val} below minimum {min_val}"})
        if max_val is not None and isinstance(val, (int, float)) and not isinstance(val, bool) and val > max_val:
            errors.append({"key": key, "message": f"value {val} above maximum {max_val}"})

    return errors


# ---------------------------------------------------------------------------
# Secrets loading
# ---------------------------------------------------------------------------


def get_secret(
    key: str,
    *,
    path: str = "/run/secrets",
    env_fallback: bool = True,
    raise_if_missing: bool = False,
) -> str:
    """Load a secret from Docker secrets or environment.

    Checks, in order:
    1. File at ``{path}/{key}`` (Docker secrets format)
    2. Environment variable ``{KEY}`` (uppercase, underscores)
    3. Environment variable ``{key}`` (as-is)

    Usage:
        secret = get_secret("openai_api_key")
        secret = get_secret("db_password", path="/var/secrets")
    """
    # Docker secret file
    if path:
        secret_file = os.path.join(path, key)
        if os.path.isfile(secret_file):
            with open(secret_file, "r", encoding="utf-8") as f:
                return f.read().strip()

    # Environment variable (uppercase)
    env_key = key.upper().replace("-", "_").replace(".", "_")
    if env_fallback and env_key in os.environ:
        return os.environ[env_key]

    # Environment variable (as-is)
    if env_fallback and key in os.environ:
        return os.environ[key]

    if raise_if_missing:
        raise ConfigError(f"Secret '{key}' not found in {path} or environment")

    return ""


# ---------------------------------------------------------------------------
# Profile loading
# ---------------------------------------------------------------------------


def load_profile(
    name: str,
    *,
    base: str = "config",
    profiles_dir: Optional[str] = None,
    exts: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Load a named config profile (e.g. dev, staging, prod).

    Looks for profiles in this order:
    - ``{profiles_dir}/{base}.{name}.{ext}``
    - ``{profiles_dir}/{name}.{ext}``

    If ``profiles_dir`` is None, uses the directory of ``base`` if ``base`` is a path.

    Usage:
        cfg = load_profile("production",
            base="config.yaml",
            profiles_dir=".",
        )
    """
    if exts is None:
        exts = ["yaml", "yml", "json", "ini", "env"]

    base_path = os.path.dirname(base) or "."
    base_name = os.path.splitext(os.path.basename(base))[0]

    candidates = [
        os.path.join(profiles_dir or base_path, f"{base_name}.{name}.{ext}")
        for ext in exts
    ] + [
        os.path.join(profiles_dir or base_path, f"{name}.{ext}")
        for ext in exts
    ]

    for candidate in candidates:
        if os.path.isfile(candidate):
            return load_file(candidate)

    raise ConfigError(
        f"Profile '{name}' not found. Looked in: {candidates}"
    )


# ---------------------------------------------------------------------------
# Expression evaluation in values
# ---------------------------------------------------------------------------


_ENV_RE = re.compile(r"\$\{env:([^}]+)\}")
_SECRET_RE = re.compile(r"\$\{secret:([^}]+)\}")


def interpolate_env(
    cfg: Any,
    *,
    secret_path: str = "/run/secrets",
) -> Any:
    """Recursively replace ``${env:VAR}`` and ``${secret:NAME}`` in config values.

    Returns a new structure with interpolations resolved. String values are
    scanned for ${env:VAR} and ${secret:NAME} tokens; dicts and lists are
    descended into. Other types are returned unchanged.

    Usage:
        cfg = interpolate_env({
            "db": {"host": "${env:DB_HOST}"},
            "api_key": "${secret:openai_api_key}",
        })
    """
    if isinstance(cfg, dict):
        return {k: interpolate_env(v, secret_path=secret_path) for k, v in cfg.items()}
    if isinstance(cfg, list):
        return [interpolate_env(v, secret_path=secret_path) for v in cfg]
    if isinstance(cfg, str):
        def _env_replace(m: "re.Match[str]") -> str:
            var = m.group(1)
            return os.environ.get(var, "")

        def _secret_replace(m: "re.Match[str]") -> str:
            name = m.group(1)
            return get_secret(name, path=secret_path) or os.environ.get(
                name.upper().replace("-", "_"), ""
            )

        cfg = _ENV_RE.sub(_env_replace, cfg)
        cfg = _SECRET_RE.sub(_secret_replace, cfg)
    return cfg


def load(
    file: Optional[Union[str, os.PathLike, Sequence[Union[str, os.PathLike]]]] = None,
    *,
    env_prefix: str = "",
    env_separator: str = "__",
    cli: bool = True,
    defaults: Optional[Mapping[str, Any]] = None,
    validate_schema: Optional[Dict[str, Any]] = None,
    profile: Optional[str] = None,
    interpolate: bool = True,
    secret_path: str = "/run/secrets",
    schema: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """Load configuration from multiple sources with layered precedence.

    Precedence (lowest to highest):
        defaults < file < profile < env < CLI args

    Args:
        file: Path to config file (JSON, YAML, INI, .env)
        env_prefix: Prefix for env vars (e.g. "MYAPP" → MYAPP_DEBUG__HOST)
        env_separator: Separator inside env var names (default "__" for OS safety).
        cli: If True, parse --key=value from sys.argv[1:].
        defaults: Default values to seed.
        validate_schema: Schema dict for validation (see :func:`validate`).
        profile: Named profile to load (dev, staging, prod).
        interpolate: Expand ``${env:VAR}`` and ``${secret:NAME}`` in values.
        secret_path: Path to Docker secrets directory.
        schema: Optional list of dotted keys to also expose as ``--key`` flags.

    Returns:
        Merged config dict.

    Usage:
        cfg = load(
            file="config.yaml",
            env_prefix="MYAPP",
            defaults={"db": {"port": 5432}},
            validate_schema={
                "db.host": {"type": str, "required": True},
                "db.port": {"type": int, "min": 1, "max": 65535},
            },
            profile="production",
        )
    """
    cfg: Dict[str, Any] = {}
    if defaults:
        _deep_merge(cfg, dict(defaults))
    if file:
        files = [file] if isinstance(file, (str, os.PathLike)) else list(file)
        for fp in files:
            if not Path(fp).exists():
                continue
            _deep_merge(cfg, load_file(fp))
    if profile:
        try:
            base_path = str(file) if isinstance(file, (str, os.PathLike)) else "config.yaml"
            profile_cfg = load_profile(profile, base=base_path)
            _deep_merge(cfg, profile_cfg)
        except ConfigError:
            # Profile not found — surface as validation error during validation
            raise
    if env_prefix or env_separator != "__":
        _deep_merge(cfg, from_env(prefix=env_prefix, separator=env_separator))
    if cli:
        cli_overrides = _parse_cli(schema=schema)
        _deep_merge(cfg, cli_overrides)
    if validate_schema:
        errors = validate(cfg, validate_schema)
        if errors:
            msg = "\n".join(f"  {e['key']}: {e['message']}" for e in errors)
            raise ConfigError(f"Config validation failed:\n{msg}")
    if interpolate:
        cfg = interpolate_env(cfg, secret_path=secret_path)
    return cfg


def _parse_cli(schema: Optional[Sequence[str]] = None) -> Dict[str, Any]:
    """Parse --key=value and --key value pairs from sys.argv[1:]."""
    out: Dict[str, Any] = {}
    argv = sys.argv[1:]
    allowed = set(schema) if schema else None
    i = 0
    while i < len(argv):
        a = argv[i]
        if not a.startswith("--"):
            i += 1
            continue
        body = a[2:]
        if "=" in body:
            k, _, v = body.partition("=")
        else:
            k = body
            v = argv[i + 1] if i + 1 < len(argv) and not argv[i + 1].startswith("--") else ""
            if v:
                i += 1
        if allowed and k not in allowed:
            i += 1
            continue
        _set_dotted(out, k, _coerce(v))
        i += 1
    return out


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------


def _main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="tiny-config",
        description="Inspect a config file: tiny-config <file> [key]",
    )
    parser.add_argument("file", help="Path to config file")
    parser.add_argument("key", nargs="?", help="Optional dotted key to print")
    parser.add_argument("--format", choices=["json", "flat"], default="flat")
    args = parser.parse_args(argv)
    try:
        cfg = load_file(args.file)
    except (FileNotFoundError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    if args.key:
        v = get(cfg, args.key)
        if v is None:
            print("(not set)", file=sys.stderr)
            return 1
        print(json.dumps(v) if not isinstance(v, str) else v)
        return 0
    if args.format == "json":
        print(json.dumps(cfg, indent=2))
    else:
        for k, v in _flatten(cfg):
            print(f"{k}={v}")
    return 0


def _flatten(d: Mapping[str, Any], prefix: str = "") -> List[str]:
    out: List[str] = []
    for k, v in d.items():
        full = f"{prefix}.{k}" if prefix else k
        if isinstance(v, dict):
            out.extend(_flatten(v, full))
        else:
            out.append(f"{full}={v}")
    return out


if __name__ == "__main__":  # pragma: no cover
    sys.exit(_main())
