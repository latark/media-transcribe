import itertools

import pytest

from media_transcribe.core.states import (
    FINAL,
    STEPS,
    TRANSITIONS,
    State,
    TransitionError,
    needed_steps,
    next_state,
    transition,
)

S = State


def _reachable(start: State) -> set[State]:
    seen = {start}
    todo = [start]
    while todo:
        for nxt in TRANSITIONS[todo.pop()]:
            if nxt not in seen:
                seen.add(nxt)
                todo.append(nxt)
    return seen


def test_all_states_reachable_from_queued() -> None:
    assert _reachable(S.QUEUED) == set(State)


def test_no_exit_from_cancelled_and_done_only_to_redo() -> None:
    """Из cancelled выхода нет; из done — только в cancelled: заново (`add` с `again`) освобождает ключ."""
    assert {S.DONE, S.CANCELLED} == FINAL
    assert TRANSITIONS[S.CANCELLED] == frozenset()
    assert TRANSITIONS[S.DONE] == frozenset({S.CANCELLED})
    assert transition(S.DONE, S.CANCELLED) is S.CANCELLED


def test_every_live_state_can_finish() -> None:
    for s in set(State) - FINAL:
        assert S.DONE in _reachable(s), s
        assert S.CANCELLED in TRANSITIONS[s], s


def test_invalid_transition_raises() -> None:
    assert transition(S.QUEUED, S.PROBING) is S.PROBING
    with pytest.raises(TransitionError):
        transition(S.DONE, S.QUEUED)
    with pytest.raises(TransitionError):
        transition(S.DONE, S.PAUSED)
    with pytest.raises(TransitionError):
        transition(S.CANCELLED, S.QUEUED)
    with pytest.raises(TransitionError):
        transition(S.QUEUED, S.DONE)
    with pytest.raises(TransitionError):
        transition(S.UPLOADING, S.VERIFYING)


def test_duplicate_pause_after_probing() -> None:
    """Похоже на расшифрованное: после сведений — пауза, по решению — следующий шаг (ADR 0008)."""
    assert transition(S.PROBING, S.PAUSED) is S.PAUSED
    for step in (S.SUBTITLES, S.FETCHING):
        assert transition(S.PAUSED, step) is step


@pytest.mark.parametrize(
    ("subs_mode", "subs_found", "frames_on"),
    list(itertools.product(["manual", "auto", "off"], [False, True], [False, True])),
)
def test_next_state_walk_is_legal(subs_mode: str, subs_found: bool, frames_on: bool) -> None:
    if subs_mode == "off" and subs_found:
        pytest.skip("без субтитров их не найти")
    s = S.QUEUED
    path = [s]
    while s is not S.DONE:
        # До шага субтитров они ещё не найдены.
        found = subs_found and STEPS.index(s) >= STEPS.index(S.SUBTITLES) if s in STEPS else False
        s = next_state(s, subs_mode=subs_mode, subs_found=found, frames_on=frames_on)
        path.append(s)
    assert path[1] is S.PROBING
    assert (S.FRAMES in path) is frames_on
    assert (S.UPLOADING in path) is (not subs_found)
    assert (S.SUBTITLES in path) is (subs_mode != "off")


def test_needed_steps_full_and_subs_only() -> None:
    full = needed_steps(subs_mode="manual", subs_found=False, frames_on=True)
    assert full == STEPS
    subs_only = needed_steps(subs_mode="manual", subs_found=True, frames_on=False)
    assert subs_only == (S.PROBING, S.SUBTITLES, S.VERIFYING, S.CLEANING)
