# Agent Instructions

## Project: warp-proxy

BYOK proxy for Warp terminal. Intercepts AI requests via mitmproxy and routes them through an OpenAI-compatible API.

## Structure

- `src/warp_proxy/proto.py` — Protobuf wire format encoder/decoder
- `src/warp_proxy/bridge.py` — Warp protobuf <-> OpenAI format converter
- `src/warp_proxy/addon.py` — mitmproxy addon entry point
- `docs/protocol.md` — Reverse-engineered protocol documentation

## Running

```bash
mitmdump -s src/warp_proxy/addon.py --mode regular --listen-port 8080
```

## Testing

```bash
pytest tests/
```
