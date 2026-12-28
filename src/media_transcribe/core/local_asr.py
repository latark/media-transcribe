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
- Слова — из токенов модели (текст, начало, конец, уверенность): новое слово начинается с пробела (`▁` у
  SentencePiece); `<unk>` выбрасывается. Время — секунды от начала записи (сдвиг куска прибавлен). `c` — уверенность
  слова 0…1, только если модель в нём сомневается.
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
CHUNK_SECONDS: Final[dict[str, float]] = {"parakeet": 60.0, "gigaam": 20.0, "gigaam-multi": 20.0}
# Перекрытие окон, с, внутри участка речи длиннее предела; 0 — такой участок режется встык (`pieces`).
OVERLAP_SECONDS: Final[dict[str, float]] = {"parakeet": 15.0, "gigaam": 0.0, "gigaam-multi": 0.0}
# GigaAM (28.12.2026, замер — docs/adr/0009): `gigaam` — GigaAM v4 e2e RNN-T, только русский; `gigaam-multi` —
# GigaAM Multilingual v2 e2e RNN-T (русский, английский и другие; язык задания уходит в onnx-asr как `language`).
# Имя — то, по которому onnx-asr знает, какие файлы папки брать (`onnx_asr/model_specs.py`).
ONNX_NAMES: Final[dict[str, str]] = {
    "gigaam": "gigaam-v4-e2e-rnnt",
    "gigaam-multi": "gigaam-multilingual-v2-e2e-rnnt",
}
# Языки моделей с ограниченным списком: GigaAM v4 — русский и английский (словарь — кириллица и латиница; замер
# 28.12.2026: WER на английском 3,6–6,7 %, как у Multilingual). Модели вне словаря берут любой язык задания.
MODEL_LANGS: Final[dict[str, frozenset[str]]] = {"gigaam": frozenset({"ru", "en"})}


def speaks(model: str, lang: str | None) -> bool:
    """Можно ли дать модели задание на языке `lang` (None или `auto` — язык не известен: только модели без списка)."""
    langs = MODEL_LANGS.get(model)
    return langs is None or lang in langs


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
# `lfs.sha256` из `/api/models/<repo>/tree/<ревизия>`. GigaAM — файлы, которые onnx-asr 0.13 берёт для имён
# `ONNX_NAMES` (fp32, без копий int8); ревизии — `main` на 28.12.2026. GigaAM v3 (`istupakov/gigaam-v3-onnx`) больше
# не нужен: его снимок в общем кэше не удаляется (кэш общий с другими программами).
type Pin = dict[str, tuple[int, str | None]]
MODEL_REPOS: Final[dict[str, tuple[str, str]]] = {
    "parakeet": ("mlx-community/parakeet-tdt-0.6b-v3", "ed2b7e8c15f9aaa0b5772e2efb986255eaef7e15"),
    "gigaam": ("istupakov/gigaam-v4-onnx", "8dc5855a691fb7f77081a46bf74c33980647c137"),
    "gigaam-multi": ("istupakov/gigaam-multilingual-v2-onnx", "39b9977f675ece233cb98c6a6aad03262bc47165"),
}
MODEL_FILES: Final[dict[str, Pin]] = {
    "parakeet": {
        "config.json": (244093, None),
        "model.safetensors": (2508288736, "05e01c7f396c298cf7d23f61da7b504adeab698f0aaeafd9c82d198625464592"),
    },
    "gigaam": {
        "config.json": (259, None),
        "v4_rnnt_e2e_vocab.txt": (9982, None),
        "v4_rnnt_encoder.onnx": (943176567, "401ab97114efab14de7e88a94a86e13e70867a38b065d1a1dd059e62bf94f26e"),
        "v4_rnnt_e2e_decoder.onnx": (4620615, "0dff58fd3ae31fb45eee39c31c4b1ceccba22af23ae86cd6363bf87596e6f0e3"),
        "v4_rnnt_e2e_joint.onnx": (2724327, "290ab323122f1c2381168000dc89d8fd172734f1480cf6ad8887353b865bfe4c"),
    },
    "gigaam-multi": {
        "config.json": (747, None),
        "multilingual_v2_rnnt_e2e_vocab.txt": (40401, None),
        "multilingual_v2_rnnt_encoder.onnx": (
            6790525, "a443a5dbfea6e1766de817b6c8dc53dc168c4e3d9c55ce3096d2bc7b782476c5"),
        "multilingual_v2_rnnt_encoder.onnx.data": (
            3072645440, "0e9d4dba21e0f107a0b79daa31e36284123588c0a089795406cb06cf288c2382"),
        "multilingual_v2_rnnt_e2e_decoder.onnx": (
            8463177, "d0fc5ba7da7ca46cf844c69efd1c1a3a2b5e41ff36fa24cf46b099871294f34c"),
        "multilingual_v2_rnnt_e2e_joint.onnx": (
            6906577, "0efae86c281d7211912a8c5fd56af6a02fbddb0d2e0ec1566adc406bfd81216b"),
    },
}  # fmt: skip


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


CONFIDENT: Final = 0.99  # уверенность выше — поле `c` слова не пишется


def words(tokens: Iterable[Sequence[Any]], offset: float = 0.0) -> list[dict[str, Any]]:
    """Токены `(текст, начало, конец)` куска → слова `{"w", "s", "e"}` со сдвигом `offset` с. Слово начинается с
    токена, у которого в начале пробел или `▁`; `<unk>` и пустые токены пропускаются."""
    out: list[dict[str, Any]] = []
    joined = False  # следующий токен продолжает последнее слово
    for raw, s, e, *extra in tokens:
        c = float(extra[0]) if extra and extra[0] is not None else 1.0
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
        if c < CONFIDENT:  # уверенность слова — наименьшая по его токенам
            out[-1]["c"] = min(round(c, 3), out[-1].get("c", 1.0))
        joined = not text.endswith(" ")
    return [w for w in out if w["e"] >= w["s"]]


def ends_from_starts(starts: Sequence[float], length: float) -> list[float]:
    """Конец каждого токена, когда модель даёт только начала (GigaAM): начало следующего, у последнего — конец
    куска `length`."""
    return [*starts[1:], max(length, starts[-1])] if starts else []


def ordered(items: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Слова всех кусков по порядку начала (проверка качества ждёт слова по порядку)."""
    return sorted(items, key=lambda w: (float(w["s"]), float(w["e"])))
