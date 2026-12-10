"""Who may change a node: its operator, with a password of their own.

Searching, the contact page, the status page and reading lists stay public. Changing
anything (sites, settings, the region, child regions, documents) and the address lookups
need a login: in the browser a signed session cookie, from scripts (the command-line
crawler) the password as a bearer token.

A login is required on a node that has a password, and on every node of a public
federation (GEOFED_DOMAIN set): there a node without a password refuses all changes.
A test node on one machine without either stays open, as before.

The password is set with

    python -m geofed.admin set-password --data <the node's GEOFED_DATA_DIR>

and kept as a salted PBKDF2 hash in admin.json in the data dir; GEOFED_ADMIN_PASSWORD
sets it from the environment instead (handy in docker compose).
"""
from __future__ import annotations

import argparse
import getpass
import hashlib
import hmac
import json
import os
import secrets
import sys
import time
from pathlib import Path
from typing import Any

ITERATIONS = 240_000
SESSION_HOURS = 12
COOKIE = "geofed_admin"
MIN_LENGTH = 10


def _hash(password: str, salt: bytes) -> str:
    return hashlib.pbkdf2_hmac("sha256", password.encode(), salt, ITERATIONS).hex()


class Admin:
    def __init__(self, path: str | None, public: bool, env_password: str | None = None):
        self.path = Path(path) if path else None
        self.public = public  # part of a public federation (GEOFED_DOMAIN)
        self.from_env = bool(env_password)
        self.data: dict[str, Any] = {}
        self._mtime: float | None = None
        self._reload()
        if env_password:
            salt = secrets.token_bytes(16)
            self.data.update(salt=salt.hex(), hash=_hash(env_password, salt))
        # sessions are signed with a secret that survives restarts (if there is a data dir)
        if not self.data.get("secret"):
            self.data["secret"] = secrets.token_hex(32)
            self._save()

    def _reload(self) -> None:
        """Pick up a password set with the command while the node runs."""
        if self.from_env or not self.path or not self.path.exists():
            return
        m = self.path.stat().st_mtime
        if m != self._mtime:
            self.data = json.loads(self.path.read_text(encoding="utf-8"))
            self._mtime = m

    def _save(self) -> None:
        if not self.path:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data), encoding="utf-8")
        os.chmod(tmp, 0o600)
        tmp.replace(self.path)
        self._mtime = self.path.stat().st_mtime

    @property
    def has_password(self) -> bool:
        self._reload()
        return bool(self.data.get("hash"))

    @property
    def required(self) -> bool:
        return self.public or self.has_password

    def set_password(self, password: str) -> None:
        if len(password) < MIN_LENGTH:
            raise ValueError(f"use at least {MIN_LENGTH} characters")
        salt = secrets.token_bytes(16)
        self.data.update(salt=salt.hex(), hash=_hash(password, salt), secret=secrets.token_hex(32))  # old sessions end
        self._save()

    def check_password(self, password: str) -> bool:
        if not self.has_password:
            return False
        return hmac.compare_digest(_hash(password, bytes.fromhex(self.data["salt"])), self.data["hash"])

    # ---- sessions: "<expiry>.<signature>"
    def _sign(self, payload: str) -> str:
        return hmac.new(bytes.fromhex(self.data["secret"]), payload.encode(), hashlib.sha256).hexdigest()

    def new_session(self) -> str:
        payload = str(int(time.time() + SESSION_HOURS * 3600))
        return f"{payload}.{self._sign(payload)}"

    def session_ok(self, token: str | None) -> bool:
        self._reload()
        if not token or "." not in token:
            return False
        payload, sig = token.rsplit(".", 1)
        return (hmac.compare_digest(sig, self._sign(payload)) and payload.isdigit()
                and int(payload) > time.time())

    def allowed(self, cookie: str | None, authorization: str | None) -> bool:
        if not self.required:
            return True
        if self.session_ok(cookie):
            return True
        if authorization and authorization.lower().startswith("bearer "):
            return self.check_password(authorization[7:].strip())
        return False


def main(argv: list[str] | None = None, prog: str = "python -m geofed.admin") -> None:
    ap = argparse.ArgumentParser(prog=prog, description="Manage a node's admin password.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sp = sub.add_parser("set-password", help="set or change the password (asks for it)")
    sp.add_argument("--data", required=True, help="the node's data dir (GEOFED_DATA_DIR)")
    a = ap.parse_args(argv)
    pw = getpass.getpass("New password: ")
    if pw != getpass.getpass("Again: "):
        sys.exit("the passwords differ")
    try:
        Admin(str(Path(a.data) / "admin.json"), public=False).set_password(pw)
    except ValueError as exc:
        sys.exit(str(exc))
    print(f"password set in {Path(a.data) / 'admin.json'}; logged-in sessions have ended. Restart not needed.")


if __name__ == "__main__":
    main()
