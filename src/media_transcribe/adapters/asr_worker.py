"""Процесс расшифровки на Mac (docs/architecture.md, «Движок расшифровки»). Запускает его `adapters/local_asr.py`.

Идёт в своём окружении (`<MT_ASR>/asr-venv`, Python 3.12, его ставит `media-transcribe setup`): parakeet-mlx и
onnx-asr не входят в зависимости программы. Пакет media_transcribe здесь не импортируется: правила речи и слов
(`core/local_asr.py`) и терминов (`core/terms.py`) грузятся по пути файла.

Команды:
- `fetch --model M [--file F …] [--force]` — веса закреплённой ревизии (`core/local_asr.MODEL_REPOS`,
  `MODEL_FILES`; `--file` — эти файлы репозитория вместо них: пакет языка TinyASR) в общий кэш Hugging Face
  (`HF_HUB_CACHE`): сначала `snapshot_download(local_files_only=True)` — есть, ничего не качает; нет — скачивает
  (ход — в stderr). `--force` — скачать заново (sha256 файла в кэше не совпал). TinyASR этот процесс только качает:
  считает её бинарь `tinyasr-cli` (`adapters/tinyasr.py`).
- `prepare --model M --model-dir D` — проверить, что модель из папки снимка `D` грузится и проходит кусок тишины.
- `transcribe --model M --model-dir D --audio A --out O --progress P --vad V --vad-sha H [--lang L]
  [--hotword T …] [--hotword-everywhere]` — звук задания → слова в `O` (JSON). Модель грузится из папки снимка `D`,
  без обращения к Hugging Face. `--lang` — язык задания (по умолчанию `ru`): GigaAM Multilingual получает его как
  `language` (кода нет в `language_slots` её `config.json` — `auto`), GigaAM v4 — только русский: другой язык —
  отказ, такое
  задание служба ему не даёт (`core/engine.pick_model`). `--hotword` — термины задания: Parakeet расшифровывает
  кусок как обычно, а лучевым поиском с бустером этих слов (`core/local_asr.HOTWORD_BOOST`, `BEAM_SIZE`) — только
  отрезки, где по звучанию мог прозвучать термин (`core/terms.redo_windows`); `--hotword-everywhere` — всю запись
  лучом (для замеров). GigaAM терминов не знает и идёт как без них.

`transcribe`:
1. Звук декодируется один раз: ffmpeg → 16 кГц моно float32 (видео сюда не попадает: шаг звука уже взял только
   дорожку звука).
2. Silero VAD (файл `V`, сверка sha256 `H` до загрузки) — участки речи; куски не длиннее предела модели, рез в
   паузах; тишина в модель не идёт. Участок без пауз длиннее предела Parakeet проходит окнами с перекрытием, токены
   соседних окон склеивает parakeet-mlx.
3. Каждый кусок — в модель, слова со сдвигом начала куска. Ход — строками JSON `{"progress", "label"}` в файл `P`:
   его читает служба, пока процесс идёт.
4. Итог — `{"model", "words", "pieces", "speech_seconds", "duration", "load_seconds", "wall_seconds",
   "peak_bytes", "hotwords", "redone_seconds"}` в `O` атомарно (через `O.part`); `hotwords` — сколько терминов
   модель применила (у GigaAM — 0).

Ошибка — текст последней строкой stderr и код 1; `MemoryError` — код 3 (служба повторит на GigaAM,
`engine.OOM_EXIT`). ffmpeg идёт внутри группы процессов вызова (`proc.run`): отмена
задания гасит его вместе с этим процессом.
"""

import argparse
import hashlib
import importlib
import importlib.util
import json
import math
import resource
import subprocess
import sys
import time
from pathlib import Path
from types import ModuleType
from typing import Any

# numpy, onnxruntime, MLX и модели есть только в окружении расшифровки: импорт по имени, типы — Any.
np: Any = importlib.import_module("numpy")

CORE = Path(__file__).resolve().parent.parent / "core"
MODELS = ("gigaam", "gigaam-multi", "parakeet")
FETCHED = (*MODELS, "tinyasr")  # веса, которые качает `fetch`
DECODE_TIMEOUT = 3 * 3600.0


def rules(name: str = "local_asr") -> ModuleType:
    """`core/<name>.py` по пути (в этом окружении пакета нет)."""
    path = CORE / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"mt_{name}", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"нет файла правил {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod  # dataclass ищет модуль по имени
    spec.loader.exec_module(mod)
    return mod


