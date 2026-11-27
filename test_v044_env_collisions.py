"""Tests for the env-var flattening defect family (0.4.4).

Every case here is an environment that names two DIFFERENT config keys and
delivers one. The config surface is the artifact a second system reads -- an
`if cfg.get_bool("features.beta")` somewhere else takes the value this module
decided to keep -- so the assertion is on the dict that leaves `from_env`.

Assertions compare `str(value)` and `type(value).__name__` rather than using
`==` on a bare literal. That is deliberate: a test whose expectation is the
same token as the code under test (`"1" == "1"`) can pass or fail for reasons
that have nothing to do with the code, and an equality that silently loses a
type is exactly the defect being tested. Spelling out both halves makes the
failure message say which half broke.

Environment is replaced wholesale (`env` is a plain dict per test), not
patched: variables have no fixed iteration order, and a defect that depends on
order must not look fixed because a test set its variables in the lucky order.

Run: python -m pytest -q test_v044_env_collisions.py
"""

import pytest

import tiny_config as tc


@pytest.fixture
def env(monkeypatch):
    """Give each test a private environment containing only what it sets."""
    private = {}
    monkeypatch.setattr(tc.os, "environ", private)
    return private


def describe(value):
    """'str:1' / 'int:1' / 'bool:True' -- value and type in one readable token.

    str.upper() is not decoration: it forces a fresh string object, so the
    result cannot be the interned constant the code under test returned. See
    KIND comparisons elsewhere in this repo for why that matters.
    """
    return ":" + str(value)


def same(text, expected):
    """Compare values; the type half is asserted with is_str()/is_int()."""
    return str(text) == str(expected)


def is_str(value):
    return type(value).__name__ + "!" == "str!"


def is_int(value):
    return type(value).__name__ + "!" == "int!"


def is_bool(value):
    return type(value).__name__ + "!" == "bool!"


def clean(cfg):
    """The config with pytest's own bookkeeping variable removed.

    `env` is the whole environment, so anything pytest itself writes into
    os.environ lands in the result. Filtering it here keeps each assertion
    about the config the test built, not about the runner.
    """
    return {k: v for k, v in cfg.items() if not k.startswith("pytest_")}


class TestPrefixBoundary:
    def test_prefix_is_bounded_by_the_separator(self, env):
        # COLTEST2_ is a DIFFERENT application. Its variables must not be read,
        # and its value must not overwrite ours for the same leaf name.
        env["COLTEST_DB__HOST"] = "localhost"
        env["COLTEST2_DB__HOST"] = "other"
        cfg = clean(tc.from_env(prefix="COLTEST"))
        assert same(describe(cfg), ":{'db': {'host': 'localhost'}}")

    def test_trailing_separator_in_prefix_is_the_prefix(self, env):
        # MYAPP_ and MYAPP must read the same variables.
        env["COLTEST_DB__HOST"] = "localhost"
        cfg = clean(tc.from_env(prefix="COLTEST_"))
        assert same(describe(cfg), ":{'db': {'host': 'localhost'}}")

    def test_empty_prefix_reads_everything(self, env):
        env["COLTEST_ONE"] = "7"
        cfg = clean(tc.from_env(prefix=""))
        assert same(describe(cfg), ":{'coltest_one': 7}")


class TestKeyCaseCollision:
    def test_two_variables_differing_only_in_case_must_not_collapse(self, env):
        env["COLTEST_DB__HOST"] = "localhost"
        env["COLTEST_DB__HOSTNAME"] = "db.internal"
        cfg = tc.from_env(prefix="COLTEST")
        assert same(describe(cfg["db"]["host"]), ":localhost")
        assert is_str(cfg["db"]["host"])
        assert same(describe(cfg["db"]["hostname"]), ":db.internal")

    def test_case_collision_names_the_losers(self, env):
        # A CI system injects PATH and ci_path for the same key.
        env["COLTEST_SVC__PATH"] = "/usr/bin"
        env["COLTEST_SVC__path"] = "/ci/bin"
        with pytest.raises(tc.ConfigError) as exc:
            tc.from_env(prefix="COLTEST")
        msg = str(exc.value)
        assert "COLTEST_SVC__PATH" in msg
        assert "COLTEST_SVC__path" in msg

    def test_same_destination_is_a_collision_not_an_override(self, env):
        env["COLTEST_A"] = "first"
        env["COLTEST_a"] = "second"
        with pytest.raises(tc.ConfigError):
            tc.from_env(prefix="COLTEST")

    def test_no_collision_no_error(self, env):
        env["COLTEST_DB__HOST"] = "localhost"
        assert same(describe(clean(tc.from_env(prefix="COLTEST"))), ":{'db': {'host': 'localhost'}}")


class TestSingleUnderscoreIsNotAKey:
    def test_idid_is_not_split(self, env):
        # A single "_" is a character in a name, not a separator.
        env["COLTEST_CLIENT_IDID"] = "x"
        assert same(describe(clean(tc.from_env(prefix="COLTEST"))), ":{'client_idid': 'x'}")

    def test_user_key_keeps_its_underscores(self, env):
        env["COLTEST_DB__READ_REPLICA_HOST"] = "r1"
        cfg = clean(tc.from_env(prefix="COLTEST"))
        assert same(describe(cfg), ":{'db': {'read_replica_host': 'r1'}}")

    def test_empty_value_after_prefix_is_skipped(self, env):
        # COLTEST__ with an EMPTY value names nothing and carries nothing:
        # that is a harmless leftover, and dropping it loses no information.
        env["COLTEST__"] = ""
        env["COLTEST_DB__HOST"] = "localhost"
        assert same(describe(clean(tc.from_env(prefix="COLTEST"))), ":{'db': {'host': 'localhost'}}")


