"""Accounts for the hosted site, with NO database.

WHY: free hosts wipe their disk on every restart, so anything stored in a file or SQLite
database would delete everybody's account. Instead an account is a signed, self-contained
token that the person keeps:

    sign-in key   =  <payload>.<signature>          (typed once, then kept in a cookie)
    upload key    =  <payload>.<other signature>    (goes in the uploader; cannot sign in)

`payload` is the account id and display name. The signatures are HMAC-SHA256 over the payload with
a secret that only the server knows (PITWALL_SECRET), using a different label for each purpose, so
the upload key cannot be turned into a sign-in key. Keep the secret the same across restarts and
every key keeps working; change it and every key stops working.

TRADE-OFFS (honest ones): there is no password reset (lose the key = make a new account), and the
server cannot list or count accounts. Bad accounts are blocked by id (PITWALL_BLOCKED).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
from dataclasses import dataclass

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _\-]{1,19}$")
LOGIN, INGEST = b"pitwall-login-v1", b"pitwall-ingest-v1"


@dataclass(frozen=True, slots=True)
class Account:
    id: str
    name: str


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


class AccountAuthority:
    def __init__(self, secret: str, blocked: set[str] | frozenset[str] = frozenset()) -> None:
        if len(secret) < 16:
            raise ValueError("the secret must be at least 16 characters")
        self._key = secret.encode("utf-8")
        self.blocked = frozenset(blocked)

    def _sig(self, label: bytes, payload: str) -> str:
        return _b64(hmac.new(self._key, label + b"." + payload.encode(), hashlib.sha256).digest()[:24])

    # ---- creating -------------------------------------------------------
    @staticmethod
    def valid_name(name: str) -> bool:
        return bool(NAME_RE.match(name or ""))

    def create(self, name: str) -> tuple[Account, str, str]:
        """Returns (account, sign_in_key, upload_key). The caller shows both to the person once."""
        name = (name or "").strip()
        if not self.valid_name(name):
            raise ValueError("name must be 2-20 letters, numbers, spaces, - or _")
        acct = Account(secrets.token_hex(6), name)
        payload = _b64(json.dumps({"i": acct.id, "n": acct.name}, separators=(",", ":")).encode())
        return acct, f"{payload}.{self._sig(LOGIN, payload)}", f"{payload}.{self._sig(INGEST, payload)}"

    def upload_key_for(self, login_key: str) -> str | None:
        acct = self.verify(login_key, LOGIN)
        if acct is None:
            return None
        payload = login_key.split(".", 1)[0]
        return f"{payload}.{self._sig(INGEST, payload)}"

    # ---- checking -------------------------------------------------------
    def verify(self, key: str, purpose: bytes) -> Account | None:
        if not isinstance(key, str) or key.count(".") != 1 or len(key) > 300:
            return None
        payload, sig = key.split(".", 1)
        if not hmac.compare_digest(sig.encode(), self._sig(purpose, payload).encode()):
            return None
        try:
            data = json.loads(_unb64(payload))
            acct = Account(str(data["i"]), str(data["n"]))
        except (ValueError, KeyError, TypeError):
            return None
        if not re.fullmatch(r"[0-9a-f]{12}", acct.id) or not self.valid_name(acct.name):
            return None
        return None if acct.id in self.blocked else acct

    def login(self, key: str) -> Account | None:
        return self.verify(key.strip() if isinstance(key, str) else key, LOGIN)

    def ingest(self, key: str) -> Account | None:
        return self.verify(key.strip() if isinstance(key, str) else key, INGEST)
