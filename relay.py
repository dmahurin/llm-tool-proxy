import json
import os
import platform
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from typing import Iterable
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from flask import Flask, Response, jsonify, request, stream_with_context
from werkzeug.serving import make_server


HOP_BY_HOP_HEADERS = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "host",
    "content-length",
}


@dataclass(frozen=True)
class Settings:
    upstream_base_url: str
    relay_api_key: str | None
    upstream_api_key: str | None
    host: str
    port: int
    timeout: float
    tool_root: Path
    tool_command_timeout: float
    tool_max_output_bytes: int
    max_tool_iterations: int
    tool_sandbox: str


def load_settings() -> Settings:
    upstream_base_url = os.environ.get("RELAY_UPSTREAM_BASE_URL") or os.environ.get(
        "OPENAI_COMPATIBLE_BASE_URL", ""
    )
    if not upstream_base_url:
        upstream_base_url = "http://127.0.0.1:8000"

    return Settings(
        upstream_base_url=upstream_base_url.rstrip("/"),
        relay_api_key=os.environ.get("RELAY_API_KEY"),
        upstream_api_key=os.environ.get("RELAY_UPSTREAM_API_KEY"),
        host=os.environ.get("RELAY_HOST", "0.0.0.0"),
        port=int(os.environ.get("RELAY_PORT", "8080")),
        timeout=float(os.environ.get("RELAY_TIMEOUT_SECONDS", "120")),
        tool_root=Path(os.environ.get("RELAY_TOOL_ROOT", os.getcwd())).resolve(),
        tool_command_timeout=float(os.environ.get("RELAY_TOOL_COMMAND_TIMEOUT_SECONDS", "30")),
        tool_max_output_bytes=int(os.environ.get("RELAY_TOOL_MAX_OUTPUT_BYTES", "20000")),
        max_tool_iterations=int(os.environ.get("RELAY_MAX_TOOL_ITERATIONS", "8")),
        tool_sandbox=os.environ.get("RELAY_TOOL_SANDBOX", "platform"),
    )


def create_app(settings: Settings | None = None) -> Flask:
    app = Flask(__name__)
    resolved_settings = settings or load_settings()
    app.config["RELAY_SETTINGS"] = resolved_settings

    @app.get("/health")
    def health() -> Response:
        return jsonify({"ok": True})

    @app.route("/v1/models", methods=["GET"])
    def models() -> Response:
        auth_response = _authorize_request(resolved_settings)
        if auth_response is not None:
            return auth_response
        return _relay_request(resolved_settings, "/v1/models")

    @app.route("/v1/responses", methods=["POST"])
    def responses() -> Response:
        auth_response = _authorize_request(resolved_settings)
        if auth_response is not None:
            return auth_response
        return _responses_request(resolved_settings)

    @app.errorhandler(404)
    def not_found(_: Exception) -> Response:
        return jsonify({"error": "not_found"}), 404

    return app


def _authorize_request(settings: Settings) -> Response | None:
    if not settings.relay_api_key:
        return None

    auth_header = request.headers.get("Authorization", "")
    if auth_header == f"Bearer {settings.relay_api_key}":
        return None

    response = jsonify({"error": "unauthorized"})
    response.status_code = 401
    response.headers["WWW-Authenticate"] = 'Bearer realm="relay"'
    return response


def _build_upstream_url(settings: Settings, path: str, query_string: str) -> str:
    url = f"{settings.upstream_base_url}{path}"
    if query_string:
        url = f"{url}?{query_string}"
    return url


def _upstream_headers(
    settings: Settings, incoming_headers: dict[str, str]
) -> dict[str, str]:
    headers = {
        key: value
        for key, value in incoming_headers.items()
        if key.lower() not in HOP_BY_HOP_HEADERS and key.lower() != "authorization"
    }
    if settings.upstream_api_key:
        headers["Authorization"] = f"Bearer {settings.upstream_api_key}"
    return headers


def _relay_response_headers(upstream_headers: Iterable[tuple[str, str]]) -> dict[str, str]:
    headers: dict[str, str] = {}
    for key, value in upstream_headers:
        if key.lower() in HOP_BY_HOP_HEADERS:
            continue
        headers[key] = value
    return headers