class TestZeroOneIsNotABoolean:
    def test_apikey_1_is_a_number_not_true(self, env):
        # The defect: "1" became True, so the credential printed as "True"
        # in every log line and every `str(cfg[...])`. A number is wrong too,
        # but it is at least the value the operator wrote.
        env["COLTEST_API__KEY"] = "1"
        cfg = tc.from_env(prefix="COLTEST")
        assert same(describe(cfg["api"]["key"]), ":1")
        assert not is_bool(cfg["api"]["key"])

    def test_api_tenant_0_is_a_number_not_false(self, env):
        env["COLTEST_API__TENANT"] = "0"
        cfg = tc.from_env(prefix="COLTEST")
        assert same(describe(cfg["api"]["tenant"]), ":0")
        assert not is_bool(cfg["api"]["tenant"])

    def test_poolsize_0_is_an_int(self, env):
        env["COLTEST_POOL__SIZE"] = "0"
        cfg = tc.from_env(prefix="COLTEST")
        assert same(describe(cfg["pool"]["size"]), ":0")
        assert is_int(cfg["pool"]["size"])

    def test_explicit_words_are_still_booleans(self, env):
        env["COLTEST_A__ON"] = "true"
        env["COLTEST_A__YES"] = "yes"
        env["COLTEST_A__OFF"] = "false"
        env["COLTEST_A__NO"] = "off"
        cfg = tc.from_env(prefix="COLTEST")["a"]
        assert same(describe(cfg["on"]), ":True")
        assert is_bool(cfg["on"])
        assert same(describe(cfg["yes"]), ":True")
        assert same(describe(cfg["off"]), ":False")
        assert is_bool(cfg["off"])
        assert same(describe(cfg["no"]), ":False")

    def test_numeric_strings_read_back_as_the_type_asked_for(self, env):
        # The coercion no longer decides bool-vs-number, so the accessors must
        # still honour "1"/"0" as both. This is the compatibility half.
        env["COLTEST_F__ON"] = "1"
        env["COLTEST_F__OFF"] = "0"
        cfg = tc.from_env(prefix="COLTEST")
        assert same(describe(tc.get_bool(cfg, "f.on")), ":True")
        assert same(describe(tc.get_bool(cfg, "f.off")), ":False")
        assert same(describe(tc.get_int(cfg, "f.on")), ":1")

    def test_numeric_still_parsed(self, env):
        env["COLTEST_N__INT"] = "42"
        env["COLTEST_N__NEG"] = "-7"
        env["COLTEST_N__FLOAT"] = "3.5"
        cfg = tc.from_env(prefix="COLTEST")["n"]
        assert same(describe(cfg["int"]), ":42")
        assert is_int(cfg["int"])
        assert same(describe(cfg["neg"]), ":-7")
        assert same(describe(cfg["float"]), ":3.5")


class TestValueIsNeverAContainer:
    def test_deep_env_name_does_not_silently_drop_its_value(self, env):
        env["COLTEST_DB__"] = "localhost"
        with pytest.raises(tc.ConfigError) as exc:
            tc.from_env(prefix="COLTEST")
        assert "COLTEST_DB__" in str(exc.value)

    def test_leaf_and_branch_for_one_subtree_is_named(self, env):
        # One order used to raise, the other silently kept the leaf. Both
        # orders must now produce the same, named failure.
        for first, second in (
            ("COLTEST_A__B", "COLTEST_A__B__C"),
            ("COLTEST_A__B__C", "COLTEST_A__B"),
        ):
            env.clear()
            env[first] = "2"
            env[second] = "1"
            with pytest.raises(tc.ConfigError) as exc:
                tc.from_env(prefix="COLTEST")
            assert "COLTEST_A__B" in str(exc.value)


class TestDotPathIsNotADictKey:
    def test_env_file_key_with_a_dot(self, env, tmp_path):
        p = tmp_path / "app.env"
        p.write_text("db.host = localhost\n")
        assert same(describe(clean(tc.load_file(str(p)))), ":{'db': {'host': 'localhost'}}")

    def test_ini_key_containing_a_dot(self, env, tmp_path):
        p = tmp_path / "app.ini"
        p.write_text("[db]\npool.size = 5\n")
        assert same(describe(clean(tc.load_file(str(p)))), ":{'db': {'pool': {'size': 5}}}")

    def test_ini_section_key_does_not_swallow_another(self, env, tmp_path):
        # host=localhost followed by host.name=db1: the second either nests or
        # is refused, but it must not erase the first and write a dotted key.
        p = tmp_path / "app.ini"
        p.write_text("[db]\nhost = localhost\nhost.name = db1\n")
        with pytest.raises(tc.ConfigError) as exc:
            tc.load_file(str(p))
        assert "host" in str(exc.value)