class Progress:
    """Ход в файл строками JSON: служба читает новые строки, пока процесс идёт."""

    def __init__(self, path: Path | None) -> None:
        self._path = path

    def say(self, fraction: float | None, label: str) -> None:
        if self._path is None:
            return
        with self._path.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"progress": fraction, "label": label}, ensure_ascii=False) + "\n")


def decode(audio: Path, rate: int) -> Any:
    """Звук → float32 моно `rate` Гц (ffmpeg в stdout)."""
    cmd = ["ffmpeg", "-nostdin", "-v", "error", "-i", str(audio), "-f", "f32le", "-ac", "1", "-ar", str(rate), "-"]
    done = subprocess.run(cmd, capture_output=True, check=False, timeout=DECODE_TIMEOUT)
    if done.returncode != 0:
        tail = (done.stderr.decode("utf-8", "replace").strip().splitlines() or ["?"])[-1]
        raise RuntimeError(f"ffmpeg не декодировал звук: {tail[:300]}")
    return np.frombuffer(done.stdout, dtype=np.float32)


def vad_probs(samples: Any, model: Path, sha: str, r: ModuleType) -> list[float]:
    """Вероятность речи на каждое окно `r.FRAME` (Silero VAD v6, ONNX на CPU)."""
    digest = hashlib.sha256(model.read_bytes()).hexdigest()
    if digest != sha:
        raise RuntimeError(f"детектор речи {model.name}: sha256 {digest[:12]}… не совпал с ожидаемым")
    ort = importlib.import_module("onnxruntime")
    opts = ort.SessionOptions()
    opts.intra_op_num_threads = 1  # детектор лёгкий: один поток, модель расшифровки — остальное
    session = ort.InferenceSession(str(model), sess_options=opts, providers=["CPUExecutionProvider"])
    frame, ctx = int(r.FRAME), int(r.CONTEXT)
    state = np.zeros((2, 1, 128), dtype=np.float32)
    past = np.zeros(ctx, dtype=np.float32)
    sr = np.array(int(r.RATE), dtype=np.int64)
    probs: list[float] = []
    for i in range(0, len(samples), frame):
        chunk = np.zeros(frame, dtype=np.float32)
        piece = samples[i : i + frame]
        chunk[: len(piece)] = piece
        out, state = session.run(None, {"input": np.concatenate([past, chunk])[None, :], "state": state, "sr": sr})
        probs.append(float(out[0][0]))
        past = chunk[-ctx:]
    return probs


class Parakeet:
    """Parakeet TDT v3 на MLX: время каждого токена (начало и конец)."""

    def __init__(self, folder: Path, hotwords: list[str] | None = None) -> None:
        self.mx = importlib.import_module("mlx.core")
        # кэш буферов MLX выключен: с ним пик на куске 120 с — 5,4 ГБ вместо 3 (замер 25.12.2026), на 60 с — 3,1
        self.mx.set_cache_limit(0)
        parakeet = importlib.import_module("parakeet_mlx")
        self.audio = importlib.import_module("parakeet_mlx.audio")
        self.align = importlib.import_module("parakeet_mlx.alignment")
        self.r = rules()
        # папка снимка: config.json и model.safetensors; веса from_pretrained сам приводит к bf16
        self.model = parakeet.from_pretrained(str(folder))
        self.hotwords = len(hotwords or [])
        self.greedy: Any = parakeet.DecodingConfig()  # жадный поиск
        self.config: Any = self.greedy  # со словарём — лучевой поиск с бустером
        if hotwords:
            boost = importlib.import_module("parakeet_mlx.boost")
            weights = {w.lower(): float(self.r.HOTWORD_BOOST) for w in hotwords}
            # бустер видит символы токенов в нижнем регистре (`prebind`) и токены словаря модели (`lift`)
            booster = boost.lift(boost.prebind(str.lower, boost.words(weights, boundary=True)), self.model.vocabulary)
            self.config = parakeet.DecodingConfig(decoding=parakeet.Beam(beam_size=self.r.BEAM_SIZE, booster=booster))

    def tokens(self, samples: Any, rate: int, *, boost: bool = True) -> list[tuple[str, float, float, float]]:
        """`boost=False` — жадный поиск без словаря. Кусок не длиннее предела — один проход; длиннее — окнами с
        перекрытием, склейка как в
        `parakeet_mlx` `transcribe(chunk_duration=…)` (сам он берёт только файл)."""
        size = int(self.r.CHUNK_SECONDS["parakeet"] * rate)
        seconds = float(self.r.OVERLAP_SECONDS["parakeet"])
        got: list[Any] = []
        for a, b in self.r.windows(len(samples), size, int(seconds * rate)):
            mel = self.audio.get_logmel(self.mx.array(samples[a:b]), self.model.preprocessor_config)
            new: list[Any] = list(
                self.model.generate(mel, decoding_config=self.config if boost else self.greedy)[0].tokens
            )
            for t in new:
                t.start += a / rate
                t.end = t.start + t.duration
            got = self.merge(got, new, seconds) if got else new
            self.mx.clear_cache()
        return [(str(t.text), float(t.start), float(t.end), float(getattr(t, "confidence", 1.0))) for t in got]

    def merge(self, left: list[Any], right: list[Any], overlap: float) -> list[Any]:
        try:
            return list(self.align.merge_longest_contiguous(left, right, overlap_duration=overlap))
        except RuntimeError:  # общий отрезок токенов слишком короткий
            return list(self.align.merge_longest_common_subsequence(left, right, overlap_duration=overlap))

    def peak(self) -> int:
        return int(self.mx.get_peak_memory())


