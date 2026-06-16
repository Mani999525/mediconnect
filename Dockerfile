# Use official Python slim image
FROM python:3.12-slim

# Set working directory
WORKDIR /app

# Install dependencies first (Docker layer caching)
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy app
COPY telemedicine_onefile.py .

# Expose port (Railway/Fly.io will override via $PORT env var)
EXPOSE 8010

# Start with uvicorn — reads $PORT env var
CMD uvicorn telemedicine_onefile:app --host 0.0.0.0 --port ${PORT:-8010}
