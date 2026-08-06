FROM python:3.11-slim

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends curl \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

CMD python app.py \
    --host 0.0.0.0 \
    --port ${PORT:-5000} \
    --aggregator ${AGGREGATOR_URL:-http://localhost:9000}

