"""Direct scraper for Blizzard's public career-profile page.

OverFast (api.py) gets its data the same way - scraping this same page - but
caches it behind a revalidation check that can get stuck stale (see readme
discussion). This module re-derives the identical data straight from the
source, in the same shapes api.py's extract_ranks()/extract_hero_stats()
already expect, so it's a drop-in alternative when OverFast is stale.

No third-party HTML parser dependency: the page markup is simple, static,
and server-rendered (verified by hand), so plain regex is enough and avoids
adding lxml/selectolax/bs4 to a four-dependency project.
"""
import asyncio
import re
import unicodedata

import httpx

CAREER_URL = "https://overwatch.blizzard.com/en-us/career/{battletag}/"
_HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
_RETRIES = 3
_RETRY_DELAY = 3

_ROLE_ICON_TO_KEY = {"tank": "tank", "offense": "damage", "support": "support"}
_MODE_CLASS = {"quickplay": "quickPlay-view", "competitive": "competitive-view"}


async def fetch_career_html(client: httpx.AsyncClient, battletag: str) -> str | None:
    """Single ~2MB page fetch with no CDN/cache in front of it, so transient
    network hiccups are expected - retry a few times before giving up."""
    url = CAREER_URL.format(battletag=battletag)
    for attempt in range(_RETRIES):
        try:
            resp = await client.get(url, headers=_HEADERS, follow_redirects=True)
        except httpx.TransportError:
            if attempt == _RETRIES - 1:
                return None
            await asyncio.sleep(_RETRY_DELAY)
            continue
        if resp.status_code == 200:
            return resp.text
        if resp.status_code in (429, 500, 502, 503, 504) and attempt < _RETRIES - 1:
            await asyncio.sleep(_RETRY_DELAY)
            continue
        return None
    return None


def _slugify(text: str) -> str:
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if not unicodedata.combining(c))
    text = re.sub(r"[.:']", "", text.lower())
    return re.sub(r"[^a-z0-9]+", "_", text).strip("_")


def _slugify_hero(name: str) -> str:
    text = unicodedata.normalize("NFKD", name)
    text = "".join(c for c in text if not unicodedata.combining(c))
    text = re.sub(r"[.:']", "", text.lower())
    text = re.sub(r"[^a-z0-9]+", "-", text).strip("-")
    return re.sub(r"-+", "-", text)


def _parse_value(raw: str):
    raw = raw.strip()
    if not raw or raw == "-":
        return None
    if re.fullmatch(r"\d{1,3}(:\d{2}){1,2}", raw):
        parts = [int(p) for p in raw.split(":")]
        seconds = 0
        for p in parts:
            seconds = seconds * 60 + p
        return seconds
    pct = raw.endswith("%")
    cleaned = raw.rstrip("%").replace(",", "")
    try:
        if pct or "." in cleaned:
            return float(cleaned)
        return int(cleaned)
    except ValueError:
        return raw


def _extract_mode_section(html: str, mode: str) -> str | None:
    """Slice out the PC ('mouseKeyboard-view') block for the given mode,
    stopping before the console ('controller-view') duplicate section."""
    pc_start = html.find("mouseKeyboard-view Profile-view")
    console_start = html.find("controller-view Profile-view")
    if pc_start == -1:
        return None
    pc_html = html[pc_start: console_start if console_start != -1 else len(html)]

    # The bare mode class (e.g. "competitive-view") also appears earlier on the
    # page, on the "Top Heroes" summary widget - which for both modes sits
    # before the real quickplay stats section. Matching that first occurrence
    # sent the "Career Stats" search below into quickplay's section instead of
    # the requested mode's, so competitive stats came back as quickplay's.
    # The "stats <mode>-view" prefix only matches the real Career Stats section.
    mode_marker = f"stats {_MODE_CLASS[mode]}"
    idx = pc_html.find(mode_marker)
    if idx == -1:
        return None
    heading_idx = pc_html.find("Career Stats", idx)
    if heading_idx == -1:
        return None
    select_end = pc_html.index("</select>", heading_idx)

    other_marker = f"stats {_MODE_CLASS['competitive' if mode == 'quickplay' else 'quickplay']}"
    next_section = pc_html.find(other_marker, select_end)
    return pc_html[select_end: next_section if next_section != -1 else len(pc_html)]


