"""Кадры: режимы, фильтры ffmpeg, смена слайда, перцептивный хеш и имена (docs/architecture.md, «Кадры»).

Чистые функции. Пиксели и список кадров даёт адаптер (ffmpeg и Pillow), здесь только правила.

- `plan` — режим → `Plan` (смена слайда по клеткам, порог сцены, не реже кадра в N с, шаг по времени, OCR);
- `video_filter` — `Plan` → цепочка фильтров ffmpeg (interval, план со `scene`); `detect_filter` — две ветки для
  slides и screen;
- `SlideDetector` — смена слайда по клеткам 16 × 9 уменьшенного ч/б кадра без «живых» клеток и колонки чата
  (slides, screen, describe);
- `same_text` — текст двух кадров почти один (describe: дубль по OCR);
- `dhash`, `hamming`, `is_duplicate`, `distinct` — отбор дублей по хешу (расстояние ≤ 6 — дубль), для плана с `dedupe`;
- `frame_name` — `slide_<ЧЧММСС>.jpg`.
"""

from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Final

import numpy as np
from numpy.typing import NDArray

from .errors import BAD_REQUEST, MTError

FRAME_MODES: Final = frozenset({"slides", "screen", "interval", "describe", "none"})
DEFAULT_EVERY: Final = 10  # секунд между кадрами режима interval
SCENE_FPS: Final = 2  # план со `scene` и `max_gap`: сцену ищем на 2 кадрах в секунду, а не на всех
DUPLICATE_DISTANCE: Final = 6  # dHash: расстояние Хэмминга не больше — кадры считаются одним слайдом
HASH_WIDTH: Final = 9  # dHash сравнивает соседние пиксели строки: 9 × 8 пикселей → 64 бита
HASH_HEIGHT: Final = 8

# Смена слайда (slides, screen, describe). Калибровка 08.12.2026 — docs/architecture.md, «Кадры».
PROBE_FPS: Final = 1  # проба: кадр в секунду, со всех кадров видео, а не только с ключевых
PROBE_WIDTH: Final = 320  # проба — ч/б 320 × 180: клетка 20 × 20 пикселей
PROBE_HEIGHT: Final = 180
GRID_X: Final = 16
GRID_Y: Final = 9
CELL_CHANGED: Final = 16.0  # средняя разница яркости клетки (0..255) больше — клетка сменилась
CELLS_FOR_SLIDE: Final = 6  # столько сменившихся клеток вне «живых» — новый слайд (строка текста 60 px — 8–11)
LIVE_CHANGE: Final = 8.0  # для «живых» клеток: смена между соседними пробами
LIVE_WINDOW: Final = 30  # «живая» клетка: окно ±30 проб …
LIVE_SHARE: Final = 0.2  # … и менялась в ≥ 20 % из 60 пар окна (говорящая голова, видео в углу)
NOISE_WINDOW: Final = 300  # колонка чата: окно — 300 пар соседних проб назад и LIVE_WINDOW вперёд …
NOISE_PART: Final = 36  # … в паре сменилось меньше четверти кадра (36 клеток) вне «живых» — остальной кадр стоит …
NOISE_STEPS: Final = 2  # … и клетку не меньше 2 раз объяснил сдвиг вверх (шаг ленты), а не смена на месте
SCROLL_MAX: Final = 24  # прокрутка чата: сдвиг содержимого вверх до 24 пикселей пробы (96 px кадра 720p) — не смена
SAME_TEXT: Final = 0.95  # describe: тексты кадров похожи не меньше — кадр дубль
SAME_TEXT_MIN: Final = 20  # … если в обоих текстах есть хотя бы 20 знаков

_CHANGED, _STEP = 0, 1  # маски пары проб в `SlideDetector`: смена клеток и шаги ленты чата

type Gray = NDArray[np.uint8]
type Cells = NDArray[np.float32]


@dataclass(frozen=True, slots=True)
class Plan:
    """Как резать кадры: `detect` (смена слайда), `scene` или `every` (режим `none` — плана нет)."""

    detect: bool = False  # смена слайда по клеткам (`SlideDetector`)
    scene: float | None = None  # порог смены сцены ffmpeg, 0..1
    max_gap: int | None = None  # кадр не реже чем раз в столько секунд (только вместе со `scene`)
    every: int | None = None  # кадр каждые N секунд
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
    # screen = slides: текст на одном фоне даёт оценку сцены 0,006–0,008 и dHash-расстояние 0–1 (замеры 10.12), их
    # отбор экран не видит; смену слайда по клеткам (`SlideDetector`) — видит.
    return Plan(detect=True, ocr=mode == "describe")


