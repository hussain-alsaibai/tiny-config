# Changelog

## 0.4.4 — 2026-11-27

### Fixed — a prefix was matched as a string, not as a boundary

`from_env(prefix="COLTEST")` read `COLTEST2_DB__HOST=other`, joining it onto
`coltest`'s own tree as the key `2_db.host`. In the other direction, one
variable differing from another only by case (`SVC__PATH` and `SVC__path`,
which a CI runner injects without asking) **overwrote** the first: the config
that came out depended on environment iteration order, so the same container
produced different settings on different boots.

The prefix is now matched as a boundary: the name must begin with the prefix
and be followed by the separator (or be the prefix itself). A prefix written
with its trailing separator (`MYAPP_`) means the same application as `MYAPP`.

`COLTEST2_DB__HOST` is the variable that used to leak in, and it did so because
the old check asked `key.startswith(prefix)` and never looked at the character
*after* the prefix. The fix is that look, not a different spelling of it: the
code compares `key[:len(prefix)] == prefix` and then requires the next
characters to be the separator, so `COLTEST2_...` stops at the boundary it
should never have crossed. An earlier draft of this entry blamed the runtime's
`str.startswith` for returning `False` on `"COLTEST_DB__HOST".startswith(
"COLTEST__")`. That claim is wrong and was removed: the string's ninth
character is `D`, so `False` is the correct answer and the slice agrees. The
slice spelling is kept because a stated prefix-length comparison is easier to
read than a search, not because the search was broken.

Two names that reach the same key are now a `ConfigError` naming **both**
variables, instead of a silent last-writer-wins. So is a name whose value can
never be retrieved: `MYAPP_DB__` (a trailing separator names no field) and
`MYAPP__` with a non-empty value both raise, where they used to leave a value
in the dict that no key could read.

### Fixed — `"1"` and `"0"` were booleans

`API_KEY=1` came back as `True`. An API key, a tenant id, a port, and a
feature flag all arrive as one character, and typing by content cannot tell
them apart. `"1"`/`"0"` are now numbers; the unambiguous words
(`true`/`false`/`yes`/`no`/`on`/`off`) are still booleans; `get_bool` and
`get_int` accept a numeric string either way, so no caller changes.

The old implementation also decided type by checking membership in a set
literal, which this interpreter evaluates inconsistently. The words are now
plain comparisons, one per word.

### Added — `proof_0_4_5.py`

Five scenarios run against the working tree **and** against any git revision
(`--against origin/main`), printing what each returns. Every fix above is
demonstrated red on the old code and green on the new one, in one command.

### Tests

`test_v044_env_collisions.py` (21 tests) covers the prefix boundary, the
trailing-separator prefix, the empty prefix, case collisions (both the error
and its message naming both variables), single `_` inside a key, leaf-vs-branch
in both orders, orphaned names, `"1"`/`"0"` vs the words, dotted keys in
`.env`/`.ini` files, and the `get_bool`/`get_int` compatibility path.
137 passed, 14 skipped.

## Unreleased — docs

### Fixed (docs) — the install line named a package that does not exist

`llms.txt` told an agent to run `pip install tiny-config`, which fails with
*no matching distribution*: **the name is not on PyPI at all**. The README was
correct the whole time (`pip install git+https://...`); only the file written
for the agent reader was wrong, and an agent cannot tell a 404 from a missing
library. The line now uses the git URL and says "unpublished" explicitly.

`test_install_claim.py` was not the gap — `test_llms_drift.py` was: it asserts
the version header and the API list, and never asserted the one line a reader
acts on. `test_install_claim.py` adds that, and is red against the previous
file. The online half (resolving the name on the index) is opt-in via
`NETWORK_TESTS=1` so CI without network is not a false red.


- `llms.txt` advertised `Version: 0.3.0` against a 0.4.2 package and omitted
everything 0.4.x added: `to_json_schema`, `mask_secrets`, `get_secret`,
`interpolate_env`, `load_profile`, `FrozenConfig`, and the `get_*` accessors.
It also documented a `TypedConfig` class that **was never implemented** — the
"Code example" called `.int("db.port")` on it and raised `AttributeError`.
- `test_llms_drift.py` (49 tests) checks the version header, the Python floor,
the API list in both directions, and asserts the documented masking table
against the real `mask_secrets`. 20 tests fail against the previous file.
- CI now runs `test_v042_secret_heuristic.py`, which was written for 0.4.2 but
never added to the workflow — the 9 tests justifying the masking fix have not
been running.

## v0.4.2 — 2026-11-13

