"""Кадры: режимы, фильтр ffmpeg, перцептивный хеш и имена (docs/architecture.md, «Кадры»).

Чистые функции. Пиксели и список кадров даёт адаптер (ffmpeg и Pillow), здесь только правила.

- `plan` — режим → `Plan` (порог сцены, не реже кадра в N с, шаг по времени, нужен ли OCR);
- `video_filter` — `Plan` → цепочка фильтров ffmpeg;
- `dhash`, `hamming`, `is_duplicate`, `distinct` — отбор дублей (расстояние ≤ 6 — дубль);
- `frame_name` — `slide_<ЧЧММСС>.jpg`.
"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Final

from .errors import BAD_REQUEST, MTError

FRAME_MODES: Final = frozenset({"slides", "screen", "interval", "describe", "none"})
DEFAULT_EVERY: Final = 10  # секунд между кадрами режима interval
SLIDES_SCENE: Final = 0.3
SCREEN_SCENE: Final = 0.1
SCREEN_MAX_GAP: Final = 30  # запись экрана: не реже кадра в 30 с
SCREEN_FPS: Final = 2  # запись экрана: сцену ищем на 2 кадрах в секунду, а не на всех
DUPLICATE_DISTANCE: Final = 6  # dHash: расстояние Хэмминга не больше — кадры считаются одним слайдом
HASH_WIDTH: Final = 9  # dHash сравнивает соседние пиксели строки: 9 × 8 пикселей → 64 бита
HASH_HEIGHT: Final = 8


@dataclass(frozen=True, slots=True)
class Plan:
    """Как резать кадры. Ровно одно из `scene` и `every` задано (режим `none` — оба None)."""

    scene: float | None = None  # порог смены сцены ffmpeg, 0..1
    max_gap: int | None = None  # кадр не реже чем раз в столько секунд (только вместе со `scene`)
    every: int | None = None  # кадр каждые N секунд
    keyframes_only: bool = False  # `-skip_frame nokey`: быстро, сцену ищем только на ключевых кадрах
    dedupe: bool = False  # отбрасывать дубли по dHash
    ocr: bool = False  # текст с кадров в `_ocr.txt`


def plan(mode: str, every: int | None = None) -> Plan | None:
    """Правила режима. `none` — None (кадров нет); неизвестный режим или `every <= 0` — BAD_REQUEST."""
    if mode not in FRAME_MODES:
        raise MTError(BAD_REQUEST, f"режим кадров {mode!r}: ждали одно из {sorted(FRAME_MODES)}")
    if mode == "none":
        return None
    if mode == "interval":
        step = DEFAULT_EVERY if every is None else every
        if step <= 0:
            raise MTError(BAD_REQUEST, "every — целое число секунд больше нуля")
        return Plan(every=step)
    if mode == "screen":
        return Plan(scene=SCREEN_SCENE, max_gap=SCREEN_MAX_GAP, dedupe=True)
    return Plan(scene=SLIDES_SCENE, keyframes_only=True, dedupe=True, ocr=mode == "describe")


def video_filter(p: Plan, width: int = 1280) -> str:
    """Цепочка `-vf`: выбор кадров, масштаб под OCR и `showinfo` (время кадра берём из его строк).

    Первый кадр выбирается всегда: у него нет предыдущего, оценка сцены нулевая.
    """
    if p.every is not None:
        pick = f"fps=1/{p.every}"
    else:
        if p.scene is None:
            raise ValueError("в Plan нет ни scene, ни every")
        cond = f"isnan(prev_selected_t)+gt(scene,{p.scene})"
        if p.max_gap is not None:
            cond += f"+gte(t-prev_selected_t,{p.max_gap})"
            pick = f"fps={SCREEN_FPS},select='{cond}'"
        else:
            pick = f"select='{cond}'"
    return f"{pick},scale={width}:-2,showinfo"


def dhash(pixels: Sequence[int]) -> int:
    """Разностный хеш: `pixels` — яркость 9 × 8 пикселей по строкам (72 числа), бит = «левый ярче правого»."""
    if len(pixels) != HASH_WIDTH * HASH_HEIGHT:
        raise ValueError(f"нужно {HASH_WIDTH * HASH_HEIGHT} пикселей, получено {len(pixels)}")
    bits = 0
    for row in range(HASH_HEIGHT):
        base = row * HASH_WIDTH
        for col in range(HASH_WIDTH - 1):
            bits = (bits << 1) | int(pixels[base + col] > pixels[base + col + 1])
    return bits


def hamming(a: int, b: int) -> int:
    return (a ^ b).bit_count()


def is_duplicate(a: int, b: int) -> bool:
    return hamming(a, b) <= DUPLICATE_DISTANCE


def distinct[T](items: Sequence[T], key: Callable[[T], int]) -> list[T]:
    """Оставляет кадры, не похожие на предыдущий оставленный: слайд, который идёт 5 минут, — один кадр."""
    kept: list[T] = []
    last: int | None = None
    for item in items:
        h = key(item)
        if last is not None and is_duplicate(h, last):
            continue
        kept.append(item)
        last = h
    return kept


def clock(seconds: float) -> str:
    """`ЧЧММСС` (часы не обрезаются: запись длиннее 99 ч в лимит MAX_SECONDS не влезает)."""
    s = int(seconds)
    return f"{s // 3600:02d}{s % 3600 // 60:02d}{s % 60:02d}"


def frame_name(seconds: float) -> str:
    return f"slide_{clock(seconds)}.jpg"


def unique_name(seconds: float, taken: set[str]) -> str:
    """Имя кадра по секунде; занято (два кадра в одну секунду) — следующая свободная секунда."""
    s = int(seconds)
    while (name := frame_name(s)) in taken:
        s += 1
    return name
