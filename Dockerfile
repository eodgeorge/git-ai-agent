# syntax=docker/dockerfile:1
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016 AS dependencies
COPY --from=ghcr.io/astral-sh/uv:0.13.10@sha256:a3ea1357342c1a4bf9a0c53a3deb1b55379aefa037338d8113d5771efa01774f /uv /usr/local/bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project

FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 reviewer \
    && useradd --uid 10001 --gid 10001 --no-create-home --home-dir /nonexistent reviewer
WORKDIR /app
COPY --from=dependencies /app/.venv /app/.venv
COPY git_agent/__init__.py git_agent/agent.py /app/git_agent/
COPY src/acceptance_session.py src/fingerprint.py src/git_tools.py src/publication_repo.py src/security.py /app/src/
COPY src/cloud_review.py src/github_review.py src/runtime_values.py src/hosted_model.py src/hosted_diagnostics.py /app/src/
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    OTEL_SDK_DISABLED=true OTEL_TRACES_EXPORTER=none OTEL_METRICS_EXPORTER=none OTEL_LOGS_EXPORTER=none
USER 10001:10001
EXPOSE 8080
CMD ["/app/.venv/bin/python", "-m", "uvicorn", "src.cloud_review:app", "--host", "0.0.0.0", "--port", "8080", "--no-access-log", "--no-proxy-headers", "--limit-concurrency", "4"]
