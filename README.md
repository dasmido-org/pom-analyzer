# Build image
docker build -t pom-analyzer-flask:latest .

# Run container (host:8080 -> container:8080)
docker run --rm -p 8080:8080 --env PORT=8080 pom-analyzer-flask:latest


# If you use python-dotenv, you can pass env vars at runtime:
docker run --rm -p 8080:8080 \
  -e FLASK_ENV=production \
  -e DATABASE_URL="sqlite:///data.db" \
  pom-analyzer-flask:latest