class GigaAM:
    """GigaAM v4 или Multilingual v2 (end-to-end RNN-T, с пунктуацией) через onnx-asr: только начало токена, конец —
    начало следующего."""

    def __init__(self, folder: Path, model: str = "gigaam", lang: str = "ru") -> None:
        self.r = rules()
        if not self.r.speaks(model, lang):
            raise RuntimeError(f"модель {model} знает только {', '.join(sorted(self.r.MODEL_LANGS[model]))}, а язык "
                               f"задания {lang}")  # fmt: skip
        onnx_asr = importlib.import_module("onnx_asr")
        # папка есть — onnx-asr работает без сети и берёт из неё файлы fp32 (без int8-копий)
        loaded = onnx_asr.load_model(self.r.ONNX_NAMES[model], str(folder), providers=["CPUExecutionProvider"])
        self.model = loaded.with_timestamps()
        self.opts: dict[str, str] = {}
        if model not in self.r.MODEL_LANGS:  # Multilingual: язык задания — подсказка модели
            config = json.loads((folder / "config.json").read_text(encoding="utf-8"))
            self.opts["language"] = lang if lang in config.get("language_slots", {}) else "auto"
        self.hotwords = 0  # терминов onnx-asr не знает

    def tokens(self, samples: Any, rate: int) -> list[tuple[str, float, float, float]]:
        res: Any = self.model.recognize(samples, sample_rate=rate, **self.opts)
        raw_tokens: list[Any] = list(res.tokens or [])
        raw_starts: list[Any] = list(res.timestamps or [])
        texts = [str(t) for t in raw_tokens]
        starts = [float(t) for t in raw_starts]
        ends = self.r.ends_from_starts(starts, len(samples) / rate)
        logs: list[Any] = list(getattr(res, "logprobs", None) or [])
        conf = [math.exp(min(0.0, float(x))) for x in logs] if len(logs) == len(texts) else [1.0] * len(texts)
        return list(zip(texts, starts, ends, conf, strict=False))

    def peak(self) -> int:
        return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss  # байт на macOS


def load(model: str, folder: Path, hotwords: list[str] | None = None, lang: str = "ru") -> Parakeet | GigaAM:
    if not folder.is_dir():
        raise RuntimeError(f"нет папки модели {folder}: запустите media-transcribe setup")
    if model == "parakeet":
        return Parakeet(folder, hotwords)
    if model in ("gigaam", "gigaam-multi"):
        return GigaAM(folder, model, lang)
    raise RuntimeError(f"неизвестная модель {model}")


def selective(engine: Parakeet, piece: Any, rate: int, hotwords: list[str], r: ModuleType) -> tuple[list[Any], float]:
    """Кусок без словаря, затем со словарём — только отрезки, где по звучанию мог прозвучать термин
    (`core/terms.py`): слова (время от начала куска) и сколько секунд расшифровано повторно."""
    t = rules("terms")
    words = r.words(engine.tokens(piece, rate, boost=False))
    redone = 0.0
    for start, end, a, b in t.redo_windows(words, hotwords):
        clip = piece[int(start * rate) : int(end * rate)]
        if len(clip):
            words = t.splice(words, r.words(engine.tokens(clip, rate), start), a, b)
            redone += len(clip) / rate
    return words, redone


def shift(words: list[dict[str, Any]], offset: float) -> list[dict[str, Any]]:
    return [{**w, "s": round(w["s"] + offset, 3), "e": round(w["e"] + offset, 3)} for w in words]


