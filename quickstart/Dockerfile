FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HOME=/data
WORKDIR /app
COPY saarang ./saarang
RUN mkdir /data && chown 65532:65532 /data
USER 65532:65532
CMD ["python", "-m", "saarang.quickstart"]
