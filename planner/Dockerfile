FROM python:3.12-slim
RUN pip install --no-cache-dir graphifyy==0.9.134
COPY graphify_index.py /index.py
ENV HOME=/tmp PYTHONDONTWRITEBYTECODE=1
USER 65534:65534
ENTRYPOINT ["python", "/index.py"]
