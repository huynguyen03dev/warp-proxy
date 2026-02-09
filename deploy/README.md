# Deployment Guide

## Architecture

```
Warp (local Mac)
  |
  | HTTPS_PROXY=http://VPS_IP:8443
  v
nginx (host, already installed) :8443 — TCP passthrough + IP whitelist
  |
  v
mitmproxy (Docker) :8080 — MITM intercept
  |
  ├── /ai/multi-agent → CLIProxyAPI (your OpenAI-compatible API)
  └── everything else → app.warp.dev (passthrough)
```

## Setup

### 1. Clone & configure

```bash
git clone https://github.com/sting8k/warp-proxy.git /opt/warp-proxy
cd /opt/warp-proxy

cp .env.example .env
# Edit .env with your API credentials
```

### 2. Start mitmproxy container

```bash
cd deploy
docker compose up -d --build
```

### 3. Configure nginx (on host)

Copy the stream config into your nginx:

```bash
# Check nginx has stream module
nginx -V 2>&1 | grep stream

# Add stream block to /etc/nginx/nginx.conf (top-level, outside http {})
# See deploy/nginx-host.conf for the config to add

sudo nginx -t && sudo systemctl reload nginx
```

### 4. Get CA cert & install on Mac

```bash
# On VPS
cd /opt/warp-proxy/deploy
docker compose cp mitmproxy:/app/data/mitmproxy/mitmproxy-ca-cert.pem .

# Transfer to Mac
scp mitmproxy-ca-cert.pem you@mac:~/Downloads/

# On Mac
sudo security add-trusted-cert -d -r trustRoot \
  -k /Library/Keychains/System.keychain \
  ~/Downloads/mitmproxy-ca-cert.pem
```

### 5. Launch Warp

```bash
HTTPS_PROXY=http://VPS_IP:8443 open /Applications/Warp.app
```

## Logs

```bash
# Container logs
docker compose logs -f mitmproxy

# Debug log (enable with WARP_PROXY_DEBUG=1 in .env)
docker compose exec mitmproxy cat /app/data/debug.log
```

## Update

```bash
cd /opt/warp-proxy
git pull
cd deploy
docker compose up -d --build
```
