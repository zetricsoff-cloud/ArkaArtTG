# ArkaArtTG

Telegram bot that checks configured art sources immediately at startup and
then once per hour. On startup it publishes up to 10 of the newest available
Arknights images; later runs randomly choose among enabled sources with
eligible items. Posts are spaced two seconds apart and tracked in SQLite.

## Supported sources

- **Safebooru** — public DAPI; only posts rated `safe` are considered. Artist
  attribution is included when the post provides an artist tag. Its XML DAPI
  response is parsed directly, and results are sorted by newest post ID.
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

Use only artwork for which you have permission to republish. `REPOST_ALLOWED_SOURCES`
allows every matching work from a source, but must only be set when that
source's terms explicitly permit broad image republication. Valid values:
`safebooru`, `reddit`, `pinterest`, `x`, `feed`. Do not assume that a publicly
accessible API or user-uploaded image grants this permission.

For creator-specific permission, use `REPOST_ALLOWLIST` with entries such as
`reddit:artistname,x:artistname,safebooru:artist_tag`. Pinterest uses the
returned board-owner ID; RSS/Atom uses the feed author's name. Entries are
case-insensitive. If neither setting authorizes an item, the bot skips it.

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
   # Set only when the feed's terms explicitly allow reposting all its images:
   export REPOST_ALLOWED_SOURCES="feed"
   python bot.py
   ```

   If the source does not grant broad repost permission, leave
   `REPOST_ALLOWED_SOURCES` empty and add only permitted creators to
   `REPOST_ALLOWLIST`. With no permission settings the bot runs but skips all
   images rather than assuming permission. To disable Safebooru, set
   `SAFEBOORU_ENABLED=false` and configure another source.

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
