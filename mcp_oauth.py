"""OAuth sign-in for MCP servers behind a URL (Notion, GitHub, Gmail…).

The owner signs in once in the browser from the settings window (`login`). The tokens are kept in
mcp_tokens.json, and the characters' connections use and renew them (`provider`) without ever opening a browser:
when a sign-in is needed again they fail with LoginNeeded.

The MCP SDK does the protocol work (discovery, registration, PKCE). This adds what it leaves out: the page the
browser comes back to, and remembering when a token expires and where to renew it, so a restart needs no new
sign-in.
"""
from __future__ import annotations

import asyncio
import html
import json
import logging
import os
import threading
import time
import webbrowser
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

import httpx2
from mcp.client.auth import OAuthClientProvider
from mcp.client.auth.exceptions import OAuthFlowError, OAuthRegistrationError
from mcp.client.auth.utils import extract_field_from_www_auth
from mcp.shared.auth import (AuthorizationCodeResult, OAuthClientInformationFull, OAuthClientMetadata, OAuthMetadata,
                             OAuthToken, ProtectedResourceMetadata)

from config import McpServerConfig

log = logging.getLogger(__name__)

TOKENS_PATH = Path("mcp_tokens.json")   # relative to the program folder, like config.yaml
callback_port = 47813   # not random: GitHub and Google want the redirect URL registered beforehand. The settings
                        # window sets it from mcp_callback_port
CALLBACK_PATH = "/callback"
MICROSOFT_LOGIN = "login.microsoftonline.com"
LOGIN_TIMEOUT = 300        # seconds to finish signing in
EXPIRY_MARGIN = 60         # renew a token this many seconds before it runs out


_GOOGLE = "https://www.googleapis.com/auth/"


def _google(read: str, write: str) -> dict[str, str]:
    return {"read_only": " ".join(_GOOGLE + s for s in read.split()),
            "read_write": " ".join(_GOOGLE + s for s in write.split())}


# Google's services, each its own server at https://<host>.googleapis.com/mcp/v1: (name, host, permissions)
_PEOPLE = "contacts.readonly directory.readonly userinfo.profile"   # this server only reads
GOOGLE_SERVICES = [
    ("Gmail", "gmailmcp", _google("gmail.readonly", "gmail.modify gmail.settings.basic")),
    ("Google Calendar", "calendarmcp", _google("calendar.readonly", "calendar")),
    ("Google Drive", "drivemcp", _google("drive.readonly", "drive")),
    ("Google Docs", "docsmcp", _google("documents.readonly", "documents")),
    ("Google Sheets", "sheetsmcp", _google("spreadsheets.readonly", "spreadsheets")),
    ("Google Slides", "slidesmcp", _google("presentations.readonly", "presentations")),
    ("Google Tasks", "tasksmcp", _google("tasks.readonly", "tasks")),
    ("Google Contacts", "people", _google(_PEOPLE, _PEOPLE)),
    ("Google Chat", "chatmcp", _google(
        "chat.messages.readonly chat.spaces.readonly chat.memberships.readonly chat.users.readstate.readonly",
        "chat.messages chat.spaces chat.memberships chat.users.readstate chat.users.spacesettings")),
]


def google_url(host: str) -> str:
    return f"https://{host}.googleapis.com/mcp/v1"


GOOGLE_SCOPES = {google_url(host): scopes for _, host, scopes in GOOGLE_SERVICES}
DEFAULT_SCOPES = GOOGLE_SCOPES | {
    "https://workiq.svc.cloud.microsoft/mcp": {"read_only": "api://workiq.svc.cloud.microsoft/WorkIQ.Read"}}


# Services listed ready to sign in: (name, url)
SERVICES = [("Notion", "https://mcp.notion.com/mcp"), ("GitHub", "https://api.githubcopilot.com/mcp/"),
            ("Microsoft 365", "https://workiq.svc.cloud.microsoft/mcp"),
            *((name, google_url(host)) for name, host, _ in GOOGLE_SERVICES)]


def service_url(url: str) -> str:
    """A server's URL in the form used to look services up."""
    return url.strip().rstrip("/")


def scope_for(cfg: McpServerConfig) -> str:
    """The permissions to ask for: the owner's own list, else what the access setting needs, "" = everything the
    server lists (services where we don't know better)."""
    own = " ".join(cfg.oauth_scope.replace(",", " ").split())
    return own or DEFAULT_SCOPES.get(cfg.url.strip().rstrip("/"), {}).get(cfg.access, "")