def _open_upstream(
    settings: Settings,
    path: str,
    body: bytes,
    incoming_headers: dict[str, str],
    query_string: str,
    method: str,
):
    upstream_request = Request(
        _build_upstream_url(settings, path, query_string),
        data=body if body else None,
        headers=_upstream_headers(settings, incoming_headers),
        method=method,
    )
    return urlopen(upstream_request, timeout=settings.timeout)


LOCAL_TOOL_NAMES = {"read_file", "write_file", "run_command"}

LOCAL_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "name": "read_file",
        "description": "Read a UTF-8 text file from the relay workspace.",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Workspace-relative file path to read.",
                }
            },
            "required": ["path"],
            "additionalProperties": False,
        },
    },
    {
        "type": "function",
        "name": "write_file",
        "description": "Write UTF-8 text content to a file in the relay workspace.",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Workspace-relative file path to write.",
                },
                "content": {
                    "type": "string",
                    "description": "Complete file content to write.",
                },
            },
            "required": ["path", "content"],
            "additionalProperties": False,
        },
    },
    {
        "type": "function",
        "name": "run_command",
        "description": "Run a shell command in the relay workspace and return stdout, stderr, and exit code.",
        "parameters": {
            "type": "object",
            "properties": {
                "command": {
                    "type": "string",
                    "description": "Shell command to execute.",
                },
                "cwd": {
                    "type": "string",
                    "description": "Optional workspace-relative working directory.",
                },
                "timeout_seconds": {
                    "type": "number",
                    "description": "Optional timeout in seconds.",
                },
            },
            "required": ["command"],
            "additionalProperties": False,
        },
    },
]


def _responses_request(settings: Settings) -> Response:
    body = request.get_data(cache=False)
    incoming_headers = dict(request.headers.items())
    query_string = request.query_string.decode("utf-8")
    try:
        payload = json.loads(body.decode("utf-8")) if body else {}
    except json.JSONDecodeError:
        return _relay_request_with_body(settings, "/v1/responses", body)

    if not isinstance(payload, dict):
        return _relay_request_with_body(settings, "/v1/responses", body)

    payload = _with_local_tools(payload)
    if payload.get("stream") is True:
        return _streaming_responses_request(
            settings,
            payload,
            incoming_headers,
            query_string,
        )

    return _non_streaming_responses_request(
        settings,
        payload,
        incoming_headers,
        query_string,
    )


def _relay_request_with_body(settings: Settings, path: str, body: bytes) -> Response:
    incoming_headers = dict(request.headers.items())
    query_string = request.query_string.decode("utf-8")
    return _relay_request_from_body(
        settings,
        path,
        body,
        incoming_headers,
        query_string,
        request.method,
    )


def _relay_request(settings: Settings, path: str) -> Response:
    body = request.get_data(cache=False)
    incoming_headers = dict(request.headers.items())
    query_string = request.query_string.decode("utf-8")
    method = request.method
    return _relay_request_from_body(
        settings,
        path,
        body,
        incoming_headers,
        query_string,
        method,
    )


def _relay_request_from_body(
    settings: Settings,
    path: str,
    body: bytes,
    incoming_headers: dict[str, str],
    query_string: str,
    method: str,
) -> Response:
    try:
        upstream = _open_upstream(
            settings,
            path,
            body,
            incoming_headers,
            query_string,
            method,
        )
    except HTTPError as exc:
        payload = exc.read()
        headers = _relay_response_headers(exc.headers.items())
        return Response(payload, status=exc.code, headers=headers)
    except URLError as exc:
        response = jsonify(
            {
                "error": "upstream_unreachable",
                "detail": str(getattr(exc, "reason", exc)),
            }
        )
        response.status_code = 502
        return response

    upstream_headers = _relay_response_headers(upstream.headers.items())
    status_code = upstream.status
    content_type = upstream_headers.get("Content-Type", "")

    if content_type.startswith("text/event-stream"):
        return Response(
            stream_with_context(_stream_upstream(upstream)),
            status=status_code,
            headers=upstream_headers,
            direct_passthrough=True,
        )

    payload = upstream.read()
    upstream.close()
    return Response(payload, status=status_code, headers=upstream_headers)


