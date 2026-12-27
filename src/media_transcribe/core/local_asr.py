"""Расшифровка на Mac: где речь и как её резать, слова из токенов (docs/architecture.md, «Движок расшифровки»).

Чистые функции без ввода-вывода. Их зовёт процесс расшифровки (`adapters/asr_worker.py`): он идёт в своём
окружении (Python 3.12, `media-transcribe setup`) и грузит этот файл по пути, без пакета. Поэтому здесь только
стандартная библиотека и синтаксис Python 3.12 — это проверяет `tests/test_engine.py`.

- Детектор речи — Silero VAD (окно `FRAME` отсчётов при 16 кГц): вероятность речи на каждое окно. Речь начинается
  с `THRESHOLD`, кончается, когда вероятность ниже `THRESHOLD − NEG_GAP` дольше `MIN_SILENCE`. Параметры — как у
  голосового ввода finances (`scripts/voice.py`), запас по краям `PAD` шире: слово на краю участка не теряется.
  Участок короче `MIN_SPEECH` не выбрасывается (28.12.2026): одиночное «да» или «I» на уроке длится 0,2 с, а
  выброшенное слово уже ничто не вернёт. Он расширяется до `MIN_SPEECH` вокруг своей середины и, как любой участок,
  получает запас `PAD`; оказался рядом с соседом — сливается с ним.
- Куски — участки речи подряд, пока кусок не длиннее `CHUNK_SECONDS` модели; рез — в паузе между участками
  (как WhisperX). Участок длиннее предела режется на равные части не длиннее его; модель с перекрытием
  (`OVERLAP_SECONDS`, Parakeet) получает его целиком и проходит окнами `windows` — резать речь без паузы встык
  нельзя. Тишину модель не получает: на тишине модели выдумывают текст.
- Слова — из токенов модели (текст, начало, конец): новое слово начинается с пробела (`▁` у SentencePiece);
  `<unk>` выбрасывается. Время — секунды от начала записи (сдвиг куска прибавлен).
"""

from collections.abc import Iterable, Sequence
from typing import Any, Final

RATE: Final = 16000  # Гц: модели и детектор речи ждут 16 кГц моно
FRAME: Final = 512  # отсчётов на окно детектора (32 мс)
CONTEXT: Final = 64  # отсчётов прошлого окна, которые Silero v6 берёт вместе с новым
THRESHOLD: Final = 0.4
NEG_GAP: Final = 0.15
MIN_SILENCE: Final = 0.1  # с
MIN_SPEECH: Final = 0.25  # с: короче — участок расширяется до этой длины, а не выбрасывается
PAD: Final = 0.2  # с запаса с каждой стороны участка речи
# Предел куска, с, на модель — одно место (замер 25.12.2026 на 10-минутной лекции, кэш MLX выключен): Parakeet на
# куске 60 с — пик памяти ~2,8 ГБ и та же точность, что на 120 с (5,4 ГБ с кэшем), 30 с уже режет фразы; GigaAM
# обучен на коротких фразах — куски до 20 с, как VAD onnx-asr в замере.
CHUNK_SECONDS: Final[dict[str, float]] = {"parakeet": 60.0, "gigaam": 20.0}
# Перекрытие окон, с, внутри участка речи длиннее предела; 0 — такой участок режется встык (`pieces`).
OVERLAP_SECONDS: Final[dict[str, float]] = {"parakeet": 15.0, "gigaam": 0.0}
UNKNOWN: Final = "<unk>"
# Термины задания (`hotwords`, 28.12.2026): Parakeet с ними идёт лучевым поиском (`Beam` parakeet-mlx) с бустером
# слов — прибавка `HOTWORD_BOOST` к log-вероятности, когда гипотеза дописала термин целиком (по границе слова, без
# регистра). Без терминов — жадный поиск, как раньше: луч медленнее (замер — docs/adr/0009). GigaAM (onnx-asr)
# терминов не знает: задание с ними идёт без них, замены после расшифровки нет.
HOTWORD_BOOST: Final = 2.0
BEAM_SIZE: Final = 5

# Веса моделей — в общем кэше Hugging Face (`~/.cache/huggingface/hub`, как у других программ на Mac), ревизия
# закреплена: то, что сверил `setup`, — то и грузит процесс. Файл — (размер, sha256); у мелких файлов без LFS sha256
# в API нет — только размер. Ревизия — `main` на 25.12.2026 (API Hugging Face `/api/models/<repo>`), sha256 весов —
# `lfs.sha256` из `/api/models/<repo>/tree/<ревизия>`. GigaAM — файлы, которые onnx-asr берёт для
# `gigaam-v3-e2e-rnnt` (`onnx_asr/model_specs.py`: `rnnt_files("v3_e2e_rnnt", vocab=...)`), без копий int8.
type Pin = dict[str, tuple[int, str | None]]
MODEL_REPOS: Final[dict[str, tuple[str, str]]] = {
    "parakeet": ("mlx-community/parakeet-tdt-0.6b-v3", "ed2b7e8c15f9aaa0b5772e2efb986255eaef7e15"),
    "gigaam": ("istupakov/gigaam-v3-onnx", "7f6d12bba540bd0b3bb1c198ad18d7e5b0f043c2"),
}
MODEL_FILES: Final[dict[str, Pin]] = {
    "parakeet": {
        "config.json": (244093, None),
        "model.safetensors": (2508288736, "05e01c7f396c298cf7d23f61da7b504adeab698f0aaeafd9c82d198625464592"),
    },
    "gigaam": {
        "config.json": (169, None),
        "v3_e2e_rnnt_vocab.txt": (13354, None),
        "v3_e2e_rnnt_encoder.onnx": (885084534, "cd60b3764a832e8560ae6d3ad0b10adc1a42ffae412b9476f25620aae4f4a508"),
        "v3_e2e_rnnt_decoder.onnx": (4599910, "7b0a16d67fd2cb37061decc93c69e364a9ab27afee3c57495d55b1c974cf7231"),
        "v3_e2e_rnnt_joint.onnx": (2712896, "602ff7017a93311aad34df1437c8d7f49911353c13d6eae7a6ee7b041339465c"),
    },
}


