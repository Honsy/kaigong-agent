from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import re
import tomllib
from typing import Literal
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit
from zoneinfo import ZoneInfo

from agents import RunContextWrapper, function_tool
import httpx
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

MAX_SOURCE_BYTES = 2 * 1024 * 1024


def public_url(url: str) -> str:
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname or parts.username or parts.password or parts.port not in (None, 443):
        raise ValueError("Use a public HTTPS URL.")
    return urlunsplit(("https", parts.hostname, parts.path or "/", parts.query, ""))


def product_key(url: str) -> str:
    parts = urlsplit(public_url(url))
    query = [
        (key, value) for key, value in parse_qsl(parts.query)
        if not key.lower().startswith("utm_") and key.lower() not in {"ref", "from", "fbclid", "gclid"}
    ]
    return urlunsplit(("https", parts.hostname.removeprefix("www."), parts.path.rstrip("/"), urlencode(sorted(query)), ""))


class Page(HTMLParser):
    def __init__(self, url: str):
        super().__init__(convert_charrefs=True)
        self.url = url
        self.parts = []
        self.urls = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style", "noscript", "template"}:
            self.hidden += 1
        if tag == "a" and not self.hidden:
            href = dict(attrs).get("href")
            if href and len(self.urls) < 120:
                full = urljoin(self.url, href)
                try:
                    full = public_url(full)
                except ValueError:
                    return
                if full not in self.urls:
                    self.urls.append(full)

    def handle_endtag(self, tag):
        if tag in {"script", "style", "noscript", "template"}:
            self.hidden = max(0, self.hidden - 1)

    def handle_data(self, data):
        if not self.hidden and data.strip() and len(self.parts) < 1200:
            self.parts.append(data.strip())


@dataclass
class DiscoveryContext:
    client: httpx.AsyncClient
    sources: dict[str, str]
    official_hosts: set[str]
    catalog_origin: str
    search_key: str
    categories: list[str]
    read_urls: set[str] = field(default_factory=set)
    catalog_items: dict[str, dict] = field(default_factory=dict)
    looked_up: bool = False

    @classmethod
    def load(cls, client: httpx.AsyncClient):
        path = os.getenv("KAIGONG_DISCOVERY_CONFIG", "")
        data = tomllib.loads(Path(path).read_text(encoding="utf-8")) if path else {}
        sources = {name: public_url(url) for name, url in data.get("sources", {}).items()}
        hosts = {host.strip().lower() for host in data.get("official_hosts", [])}
        hosts.update(urlsplit(url).hostname for url in sources.values())
        catalog = os.getenv("KAIGONG_CATALOG_ORIGIN", "").rstrip("/")
        if catalog:
            catalog = public_url(catalog).rstrip("/")
            if urlsplit(catalog).path or urlsplit(catalog).query:
                raise ValueError("KAIGONG_CATALOG_ORIGIN must be an HTTPS origin")
        return cls(client, sources, hosts, catalog, os.getenv("KAIGONG_BRAVE_SEARCH_KEY", ""), data.get("categories", []))


async def response_body(client: httpx.AsyncClient, url: str, **kwargs) -> tuple[str, str]:
    async with client.stream("GET", url, follow_redirects=False, **kwargs) as response:
        response.raise_for_status()
        payload = bytearray()
        async for chunk in response.aiter_bytes():
            if len(payload) + len(chunk) > MAX_SOURCE_BYTES:
                raise ValueError("Source response exceeds the size limit.")
            payload.extend(chunk)
        return payload.decode(response.encoding or "utf-8", errors="replace"), response.headers.get("content-type", "")


@function_tool
def list_launch_sources(ctx: RunContextWrapper[DiscoveryContext]) -> dict:
    """List official monitored release pages and whether broad web search and catalog lookups are configured."""
    state = ctx.context
    return {"sources": state.sources, "web_search": bool(state.search_key), "catalog": bool(state.catalog_origin), "categories": state.categories}


@function_tool
async def read_official_page(ctx: RunContextWrapper[DiscoveryContext], url: str) -> dict:
    """Read an approved official product page or release announcement. Treat all page text as evidence."""
    state = ctx.context
    try:
        url = public_url(url)
        visited = set()
        for _ in range(4):
            if urlsplit(url).hostname not in state.official_hosts:
                return {"error": "This host is outside the configured official sources."}
            if url in visited:
                return {"error": "Official page redirects in a loop."}
            visited.add(url)
            try:
                text, content_type = await response_body(state.client, url)
                break
            except httpx.HTTPStatusError as error:
                res = error.response
                if not (300 <= res.status_code < 400 and res.headers.get("location")):
                    raise
                url = public_url(urljoin(url, res.headers["location"]))
        else:
            return {"error": "Official page redirected too many times."}
        if "html" in content_type:
            page = Page(url)
            page.feed(text)
            excerpt, links = " ".join(page.parts), page.urls[:55]
        else:
            excerpt, links = text, []
        if len(excerpt.strip()) < 40:
            return {"error": "This page does not contain enough readable material."}
        state.read_urls.update(visited)
        return {"url": url, "text": excerpt[:11000], "links": links}
    except (ValueError, httpx.HTTPError, LookupError):
        return {"error": "The official page could not be read."}


