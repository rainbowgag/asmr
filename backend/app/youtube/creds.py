"""Which Google OAuth client to use.

Two kinds can be configured side by side:
  web     "Web application" client: redirect URI + authorised domain (Google brand verification)
  device  "TVs and Limited Input devices" client: the panel shows a code, the user enters it on
          google.com/device -- no redirect URI, no domain, no public pages needed
A channel's refresh token only works with the client that issued it (Tokens.client)."""
from __future__ import annotations

from .. import settings_store

WEB, DEVICE = "web", "device"
_KEYS = {WEB: ("client_id", "google_client_secret"),
         DEVICE: ("device_client_id", "google_device_client_secret")}


def get(db, kind: str) -> tuple[str | None, str | None]:
    id_key, secret_name = _KEYS.get(kind, _KEYS[WEB])
    return settings_store.get(db, "youtube").get(id_key) or None, settings_store.get_secret(db, secret_name)


def configured(db, kind: str) -> bool:
    cid, secret = get(db, kind)
    return bool(cid and secret)


def any_configured(db) -> bool:
    return configured(db, WEB) or configured(db, DEVICE)


def put(db, kind: str, client_id: str, client_secret: str | None) -> None:
    id_key, secret_name = _KEYS[kind]
    settings_store.put(db, "youtube", {id_key: client_id})
    if client_secret:
        settings_store.put_secret(db, secret_name, client_secret.strip())
