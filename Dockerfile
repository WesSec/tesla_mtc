FROM python:3.15-slim

LABEL org.opencontainers.image.title="tesla_mtc" \
      org.opencontainers.image.description="Submit Tesla Supercharger sessions to MultiTankCard (MTC) for reimbursement" \
      org.opencontainers.image.source="https://github.com/WesSec/tesla_mtc" \
      org.opencontainers.image.licenses="MIT"

ENV PYTHONUNBUFFERED=1 \
    TZ=Europe/Amsterdam

# poppler-utils converts Tesla's invoice PDFs; tzdata gives the web runner local times
RUN apt-get update \
 && apt-get install -y --no-install-recommends poppler-utils tzdata \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# data/ holds the newest Tesla refresh token; a named volume mounted here inherits this owner
RUN useradd --create-home --uid 1000 tesla_mtc \
 && install -d -o tesla_mtc -g tesla_mtc -m 700 data
USER tesla_mtc

EXPOSE 8080
# Shown as healthy/unhealthy in Docker and Synology Container Manager (checks the web interface)
HEALTHCHECK --interval=60s --timeout=10s --start-period=20s --retries=3 \
  CMD ["python", "web/healthcheck.py"]
# Web interface by default; run once without it with: docker compose run --rm tesla_mtc python main.py
CMD ["python", "-u", "web/runner.py"]
