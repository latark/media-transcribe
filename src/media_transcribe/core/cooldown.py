"""Перерыв в обращениях к YouTube после отказа «слишком много запросов» (HTTP 429).

YouTube ограничивает частоту запросов с одного IP. Повторять сразу — продлевать ограничение, а подставлять cookies
аккаунта на такой отказ — рисковать аккаунтом. Поэтому служба на время перестаёт ходить к YouTube:

- `SUBS` — отказали только в субтитрах: субтитры YouTube не просим, задания идут дальше на звук и Krisp;
- `ALL` — отказали в сведениях о записи или в скачивании: все шаги заданий YouTube, которые ходят к площадке, ждут.

Перерыв — `BASE · 2^(серия − 1)`, не больше `CAP`; серия — отказы подряд, удачный заход к площадке её сбрасывает.
Состояние — словарь `{scope: {"until": unix-время, "streak": n}}`, служба хранит его в `queue_state`.
"""

from typing import Final, cast

SUBS: Final = "youtube_subs"
ALL: Final = "youtube"
SCOPES: Final = (SUBS, ALL)
BASE_SECONDS: Final = 30 * 60.0
CAP_SECONDS: Final = 4 * 60 * 60.0

type State = dict[str, dict[str, float]]


def parse(raw: object) -> State:
    """Состояние из базы; всё непонятное — пустое (нет перерыва)."""
    out: State = {}
    if not isinstance(raw, dict):
        return out
    for scope in SCOPES:
        v = cast(dict[str, object], raw).get(scope)
        if not isinstance(v, dict):
            continue
        item = cast(dict[str, object], v)
        end, streak = item.get("until"), item.get("streak")
        if isinstance(end, int | float) and isinstance(streak, int | float):
            out[scope] = {"until": float(end), "streak": float(streak)}
    return out


def until(state: State, scope: str, now: float) -> float | None:
    """Когда кончится перерыв; None — перерыва нет. `ALL` покрывает и субтитры."""
    ends = [v["until"] for s, v in state.items() if s in (scope, ALL) and v["until"] > now]
    return max(ends) if ends else None


def hit(state: State, scope: str, now: float, *, base: float = BASE_SECONDS, cap: float = CAP_SECONDS) -> State:
    """Новый отказ: перерыв от `now`, серия +1. Отказ внутри идущего перерыва (шаг начался до него) серию не растит."""
    cur = state.get(scope, {"until": 0.0, "streak": 0.0})
    if cur["until"] > now:
        return state
    streak = cur["streak"] + 1
    pause = min(cap, base * 2.0 ** min(streak - 1, 32))
    return {**state, scope: {"until": now + pause, "streak": streak}}


def clear(state: State, scope: str) -> State:
    """Удачный заход: серия этого вида сброшена (субтитры получены — `SUBS`, сведения или файл — `ALL`)."""
    return {s: v for s, v in state.items() if s != scope}


def soonest(state: State, now: float) -> float | None:
    """Ближайший конец перерыва (чтобы служба проснулась к нему)."""
    ends = [v["until"] for v in state.values() if v["until"] > now]
    return min(ends) if ends else None
