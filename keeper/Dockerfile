# The keeper's image. Built from the keeper/ folder alone, so that nothing of the app can change it.
FROM python:3.15-slim

COPY --from=ghcr.io/astral-sh/uv:0.14.0 /uv /usr/local/bin/uv

WORKDIR /keeper
COPY pyproject.toml uv.lock ./
COPY src ./src

# The versions uv.lock names, and nothing that is only needed to develop.
RUN uv sync --frozen --no-dev --extra server --no-editable && rm /usr/local/bin/uv

# Everything that does not depend on the install has its value here and nowhere else.
ENV PATH=/keeper/.venv/bin:$PATH \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHON_DISABLE_REMOTE_DEBUG=1 \
    KEEPER_PORT=8090 \
    KEEPER_PULL_SECONDS=5 \
    KEEPER_TRIPWIRE=on

USER 10001
EXPOSE 8090
CMD ["python", "-m", "mail_verdict_keeper.server"]
