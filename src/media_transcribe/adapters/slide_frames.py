"""Кадры слайдов из видео: `python slide_frames.py <видео> <папка>`.

Перенесено из expert-corpus/legacy-pipeline/slides.py.

Кадр каждые 2 с → смена слайда по средней разнице уменьшенных ч/б кадров → `slide_NNN.jpg` и `_times.tsv`
(имя кадра, секунда, ЧЧ:ММ:СС). В stdout — число слайдов. Запускается отдельным процессом интерпретатора
пакета (`make_slides`): Pillow и numpy — в зависимостях пакета.
"""

import shutil
import subprocess
import sys
from pathlib import Path

import numpy as np
from numpy.typing import NDArray
from PIL import Image

THRESH = 7.0  # порог средней абс. разницы пикселей (0..255)
FFMPEG_TIMEOUT = 6 * 3600  # предел на весь ffmpeg; снаружи тот же предел у `make_slides`, группа убивается целиком
STEP = 2  # сек между кадрами выборки (fps=1/2 ниже)


def sig(p: Path | str) -> NDArray[np.float32]:
    # уменьшённое ч/б для сравнения: движение говорящей головы даёт малую разницу,
    # смена слайда — большую
    return np.asarray(Image.open(p).convert("L").resize((96, 54)), dtype=np.float32)


def main(video: str, outdir: str) -> int:
    out = Path(outdir)
    tmp = out / "_tmp"
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True, exist_ok=True)

    # Кадр каждые 2 сек, 1280px (читаемо для OCR). Периодическая выборка гарантирует,
    # что ни один слайд (показанный >2 сек) не пропущен — в отличие от scene-detection.
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-y",
            "-i",
            video,
            "-vf",
            "fps=1/2,scale=1280:-1",
            "-q:v",
            "4",
            str(tmp / "s_%05d.jpg"),
        ],
        stdin=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        check=False,
        timeout=FFMPEG_TIMEOUT,
    )
    frames = sorted(tmp.glob("s_*.jpg"))

    last: NDArray[np.float32] | None = None
    n = 0
    times: list[tuple[int, int]] = []  # (номер слайда, секунда появления в видео)
    for i, f in enumerate(frames):
        s = sig(f)
        if last is None or float(np.mean(np.abs(s - last))) > THRESH:
            n += 1
            shutil.copy(f, out / f"slide_{n:03d}.jpg")
            times.append((n, i * STEP))
            last = s

    # таймкоды: номер слайда -> момент в видео (для slides.tsv и навигации по записи)
    with (out / "_times.tsv").open("w", encoding="utf-8") as fh:
        fh.writelines(
            f"slide_{num:03d}.jpg\t{sec}\t{sec // 3600:02d}:{sec % 3600 // 60:02d}:{sec % 60:02d}\n"
            for num, sec in times
        )

    shutil.rmtree(tmp, ignore_errors=True)
    print(n)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1], sys.argv[2]))
