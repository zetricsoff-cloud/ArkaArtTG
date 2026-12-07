import asyncio
import calendar
from contextlib import closing
import hashlib
import io
import json
import logging
import math
import os
import random
import re
import sqlite3
import statistics
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from xml.etree import ElementTree

import feedparser
import httpx
from PIL import Image, ImageOps, UnidentifiedImageError
from telegram.error import TelegramError
from telegram import InputFile, InputMediaPhoto
from telegram.ext import Application, ContextTypes

logger = logging.getLogger(__name__)
POST_INTERVAL_SECONDS = 10 * 60
YANDERE_LOOKBACK_DAYS = 30
YANDERE_PAGE_SIZE = 100
MAX_POSTS_PER_RUN = 10
MAX_MEDIA_GROUP_SIZE = 10
MAX_IMAGE_BYTES = 10 * 1024 * 1024
PHASH_SIZE = 32
PHASH_LOW_FREQUENCIES = 8
PHASH_MAX_DISTANCE = 5
BLOCKED_CONTENT_TERMS = re.compile(
    r"\b(?:nsfw|explicit|hentai|porn|nude|nudity|naked|topless|bottomless|"
    r"no\s+clothes|unclothed|uncensored|nipples?|genitals?|penis|vagina|r18)\b",
    re.I,
)


@dataclass(frozen=True)
class Config:
    token: str
    channel: str
    database_path: Path
    repost_allowed_sources: frozenset[str]
    feed_url: str | None
    safebooru_enabled: bool
    yandere_enabled: bool
    reddit_client_id: str | None
    reddit_client_secret: str | None
    reddit_subreddits: tuple[str, ...]
    reddit_user_agent: str
    pinterest_access_token: str | None
    x_bearer_token: str | None

    @classmethod
    def from_env(cls) -> "Config":
        token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
        channel = os.environ.get("TELEGRAM_CHANNEL", "").strip()
        if not token or not channel:
            missing = [
                name
                for name, value in (
                    ("TELEGRAM_BOT_TOKEN", token),
                    ("TELEGRAM_CHANNEL", channel),
                )
                if not value
            ]
            raise ValueError(f"Missing required environment variables: {', '.join(missing)}")

        feed_url = os.environ.get("ART_FEED_URL", "").strip() or None
        if feed_url and not _is_http_url(feed_url):
            raise ValueError("ART_FEED_URL must be an http or https URL")

        reddit_client_id = os.environ.get("REDDIT_CLIENT_ID", "").strip() or None
        reddit_client_secret = os.environ.get("REDDIT_CLIENT_SECRET", "").strip() or None
        reddit_subreddits = tuple(
            re.sub(r"^r/", "", name.strip(), flags=re.IGNORECASE)
            for name in os.environ.get("REDDIT_SUBREDDITS", "").split(",")
            if name.strip()
        )
        if any(not re.fullmatch(r"[A-Za-z0-9_]{2,21}", name) for name in reddit_subreddits):
            raise ValueError("REDDIT_SUBREDDITS must contain comma-separated subreddit names")
        if bool(reddit_client_id) != bool(reddit_client_secret):
            raise ValueError("Set both REDDIT_CLIENT_ID and REDDIT_CLIENT_SECRET")
        if reddit_subreddits and not (reddit_client_id and reddit_client_secret):
            raise ValueError("REDDIT_SUBREDDITS requires Reddit API credentials")
        if (reddit_client_id or reddit_client_secret) and not reddit_subreddits:
            raise ValueError("Set REDDIT_SUBREDDITS when configuring Reddit API credentials")

        pinterest_access_token = os.environ.get("PINTEREST_ACCESS_TOKEN", "").strip() or None
        x_bearer_token = os.environ.get("X_BEARER_TOKEN", "").strip() or None
        safebooru_enabled = os.environ.get("SAFEBOORU_ENABLED", "true").strip().casefold() in {
            "1", "true", "yes", "on",
        }
        yandere_enabled = os.environ.get("YANDERE_ENABLED", "true").strip().casefold() in {
            "1", "true", "yes", "on",
        }
        sources_configured = any(
            (
                feed_url,
                safebooru_enabled,
                yandere_enabled,
                reddit_subreddits,
                pinterest_access_token,
                x_bearer_token,
            )
        )
        if not sources_configured:
            raise ValueError(
                "Configure at least one source: ART_FEED_URL, SAFEBOORU_ENABLED, YANDERE_ENABLED, "
                "REDDIT_SUBREDDITS, PINTEREST_ACCESS_TOKEN, or X_BEARER_TOKEN"
            )

        allowed_sources = frozenset(
            entry.strip().casefold()
            for entry in os.environ.get("REPOST_ALLOWED_SOURCES", "all").split(",")
            if entry.strip()
        )
        valid_sources = {"all", "safebooru", "yandere", "reddit", "pinterest", "x", "feed"}
        invalid_sources = allowed_sources - valid_sources
        if invalid_sources:
            raise ValueError(
                "Unknown REPOST_ALLOWED_SOURCES: " + ", ".join(sorted(invalid_sources))
            )
        if not allowed_sources:
            logger.warning(
                "No source-wide repost permissions configured; set "
                "REPOST_ALLOWED_SOURCES only for sources that explicitly permit reposting"
            )

        return cls(
            token=token,
            channel=channel,
            database_path=Path(os.environ.get("DATABASE_PATH", "bot.sqlite3")),
            repost_allowed_sources=allowed_sources,
            feed_url=feed_url,
            safebooru_enabled=safebooru_enabled,
            yandere_enabled=yandere_enabled,
            reddit_client_id=reddit_client_id,
            reddit_client_secret=reddit_client_secret,
            reddit_subreddits=reddit_subreddits,
            reddit_user_agent=os.environ.get(
                "REDDIT_USER_AGENT", "ArkaArtTG/1.0 (art channel bot)"
            ).strip(),
            pinterest_access_token=pinterest_access_token,
            x_bearer_token=x_bearer_token,
        )


