"""Settings from the environment, plus the few that an admin can change at run time.

Every caller shares one `Settings` object. An admin change edits that object in place, so a
provider that reads `settings.shelfmark_url` on each call always sees the current value.
"""

from __future__ import annotations

import ipaddress
import json
import os
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, Literal
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

if TYPE_CHECKING:
    from app.db import Database

IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network

_PRIVATE_SUFFIXES = (".localhost", ".local", ".lan", ".internal", ".home.arpa")
_LOOPBACK = ("127.0.0.1", "localhost")
_TAILNET = ipaddress.ip_network("100.64.0.0/10")

# Settings that `PATCH /api/system/settings` can change. The others need a restart.
EDITABLE = (
    "store_country",
    "languages",
    "contact_email",
    "google_books_key",
    "hardcover_token",
    "standard_ebooks_email",
    "shelfmark_url",
    "shelfmark_api_key",
    "prowlarr_url",
    "prowlarr_api_key",
    "torbox_api_key",
    "kobo_store_proxy",
)


def _default_dir(container_path: str, local_path: str) -> Path:
    """Use the container volume when it is there, and a folder in the project otherwise."""
    path = Path(container_path)
    return path if path.is_dir() and os.access(path, os.W_OK) else Path(local_path)


def _default_static() -> Path:
    container = Path("/srv/static")
    project = Path(__file__).resolve().parents[2] / "frontend" / "dist"
    return container if container.is_dir() else project


