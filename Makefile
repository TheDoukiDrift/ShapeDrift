# Makefile проекта ShapeDrift — повседневные задачи в одну команду.
# Список целей с описаниями: make help

.DEFAULT_GOAL := help

PYTHON   ?= .venv/bin/python
PIP      ?= .venv/bin/pip
UVICORN  ?= .venv/bin/uvicorn
COMPOSE  ?= podman-compose
HOST     ?= 127.0.0.1
PORT     ?= 8000

.PHONY: help venv install env assets db db-create run dev test test-db shell \
        compose-up compose-schema compose-down compose-logs clean check

help: ## Показать список целей
	@printf '\nShapeDrift — учебный магазин 3D-печати\n\n'
	@printf 'Цели:\n'
	@awk 'BEGIN {FS = ":.*## "} /^[a-zA-Z0-9_-]+:.*## / {printf "  \033[36m%-14s\033[0m %s\n", $$1, $$2}' $(MAKEFILE_LIST)
	@printf '\nПеременные: HOST=%s PORT=%s\n' "$(HOST)" "$(PORT)"
	@printf 'Пример: make run PORT=8010\n\n'

venv: ## Создать .venv через nix shell python315 (идемпотентно)
	@if [ -x "$(PYTHON)" ]; then \
		echo "venv уже есть: $(PYTHON)"; \
	else \
		echo "Создаю .venv через nix shell nixpkgs#python315..."; \
		nix shell nixpkgs#python315 --command python3 -m venv .venv; \
	fi

install: venv ## Установить зависимости из requirements.txt
	$(PIP) install -r requirements.txt

env: ## Создать .env из .env.example, если его ещё нет
	@if [ -f .env ]; then \
		echo ".env уже существует — не трогаю"; \
	else \
		cp .env.example .env; \
		echo "Создан .env из .env.example"; \
	fi

assets: ## Собрать Tailwind CSS (scripts/build_assets.py)
	$(PYTHON) scripts/build_assets.py

db: ## Применить схему к базе из .env (база должна быть запущена)
	@test -f .env || { echo "Нет .env: сначала выполните make env"; exit 1; }
	$(PYTHON) scripts/init_db.py

db-create: ## Создать базу и применить схему (--create-db)
	@test -f .env || { echo "Нет .env: сначала выполните make env"; exit 1; }
	$(PYTHON) scripts/init_db.py --create-db

run: assets ## Запустить приложение (HOST/PORT можно переопределить)
	$(UVICORN) backend.main:app --host $(HOST) --port $(PORT)

dev: assets ## Запустить приложение с авто-перезагрузкой
	$(UVICORN) backend.main:app --host $(HOST) --port $(PORT) --reload

test: ## Запустить тесты (pytest -q)
	$(PYTHON) -m pytest -q

test-db: db ## Прогнать тесты при подготовленной базе из .env
	$(PYTHON) -m pytest -q

shell: ## Открыть оболочку с python315, postgresql_18 и redis
	nix-shell shell.nix

# podman-compose не пересоздаёт web после пересборки образа с тем же тегом.
compose-up: ## Поднять web, db и pgAdmin и применить схему
	$(COMPOSE) up -d --build
	$(COMPOSE) up -d --force-recreate --no-build web
	$(COMPOSE) exec -T db sh -c 'until pg_isready -U postgres -d shapedrift >/dev/null 2>&1; do sleep 1; done'
	$(COMPOSE) exec -T web python scripts/init_db.py

compose-schema: ## Применить схему к уже запущенной базе
	$(COMPOSE) exec -T web python scripts/init_db.py

compose-down: ## Остановить контейнеры (тома сохраняются)
	$(COMPOSE) down

compose-logs: ## Смотреть логи контейнеров
	$(COMPOSE) logs -f

clean: ## Удалить кэши Python (__pycache__, .pytest_cache, *.pyc)
	find . \( -path ./.venv -o -path ./.git \) -prune -o -type d -name __pycache__ -prune -exec rm -rf {} +
	find . \( -path ./.venv -o -path ./.git \) -prune -o -type f -name '*.pyc' -delete
	rm -rf .pytest_cache

check: assets test ## Собрать ассеты, прогнать тесты и проверить синтаксис
	$(PYTHON) -m py_compile backend/*.py scripts/*.py
