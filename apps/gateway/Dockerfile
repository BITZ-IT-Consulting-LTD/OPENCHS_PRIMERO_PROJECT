# Pinned tag: bump deliberately (security patches) and rebuild.
FROM python:3.12.16-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_DEFAULT_TIMEOUT=120 \
    PIP_RETRIES=10

WORKDIR /app

# requirements/dev.txt adds the test tools; production images use base.txt.
# The pip cache is a build cache mount: it stays out of the image, and on a slow or
# unstable link a failed build keeps what it already downloaded for the next attempt.
ARG REQUIREMENTS=base.txt
COPY requirements/ requirements/
RUN --mount=type=cache,target=/root/.cache/pip pip install -r requirements/${REQUIREMENTS}

COPY . .
RUN chmod +x /app/entrypoint.sh \
    && useradd --system --uid 1000 --home-dir /app gateway \
    && mkdir -p /app/staticfiles /app/data \
    && chown -R gateway /app/staticfiles /app/data
USER gateway

EXPOSE 8000
ENTRYPOINT ["/app/entrypoint.sh"]
CMD ["gunicorn", "--bind", "0.0.0.0:8000", "--workers", "3", "gateway.wsgi"]