@dataclass(frozen=True)
class FeedItem:
    key: str
    source: str
    title: str
    image_url: str
    source_url: str
    creator: str
    nsfw: bool
    published: float
    character_tags: tuple[str, ...] = ()


def _is_http_url(value: str) -> bool:
    parsed = urlsplit(value)
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


def _item(
    source: str,
    item_id: str,
    title: str,
    image_url: str,
    source_url: str,
    creator: str,
    *,
    nsfw: bool = False,
    searchable_text: str = "",
    published: float = 0.0,
    character_tags: tuple[str, ...] = (),
) -> FeedItem | None:
    title = title.strip()
    creator = creator.strip().lstrip("@")
    if "arknights" not in f"{title} {searchable_text}".casefold():
        return None
    normalized_text = re.sub(r"[_-]+", " ", f"{title} {searchable_text}")
    if nsfw or BLOCKED_CONTENT_TERMS.search(normalized_text):
        return None
    if not _is_http_url(image_url) or not _is_http_url(source_url):
        return None

    unique_id = item_id.strip() or source_url
    key = hashlib.sha256(f"{source}:{unique_id}".encode("utf-8")).hexdigest()
    return FeedItem(
        key,
        source,
        title or "Arknights art",
        image_url,
        source_url,
        creator,
        False,
        published,
        character_tags,
    )


def _character_hashtags(tags: str) -> tuple[str, ...]:
    characters = []
    for tag in tags.split():
        match = re.fullmatch(r"(.+?)_\(arknights\)", tag, re.IGNORECASE)
        if not match:
            continue
        name = re.sub(r"[^A-Za-z0-9]+", " ", match.group(1)).strip()
        hashtag = "".join(part.capitalize() for part in name.split())
        if hashtag and hashtag.casefold() not in {value.casefold() for value in characters}:
            characters.append(hashtag)
    return tuple(characters)


def _published_timestamp(value: Any) -> float:
    if value is None:
        return 0.0
    if isinstance(value, time.struct_time):
        return float(calendar.timegm(value))
    try:
        return float(value)
    except (TypeError, ValueError):
        try:
            published = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            try:
                published = datetime.strptime(str(value), "%a %b %d %H:%M:%S %z %Y")
            except ValueError:
                return 0.0
        if published.tzinfo is None:
            published = published.replace(tzinfo=timezone.utc)
        return published.timestamp()


def _is_repost_permitted(item: FeedItem, config: Config) -> bool:
    return (
        "all" in config.repost_allowed_sources
        or item.source.casefold() in config.repost_allowed_sources
    )


