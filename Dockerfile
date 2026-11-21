FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
# exec: uvicorn становится главным процессом контейнера и получает сигнал остановки напрямую.
# --no-access-log: каждый запрос уже пишет в лог RequestContextMiddleware, в JSON.
CMD ["sh", "-c", "alembic upgrade head && exec uvicorn api:app --host 0.0.0.0 --port 8000 --no-access-log"]
