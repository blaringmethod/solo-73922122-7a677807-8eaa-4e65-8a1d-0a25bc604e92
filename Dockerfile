FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    DB_PATH=/data/pairs.db

WORKDIR /app

# Install dependencies first so the application layer can be cached.
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY app /app/app

# SQLite data lives on the mounted volume.
RUN mkdir -p /data

EXPOSE 8000

# One worker: the Store serialises writes with a process lock and
# BEGIN IMMEDIATE transactions (see app/store.py module docstring).
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