def _feed_item(entry: feedparser.FeedParserDict) -> FeedItem | None:
    title = str(entry.get("title", "")).strip()
    tags = " ".join(
        str(tag.get("term", "")) + " " + str(tag.get("label", ""))
        for tag in entry.get("tags", [])
    )
    summary = str(entry.get("summary", ""))
    searchable_text = f"{tags} {summary}"
    if BLOCKED_CONTENT_TERMS.search(re.sub(r"[_-]+", " ", f"{title} {searchable_text}")):
        return None

    image_url = ""
    for media in entry.get("media_content", []):
        url = str(media.get("url", ""))
        media_type = str(media.get("type", ""))
        if url and _is_http_url(url) and (
            media_type.startswith("image/") or media.get("medium") == "image"
        ):
            image_url = url
            break
    if not image_url:
        for media in entry.get("media_thumbnail", []):
            url = str(media.get("url", ""))
            if url and _is_http_url(url):
                image_url = url
                break
    if not image_url:
        for link in entry.get("links", []):
            url = str(link.get("href", ""))
            if (
                link.get("rel") == "enclosure"
                and str(link.get("type", "")).startswith("image/")
                and _is_http_url(url)
            ):
                image_url = url
                break

    return _item(
        "feed",
        str(entry.get("id", "")),
        title,
        image_url,
        str(entry.get("link", "")),
        str(entry.get("author", "")),
        searchable_text=searchable_text,
        published=_published_timestamp(
            entry.get("published_parsed") or entry.get("updated_parsed")
        ),
        character_tags=_character_hashtags(tags),
    )


def _booru_item(post: dict[str, Any]) -> FeedItem | None:
    rating = str(post.get("rating", "")).casefold()
    if rating not in {"s", "q"}:
        return None
    tags = str(post.get("tags", ""))
    artist_tag = next((tag for tag in tags.split() if tag.casefold().startswith("artist:")), "")
    creator = artist_tag[len("artist:"):] if artist_tag else ""
    image_url = str(post.get("sample_url") or post.get("jpeg_url") or post.get("file_url") or "")
    if not image_url and post.get("base_url") and post.get("image"):
        image_url = (
            f"{str(post['base_url']).rstrip('/')}/"
            f"{str(post.get('directory', '')).strip('/')}/{str(post['image']).lstrip('/')}"
        )
    post_id = str(post.get("id", ""))
    return _item(
        "safebooru",
        post_id,
        f"Arknights art: {creator}",
        image_url,
        f"https://safebooru.org/index.php?page=post&s=view&id={post_id}",
        creator,
        searchable_text=tags,
        published=_published_timestamp(post.get("created_at")),
        character_tags=_character_hashtags(tags),
    )


def _parse_safebooru_posts(content: bytes) -> list[dict[str, Any]]:
    body = content.decode("utf-8-sig").strip()
    if not body:
        raise ValueError("Safebooru returned an empty response")

    if body.startswith("["):
        posts = json.loads(body)
        if not isinstance(posts, list):
            raise ValueError("Safebooru JSON response is not a post list")
        return [post for post in posts if isinstance(post, dict)]

    try:
        root = ElementTree.fromstring(body)
    except ElementTree.ParseError as error:
        raise ValueError("Safebooru returned neither valid JSON nor XML") from error

    if root.tag == "error":
        raise ValueError(f"Safebooru API error: {root.text or 'unspecified error'}")
    if root.tag != "posts":
        raise ValueError(f"Unexpected Safebooru XML root: {root.tag}")
    return [post.attrib for post in root.findall("post")]


def _yandere_item(post: dict[str, Any]) -> FeedItem | None:
    if str(post.get("rating", "")).casefold() not in {"s", "q"}:
        return None

    tags = str(post.get("tags", ""))
    artist_tag = next(
        (tag for tag in tags.split() if tag.casefold().startswith("artist:")),
        "",
    )
    creator = artist_tag[len("artist:"):] if artist_tag else str(post.get("author", ""))
    post_id = str(post.get("id", ""))
    source_url = str(post.get("source", "")).strip()
    if not _is_http_url(source_url):
        source_url = f"https://yande.re/post/show/{post_id}"

    return _item(
        "yandere",
        post_id,
        "Arknights art",
        str(post.get("jpeg_url") or post.get("sample_url") or post.get("file_url") or ""),
        source_url,
        creator,
        searchable_text=tags,
        published=_published_timestamp(post.get("created_at")),
        character_tags=_character_hashtags(tags),
    )


def _reddit_item(post: dict[str, Any]) -> FeedItem | None:
    if post.get("over_18") is True or post.get("is_gallery") or post.get("is_video"):
        return None
    image_url = str(post.get("url_overridden_by_dest", ""))
    if not re.search(r"\.(?:jpe?g|png|webp)(?:$|\?)", image_url, re.I):
        previews = post.get("preview", {}).get("images", [])
        if previews:
            image_url = str(
                previews[0].get("source", {}).get("url", "")
            ).replace("&amp;", "&")

    permalink = str(post.get("permalink", ""))
    source_url = f"https://www.reddit.com{permalink}" if permalink.startswith("/") else permalink
    return _item(
        "reddit",
        str(post.get("id", "")),
        str(post.get("title", "")),
        image_url,
        source_url,
        str(post.get("author", "")),
        searchable_text=f"{post.get('selftext', '')} {post.get('subreddit', '')}",
        published=_published_timestamp(post.get("created_utc")),
    )


