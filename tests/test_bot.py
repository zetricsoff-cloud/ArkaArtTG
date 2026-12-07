import feedparser
import os
import unittest
from pathlib import Path
from unittest.mock import patch

from bot import (
    Config,
    MAX_POSTS_PER_RUN,
    _booru_item,
    _choose_item,
    _choose_items,
    _feed_item,
    _is_repost_permitted,
    _item,
    _pinterest_items,
    _reddit_item,
    _x_items,
)


class SourceItemTests(unittest.TestCase):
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

    def make_config(self, allowlist: frozenset[str]) -> Config:
        return Config(
            token="token",
            channel="@channel",
            database_path=Path("bot.sqlite3"),
            repost_allowlist=allowlist,
            feed_url=None,
            safebooru_enabled=False,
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

    def test_booru_requires_safe_rating_and_known_artist(self):
        safe = {
            "id": 12,
            "rating": "s",
            "tags": "arknights artist:artist_one",
            "file_url": "https://example.com/art.jpg",
        }
        explicit = {**safe, "rating": "e"}
        unknown_artist = {**safe, "tags": "arknights"}

        item = _booru_item(safe)
        self.assertIsNotNone(item)
        self.assertEqual(item.creator, "artist_one")
        self.assertIsNone(_booru_item(explicit))
        self.assertIsNone(_booru_item(unknown_artist))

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

    def test_repost_requires_explicit_creator_allowlist(self):
        item = _item(
            "reddit", "post1", "Arknights art", "https://example.com/art.jpg",
            "https://reddit.com/post1", "artist",
        )
        self.assertIsNotNone(item)
        self.assertTrue(_is_repost_permitted(item, self.make_config(frozenset({"reddit:artist"}))))
        self.assertFalse(_is_repost_permitted(item, self.make_config(frozenset())))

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

    def test_explicitly_disabling_safebooru_without_another_source_is_invalid(self):
        environ = {
            "TELEGRAM_BOT_TOKEN": "token",
            "TELEGRAM_CHANNEL": "@channel",
            "SAFEBOORU_ENABLED": "false",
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

    def test_selects_at_most_ten_unique_unsent_items(self):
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
        self.assertEqual(len(selected), 10)
        self.assertEqual(len({item.key for item in selected}), 10)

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


if __name__ == "__main__":
    unittest.main()
