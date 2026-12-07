"""Unit contract of the API assembly helpers (gram_mq.api.main).

`build_default_app` is the assembly point of concrete adapters (DSN,
Postgres, uvicorn) and stays out of the unit suite; the key-state wording
of its startup line is pure and is asserted here.
"""

from __future__ import annotations

from pydantic import SecretStr

from gram_mq.api.main import _key_state


def test_key_state_is_unset_invalid_or_ok() -> None:
    good = "ab" * 32
    assert _key_state(None, None) == "unset"
    assert _key_state(SecretStr("not-hex"), None) == "invalid"
    assert _key_state(SecretStr(good), bytes.fromhex(good)) == "ok"


def test_key_state_is_a_word_never_the_value() -> None:
    # Constitution III: the startup line says whether a key parsed, never
    # what it is — for a good key and a broken one alike.
    for value in ("ab" * 32, "cd" * 16):
        state = _key_state(SecretStr(value), bytes.fromhex(value))
        assert state == "ok"
        assert value not in state