def can_share(a: McpServerConfig, b: McpServerConfig) -> bool:
    """May one sign-in serve both? Only Google's own servers, with the same OAuth app."""
    return all(c.oauth and c.url.strip().rstrip("/") in GOOGLE_SCOPES for c in (a, b)) \
        and a.oauth_client_id.strip() == b.oauth_client_id.strip() \
        and a.oauth_client_secret.strip() == b.oauth_client_secret.strip()


def redirect_uri() -> str:
    return f"http://localhost:{callback_port}{CALLBACK_PATH}"   # Microsoft's site refuses 127.0.0.1


class LoginNeeded(Exception):
    """The server wants a sign-in that only the owner can do."""

    def __init__(self, why: str = "還沒登入"):
        super().__init__(f"{why}，請到「MCP」頁按「登入」")


class LoginFailed(Exception):
    """The sign-in did not finish; the message is for the owner."""


# ---------------------------------------------------------------- saved sign-ins ----
_file_lock = threading.Lock()   # the bots and the settings window run in different threads


def _read_all() -> dict:
    try:
        data = json.loads(TOKENS_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        log.warning("讀不到 %s: %s", TOKENS_PATH, e)
        return {}
    return data if isinstance(data, dict) else {}


def _write(oauth_id: str, record: dict | None) -> None:
    with _file_lock:
        data = _read_all()
        if record is None:
            if data.pop(oauth_id, None) is None:
                return
        else:
            data[oauth_id] = record
        tmp = TOKENS_PATH.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, TOKENS_PATH)


def _load(cfg: McpServerConfig) -> dict | None:
    """The saved sign-in, only if it was made for this very URL (or, for a shared one, a group with this URL) and
    client: a token must never be sent to another server because the URL was edited."""
    if not cfg.oauth_id:
        return None
    with _file_lock:
        rec = _read_all().get(cfg.oauth_id)
    if not isinstance(rec, dict) or cfg.url.strip() not in (rec.get("scopes") or {}) \
            or rec.get("configured_client_id", "") != cfg.oauth_client_id.strip():
        return None
    return rec


def signed_in(cfg: McpServerConfig) -> bool:
    return _load(cfg) is not None


def outdated(cfg: McpServerConfig) -> bool:
    """Signed in, but with other permissions than the settings now ask for."""
    rec = _load(cfg)
    return rec is not None and rec["scopes"][cfg.url.strip()] != scope_for(cfg)


def forget(oauth_id: str) -> None:
    """Delete a saved sign-in from this computer (the service itself is not told)."""
    if oauth_id:
        _write(oauth_id, None)


# ---------------------------------------------------------------- the auth provider ----
class _NoStorage:
    """The SDK's storage hooks do nothing: _Provider loads and saves one complete record itself."""

    async def get_tokens(self):
        return None

    async def set_tokens(self, tokens):
        pass

    async def get_client_info(self):
        return None

    async def set_client_info(self, client_info):
        pass