def _non_streaming_responses_request(
    settings: Settings,
    payload: dict[str, Any],
    incoming_headers: dict[str, str],
    query_string: str,
) -> Response:
    current_payload = payload
    for _ in range(settings.max_tool_iterations + 1):
        try:
            upstream = _open_upstream(
                settings,
                "/v1/responses",
                _json_body(current_payload),
                incoming_headers,
                query_string,
                "POST",
            )
        except HTTPError as exc:
            response_payload = exc.read()
            headers = _relay_response_headers(exc.headers.items())
            return Response(response_payload, status=exc.code, headers=headers)
        except URLError as exc:
            response = jsonify(
                {
                    "error": "upstream_unreachable",
                    "detail": str(getattr(exc, "reason", exc)),
                }
            )
            response.status_code = 502
            return response

        response_payload = upstream.read()
        headers = _relay_response_headers(upstream.headers.items())
        status_code = upstream.status
        upstream.close()

        if status_code >= 400:
            return Response(response_payload, status=status_code, headers=headers)

        try:
            response_json = json.loads(response_payload.decode("utf-8"))
        except json.JSONDecodeError:
            return Response(response_payload, status=status_code, headers=headers)

        tool_outputs = _tool_outputs_for_response(settings, response_json)
        if not tool_outputs:
            return Response(response_payload, status=status_code, headers=headers)

        current_payload = _next_tool_payload(current_payload, response_json, tool_outputs)

    return jsonify({"error": "max_tool_iterations_exceeded"}), 508


def _streaming_responses_request(
    settings: Settings,
    payload: dict[str, Any],
    incoming_headers: dict[str, str],
    query_string: str,
) -> Response:
    try:
        upstream = _open_upstream(
            settings,
            "/v1/responses",
            _json_body(payload),
            incoming_headers,
            query_string,
            "POST",
        )
    except HTTPError as exc:
        response_payload = exc.read()
        headers = _relay_response_headers(exc.headers.items())
        return Response(response_payload, status=exc.code, headers=headers)
    except URLError as exc:
        response = jsonify(
            {
                "error": "upstream_unreachable",
                "detail": str(getattr(exc, "reason", exc)),
            }
        )
        response.status_code = 502
        return response

    headers = _relay_response_headers(upstream.headers.items())
    headers["Content-Type"] = "text/event-stream"
    return Response(
        stream_with_context(
            _stream_responses_with_tools(
                settings,
                payload,
                incoming_headers,
                query_string,
                upstream,
            )
        ),
        status=upstream.status,
        headers=headers,
        direct_passthrough=True,
    )


def _stream_upstream(upstream):
    try:
        while True:
            chunk = upstream.read(8192)
            if not chunk:
                break
            yield chunk
    finally:
        upstream.close()


def _stream_responses_with_tools(
    settings: Settings,
    payload: dict[str, Any],
    incoming_headers: dict[str, str],
    query_string: str,
    upstream,
):
    current_payload = payload
    current_upstream = upstream
    for _ in range(settings.max_tool_iterations + 1):
        completed_response = None
        tool_outputs = None
        parser = _SSEParser()
        try:
            while True:
                chunk = current_upstream.read(8192)
                if not chunk:
                    break
                for event in parser.feed(chunk):
                    if isinstance(event.payload, dict):
                        event_type = event.payload.get("type")
                        if event_type == "response.completed":
                            completed_response = event.payload.get("response")
                            if isinstance(completed_response, dict):
                                tool_outputs = _tool_outputs_for_response(
                                    settings,
                                    completed_response,
                                )
                            if tool_outputs:
                                continue
                    if event.is_done and tool_outputs:
                        continue
                    yield event.raw
        finally:
            current_upstream.close()

        if not isinstance(completed_response, dict):
            return

        if not tool_outputs:
            return

        current_payload = _next_tool_payload(
            current_payload,
            completed_response,
            tool_outputs,
        )
        try:
            current_upstream = _open_upstream(
                settings,
                "/v1/responses",
                _json_body(current_payload),
                incoming_headers,
                query_string,
                "POST",
            )
        except (HTTPError, URLError) as exc:
            yield _sse_error(exc)
            return

    yield _sse_error("max_tool_iterations_exceeded")


@dataclass(frozen=True)
class _ParsedSSE:
    raw: bytes
    payload: Any
    is_done: bool


