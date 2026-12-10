.PHONY: check py swift swift-bundle docs bootstrap
check: py swift
py:
	uv run ruff format --check .
	uv run ruff check .
	uv run pyright
	uv run lint-imports
	uv run pytest -q --cov=media_transcribe --cov-report=term:skip-covered --cov-fail-under=88
swift:
	@if [ -f app/Package.swift ]; then cd app && swift format lint --strict -r Sources Tests && swift build && swift test; fi
# Сборка .app в app/build и проверка подписи (в CI пока не входит: собирает release, около минуты).
# CFBundleVersion — `git rev-list --count HEAD`; подпись — сертификат «media-transcribe dev» или ad-hoc (app/README.md, «Подпись»).
swift-bundle:
	app/scripts/bundle.sh
	codesign --verify --deep --strict --verbose=2 app/build/MediaTranscribeBar.app
# Справка по командам docs/reference/cli.md — из argparse; tests/test_docs.py падает, если файл разошёлся с парсером.
docs:
	uv run python tools/gen-cli-ref.py
# Установка на этот Mac одной командой (шаги и «не ок» — в шапке tools/bootstrap.sh). Без приложения: make bootstrap ARGS=--no-app
bootstrap:
	tools/bootstrap.sh $(ARGS)
