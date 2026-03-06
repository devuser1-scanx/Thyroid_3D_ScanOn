FROM python:3.11-slim

WORKDIR /app

# Copy requirements and install
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy all project files
COPY . .

# Cloud Run sets PORT env var automatically
ENV PORT=8080
EXPOSE 8080

# Run with gunicorn (not Flask dev server)
CMD ["gunicorn", "--bind", "0.0.0.0:8080", "--workers", "2", "app.app:app"]