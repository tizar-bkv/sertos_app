# Официальный образ от Playwright: Python + Chromium + все системные
# зависимости уже подобраны и протестированы под эту версию — это снимает
# проблему несовместимости apt-пакетов, которая была на python:3.11-slim
# (тот сейчас тянет Debian trixie, для которого Playwright ещё не готов).
FROM mcr.microsoft.com/playwright/python:v1.47.0-jammy

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app

# Обход корпоративного SSL-прокси: отключаем проверку сертификата для pip
# (не самый безопасный вариант, но рабочий, пока нет корректного root CA)
ENV PIP_TRUSTED_HOST="pypi.org files.pythonhosted.org pypi.python.org"

COPY requirements.txt .
RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir --trusted-host pypi.org --trusted-host files.pythonhosted.org --trusted-host pypi.python.org -r requirements.txt

# браузер Chromium в этом образе уже стоит с нужными системными либами,
# но на всякий случай убеждаемся, что версия под playwright==1.47.0 на месте
RUN playwright install chromium

COPY app ./app
COPY import_legacy.py .

# сюда будет примонтирован volume с базой данных и логами
RUN mkdir -p /app/data /app/logs

EXPOSE 8000

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]