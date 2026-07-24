# Fast production rebuild for frontend-only changes.
# The base image must be the currently verified full application image.
ARG BASE_IMAGE=ai-news-api:k3s-ha-base
FROM ${BASE_IMAGE}

COPY --chown=10001:10001 frontend /app/frontend
