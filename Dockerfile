# Python Production Container for MovieBox API on Render / Cloud
FROM python:3.11-slim

WORKDIR /app

# Install system ffmpeg and curl (for /stream-compat, downloads, and /tmdb-resolve)
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg curl && rm -rf /var/lib/apt/lists/*

# Install dependencies
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# Copy backend application
COPY moviebox_api/ ./moviebox_api/
COPY moviebox_api_server.py ./

ENV PORT=8000 \
    PYTHONUNBUFFERED=1 \
    PROXY_URL=http://lpmrbkqk:cpege5k4lr07@45.38.107.97:6014

EXPOSE 8000

CMD ["sh", "-c", "uvicorn moviebox_api_server:app --host 0.0.0.0 --port ${PORT:-8000}"]
