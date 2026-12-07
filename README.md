# ArkaArtTG

Telegram bot that posts one new Arknights image from an authorized RSS/Atom
feed on startup and then once per hour. It keeps a local SQLite database so
an item is not posted twice. Images without a direct image URL, source link,
or an Arknights title/tag/description are skipped.

Use only a feed whose terms or the artist explicitly allow reposting. Posts
include the feed item's source link and artist field when available. Telegram
must be able to fetch the image URL directly.

## Setup

1. Create a Telegram bot with BotFather, add it as an administrator to the
   public channel, and give it permission to post.
2. Use Python 3.10+ and install dependencies:

   ```sh
   python3 -m venv .venv
   . .venv/bin/activate
   pip install -r requirements.txt
   ```

3. Configure the required environment variables (see `.env.example` for the
   variable names). For example:

   ```sh
   export TELEGRAM_BOT_TOKEN="..."
   export TELEGRAM_CHANNEL="@your_public_channel"
   export ART_FEED_URL="https://example.com/authorized-feed.xml"
   python bot.py
   ```

   `TELEGRAM_CHANNEL` can also be a channel ID such as `-1001234567890`.
   Keep the bot token private. Set `DATABASE_PATH` to choose another SQLite
   file location.

The bot checks the feed immediately at startup and then every 3600 seconds.
It posts the oldest eligible item it has not posted before. If no new eligible
item is available, it logs that fact and waits for the next hourly check.
Feed errors and Telegram API errors are logged by the application.

Run the focused tests with:

```sh
python3 -m unittest discover -s tests
```