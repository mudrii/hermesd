FROM python:3.11-slim@sha256:9534e5a8e315485d4061ed659af0fd78a284c015f9b73661b41d6bab25604534 AS base

LABEL maintainer="Nous Research"
LABEL description="TUI monitoring dashboard for Hermes AI agent"

RUN apt-get update \
    && apt-get install --yes --no-install-recommends git \
    && git config --system safe.directory '*' \
    && rm -rf /var/lib/apt/lists/*

RUN groupadd --gid 1000 hermesd \
    && useradd --uid 1000 --gid hermesd --create-home hermesd

WORKDIR /app
ENV UV_NO_CACHE=1

COPY pyproject.toml uv.lock README.md LICENSE ./
RUN pip install --no-cache-dir pip==26.2.1 uv==0.12.10 \
    && uv sync --locked --no-dev --no-install-project

COPY hermesd/ hermesd/
RUN uv sync --locked --no-dev --no-editable \
    && chmod -R a+rX /app/.venv

USER hermesd

# Mount ~/.hermes as a volume at runtime:
#   docker run -it -v ~/.hermes:/home/hermesd/.hermes:ro hermesd
ENV HERMES_HOME=/home/hermesd/.hermes
ENV PATH="/app/.venv/bin:$PATH"

ENTRYPOINT ["hermesd"]