def _x_items(response: dict[str, Any]) -> list[FeedItem]:
    users = {
        str(user.get("id", "")): str(user.get("username", ""))
        for user in response.get("includes", {}).get("users", [])
    }
    media_by_key = {
        str(media.get("media_key", "")): media
        for media in response.get("includes", {}).get("media", [])
    }
    items = []
    for post in response.get("data", []):
        if post.get("possibly_sensitive") is True:
            continue
        username = users.get(str(post.get("author_id", "")), "")
        post_id = str(post.get("id", ""))
        for media_key in post.get("attachments", {}).get("media_keys", []):
            media = media_by_key.get(str(media_key), {})
            if media.get("type") != "photo":
                continue
            item = _item(
                "x",
                post_id,
                str(post.get("text", "")),
                str(media.get("url", media.get("preview_image_url", ""))),
                f"https://x.com/{username}/status/{post_id}",
                username,
                searchable_text=str(post.get("text", "")),
                published=_published_timestamp(post.get("created_at")),
            )
            if item:
                items.append(item)
                break
    return items


def _pinterest_items(response: dict[str, Any]) -> list[FeedItem]:
    items = []
    for pin in response.get("items", []):
        images = pin.get("media", {}).get("images", pin.get("images", {}))
        image_url = ""
        if isinstance(images, dict):
            image_url = next(
                (
                    str(image.get("url", ""))
                    for image in images.values()
                    if isinstance(image, dict) and image.get("url")
                ),
                "",
            )
        owner = pin.get("board_owner", "")
        creator = str(owner.get("id", owner.get("username", ""))) if isinstance(owner, dict) else str(owner)
        pin_id = str(pin.get("id", ""))
        searchable_text = " ".join(
            str(pin.get(field, ""))
            for field in ("title", "description", "alt_text")
        )
        item = _item(
            "pinterest",
            pin_id,
            str(pin.get("title", "")),
            image_url,
            f"https://www.pinterest.com/pin/{pin_id}/",
            creator,
            nsfw=pin.get("is_nsfw") is True or pin.get("sensitive") is True,
            searchable_text=searchable_text,
            published=_published_timestamp(pin.get("created_at")),
        )
        if item:
            items.append(item)
    return items


async def _fetch_feed(client: httpx.AsyncClient, feed_url: str) -> list[FeedItem]:
    response = await client.get(feed_url)
    response.raise_for_status()
    feed = feedparser.parse(response.content)
    if feed.bozo and not feed.entries:
        raise ValueError(f"Could not parse art feed: {feed.bozo_exception}")
    return [item for entry in feed.entries if (item := _feed_item(entry)) is not None]


async def _fetch_safebooru(client: httpx.AsyncClient) -> list[FeedItem]:
    response = await client.get(
        "https://safebooru.org/index.php",
        params={"page": "dapi", "s": "post", "q": "index",
                "limit": "1000", "tags": "arknights sort:id:desc"},
    )
    response.raise_for_status()
    posts = _parse_safebooru_posts(response.content)
    return [item for post in posts if isinstance(post, dict) and (item := _booru_item(post))]


async def _fetch_yandere_last_30_days(
    client: httpx.AsyncClient,
    now: datetime | None = None,
) -> list[FeedItem]:
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    now_timestamp = now.timestamp()
    cutoff = now_timestamp - YANDERE_LOOKBACK_DAYS * 24 * 60 * 60
    items = []

    page = 1
    while True:
        response = await client.get(
            "https://yande.re/post.json",
            params={
                "tags": "arknights",
                "limit": YANDERE_PAGE_SIZE,
                "page": page,
            },
        )
        response.raise_for_status()
        posts = response.json()
        if not isinstance(posts, list):
            raise ValueError("Yande.re returned an unexpected response")
        if not posts:
            break

        page_timestamps = []
        for post in posts:
            if not isinstance(post, dict):
                continue
            timestamp = _published_timestamp(post.get("created_at"))
            if timestamp:
                page_timestamps.append(timestamp)
            if cutoff <= timestamp <= now_timestamp:
                item = _yandere_item(post)
                if item is not None:
                    items.append(item)

        if len(posts) < YANDERE_PAGE_SIZE:
            break
        if not page_timestamps:
            raise ValueError("Yande.re posts are missing creation timestamps")
        if min(page_timestamps) < cutoff:
            break
        page += 1

    return items


