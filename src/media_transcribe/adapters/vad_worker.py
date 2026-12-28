"""Речь на участках записи: Silero VAD в окружении расшифровки (`adapters/speech.py`). Пакет media_transcribe здесь
не импортируется: декодирование и детектор — из соседнего `asr_worker.py`, правила речи — `core/local_asr.py`.

`--audio A --span a:b [--span …] --vad V --vad-sha H --out O` → в `O` JSON `[[начало, конец], …]`: участки речи
внутри заданных, время от начала записи. Ошибка — строка причины в stderr и код 1.
"""

import argparse
import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any


def worker() -> ModuleType:
    spec = importlib.util.spec_from_file_location("mt_asr_worker", Path(__file__).with_name("asr_worker.py"))
    if spec is None or spec.loader is None:
        raise RuntimeError("нет файла asr_worker.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="vad_worker")
    p.add_argument("--audio", required=True)
    p.add_argument("--span", action="append", required=True)
    p.add_argument("--vad", required=True)
    p.add_argument("--vad-sha", required=True)
    p.add_argument("--out", required=True)
    args = p.parse_args(argv)
    try:
        asr = worker()
        r = asr.rules()
        np: Any = asr.np
        rate = int(r.RATE)
        found: list[tuple[float, float]] = []
        for span in args.span:
            start, end = (float(x) for x in span.split(":"))
            # только нужный участок: двухчасовую запись целиком в память не берём
            cmd = ["ffmpeg", "-nostdin", "-v", "error", "-ss", f"{start:.3f}", "-t", f"{end - start:.3f}",
                   "-i", args.audio, "-f", "f32le", "-ac", "1", "-ar", str(rate), "-"]  # fmt: skip
            raw = subprocess.run(cmd, capture_output=True, check=True, timeout=asr.DECODE_TIMEOUT).stdout
            samples = np.frombuffer(raw, dtype=np.float32)
            if len(samples):
                probs = asr.vad_probs(samples, Path(args.vad), args.vad_sha, r)
                found += [(round(start + a, 3), round(start + b, 3)) for a, b in r.speech_spans(probs, len(samples))]
        Path(args.out).write_text(json.dumps(found), encoding="utf-8")
    except Exception as exc:  # итог для службы — одна строка причины, код 1
        print(f"детектор речи: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
