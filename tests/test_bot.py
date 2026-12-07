import feedparser
import httpx
import os
import random
import tempfile
import unittest
from io import BytesIO
from types import SimpleNamespace
from pathlib import Path
from datetime import datetime, timezone
from PIL import Image, ImageDraw
from telegram import InputFile
from unittest.mock import AsyncMock, Mock, patch

from bot import (
    Config,
    MAX_IMAGE_BYTES,
    MAX_MEDIA_GROUP_SIZE,
    MAX_POSTS_PER_RUN,
    POST_INTERVAL_SECONDS,
    YANDERE_LOOKBACK_DAYS,
    _booru_item,
    _caption,
    _choose_item,
    _choose_items,
    _download_photo,
    _feed_item,
    _fetch_yandere_last_30_days,
    _is_repost_permitted,
    _item,
    _load_sent_keys,
    _load_sent_image_hashes,
    _load_sent_perceptual_hashes,
    _parse_safebooru_posts,
    _pinterest_items,
    _published_timestamp,
    _reddit_item,
    _yandere_item,
    _x_items,
    _post_art_batch,
    _publish_items,
    _perceptual_hash,
    _is_perceptual_duplicate,
    post_next_art,
    post_on_startup,
)


def _image_bytes(seed: int, *, size: int = 128, image_format: str = "PNG") -> bytes:
    generator = random.Random(seed)
    background = tuple(generator.randint(180, 255) for _ in range(3))
    image = Image.new("RGB", (size, size), background)
    draw = ImageDraw.Draw(image)
    for _ in range(14):
        x1, y1 = generator.randrange(size), generator.randrange(size)
        x2 = min(size - 1, x1 + generator.randrange(8, size // 2))
        y2 = min(size - 1, y1 + generator.randrange(8, size // 2))
        color = tuple(generator.randrange(256) for _ in range(3))
        draw.ellipse((x1, y1, x2, y2), fill=color)
    buffer = BytesIO()
    if image_format == "JPEG":
        image.save(buffer, format=image_format, quality=86)
    else:
        image.save(buffer, format=image_format)
    return buffer.getvalue()


class SourceItemTests(unittest.IsolatedAsyncioTestCase):
    def parse_entry(self, item: str):
        return feedparser.parse(
            f"""<?xml version="1.0"?>
            <rss version="2.0">
              <channel><title>Licensed art</title><link>https://example.com</link>
                <description>Authorized feed</description>
                {item}
              </channel>
            </rss>"""
        ).entries[0]

    def make_config(self, allowed_sources: frozenset[str] = frozenset()) -> Config:
        return Config(
            token="token",
            channel="@channel",
            database_path=Path("bot.sqlite3"),
            repost_allowed_sources=allowed_sources,
            feed_url=None,
            safebooru_enabled=False,
            yandere_enabled=False,
            reddit_client_id=None,
            reddit_client_secret=None,
            reddit_subreddits=(),
            reddit_user_agent="tests",
            pinterest_access_token=None,
            x_bearer_token=None,
        )

    def test_extracts_rss_image_and_artist_attribution(self):
        entry = self.parse_entry(
            """<item>
              <title>Arknights character art</title>
              <link>https://example.com/post/1</link>
              <guid>post-1</guid><author>Artist</author>
              <enclosure url="https://example.com/art.jpg" type="image/jpeg"/>
            </item>"""
        )

        item = _feed_item(entry)

        self.assertIsNotNone(item)
        self.assertEqual(item.image_url, "https://example.com/art.jpg")
        self.assertEqual(item.creator, "Artist")
        self.assertEqual(item.source_url, "https://example.com/post/1")

    def test_skips_unrelated_incomplete_and_nsfw_feed_entries(self):
        unrelated = self.parse_entry(
            """<item><title>Other game</title><link>https://example.com/1</link>
              <enclosure url="https://example.com/art.jpg" type="image/jpeg"/></item>"""
        )
        no_image = self.parse_entry(
            """<item><title>Arknights news</title><link>https://example.com/2</link></item>"""
        )
        nsfw = self.parse_entry(
            """<item><title>Arknights NSFW art</title><link>https://example.com/3</link>
              <enclosure url="https://example.com/art.jpg" type="image/jpeg"/></item>"""
        )

        self.assertIsNone(_feed_item(unrelated))
        self.assertIsNone(_feed_item(no_image))
        self.assertIsNone(_feed_item(nsfw))

    def test_booru_allows_swimwear_and_questionable_but_skips_nudity(self):
        safe = {
            "id": 12,
            "rating": "s",
            "tags": "arknights artist:artist_one",
            "sample_url": "https://example.com/sample.jpg",
            "file_url": "https://example.com/art.jpg",
        }
        questionable = {**safe, "id": 13, "rating": "q"}
        explicit = {**safe, "rating": "e"}
        swimsuit = {**questionable, "tags": "arknights artist:artist_one swimsuit bikini"}
        nude_tag = {**questionable, "tags": "arknights artist:artist_one nude"}
        topless_tag = {**questionable, "tags": "arknights artist:artist_one topless"}

        item = _booru_item(safe)
        self.assertIsNotNone(item)
        self.assertEqual(item.creator, "artist_one")
        self.assertEqual(item.character_tags, ())
        self.assertEqual(item.image_url, "https://example.com/sample.jpg")
        with_characters = _booru_item({
            **safe,
            "tags": "arknights amiya_(arknights) texas_the_omertosa_(arknights) artist:artist_one",
        })
        self.assertEqual(with_characters.character_tags, ("Amiya", "TexasTheOmertosa"))
        self.assertIsNotNone(_booru_item(questionable))
        self.assertIsNotNone(_booru_item(swimsuit))
        self.assertIsNone(_booru_item(explicit))
        self.assertIsNone(_booru_item(nude_tag))
        self.assertIsNone(_booru_item(topless_tag))
        unknown_item = _booru_item({**safe, "tags": "arknights"})
        self.assertIsNotNone(unknown_item)
        self.assertEqual(unknown_item.creator, "")

    def test_safebooru_dapi_xml_is_parsed_into_post_attributes(self):
        body = (
            b'<?xml version="1.0"?><posts count="1"><post id="42" rating="s" '
            b'tags="arknights artist:artist_one" '
            b'file_url="https://example.com/art.jpg" '
            b'created_at="Mon Dec 07 10:30:33 +0100 2026"/></posts>'
        )

        posts = _parse_safebooru_posts(body)
        item = _booru_item(posts[0])

        self.assertEqual(posts[0]["id"], "42")
        self.assertIsNotNone(item)
        self.assertEqual(item.published, 1796635833.0)

    def test_safebooru_dapi_reports_empty_and_api_error_responses(self):
        with self.assertRaisesRegex(ValueError, "empty response"):
            _parse_safebooru_posts(b"")
        with self.assertRaisesRegex(ValueError, "search down"):
            _parse_safebooru_posts(b"<error>search down</error>")

    def test_yandere_item_allows_safe_and_questionable_but_not_explicit_or_nudity(self):
        post = {
            "id": 123,
            "rating": "s",
            "tags": "arknights artist:artist_one",
            "jpeg_url": "https://files.yande.re/image.jpg",
            "source": "https://www.pixiv.net/artworks/123456",
            "created_at": 1795070226,
        }

        item = _yandere_item(post)

        self.assertIsNotNone(item)
        self.assertEqual(item.source, "yandere")
        self.assertEqual(item.image_url, "https://files.yande.re/image.jpg")
        self.assertEqual(item.source_url, post["source"])
        self.assertEqual(item.creator, "artist_one")
        self.assertEqual(
            _yandere_item({
                **post,
                "tags": "arknights amiya_(arknights) exusiai_(arknights)",
            }).character_tags,
            ("Amiya", "Exusiai"),
        )
        self.assertIsNotNone(_yandere_item({**post, "rating": "q"}))
        self.assertIsNone(_yandere_item({**post, "rating": "e"}))
        self.assertIsNone(
            _yandere_item({**post, "rating": "q", "tags": "arknights nude artist:artist_one"})
        )

    async def test_yandere_fetch_paginates_until_older_than_30_days(self):
        now = datetime(2026, 12, 7, tzinfo=timezone.utc)
        now_timestamp = now.timestamp()
        within_month_old = now_timestamp - (YANDERE_LOOKBACK_DAYS - 1) * 86400
        outside_month = now_timestamp - (YANDERE_LOOKBACK_DAYS + 1) * 86400

        def post(post_id, created_at):
            return {
                "id": post_id,
                "rating": "s",
                "tags": "arknights artist:artist_one",
                "jpeg_url": f"https://files.yande.re/{post_id}.jpg",
                "created_at": created_at,
            }

        pages = [
            [
                post(4, now_timestamp - 100),
                post(3, now_timestamp - 200),
            ],
            [
                post(2, within_month_old),
                post(1, outside_month),
            ],
        ]
        responses = [
            SimpleNamespace(
                raise_for_status=Mock(),
                json=Mock(return_value=page),
            )
            for page in pages
        ]
        client = SimpleNamespace(get=AsyncMock(side_effect=responses))

        with patch("bot.YANDERE_PAGE_SIZE", 2):
            items = await _fetch_yandere_last_30_days(client, now=now)

        self.assertEqual([item.key for item in items], [
            _yandere_item(page_post).key for page_post in pages[0] + pages[1][:1]
        ])
        self.assertEqual(client.get.await_count, 2)
        self.assertEqual(client.get.await_args_list[1].kwargs["params"]["page"], 2)

    def test_reddit_skips_nsfw_posts(self):
        post = {
            "id": "abc",
            "title": "Arknights art",
            "author": "artist",
            "url_overridden_by_dest": "https://i.redd.it/art.jpg",
            "permalink": "/r/Arknights/comments/abc/art/",
        }

        self.assertIsNotNone(_reddit_item(post))
        self.assertIsNone(_reddit_item({**post, "over_18": True}))

    def test_pinterest_requires_image_owner_and_safe_metadata(self):
        pin = {
            "id": "pin1",
            "board_owner": "creator-id",
            "title": "Arknights art",
            "media": {"images": {"originals": {"url": "https://example.com/art.jpg"}}},
        }

        items = _pinterest_items({"items": [pin]})

        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].creator, "creator-id")
        self.assertEqual(items[0].source_url, "https://www.pinterest.com/pin/pin1/")
        self.assertEqual(_pinterest_items({"items": [{**pin, "is_nsfw": True}]}), [])

    def test_x_requires_image_and_skips_sensitive_posts(self):
        response = {
            "data": [
                {
                    "id": "tweet1",
                    "text": "Arknights character art",
                    "author_id": "user1",
                    "attachments": {"media_keys": ["media1"]},
                }
            ],
            "includes": {
                "users": [{"id": "user1", "username": "artist"}],
                "media": [{"media_key": "media1", "type": "photo", "url": "https://example.com/art.jpg"}],
            },
        }

        items = _x_items(response)

        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].creator, "artist")
        self.assertEqual(items[0].source_url, "https://x.com/artist/status/tweet1")
        sensitive = {**response, "data": [{**response["data"][0], "possibly_sensitive": True}]}
        self.assertEqual(_x_items(sensitive), [])

    def test_repost_requires_explicit_source_permission(self):
        item = _item(
            "reddit", "post1", "Arknights art", "https://example.com/art.jpg",
            "https://reddit.com/post1", "artist",
        )
        self.assertIsNotNone(item)
        self.assertTrue(_is_repost_permitted(item, self.make_config(frozenset({"reddit"}))))
        self.assertFalse(_is_repost_permitted(item, self.make_config()))

    def test_source_wide_repost_permission_requires_explicit_source_setting(self):
        item = _item(
            "feed", "post1", "Arknights art", "https://example.com/art.jpg",
            "https://example.com/post1", "artist",
        )
        self.assertIsNotNone(item)
        config = self.make_config()
        self.assertFalse(_is_repost_permitted(item, config))
        permitted_config = self.make_config(frozenset({"feed"}))
        self.assertTrue(_is_repost_permitted(item, permitted_config))

    def test_source_permission_applies_without_artist_allowlist(self):
        item = _item(
            "safebooru", "post1", "Arknights art", "https://example.com/art.jpg",
            "https://example.com/post1", "",
        )
        self.assertIsNotNone(item)
        self.assertFalse(_is_repost_permitted(item, self.make_config()))
        source_allowed = self.make_config(frozenset({"safebooru"}))
        self.assertTrue(_is_repost_permitted(item, source_allowed))
        self.assertNotIn("Artist:", _caption(item))

    def test_caption_includes_detected_character_hashtags(self):
        item = _item(
            "yandere",
            "post1",
            "Arknights art",
            "https://example.com/art.jpg",
            "https://example.com/post1",
            "artist",
            character_tags=("Amiya", "Exusiai"),
        )

        self.assertIn("#Amiya #Exusiai", _caption(item))

    def test_config_parses_source_wide_repost_permission(self):
        environ = {
            "TELEGRAM_BOT_TOKEN": "token",
            "TELEGRAM_CHANNEL": "@channel",
            "REPOST_ALLOWED_SOURCES": "feed, reddit",
        }
        with patch.dict(os.environ, environ, clear=True):
            config = Config.from_env()

        self.assertEqual(config.repost_allowed_sources, frozenset({"feed", "reddit"}))

    def test_config_defaults_to_all_sources_when_repost_permission_is_not_set(self):
        environ = {
            "TELEGRAM_BOT_TOKEN": "token",
            "TELEGRAM_CHANNEL": "@channel",
        }
        with patch.dict(os.environ, environ, clear=True):
            config = Config.from_env()

        self.assertEqual(config.repost_allowed_sources, frozenset({"all"}))

    def test_all_source_permission_allows_every_connected_source(self):
        item = _item(
            "yandere", "post1", "Arknights art", "https://example.com/art.jpg",
            "https://yande.re/post/show/post1", "artist",
        )
        self.assertIsNotNone(item)
        self.assertTrue(_is_repost_permitted(item, self.make_config(frozenset({"all"}))))

    def test_config_rejects_unknown_repost_source(self):
        environ = {
            "TELEGRAM_BOT_TOKEN": "token",
            "TELEGRAM_CHANNEL": "@channel",
            "REPOST_ALLOWED_SOURCES": "pixiv",
        }
        with patch.dict(os.environ, environ, clear=True):
            with self.assertRaisesRegex(ValueError, "Unknown REPOST_ALLOWED_SOURCES"):
                Config.from_env()

    def test_config_parses_reddit_subreddit_prefixes(self):
        environ = {
            "TELEGRAM_BOT_TOKEN": "token",
            "TELEGRAM_CHANNEL": "@channel",
            "REDDIT_CLIENT_ID": "client",
            "REDDIT_CLIENT_SECRET": "secret",
            "REDDIT_SUBREDDITS": "r/Arknights,r/r34",
        }
        with patch.dict(os.environ, environ, clear=True):
            config = Config.from_env()

        self.assertEqual(config.reddit_subreddits, ("Arknights", "r34"))

    def test_safebooru_is_default_source_when_host_has_no_source_settings(self):
        environ = {
            "TELEGRAM_BOT_TOKEN": "token",
            "TELEGRAM_CHANNEL": "@channel",
        }
        with patch.dict(os.environ, environ, clear=True):
            config = Config.from_env()

        self.assertTrue(config.safebooru_enabled)
        self.assertTrue(config.yandere_enabled)

    def test_explicitly_disabling_safebooru_without_another_source_is_invalid(self):
        environ = {
            "TELEGRAM_BOT_TOKEN": "token",
            "TELEGRAM_CHANNEL": "@channel",
            "SAFEBOORU_ENABLED": "false",
            "YANDERE_ENABLED": "false",
        }
        with patch.dict(os.environ, environ, clear=True):
            with self.assertRaisesRegex(ValueError, "Configure at least one source"):
                Config.from_env()

    def test_random_source_selection_excludes_previously_sent_items(self):
        booru_item = _item(
            "safebooru", "1", "Arknights art", "https://example.com/1.jpg",
            "https://example.com/1", "artist",
        )
        reddit_item = _item(
            "reddit", "2", "Arknights art", "https://example.com/2.jpg",
            "https://example.com/2", "artist",
        )
        self.assertIsNotNone(booru_item)
        self.assertIsNotNone(reddit_item)

        with patch("bot.random.choice", side_effect=lambda values: values[-1]):
            selected = _choose_item(
                {"safebooru": [booru_item], "reddit": [reddit_item]},
                {booru_item.key},
            )

        self.assertEqual(selected, reddit_item)
        self.assertIsNone(_choose_item({"reddit": [reddit_item]}, {reddit_item.key}))

    def test_selects_at_most_ten_unique_unsent_items_per_run(self):
        candidates = [
            _item(
                "reddit", str(index), "Arknights art",
                f"https://example.com/{index}.jpg",
                f"https://example.com/{index}", "artist",
            )
            for index in range(15)
        ]
        items = [item for item in candidates if item is not None]

        with patch("bot.random.choice", side_effect=lambda values: values[0]):
            selected = _choose_items({"reddit": items}, set())

        self.assertEqual(MAX_POSTS_PER_RUN, 10)
        self.assertEqual(len(selected), MAX_POSTS_PER_RUN)
        self.assertEqual(len({item.key for item in selected}), MAX_POSTS_PER_RUN)

    def test_selects_all_when_fewer_than_ten_new_items_exist(self):
        candidates = [
            _item(
                "reddit", str(index), "Arknights art",
                f"https://example.com/{index}.jpg",
                f"https://example.com/{index}", "artist",
            )
            for index in range(3)
        ]
        items = [item for item in candidates if item is not None]

        with patch("bot.random.choice", side_effect=lambda values: values[0]):
            selected = _choose_items({"reddit": items}, {items[0].key})

        self.assertEqual(len(selected), 2)

    def test_startup_selection_sorts_newest_first_and_skips_sent_items(self):
        older = _item(
            "feed", "old", "Arknights art", "https://example.com/old.jpg",
            "https://example.com/old", "artist", published=100,
        )
        newer = _item(
            "feed", "new", "Arknights art", "https://example.com/new.jpg",
            "https://example.com/new", "artist", published=200,
        )
        newest = _item(
            "reddit", "newest", "Arknights art", "https://example.com/newest.jpg",
            "https://example.com/newest", "artist", published=300,
        )

        selected = _choose_items(
            {"feed": [older, newer], "reddit": [newest]},
            {newer.key},
            newest_first=True,
        )

        self.assertEqual(selected, [newest, older])

    def test_parses_iso_timestamps_and_leaves_unknown_dates_oldest(self):
        self.assertEqual(
            _published_timestamp("2026-12-07T10:00:00Z"),
            1796637600.0,
        )
        self.assertEqual(_published_timestamp("not a date"), 0.0)


