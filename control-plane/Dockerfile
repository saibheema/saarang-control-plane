FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY intake.py .
USER 65532:65532
CMD ["sh", "-c", "exec uvicorn intake:app --host 0.0.0.0 --port ${PORT:-8080} --no-access-log"]
