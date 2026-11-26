"""
Unified Model Gateway - entry point.

One process, one port. Serves:
  /v1/chat/completions   OpenAI protocol
  /v1/messages           Anthropic protocol
  /v1/models             model listing
  /admin                 web console (static/admin.html + /admin/* API)
  /health                liveness

Usage:
    python main.py                 # 0.0.0.0:9000
    GATEWAY_PORT=9001 python main.py
"""
from gateway.__main__ import main

if __name__ == "__main__":
    main()
