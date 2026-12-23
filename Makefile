install:
	python -m pip install -e ".[dev]"
test:
	python -m pytest
lint:
	ruff check .
	mypy app
run:
	uvicorn app.main:app --reload --no-access-log
worker:
	arq app.workers.jobs.WorkerSettings
up:
	docker compose up --build -d
