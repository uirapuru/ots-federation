"""Optional token API on the management routes, for automation. Off by default.

When OTS_FEDERATION_API_TOKEN_FILE names a readable file holding an ASCII token of at least
MIN_TOKEN_LENGTH characters, a request with "Authorization: Bearer <token>" reaches the routes
registered with token=True (changes, /state, /connection, /export-ca) without an OTS session and
without the screen's CSRF token. Every other route (/backup with the CA private key, /ui, /probe,
/diag, /drops, /config) stays session-only. The token is compared in constant time and re-read on
every request, so rotating the file needs no restart. When the feature is on, a bearer request
never falls back to the session: a wrong token or an unreadable file is a 401. When it is off, the
Authorization header is ignored (a proxy may add one) and the session decides.

The token holder names the person it acts for in X-Federation-Actor. The plugin does not verify
it: the change is logged and stored as "<prefix>:<actor>" (prefix from
OTS_FEDERATION_API_ACTOR_PREFIX, default "api", never "ots", which marks session changes).
"""

from __future__ import annotations

import hmac
import logging
import re
from functools import wraps
from pathlib import Path
from typing import Callable, Mapping

from flask import request

logger = logging.getLogger(__name__)

TOKEN_FILE_ENV = "OTS_FEDERATION_API_TOKEN_FILE"
ACTOR_PREFIX_ENV = "OTS_FEDERATION_API_ACTOR_PREFIX"
DEFAULT_ACTOR_PREFIX = "api"
MIN_TOKEN_LENGTH = 32
ACTOR_HEADER = "X-Federation-Actor"
DEFAULT_ACTOR = "token"
ACTOR_PATTERN = re.compile(r"^[A-Za-z0-9_.@-]{1,64}$")
PREFIX_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
_ENVIRON_ACTOR = "ots_federation.token_actor"
BEARER = "bearer "
RESERVED_PREFIXES = frozenset({"ots"})


def token_source(env: Mapping[str, str]) -> Callable[[], str | None] | None:
    """None when the feature is off; otherwise a function returning the current token, or None
    when the file is missing, unreadable, too short or not ASCII (then every bearer request is
    refused). A problem is logged once, when it appears, not on every request."""
    path = (env.get(TOKEN_FILE_ENV) or "").strip()
    if not path:
        return None
    last_problem: list[str | None] = [None]

    def problem(message: str | None) -> None:
        if message != last_problem[0]:
            if message is not None:
                logger.error("Federation token API: %s", message)
            elif last_problem[0] is not None:
                logger.info("Federation token API: token file %s is usable again.", path)
            last_problem[0] = message

    def read() -> str | None:
        try:
            token = Path(path).read_text(encoding="ascii").strip()
        except (OSError, UnicodeDecodeError) as error:
            problem(f"token file {path} cannot be read ({type(error).__name__}); requests refused.")
            return None
        if len(token) < MIN_TOKEN_LENGTH:
            problem(f"token in {path} is shorter than {MIN_TOKEN_LENGTH} characters; requests refused.")
            return None
        problem(None)
        return token

    return read


def actor_prefix(env: Mapping[str, str]) -> str:
    prefix = (env.get(ACTOR_PREFIX_ENV) or "").strip()
    if not PREFIX_PATTERN.fullmatch(prefix) or prefix.lower() in RESERVED_PREFIXES:
        return DEFAULT_ACTOR_PREFIX
    return prefix


def token_actor() -> str | None:
    """The actor of the current request when it came in with a valid token. Kept in the WSGI
    environ of this request: flask.g may be shared with other requests through an app context."""
    return request.environ.get(_ENVIRON_ACTOR)


def guard(admin_guard, source: Callable[[], str | None] | None, refuse: Callable[[int, str], object]):
    """Guard for a route open to the token API: a bearer request is checked against the token,
    any other goes to admin_guard unchanged. With the feature off (source None) the header is
    ignored and the session decides."""

    def wrap(view):
        by_session = admin_guard(view)

        @wraps(view)
        def wrapped(*args, **kwargs):
            request.environ.pop(_ENVIRON_ACTOR, None)
            header = request.headers.get("Authorization", "")
            if source is None or not header.lower().startswith(BEARER):
                return by_session(*args, **kwargs)
            expected = source()
            given = header[len(BEARER):].strip()
            if expected is None or not given.isascii() or \
                    not hmac.compare_digest(given.encode("ascii"), expected.encode("ascii")):
                logger.warning("Federation: %s %s refused, bad token or token file problem",
                               request.method, request.path)
                return refuse(401, "token_refused")
            actor = (request.headers.get(ACTOR_HEADER) or DEFAULT_ACTOR).strip()
            if not ACTOR_PATTERN.fullmatch(actor):
                return refuse(422, "bad_actor")
            request.environ[_ENVIRON_ACTOR] = actor
            return view(*args, **kwargs)

        return wrapped

    return wrap