async def _fetch_reddit(client: httpx.AsyncClient, config: Config) -> list[FeedItem]:
    if not config.reddit_client_id or not config.reddit_client_secret:
        raise ValueError("Reddit API credentials are required when Reddit is enabled")
    auth_client = httpx.AsyncClient(
        auth=(config.reddit_client_id, config.reddit_client_secret),
        headers={"User-Agent": config.reddit_user_agent},
        timeout=20,
    )
    async with auth_client:
        token_response = await auth_client.post(
            "https://www.reddit.com/api/v1/access_token",
            data={"grant_type": "client_credentials"},
        )
        token_response.raise_for_status()
        access_token = token_response.json().get("access_token")
    if not access_token:
        raise ValueError("Reddit OAuth response did not contain an access token")

    items = []
    headers = {"Authorization": f"Bearer {access_token}", "User-Agent": config.reddit_user_agent}
    for subreddit in config.reddit_subreddits:
        response = await client.get(
            f"https://oauth.reddit.com/r/{subreddit}/search",
            headers=headers,
            params={"q": "Arknights", "restrict_sr": "on", "sort": "new", "limit": "100"},
        )
        response.raise_for_status()
        children = response.json().get("data", {}).get("children", [])
        items.extend(
            item
            for child in children
            if isinstance((item := _reddit_item(child.get("data", {}))), FeedItem)
        )
    return items


async def _fetch_x(client: httpx.AsyncClient, bearer_token: str) -> list[FeedItem]:
    response = await client.get(
        "https://api.x.com/2/tweets/search/recent",
        headers={"Authorization": f"Bearer {bearer_token}"},
        params={
            "query": "Arknights has:images -is:retweet -is:reply",
            "max_results": "100",
            "expansions": "attachments.media_keys,author_id",
            "media.fields": "url,preview_image_url,type",
            "tweet.fields": "possibly_sensitive,created_at",
            "user.fields": "username",
        },
    )
    response.raise_for_status()
    return _x_items(response.json())


async def _fetch_pinterest(client: httpx.AsyncClient, access_token: str) -> list[FeedItem]:
    response = await client.get(
        "https://api.pinterest.com/v5/search/pins",
        headers={"Authorization": f"Bearer {access_token}"},
        params={"query": "Arknights", "page_size": "100"},
    )
    response.raise_for_status()
    return _pinterest_items(response.json())


async def _collect_candidates(config: Config) -> dict[str, list[FeedItem]]:
    tasks: dict[str, Any] = {}
    async with httpx.AsyncClient(
        timeout=25,
        headers={"User-Agent": "ArkaArtTG/1.0 (authorized art feed publisher)"},
        follow_redirects=True,
    ) as client:
        if config.feed_url:
            tasks["feed"] = _fetch_feed(client, config.feed_url)
        if config.safebooru_enabled:
            tasks["safebooru"] = _fetch_safebooru(client)
        if config.yandere_enabled:
            tasks["yandere"] = _fetch_yandere_last_30_days(client)
        if config.reddit_subreddits:
            tasks["reddit"] = _fetch_reddit(client, config)
        if config.pinterest_access_token:
            tasks["pinterest"] = _fetch_pinterest(client, config.pinterest_access_token)
        if config.x_bearer_token:
            tasks["x"] = _fetch_x(client, config.x_bearer_token)
        results = await asyncio.gather(*tasks.values(), return_exceptions=True)

    candidates: dict[str, list[FeedItem]] = {}
    for source, result in zip(tasks, results):
        if isinstance(result, Exception):
            logger.error("Could not fetch candidates from %s: %s", source, result)
            continue
        candidates[source] = [
            item for item in result
            if _is_repost_permitted(item, config)
        ]
    return candidates


def _load_sent_keys(database_path: Path) -> set[str]:
    with closing(sqlite3.connect(database_path)) as connection, connection:
        connection.execute(
            "CREATE TABLE IF NOT EXISTS sent_items "
            "(item_key TEXT PRIMARY KEY, sent_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)"
        )
        return {row[0] for row in connection.execute("SELECT item_key FROM sent_items")}


def _load_sent_image_hashes(database_path: Path) -> set[str]:
    with closing(sqlite3.connect(database_path)) as connection, connection:
        connection.execute(
            "CREATE TABLE IF NOT EXISTS sent_images "
            "(content_hash TEXT PRIMARY KEY, sent_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)"
        )
        return {row[0] for row in connection.execute("SELECT content_hash FROM sent_images")}


def _load_sent_perceptual_hashes(database_path: Path) -> set[int]:
    with closing(sqlite3.connect(database_path)) as connection, connection:
        connection.execute(
            "CREATE TABLE IF NOT EXISTS sent_image_phashes "
            "(perceptual_hash TEXT PRIMARY KEY, sent_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)"
        )
        return {
            int(row[0], 16)
            for row in connection.execute("SELECT perceptual_hash FROM sent_image_phashes")
        }


