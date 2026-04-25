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

Run it with:

```bash
python relay.py
```
