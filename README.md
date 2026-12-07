# ArkaArtTG

Telegram bot that checks configured art sources at startup and once per hour,
then publishes up to 10 new Arknights images per hourly run. It randomly
chooses among enabled sources that have eligible items, spaces posts two
seconds apart, and tracks sent posts in SQLite.

## Supported sources

- **Safebooru** — public DAPI; only posts rated `safe` with an artist tag are
  considered.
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

Use only artwork for which you have permission to republish. Add the creator
handles/IDs you have permission for to `REPOST_ALLOWLIST`, using entries like
`reddit:artistname,x:artistname,safebooru:artist_tag`. Pinterest uses the
returned board-owner ID; RSS/Atom uses the feed author's name. Entries are
case-insensitive. Items without a creator matching this explicit allowlist are
skipped; a platform API being public does not grant repost rights.

Known adult/NSFW flags, Safebooru ratings other than `safe`, and common NSFW
keywords are filtered out. This relies on platform metadata and text; it cannot
visually classify an image or correct missing/incorrect source labels. Review
each source's output and use only sources with suitable content.

Every post includes its source link and creator attribution. Telegram must be
able to fetch the image URL directly.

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
   Export the Telegram values. Safebooru is enabled by default, so no extra
   source variable is needed for startup:

   ```sh
   export TELEGRAM_BOT_TOKEN="..."
   export TELEGRAM_CHANNEL="@your_public_channel"
   export REPOST_ALLOWLIST="safebooru:artist_tag"
   python bot.py
   ```

   Add only artists for whose work you have permission to repost to
   `REPOST_ALLOWLIST`. Without an allowlist the bot will run, but it will skip
   every artwork rather than assume repost permission. To disable Safebooru,
   set `SAFEBOORU_ENABLED=false` and configure another source.

   For other sources, set their credentials and options from `.env.example`.
   Reddit requires both OAuth app credentials and `REDDIT_SUBREDDITS`.
   `TELEGRAM_CHANNEL` can also be a channel ID such as `-1001234567890`.
   Keep all bot and API credentials private. Set `DATABASE_PATH` to choose a
   different SQLite file location.

If an API request fails, its error is logged and other enabled sources are
still checked. If no new eligible item is found, the bot waits until the next
hourly run.

## Tests

```sh
python3 -m unittest discover -s tests
```
