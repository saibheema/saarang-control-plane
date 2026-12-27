FROM python:3.12-slim-bookworm AS git-intake
RUN apt-get update && apt-get install -y --no-install-recommends git gh ca-certificates \
    && rm -rf /var/lib/apt/lists/*
USER 65534:65534
ENTRYPOINT ["gh"]

FROM mcr.microsoft.com/playwright:v1.61.0-noble AS saarang-dev
RUN apt-get update && apt-get install -y --no-install-recommends python3 python3-venv \
    && rm -rf /var/lib/apt/lists/* \
    && python3 -m venv /opt/venv
COPY planner/requirements.txt /tmp/planner-requirements.txt
RUN /opt/venv/bin/pip install --no-cache-dir -r /tmp/planner-requirements.txt \
    && npm install --prefix /opt/browser --no-audit --no-fund playwright@1.61.0
ENV PATH="/opt/venv/bin:$PATH" NODE_PATH=/opt/browser/node_modules \
    PYTHONDONTWRITEBYTECODE=1 HOME=/tmp
USER 65534:65534
WORKDIR /work