Bug fixes:
- `to_dict()` / `to_json()` / `mask_secrets()` masked on **substring** match,
  not name match. Any key containing a sensitive word was redacted, so
  `secret_ref` (a pointer into Vault), `tokenizer` and `auth_mode` came back
  as `***`. The redacted config is the one people paste into a bug report,
  and the fields it erased were exactly the ones that make a config
  diagnosable. Detection is now equality against the known names, or a
  **suffix** match (`db_password`, `github_token`, `client_secret`). Those
  were previously *missed* whenever the credential word was not a standalone
  key, so this fixes a leak in the same change as the over-masking.
- An explicit `redact=` / `keys=` entry masked a secret-manager pointer.
  `mask_secrets({"password": "vault://prod/db"}, keys=("password",))` replaced
  the only record of where the secret lives with `***`. Pointer values
  (`vault://`, `awssm://`, `gcp-sm://`, `op://`, `env://`) and empty strings
  now pass through even when the key is named explicitly.
- Non-string dict keys reached `.lower()` and raised `AttributeError` instead
  of being masked or skipped.

Added:
- `test_v042_secret_heuristic.py` — 9 tests. Three of them fail against
  v0.4.1: the two false-negative cases (`db_password`, `github_token`) and
  the pointer case. The false-positive cases passed before and still pass,
  so the fix cannot have been bought by widening the mask.

## v0.4.1 — 2026-11-09

Bug fixes:
- `to_json_schema()` emitted private inference markers (`_present`) into the
  returned document, but only stripped them from **top-level** properties.
  Any nested object or `items.properties` kept the marker, which made the
  output invalid JSON Schema and caused `tiny_validator.from_json_schema()`
  to raise `ValueError: property 'host': unsupported keywords: ['_present']`.
  The documented v0.4.0 round-trip therefore only worked for flat configs.
  Markers are now stripped recursively.
- `to_json_schema()` spelled a null-sampled field as `{"type": "null",
  "nullable": true}`. `nullable` is an OpenAPI 3 keyword, not JSON Schema
  draft 2020-12, so strict consumers rejected the schema with
  `unsupported keywords: ['nullable']`. Nullability is now expressed through
  the private not-required marker only, and the emitted document carries
  `{"type": "null"}` alone.
- Added regression tests that assert no underscore-prefixed key appears
  anywhere in a nested schema, and that a nested property's key set is
  exactly `{"type"}`. Both fail against v0.4.0.

## v0.4.0 — 2026-10-04

New features:
- `to_dict(cfg, redact=..., redact_secret_keys=True)` — JSON-safe deep copy
  with automatic secret-key masking for downstream logging or HTTP calls.
- `to_json(cfg, indent=2, redact=..., sort_keys=False)` — serialize with
  secret redaction. Safe to log without leaking API keys, tokens, or
  passwords.
- `mask_secrets(cfg, keys=..., replacement="***")` — recursive in-place
  redaction. Heuristic covers `password`, `secret`, `api_key`, `token`,
  `access_token`, `refresh_token`, `auth`, `credentials`, `private_key`,
  plus any custom keys you pass.
- `to_json_schema(cfg, required_keys=..., title=...)` — reverse of
  `validate()`. Infers a JSON Schema (draft 2020-12 subset) from a sample
  config. Round-trips with `tiny-validator.from_json_schema()`.
- `FrozenConfig(cfg)` — immutable read-only view. Exposes `.get`,
  `.get_str`, `.get_int`, `.get_bool`, `.get_float`, `.get_list`,
  `.to_dict`, `.to_json`, `.keys`. Blocks attribute writes with
  `ConfigError`. Independent of the source dict (snapshots on init).

Use case (typical):
```python
import tiny_config as tc

cfg = tc.load(file="config.yaml", env_prefix="MYAPP", defaults={...})
app_cfg = tc.FrozenConfig(cfg)
logger.info("config: %s", app_cfg.to_json(indent=2))  # secrets masked
```

Tests: 37 new tests in `test_v040_serialization.py`. Full suite 52 tests,
all passing.

## v0.3.0 — 2026-09

New features:
- Typed accessors: `get_int`, `get_str`, `get_bool`, `get_float`,
  `get_list` — coerce string/number to the expected type automatically.
- `ConfigWatcher` — background thread that polls a config file mtime and
  reloads + invokes an optional callback on change.
- `snapshot(cfg)` — deep copy for safe mutation or comparison.

## v0.2.0 — 2026-08

New features:
- Schema validation (`validate(cfg, schema)`).
- Docker secrets (`get_secret(key, path=...)`).
- Profile loading (`load_profile("prod", base="config.yaml")`).
- `${env:VAR}` and `${secret:NAME}` interpolation.

## v0.1.0 — 2026-07

Initial release. JSON / YAML (subset) / INI / .env parsing. Layered merge.
CLI flag overrides. Zero dependencies.
