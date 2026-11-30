# Образ приложения ShapeDrift для контейнерного запуска (глава 6 методички).
#
# Сборка: podman-compose up -d --build   (или podman build -t shapedrift-web .)
# Имя файла — Containerfile: Podman подхватывает его без флагов. У Docker это
# не имя по умолчанию, поэтому при сборке через шим нужен `-f Containerfile`.
#
# Секреты в образ не попадают: .env исключён через .dockerignore, а переменные
# окружения (DATABASE_URL, SECRET_KEY, COOKIE_SECURE) передаются из compose.yaml.
FROM docker.io/library/python:3.15-slim

# Не писать .pyc в контейнер и сразу видеть логи uvicorn в podman logs.
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

# Зависимости отдельным слоем: правка кода не переустанавливает пакеты.
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# Код приложения (backend/, frontend/, database/, scripts/).
COPY . .

EXPOSE 8000

# Слушаем 0.0.0.0, иначе порт 8000 не виден снаружи контейнера.
CMD ["uvicorn", "backend.main:app", "--host", "0.0.0.0", "--port", "8000"]
