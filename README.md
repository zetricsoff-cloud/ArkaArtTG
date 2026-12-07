# ArkaArtTG

Telegram bot that checks configured art sources immediately at startup.
Safebooru and other configured sources are checked hourly. Yande.re is checked
immediately and then every 10 minutes; each check looks through all pages for
Arknights posts from the rolling last 30 days and sends every new, unsent match.
Every new, unsent match from each source is sent; media groups contain at most
10 images each. Previously published images are detected by their downloaded
file content and skipped across sources; sent items and image fingerprints are
tracked in SQLite.

## Supported sources

- **Safebooru** — public DAPI; `safe` and `questionable` ratings are considered,
  swimwear is allowed, and `explicit` plus tags indicating nudity are filtered
  out. Artist attribution is included when the post provides an artist tag.
  Its XML DAPI response is parsed directly, and results are sorted by newest post ID.
- **Yande.re** — public JSON API; `safe` and `questionable` Arknights posts from
  the last 30 days are paginated and checked every 10 minutes. Explicit ratings
  and posts marked for nudity are filtered out. Some entries link to Pixiv, but
  this is not direct Pixiv search.
- **Reddit** — official Data API using OAuth app credentials; search is limited
  to the configured subreddits.
- **Pinterest** — official API v5 pin search; requires an access token with
  access to the search endpoint.
- **X/Twitter** — official API v2 recent search; requires an API bearer token
  and only searches the last seven days.
- **RSS/Atom** — optional URL configured by `ART_FEED_URL`.
- **Pixiv** — direct search/scraping is not implemented. Use only a permitted
  official feed via `ART_FEED_URL`; the bot does not use unofficial Pixiv APIs.

API availability, scopes, quotas, and pricing depend on each platform's current
developer terms. The bot makes no attempt to bypass access controls or limits.

## Reposting and content filters

`REPOST_ALLOWED_SOURCES` controls source-wide reposting. Set it to `all` to
allow every connected source, or list selected sources:
`safebooru`, `yandere`, `reddit`, `pinterest`, `x`, `feed`. This setting
assumes the operator has secured permission to republish those works; public
API access alone does not grant those rights.

The bot does not use a per-artist allowlist. A source is skipped unless it is
listed explicitly or the setting is `all`.

Explicit ratings and metadata tags indicating nudity are filtered out;
swimsuits and bikinis are allowed. Safebooru `questionable` is included unless
its tags indicate nudity. This relies on platform metadata and text; the bot
cannot visually classify an image or correct missing/incorrect source labels.
Review each source's output and use only sources with suitable content.

Every post includes its source link and creator attribution. The bot host must
be able to download the image URL. It then uploads the image to Telegram
(maximum 10 MB per image); broken or unsupported image URLs are skipped without
interrupting the rest of the batch. Images are buffered in memory only, not
written to disk, and the buffers are released after the upload finishes.
Safebooru sample/JPEG versions are preferred over full-size originals to avoid
Telegram's per-photo size limit where possible.

## Setup

1. Create a Telegram bot with BotFather, add it as an administrator to the
   public channel, and grant permission to post.
2. Use Python 3.10+ and install dependencies:

   ```sh
   python3 -m venv .venv
   . .venv/bin/activate
   pip install -r requirements.txt
   ```

3. Copy `.env.example` to `.env` for reference. The application reads
   environment variables directly and does not load `.env` automatically.
   Export the Telegram values. Safebooru and Yande.re are enabled by default.

   ```sh
   export TELEGRAM_BOT_TOKEN="..."
   export TELEGRAM_CHANNEL="@your_public_channel"
   # Operator confirms permission to repost from every connected source:
   export REPOST_ALLOWED_SOURCES="all"
   python bot.py
   ```

   For specific sources instead of all, set a comma-separated list such as
   `REPOST_ALLOWED_SOURCES="safebooru,yandere"`. To disable Safebooru, set
   `SAFEBOORU_ENABLED=false` and `YANDERE_ENABLED=false`, then configure
   another source.

   For other sources, set their credentials and options from `.env.example`.
   Reddit requires both OAuth app credentials and `REDDIT_SUBREDDITS`.
   `TELEGRAM_CHANNEL` can also be a channel ID such as `-1001234567890`.
   Keep all bot and API credentials private. Set `DATABASE_PATH` to choose a
   different SQLite file location.

   If a bot token is ever pasted into a chat, issue, screenshot, or log, revoke
   it immediately with BotFather, set the newly generated token in Bothost's
   environment variables, and restart the bot. Do not rely on deleting the
   message; exposed tokens should be treated as compromised.

If an API request fails, its error is logged and other enabled sources are
still checked. If no new eligible item is found, the bot waits until the next
hourly run.

## Tests

```sh
python3 -m unittest discover -s tests
```