def _perceptual_hash_buckets(perceptual_hash: int) -> tuple[tuple[int, int], ...]:
    return tuple(
        (index, (perceptual_hash >> (index * 8)) & 0xFF)
        for index in range(8)
    )


def _is_known_duplicate(
    database_path: Path,
    content_hash: str,
    perceptual_hash: int,
) -> bool:
    with closing(sqlite3.connect(database_path)) as connection, connection:
        connection.execute(
            "CREATE TABLE IF NOT EXISTS sent_images "
            "(content_hash TEXT PRIMARY KEY, sent_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)"
        )
        connection.execute(
            "CREATE TABLE IF NOT EXISTS sent_image_phashes "
            "(perceptual_hash TEXT PRIMARY KEY, sent_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)"
        )
        connection.execute(
            "CREATE TABLE IF NOT EXISTS sent_image_phash_buckets "
            "(bucket_index INTEGER NOT NULL, bucket_value INTEGER NOT NULL, "
            "perceptual_hash TEXT NOT NULL, PRIMARY KEY "
            "(bucket_index, bucket_value, perceptual_hash))"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS sent_image_phash_lookup "
            "ON sent_image_phash_buckets (bucket_index, bucket_value)"
        )
        if connection.execute(
            "SELECT 1 FROM sent_images WHERE content_hash = ? LIMIT 1",
            (content_hash,),
        ).fetchone():
            return True

        buckets = _perceptual_hash_buckets(perceptual_hash)
        clauses = " OR ".join(
            "(bucket_index = ? AND bucket_value = ?)" for _ in buckets
        )
        rows = connection.execute(
            "SELECT DISTINCT perceptual_hash FROM sent_image_phash_buckets WHERE " + clauses,
            tuple(value for bucket in buckets for value in bucket),
        )
        return any(
            (perceptual_hash ^ int(row[0], 16)).bit_count() <= PHASH_MAX_DISTANCE
            for row in rows
        )


def _record_sent_batch(
    database_path: Path,
    keys: list[str],
    content_hashes: list[str],
    perceptual_hashes: list[int],
) -> None:
    with closing(sqlite3.connect(database_path)) as connection, connection:
        connection.execute(
            "CREATE TABLE IF NOT EXISTS sent_items "
            "(item_key TEXT PRIMARY KEY, sent_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)"
        )
        connection.execute(
            "CREATE TABLE IF NOT EXISTS sent_images "
            "(content_hash TEXT PRIMARY KEY, sent_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)"
        )
        connection.execute(
            "CREATE TABLE IF NOT EXISTS sent_image_phashes "
            "(perceptual_hash TEXT PRIMARY KEY, sent_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)"
        )
        connection.execute(
            "CREATE TABLE IF NOT EXISTS sent_image_phash_buckets "
            "(bucket_index INTEGER NOT NULL, bucket_value INTEGER NOT NULL, "
            "perceptual_hash TEXT NOT NULL, PRIMARY KEY "
            "(bucket_index, bucket_value, perceptual_hash))"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS sent_image_phash_lookup "
            "ON sent_image_phash_buckets (bucket_index, bucket_value)"
        )
        connection.executemany(
            "INSERT OR IGNORE INTO sent_items (item_key) VALUES (?)",
            ((key,) for key in keys),
        )
        connection.executemany(
            "INSERT OR IGNORE INTO sent_images (content_hash) VALUES (?)",
            ((content_hash,) for content_hash in content_hashes),
        )
        connection.executemany(
            "INSERT OR IGNORE INTO sent_image_phashes (perceptual_hash) VALUES (?)",
            ((f"{perceptual_hash:016x}",) for perceptual_hash in perceptual_hashes),
        )
        connection.executemany(
            "INSERT OR IGNORE INTO sent_image_phash_buckets "
            "(bucket_index, bucket_value, perceptual_hash) VALUES (?, ?, ?)",
            (
                (index, value, f"{perceptual_hash:016x}")
                for perceptual_hash in perceptual_hashes
                for index, value in _perceptual_hash_buckets(perceptual_hash)
            ),
        )


