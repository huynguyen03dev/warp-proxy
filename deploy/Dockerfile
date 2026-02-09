FROM python:3.11-slim

WORKDIR /app

RUN pip install --no-cache-dir mitmproxy httpx pyyaml

COPY src/warp_proxy/ /app/src/warp_proxy/
COPY deploy/entrypoint.sh /app/entrypoint.sh
RUN chmod +x /app/entrypoint.sh

ENV WARP_PROXY_LOG_DIR=/app/data

EXPOSE 8080

ENTRYPOINT ["/app/entrypoint.sh"]
