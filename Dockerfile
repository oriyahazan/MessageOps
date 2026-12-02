FROM python:3.12-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

COPY requirements.txt .

RUN pip install --no-cache-dir -r requirements.txt

RUN groupadd --gid 10001 messageops && \
    useradd --uid 10001 --gid 10001 \
    --no-create-home --shell /usr/sbin/nologin messageops

COPY app/ ./app/
COPY alembic/ ./alembic/
COPY alembic.ini .

USER 10001:10001

EXPOSE 8000

CMD ["python", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