def _perceptual_hash(image_data: bytes) -> int:
    try:
        with Image.open(io.BytesIO(image_data)) as image:
            image = ImageOps.exif_transpose(image)
            if "A" in image.getbands():
                background = Image.new("RGBA", image.size, (255, 255, 255, 255))
                background.alpha_composite(image.convert("RGBA"))
                image = background
            pixels = list(
                image.convert("L").resize(
                    (PHASH_SIZE, PHASH_SIZE),
                    Image.Resampling.LANCZOS,
                ).getdata()
            )
    except (OSError, UnidentifiedImageError, Image.DecompressionBombError) as error:
        raise ValueError("Downloaded image could not be decoded") from error

    basis = [
        [
            math.cos((2 * position + 1) * frequency * math.pi / (2 * PHASH_SIZE))
            for position in range(PHASH_SIZE)
        ]
        for frequency in range(PHASH_LOW_FREQUENCIES)
    ]
    coefficients = []
    for vertical in range(PHASH_LOW_FREQUENCIES):
        for horizontal in range(PHASH_LOW_FREQUENCIES):
            if horizontal == 0 and vertical == 0:
                continue
            coefficients.append(
                sum(
                    pixels[y * PHASH_SIZE + x] * basis[horizontal][x] * basis[vertical][y]
                    for y in range(PHASH_SIZE)
                    for x in range(PHASH_SIZE)
                )
            )

    median = statistics.median(coefficients)
    return sum(
        (coefficient >= median) << index
        for index, coefficient in enumerate(coefficients)
    )


def _is_perceptual_duplicate(perceptual_hash: int, known_hashes: set[int]) -> bool:
    return any(
        (perceptual_hash ^ known_hash).bit_count() <= PHASH_MAX_DISTANCE
        for known_hash in known_hashes
    )


def _caption(item: FeedItem) -> str:
    attribution = f"\nArtist: {item.creator}" if item.creator else ""
    characters = (
        f"\n{' '.join(f'#{tag}' for tag in item.character_tags)}"
        if item.character_tags
        else ""
    )
    caption = f"{item.title}{attribution}{characters}\nSource: {item.source_url}"
    return caption[:1024]


async def _download_photo(client: httpx.AsyncClient, image_url: str) -> InputFile:
    if not _is_http_url(image_url):
        raise ValueError("Image URL must use http or https")

    async with client.stream("GET", image_url) as response:
        response.raise_for_status()
        content_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        extensions = {
            "image/jpeg": "jpg",
            "image/jpg": "jpg",
            "image/png": "png",
            "image/webp": "webp",
        }
        extension = extensions.get(content_type)
        if extension is None:
            raise ValueError(f"Unsupported image content type: {content_type or 'missing'}")

        content_length = response.headers.get("content-length")
        if content_length and int(content_length) > MAX_IMAGE_BYTES:
            raise ValueError(f"Image exceeds the {MAX_IMAGE_BYTES}-byte upload limit")

        chunks = []
        size = 0
        async for chunk in response.aiter_bytes():
            size += len(chunk)
            if size > MAX_IMAGE_BYTES:
                raise ValueError(f"Image exceeds the {MAX_IMAGE_BYTES}-byte upload limit")
            chunks.append(chunk)

    if not size:
        raise ValueError("Image response was empty")
    return InputFile(b"".join(chunks), filename=f"art.{extension}", attach=True)


def _choose_item(
    candidates: dict[str, list[FeedItem]],
    sent: set[str],
) -> FeedItem | None:
    ready = {
        source: [item for item in items if item.key not in sent]
        for source, items in candidates.items()
    }
    ready = {source: items for source, items in ready.items() if items}
    if not ready:
        return None
    source = random.choice(sorted(ready))
    return random.choice(ready[source])


def _choose_items(
    candidates: dict[str, list[FeedItem]],
    sent: set[str],
    limit: int = MAX_POSTS_PER_RUN,
    newest_first: bool = False,
) -> list[FeedItem]:
    if newest_first:
        unsent_items = [
            item
            for items in candidates.values()
            for item in items
            if item.key not in sent
        ]
        return sorted(unsent_items, key=lambda item: item.published, reverse=True)[:limit]

    selected = []
    selected_keys = set(sent)
    while len(selected) < limit:
        item = _choose_item(candidates, selected_keys)
        if item is None:
            break
        selected.append(item)
        selected_keys.add(item.key)
    return selected


async def _post_art_batch(application: Application, *, newest_first: bool = False) -> None:
    config: Config = application.bot_data["config"]
    candidates = await _collect_candidates(config)
    sent = await asyncio.to_thread(_load_sent_keys, config.database_path)
    items = _choose_items(candidates, sent, newest_first=newest_first)
    if not items:
        logger.info("No new permitted, safe Arknights art found in enabled sources")
        return

    await _publish_items(application, items)


