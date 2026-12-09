import pytest

from media_transcribe.core import errors as E
from media_transcribe.core import retry


def test_delay_grows_then_caps() -> None:
    top = [retry.delay(n, lambda: 0.999999, base=10, cap=100) for n in range(1, 8)]
    assert top == pytest.approx([10, 20, 40, 80, 100, 100, 100], abs=1e-3)


def test_delay_jitter_bounds() -> None:
    assert retry.delay(3, lambda: 0.0, base=10, cap=100) == 20  # половина от 40
    assert retry.delay(3, lambda: 0.5, base=10, cap=100) == 30
    # rand вне [0, 1) не выводит за границы
    assert retry.delay(3, lambda: 7.0, base=10, cap=100) == 40
    assert retry.delay(1000, lambda: 1.0, base=10, cap=100) == 100


def test_ceiling() -> None:
    assert retry.MAX_ATTEMPTS == 5
    assert not retry.exhausted(4)
    assert retry.exhausted(5)


@pytest.mark.parametrize(
    "code",
    [E.SHAPE, E.NOT_LOGGED_IN, E.KRISP_NO_SPACE, E.DISK_FULL, E.NO_BRIDGE, *retry.BRIDGE_PROFILE_CODES],
)
def test_system(code: str) -> None:
    assert retry.classify(code) is retry.Kind.SYSTEM


@pytest.mark.parametrize("code", [E.NETWORK, E.INTERNAL, "SOMETHING_NEW"])
def test_transient(code: str) -> None:
    assert retry.classify(code) is retry.Kind.TRANSIENT


@pytest.mark.parametrize("code", [E.UNAVAILABLE, E.QUALITY, E.BAD_REQUEST, E.NOT_ALLOWED])
def test_permanent(code: str) -> None:
    assert retry.classify(code) is retry.Kind.PERMANENT


@pytest.mark.parametrize("code", ["AMBIGUOUS_PROFILE", "PROFILE_NOT_RUNNING", "WRONG_PROFILE"])
def test_bridge_profile_codes_are_system_not_internal(code: str) -> None:
    assert retry.bridge_code(code) == code != E.INTERNAL
    assert retry.classify(retry.bridge_code(code)) is retry.Kind.SYSTEM
