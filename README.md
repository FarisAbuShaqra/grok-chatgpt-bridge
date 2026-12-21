# grok-chatgpt-bridge

Local [MCP](https://modelcontextprotocol.io) server that lets ChatGPT, Codex, Claude Code, or any other MCP client hand a coding task to the [Grok Build](https://x.ai/docs/build) CLI on your machine.

The client plans and reviews. Grok executes, with the files, shell, and tools already on that computer. No extra model account is required beyond the Grok login you already use.

## Tools

| Tool | What it does |
| --- | --- |
| `grok_doctor` | Checks that `grok` is on `PATH` and prints the version. |
| `grok_run` | Runs one headless prompt (`grok -p`) and returns the result, including `session_id` when Grok reports one. |
| `grok_list_sessions` | Lists recent local sessions so you can pass an id back to `grok_run`. |

`grok_run` accepts:

| Argument | Default | Meaning |
| --- | --- | --- |
| `prompt` | required | The task. |
| `cwd` | server working directory | Project directory. Relative paths are resolved, then checked. |
| `model` | Grok's default | Forwarded as `grok -m`. |
| `always_approve` | `false` | Forwarded as `--always-approve` only when set. |
| `permission_mode` | omitted | One of `default`, `acceptEdits`, `auto`, `dontAsk`, `bypassPermissions`, `plan`. |
| `timeout_seconds` | `600` | Kill the process after this many seconds (1–7200). |
| `output_format` | `json` | `json` or `plain`. |
| `resume` | omitted | Continue this session id. |
| `continue_session` | `false` | Continue the latest session in `cwd` (`grok -c`). |
| `max_turns` | omitted | Cap agent turns. |

Large outputs are truncated (about 80,000 characters) and the result says how much was cut.

## Requirements

- Python 3.10 or newer
- [Grok Build CLI](https://x.ai/docs/build) on `PATH` (`grok --version` must work in the same environment that launches the server)
- A signed-in Grok CLI (`grok login`, or `XAI_API_KEY` for a headless machine)

## Install

```bash
git clone https://github.com/FarisAbuShaqra/grok-chatgpt-bridge.git
cd grok-chatgpt-bridge
python -m venv .venv
```

Windows (PowerShell):

```powershell
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python server.py
```

macOS and Linux:

```bash
source .venv/bin/activate
python -m pip install -r requirements.txt
python server.py
```

`python server.py` speaks MCP on stdio and waits for a client. That is what Codex and Claude Code launch. You will not see a prompt.

Check the CLI without a client:

```bash
python -c "import server; print(server.grok_doctor())"
```

## Codex

Add this to `~/.codex/config.toml` (on Windows, `%USERPROFILE%\.codex\config.toml`). Point `command` at the virtualenv interpreter so Codex does not use a system Python that lacks `mcp`.

```toml
[mcp_servers.grok-chatgpt-bridge]
command = "C:\\Users\\YOU\\grok-chatgpt-bridge\\.venv\\Scripts\\python.exe"
args = ["C:\\Users\\YOU\\grok-chatgpt-bridge\\server.py"]
```

macOS and Linux:

```toml
[mcp_servers.grok-chatgpt-bridge]
command = "/Users/YOU/grok-chatgpt-bridge/.venv/bin/python"
args = ["/Users/YOU/grok-chatgpt-bridge/server.py"]
```

Restart Codex, then ask it to call `grok_doctor` before the first real task.

## Claude Code

From the project you want Grok to edit:

```bash
claude mcp add --scope user grok-chatgpt-bridge -- \
  /absolute/path/grok-chatgpt-bridge/.venv/bin/python \
  /absolute/path/grok-chatgpt-bridge/server.py
```

Windows:

```powershell
claude mcp add --scope user grok-chatgpt-bridge -- `
  C:\Users\YOU\grok-chatgpt-bridge\.venv\Scripts\python.exe `
  C:\Users\YOU\grok-chatgpt-bridge\server.py
```

Or commit a project `.mcp.json`:

```json
{
  "mcpServers": {
    "grok-chatgpt-bridge": {
      "command": "C:\\Users\\YOU\\grok-chatgpt-bridge\\.venv\\Scripts\\python.exe",
      "args": ["C:\\Users\\YOU\\grok-chatgpt-bridge\\server.py"]
    }
  }
}
```

The same stdio command works in Claude Desktop and other local MCP hosts. Give the host the virtualenv `python` and the absolute path of `server.py`.

## ChatGPT (HTTP and a tunnel)

ChatGPT custom connectors talk HTTP, not stdio. This server can listen on localhost, and a tunnel gives ChatGPT a public HTTPS URL.

1. Start Streamable HTTP, bound to localhost only:

   ```bash
   python server.py --http --host 127.0.0.1 --port 8000
   ```

   The MCP endpoint is `http://127.0.0.1:8000/mcp`.

2. Open a tunnel. [cloudflared](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/downloads/) is enough:

   ```bash
   cloudflared tunnel --url http://127.0.0.1:8000
   ```

   `ngrok http 8000` works the same way. Copy the `https://…` URL the tunnel prints.

3. In ChatGPT, add a custom connector (Developer mode / Apps & connectors, depending on your plan) and use:

   ```text
   https://YOUR-TUNNEL-HOST/mcp
   ```

   Leave the server running while you chat. A quick tunnel URL changes every time you start it.

If a connector fails the stream handshake, restart with `--stateless` or `--json-response`:

```bash
python server.py --http --port 8000 --stateless
```

Do not port-forward this server or bind it to `0.0.0.0` on a shared network. Anyone who can call the endpoint can ask Grok to act on your machine.

## How a run is launched

A normal call becomes:

```text
grok --no-auto-update --output-format json --cwd <cwd> -p <prompt>
```

`--always-approve` is added only when `always_approve` is true. `--no-auto-update` keeps a scripted run from starting an update check. Prompts that start with `-`, and prompts longer than 24,000 characters, are passed with `--prompt-file` so the shell command line stays valid.

JSON output is parsed when possible. You get the result text plus `session_id`, stop reason, and exit status. Pass `session_id` as `resume` to continue that conversation.

## Safety

- This bridge does not add a sandbox. Grok can read and write files and run commands in the working directory you give it, within Grok's own permission settings.
- `always_approve` defaults to **false**. Turn it on only when you want that run to skip approval prompts.
- Headless Grok cannot display an approval dialog. A task that needs to edit files may stop until you call again with `permission_mode` set to `acceptEdits`, or with `always_approve` true, after you have decided that is what you want.
- `permission_mode` of `bypassPermissions` and `always_approve` are broad. Prefer `acceptEdits` when the task only needs to change files.
- Tool output is truncated. Treat a truncated result as incomplete and ask Grok to continue from `session_id`, or to write a file and return the path.
- The HTTP server defaults to `127.0.0.1`. A tunnel publishes it. Stop the tunnel when you are done.
- Do not put API keys, tokens, or passwords in `prompt`. Grok session logs are stored locally under `~/.grok/sessions`.
- The MCP client and this server run as your user. A prompt from a shared chat can become a local command.

## Development

```bash
python -m pip install -r requirements.txt
python -m unittest discover -s tests -v
```

The tests cover command building, JSON shaping, and argument checks. They do not call `grok` and do not spend model quota.

## License

MIT. See [LICENSE](LICENSE).
