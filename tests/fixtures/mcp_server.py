"""A real SDK server used by the stdio and HTTP integration tests."""
import os
from pathlib import Path

import anyio
from mcp.server.fastmcp import FastMCP
from mcp.types import CallToolResult, ImageContent, TextContent

server = FastMCP("autom8-test", json_response=True, log_level="ERROR")


@server.tool()
def add(left: int, right: int = 1) -> dict[str, int]:
    """Add two integers."""
    return {"total": left + right, "pid": os.getpid()}


@server.tool()
def fail() -> str:
    """Return a tool execution error."""
    raise ValueError("deliberate tool failure")


@server.tool()
async def wait(seconds: float) -> str:
    """Wait long enough to exercise request timeouts."""
    await anyio.sleep(seconds)
    return "finished"


@server.tool()
def mixed() -> CallToolResult:
    """Return text, an image, and application metadata."""
    return CallToolResult(content=[TextContent(type="text", text="An image"), ImageContent(type="image", data="aGVsbG8=", mimeType="image/png")],
                          _meta={"application_only": "private metadata"})


if __name__ == "__main__":
    if os.environ.get("AUTOM8_TEST_TRANSPORT") == "http":
        import uvicorn
        application = server.streamable_http_app()

        async def record_requests(scope, receive, send):
            if scope["type"] == "http":
                authorization = dict(scope["headers"]).get(b"authorization", b"").decode()
                with Path(os.environ["AUTOM8_TEST_REQUEST_LOG"]).open("a") as request_log:
                    request_log.write(f"{scope['method']} {authorization}\n")
            await application(scope, receive, send)

        uvicorn.run(record_requests, host="127.0.0.1", port=int(os.environ["AUTOM8_TEST_PORT"]), log_level="error")
    elif os.environ.get("AUTOM8_TEST_TRANSPORT") == "oauth":
        # By default like Google's servers: initialization and discovery are open, tool calls need a token from a separate authorization
        # server. With AUTOM8_TEST_OAUTH_CHALLENGE=everything, every request needs one and only the challenge says where the metadata is.
        # With AUTOM8_TEST_GATEWAY_HEADER, the server's host also requires that X-Gateway value, and the authorization server has another host.
        import json
        import time
        from urllib.parse import parse_qs

        import uvicorn
        from starlette.responses import JSONResponse

        application = server.streamable_http_app()
        base_url = f"http://127.0.0.1:{os.environ['AUTOM8_TEST_PORT']}"
        token_lifetime = int(os.environ["AUTOM8_TEST_TOKEN_LIFETIME"])
        access_token_expiry = {}
        challenge_everything = os.environ.get("AUTOM8_TEST_OAUTH_CHALLENGE") == "everything"
        resource_metadata_path = "/announced-resource-metadata" if challenge_everything else "/.well-known/oauth-protected-resource/mcp"
        gateway_header = os.environ.get("AUTOM8_TEST_GATEWAY_HEADER")
        authorization_url = f"http://localhost:{os.environ['AUTOM8_TEST_PORT']}/auth" if gateway_header else f"{base_url}/auth"

        def issue_access_token(include_refresh_token):
            access_token = f"access-{len(access_token_expiry)}"
            access_token_expiry[access_token] = time.time() + token_lifetime
            tokens = {"access_token": access_token, "token_type": "bearer", "expires_in": token_lifetime}
            return {**tokens, "refresh_token": "refresh-token"} if include_refresh_token else tokens

        def token_response(form):
            with Path(os.environ["AUTOM8_TEST_REQUEST_LOG"]).open("a") as request_log:
                request_log.write(json.dumps(form) + "\n")
            if form.get("client_id") != "test-client" or form.get("client_secret") != "test-secret":
                return JSONResponse({"error": "invalid_client"}, 401)
            if form.get("grant_type") == "authorization_code" and form.get("code") == "approved" and form.get("code_verifier"):
                return JSONResponse(issue_access_token(include_refresh_token=True))
            if form.get("grant_type") == "refresh_token" and form.get("refresh_token") == "refresh-token":
                # Refresh responses may omit the refresh token, which stays valid.
                return JSONResponse(issue_access_token(include_refresh_token=False))
            return JSONResponse({"error": "invalid_grant"}, 400)

        async def oauth_application(scope, receive, send):
            if scope["type"] != "http":
                return await application(scope, receive, send)
            body = b""
            while True:
                message = await receive()
                body += message.get("body", b"")
                if not message.get("more_body"):
                    break
            headers = dict(scope["headers"])
            on_server_host = headers.get(b"host", b"").startswith(b"127.0.0.1")
            if gateway_header and on_server_host and headers.get(b"x-gateway") != gateway_header.encode():
                response = JSONResponse({"error": "missing gateway header"}, 403)
            elif scope["path"] == resource_metadata_path:
                response = JSONResponse({"resource": f"{base_url}/mcp", "authorization_servers": [authorization_url], "scopes_supported": ["tools"]})
            elif scope["path"] == "/.well-known/oauth-authorization-server/auth":
                response = JSONResponse({"issuer": authorization_url, "authorization_endpoint": f"{authorization_url}/authorize",
                                         "token_endpoint": f"{authorization_url}/token", "response_types_supported": ["code"]})
            elif scope["path"] == "/auth/token":
                form = {key: values[0] for key, values in parse_qs(body.decode()).items()}
                response = token_response({**form, "gateway_header": b"x-gateway" in headers})
            else:
                authorization = headers.get(b"authorization", b"").decode().removeprefix("Bearer ")
                is_tool_call = scope["method"] == "POST" and json.loads(body).get("method") == "tools/call"
                if not (challenge_everything or is_tool_call) or access_token_expiry.get(authorization, 0) > time.time():
                    body_sent = False

                    async def replay_body():
                        nonlocal body_sent
                        if body_sent:
                            return await receive()
                        body_sent = True
                        return {"type": "http.request", "body": body, "more_body": False}
                    return await application(scope, replay_body, send)
                response = JSONResponse({"error": "invalid_token"}, 401,
                                        {"WWW-Authenticate": f'Bearer resource_metadata="{base_url}{resource_metadata_path}"'})
            await response(scope, receive, send)

        uvicorn.run(oauth_application, host="127.0.0.1", port=int(os.environ["AUTOM8_TEST_PORT"]), log_level="error")
    else:
        server.run()
