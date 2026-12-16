FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8000 \
    SIMHOURS_WORKDIR=/workspace

RUN apt-get update \
    && apt-get install -y --no-install-recommends git ca-certificates curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY scripts ./scripts
COPY README.md DESIGN.md CLAIMS.md RELEASES.md RESULTS.md ./

RUN mkdir -p /workspace && chmod 777 /workspace

EXPOSE 8000

CMD ["sh", "-c", "uvicorn app.factory.server:mcp_app --host 0.0.0.0 --port ${PORT:-8000}"]