class _SSEParser:
    def __init__(self) -> None:
        self._buffer = ""

    def feed(self, chunk: bytes) -> list[_ParsedSSE]:
        self._buffer += chunk.decode("utf-8", errors="replace").replace("\r\n", "\n")
        events: list[_ParsedSSE] = []
        while "\n\n" in self._buffer:
            raw_event, self._buffer = self._buffer.split("\n\n", 1)
            data_lines = []
            for line in raw_event.splitlines():
                if line.startswith("data:"):
                    data_lines.append(line[5:].lstrip())
            if not data_lines:
                continue
            data = "\n".join(data_lines)
            if data == "[DONE]":
                events.append(
                    _ParsedSSE(
                        raw=f"{raw_event}\n\n".encode("utf-8"),
                        payload=None,
                        is_done=True,
                    )
                )
                continue
            try:
                payload = json.loads(data)
            except json.JSONDecodeError:
                payload = None
            events.append(
                _ParsedSSE(
                    raw=f"{raw_event}\n\n".encode("utf-8"),
                    payload=payload,
                    is_done=False,
                )
            )
        return events


def _with_local_tools(payload: dict[str, Any]) -> dict[str, Any]:
    updated = dict(payload)
    existing_tools = updated.get("tools")
    tools = list(existing_tools) if isinstance(existing_tools, list) else []
    existing_names = {
        tool.get("name")
        for tool in tools
        if isinstance(tool, dict) and tool.get("type") == "function"
    }
    for tool in LOCAL_TOOLS:
        if tool["name"] not in existing_names:
            tools.append(tool)
    updated["tools"] = tools
    return updated


def _json_body(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload, separators=(",", ":")).encode("utf-8")


def _tool_outputs_for_response(
    settings: Settings, response_json: dict[str, Any]
) -> list[dict[str, str]]:
    outputs = []
    for item in response_json.get("output") or []:
        if not isinstance(item, dict) or item.get("type") != "function_call":
            continue
        name = item.get("name")
        call_id = item.get("call_id")
        if name not in LOCAL_TOOL_NAMES or not call_id:
            continue
        outputs.append(
            {
                "type": "function_call_output",
                "call_id": call_id,
                "output": _execute_tool_call(settings, item),
            }
        )
    return outputs


def _execute_tool_call(settings: Settings, item: dict[str, Any]) -> str:
    name = item.get("name")
    try:
        args = json.loads(item.get("arguments") or "{}")
    except json.JSONDecodeError as exc:
        return _tool_error(f"invalid JSON arguments: {exc}")
    if not isinstance(args, dict):
        return _tool_error("arguments must be a JSON object")

    try:
        if name == "read_file":
            return _read_file(settings, args)
        if name == "write_file":
            return _write_file(settings, args)
        if name == "run_command":
            return _run_command(settings, args)
    except Exception as exc:
        return _tool_error(str(exc))

    return _tool_error(f"unknown tool: {name}")


def _read_file(settings: Settings, args: dict[str, Any]) -> str:
    path = _resolve_tool_path(settings, _require_string(args, "path"))
    return path.read_text(encoding="utf-8")


def _write_file(settings: Settings, args: dict[str, Any]) -> str:
    path = _resolve_tool_path(settings, _require_string(args, "path"))
    content = _require_string(args, "content")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return json.dumps({"ok": True, "path": str(path.relative_to(_tool_root(settings)))})


