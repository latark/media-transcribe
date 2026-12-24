import itertools

import pytest

from media_transcribe.core.states import (
    ALONGSIDE,
    FINAL,
    FRAMES_JOIN,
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
    # Кадры — шаг основной линии только без Krisp; с Krisp они идут фоновой частью рядом с его шагами.
    assert (S.FRAMES in path) is (frames_on and subs_found)
    assert (S.UPLOADING in path) is (not subs_found)
    assert (S.SUBTITLES in path) is (subs_mode != "off")


def test_needed_steps_full_and_subs_only() -> None:
    full = needed_steps(subs_mode="manual", subs_found=False, frames_on=True)
    # кадры — фоновой частью (ALONGSIDE); расшифровки на Mac у задания с Krisp нет
    assert full == tuple(s for s in STEPS if s not in (S.FRAMES, S.TRANSCRIBING_LOCAL))
    assert needed_steps(subs_mode="manual", subs_found=True, frames_on=True) == (
        S.PROBING, S.SUBTITLES, S.FETCHING, S.FRAMES, S.VERIFYING, S.CLEANING,
    )  # fmt: skip
    subs_only = needed_steps(subs_mode="manual", subs_found=True, frames_on=False)
    assert subs_only == (S.PROBING, S.SUBTITLES, S.VERIFYING, S.CLEANING)


def test_frames_alongside_krisp_and_join() -> None:
    """Кадры рядом с Krisp: после звука — сразу загрузка; задание, стоящее в `frames` (старая база, повтор упавших
    кадров), идёт дальше в загрузку; ждёт кадров проверка качества — последний шаг из `ALONGSIDE`."""
    for step in (S.AUDIO, S.FRAMES):
        assert next_state(step, subs_mode="manual", subs_found=False, frames_on=True) is S.UPLOADING
    assert frozenset({S.UPLOADING, S.TRANSCRIBING, S.WORDS, S.TRANSCRIBING_LOCAL, S.VERIFYING}) == ALONGSIDE
    assert FRAMES_JOIN is S.VERIFYING and FRAMES_JOIN in ALONGSIDE
    assert S.CLEANING not in ALONGSIDE  # уборка удаляет запись: кадры к ней уже готовы


@pytest.mark.parametrize("frames_on", [False, True])
def test_local_engine_walk(frames_on: bool) -> None:
    """Движок `local`: после звука — расшифровка на Mac, шагов Krisp нет; субтитры нашлись — её тоже нет."""
    steps = needed_steps(subs_mode="manual", subs_found=False, frames_on=frames_on, engine="local")
    assert steps == (S.PROBING, S.SUBTITLES, S.FETCHING, S.AUDIO, S.TRANSCRIBING_LOCAL, S.VERIFYING, S.CLEANING)
    s = S.QUEUED
    path: list[State] = []
    while s is not S.DONE:
        s = next_state(s, subs_mode="manual", subs_found=False, frames_on=frames_on, engine="local")
        path.append(s)
    assert path[:-1] == list(steps)
    subs = needed_steps(subs_mode="manual", subs_found=True, frames_on=False, engine="local")
    assert S.TRANSCRIBING_LOCAL not in subs


def test_krisp_steps_can_hand_over_to_local() -> None:
    """Отказ Krisp на любом его шаге уводит задание в расшифровку на Mac (служба, `_fall_back`)."""
    for step in (S.UPLOADING, S.TRANSCRIBING, S.WORDS):
        assert transition(step, S.TRANSCRIBING_LOCAL) is S.TRANSCRIBING_LOCAL
    assert next_state(S.TRANSCRIBING_LOCAL, subs_mode="manual", subs_found=False, frames_on=True,
                      engine="local") is S.VERIFYING  # fmt: skip
