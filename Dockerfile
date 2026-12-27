FROM node:22-bookworm-slim AS tools
RUN npm install --prefix /opt/codex --no-audit --no-fund @openai/codex@0.180.0

FROM python:3.12-slim-bookworm
RUN apt-get update && apt-get install -y --no-install-recommends gh ca-certificates && rm -rf /var/lib/apt/lists/*
COPY --from=tools /opt/codex /opt/codex
COPY --from=tools /usr/local/bin/node /usr/local/bin/node
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 HOME=/tmp PATH="/opt/codex/node_modules/.bin:$PATH"
WORKDIR /srv
COPY saarang /srv/saarang
USER 65532:65532
EXPOSE 8080
CMD ["python3", "-m", "saarang.factory"]