class _Provider(OAuthClientProvider):
    def __init__(self, cfg: McpServerConfig, redirect_handler=None, callback_handler=None, group=()):
        self.cfg = cfg
        self.scopes = {c.url.strip(): scope_for(c) for c in (cfg, *group)}   # what each server asks for
        self.interactive = redirect_handler is not None
        self.bare_issuer = cfg.url.strip().rstrip("/") in GOOGLE_SCOPES   # see _select_authorization_server
        self.login_needed = ""     # why the last request needs the owner; "" = it doesn't
        super().__init__(
            server_url=cfg.url.strip(),
            client_metadata=OAuthClientMetadata(
                client_name="discord-ai-fishtank", redirect_uris=[redirect_uri()],
                grant_types=["authorization_code", "refresh_token"], response_types=["code"]),
            storage=_NoStorage(), redirect_handler=redirect_handler, callback_handler=callback_handler)
        # Microsoft reads the target from the scopes and refuses a `resource` that is spelled differently
        ctx, include = self.context, self.context.should_include_resource_param
        ctx.should_include_resource_param = lambda version=None: \
            len(self.scopes) == 1 and urlparse(ctx.auth_server_url or "").hostname != MICROSOFT_LOGIN \
            and include(version)   # nor does one server's name fit a sign-in for several

    # ---- load / save ----
    def _own_client(self) -> OAuthClientInformationFull | None:
        """The OAuth app the owner registered with the service, if they filled one in."""
        client_id = self.cfg.oauth_client_id.strip()
        if not client_id:
            return None
        secret = self.cfg.oauth_client_secret.strip()
        return OAuthClientInformationFull(
            client_id=client_id, client_secret=secret or None, redirect_uris=[redirect_uri()],
            token_endpoint_auth_method="client_secret_post" if secret else "none")

    async def _initialize(self) -> None:
        ctx = self.context
        ctx.clear_tokens()
        ctx.client_info = self._own_client()
        # a new sign-in starts from nothing, so one that is broken on the service's side can always be redone
        rec = None if self.interactive else _load(self.cfg)
        if rec:
            self.scopes = rec["scopes"]
            ctx.current_tokens = OAuthToken.model_validate(rec["tokens"])
            ctx.token_expiry_time = rec.get("expires_at")
            if ctx.client_info is None and rec.get("client"):
                ctx.client_info = OAuthClientInformationFull.model_validate(rec["client"])
            if rec.get("server_metadata"):
                ctx.oauth_metadata = OAuthMetadata.model_validate(rec["server_metadata"])
            if rec.get("resource_metadata"):
                ctx.protected_resource_metadata = ProtectedResourceMetadata.model_validate(rec["resource_metadata"])
            ctx.auth_server_url = rec.get("auth_server")
        self._initialized = True

    def _save(self) -> None:
        ctx = self.context
        tokens = ctx.current_tokens

        def dump(model):
            return model.model_dump(mode="json", exclude_none=True) if model is not None else None

        _write(self.cfg.oauth_id, {
            "scopes": self.scopes,
            "configured_client_id": self.cfg.oauth_client_id.strip(),
            "tokens": dump(tokens),
            "expires_at": time.time() + tokens.expires_in - EXPIRY_MARGIN if tokens.expires_in else None,
            # a client from the settings stays in config.yaml only
            "client": None if self.cfg.oauth_client_id.strip() else dump(ctx.client_info),
            "server_metadata": dump(ctx.oauth_metadata), "resource_metadata": dump(ctx.protected_resource_metadata),
            "auth_server": ctx.auth_server_url})

    async def _handle_token_response(self, response) -> None:
        await super()._handle_token_response(response)
        self._save()

    async def _handle_refresh_response(self, response) -> bool:
        ok = await super()._handle_refresh_response(response)
        if ok:
            self._save()
        return ok

    # ---- requests ----
    def _microsoft_metadata(self, request, response):
        """Microsoft's shared sign-in names itself `https://login.microsoftonline.com/{tenantid}/v2.0`, with that
        placeholder, which the SDK takes for an impostor. Only for its own host, fill in the name we asked for."""
        if request.url.scheme != "https" or request.url.host != MICROSOFT_LOGIN or response.status_code != 200 \
                or "/.well-known/" not in request.url.path:
            return response
        try:
            data = response.json()
        except ValueError:
            return response
        if not isinstance(data, dict) or data.get("issuer") != f"https://{MICROSOFT_LOGIN}/{{tenantid}}/v2.0":
            return response
        data["issuer"] = self.context.auth_server_url
        data["authorization_response_iss_parameter_supported"] = False
        return httpx2.Response(200, json=data, request=request)

    def _select_authorization_server(self, advertised: list[str]) -> str:
        """Gmail's server names its sign-in service `https://accounts.google.com/`, which calls itself
        `https://accounts.google.com`; the SDK wants them identical. Others really do end in a slash, so the
        bare name is only the second try (`login`), except for Google's servers that we know."""
        chosen = super()._select_authorization_server(advertised)
        return chosen.rstrip("/") if self.bare_issuer and urlparse(chosen).path == "/" else chosen

    async def _perform_authorization_code_grant(self):
        scope = " ".join(dict.fromkeys(" ".join(self.scopes.values()).split()))
        if scope:   # the SDK would ask for everything the server lists
            meta = self.context.oauth_metadata
            if meta and "offline_access" in (meta.scopes_supported or []) and "offline_access" not in scope.split():
                scope += " offline_access"
            self.context.client_metadata.scope = scope
        return await super()._perform_authorization_code_grant()

    async def _exchange_token_authorization_code(self, auth_code: str, code_verifier: str):
        request = await super()._exchange_token_authorization_code(auth_code, code_verifier)
        request.headers["Accept"] = "application/json"   # GitHub answers form-encoded otherwise
        return request

    async def _refresh_token(self):
        request = await super()._refresh_token()
        request.headers["Accept"] = "application/json"
        return request

    async def _auth_flow(self, request):
        """The SDK's flow, except that:
        - signing in starts even when the server lets this request through (Gmail checks only tool calls);
        - a character's connection never starts a sign-in: a rejected token is renewed once, then LoginNeeded."""
        renewed = False
        while True:
            self._initialized = False   # reload: the token may have been renewed or replaced by someone else
            if renewed:
                await self._expire()
            self.login_needed = ""
            flow = super()._auth_flow(request)
            again = False
            try:
                outgoing = await flow.__anext__()
                first = True
                while True:
                    response = yield outgoing
                    if self.interactive and outgoing is not request:
                        await response.aread()
                        response = self._microsoft_metadata(outgoing, response)
                    if outgoing is request and first:
                        first = False
                        if self.interactive:
                            if response.status_code != 401:
                                response = httpx2.Response(401, request=request)
                        elif response.status_code == 401:
                            if not renewed and self.context.is_token_valid() and self.context.can_refresh_token():
                                renewed = again = True
                                break
                            self.login_needed = "登入已失效" if _load(self.cfg) else "還沒登入"
                            raise LoginNeeded(self.login_needed)
                        elif response.status_code == 403 \
                                and extract_field_from_www_auth(response, "error") == "insufficient_scope":
                            self.login_needed = "登入時給的權限不夠這個工具用"
                            raise LoginNeeded(self.login_needed)
                    outgoing = await flow.asend(response)
            except StopAsyncIteration:
                return
            finally:
                await flow.aclose()
            if not again:
                return

    async def _expire(self) -> None:
        """Make the next pass renew the token although its time isn't up."""
        await self._initialize()   # sets _initialized, so the flow keeps what is set here
        self.context.token_expiry_time = 1.0


