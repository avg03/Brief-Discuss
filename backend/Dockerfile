FROM python:3.14-slim-trixie

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
WORKDIR /app

RUN apt-get update \
    && apt-get install --no-install-recommends -y \
        fontconfig fonts-liberation libharfbuzz-subset0 libpango-1.0-0 libpangoft2-1.0-0 \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --system --create-home briefready

COPY pyproject.toml alembic.ini ./
COPY src ./src
COPY migrations ./migrations
RUN python -m pip install '.[working-memory]' && python -m weasyprint --info

USER briefready
EXPOSE 10000
CMD ["sh", "-c", "alembic upgrade head && python -m briefready.accounts seed --if-configured && exec uvicorn briefready.main:app --host 0.0.0.0 --port \"${PORT:-10000}\" --timeout-graceful-shutdown 25"]
