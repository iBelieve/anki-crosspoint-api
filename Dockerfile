FROM python:3.13-slim-trixie AS build
RUN apt-get update && apt-get install -y --no-install-recommends gcc libc6-dev
COPY --from=ghcr.io/astral-sh/uv:0.11.32 /uv /bin/uv
WORKDIR /app
COPY native native
RUN gcc -shared -fPIC -O2 -Wall -Wextra -Werror -o /clockshim.so native/clockshim.c
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --locked --no-dev --no-install-project
COPY src src
RUN uv sync --locked --no-dev --no-editable

FROM python:3.13-slim-trixie
COPY --from=build /clockshim.so /usr/local/lib/clockshim.so
COPY --from=build /app/.venv /app/.venv
COPY config.toml /app/config.toml
WORKDIR /app
# Dokku's default owner for storage folders.
USER 32767:32767
ENV HOME=/tmp PYTHONUNBUFFERED=1
EXPOSE 5000
CMD ["/app/.venv/bin/anki-crosspoint-api"]
