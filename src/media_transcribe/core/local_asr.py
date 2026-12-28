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
# TinyASR (Telegram, 28.12.2026, docs/adr/0010): считает отдельный бинарь `tinyasr-cli` (GPL-3.0, папка
# `tinyasr-cli/`; `adapters/tinyasr.py`). Веса — пакеты языков `models/<пакет>.tzf.gz` (~33 МБ каждый) и свой
# Silero VAD; sha256 — `lfs.sha256` из API Hugging Face для ревизии `MODEL_REPOS["tinyasr"]`. `setup` ставит
# `TINYASR_DEFAULT_PACKS`; пакет другого языка скачивается, когда приходит задание на этом языке.
TINYASR_PACKS: Final[dict[str, tuple[int, str]]] = {
    "am": (36730123, "51a75b6df8bdc1b1d220015c5a9849499dfe63b8e1c59b7e9d4fa5777f6bb827"),
    "ar": (31288180, "ab77dcb6a17fd2b4b0d0ecf1534f6b1147ab28dbabcd6e5a4c4340bdd5eeb4e3"),
    "be": (36771925, "550c75a2e67f7d9a8f9a294a30d174ea3d4e6823035ce7905581f034c406f744"),
    "bg-sr-hr-bs-sl-mk": (36792910, "5a0818f88129b4ca15a6e5684901329a056661d9b8b8025d69ac8bb242d9d189"),
    "bn": (35834382, "acf676cdf33b97072f83224a5af7af105f1a4d86d7e448b6a4afc5d387cba791"),
    "el": (35845004, "d3f8672c1908d2bcc34c92ee33b32ea89deea0c0e94559b923d5b4a7f3cc2361"),
    "en-es-it-pt": (32201841, "7f2dcfcf16abd076769291aff538afa48ae08697c1ec69b90c7b9896f28b2e20"),
    "en-fa": (30111631, "026ec5da9f9eede7619f2c18e1fe2766a389dd6368f998572d2edc7cb9e36411"),
    "en-km": (30127841, "3c967ecf85208ef859f8610084df306b844f01a82f072aeda1413f960774d590"),
    "en-ru-uk": (33400935, "5215d4e6c90b9c119f1267862d83833ba5b6ea9c28c5df4ebefe4265e26f2f53"),
    "fa": (35815690, "88dce8f9af55e337f325834222808017fe5764a35e5a8ac52375b4779808e71f"),
    "fr-de": (32274593, "bad824503ae2250abab9004e36e863746e540209e01200a2294314e185a6b226"),
    "gu-bn-pa-si-or-as": (38290793, "5199fb8981ed019731d7baa1b078043607814b9c10ee76f0ef741a4583d9c83d"),
    "he": (37799563, "dcda824d137c690816796803af6dfccaab82beb3a1d9387e446803b12aa2d365"),
    "hi-mr-ur": (31845582, "e3e961db0dfb0fc7508b70015280a1e7aae97d5a458840ca08b7d475e59a94ed"),
    "hu-fi-et": (37774766, "1a9748a89206e1dd0d34111d36e9c26e6ce81118da9258287601adcaaebca353"),
    "id-ms": (31307736, "5f4dc3a9a59b4ffbac3dfcef3cbd487c1859cb3967f38c1400e7a85230ae7eac"),
    "ja": (38764152, "a45ae9ceefd835f445129186d305162ee40a2c7603b2c8bd762e4a51cbb303d7"),
    "ka-hy": (36813389, "28977ea8f4dae34968e1bc8f717dc8c34773fdbad97e5991c4fa369e22e5d73b"),
    "kk-ky": (37766858, "9af0bc3bb49824d7c5e02a9f81118b19d5d8984af75479a8ab18e8e0ccc7bd12"),
    "ko": (37771646, "90628502ceb88b0d06f7d47a0d01f2a2c5be7ff5df940050c8a58837396a24f0"),
    "ku": (36787158, "142e1985f19571e75761fecd7d40d27d67f6c21090e4245cdebbb28205b08ae8"),
    "lt-lv": (36807639, "908d833e27a77289c20ff114b9567e45836d33eb7b79af037df649906b7d6991"),
    "mn": (36715471, "4ad0c074a4996f2e7de27a96504b5967fb53dc218b1c701c7c7b34d87f50f295"),
    "my": (35838550, "d0deec7b8c745e5f66424c3b98e745d300b0c5f881372a040216dfcbdffda7ce"),
    "nl-sv-no-da-is-af": (38278216, "f3953e13b986071c11fc333ae6d9ca973fc0a67e9364fb5203e4ac7082e8d234"),
    "pl-cs-sk": (31813763, "66ecf9a7b787e9dc77e8b1eb56357e38f309101ea8c531825b34961f8da891fd"),
    "ro-sq": (36809390, "3ded1e7a2330cf38ebabbf1521d90f91ab6f3c32fbf01be009910fc190546d91"),
    "ta-te-kn-ml": (38749394, "650a602c38c3472f0edc7aed79419fa059dc1b8887dc2e49e2333503add04853"),
    "tg": (36742394, "362f72d70df36b7c7dfeb78b440165d2c3035468dcb39eed0997aa371ebe2f69"),
    "th-lo": (36804870, "0293cfe94a3a344c308365e348570427d6436f7bcc737da961d69eedc4c2b7d8"),
    "tk": (36778359, "17c8a03f92f6a80f3d20536fea81b685b8fe801f7b2226c767cf0f27fb27c967"),
    "tr-az": (31313496, "8c24de3262e4615cb0734a32be7ebf9e48eaddf60d9a9bfd4f95d16bb0691a78"),
    "tt-ba": (37754681, "3417ec872ce7cd9fff0935534a01d788d05b66d5c3e1b6c84f2b46d020442052"),
    "uz": (34192838, "28593eb4d94907077162a508c3953913e25ee1ae7e1c49888812e86e4a955546"),
    "vi": (36794068, "57435cb0ccc03aabd571b15fe550dcb5474f7abc75d4e7f541aaa7d5cf6d25fe"),
    "yue": (39728127, "8e7cce5aed5c546930259bb7f0eb5073b72194c2a403775b5b30e00c32fec29e"),
    "zh": (37248428, "533cd1ccf30fc6f4e0308dfa81f80f0323bacc51a927c1850a24e7a8e176bb59"),
}  # fmt: skip
TINYASR_DEFAULT_PACKS: Final[tuple[str, ...]] = ("en-es-it-pt", "en-ru-uk")
TINYASR_VAD: Final = "models/silero_vad.onnx.gz"
# Язык задания → пакет: имя пакета — его языки; `en`, `bn` и `fa` есть в нескольких — пакет назван явно.
TINYASR_PACK_OF: Final[dict[str, str]] = {code: pack for pack in TINYASR_PACKS for code in pack.split("-")} | {
    "en": "en-es-it-pt",
    "bn": "bn",
    "fa": "fa",
}


