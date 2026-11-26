FROM python:3.12-slim
WORKDIR /app
# Tesseract нужен worker (резервный OCR и определение ориентации): языки rus, kaz, eng и osd.
# Образ общий для api, bot и worker, лишние ~60 МБ api не мешают.
RUN apt-get update \
    && apt-get install -y --no-install-recommends tesseract-ocr tesseract-ocr-rus tesseract-ocr-kaz tesseract-ocr-eng tesseract-ocr-osd \
    && rm -rf /var/lib/apt/lists/*
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
# exec: uvicorn становится главным процессом контейнера и получает сигнал остановки напрямую.
# --no-access-log: каждый запрос уже пишет в лог RequestContextMiddleware, в JSON.
# --no-proxy-headers: адрес клиента берётся из соединения, заголовку X-Forwarded-For приложение
# верит само и только от адресов из TRUSTED_PROXIES.
CMD ["sh", "-c", "alembic upgrade head && exec uvicorn api:app --host 0.0.0.0 --port 8000 --no-access-log --no-proxy-headers"]
