FROM python:3.11-slim AS runtime

# Environment: safer/faster Python and default host/port
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1 \
    HOST=0.0.0.0 \
    PORT=8080 \
    FLASK_ENV=production

WORKDIR /app

# System updates (no heavy build tools unless you compile extras)
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
  && rm -rf /var/lib/apt/lists/*

# Copy and install Python deps (from your exact requirements)
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

# Install a production WSGI server without touching your requirements.txt
RUN pip install --no-cache-dir gunicorn==21.2.0

# Copy the rest of the source
COPY . /app

# Create an unprivileged user
RUN useradd -m appuser
USER appuser

# Expose the port used by the app
EXPOSE 8080

# Optional container healthcheck (expects /health route in your Flask app)
# HEALTHCHECK --interval=30s --timeout=3s --retries=3 \
#   CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/health').read()" || exit 1

# Start with Gunicorn:
# 'app:app' -> file 'app.py' with a Flask instance variable named 'app'
# Tune workers/threads to your CPU and workload.
CMD ["gunicorn", "-b", "0.0.0.0:8080", "--workers", "2", "--threads", "8", "app:app"]