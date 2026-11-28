"""Prove the 0.4.4 boundary fixes against any git revision, in one command.

    python3 proof_boundary.py                     # old = 16cebb7 (0.4.3)
    python3 proof_boundary.py --against origin/main

Why this file exists
--------------------
0.4.4's CHANGELOG claimed that `str.startswith` returned `False` for
`"COLTEST_DB__HOST".startswith("COLTEST__")` "for a string it plainly begins
with". That is false: the ninth character is `D`, so `False` is correct and the
slice agrees with it. The real defect was different and simpler -- the old code
asked `key.startswith(prefix)` and never examined the character after the
prefix, so `COLTEST2_DB__HOST` walked in as the key `2_db`.

A claim about *why* code was wrong needs a probe that can disagree. Every case
below prints the old tree's answer and the new tree's answer side by side and
marks the ones where they are identical, because a case that passes on both
trees proves nothing about the fix. Two cases are expected to print SAME, and they are the guard rails, not the
proof:

  * `trailing-sep prefix` -- `MYAPP_` and `MYAPP` read the same variables both
    before and after. If this one starts differing, the fix changed which
    variables a documented prefix reads.
  * `word stays a bool` -- `false` was a bool before and after. If the
    `"1"`/`"0"` fix had eaten the words, this is the case that would say so.

The other eight must differ. `--expect` defaults to 8 for that reason.

Masking is applied only where a caller asks for it: `from_env` returns the raw
value, so `repr()` shows `1` and `True` as different things. An earlier draft of
this probe called `from_env(mask_secrets=False)` and every case came back
`TypeError: from_env() got an unexpected keyword argument`. Ten cases "agreeing"
on the same traceback is the exact failure this file is about -- which is why
the run asserts a required number of differences instead of just printing.
"""

from __future__ import annotations

import argparse
import importlib.util
import os
import subprocess
import sys
import tempfile

OLD_REV = "16cebb7"  # 0.4.3, the last revision before the boundary fix
NEW_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tiny_config.py")

CASES = [
    # (label, env, from_env kwargs)
    ("digit sibling absorbed", {"COLTEST_DB__HOST": "ours", "COLTEST2_DB__HOST": "other"},
     {"prefix": "COLTEST"}),
    ("case-only collision", {"SVC__PATH": "a", "SVC__path": "b"}, {"prefix": "SVC"}),
    ("trailing-sep prefix", {"MYAPP_DB__HOST": "h"}, {"prefix": "MYAPP_"}),
    ("orphaned trailing sep", {"MYAPP_DB__": "x"}, {"prefix": "MYAPP"}),
    ("prefix only, non-empty", {"MYAPP__": "x"}, {"prefix": "MYAPP"}),
    ("leaf vs branch", {"MYAPP_DB": "leaf", "MYAPP_DB__HOST": "host"}, {"prefix": "MYAPP"}),
    ("single _ inside key", {"MYAPP_A_B": "1"}, {"prefix": "MYAPP"}),
    ("API_KEY=1 is not a bool", {"API_KEY": "1"}, {"prefix": ""}),
    ("API_KEY=0 is not a bool", {"API_KEY": "0"}, {"prefix": ""}),
    ("word stays a bool", {"FEATURE": "false"}, {"prefix": ""}),
]


def load(path: str, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def call(module, env: dict, kwargs: dict) -> str:
    """Run one case in a cleared environment; return a stable one-line answer."""
    saved = dict(os.environ)
    os.environ.clear()
    os.environ.update({k: str(v) for k, v in env.items()})
    try:
        cfg = module.from_env(**kwargs)
        return "OK " + repr(sorted(cfg.items(), key=lambda kv: kv[0]))
    except Exception as exc:  # noqa: BLE001 -- the answer is the exception type
        return f"{type(exc).__name__}: {exc}"
    finally:
        os.environ.clear()
        os.environ.update(saved)


def export_rev(rev: str) -> str:
    """Write `tiny_config.py` at `rev` to a temp dir and return its path."""
    try:
        blob = subprocess.run(
            ["git", "show", f"{rev}:tiny_config.py"],
            capture_output=True, check=True, cwd=os.path.dirname(NEW_PATH),
        ).stdout
    except subprocess.CalledProcessError:
        sys.exit(f"cannot read tiny_config.py at revision {rev!r}")
    path = os.path.join(tempfile.mkdtemp(prefix="tc-proof-"), "tiny_config.py")
    with open(path, "wb") as handle:
        handle.write(blob)
    return path


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--against", default=OLD_REV,
                        help=f"git revision to compare against (default {OLD_REV})")
    parser.add_argument("--expect", type=int, default=len(CASES) - 2,
                        help="required number of differing cases; -1 accepts any")
    args = parser.parse_args()

    old = load(export_rev(args.against), "tiny_config_proof_old")
    new = load(NEW_PATH, "tiny_config_proof_new")

    print(f"old = {args.against}   new = working tree\n")
    width = max(len(label) for label, _, _ in CASES)
    differ = 0
    for label, env, kwargs in CASES:
        before, after = call(old, env, kwargs), call(new, env, kwargs)
        same = before == after
        differ += not same
        print(f"{label:<{width}}  old: {before}")
        print(f"{'':<{width}}  new: {after}")
        print(f"{'':<{width}}  {'SAME -- this case proves nothing' if same else 'differs'}\n")

    print(f"{differ}/{len(CASES)} cases differ between the two trees")
    if args.expect >= 0 and differ != args.expect:
        print(f"FAIL: expected {args.expect} differing cases")
        return 1
    print(f"PASS: exactly {args.expect} cases differ, {len(CASES) - differ} agree by design")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
