FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TELETHON_SESSION=/var/lib/refit/refit_session

WORKDIR /app

RUN groupadd --system refit \
    && useradd --system --gid refit --create-home refit \
    && install -d -o refit -g refit -m 0700 /var/lib/refit

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY refit/ ./refit/

USER refit
STOPSIGNAL SIGINT
CMD ["python", "-m", "refit"]
