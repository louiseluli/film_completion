.PHONY: install dev lint format test build-features run serve clean

install:
	pip install -e .

dev:
	pip install -e ".[dev]"
	pre-commit install

lint:
	ruff check .
	ruff format --check .

format:
	ruff check --fix .
	ruff format .

test:
	pytest tests/ -v --tb=short

build-features:
	python pipeline/build_features.py --force

run:
	uvicorn server:app --reload --port 8000

serve: run

clean:
	find . -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null || true
	find . -type f -name "*.pyc" -delete 2>/dev/null || true
	rm -rf .ruff_cache .mypy_cache .pytest_cache *.egg-info dist build
