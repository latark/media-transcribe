"""Форматы yt-dlp, которые берёт служба (`fetchers.fetch_command`)."""

# mp4 до 720p (кадры всё равно 1280 px)
VIDEO_FORMAT = "bv*[height<=720][ext=mp4]+ba[ext=m4a]/b[height<=720][ext=mp4]/b[ext=mp4]/b"
AUDIO_FORMAT = "ba[ext=m4a]/ba"  # только звук: кадры не нужны и исходник не хранится
