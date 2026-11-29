"""MCP server for Claude (or any other MCP client). Run with: python -m absync.server

AUTH_MODE decides who may call it:
  token       (default) every request needs "Authorization: Bearer <content of secrets/mcp_token>"
  cloudflare  Cloudflare Access sits in front and its JWT is checked on every request, see
              https://github.com/gittezla/nas-mcp-server for that setup
"""
import contextvars
import functools
import hmac
import logging
import os
import threading
from time import sleep
from typing import Optional

import anyio
import uvicorn
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings

from .clients import SyncError, secret
from .service import build

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logging.getLogger("mcp").setLevel(logging.WARNING)
log = logging.getLogger("absync")

AUTH_MODE = os.environ.get("AUTH_MODE", "token").lower()
HOSTS = [h.strip() for h in os.environ.get("ALLOWED_HOSTS", "localhost:8765").split(",") if h.strip()]
TEAM = os.environ.get("CF_ACCESS_TEAM_DOMAIN", "")
AUD = os.environ.get("CF_ACCESS_AUD", "")
EMAILS = {e.strip().lower() for e in os.environ.get("ALLOWED_EMAILS", "").split(",") if e.strip()}
PORT = int(os.environ.get("PORT", "8000"))

service = build()
_actor: contextvars.ContextVar[str] = contextvars.ContextVar("actor", default="unknown")

mcp = FastMCP("audiobookshelf-crosspoint-sync", stateless_http=True, json_response=True,
              transport_security=TransportSecuritySettings(
                  enable_dns_rebinding_protection=True,
                  allowed_hosts=HOSTS + [f"127.0.0.1:{PORT}", f"localhost:{PORT}"],
                  allowed_origins=["https://claude.ai", "https://claude.com"] + [f"{s}://{h}" for h in HOSTS for s in ("http", "https")]))


def tool(fn):
    """Register a blocking function as a tool. It runs in a thread, so a long transcription does not block the server."""
    @functools.wraps(fn)
    async def run(*args, **kwargs):
        return await anyio.to_thread.run_sync(functools.partial(fn, *args, **kwargs))
    return mcp.tool()(run)


@tool
def sync_status(title: str) -> dict:
    """Compare the position of a book in the audiobook (Audiobookshelf) and on the e-reader (CrossPoint). Changes nothing.
    title: title of the audiobook or a part of it. Returns both places, the text at the audiobook position and how many
    pages the audiobook is ahead. May take some seconds if this part is not transcribed yet."""
    return service.status(title)


@tool
def sync_to_reader(title: str, confirm: bool = False, chapter: str = "", accept_match: bool = False) -> dict:
    """Continue reading where the audiobook was paused: puts the e-reader to the audiobook position, a little earlier so the
    last pages are repeated. Without confirm=true only a preview. The place is always found by the spoken words, never by
    percent and never by chapter numbers; without a certain match nothing is written. Always pass on warnings and hints.
    chapter: only if the user says that the narrator has just announced the beginning of this chapter ("14", "Prologue").
    Then the reader is put to the beginning of that chapter without transcription. Otherwise leave it empty.
    accept_match: if the result contains suggested_epub, ask the user and repeat with true."""
    if chapter.strip():
        return service.to_chapter(title, chapter.strip(), confirm, _actor.get())
    return service.to_reader(title, confirm, accept_match, _actor.get())


@tool
def sync_to_audiobook(title: str, confirm: bool = False, accept_match: bool = False) -> dict:
    """Continue listening where the e-reader is: puts the audiobook to the position the reader has uploaded with Sync Progress,
    a little earlier. Without confirm=true only a preview. audio_file_mark names the chapter mark of the audio file for jumping
    there by hand; it is not the chapter of the book. Always pass on warnings and hints."""
    return service.to_audiobook(title, confirm, accept_match, _actor.get())


@tool
def list_books(query: str = "") -> dict:
    """Audiobooks in Audiobookshelf, optionally filtered by title or author, with the EPUB each one is paired with."""
    return service.list_books(query)


@tool
def unpair(title: str) -> dict:
    """Forget which EPUB belongs to an audiobook, if the wrong one was accepted. Only if the user asks for it."""
    return service.unpair(title, _actor.get())


@tool
def transcription_status() -> dict:
    """Progress of the transcription in advance: finished and running audiobooks, what is next, why it pauses, days left."""
    return service.transcription()


@tool
def transcription_add(title: str, first: bool = False) -> dict:
    """Transcribe an audiobook in advance. first=true puts it to the front of the queue."""
    return service.transcription_add(title, first, _actor.get())


@tool
def transcription_remove(title: str) -> dict:
    """Take an audiobook off the manual transcription list. What is already transcribed stays."""
    return service.transcription_remove(title, _actor.get())


# ---------------------------------------------------------------- who may call
class Auth:
    """ASGI middleware: every request except /healthz has to prove who it is."""

    def __init__(self, app):
        self.app = app
        if AUTH_MODE == "token":
            self._token = secret("mcp_token")
            if len(self._token) < 24:
                raise SystemExit("secrets/mcp_token is too short, use at least 24 characters (openssl rand -hex 32)")
        elif AUTH_MODE == "cloudflare":
            if not (TEAM and AUD and EMAILS):
                raise SystemExit("AUTH_MODE=cloudflare needs CF_ACCESS_TEAM_DOMAIN, CF_ACCESS_AUD and ALLOWED_EMAILS")
            from jwt import PyJWKClient
            self._keys = PyJWKClient(f"https://{TEAM}/cdn-cgi/access/certs", cache_keys=True, lifespan=3600)
        else:
            raise SystemExit("AUTH_MODE must be token or cloudflare")

    def actor(self, headers: dict) -> Optional[str]:
        bearer = headers.get("authorization", "").removeprefix("Bearer ").strip()
        if AUTH_MODE == "token":
            return "token" if bearer and hmac.compare_digest(bearer.encode(), self._token.encode()) else None
        import jwt
        token = headers.get("cf-access-jwt-assertion") or bearer
        if not token:
            return None
        try:
            key = self._keys.get_signing_key_from_jwt(token).key
            claims = jwt.decode(token, key, algorithms=["RS256"], audience=AUD, issuer=f"https://{TEAM}",
                                options={"require": ["exp", "iat", "aud", "iss"]})
        except Exception:
            return None
        email = str(claims.get("email", "")).lower()
        return email if email in EMAILS else None

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        if scope["path"] == "/healthz":
            return await self._answer(send, 200, b"ok")
        actor = self.actor({k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]})
        if actor is None:
            return await self._answer(send, 401, b"unauthorized")
        _actor.set(actor)
        return await self.app(scope, receive, send)

    @staticmethod
    async def _answer(send, status: int, body: bytes):
        await send({"type": "http.response.start", "status": status, "headers": [(b"content-type", b"text/plain")]})
        await send({"type": "http.response.body", "body": body})


def keep_jobs_current():
    """Tell the transcriber once an hour what to work on. Writes nothing else."""
    sleep(20)
    while True:
        try:
            service.push_jobs()
        except Exception as e:
            log.warning("transcription list not updated: %s", e if isinstance(e, SyncError) else type(e).__name__)
        sleep(3600)


class NoHealthz(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        return "/healthz" not in record.getMessage()


if __name__ == "__main__":
    logging.getLogger("uvicorn.access").addFilter(NoHealthz())
    threading.Thread(target=keep_jobs_current, daemon=True).start()
    uvicorn.run(Auth(mcp.streamable_http_app()), host="0.0.0.0", port=PORT, log_level="info")