def provider(cfg: McpServerConfig) -> _Provider:
    """Auth for a character's connection. Raises LoginNeeded when there is no saved sign-in."""
    if not signed_in(cfg):
        raise LoginNeeded()
    return _Provider(cfg)


# ---------------------------------------------------------------- signing in ----
_PAGE = """<!doctype html><html lang="zh-Hant"><meta charset="utf-8"><title>Discord AI 魚缸</title>
<body style="font-family:sans-serif;text-align:center;margin-top:20vh"><h2>{title}</h2><p>{text}</p></body></html>"""


class _Callback:
    """The local page the browser is sent back to after signing in."""

    def __init__(self):
        self.state = ""
        self.microsoft = False
        self.result: asyncio.Future = asyncio.get_running_loop().create_future()
        self._servers: list[asyncio.Server] = []

    async def __aenter__(self):
        try:
            self._servers.append(await asyncio.start_server(self._serve, "127.0.0.1", callback_port))
        except OSError as e:
            raise LoginFailed(f"登入要用的 {callback_port} 埠開不起來（可能有另一個登入正在進行，或被別的程式佔用）。\n"
                              "被佔用的話可以在「MCP」頁換一個埠，各服務登記的回呼網址也要跟著改。\n\n"
                              f"{e}")
        try:   # browsers may try "localhost" over IPv6 first
            self._servers.append(await asyncio.start_server(self._serve, "::1", callback_port))
        except OSError:
            pass
        return self

    async def __aexit__(self, *_exc):
        for server in self._servers:
            server.close()

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            line = (await asyncio.wait_for(reader.readline(), 10)).decode("latin-1").split()
            while (await asyncio.wait_for(reader.readline(), 10)).strip():
                pass   # the browser's headers
            url = urlparse(line[1]) if len(line) >= 2 and line[0] == "GET" else None
            if url is None or url.path != CALLBACK_PATH:
                status, page = "404 Not Found", ""
            else:
                status, page = "200 OK", self._answer({k: v[0] for k, v in parse_qs(url.query).items()})
            body = page.encode("utf-8")
            writer.write(f"HTTP/1.1 {status}\r\nContent-Type: text/html; charset=utf-8\r\n"
                         f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode() + body)
            await writer.drain()
        except (OSError, asyncio.TimeoutError, ValueError):
            pass
        finally:
            writer.close()

    def _answer(self, q: dict) -> str:
        if not self.state or q.get("state") != self.state:   # not the sign-in that is waiting: leave it waiting
            return _PAGE.format(title="這不是目前的登入", text="請回到程式重新按「登入」。")
        if q.get("code"):
            if not self.result.done():
                self.result.set_result(AuthorizationCodeResult(code=q["code"], state=q["state"], iss=q.get("iss")))
            return _PAGE.format(title="已收到登入結果", text="可以關掉這個分頁，回到程式看結果。")
        why = q.get("error_description") or q.get("error") or "沒有收到授權碼"
        if not self.result.done():
            self.result.set_exception(LoginFailed(f"服務沒有同意登入：{why}"))
        return _PAGE.format(title="登入沒有完成", text=html.escape(why))


