FROM python:3.12-slim AS base
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PLAYWRIGHT_BROWSERS_PATH=/ms-playwright
WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && useradd --create-home runner

# Runs the pipeline in GitHub Actions, where there is enough memory for Chromium.
FROM base AS worker
# Playwright's bundled Node needs libatomic1, which the slim image lacks.
RUN apt-get update && apt-get install -y --no-install-recommends libatomic1 \
    && playwright install --with-deps --only-shell chromium && rm -rf /var/lib/apt/lists/*
COPY app app
# Starts as root so that it can run the browser as "runner", who cannot read the secrets of this process.
CMD ["python", "-m", "app.pipeline"]

# Render builds the last stage: the small public API and dashboard.
FROM base AS web
COPY app app
USER runner
CMD ["sh", "-c", "exec uvicorn app.web:app --host 0.0.0.0 --port ${PORT:-10000}"]
