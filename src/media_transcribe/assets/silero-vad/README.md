# Silero VAD v6.3

Детектор речи для расшифровки на Mac (`adapters/asr_worker.py`, ADR 0009): по нему запись режется по паузам, и
тишина не попадает в модель.

- Файл `silero_vad.onnx` — без изменений из официального репозитория
  [snakers4/silero-vad](https://github.com/snakers4/silero-vad), тег `v6.3`, путь `src/silero_vad/data/silero_vad.onnx`.
- sha256 `f6f4407b41e05e277e7f5cfd9b9ae957b1dfe763c6076a934734c0b448e09b31` — процесс расшифровки сверяет его перед
  загрузкой (`adapters/local_asr.py`, `VAD_SHA256`).
- Лицензия MIT, текст — `LICENSE` рядом (Copyright (c) 2020-present Silero Team).