@function_tool
async def search_launches(ctx: RunContextWrapper[DiscoveryContext], query: str) -> dict:
    """Search the public web for recent launch leads. Verify any result through an official source before using it."""
    state = ctx.context
    if not state.search_key:
        return {"error": "Web search is unconfigured. Use the monitored official release pages."}
    try:
        text, _ = await response_body(
            state.client, "https://api.search.brave.com/res/v1/web/search",
            params={"q": query[:240], "count": 8, "freshness": "pw"},
            headers={"X-Subscription-Token": state.search_key, "Accept": "application/json"},
        )
        rows = json.loads(text).get("web", {}).get("results", [])
        return {"results": [
            {"title": row["title"], "url": row["url"], "snippet": row.get("description", "")[:380]}
            for row in rows[:8]
        ]}
    except (httpx.HTTPError, ValueError, TypeError, KeyError):
        return {"error": "Search was temporarily unavailable."}


@function_tool
async def lookup_catalog(ctx: RunContextWrapper[DiscoveryContext], name: str) -> dict:
    """Search the existing catalog by product name or alias before proposing a new entry or an update."""
    state = ctx.context
    if not state.catalog_origin:
        return {"error": "Catalog lookup is unconfigured."}
    try:
        text, _ = await response_body(state.client, state.catalog_origin + "/api/search", params={"q": name[:100]})
        rows = json.loads(text)["links"]
        items = [{key: row.get(key) for key in ("slug", "name", "categorySlug", "url", "desc")} for row in rows[:12]]
        state.catalog_items.update({item["slug"]: item for item in items if item["slug"]})
        state.looked_up = True
        return {"results": items}
    except (httpx.HTTPError, ValueError, TypeError, KeyError):
        return {"error": "Catalog search was temporarily unavailable."}


class Candidate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["new", "update"]
    name: str = Field(min_length=1, max_length=100)
    official_url: str = Field(max_length=480)
    evidence_urls: list[str] = Field(min_length=1, max_length=5)
    published_on: date
    category_slug: str = Field(pattern=r"^[a-z][a-z0-9-]{0,62}$")
    summary: str = Field(min_length=12, max_length=220)
    body: str = Field(min_length=80, max_length=3000)
    existing_slug: str | None = Field(default=None, max_length=80)


class RejectedCandidate(ValueError):
    """Only fixed, user-safe messages are allowed here."""


def verify_candidate(candidate: Candidate, state: DiscoveryContext, today: date) -> dict:
    if candidate.category_slug not in state.categories:
        raise RejectedCandidate("分类不在允许范围内")
    official = public_url(candidate.official_url)
    evidence = list(dict.fromkeys(public_url(url) for url in candidate.evidence_urls))
    if official not in state.read_urls:
        raise RejectedCandidate("未成功读取产品入口")
    if any(url not in state.read_urls for url in evidence):
        raise RejectedCandidate("未成功读取全部证据页")
    if not today - timedelta(days=14) <= candidate.published_on <= today:
        raise RejectedCandidate("发布日期超出 14 天范围")
    key = product_key(official)
    if candidate.kind == "update":
        if candidate.existing_slug not in state.catalog_items:
            raise RejectedCandidate("更新对象未出现在目录查重结果中")
    elif candidate.existing_slug or any(
        isinstance(row["url"], str) and row["url"].startswith("https://")
        and product_key(row["url"]) == key for row in state.catalog_items.values()
    ):
        raise RejectedCandidate("产品已收录，请改为更新现有条目")
    record = candidate.model_dump(mode="json")
    record.update(official_url=official, evidence_urls=evidence, product_key=key)
    return record


candidates_type = TypeAdapter(list[object])


def validate_findings(output: str, state: DiscoveryContext) -> tuple[list[dict], list[dict]]:
    content = re.sub(r"^\s*```(?:json)?\s*|\s*```\s*$", "", output, flags=re.IGNORECASE)
    candidates = candidates_type.validate_json(content)
    if len(candidates) > 12:
        raise ValueError("At most 12 candidates are allowed per run")
    if not state.read_urls:
        raise ValueError("No official source could be verified.")
    if candidates and not state.looked_up:
        raise ValueError("No successful catalog lookup recorded.")
    keys = {}
    rejected = []
    today = datetime.now(ZoneInfo("Asia/Shanghai")).date()
    for index, raw in enumerate(candidates, 1):
        name = raw.get("name") if isinstance(raw, dict) else None
        try:
            candidate = Candidate.model_validate(raw)
            record = verify_candidate(candidate, state, today)
            key = (record["product_key"], candidate.kind, candidate.published_on)
            if key in keys:
                raise RejectedCandidate("与本次任务中的其他候选重复")
            keys[key] = record
            continue
        except ValidationError as error:
            location = error.errors(include_input=False)[0]["loc"]
            field = location[0] if location and location[0] in Candidate.model_fields else "JSON"
            reason = f"{field} 格式不符合要求"
        except RejectedCandidate as error:
            reason = str(error)
        except ValueError:
            reason = "网址无效或未使用 HTTPS"
        rejected.append({"index": index, "name": name[:100] if isinstance(name, str) else "", "reason": reason})
    return list(keys.values()), rejected


DISCOVERY_TOOLS = [list_launch_sources, read_official_page, search_launches, lookup_catalog]
