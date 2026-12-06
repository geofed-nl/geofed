"""Who runs this node, and how its crawler introduces itself.

Every node has an owner: the contact details are shown on the node's /contact page,
on the status page of the regions above it, and (on a crawl node) in the crawler's
User-Agent, so the owner of a crawled website knows whom to ask.

The User-Agent can be set by hand. Left empty, it is built from the contact details:
    geofed-crawler/0.1 (+https://www.vught.nl/zoeken; zoeken@vught.nl)
and without contact details the crawl config's "user_agent" is used.

Saved as settings.json in the node's data dir (GEOFED_SETTINGS_FILE).
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

PRODUCT = "geofed-crawler/0.1"
EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
HEADER_SAFE = re.compile(r"^[\x20-\x7e]*$")  # what an HTTP header may carry
FIELDS = ("name", "organisation", "email", "phone", "website", "user_agent")


class SettingsIn(BaseModel):
    name: str = Field("", max_length=120)          # contact person
    organisation: str = Field("", max_length=120)
    email: str = Field("", max_length=200)
    phone: str = Field("", max_length=40)
    website: str = Field("", max_length=300)
    user_agent: str = Field("", max_length=300)    # empty: built from the contact details


class SettingsError(ValueError):
    pass


class NodeSettings:
    def __init__(self, path: str | None, node_url: str, fallback_ua: str):
        self.path = Path(path) if path else None
        self.node_url = node_url.rstrip("/")
        self.fallback_ua = fallback_ua          # the crawl config's user_agent
        self.values = {k: "" for k in FIELDS}
        if self.path and self.path.exists():
            data = json.loads(self.path.read_text(encoding="utf-8"))
            self.values.update({k: str(data.get(k) or "") for k in FIELDS})

    @property
    def contact(self) -> dict[str, str]:
        return {k: self.values[k] for k in FIELDS if k != "user_agent"}

    def has_contact(self) -> bool:
        return bool(self.values["email"] or self.values["website"])

    def generated_user_agent(self) -> str | None:
        """The User-Agent built from the contact details, if there are any."""
        if not self.has_contact():
            return None
        link = self.values["website"] or f"{self.node_url}/contact"
        email = self.values["email"]
        parts = [f"+{link}"] + ([email] if email and HEADER_SAFE.match(email) else [])
        return f"{PRODUCT} ({'; '.join(parts)})"

    def user_agent(self) -> str:
        return self.values["user_agent"] or self.generated_user_agent() or self.fallback_ua

    def ua_source(self) -> str:
        return ("custom" if self.values["user_agent"] else
                "contact" if self.has_contact() else "config")

    def public(self) -> dict[str, Any]:
        return {**self.values, "effective_user_agent": self.user_agent(), "user_agent_source": self.ua_source(),
                "generated_user_agent": self.generated_user_agent(), "contact_page": f"{self.node_url}/contact"}

    def update(self, body: SettingsIn) -> dict[str, Any]:
        v = {k: getattr(body, k).strip() for k in FIELDS}
        if v["email"] and not EMAIL.match(v["email"]):
            raise SettingsError("e-mail: geen geldig adres")
        if v["website"] and not re.match(r"^https?://\S+$", v["website"]):
            raise SettingsError("website: moet beginnen met http:// of https://")
        if v["user_agent"] and not HEADER_SAFE.match(v["user_agent"]):
            raise SettingsError("user agent: alleen gewone tekens (ASCII), geen regeleinden")
        if v["user_agent"] and not re.search(r"https?://|@", v["user_agent"]):
            raise SettingsError("user agent: zet er een website of e-mailadres in, zodat beheerders "
                                "van websites weten wie ze kunnen aanspreken")
        self.values = v
        if self.path:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(v, ensure_ascii=False, indent=1), encoding="utf-8")
            tmp.replace(self.path)
        return self.public()
