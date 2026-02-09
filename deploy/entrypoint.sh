#!/bin/sh
set -e

CONFIG_PATH="${CONFIG_PATH:-/app/config.yml}"

AUTH_ARGS=""
if [ -f "$CONFIG_PATH" ]; then
  PROXY_USER=$(python3 -c "
import yaml, sys
d = yaml.safe_load(open('$CONFIG_PATH')) or {}
a = d.get('proxy_auth') or {}
print(a.get('user','') or '')
" 2>/dev/null || echo "")
  PROXY_PASS=$(python3 -c "
import yaml, sys
d = yaml.safe_load(open('$CONFIG_PATH')) or {}
a = d.get('proxy_auth') or {}
print(a.get('pass','') or '')
" 2>/dev/null || echo "")
fi

if [ -n "$PROXY_USER" ] && [ -n "$PROXY_PASS" ]; then
  AUTH_ARGS="--set proxyauth=$PROXY_USER:$PROXY_PASS"
fi

exec mitmdump \
  -s /app/src/warp_proxy/addon.py \
  --mode regular \
  --listen-host 0.0.0.0 \
  --listen-port 8080 \
  --set confdir=/app/data/mitmproxy \
  $AUTH_ARGS