def video_filter(p: Plan, width: int = 1280) -> str:
    """Цепочка `-vf` режима interval и плана со `scene`: выбор кадров, масштаб под OCR и `showinfo` (время кадра).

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
            pick = f"fps={SCENE_FPS},select='{cond}'"
        else:
            pick = f"select='{cond}'"
    return f"{pick},scale={width}:-2,showinfo"


def detect_filter(width: int = 1280) -> str:
    """`-filter_complex` режимов slides и describe: кадр в секунду → `[probe]` (ч/б проба) и `[jpg]` (кадр).

    Обе ветки получают одни и те же кадры по порядку: n-я проба — n-й файл, время — из `showinfo`.
    """
    return (
        f"[0:v]fps={PROBE_FPS},showinfo,split=2[a][b];"
        f"[a]scale={PROBE_WIDTH}:{PROBE_HEIGHT}:flags=area,format=gray[probe];"
        f"[b]scale={width}:-2[jpg]"
    )


def cell_diff(a: Gray, b: Gray, scroll: int = 0) -> Cells:
    """Средняя разница яркости по клеткам `GRID_Y × GRID_X`.

    `scroll` > 0 — у каждой клетки берётся меньшая разница из сдвигов: `b` — это `a`, уехавший вверх на
    0…scroll пикселей. Прокрученный чат или страница дают почти ноль, новый текст на месте старого — нет.
    Только вверх: так движутся чат и прокрутка вниз; в обе стороны — вдвое дороже, а на записях вебинара
    08.12 сдвиг вниз ловил и смены слайдов с похожими строками.
    """
    fa, fb = a.astype(np.float32), b.astype(np.float32)
    h, w = fa.shape
    per_shift: list[Cells] = []
    for dy in range(scroll + 1):
        d = np.full_like(fa, 255.0)  # строки, которым нет пары после сдвига, — «сменились»
        d[: h - dy] = np.abs(fa[dy:] - fb[: h - dy])
        per_shift.append(d.reshape(GRID_Y, h // GRID_Y, GRID_X, w // GRID_X).mean(axis=(1, 3)))
    return np.min(np.stack(per_shift), axis=0)


def _grow(mask: NDArray[np.bool_]) -> NDArray[np.bool_]:
    """Маска плюс соседи по 8 направлениям: край головы меняется реже середины, но тоже «живой»."""
    p = np.pad(mask, 1)
    out = mask.copy()
    for dy in (0, 1, 2):
        for dx in (0, 1, 2):
            out |= p[dy : dy + mask.shape[0], dx : dx + mask.shape[1]]
    return out


class SlideDetector:
    """Смена слайда на потоке проб (кадр в секунду, ч/б `PROBE_HEIGHT × PROBE_WIDTH`).

    Проба — новый слайд, если против последнего *оставленного* кадра сменилось не меньше `CELLS_FOR_SLIDE`
    клеток вне «живых» и «шумных». «Живая» клетка менялась между соседними пробами в ≥ `LIVE_SHARE` пар окна
    ±`LIVE_WINDOW` (говорящая голова, видео в углу) — она и её соседи не голосуют. «Шумная» — колонка чата
    (`_steps`). Курсор задевает 1–4 клетки, шум сжатия не доходит до порога клетки, прокрутка чата между двумя
    кадрами гасится сдвигом (`cell_diff`). Первая проба — всегда слайд.

    `push` отдаёт номера проб, решённых к этому моменту (решение ждёт `LIVE_WINDOW` следующих проб),
    `finish` — остальные. В памяти — не больше `LIVE_WINDOW + 1` проб и по две маски 9 × 16 на
    `NOISE_WINDOW + LIVE_WINDOW` последних пар.
    """

    def __init__(self) -> None:
        self._pending: deque[tuple[int, Gray]] = deque()  # пробы без решения, по порядку
        # маски 9 × 16 пары проб n и n+1 по кругу (место n % _keep): [_CHANGED] — смена клеток, [_STEP] — шаги
        # ленты. Хранятся `NOISE_WINDOW + LIVE_WINDOW` последних пар, старшие затираются.
        self._keep = NOISE_WINDOW + LIVE_WINDOW
        self._masks = np.zeros((2, self._keep, GRID_Y, GRID_X), np.bool_)
        self._pairs = 0  # пар соседних проб всего
        self._prev: Gray | None = None
        self._last: Gray | None = None  # последний оставленный кадр
        self._count = 0

    def push(self, frame: Gray) -> list[int]:
        if frame.shape != (PROBE_HEIGHT, PROBE_WIDTH):
            raise ValueError(f"проба {frame.shape}: ждали {(PROBE_HEIGHT, PROBE_WIDTH)}")
        if self._prev is not None:
            changed = cell_diff(self._prev, frame) > LIVE_CHANGE
            slot = self._pairs % self._keep
            self._masks[_STEP, slot] = self._step(self._prev, frame, changed)
            self._masks[_CHANGED, slot] = changed
            self._pairs += 1
        self._prev = frame
        self._pending.append((self._count, frame))
        self._count += 1
        out: list[int] = []
        while self._pending and self._pending[0][0] + LIVE_WINDOW < self._count:
            out += self._decide()
        return out

    def finish(self) -> list[int]:
        out: list[int] = []
        while self._pending:
            out += self._decide()
        return out

    def _decide(self) -> list[int]:
        i, frame = self._pending.popleft()
        if self._last is None:
            self._last = frame
            return [i]
        # доля — от полного окна: у края записи одна смена слайда не делает клетку «живой»
        live = _grow(self._sum(_CHANGED, i - LIVE_WINDOW, i + LIVE_WINDOW) >= LIVE_SHARE * 2 * LIVE_WINDOW)
        live |= self._sum(_STEP, i - NOISE_WINDOW, i + LIVE_WINDOW) >= NOISE_STEPS  # колонка чата
        if ((cell_diff(self._last, frame) > CELL_CHANGED) & ~live).sum() < CELLS_FOR_SLIDE:
            return []  # быстрый отсев: без сдвигов разница не меньше, чем с ними, — проверка ниже дала бы то же
        if ((cell_diff(self._last, frame, SCROLL_MAX) > CELL_CHANGED) & ~live).sum() < CELLS_FOR_SLIDE:
            return []  # только прокрутка
        self._last = frame
        return [i]

    def _step(self, prev: Gray, frame: Gray, changed: NDArray[np.bool_]) -> NDArray[np.bool_]:
        """Шаг ленты: клетки пары, которые сменились, а сдвиг вверх до `SCROLL_MAX` их объясняет.

        Считается, только пока остальной кадр стоит: вне «живых» (по прошлым `2 × LIVE_WINDOW` парам — будущих
        ещё нет) сменилось меньше `NOISE_PART` клеток. Так чат, который сдвигается на каждое новое сообщение,
        копит шаги, а смена слайда (много клеток), прокрутка всей страницы (тоже) и новый текст на месте (сдвиг
        не объясняет) — нет. Сдвиг считается только для таких пар: на вебинаре 81 мин их 495 из 4846.
        """
        hot = _grow(self._sum(_CHANGED, self._pairs - 2 * LIVE_WINDOW, self._pairs) >= LIVE_SHARE * 2 * LIVE_WINDOW)
        moved = changed & ~hot
        if not 0 < moved.sum() < NOISE_PART:
            return np.zeros_like(changed)
        return moved & ~(cell_diff(prev, frame, SCROLL_MAX) > LIVE_CHANGE)

    def _sum(self, kind: int, first: int, end: int) -> NDArray[np.intp]:
        """Сколько раз клетка отмечена в масках `kind` пар `first … end - 1`, какие есть (у краёв записи — меньше)."""
        lo, hi = max(first, self._pairs - self._keep, 0), min(end, self._pairs)
        if lo >= hi:
            return np.zeros((GRID_Y, GRID_X), np.intp)
        return self._masks[kind, np.arange(lo, hi) % self._keep].sum(axis=0)


def same_text(a: str, b: str) -> bool:
    """Тексты двух кадров почти один (describe): слайд тот же, сменилось что-то без текста."""
    na, nb = " ".join(a.split()).casefold(), " ".join(b.split()).casefold()
    if min(len(na), len(nb)) < SAME_TEXT_MIN:
        return False
    return SequenceMatcher(None, na, nb, autojunk=False).ratio() >= SAME_TEXT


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
