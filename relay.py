import asyncio
import os
from dataclasses import dataclass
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
    )


def create_app(settings: Settings | None = None) -> Flask:
    app = Flask(__name__)
    resolved_settings = settings or load_settings()
    app.config["RELAY_SETTINGS"] = resolved_settings

    @app.get("/health")
    async def health() -> Response:
        return jsonify({"ok": True})

    @app.route("/v1/models", methods=["GET"])
    async def models() -> Response:
        auth_response = _authorize_request(resolved_settings)
        if auth_response is not None:
            return auth_response
        return await _relay_request(resolved_settings, "/v1/models")

    @app.route("/v1/responses", methods=["POST"])
    async def responses() -> Response:
        auth_response = _authorize_request(resolved_settings)
        if auth_response is not None:
            return auth_response
        return await _relay_request(resolved_settings, "/v1/responses")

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


async def _relay_request(settings: Settings, path: str) -> Response:
    body = request.get_data(cache=False)
    incoming_headers = dict(request.headers.items())
    query_string = request.query_string.decode("utf-8")
    method = request.method
    try:
        upstream = await asyncio.to_thread(
            _open_upstream,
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

    payload = await asyncio.to_thread(upstream.read)
    upstream.close()
    return Response(payload, status=status_code, headers=upstream_headers)


def _stream_upstream(upstream):
    try:
        while True:
            chunk = upstream.read(8192)
            if not chunk:
                break
            yield chunk
    finally:
        upstream.close()


app = create_app()


def main() -> int:
    settings = load_settings()
    app = create_app(settings)
    server = make_server(settings.host, settings.port, app, threaded=True)
    server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
