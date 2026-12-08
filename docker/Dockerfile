FROM python:3.11-slim-bookworm

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /opt/aras
COPY requirements.txt /opt/aras/requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

COPY aras /opt/aras/aras
ENV PYTHONPATH=/opt/aras
ENV PYTHONUNBUFFERED=1
ENV PYTHONHASHSEED=0

RUN mkdir -p /data/checkpoints /results /run/aras /configs

CMD ["python", "-m", "aras.broker.app"]