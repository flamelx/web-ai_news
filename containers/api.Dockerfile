# syntax=docker/dockerfile:1.7

FROM node:22-bookworm-slim@sha256:6c74791e557ce11fc957704f6d4fe134a7bc8d6f5ca4403205b2966bd488f6b3 AS nintendo-deps
WORKDIR /build/.nintendo
COPY .nintendo/package.json .nintendo/package-lock.json ./
RUN npm ci --omit=dev && npm cache clean --force

FROM python:3.12-slim-bookworm@sha256:d50fb7611f86d04a3b0471b46d7557818d88983fc3136726336b2a4c657aa30b AS runtime

ARG PIP_INDEX_URL=https://pypi.org/simple

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH=/opt/venv/bin:$PATH \
    PORT=8000 \
    FRONTEND_DIR=/app/frontend \
    DATABASE_URL=sqlite:////app/state/ai_news.db \
    NINTENDO_DATA_DIR=/app/state/nintendo

RUN python -m venv /opt/venv

COPY --from=nintendo-deps /usr/local/bin/node /usr/local/bin/node
COPY backend/requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir --requirement /tmp/requirements.txt \
    && rm /tmp/requirements.txt

WORKDIR /app
COPY backend ./backend
COPY frontend ./frontend
COPY --from=nintendo-deps /build/.nintendo/node_modules ./.nintendo/node_modules

RUN groupadd --gid 10001 app \
    && useradd --uid 10001 --gid app --home-dir /app --no-create-home app \
    && mkdir -p /app/state/nintendo \
    && chown -R app:app /app /opt/venv

USER 10001:10001
WORKDIR /app/backend
EXPOSE 8000

CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000", "--timeout-graceful-shutdown", "45"]
