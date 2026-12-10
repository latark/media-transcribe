"""Кадры, чистая часть: режимы, фильтр ffmpeg, dHash, отбор дублей, имена."""

import numpy as np
import pytest
from numpy.typing import NDArray

from media_transcribe.core import frames as fr
from media_transcribe.core.errors import BAD_REQUEST, MTError


def test_dhash_distance_basics() -> None:
    assert fr.dhash([5] * 72) == 0
    assert fr.hamming(0b1011, 0b0001) == 2
    with pytest.raises(ValueError, match="72"):
        fr.dhash([1, 2, 3])


def test_dhash_orientation() -> None:
    inc = [c for _ in range(8) for c in range(9)]
    dec = [8 - c for _ in range(8) for c in range(9)]
    assert fr.hamming(fr.dhash(inc), fr.dhash(dec)) == 64


def test_duplicate_threshold_is_six() -> None:
    assert fr.is_duplicate(0, 0b111111)  # расстояние 6 — дубль
    assert not fr.is_duplicate(0, 0b1111111)  # расстояние 7 — другой кадр


def test_distinct_compares_with_last_kept() -> None:
    hashes = [0, 0b11, 0b1111111, 0b1111111, 0]
    assert fr.distinct(hashes, lambda h: h) == [0, 0b1111111, 0]


def test_plan_modes() -> None:
    assert fr.plan("slides") == fr.Plan(detect=True)
    assert fr.plan("describe") == fr.Plan(detect=True, ocr=True)
    assert fr.plan("screen") == fr.plan("slides") == fr.Plan(detect=True)  # screen — через SlideDetector, не по сцене
    assert fr.plan("interval", 7) == fr.Plan(every=7)
    assert fr.plan("interval") == fr.Plan(every=fr.DEFAULT_EVERY)
    assert fr.plan("none") is None


@pytest.mark.parametrize(("mode", "every"), [("слайды", None), ("interval", 0), ("interval", -5)])
def test_plan_rejects_bad_input(mode: str, every: int | None) -> None:
    with pytest.raises(MTError) as e:
        fr.plan(mode, every)
    assert e.value.code == BAD_REQUEST


def test_video_filter() -> None:
    scene = fr.Plan(scene=0.3)
    screen = fr.Plan(scene=0.1, max_gap=30, dedupe=True)
    interval = fr.plan("interval", 10)
    assert interval is not None
    assert fr.video_filter(scene) == "select='isnan(prev_selected_t)+gt(scene,0.3)',scale=1280:-2,showinfo"
    assert "gt(scene,0.1)" in fr.video_filter(screen)
    assert "gte(t-prev_selected_t,30)" in fr.video_filter(screen)
    assert fr.video_filter(screen).startswith("fps=2,")
    assert fr.video_filter(interval).startswith("fps=1/10,")
    with pytest.raises(ValueError, match="ни scene, ни every"):
        fr.video_filter(fr.Plan(detect=True))


def test_detect_filter_two_branches_from_same_frames() -> None:
    f = fr.detect_filter()
    assert f.startswith("[0:v]fps=1,showinfo,split=2[a][b];")  # время и обе ветки — после одного fps
    assert "[a]scale=320:180:flags=area,format=gray[probe]" in f
    assert f.endswith("[b]scale=1280:-2[jpg]")


# --- смена слайда на синтетических пробах (ч/б 320 × 180) ---

H, W = fr.PROBE_HEIGHT, fr.PROBE_WIDTH
type Frame = NDArray[np.uint8]


def _slide(seed: int, line_y: int = 40, bg: int = 255) -> Frame:
    """Белый слайд и «строка текста» на одном месте: штрихи 2–4 px высотой 15 px, рисунок штрихов от `seed`."""
    img = np.full((H, W), bg, np.uint8)
    rng = np.random.default_rng(seed)
    x = 20
    while x < 300:
        w = int(rng.integers(2, 5))
        img[line_y : line_y + 15, x : x + w] = 0
        x += w + int(rng.integers(2, 7))
    return img


def _run(frames: list[Frame]) -> list[int]:
    d = fr.SlideDetector()
    out: list[int] = []
    for f in frames:
        out += d.push(f)
    return out + d.finish()


def test_text_only_change_is_new_slide() -> None:
    # баг 08.12: 3 слайда «белый фон, строка текста на одном месте» давали один кадр
    frames = [_slide(s) for s in (1, 2, 3) for _ in range(10)]
    assert fr.hamming(fr.dhash(_small(frames[0])), fr.dhash(_small(frames[10]))) <= fr.DUPLICATE_DISTANCE  # dHash слеп
    assert _run(frames) == [0, 10, 20]


