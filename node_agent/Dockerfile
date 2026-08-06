FROM python:3.11-slim

WORKDIR /app

# System deps for psutil and /proc access
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl procps \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# Entrypoint respects env vars
CMD python agent.py \
    --host 0.0.0.0 \
    --port ${PORT:-8000} \
    ${FORCE_PROC:+--force-proc} \
    ${SKIP_BASELINE:+--skip-baseline}
