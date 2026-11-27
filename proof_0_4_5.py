"""Proof harness for tiny-config 0.4.5's env-flattening fix.

Run directly:  python3 proof_0_4_5.py [--against BASE_REV]

`--against` exports the given git revision of tiny_config.py to a temp dir and
runs the same scenarios through it, so every defect below is demonstrated
RED on the old code and GREEN on the new one. That is the only claim worth
making: a test that passes on both trees tests nothing.
"""

import importlib.util
import os
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))

SCENARIOS = [
    (
        "sibling-prefix",
        {"COLTEST_DB__HOST": "localhost", "COLTEST2_DB__HOST": "other"},
        "COLTEST",
    ),
    (
        "apikey-is-a-credential",
        {"COLTEST_API__KEY": "1"},
        "COLTEST",
    ),
    (
        "case-collision",
        {"COLTEST_SVC__PATH": "/usr/bin", "COLTEST_SVC__path": "/ci/bin"},
        "COLTEST",
    ),
    (
        "value-vs-table",
        {"COLTEST_A__B": "2", "COLTEST_A__B__C": "1"},
        "COLTEST",
    ),
    (
        "orphaned-separator",
        {"COLTEST_DB__": "localhost"},
        "COLTEST",
    ),
]


def load_module(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def run_case(mod, environ, prefix):
    """Run one scenario with a replaced environment; return a short verdict."""
    saved = dict(os.environ)
    os.environ.clear()
    os.environ.update(environ)
    try:
        cfg = mod.from_env(prefix=prefix)
        return "OK " + repr(cfg)
    except Exception as exc:  # noqa: BLE001 - report the type, do not crash
        return "RAISED " + type(exc).__name__ + ": " + str(exc)[:90]
    finally:
        os.environ.clear()
        os.environ.update(saved)


def main():
    target = os.path.join(HERE, "tiny_config.py")
    label = "working tree"
    if "--against" in sys.argv:
        rev = sys.argv[sys.argv.index("--against") + 1]
        tmp = tempfile.mkdtemp()
        target = os.path.join(tmp, "tiny_config_old.py")
        blob = subprocess.run(
            ["git", "show", rev + ":tiny_config.py"],
            cwd=HERE,
            capture_output=True,
            check=True,
        ).stdout
        with open(target, "wb") as fh:
            fh.write(blob)
        label = rev

    mod = load_module(target, "tiny_config_probe_" + str(abs(hash(label)) % 10**6))
    print("#", label, "-", target)
    for name, environ, prefix in SCENARIOS:
        print("-", name, "->", run_case(mod, environ, prefix))


if __name__ == "__main__":
    main()
