"""Точка входа FastAPI-приложения интернет-магазина ShapeDrift.

Фаза 0 — каркас: объект приложения, шаблоны Jinja2, статика, главная
страница-заглушка, проверка живости /health и страница ошибки 404.

Запуск: ``python -m backend.main`` (или ``uvicorn backend.main:app``).
Бизнес-логики, миграций и работы с таблицами здесь нет — только сборка
приложения и связь URL с шаблонами.
"""

from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.exceptions import HTTPException as StarletteHTTPException

from backend.config import DATABASE_URL, HOST, PORT

BASE_DIR = Path(__file__).resolve().parent.parent
TEMPLATES_DIR = BASE_DIR / "frontend" / "templates"
STATIC_DIR = BASE_DIR / "frontend" / "static"

app = FastAPI(title="ShapeDrift")
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

# /static/css/app.css появится после сборки Tailwind (frontend/static/css).
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/", name="index")
def index(request: Request):
    """Главная страница: заглушка каталога."""
    return templates.TemplateResponse(request, "index.html")


@app.get("/health")
def health():
    """Проверка живости: приложение отвечает и база принимает SELECT 1.

    Любая проблема с подключением (нет DATABASE_URL, недоступный хост,
    неверный пароль, отсутствующий драйвер) — это 503 с коротким JSON,
    а не 500 и не traceback наружу: мониторингу нужен код, а не стектрейс.
    """
    if not DATABASE_URL:
        return JSONResponse(
            {"status": "error", "detail": "DATABASE_URL не задан в .env"},
            status_code=503,
        )

    try:
        # Локальный импорт: приложение поднимается даже без psycopg,
        # а отсутствие драйвера честно отражается в /health как 503.
        import psycopg

        with psycopg.connect(DATABASE_URL, connect_timeout=3) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
                cur.fetchone()
    except Exception as exc:  # noqa: BLE001 — наружу отдаём код, не стектрейс
        return JSONResponse(
            {"status": "error", "detail": f"{type(exc).__name__}: {exc}"},
            status_code=503,
        )

    return {"status": "ok"}


@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(request: Request, exc: StarletteHTTPException):
    """404 — HTML-страница с понятным текстом, остальные HTTP-ошибки — JSON."""
    if exc.status_code == 404:
        return templates.TemplateResponse(
            request,
            "error.html",
            {
                "status_code": 404,
                "message": "Страница не найдена: возможно, ссылка устарела "
                "или в адресе опечатка.",
            },
            status_code=404,
        )
    return JSONResponse(
        {"detail": exc.detail},
        status_code=exc.status_code,
        headers=getattr(exc, "headers", None),
    )


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("backend.main:app", host=HOST, port=PORT, reload=True)
