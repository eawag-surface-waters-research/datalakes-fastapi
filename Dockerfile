ARG PYTHON_IMAGE=python:3.14-slim
ARG RCLONE_IMAGE=rclone/rclone:1.76

# to copy rclone binary from the rclone image
FROM ${RCLONE_IMAGE} AS rclone

# first stage: build the virtual environment with uv
FROM ${PYTHON_IMAGE} AS builder
COPY --from=ghcr.io/astral-sh/uv:latest /uv /bin/
WORKDIR /code
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=0
COPY ./pyproject.toml ./uv.lock /code/
RUN uv sync --locked --no-dev --no-cache

# second stage: copy the virtual environment and run the app
FROM ${PYTHON_IMAGE}
RUN apt-get update && apt-get install -y --no-install-recommends curl git && rm -rf /var/lib/apt/lists/* # curl for the healthcheck, git for the attachments
WORKDIR /code
COPY --from=builder /code/.venv /code/.venv
COPY --from=rclone /usr/local/bin/rclone /usr/local/bin/rclone
# supercronic runs the scheduler's crontab: a cron for containers that keeps the environment and logs to stdout
ARG SUPERCRONIC_VERSION=v0.2.52
ARG SUPERCRONIC_SHA256=e618162b8c48b42027460defcfebf68349011c99c65e263a9965623a035be48f
RUN curl -fsSL -o /usr/local/bin/supercronic "https://github.com/aptible/supercronic/releases/download/${SUPERCRONIC_VERSION}/supercronic-linux-amd64" \
 && echo "${SUPERCRONIC_SHA256}  /usr/local/bin/supercronic" | sha256sum -c - \
 && chmod +x /usr/local/bin/supercronic

ENV PATH="/code/.venv/bin:$PATH"
COPY ./app /code/app
COPY ./alembic.ini /code/alembic.ini
COPY ./migrations /code/migrations
COPY ./scripts /code/scripts

CMD ["uvicorn", "app.api:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "4", "--no-server-header"]
