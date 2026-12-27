FROM node:22-bookworm-slim AS node
FROM python:3.12-slim-bookworm
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY infra/gke/worker.py /worker.py
USER 65532:65532
ENTRYPOINT ["python3", "-I", "/worker.py"]