def repo_folder(repo: str) -> str:
    """Папка репозитория в кэше Hugging Face: `models--<владелец>--<имя>`."""
    return "models--" + repo.replace("/", "--")


def snapshot_parts(model: str) -> tuple[str, str, str]:
    """(папка репозитория, `snapshots`, ревизия) — путь снимка закреплённой ревизии внутри кэша."""
    repo, revision = MODEL_REPOS[model]
    return repo_folder(repo), "snapshots", revision


type Span = tuple[float, float]


def speech_spans(probs: Sequence[float], samples: int) -> list[Span]:
    """Вероятности речи по окнам `FRAME` → участки речи `(начало, конец)` в секундах, с запасом `PAD`, без
    наложений. `samples` — длина звука в отсчётах (конец последнего участка не дальше конца звука). Участок короче
    `MIN_SPEECH` расширяется до неё вокруг середины (короткое слово не теряется)."""
    raw: list[tuple[int, int]] = []
    start: int | None = None
    quiet: int | None = None
    for i, p in enumerate(probs):
        at = i * FRAME
        if p >= THRESHOLD:
            if start is None:
                start = at
            quiet = None
        elif start is not None and p < THRESHOLD - NEG_GAP:
            if quiet is None:
                quiet = at
            if at + FRAME - quiet >= MIN_SILENCE * RATE:
                raw.append((start, quiet))
                start = quiet = None
    if start is not None:
        raw.append((start, quiet if quiet is not None else samples))
    total = samples / RATE
    spans: list[Span] = []
    least = round(MIN_SPEECH * RATE)
    for first, last in raw:
        a, b = first, last
        if b - a < least:  # короткое слово: шире до `MIN_SPEECH` вокруг середины; у края звука — сдвиг внутрь
            a = max(0, min(round((first + last - least) / 2), samples - least))
            b = min(samples, a + least)
        s, e = max(0.0, a / RATE - PAD), min(total, min(b, samples) / RATE + PAD)
        if spans and s <= spans[-1][1]:
            spans[-1] = (spans[-1][0], max(spans[-1][1], e))
        else:
            spans.append((s, e))
    return spans


def pieces(spans: Iterable[Span], chunk: float, *, split: bool = True) -> list[Span]:
    """Участки речи → куски для модели не длиннее `chunk` с: подряд идущие участки — в один кусок, пока он
    помещается; рез — в паузе между участками; участок длиннее предела — ровными частями не длиннее его, а при
    `split=False` — одним куском: его проходят окнами с перекрытием (`windows`)."""
    out: list[Span] = []
    for s, e in spans:
        if out and e - out[-1][0] <= chunk:
            out[-1] = (out[-1][0], e)
            continue
        n = max(1, -int(-(e - s) // chunk)) if split else 1  # сколько частей не длиннее предела
        step = (e - s) / n
        out.extend((round(s + k * step, 3), round(s + (k + 1) * step if k < n - 1 else e, 3)) for k in range(n))
    return out


def windows(length: int, size: int, overlap: int) -> list[tuple[int, int]]:
    """Кусок в `length` отсчётов → окна не длиннее `size`, соседние перекрываются на `overlap`; последнее кончается
    концом куска и длиннее перекрытия. Кусок не длиннее `size` — одно окно."""
    out: list[tuple[int, int]] = []
    for start in range(0, length, size - overlap):
        out.append((start, min(start + size, length)))
        if start + size >= length:
            break
    return out


def words(tokens: Iterable[tuple[str, float, float]], offset: float = 0.0) -> list[dict[str, Any]]:
    """Токены `(текст, начало, конец)` куска → слова `{"w", "s", "e"}` со сдвигом `offset` с. Слово начинается с
    токена, у которого в начале пробел или `▁`; `<unk>` и пустые токены пропускаются."""
    out: list[dict[str, Any]] = []
    joined = False  # следующий токен продолжает последнее слово
    for raw, s, e in tokens:
        text = raw.replace("▁", " ").replace(UNKNOWN, "")
        body = text.strip()
        if not body:
            joined = False
            continue
        if out and joined and not text.startswith(" "):
            out[-1]["w"] += body
            out[-1]["e"] = round(e + offset, 3)
        else:
            out.append({"w": body, "s": round(s + offset, 3), "e": round(e + offset, 3)})
        joined = not text.endswith(" ")
    return [w for w in out if w["e"] >= w["s"]]


def ends_from_starts(starts: Sequence[float], length: float) -> list[float]:
    """Конец каждого токена, когда модель даёт только начала (GigaAM): начало следующего, у последнего — конец
    куска `length`."""
    return [*starts[1:], max(length, starts[-1])] if starts else []


def ordered(items: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Слова всех кусков по порядку начала (проверка качества ждёт слова по порядку)."""
    return sorted(items, key=lambda w: (float(w["s"]), float(w["e"])))
