A language model endpoint relay using flask[async]. It accepts connections on the `/v1/responses` OpenAI API, and connects to a configured `/v1/responses` compatible endpoint.
The relay also provides a /v1/models interface and allow an api key (bearer token) to be configured.

The flask[async] based server uses the following key imports:

from flask import Flask, request, jsonify, Response, stream_with_context
from werkzeug.serving import make_server

## Configuration

Set these environment variables before starting `relay.py`:

- `RELAY_UPSTREAM_BASE_URL`: base URL of the compatible upstream, for example `http://localhost:8001`
- `RELAY_API_KEY`: optional bearer token required from clients
- `RELAY_UPSTREAM_API_KEY`: optional bearer token sent to the upstream
- `RELAY_HOST`: bind host, defaults to `0.0.0.0`
- `RELAY_PORT`: bind port, defaults to `8080`
- `RELAY_TIMEOUT_SECONDS`: upstream timeout, defaults to `120`
- `RELAY_TOOL_ROOT`: root directory for local file and command tools, defaults to the current working directory
- `RELAY_TOOL_COMMAND_TIMEOUT_SECONDS`: maximum command runtime, defaults to `30`
- `RELAY_TOOL_MAX_OUTPUT_BYTES`: maximum stdout/stderr bytes returned per command stream, defaults to `20000`
- `RELAY_MAX_TOOL_ITERATIONS`: maximum Responses tool-call turns per request, defaults to `8`
- `RELAY_TOOL_SANDBOX`: command sandbox mode, defaults to `platform`

`RELAY_TOOL_SANDBOX=platform` runs `run_command` through Bubblewrap (`bwrap`) on Linux or Seatbelt (`sandbox-exec`) on macOS. The command sandbox allows read/write access to `RELAY_TOOL_ROOT`, read-only filesystem access outside that root, temporary file access, and blocks network access by default. Set `RELAY_TOOL_SANDBOX=none` only for local development when you explicitly want unsandboxed command execution.

## Local tools

For `/v1/responses` requests, the relay adds three function tools before forwarding upstream:

- `read_file`: reads a UTF-8 text file under `RELAY_TOOL_ROOT`
- `write_file`: writes UTF-8 text content under `RELAY_TOOL_ROOT`
- `run_command`: executes a sandboxed shell command with an optional workspace-relative `cwd`

When the upstream response contains matching `function_call` output items, the relay executes the tool locally and sends the prior response output plus `function_call_output` items back to `/v1/responses` until the model returns a response without local tool calls or `RELAY_MAX_TOOL_ITERATIONS` is reached. Streaming requests still stream upstream SSE chunks to the client while the relay watches completed response events and continues the tool loop.

Run it with:

```bash
python relay.py
```