def tinyasr_file(pack: str) -> str:
    """Файл пакета языка в репозитории модели."""
    return f"models/{pack}.tzf.gz"


# Бинарь `tinyasr-cli` — из GitHub Release этого репозитория (`.github/workflows/tinyasr-cli.yml`), macOS arm64.
# Версия — `tinyasr-cli/Cargo.toml`; sha256 берётся из релиза после его выпуска. Пока он None, `setup` бинарь не
# скачивает, а только собирает из исходников (`--build-tinyasr`).
TINYASR_CLI_VERSION: Final = "0.1.0"
TINYASR_CLI_SHA256: Final[str | None] = "15dcd2ad25f5df6687e80f3760c7f3081c59380a2ba39a0415d1d9f5a2650f72"
TINYASR_CLI_REPO: Final = "https://github.com/latark/media-transcribe"
TINYASR_CLI_TAG: Final = f"tinyasr-cli-v{TINYASR_CLI_VERSION}"
TINYASR_CLI_URL: Final = f"{TINYASR_CLI_REPO}/releases/download/{TINYASR_CLI_TAG}/tinyasr-cli-aarch64-apple-darwin"

# Языки моделей с ограниченным списком: GigaAM v4 — русский и английский (словарь — кириллица и латиница; замер
# 28.12.2026: WER на английском 3,6–6,7 %, как у Multilingual). Модели вне словаря берут любой язык задания.
MODEL_LANGS: Final[dict[str, frozenset[str]]] = {
    "gigaam": frozenset({"ru", "en"}),
    "tinyasr": frozenset(TINYASR_PACK_OF),
}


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
    "tinyasr": ("TelegramMessenger/TinyASR", "7a22af6ecb5b28aab96afb92be6b528b079a4d7d"),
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
    "tinyasr": {
        **{tinyasr_file(p): TINYASR_PACKS[p] for p in TINYASR_DEFAULT_PACKS},
        TINYASR_VAD: (1936861, "4f4fd094f7d05a852d037c5c190c91fd2c0b87047f4f788da63ad7322e7fbc13"),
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
