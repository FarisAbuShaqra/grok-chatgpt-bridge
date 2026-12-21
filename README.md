# grok-chatgpt-bridge

MCP server that runs the local `grok` CLI for another client.

```bash
python -m venv .venv
python -m pip install -r requirements.txt
python server.py
```

`python server.py --http` listens on `127.0.0.1:8000`.