def transcribe(args: argparse.Namespace) -> None:
    r = rules()
    say = Progress(Path(args.progress) if args.progress else None)
    rate = int(r.RATE)
    t0 = time.monotonic()
    say.say(None, "Готовлю звук для модели")
    samples = decode(Path(args.audio), rate)
    say.say(None, "Ищу речь в записи")
    spans = r.speech_spans(vad_probs(samples, Path(args.vad), args.vad_sha, r), len(samples))
    plan: list[tuple[float, float]] = r.pieces(
        spans, float(r.CHUNK_SECONDS[args.model]), split=not r.OVERLAP_SECONDS[args.model]
    )
    speech = sum(e - s for s, e in plan) or 1.0
    say.say(0.0, "Загружаю модель")
    t1 = time.monotonic()
    engine = load(args.model, Path(args.model_dir), args.hotword, args.lang)
    loaded = time.monotonic() - t1
    words: list[dict[str, Any]] = []
    done = 0.0
    redone = 0.0
    for n, (s, e) in enumerate(plan, start=1):
        say.say(done / speech, f"Расшифровываю на Mac: кусок {n} из {len(plan)}")
        piece = samples[int(s * rate) : int(e * rate)]
        if len(piece):
            if isinstance(engine, Parakeet) and engine.hotwords and not args.hotword_everywhere:
                got, again = selective(engine, piece, rate, args.hotword, r)
                words += shift(got, s)
                redone += again
            else:
                words += r.words(engine.tokens(piece, rate), s)
        done += e - s
    out = Path(args.out)
    part = out.with_name(out.name + ".part")
    part.write_text(
        json.dumps(
            {
                "model": args.model,
                "words": r.ordered(words),
                "pieces": len(plan),
                "speech_seconds": round(sum(e - s for s, e in spans), 3),
                "duration": round(len(samples) / rate, 3),
                "load_seconds": round(loaded, 3),
                "wall_seconds": round(time.monotonic() - t0, 3),
                "peak_bytes": engine.peak(),
                "hotwords": engine.hotwords,
                "redone_seconds": round(redone, 3),
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    part.replace(out)
    say.say(1.0, "Расшифровка на Mac готова")


def prepare(args: argparse.Namespace) -> None:
    """Проверить модель: короткий кусок тишины проходит через неё."""
    engine = load(args.model, Path(args.model_dir))
    engine.tokens(np.zeros(16000, dtype=np.float32), 16000)
    print(json.dumps({"model": args.model, "dir": args.model_dir, "ok": True}))


def fetch(args: argparse.Namespace) -> None:
    """Веса закреплённой ревизии в общий кэш (`HF_HUB_CACHE`): есть целиком — ничего не качает."""
    hub = importlib.import_module("huggingface_hub")
    errors = importlib.import_module("huggingface_hub.errors")
    r = rules()
    repo, revision = r.MODEL_REPOS[args.model]
    files = sorted(args.file or r.MODEL_FILES[args.model])
    if not args.force:
        try:
            path = hub.snapshot_download(repo, revision=revision, allow_patterns=files, local_files_only=True)
            if all((Path(path) / f).is_file() for f in files):
                print(json.dumps({"model": args.model, "dir": str(path), "downloaded": False}))
                return
        except errors.LocalEntryNotFoundError:
            pass
    path = hub.snapshot_download(repo, revision=revision, allow_patterns=files, force_download=args.force)
    print(json.dumps({"model": args.model, "dir": str(path), "downloaded": True}))


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="asr_worker")
    sub = p.add_subparsers(dest="cmd", required=True)
    get = sub.add_parser("fetch")
    get.add_argument("--model", choices=FETCHED, required=True)
    get.add_argument("--file", action="append", default=[])
    get.add_argument("--force", action="store_true")
    prep = sub.add_parser("prepare")
    prep.add_argument("--model", choices=MODELS, required=True)
    prep.add_argument("--model-dir", required=True)
    tr = sub.add_parser("transcribe")
    tr.add_argument("--model", choices=MODELS, required=True)
    tr.add_argument("--model-dir", required=True)
    tr.add_argument("--audio", required=True)
    tr.add_argument("--out", required=True)
    tr.add_argument("--progress")
    tr.add_argument("--vad", required=True)
    tr.add_argument("--vad-sha", required=True)
    tr.add_argument("--lang", default="ru")
    tr.add_argument("--hotword", action="append", default=[])
    tr.add_argument("--hotword-everywhere", action="store_true")  # словарь на всей записи: для замеров
    args = p.parse_args(argv)
    try:
        {"fetch": fetch, "prepare": prepare, "transcribe": transcribe}[args.cmd](args)
    except MemoryError:
        print("расшифровка на Mac: не хватило памяти", file=sys.stderr)
        return 3
    except Exception as exc:  # итог для службы — одна строка причины, код 1
        print(f"расшифровка на Mac: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