def _small(f: Frame) -> list[int]:
    """9 × 8 средних — как dHash адаптера."""
    return [int(v) for v in f[: H // 8 * 8, : W // 9 * 9].reshape(8, H // 8, 9, W // 9).mean(axis=(1, 3)).flatten()]


def test_same_frames_give_one_slide() -> None:
    assert _run([_slide(1)] * 50) == [0]


def test_back_to_previous_slide_is_kept() -> None:
    frames = [_slide(1)] * 5 + [_slide(2)] * 5 + [_slide(1)] * 5
    assert _run(frames) == [0, 5, 10]


def test_compression_noise_is_not_new_slide() -> None:
    rng = np.random.default_rng(7)
    base = _slide(1).astype(np.int16)
    frames = [np.clip(base + rng.integers(-12, 13, (H, W)), 0, 255).astype(np.uint8) for _ in range(60)]
    assert _run(frames) == [0]


def test_cursor_is_not_new_slide() -> None:
    frames: list[Frame] = []
    for i in range(60):
        f = _slide(1)
        x, y = 40 + i * 4, 100 + (i % 7) * 6
        f[y : y + 8, x : x + 5] = 0  # курсор 20 × 32 пикселя кадра 1280 × 720
        frames.append(f)
    assert _run(frames) == [0]


def test_talking_head_in_corner_is_ignored_but_slides_are_not() -> None:
    rng = np.random.default_rng(3)
    frames: list[Frame] = []
    for i in range(90):
        f = _slide(1 + i // 30)
        f[110:170, 220:310] = rng.integers(0, 256, (60, 90), dtype=np.uint8)  # «голова»: меняется каждую секунду
        frames.append(f)
    assert _run(frames) == [0, 30, 60]


def test_cells_around_head_are_ignored_too() -> None:
    # плечи и край кадра камеры меняются редко (5 раз за 90 с — не «живые» сами), но рядом с головой — не слайд
    rng = np.random.default_rng(4)
    frames: list[Frame] = []
    for i in range(90):
        f = _slide(1 + i // 30)
        f[100:160, 220:300] = rng.integers(0, 256, (60, 80), dtype=np.uint8)  # голова: клетки 11–14 × 5–7
        if (i // 15) % 2:
            f[96:100, 216:304] = 0  # край сверху и снизу — клетки соседнего ряда
            f[160:164, 216:304] = 0
            f[100:160, 216:220] = 0  # и сбоку
            f[100:160, 300:304] = 0
        frames.append(f)
    assert _run(frames) == [0, 30, 60]


def test_scrolling_chat_is_not_new_slide() -> None:
    # чат вебинара справа: 5 клеток в ширину (как в записях 08.12), лента строк по 20 px
    tall = np.vstack([_slide(s, line_y=2)[:20] for s in range(40)])
    frames: list[Frame] = []
    for i in range(60):
        f = _slide(1)
        off = (i // 15) * 7  # раз в 15 с лента уезжает вверх на 7 px, всего 21 px — не дальше SCROLL_MAX
        f[60:180, 220:320] = tall[off : off + 120, 100:200]
        frames.append(f)
    assert _run(frames) == [0]


def _chat_webinar(slide_every: int, slides: int, head: bool = True) -> list[Frame]:
    """Вебинар с колонкой чата: слайд (строка в ряду 2), чат справа (клетки 12–15 × 2–7, 24 клетки), голова слева
    внизу (клетки 0–3 × 5–8, меняется каждую секунду). Сообщение чата — раз в 20–40 с: новая строка снизу, лента
    уезжает вверх на 14 px (на записи 08.12 — сообщение 54 px кадра 720p). За 2–3 сообщения лента против
    оставленного кадра уходит дальше `SCROLL_MAX` — до 09.12 это давало лишний кадр."""
    rng = np.random.default_rng(11)
    tall = np.full((14 * 60 + 120, 80), 255, np.uint8)
    for m in range(60):  # сообщение: штрихи высотой 9 px в блоке 14 px
        x = int(rng.integers(2, 10))
        while x < 76:
            w = int(rng.integers(2, 5))
            tall[14 * m + 3 : 14 * m + 12, x : x + w] = 0
            x += w + int(rng.integers(2, 7))
    gaps = rng.integers(20, 41, 30)
    arrivals = set(np.cumsum(gaps).tolist())
    frames: list[Frame] = []
    messages = 0
    for t in range(slide_every * slides):
        messages += t in arrivals
        f = _slide(1 + t // slide_every)
        f[40:160, 240:320] = tall[14 * messages : 14 * messages + 120]
        if head:
            f[100:180, 0:80] = rng.integers(0, 256, (80, 80), dtype=np.uint8)
        frames.append(f)
    return frames


def test_chat_column_is_not_new_slide() -> None:
    # баг 09.12: вебинар 81 мин с чатом давал 142 кадра на ~96 слайдов; лишние — от сдвигов ленты чата
    frames = _chat_webinar(slide_every=80, slides=6)
    assert _run(frames) == [0, 80, 160, 240, 320, 400]  # смена слайда при открытом чате — ловится


def test_chat_column_without_head() -> None:
    assert _run(_chat_webinar(slide_every=100, slides=4, head=False)) == [0, 100, 200, 300]


def test_chat_warm_up_looks_ahead() -> None:
    # начало записи: первое сообщение в две строки (30 px) — не шаг ленты и против оставленного кадра больше
    # SCROLL_MAX; шумной колонку делают два следующих шага в пределах LIVE_WINDOW — решение их ждёт
    tall = np.vstack([_slide(s, line_y=2)[:20] for s in range(20)])[:, 0:80]
    offsets = [0] * 20 + [30] * 10 + [44] * 10 + [58] * 30
    frames: list[Frame] = []
    for off in offsets:
        f = _slide(1)
        f[40:160, 240:320] = tall[off : off + 120]
        frames.append(f)
    assert _run(frames) == [0]


def test_many_text_only_changes_are_all_slides() -> None:
    # строка на одном месте меняется 12 раз за 2 минуты: смена на месте — не шаг ленты, шумной клетка не станет
    frames = [_slide(s) for s in range(1, 13) for _ in range(10)]
    assert _run(frames) == list(range(0, 120, 10))


def test_page_scroll_is_not_chat() -> None:
    # прокрутка всей страницы (больше четверти кадра) — не лента чата: после неё смена строки на месте — кадр
    page = np.vstack([_slide(s, line_y=2)[:20] for s in range(60)])
    frames = [page[min(t // 15, 2) * 12 :][:H].copy() for t in range(120)]  # 12 px в 15 и 30 с
    for f in frames[60:]:
        f[44:52, 20:300] = 0  # в 60 с выделена строка: ряд 2, 14 клеток
    assert 60 in _run(frames)


def test_one_shift_does_not_make_noise() -> None:
    # панель слайда (клетки 5–10 × 2–4) один раз сдвинулась вверх на 10 px, позже в ней сменился текст — кадр:
    # шумной клетку делают два шага ленты, а не один (на записи 08.12 у клеток слайда — не больше одного за 81 мин)
    panel = np.vstack([_slide(s, line_y=2)[:20] for s in range(10)])[:, 100:220]
    frames: list[Frame] = []
    for t in range(90):
        f = np.full((H, W), 255, np.uint8)
        f[40:100, 100:220] = panel[10:70] if t >= 30 else panel[:60]
        if t >= 60:
            f[40:80, 100:220] = _slide(7, line_y=2)[:40, 100:220]  # новый текст на месте, ряды 2–3
        frames.append(f)
    assert _run(frames) == [0, 30, 60]


def test_short_stream_and_bad_shape() -> None:
    assert _run([]) == []
    assert _run([_slide(1), _slide(2)]) == [0, 1]
    with pytest.raises(ValueError, match="проба"):
        fr.SlideDetector().push(np.zeros((10, 10), np.uint8))


def test_push_decides_after_live_window() -> None:
    d = fr.SlideDetector()
    got = [d.push(_slide(1)) for _ in range(fr.LIVE_WINDOW + 1)]
    assert got[-1] == [0]  # решение по пробе 0 — когда пришли ещё LIVE_WINDOW проб
    assert all(g == [] for g in got[:-1])


def test_cell_diff_scroll() -> None:
    a = _slide(5, line_y=60)
    b = np.full_like(a, 255)
    b[:-4] = a[4:]  # всё уехало вверх на 4 px
    assert (fr.cell_diff(a, b) > fr.CELL_CHANGED).sum() >= fr.CELLS_FOR_SLIDE
    assert (fr.cell_diff(a, b, fr.SCROLL_MAX) > fr.CELL_CHANGED).sum() == 0
    assert (fr.cell_diff(_slide(5), _slide(6), fr.SCROLL_MAX) > fr.CELL_CHANGED).sum() >= fr.CELLS_FOR_SLIDE


def test_same_text() -> None:
    slide = "Аукцион: задаток 20 процентов, срок подачи заявок — пять дней"
    assert fr.same_text(slide, slide.replace(" ", "  ") + "\n")
    assert fr.same_text(slide, slide.replace("пять", "пятъ"))  # ошибка OCR в одной букве
    assert not fr.same_text(slide, "Риски покупателя: долги, жильцы и суды по объекту торгов")
    assert not fr.same_text("Слайд 1", "Слайд 1")  # короткий текст — не повод выбросить кадр


def test_frame_names() -> None:
    assert fr.frame_name(0) == "slide_000000.jpg"
    assert fr.frame_name(3725.9) == "slide_010205.jpg"
    taken = {"slide_000010.jpg"}
    assert fr.unique_name(10.4, taken) == "slide_000011.jpg"
    assert fr.unique_name(12, taken) == "slide_000012.jpg"