def _run_command(settings: Settings, args: dict[str, Any]) -> str:
    command = _require_string(args, "command")
    cwd_arg = args.get("cwd", ".")
    if not isinstance(cwd_arg, str):
        raise ValueError("cwd must be a string")
    cwd = _resolve_tool_path(settings, cwd_arg)
    if not cwd.is_dir():
        raise ValueError("cwd must be an existing directory")
    timeout = _optional_timeout(settings, args.get("timeout_seconds"))
    argv = _sandbox_command(settings, command, cwd)
    completed = subprocess.run(
        argv,
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    result = {
        "exit_code": completed.returncode,
        "stdout": _truncate(completed.stdout, settings.tool_max_output_bytes),
        "stderr": _truncate(completed.stderr, settings.tool_max_output_bytes),
    }
    return json.dumps(result)


def _sandbox_command(settings: Settings, command: str, cwd: Path) -> list[str]:
    mode = settings.tool_sandbox.lower()
    if mode == "none":
        return ["/bin/sh", "-lc", command]
    if mode != "platform":
        raise ValueError("RELAY_TOOL_SANDBOX must be 'platform' or 'none'")

    system = platform.system()
    if system == "Linux":
        return _bubblewrap_command(settings, command, cwd)
    if system == "Darwin":
        return _seatbelt_command(settings, command, cwd)
    raise ValueError(f"unsupported tool sandbox platform: {system}")


def _bubblewrap_command(settings: Settings, command: str, cwd: Path) -> list[str]:
    bwrap = shutil.which("bwrap") or shutil.which("bubblewrap")
    if not bwrap:
        raise ValueError("bubblewrap is required for RELAY_TOOL_SANDBOX=platform on Linux")

    root = _tool_root(settings)
    argv = [
        bwrap,
        "--die-with-parent",
        "--unshare-all",
        "--new-session",
        "--ro-bind",
        "/",
        "/",
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--tmpfs",
        "/tmp",
        "--setenv",
        "HOME",
        str(root),
        "--setenv",
        "TMPDIR",
        "/tmp",
        "--setenv",
        "PATH",
        os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
    ]
    argv.extend(
        [
            "--bind",
            str(root),
            str(root),
            "--chdir",
            str(cwd),
            "/bin/sh",
            "-lc",
            command,
        ]
    )
    return argv


def _seatbelt_command(settings: Settings, command: str, cwd: Path) -> list[str]:
    sandbox_exec = shutil.which("sandbox-exec")
    if not sandbox_exec:
        raise ValueError("sandbox-exec is required for RELAY_TOOL_SANDBOX=platform on macOS")

    root = _tool_root(settings)
    profile = _seatbelt_profile(root)
    return [sandbox_exec, "-p", profile, "/bin/sh", "-lc", command]


def _seatbelt_profile(root: Path) -> str:
    root_literal = _scheme_string_literal(str(root))
    return f"""
(version 1)
(deny default)
(allow process*)
(allow signal (target self))
(allow sysctl-read)
(allow file-read-metadata)
(allow file-read*)
(allow file-write*
  (subpath {root_literal})
  (subpath "/private/tmp")
  (subpath "/tmp"))
""".strip()


def _scheme_string_literal(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _next_tool_payload(
    previous_payload: dict[str, Any],
    response_json: dict[str, Any],
    tool_outputs: list[dict[str, str]],
) -> dict[str, Any]:
    updated = dict(previous_payload)
    existing_input = previous_payload.get("input")
    if isinstance(existing_input, list):
        next_input = list(existing_input)
    else:
        next_input = [{"role": "user", "content": existing_input or ""}]
    next_input.extend(response_json.get("output") or [])
    next_input.extend(tool_outputs)
    updated["input"] = next_input
    updated.pop("previous_response_id", None)
    return updated


def _resolve_tool_path(settings: Settings, raw_path: str) -> Path:
    root = _tool_root(settings)
    path = Path(raw_path)
    if path.is_absolute():
        resolved = path.resolve()
    else:
        resolved = (root / path).resolve()
    if resolved != root and root not in resolved.parents:
        raise ValueError("path is outside RELAY_TOOL_ROOT")
    return resolved


def _tool_root(settings: Settings) -> Path:
    return settings.tool_root.resolve()


def _require_string(args: dict[str, Any], key: str) -> str:
    value = args.get(key)
    if not isinstance(value, str):
        raise ValueError(f"{key} must be a string")
    return value


def _optional_timeout(settings: Settings, value: Any) -> float:
    if value is None:
        return settings.tool_command_timeout
    if not isinstance(value, int | float):
        raise ValueError("timeout_seconds must be a number")
    return max(0.1, min(float(value), settings.tool_command_timeout))


def _truncate(value: str, max_bytes: int) -> str:
    encoded = value.encode("utf-8")
    if len(encoded) <= max_bytes:
        return value
    return encoded[:max_bytes].decode("utf-8", errors="replace") + "\n[truncated]"


def _tool_error(message: str) -> str:
    return json.dumps({"ok": False, "error": message})


def _sse_error(exc: object) -> bytes:
    message = str(getattr(exc, "reason", exc))
    payload = json.dumps({"type": "relay.error", "error": message})
    return f"event: relay.error\ndata: {payload}\n\n".encode("utf-8")


app = create_app()


def main() -> int:
    settings = load_settings()
    app = create_app(settings)
    server = make_server(settings.host, settings.port, app, threaded=True)
    server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