def _browser_url(url: str) -> str:
    if urlparse(url).hostname == "accounts.google.com":
        # without these Google gives no refresh token, and the sign-in would last one hour
        extra = {k: v for k, v in (("access_type", "offline"), ("prompt", "consent"))
                 if k not in parse_qs(urlparse(url).query)}
        url += "&" + urlencode(extra) if extra else ""
    return url


def _missing(cfg: McpServerConfig, group) -> list[str]:
    """Names of the servers whose permissions the owner unticked (Google lets them choose one by one)."""
    granted = ((_load(cfg) or {}).get("tokens") or {}).get("scope")
    if not granted or cfg.url.strip().rstrip("/") not in GOOGLE_SCOPES:
        return []
    return [c.name for c in (cfg, *group) if not set(scope_for(c).split()) <= set(granted.split())]


async def login(cfg: McpServerConfig, cancel: threading.Event | None = None, group=()) -> list[str]:
    """Sign in to the server in the browser and save the result under cfg.oauth_id. `group`: other servers with
    the same oauth_id (see can_share) that this sign-in is for too. Returns the names of servers that were not
    given all the permissions they asked for. Raises LoginFailed."""
    if not all(can_share(cfg, c) and c.oauth_id == cfg.oauth_id for c in group):
        raise ValueError("these servers can't share a sign-in")
    if not cfg.url.strip():
        raise LoginFailed("沒有填網址")
    async with _Callback() as callback:
        async def open_browser(url: str) -> None:
            callback.state = parse_qs(urlparse(url).query).get("state", [""])[0]
            callback.microsoft = urlparse(url).hostname == MICROSOFT_LOGIN
            if not await asyncio.to_thread(webbrowser.open, _browser_url(url)):
                raise LoginFailed("打不開瀏覽器")

        async def wait_for_browser() -> AuthorizationCodeResult:
            result = await callback.result
            if callback.microsoft:   # names the owner's own tenant, not the shared address we asked
                result.iss = None
            return result

        async def sign_in() -> int:
            auth = _Provider(cfg, open_browser, wait_for_browser, group)
            try:
                return await attempt(auth)
            except OAuthFlowError:
                server = auth.context.auth_server_url or ""
                if callback.state or auth.context.oauth_metadata or urlparse(server).path != "/":
                    raise   # not about the slash, or the browser was already opened
            auth = _Provider(cfg, open_browser, wait_for_browser, group)
            auth.bare_issuer = True
            return await attempt(auth)

        async def attempt(auth: _Provider) -> int:
            hello = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                "protocolVersion": "2025-06-18", "capabilities": {},
                "clientInfo": {"name": "discord-ai-fishtank", "version": "1"}}}
            headers = {**cfg.headers, "Accept": "application/json, text/event-stream",
                       "MCP-Protocol-Version": "2025-06-18"}
            async with httpx2.AsyncClient(auth=auth, timeout=30) as client:
                request = client.build_request("GET", cfg.url.strip(), headers=headers) if cfg.transport == "sse" \
                    else client.build_request("POST", cfg.url.strip(), headers=headers, json=hello)
                response = await client.send(request, stream=True)   # an SSE answer never ends: only the status
                await response.aclose()
                return response.status_code

        task = asyncio.create_task(sign_in())
        deadline = time.monotonic() + LOGIN_TIMEOUT
        try:
            while not (await asyncio.wait({task}, timeout=0.3))[0]:
                if cancel is not None and cancel.is_set():
                    raise LoginFailed("已取消登入")
                if time.monotonic() > deadline:
                    raise LoginFailed(f"{LOGIN_TIMEOUT // 60} 分鐘內沒有完成登入")
            status = task.result()
        except OAuthRegistrationError as e:
            raise LoginFailed("這個服務不接受自動註冊，要先到它的網站建立 OAuth app，再把 Client ID"
                              f"（和 Client secret）填進來。\n建立時回呼網址填：{redirect_uri()}\n\n{str(e)[:300]}") from e
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        if status in (401, 403):
            raise LoginFailed(f"登入完成了，但伺服器還是不接受（HTTP {status}）")
    log.info("MCP「%s」已登入", "、".join(c.name for c in (cfg, *group)))
    return _missing(cfg, group)
