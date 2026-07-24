# Fast production rebuild for Python/frontend changes that do not alter dependencies.
# Use the currently verified full image as BASE_IMAGE; run a full api.Dockerfile build
# whenever backend/requirements.txt or .nintendo/package-lock.json changes.
ARG BASE_IMAGE=ai-news-api:k3s-ha-base
FROM ${BASE_IMAGE}

COPY --chown=10001:10001 backend /app/backend
COPY --chown=10001:10001 frontend /app/frontend
