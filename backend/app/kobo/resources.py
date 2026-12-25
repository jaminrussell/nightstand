"""`GET /v1/initialization` (section 5.2).

`BASELINE` is used only until the first good answer from Kobo, which is then saved. It lists the
public endpoints of the store API; it is not a copy of another project's table.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import httpx

from app.config import Settings
from app.db import Database, get_setting, set_setting
from app.kobo.store_proxy import STORE, StoreProxy, json_body

log = logging.getLogger(__name__)

READING_SERVICES = "https://readingservices.kobo.com"
SAVED_KEY = "kobo.resources"
API_TOKEN_HEADER = {"x-kobo-apitoken": "e30="}

BASELINE: dict[str, Any] = {
    "account_page": "https://www.kobo.com/account/settings",
    "add_device": f"{STORE}/v1/user/add-device",
    "add_entitlement": f"{STORE}/v1/library/{{RevisionIds}}",
    "affiliaterequest": f"{STORE}/v1/affiliate",
    "assets": f"{STORE}/v1/assets",
    "autocomplete": f"{STORE}/v1/products/autocomplete",
    "book": f"{STORE}/v1/products/books/{{ProductId}}",
    "categories": f"{STORE}/v1/categories",
    "category": f"{STORE}/v1/categories/{{CategoryId}}",
    "configuration_data": f"{STORE}/v1/configuration",
    "content_access_book": f"{STORE}/v1/products/books/{{ProductId}}/access",
    "daily_deal": f"{STORE}/v1/products/dailydeal",
    "deals": f"{STORE}/v1/deals",
    "delete_entitlement": f"{STORE}/v1/library/{{Ids}}",
    "delete_tag": f"{STORE}/v1/library/tags/{{TagId}}",
    "delete_tag_items": f"{STORE}/v1/library/tags/{{TagId}}/items/delete",
    "device_auth": f"{STORE}/v1/auth/device",
    "device_refresh": f"{STORE}/v1/auth/refresh",
    "dictionary_host": "https://ereaderfiles.kobo.com",
    "discovery_host": "https://discovery.kobobooks.com",
    "exchange_auth": f"{STORE}/v1/auth/exchange",
    "featured_lists": f"{STORE}/v1/products/featured",
    "get_tests_request": f"{STORE}/v1/analytics/gettests",
    "image_host": "https://cdn.kobo.com/book-images/",
    "image_url_quality_template": (
        "https://cdn.kobo.com/book-images/{ImageId}/{Width}/{Height}/{Quality}/{IsGreyscale}/"
        "image.jpg"
    ),
    "image_url_template": (
        "https://cdn.kobo.com/book-images/{ImageId}/{Width}/{Height}/false/image.jpg"
    ),
    "library_book": f"{STORE}/v1/user/library/books/{{LibraryItemId}}",
    "library_items": f"{STORE}/v1/user/library",
    "library_metadata": f"{STORE}/v1/library/{{Ids}}/metadata",
    "library_prices": f"{STORE}/v1/user/library/previews/prices",
    "library_sync": f"{STORE}/v1/library/sync",
    "oauth_host": "https://oauth.kobo.com",
    "post_analytics_event": f"{STORE}/v1/analytics/event",
    "product_prices": f"{STORE}/v1/products/{{ProductIds}}/prices",
    "product_recommendations": f"{STORE}/v1/products/{{ProductId}}/recommendations",
    "product_reviews": f"{STORE}/v1/products/{{ProductIds}}/reviews",
    "products": f"{STORE}/v1/products",
    "rating": f"{STORE}/v1/products/{{ProductId}}/rating/{{Rating}}",
    "reading_services_host": READING_SERVICES,
    "reading_state": f"{STORE}/v1/library/{{Ids}}/state",
    "related_items": f"{STORE}/v1/products/{{Id}}/related",
    "rename_tag": f"{STORE}/v1/library/tags/{{TagId}}",
    "search": f"{STORE}/v1/products/search",
    "social_authorization_host": "https://social.kobobooks.com:8443",
    "social_host": "https://social.kobobooks.com",
    "store_home": "www.kobo.com/{region}/{language}",
    "store_host": "www.kobo.com",
    "store_search": "https://www.kobo.com/{region}/{language}/Search?Query={query}",
    "tag_items": f"{STORE}/v1/library/tags/{{TagId}}/Items",
    "tags": f"{STORE}/v1/library/tags",
    "update_accessibility_to_preview": f"{STORE}/v1/library/{{EntitlementIds}}/preview",
    "user_loyalty_benefits": f"{STORE}/v1/user/loyalty/benefits",
    "user_platform": f"{STORE}/v1/user/platform",
    "user_profile": f"{STORE}/v1/user/profile",
    "user_ratings": f"{STORE}/v1/user/ratings",
    "user_recommendations": f"{STORE}/v1/user/recommendations",
    "user_reviews": f"{STORE}/v1/user/reviews",
    "user_wishlist": f"{STORE}/v1/user/wishlist",
}


def with_our_keys(
    resources: Mapping[str, Any], public_base_url: str, base_url: str, *, proxy: bool
) -> dict[str, Any]:
    """Change only the keys that must point to this server."""
    result = dict(resources)
    result["library_sync"] = f"{base_url}/v1/library/sync"
    result["image_host"] = public_base_url
    result["image_url_template"] = (
        f"{base_url}/images/{{ImageId}}/{{Width}}/{{Height}}/false/image.jpg"
    )
    result["image_url_quality_template"] = (
        f"{base_url}/images/{{ImageId}}/{{Width}}/{{Height}}/{{Quality}}/{{IsGreyscale}}/image.jpg"
    )
    if not proxy:
        result["oauth_host"] = f"{base_url}/oauth"
    # Highlights and notes sync through this host. Add it when missing; never change it.
    result.setdefault("reading_services_host", READING_SERVICES)
    return result


@dataclass(frozen=True)
class Initialization:
    resources: dict[str, Any] | None = None
    expired: httpx.Response | None = None  # send this to the device unchanged


def _is_expired_token(body: Any) -> bool:
    status = body.get("ResponseStatus") if isinstance(body, dict) else None
    return isinstance(status, dict) and status.get("ErrorCode") == "ExpiredToken"


def _saved(conn: sqlite3.Connection) -> dict[str, Any] | None:
    text = get_setting(conn, SAVED_KEY)
    return json.loads(text) if text else None


async def initialize(
    settings: Settings,
    db: Database,
    proxy: StoreProxy,
    headers: Mapping[str, str],
    base_url: str,
    query: str = "",
) -> Initialization:
    """Sources in order: the live store, the last good answer, the baseline."""
    resources: dict[str, Any] | None = None
    if proxy.enabled:
        answer = await proxy.call("GET", "/v1/initialization", headers, query=query)
        body = json_body(answer) if answer is not None else None
        if answer is not None and _is_expired_token(body):
            return Initialization(expired=answer)
        found = body.get("Resources") if isinstance(body, dict) else None
        if answer is not None and answer.status_code == 200 and isinstance(found, dict) and found:
            resources = found
            await db.run_write(set_setting, SAVED_KEY, json.dumps(found))
    if resources is None:
        resources = await db.run_read(_saved) or BASELINE
    return Initialization(
        with_our_keys(resources, settings.public_base_url, base_url, proxy=proxy.enabled)
    )