class StartupSchedulingTests(unittest.IsolatedAsyncioTestCase):
    async def test_posting_job_selects_newest_available_items(self):
        context = SimpleNamespace(application=SimpleNamespace())
        with patch("bot._post_art_batch", new_callable=AsyncMock) as post_batch:
            await post_next_art(context)

        post_batch.assert_awaited_once_with(context.application, newest_first=True)

    async def test_all_sources_share_one_ten_minute_posting_job(self):
        application = SimpleNamespace(
            job_queue=SimpleNamespace(run_repeating=Mock()),
            bot_data={"config": SimpleNamespace(yandere_enabled=True)},
        )
        with patch("bot._post_art_batch", new_callable=AsyncMock) as post_batch:
            await post_on_startup(application)

        application.job_queue.run_repeating.assert_called_once()
        job = application.job_queue.run_repeating.call_args
        self.assertEqual(job.kwargs["interval"], POST_INTERVAL_SECONDS)
        self.assertEqual(job.kwargs["interval"], 10 * 60)
        self.assertEqual(job.kwargs["first"], 0)
        self.assertEqual(job.kwargs["name"], "art-every-10-minutes")
        post_batch.assert_not_awaited()

    async def test_regular_posting_caps_total_candidates_at_ten(self):
        config = SimpleNamespace(database_path=Path("bot.sqlite3"))
        application = SimpleNamespace(bot_data={"config": config})
        items = [
            _item(
                "feed", str(index), "Arknights art",
                f"https://example.com/{index}.jpg",
                f"https://example.com/{index}", "artist",
                published=1000 - index,
            )
            for index in range(15)
        ]
        items = [item for item in items if item is not None]

        with (
            patch("bot._collect_candidates", new_callable=AsyncMock,
                  return_value={"feed": items}),
            patch("bot._load_sent_keys", return_value=set()),
            patch("bot._publish_items", new_callable=AsyncMock) as publish,
        ):
            await _post_art_batch(application, newest_first=True)

        publish.assert_awaited_once()
        self.assertEqual(len(publish.await_args.args[1]), MAX_POSTS_PER_RUN)

    async def test_downloads_image_for_upload_instead_of_passing_remote_url(self):
        transport = httpx.MockTransport(
            lambda request: httpx.Response(
                200,
                headers={"content-type": "image/png"},
                content=b"\x89PNG image bytes",
            )
        )
        async with httpx.AsyncClient(transport=transport) as client:
            photo = await _download_photo(client, "https://images.example/art.png")

        self.assertIsInstance(photo, InputFile)
        self.assertEqual(photo.filename, "art.png")
        self.assertIsNotNone(photo.attach_uri)

    async def test_rejects_non_image_and_oversized_downloads(self):
        def handler(request):
            if request.url.path == "/large":
                return httpx.Response(
                    200,
                    headers={
                        "content-type": "image/jpeg",
                        "content-length": str(MAX_IMAGE_BYTES + 1),
                    },
                )
            return httpx.Response(
                200,
                headers={"content-type": "text/html"},
                content=b"not an image",
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with self.assertRaisesRegex(ValueError, "Unsupported image content type"):
                await _download_photo(client, "https://images.example/page")
            with self.assertRaisesRegex(ValueError, "upload limit"):
                await _download_photo(client, "https://images.example/large")

    async def test_failed_image_is_skipped_and_does_not_stop_later_posts(self):
        first = _item(
            "feed", "first", "Arknights art", "https://example.com/1.jpg",
            "https://example.com/1", "artist",
        )
        second = _item(
            "feed", "second", "Arknights art", "https://example.com/2.jpg",
            "https://example.com/2", "artist",
        )
        config = SimpleNamespace(database_path=Path("bot.sqlite3"), channel="@channel")
        bot = SimpleNamespace(send_photo=AsyncMock())
        application = SimpleNamespace(bot_data={"config": config}, bot=bot)
        upload = InputFile(_image_bytes(1), filename="art.png", attach=True)

        with (
            patch("bot._collect_candidates", new_callable=AsyncMock, return_value={}),
            patch("bot._load_sent_keys", return_value=set()),
            patch("bot._load_sent_image_hashes", return_value=set()),
            patch("bot._load_sent_perceptual_hashes", return_value=set()),
            patch("bot._is_known_duplicate", return_value=False),
            patch("bot._choose_items", return_value=[first, second]),
            patch(
                "bot._download_photo",
                new_callable=AsyncMock,
                side_effect=[ValueError("not downloadable"), upload],
            ),
            patch("bot._record_sent_batch") as record_sent,
            patch("bot.asyncio.sleep", new_callable=AsyncMock),
        ):
            await _post_art_batch(application)

        bot.send_photo.assert_awaited_once()
        self.assertEqual(bot.send_photo.await_args.kwargs["photo"], upload)
        record_sent.assert_called_once()
        self.assertEqual(record_sent.call_args.args[:2], (config.database_path, [second.key]))

    async def test_multiple_arts_are_sent_in_one_media_group(self):
        items = [
            _item(
                "feed", str(index), "Arknights art",
                f"https://example.com/{index}.jpg",
                f"https://example.com/{index}", "artist",
            )
            for index in range(2)
        ]
        config = SimpleNamespace(database_path=Path("bot.sqlite3"), channel="@channel")
        bot = SimpleNamespace(
            send_photo=AsyncMock(),
            send_media_group=AsyncMock(),
        )
        application = SimpleNamespace(bot_data={"config": config}, bot=bot)
        photos = [
            InputFile(_image_bytes(index), filename=f"{index}.png", attach=True)
            for index in range(2)
        ]

        with (
            patch("bot._collect_candidates", new_callable=AsyncMock, return_value={}),
            patch("bot._load_sent_keys", return_value=set()),
            patch("bot._load_sent_image_hashes", return_value=set()),
            patch("bot._load_sent_perceptual_hashes", return_value=set()),
            patch("bot._is_known_duplicate", return_value=False),
            patch("bot._choose_items", return_value=items),
            patch("bot._download_photo", new_callable=AsyncMock, side_effect=photos),
            patch("bot._record_sent_batch") as record_sent,
        ):
            await _post_art_batch(application)

        bot.send_photo.assert_not_awaited()
        bot.send_media_group.assert_awaited_once()
        media = bot.send_media_group.await_args.kwargs["media"]
        self.assertEqual(len(media), 2)
        self.assertEqual([entry.caption for entry in media], [_caption(item) for item in items])
        self.assertTrue(all(entry.media.attach_uri for entry in media))
        record_sent.assert_called_once()
        self.assertEqual(
            record_sent.call_args.args[:2],
            (config.database_path, [item.key for item in items]),
        )

    async def test_same_image_from_another_source_is_not_republished(self):
        first = _item(
            "yandere", "one", "Arknights art", "https://example.com/one.jpg",
            "https://example.com/one", "artist",
        )
        duplicate = _item(
            "safebooru", "two", "Arknights art", "https://example.com/two.jpg",
            "https://example.com/two", "artist",
        )
        with tempfile.TemporaryDirectory() as directory:
            config = SimpleNamespace(
                database_path=Path(directory) / "bot.sqlite3",
                channel="@channel",
            )
            bot = SimpleNamespace(
                send_photo=AsyncMock(),
                send_media_group=AsyncMock(),
            )
            application = SimpleNamespace(bot_data={"config": config}, bot=bot)
            photo = InputFile(_image_bytes(5), filename="art.png", attach=True)

            with patch("bot._download_photo", new_callable=AsyncMock, return_value=photo):
                await _publish_items(application, [first])
                await _publish_items(application, [duplicate])
                await _publish_items(application, [duplicate])

            bot.send_photo.assert_awaited_once()
            bot.send_media_group.assert_not_awaited()
            self.assertIn(duplicate.key, _load_sent_keys(config.database_path))
            self.assertEqual(len(_load_sent_image_hashes(config.database_path)), 1)
            self.assertEqual(len(_load_sent_perceptual_hashes(config.database_path)), 1)

    async def test_resized_recompressed_art_is_skipped_as_duplicate(self):
        first = _item(
            "yandere", "one", "Arknights art", "https://example.com/one.jpg",
            "https://example.com/one", "artist",
        )
        duplicate = _item(
            "safebooru", "two", "Arknights art", "https://example.com/two.jpg",
            "https://example.com/two", "artist",
        )
        original_data = _image_bytes(9)
        variant = Image.open(BytesIO(original_data)).resize((91, 91), Image.Resampling.LANCZOS)
        variant_buffer = BytesIO()
        variant.save(variant_buffer, format="JPEG", quality=78)
        variant_data = variant_buffer.getvalue()
        first_hash = _perceptual_hash(original_data)
        variant_hash = _perceptual_hash(variant_data)
        self.assertTrue(_is_perceptual_duplicate(variant_hash, {first_hash}))
        self.assertFalse(
            _is_perceptual_duplicate(_perceptual_hash(_image_bytes(23)), {first_hash})
        )

        with tempfile.TemporaryDirectory() as directory:
            config = SimpleNamespace(
                database_path=Path(directory) / "bot.sqlite3",
                channel="@channel",
            )
            bot = SimpleNamespace(
                send_photo=AsyncMock(),
                send_media_group=AsyncMock(),
            )
            application = SimpleNamespace(bot_data={"config": config}, bot=bot)
            uploads = [
                InputFile(original_data, filename="first.png", attach=True),
                InputFile(variant_data, filename="copy.jpg", attach=True),
            ]

            with patch(
                "bot._download_photo",
                new_callable=AsyncMock,
                side_effect=uploads,
            ):
                await _publish_items(application, [first])
                await _publish_items(application, [duplicate])

            bot.send_photo.assert_awaited_once()
            bot.send_media_group.assert_not_awaited()

    async def test_albums_are_grouped_in_batches_of_at_most_ten(self):
        items = [
            _item(
                "yandere", str(index), "Arknights art",
                f"https://example.com/{index}.jpg",
                f"https://example.com/{index}", "artist",
                published=1000 - index,
            )
            for index in range(12)
        ]
        config = SimpleNamespace(database_path=Path("bot.sqlite3"), channel="@channel")
        bot = SimpleNamespace(send_photo=AsyncMock(), send_media_group=AsyncMock())
        application = SimpleNamespace(bot_data={"config": config}, bot=bot)
        sent_batches = []

        def record_sent(_database_path, keys, _content_hashes, _perceptual_hashes):
            sent_batches.append(keys)

        with (
            patch("bot._load_sent_keys", return_value=set()),
            patch("bot._load_sent_image_hashes", return_value=set()),
            patch("bot._load_sent_perceptual_hashes", return_value=set()),
            patch("bot._is_known_duplicate", return_value=False),
            patch(
                "bot._download_photo",
                new_callable=AsyncMock,
                side_effect=[
                    InputFile(_image_bytes(index), filename=f"{index}.png", attach=True)
                    for index in range(12)
                ],
            ),
            patch("bot._record_sent_batch", side_effect=record_sent),
        ):
            await _publish_items(application, items)

        self.assertEqual(bot.send_media_group.await_count, 2)
        album_sizes = [
            len(call.kwargs["media"])
            for call in bot.send_media_group.await_args_list
        ]
        self.assertEqual(album_sizes, [MAX_MEDIA_GROUP_SIZE, 2])
        self.assertTrue(all(size <= MAX_MEDIA_GROUP_SIZE for size in album_sizes))
        self.assertEqual(sum(len(batch) for batch in sent_batches), 12)


if __name__ == "__main__":
    unittest.main()
