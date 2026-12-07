import feedparser
import unittest

from bot import _feed_item


class FeedItemTests(unittest.TestCase):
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

    def test_extracts_arknights_art_and_attribution(self):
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
        self.assertEqual(item.author, "Artist")
        self.assertEqual(item.source_url, "https://example.com/post/1")

    def test_ignores_unrelated_or_non_image_entries(self):
        unrelated = self.parse_entry(
            """<item><title>Other game</title><link>https://example.com/1</link>
              <enclosure url="https://example.com/art.jpg" type="image/jpeg"/></item>"""
        )
        no_image = self.parse_entry(
            """<item><title>Arknights news</title><link>https://example.com/2</link></item>"""
        )
        local_image = self.parse_entry(
            """<item><title>Arknights art</title><link>https://example.com/3</link>
              <enclosure url="file:///tmp/art.jpg" type="image/jpeg"/></item>"""
        )

        self.assertIsNone(_feed_item(unrelated))
        self.assertIsNone(_feed_item(no_image))
        self.assertIsNone(_feed_item(local_image))


if __name__ == "__main__":
    unittest.main()
