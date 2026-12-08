"""Тестовая встреча ежедневной пробы Krisp: `media-transcribe krisp probe --create` (docs/architecture.md, «Krisp»).

Проба (`KrispOps.probe`) читает `krisp.tree` одной встречи; встреча нужна своя и синтетическая — личные встречи
владельца служба не трогает. Порядок:

1. Проба текущей встречи (операция службы `krisp_probe`). Задана и проходит — отказ `DUPLICATE`: вторая не нужна.
   Задана, но проба упала не потому, что встречи нет (`UNAVAILABLE`/`NOT_FOUND`), — отказ с кодом пробы: жива
   ли встреча, отсюда не узнать, а лишняя загрузка ничего не починит.
2. Прошлая встреча с тем же именем в журнале загрузок: жива — берётся она (`--set` на неё); пропала — отметка
   `abandoned`, иначе журнал вернул бы её id вместо новой загрузки.
3. Речь — `say -v Milena` (~25 с синтетического текста ниже), затем ffmpeg → mp3 (моно, 64 кбит/с).
4. Загрузка тем же путём, что кусок задания (`KrispTranscriber.upload`: журнал `intent → import → ready`), имя
   `NAME`, язык `ru`; ожидание текста (`KrispTranscriber.wait`). В корзину встреча не уходит.
5. Отметка `probe` в журнале (`KrispCleaner` такую встречу не убирает), затем `krisp_probe` с этим id — служба
   запоминает встречу и сразу проводит пробу.

Всё, кроме шагов службы, идёт в процессе CLI: ключ Krisp — из Связки, как у службы. Внешние программы и операции
подставляются в тестах (`tests/test_krisp_probe.py`): настоящий Krisp и `say` тесты не зовут.
"""

import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any, Final, Protocol, cast

from ..app.ports import JSON, StepContext
from ..core import errors as E
from ..core.errors import MTError
from . import ffmpeg
from .errors import translated
from .krisp_steps import ImportJournal

NAME: Final = "mt: probe (не удалять)"
LANGUAGE: Final = "ru"
VOICE: Final = "Milena"
MIN_SECONDS: Final = 10.0  # короче — проба «слова есть» слишком хрупкая
GONE: Final = frozenset({E.UNAVAILABLE, E.NOT_FOUND})  # встречи нет: удалена или в корзине
TEXT: Final = (
    "Это тестовая запись службы расшифровки. Её произносит синтезатор речи, чтобы раз в сутки проверять, "
    "что расшифровка работает и время каждого слова читается. Запись не удалять. "
    "Дальше простые фразы для проверки. Считаем от одного до десяти: один, два, три, четыре, пять, шесть, семь, "
    "восемь, девять, десять. Погода спокойная, ветер слабый, на небе лёгкие облака. "
    "Проверка окончена, спасибо."
)

type Run = Callable[[list[str]], subprocess.CompletedProcess[str]]
type Check = Callable[[Path], dict[str, Any]]
type ProbeOp = Callable[[str | None], JSON]  # операция службы `krisp_probe`: None — текущая встреча, id — задать


class Uploader(Protocol):
    """Часть `KrispTranscriber`, нужная здесь."""

    def upload(self, audio: Path, name: str, language: str, ctx: StepContext) -> str: ...

    def wait(self, meeting_id: str, ctx: StepContext) -> None: ...


def _run_default(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=300)


def synthesize(dest_dir: Path, run: Run = _run_default, check: Check = ffmpeg.probe) -> Path:
    """Синтетическая речь `TEXT` голосом `VOICE` → `probe.mp3` в `dest_dir`. Сбой — `MTError` с выводом программы."""
    aiff, mp3 = dest_dir / "probe.aiff", dest_dir / "probe.mp3"
    steps = [
        ["say", "-v", VOICE, "-o", str(aiff), TEXT],
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(aiff), "-ac", "1", "-b:a", "64k", str(mp3)],
    ]
    for cmd in steps:
        try:
            done = run(cmd)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise MTError(E.INTERNAL, f"{cmd[0]}: не запустился ({exc})") from None
        if done.returncode != 0:
            tail = (done.stderr or done.stdout).strip()[-300:]
            raise MTError(E.INTERNAL, f"{cmd[0]} (код {done.returncode}): {tail or 'без вывода'}")
    with translated():
        seconds = float(check(mp3).get("duration") or 0.0)
    if seconds < MIN_SECONDS:
        raise MTError(E.INTERNAL, f"синтезированная речь {seconds:.1f} с — короче {MIN_SECONDS:g} с (голос {VOICE}?)")
    return mp3


def _error(state: JSON) -> tuple[str, str]:
    raw = state.get("error")
    err = cast(JSON, raw) if isinstance(raw, dict) else {}
    return str(err.get("code") or E.INTERNAL), str(err.get("message") or "")


def _passed(state: JSON) -> bool:
    return bool(state.get("ok")) and bool(state.get("last_probe"))


def create(  # noqa: PLR0913 — зависимости шага, все именованные после *
    uploader: Uploader,
    journal: ImportJournal,
    workdir: Path,
    probe: ProbeOp,
    ctx: StepContext,
    *,
    run: Run | None = None,
    check: Check | None = None,
) -> JSON:
    """Шаги 1–5 шапки. Ответ — `queue.krisp` после пробы новой (или найденной своей) встречи."""
    state = probe(None)
    current = state.get("meeting")
    if isinstance(current, str) and current:
        if _passed(state):
            raise MTError(
                E.DUPLICATE,
                f"тестовая встреча уже задана и проба проходит: {current}. Новая не нужна; заменить — сначала "
                "media-transcribe krisp probe --set ''",
            )
        code, message = _error(state)
        if code not in GONE:
            raise MTError(
                code,
                f"проба тестовой встречи {current} не прошла ({message}) — жива ли встреча, не проверить. "
                "Сначала причина; заменить встречу — media-transcribe krisp probe --set '' и снова --create",
            )
    st = journal.state(NAME)
    if st.phase == "ready" and st.meeting_id:
        if st.meeting_id != current:
            ctx.progress(None, f"Проверяю прошлую тестовую встречу {st.meeting_id}")
            again = probe(st.meeting_id)
            if _passed(again):
                return again
            code, message = _error(again)
            if code not in GONE:
                raise MTError(code, f"прошлая тестовая встреча {st.meeting_id}: проба не прошла ({message})")
        journal.append({"event": "abandoned", "name": NAME, "meeting_id": st.meeting_id,
                        "reason": "тестовой встречи нет в Krisp"})  # fmt: skip
    ctx.progress(None, f"Синтезирую речь (say -v {VOICE})")
    audio = synthesize(workdir, run or _run_default, check or ffmpeg.probe)
    meeting = uploader.upload(audio, NAME, LANGUAGE, ctx)
    ctx.progress(None, f"Krisp расшифровывает встречу {meeting}")
    uploader.wait(meeting, ctx)
    journal.append({"event": "probe", "name": NAME, "meeting_id": meeting})
    ctx.progress(None, "Задаю тестовую встречу и провожу пробу")
    return probe(meeting)


__all__ = ["NAME", "create", "synthesize"]
