FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DOWNLOAD_DIR=/app/downloaded_leaflets

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends cron tzdata \
    && ln -snf /usr/share/zoneinfo/Europe/Warsaw /etc/localtime \
    && echo Europe/Warsaw > /etc/timezone \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .
COPY docker/scraper.cron /etc/cron.d/scraper
RUN chmod +x /app/scripts/run_scraper.sh /app/scripts/start_cron.sh \
    && chmod 0644 /etc/cron.d/scraper

EXPOSE 8000
CMD ["uvicorn", "api:app", "--host", "0.0.0.0", "--port", "8000"]