class ConfigError(RuntimeError):
    """The configuration is not safe or not usable. Startup must stop."""


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", extra="ignore", env_ignore_empty=True, validate_assignment=True
    )

    public_base_url: str = "http://127.0.0.1:8787"
    auth_mode: Literal["pin", "proxy", "none"] = "pin"
    trusted_proxies: Annotated[list[str], NoDecode] = []

    store_country: str = Field("CA", pattern=r"^[A-Z]{2}$")
    languages: Annotated[list[str], NoDecode] = ["en"]
    contact_email: str | None = None
    google_books_key: SecretStr | None = None
    hardcover_token: SecretStr | None = None
    standard_ebooks_email: SecretStr | None = None
    shelfmark_url: str | None = None
    shelfmark_api_key: SecretStr | None = None
    shelfmark_sources: Annotated[list[str], NoDecode] = []
    prowlarr_url: str | None = None
    prowlarr_api_key: SecretStr | None = None
    torbox_api_key: SecretStr | None = None
    kobo_store_proxy: bool = True
    kepubify_path: str = "/usr/local/bin/kepubify"

    # Not in the specification table, but needed to run outside the container.
    data_dir: Path = Field(default_factory=lambda: _default_dir("/data", "data"))
    drop_dir: Path = Field(default_factory=lambda: _default_dir("/drop", "data/drop"))
    # The built web app: `index.html`, `assets/`, `sw.js`, and so on.
    static_dir: Path = Field(default_factory=lambda: _default_static())
    # Extra origins for a local Vite server. Leave empty in production.
    dev_origins: Annotated[list[str], NoDecode] = []

    # AUTH_MODE=proxy: the header that holds the identity. With a Cloudflare Access team domain,
    # the signed assertion is the only accepted identity.
    proxy_identity_header: str = "Remote-User"
    cf_access_team_domain: str | None = None
    cf_access_aud: str | None = None

    @field_validator("trusted_proxies", "languages", "dev_origins", "shelfmark_sources", mode="before")
    @classmethod
    def _split_list(cls, value: Any) -> Any:
        if isinstance(value, str):
            return [part.strip() for part in value.split(",") if part.strip()]
        return value

    @field_validator("trusted_proxies")
    @classmethod
    def _check_networks(cls, value: list[str]) -> list[str]:
        for item in value:
            ipaddress.ip_network(item, strict=False)
        return value

    @field_validator("store_country", mode="before")
    @classmethod
    def _upper(cls, value: Any) -> Any:
        return value.strip().upper() if isinstance(value, str) else value

    @field_validator("languages")
    @classmethod
    def _lower(cls, value: list[str]) -> list[str]:
        return [item.lower() for item in value] or ["en"]

    @field_validator("public_base_url", "shelfmark_url", "prowlarr_url")
    @classmethod
    def _check_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip().rstrip("/")
        if not value:
            return None
        parts = urlsplit(value)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError("must be a full http or https URL")
        return value

    # -- Derived values --

    @property
    def db_path(self) -> Path:
        return self.data_dir / "app.db"

    @property
    def cookie_secure(self) -> bool:
        return self.public_base_url.startswith("https://")

    @property
    def allowed_origins(self) -> set[str]:
        parts = urlsplit(self.public_base_url)
        allowed = {f"{parts.scheme}://{parts.netloc}", *self.dev_origins}
        if parts.hostname in _LOOPBACK:  # both names are this computer
            port = f":{parts.port}" if parts.port else ""
            allowed |= {f"{parts.scheme}://{host}{port}" for host in _LOOPBACK}
        return allowed

    @property
    def trusted_networks(self) -> list[IPNetwork]:
        return [ipaddress.ip_network(item, strict=False) for item in self.trusted_proxies]

    def secret(self, name: str) -> str | None:
        """Return the plain value of a secret setting, or None when it is not set."""
        value = getattr(self, name)
        if isinstance(value, SecretStr):
            value = value.get_secret_value()
        return value or None

    def is_private_address(self) -> bool:
        host = (urlsplit(self.public_base_url).hostname or "").lower()
        if host == "localhost" or host.endswith(_PRIVATE_SUFFIXES):
            return True
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            return False
        if address.is_unspecified:
            return False
        return address.is_private or (address.version == 4 and address in _TAILNET)

    def check_startup(self) -> None:
        if self.auth_mode == "none" and not self.is_private_address():
            raise ConfigError(
                "AUTH_MODE=none needs a private PUBLIC_BASE_URL. "
                "Use AUTH_MODE=pin for an address that is open to the internet."
            )
        if self.auth_mode == "proxy" and not self.trusted_proxies:
            raise ConfigError("AUTH_MODE=proxy needs TRUSTED_PROXIES.")
        if self.cf_access_team_domain and not self.cf_access_aud:
            raise ConfigError("CF_ACCESS_TEAM_DOMAIN needs CF_ACCESS_AUD.")

    # -- Admin overrides, saved in the `settings` table --

    def public_view(self) -> dict[str, Any]:
        view: dict[str, Any] = {}
        for name in EDITABLE:
            value = getattr(self, name)
            is_secret = "SecretStr" in str(type(self).model_fields[name].annotation)
            view[name] = {"set": value is not None} if is_secret else value
        return view

    def load_overrides(self, db: Database) -> None:
        with db.read() as conn:
            rows = conn.execute("SELECT key, value FROM settings WHERE key LIKE 'config.%'")
            saved = {row["key"].removeprefix("config."): json.loads(row["value"]) for row in rows}
        for name, value in saved.items():
            if name in EDITABLE:
                setattr(self, name, value)

    def apply_overrides(self, db: Database, changes: dict[str, Any]) -> None:
        """Validate every change first, then save and apply them all."""
        unknown = sorted(set(changes) - set(EDITABLE))
        if unknown:
            raise ValueError(f"cannot change: {', '.join(unknown)}")
        clean = {k: (None if v == "" else v) for k, v in changes.items()}
        candidate = self.model_copy()
        for name, value in clean.items():
            setattr(candidate, name, value)
        with db.write() as conn:
            conn.executemany(
                "INSERT INTO settings (key, value) VALUES (?, ?) "
                "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                [(f"config.{name}", json.dumps(value)) for name, value in clean.items()],
            )
        for name in clean:
            setattr(self, name, getattr(candidate, name))


@lru_cache
def get_settings() -> Settings:
    return Settings()
