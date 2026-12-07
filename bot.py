import asyncio
import calendar
import hashlib
import logging
import os
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import feedparser
from telegram.ext import Application, ContextTypes

logger = logging.getLogger(__name__)
POST_INTERVAL_SECONDS = 60 * 60


@dataclass(frozen=True)
class Config:
    token: str
    channel: str
    feed_url: str
    database_path: Path

    @classmethod
    def from_env(cls) -> "Config":
        token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
        channel = os.environ.get("TELEGRAM_CHANNEL", "").strip()
        feed_url = os.environ.get("ART_FEED_URL", "").strip()
        database_path = Path(os.environ.get("DATABASE_PATH", "bot.sqlite3"))

        missing = [
            name
            for name, value in (
                ("TELEGRAM_BOT_TOKEN", token),
                ("TELEGRAM_CHANNEL", channel),
                ("ART_FEED_URL", feed_url),
            )
            if not value
        ]
        if missing:
            raise ValueError(f"Missing required environment variables: {', '.join(missing)}")
        if urlsplit(feed_url).scheme not in {"http", "https"}:
            raise ValueError("ART_FEED_URL must be an http or https URL")

        return cls(token, channel, feed_url, database_path)


@dataclass(frozen=True)
class FeedItem:
    key: str
    title: str
    image_url: str
    source_url: str
    author: str
    published: float


def _is_http_url(value: str) -> bool:
    parsed = urlsplit(value)
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


def _image_url(entry: feedparser.FeedParserDict) -> str | None:
    for media in entry.get("media_content", []):
        url = media.get("url", "")
        media_type = media.get("type", "")
        if url and _is_http_url(url) and (media_type.startswith("image/") or media.get("medium") == "image"):
            return url

    for media in entry.get("media_thumbnail", []):
        url = media.get("url", "")
        if url and _is_http_url(url):
            return url

    for link in entry.get("links", []):
        url = link.get("href", "")
        if link.get("rel") == "enclosure" and link.get("type", "").startswith("image/") and _is_http_url(url):
            return url

    return None


def _feed_item(entry: feedparser.FeedParserDict) -> FeedItem | None:
    title = str(entry.get("title", "")).strip()
    tags = " ".join(
        str(tag.get("term", "")) + " " + str(tag.get("label", ""))
        for tag in entry.get("tags", [])
    )
    searchable_text = f"{title} {tags} {entry.get('summary', '')}".casefold()
    if "arknights" not in searchable_text:
        return None

    image_url = _image_url(entry)
    if image_url is None:
        return None

    source_url = str(entry.get("link", "")).strip()
    if not _is_http_url(source_url):
        return None

    key_source = str(entry.get("id", "")).strip() or source_url
    key = hashlib.sha256(key_source.encode("utf-8")).hexdigest()
    published = entry.get("published_parsed") or entry.get("updated_parsed")
    timestamp = float(calendar.timegm(published)) if published is not None else time.time()
    return FeedItem(
        key=key,
        title=title or "Arknights art",
        image_url=image_url,
        source_url=source_url,
        author=str(entry.get("author", "")).strip(),
        published=timestamp,
    )


def _unseen_items(config: Config) -> list[FeedItem]:
    feed = feedparser.parse(config.feed_url)
    if feed.bozo and not feed.entries:
        raise ValueError(f"Could not parse art feed: {feed.bozo_exception}")

    with sqlite3.connect(config.database_path) as connection:
        connection.execute(
            "CREATE TABLE IF NOT EXISTS sent_items "
            "(item_key TEXT PRIMARY KEY, sent_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)"
        )
        sent = {row[0] for row in connection.execute("SELECT item_key FROM sent_items")}

    items = [
        item
        for entry in feed.entries
        if (item := _feed_item(entry)) is not None and item.key not in sent
    ]
    return sorted(items, key=lambda item: item.published)


def _caption(item: FeedItem) -> str:
    attribution = f"\nArtist: {item.author}" if item.author else ""
    caption = f"{item.title}{attribution}\nSource: {item.source_url}"
    return caption[:1024]


async def post_next_art(context: ContextTypes.DEFAULT_TYPE) -> None:
    config: Config = context.application.bot_data["config"]
    items = await asyncio.to_thread(_unseen_items, config)
    if not items:
        logger.info("No new Arknights art found in the configured feed")
        return

    item = items[0]
    await context.bot.send_photo(
        chat_id=config.channel,
        photo=item.image_url,
        caption=_caption(item),
    )
    with sqlite3.connect(config.database_path) as connection:
        connection.execute(
            "INSERT INTO sent_items (item_key) VALUES (?)",
            (item.key,),
        )
    logger.info("Published feed item %s", item.key)


async def post_on_startup(application: Application) -> None:
    config: Config = application.bot_data["config"]
    application.job_queue.run_repeating(
        post_next_art,
        interval=POST_INTERVAL_SECONDS,
        first=0,
        name="hourly-art-post",
    )
    logger.info("Hourly art posting scheduled for %s", config.channel)


def main() -> None:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    config = Config.from_env()
    application = Application.builder().token(config.token).post_init(post_on_startup).build()
    application.bot_data["config"] = config
    application.run_polling()


if __name__ == "__main__":
    main()
