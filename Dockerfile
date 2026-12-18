FROM python:3.12-slim
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
# poppler-utils: pdftotext fallback for the attachment PDF pre-parser (scanner/pdf_traps.py)
RUN apt-get update && apt-get install -y --no-install-recommends poppler-utils \
    && rm -rf /var/lib/apt/lists/*
COPY requirements.txt requirements-postgres.txt ./
RUN pip install -r requirements-postgres.txt
COPY scanner ./scanner
COPY config ./config
RUN useradd -m scanner && mkdir -p /app/data && chown scanner /app/data
USER scanner
EXPOSE 8000
# default: the API. The worker service overrides the command.
CMD ["python", "-m", "scanner", "serve", "--host", "0.0.0.0", "--port", "8000"]
