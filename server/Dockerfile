FROM python:3.12-slim AS base

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# Build the app's own wheel apart, so the build backend stays out of the image.
FROM base AS build
COPY requirements-build.txt ./
RUN pip install --require-hashes --only-binary :all: -r requirements-build.txt
COPY pyproject.toml LICENSE ./
COPY app ./app
RUN pip wheel --no-deps --no-build-isolation --wheel-dir /wheels .

FROM base
RUN useradd --create-home --uid 10001 app

# Versions come only from requirements.txt; ./lock.sh rewrites it. Wheels only: building a
# source package would fetch unpinned build tools.
COPY requirements.txt ./
RUN pip install --require-hashes --only-binary :all: -r requirements.txt

COPY alembic.ini LICENSE ./
COPY app ./app
COPY migrations ./migrations
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
COPY --from=build /wheels /tmp/wheels

# pip check fails the build when requirements.txt no longer covers pyproject.toml.
RUN pip install --no-deps --no-index /tmp/wheels/*.whl \
    && pip check \
    && chmod +x /usr/local/bin/docker-entrypoint.sh \
    && chown -R app:app /app

USER app
EXPOSE 8000

ENTRYPOINT ["docker-entrypoint.sh"]
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "4"]
