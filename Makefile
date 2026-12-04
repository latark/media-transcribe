.PHONY: check py swift
check: py swift
py:
	uv run ruff format --check .
	uv run ruff check .
	uv run pyright
	uv run lint-imports
	uv run pytest -q
swift:
	@if [ -f app/Package.swift ]; then cd app && swift format lint --strict -r Sources Tests && swift build && swift test; fi