def _hero_options(html: str, mode: str) -> dict[str, str]:
    """Map dropdown option value -> hero slug ('0' -> 'all-heroes') for the
    hero-select immediately preceding the given mode's stats."""
    pc_start = html.find("mouseKeyboard-view Profile-view")
    console_start = html.find("controller-view Profile-view")
    pc_html = html[pc_start: console_start if console_start != -1 else len(html)]
    idx = pc_html.find(f"stats {_MODE_CLASS[mode]}")
    heading_idx = pc_html.find("Career Stats", idx)
    select_start = pc_html.rindex("<select", 0, heading_idx + len("Career Stats") + 200)
    select_end = pc_html.index("</select>", select_start)
    select_html = pc_html[select_start:select_end]

    options = {}
    for value, label in re.findall(r'<option value="(\d+)" option-id="([^"]*)">', select_html):
        options[value] = "all-heroes" if value == "0" else _slugify_hero(label)
    return options


def parse_stats(html: str, mode: str) -> dict:
    """Returns {hero_slug: [{"category": ..., "label": ..., "stats": [...]}]},
    matching the shape api.extract_hero_stats() already parses from OverFast."""
    section = _extract_mode_section(html, mode)
    if not section:
        return {}
    hero_by_option = _hero_options(html, mode)

    result = {}
    containers = re.findall(
        r'stats-container option-(\d+)">(.*?)(?=<span class="stats-container|\Z)',
        section, re.DOTALL,
    )
    for option, body in containers:
        hero_slug = hero_by_option.get(option)
        if not hero_slug:
            continue
        categories = []
        for cat_label, cat_body in re.findall(
            r'<div class="category"><div class="content"><div class="header"><p>([^<]+)</p></div>(.*?)</div></div>',
            body, re.DOTALL,
        ):
            stats = {}
            for name, value in re.findall(
                r'<p class="name">([^<]+)</p><p class="value">([^<]*)</p>', cat_body,
            ):
                stats[_slugify(name)] = {
                    "key": _slugify(name), "label": name, "value": _parse_value(value),
                }
            categories.append({
                "category": _slugify(cat_label), "label": cat_label, "stats": list(stats.values()),
            })
        result[hero_slug] = categories
    return result


def parse_summary(html: str) -> dict:
    def find(pattern, default=None):
        m = re.search(pattern, html)
        return m.group(1) if m else default

    username = find(r'<h1 class="Profile-player--name">([^<]+)</h1>', "")
    title = find(r'<h2 class="Profile-player--title">([^<]+)</h2>')
    endorsement = find(r'icons/endorsement/(\d)\.')

    pc_start = html.find("mouseKeyboard-view Profile-playerSummary--rankWrapper")
    console_start = html.find("controller-view Profile-playerSummary--rankWrapper")
    pc_block = html[pc_start: console_start if console_start != -1 else pc_start + 4000] if pc_start != -1 else ""

    ranks = {"tank": None, "damage": None, "support": None}
    for role_icon, division, tier in re.findall(
        r'icons/role/([a-z]+)\.[^"]+\.svg#icon.*?'
        r'Rank_([A-Za-z]+)Tier\.[^"]+\.png.*?TierDivision_(\d)\.',
        pc_block, re.DOTALL,
    ):
        role_key = _ROLE_ICON_TO_KEY.get(role_icon)
        if role_key:
            ranks[role_key] = {"division": division.lower(), "tier": int(tier)}

    return {
        "username": username,
        "title": title,
        "endorsement": {"level": int(endorsement)} if endorsement else {},
        "competitive": {"pc": {"season": None, **ranks}, "console": None},
    }


async def fetch_player_summary(client: httpx.AsyncClient, battletag: str) -> dict | None:
    html = await fetch_career_html(client, battletag)
    return parse_summary(html) if html else None


async def fetch_player_stats(client: httpx.AsyncClient, battletag: str, mode: str = "competitive") -> dict | None:
    html = await fetch_career_html(client, battletag)
    return parse_stats(html, mode) if html else None
