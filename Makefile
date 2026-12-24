SHELL := /bin/bash

.PHONY: setup test lint fmt type-check docker-up docker-down docker-restart docker-reset create-user run db-tunnel db-tunnel-stop

run:
	docker compose up -d --build backend

setup:
	uv sync
	uv run pre-commit install

test:
	uv run coverage run -m pytest
	uv run coverage report

lint:
	uv run ruff check .

fmt:
	uv run ruff format .

type-check:
	uv run mypy apps/

# Bring up db + migrate (idempotent — safe to run repeatedly, does not touch existing data)
docker-up:
	docker compose up -d

# Stop containers WITHOUT deleting the database volume — your data survives this
docker-down:
	docker compose down

# Restart containers WITHOUT deleting the database volume — your data survives this
docker-restart:
	docker compose down
	docker compose up -d

# DESTRUCTIVE: wipes the database volume entirely and starts fresh. Requires typing "yes" to confirm.
docker-reset:
	@echo "This will PERMANENTLY DELETE all local database data."
	@read -p "Type 'yes' to continue: " confirm && [ "$$confirm" = "yes" ] || (echo "Aborted."; exit 1)
	docker compose down -v
	docker compose up -d

# Open the app database to DBeaver on localhost:5434 (this computer only). Needs the app running.
db-tunnel:
	@docker rm -f mini-erp-db-tunnel >/dev/null 2>&1 || true
	docker run -d --name mini-erp-db-tunnel --network mini-erp-backend_default -p 127.0.0.1:5434:5432 alpine/socat tcp-listen:5432,fork,reuseaddr tcp-connect:db:5432

db-tunnel-stop:
	docker rm -f mini-erp-db-tunnel

# example -> make create-user username=albert role=finance password=secret123 company=Acme
create-user:
	@test -n "$(username)" || (echo "Usage: make create-user username=<name>"; exit 1)
	uv run python scripts/create_user.py --username $(username) $(if $(role),--role $(role),) $(if $(password),--password $(password),) $(if $(company),--company $(company),)
