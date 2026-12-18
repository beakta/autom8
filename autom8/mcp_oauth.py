"""OAuth for Streamable HTTP MCP servers: the SDK's client flow, a terminal login, and tokens kept in a private file."""
import json
import logging
import os
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import anyio
import httpx
from mcp.client.auth import OAuthClientProvider
from mcp.shared.auth import OAuthClientInformationFull, OAuthClientMetadata, OAuthMetadata, OAuthToken, ProtectedResourceMetadata


logger = logging.getLogger("autom8.mcp")

DEFAULT_REDIRECT_URI = "http://localhost:8765/callback"


class LoginRequired(Exception):
    """An MCP server needs an OAuth login that cannot happen here."""


class _TokenFile:
    """The SDK's TokenStorage for one server, plus what a restarted process needs to refresh: token expiry and server metadata."""

    def __init__(self, path: Path, server_url: str, configured_client: OAuthClientInformationFull | None):
        self.path = path
        self.server_url = server_url
        self.configured_client = configured_client

    def _read(self) -> dict[str, Any]:
        try:
            stored = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        # A server renamed to another URL must not receive the old server's tokens.
        return stored if stored.get("server_url") == self.server_url else {}

    def _write(self, **values) -> None:
        stored = {key: value for key, value in {**self._read(), **values}.items() if value is not None}
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        temporary_path = self.path.with_name(f".{self.path.name}.tmp")
        file_descriptor = os.open(temporary_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(file_descriptor, "w", encoding="utf-8") as file_handle:
            json.dump({**stored, "server_url": self.server_url}, file_handle, indent=2)
        os.replace(temporary_path, self.path)

    def has_tokens(self) -> bool:
        return "tokens" in self._read()

    def clear_tokens(self) -> None:
        if self.has_tokens():
            self._write(tokens=None)

    async def get_tokens(self) -> OAuthToken | None:
        stored_tokens = self._read().get("tokens")
        if stored_tokens is None:
            return None
        expires_at = stored_tokens.pop("expires_at", None)
        if expires_at is not None:
            stored_tokens["expires_in"] = int(expires_at - time.time())
        return OAuthToken.model_validate(stored_tokens)

    async def set_tokens(self, tokens: OAuthToken) -> None:
        stored_tokens = tokens.model_dump(mode="json", exclude_none=True)
        if tokens.expires_in is not None:
            stored_tokens["expires_at"] = time.time() + tokens.expires_in
        self._write(tokens=stored_tokens)

    async def get_client_info(self) -> OAuthClientInformationFull | None:
        if self.configured_client is not None:
            return self.configured_client
        stored_client = self._read().get("client_info")
        return None if stored_client is None else OAuthClientInformationFull.model_validate(stored_client)

    async def set_client_info(self, client_info: OAuthClientInformationFull) -> None:
        if self.configured_client is None:
            self._write(client_info=client_info.model_dump(mode="json", exclude_none=True))

    def get_metadata(self) -> tuple[ProtectedResourceMetadata | None, OAuthMetadata | None]:
        stored = self._read()
        resource_metadata, authorization_metadata = stored.get("resource_metadata"), stored.get("authorization_metadata")
        return (None if resource_metadata is None else ProtectedResourceMetadata.model_validate(resource_metadata),
                None if authorization_metadata is None else OAuthMetadata.model_validate(authorization_metadata))

    def set_metadata(self, resource_metadata: ProtectedResourceMetadata | None, authorization_metadata: OAuthMetadata | None) -> None:
        def serialize(metadata):
            return None if metadata is None else metadata.model_dump(mode="json", exclude_none=True)
        self._write(resource_metadata=serialize(resource_metadata), authorization_metadata=serialize(authorization_metadata))


class _OAuthProvider(OAuthClientProvider):
    """The SDK provider, completed so stored tokens keep refreshing across restarts and refreshes."""

    async def _initialize(self) -> None:
        await super()._initialize()
        # The SDK forgets a stored token's expiry and the token endpoint, so it would never refresh after a restart.
        if self.context.current_tokens is not None:
            self.context.update_token_expiry(self.context.current_tokens)
        self.context.protected_resource_metadata, self.context.oauth_metadata = self.context.storage.get_metadata()

    async def _handle_refresh_response(self, response: httpx.Response) -> bool:
        # A refresh response may omit the refresh token, which stays valid (RFC 6749 section 6); the SDK would drop it.
        refresh_token = self.context.current_tokens.refresh_token
        refreshed = await super()._handle_refresh_response(response)
        if refreshed and self.context.current_tokens.refresh_token is None:
            self.context.current_tokens.refresh_token = refresh_token
            await self.context.storage.set_tokens(self.context.current_tokens)
        return refreshed


def _read_line(prompt: str) -> str:
    print(prompt, end="", file=sys.stderr, flush=True)
    return sys.stdin.readline()


def _provider(server_name: str, server_config: dict[str, Any], interactive: bool) -> _OAuthProvider:
    oauth_config = server_config["oauth"]
    redirect_uri = oauth_config.get("redirect_uri", DEFAULT_REDIRECT_URI)
    configured_client = None
    if "client_id" in oauth_config:
        client_secret = oauth_config.get("client_secret")
        configured_client = OAuthClientInformationFull(client_id=oauth_config["client_id"], client_secret=client_secret, redirect_uris=[redirect_uri],
                                                       token_endpoint_auth_method="client_secret_post" if client_secret else "none")
    token_path = Path(oauth_config.get("token_file", Path.home() / ".autom8" / "oauth" / f"{server_name}.json")).expanduser()
    storage = _TokenFile(token_path, server_config["url"], configured_client)

    async def show_login_address(authorization_url: str) -> None:
        if not interactive:
            # Logins happen only when connecting, never in the middle of a tool call; the next connection asks again.
            storage.clear_tokens()
            raise LoginRequired(f"MCP server '{server_name}' needs a new OAuth login; it will be requested on the next connection.")
        print(f"\nLog in to MCP server '{server_name}' by opening this address in a browser:\n\n{authorization_url}\n", file=sys.stderr, flush=True)

    async def receive_login_result() -> tuple[str, str | None]:
        # The browser ends on the redirect address, which nothing serves; its query holds the result.
        redirect_address = _read_line("Then paste the full address the browser was sent to (it may show an error page): ")
        query = parse_qs(urlsplit(redirect_address.strip()).query)
        if "error" in query:
            raise LoginRequired(f"OAuth login for MCP server '{server_name}' failed: {query['error'][0]}")
        if "code" not in query:
            raise LoginRequired(f"The pasted address for MCP server '{server_name}' has no authorization code")
        return query["code"][0], query.get("state", [None])[0]

    client_metadata = OAuthClientMetadata(client_name="autom8", redirect_uris=[redirect_uri])
    return _OAuthProvider(server_config["url"], client_metadata, storage, show_login_address, receive_login_result)


def server_http_client(server_config: dict[str, Any], auth: httpx.Auth | None = None) -> httpx.AsyncClient:
    """An HTTP client for an MCP server that sends the configured headers only to the server's own origin, never to authorization servers."""
    server_url = httpx.URL(server_config["url"])
    headers = server_config.get("headers", {})

    async def add_server_headers(request: httpx.Request) -> None:
        # The OAuth flow builds its own requests, without client headers; those to the server's origin still need them.
        if (request.url.scheme, request.url.host, request.url.port) == (server_url.scheme, server_url.host, server_url.port):
            for name, value in headers.items():
                request.headers.setdefault(name, value)

    return httpx.AsyncClient(auth=auth, headers=headers, timeout=server_config.get("timeout_seconds", 60),
                             event_hooks={"request": [add_server_headers]})


async def _authorize(provider: _OAuthProvider, server_config: dict[str, Any]) -> None:
    async with server_http_client(server_config) as http_client:
        # A harmless request whose challenge, if any, says where the server's authorization metadata is.
        request = http_client.build_request("POST", provider.context.server_url, json={"jsonrpc": "2.0", "id": 0, "method": "ping"},
                                            headers={"Accept": "application/json, text/event-stream"})
        flow = provider.async_auth_flow(request)
        try:
            outgoing = await flow.__anext__()
            response = await http_client.send(outgoing)
            if response.status_code != 401:
                # Servers that answer without a token give no challenge; start the SDK's flow with standard discovery instead.
                response = httpx.Response(401, request=outgoing)
            while (outgoing := await flow.asend(response)) is not request:
                response = await http_client.send(outgoing)
        finally:
            await flow.aclose()
    provider.context.storage.set_metadata(provider.context.protected_resource_metadata, provider.context.oauth_metadata)


def log_in(server_name: str, server_config: dict[str, Any]) -> None:
    """Log in before connecting when no tokens are stored.

    Some servers, Google's among them, allow initialization and tool discovery without a token and challenge only tool calls,
    so without this the login would interrupt an agent run under its request timeout.
    """
    provider = _provider(server_name, server_config, interactive=True)
    if provider.context.storage.has_tokens():
        return
    if not sys.stdin.isatty():
        raise LoginRequired(f"MCP server '{server_name}' needs an OAuth login, which requires an interactive terminal")
    # Runs in the caller's thread so the terminal prompt can be interrupted with Ctrl-C.
    anyio.run(_authorize, provider, server_config)


def session_auth(server_name: str, server_config: dict[str, Any]) -> httpx.Auth:
    """Authenticate session requests with the stored tokens, refreshing them as they expire."""
    return _provider(server_name, server_config, interactive=False)