async def _publish_items(application: Application, items: list[FeedItem]) -> None:
    config: Config = application.bot_data["config"]
    publish_lock = application.bot_data.setdefault("_publish_lock", asyncio.Lock())
    async with publish_lock:
        sent_keys = await asyncio.to_thread(_load_sent_keys, config.database_path)
        pending = [item for item in items if item.key not in sent_keys]
        seen_hashes = set()
        seen_perceptual_hashes = set()
        async with httpx.AsyncClient(
            timeout=25,
            headers={"User-Agent": "ArkaArtTG/1.0 (authorized art feed publisher)"},
            follow_redirects=True,
        ) as image_client:
            for offset in range(0, len(pending), MAX_MEDIA_GROUP_SIZE):
                batch = pending[offset:offset + MAX_MEDIA_GROUP_SIZE]
                uploaded_items = []
                batch_hashes = set()
                batch_perceptual_hashes = set()
                duplicate_keys = []
                for item in batch:
                    try:
                        photo = await _download_photo(image_client, item.image_url)
                        content_hash = hashlib.sha256(photo.input_file_content).hexdigest()
                        perceptual_hash = _perceptual_hash(photo.input_file_content)
                    except (httpx.HTTPError, ValueError) as error:
                        logger.warning(
                            "Could not download item from %s (%s); skipping: %s",
                            item.source,
                            item.key,
                            error,
                        )
                        continue
                    duplicate_in_batch = (
                        content_hash in batch_hashes
                        or _is_perceptual_duplicate(
                            perceptual_hash, batch_perceptual_hashes
                        )
                    )
                    duplicate_in_run = (
                        content_hash in seen_hashes
                        or _is_perceptual_duplicate(
                            perceptual_hash, seen_perceptual_hashes
                        )
                    )
                    if (
                        duplicate_in_batch
                        or duplicate_in_run
                        or await asyncio.to_thread(
                            _is_known_duplicate,
                            config.database_path,
                            content_hash,
                            perceptual_hash,
                        )
                    ):
                        logger.info(
                            "Skipping duplicate or near-duplicate image from %s (%s)",
                            item.source,
                            item.key,
                        )
                        duplicate_keys.append(item.key)
                        continue
                    batch_hashes.add(content_hash)
                    batch_perceptual_hashes.add(perceptual_hash)
                    uploaded_items.append((item, photo, content_hash, perceptual_hash))

                if duplicate_keys:
                    await asyncio.to_thread(
                        _record_sent_batch,
                        config.database_path,
                        duplicate_keys,
                        [],
                        [],
                    )
                    sent_keys.update(duplicate_keys)
                if not uploaded_items:
                    continue

                try:
                    if len(uploaded_items) == 1:
                        item, photo, _, _ = uploaded_items[0]
                        await application.bot.send_photo(
                            chat_id=config.channel,
                            photo=photo,
                            caption=_caption(item),
                        )
                    else:
                        media = [
                            InputMediaPhoto(media=photo, caption=_caption(item))
                            for item, photo, _, _ in uploaded_items
                        ]
                        await application.bot.send_media_group(
                            chat_id=config.channel,
                            media=media,
                        )
                except TelegramError as error:
                    logger.warning(
                        "Could not publish art album; these items will be retried next run: %s",
                        error,
                    )
                    continue

                item_keys = [item.key for item, _, _, _ in uploaded_items]
                content_hashes = [
                    content_hash for _, _, content_hash, _ in uploaded_items
                ]
                perceptual_hashes = [
                    perceptual_hash
                    for _, _, _, perceptual_hash in uploaded_items
                ]
                await asyncio.to_thread(
                    _record_sent_batch,
                    config.database_path,
                    item_keys,
                    content_hashes,
                    perceptual_hashes,
                )
                sent_keys.update(item_keys)
                seen_hashes.update(content_hashes)
                seen_perceptual_hashes.update(perceptual_hashes)
                for item, _, _, _ in uploaded_items:
                    logger.info("Published an item from %s (%s)", item.source, item.key)


async def post_next_art(context: ContextTypes.DEFAULT_TYPE) -> None:
    await _post_art_batch(context.application, newest_first=True)


async def post_on_startup(application: Application) -> None:
    application.job_queue.run_repeating(
        post_next_art,
        interval=POST_INTERVAL_SECONDS,
        first=0,
        job_kwargs={"max_instances": 1, "coalesce": True},
        name="art-every-10-minutes",
    )
    logger.info("Posting latest available art immediately")
    logger.info("Art posting scheduled every 10 minutes (up to 10 images per run)")


def main() -> None:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    config = Config.from_env()
    if os.environ.get("PIXIV_ENABLED", "").strip().casefold() in {"1", "true", "yes", "on"}:
        logger.warning(
            "Pixiv search is not enabled: configure an authorized official RSS feed "
            "as ART_FEED_URL instead; unofficial scraping is not supported"
        )
    application = Application.builder().token(config.token).post_init(post_on_startup).build()
    application.bot_data["config"] = config
    application.run_polling()


if __name__ == "__main__":
    main()
