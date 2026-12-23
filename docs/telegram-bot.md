# Telegram bot

Send the Telegram bot a photo, a video or a link in a private chat, and it
is added to the index under **your** account. It only works for users who
have linked their Telegram account; everything from anyone else is
ignored before anything is downloaded.

It runs as the `telegram-bot` container, together with a local
`telegram-bot-api` server so files up to 2000 MB can be indexed. The bot
polls Telegram for messages, so it needs no published port and no
reverse-proxy route. Its variables are listed in
[Configuration](configuration.md#telegram-bot-telegram-bot).

**Contents**

- [Setup](#setup)
- [Linking](#linking)
- [Sending media and tags](#sending-media-and-tags)
- [Links](#links)
- [Retries and /stop](#retries-and-stop)
- [Commands](#commands)
- [File size and the local Bot API server](#file-size-and-the-local-bot-api-server)
- [Troubleshooting](#troubleshooting)

## Setup

1. **Create the bot.** Message [@BotFather](https://t.me/BotFather), send
   `/newbot`, and put the token in `TELEGRAM_BOT_TOKEN`. Put its @handle in
   `TELEGRAM_BOT_NAME` on the web app, so the settings page can tell users
   whom to message.
2. **Give it an index account.** The bot signs in as `INDEX_BOT_USERNAME`
   (`Bot`) with that account's app password in `INDEX_BOT_APP_PASSWORD`,
   generated on **Untagged** (`/queue`) while logged in as that account.
   The first login asks for a new password for the account; the bot never
   uses it. The Discord bot can use the same account and app password.
3. **List that account in `DELEGATED_UPLOADERS`** on the web app (the
   default, `Bot`, already does). Without it, the bot can't upload for
   anyone and can't look up who a sender is, so nothing is indexed.
4. **Set up the local Bot API server:**
   - Get an api_id and api_hash at [my.telegram.org](https://my.telegram.org)
     → *API development tools*, and set `TELEGRAM_API_ID` and
     `TELEGRAM_API_HASH`. They identify the server, not the bot.
   - Log the bot out of Telegram's cloud API, once, before the first start:

     ```bash
     curl -s "https://api.telegram.org/bot<YOUR_BOT_TOKEN>/logOut"
     ```

     A local server can't take over a bot that is still signed in to the
     cloud API, and the error you would get is a bare 401.
5. **Build and start it.** Every image builds from the repository root,
   and `./build.sh` picks the right Dockerfile.

   ```bash
   ./build.sh telegram
   docker compose up -d telegram-bot-api telegram-bot
   ```

6. **Each user links their account** on the index; see [Linking](#linking).

## Linking

On the index, open **Settings** (the cogwheel) → **Connect Telegram** and
enter your Telegram account. Send the bot `/start` first: it replies with
your numeric ID, ready to paste.

The form also takes an @username, but the numeric ID is safer. A username
can be given up and then registered by someone else, whose messages would
then be filed under your account. The numeric ID never changes. So a
username is only used to find you **once**: the first time it matches,
your numeric ID is saved, and from then on only the ID counts. Changing
the username in the form clears the saved ID, so you can link again on
purpose. Two index accounts can't link the same Telegram account.

The bot asks the index who a sender is (`GET /api/telegram/user`); it has
no access to the database.

## Sending media and tags

**Tags come from the caption.** A caption counts as tags if it is one line
of at most 200 characters, without links or mentions, and is either
comma-separated or a single word: `cats,funny` is tags, `look at this lol`
is not. `TELEGRAM_INGEST_TAGS` (`telegram`) is added to everything.

**Nothing untagged is indexed.** Media sent without tags is held, and the
bot asks for them. Then either:

- **reply** with tags to the item, to tag just that item, or to the bot's
  question, to tag everything that question asked about (a photo album,
  the links in one message, a Bunkr album or MEGA folder); or
- **send a tag list** on its own, to tag everything you have waiting. Send
  ten photos, then type `holiday,beach`.

Waiting items are forgotten after `TELEGRAM_PENDING_TTL` (a day).
`/pending` lists them and `/cancel` drops them. The bot only remembers
Telegram's reference to the file, not the file itself, so nothing is
downloaded for an item you never tag.

**Albums** count as one: Telegram puts the caption on only one item of an
album, so the bot collects the album for a moment and applies the caption
to every item in it.

**Private:** `/private` makes what you send next
[private](using.md#private-media); `/public` switches back. Public items
are announced in Discord like any other upload; private ones are not.

## Links

Send a link, and the bot downloads what it points at: directly for a link
to a file, through yt-dlp for video sites, file by file for a
[Bunkr](link-downloads.md#bunkr) file or album, through Filester's
API for a [Filester](link-downloads.md#filester) file, file by file
through GoFile's API for a [GoFile](link-downloads.md#gofile) folder, and
through Real-Debrid (over Cloudflare WARP) or straight from MEGA for a
[MEGA](link-downloads.md#mega) file or folder. [Link downloads](link-downloads.md) describes how links
are handled, logged in and limited. A page that no yt-dlp extractor
recognises and that doesn't serve a file is checked for a video player of
its own, and refused when it has none.

A MEGA link sent without its key (the part after `#`) can't be read, so
the bot asks for the key. Send it as your next message, or reply with it
to the bot's question when several links wait. The link is then handled
as if you had sent it whole, with the tags of its own message. `/pending`
lists links waiting for a key and `/cancel` drops them too.

The tag rules are the same as for media: `cats,funny https://…` is indexed
right away, while a bare link is held until it gets tags, and nothing is
fetched until then. Several links in one message are held separately.
While a download runs, the bot shows "⬇️ Downloading…".

Files of a MEGA folder, Bunkr album or file link that the index already
holds from an earlier time are skipped before anything is downloaded or
asked about. See [Links sent again](link-downloads.md#links-sent-again).

## Retries and /stop

An item that fails for a reason that may pass is tried again later: a
network error, a server error from the site, MEGA's transfer quota,
Telegram not handing over the file, or the index restarting or refusing
the bot's login. The bot says when ("🔁 Trying it again in 1m (attempt
2/6)"), and replies to your message with the result. Retries wait 60
seconds, then twice as long each time, up to an hour, for 5 attempts. They
are kept in Redis, so they survive a restart of the bot. Only what failed
is tried again: the other files of the same folder or album are not
downloaded twice. Answers that won't change are not retried: an
unsupported type, a file over the limit, a link that no longer exists.
`TELEGRAM_INGEST_RETRY=false` turns retries off; the other
`TELEGRAM_INGEST_RETRY_*` variables tune them.

`/stop` stops what the bot is doing for you:

- the download running now (a MEGA folder or Bunkr album stops at the
  file it is on, a video download within a few seconds);
- messages you sent meanwhile that are still waiting their turn;
- an album still arriving;
- your queued retries.

What is already in the index stays. Items waiting for tags or a MEGA key
keep waiting; `/cancel` forgets those.

The bot handles your messages in the order you sent them, one after the
other, while other people's messages and your commands are handled
straight away. `/pending` answers in the middle of a long download, and
another user's 500-file folder doesn't hold you up.

## Commands

| Command | Effect |
|---|---|
| `/start` | Whether you are linked, and your numeric ID to paste on the settings page if not |
| *(media or a link)* | Index it |
| `/private` | Save what you send next as private |
| `/public` | Back to public |
| `/pending` | List what is waiting for tags, and MEGA links waiting for their key |
| `/cancel` | Forget what is waiting |
| `/stop` | Stop the running download, what waits its turn, and queued retries ([more](#retries-and-stop)) |

The bot only works in private chats.

## File size and the local Bot API server

Telegram's cloud API won't hand a bot any file larger than 20 MB. The
stack therefore runs its own Bot API server, `telegram-bot-api`, which
raises the limit to 2000 MB. In this mode Telegram writes each file into
the server's work directory, and the bot reads it from there instead of
downloading it.

Two parts of the compose file make that work:

- **The work directory is one volume, mounted at the same path in both
  containers** (`/var/lib/telegram-bot-api`). If the paths differ, the
  bot can't find the files. It checks the directory at startup and each
  file before use, and says what is wrong.
- **The bot runs as user `101:101`**, the user the Bot API server runs
  as. The server doesn't clean up its work directory; the bot deletes
  each file after uploading it, which it can only do as that user.

The work directory's folder names contain the bot token, so treat the
volume like any other secret.

**To use the cloud API instead,** set `TELEGRAM_API_BASE` to an empty
value and remove the `telegram-bot-api` service. Files over 20 MB are then
answered with a message pointing to the [WebDAV inbox](webdav.md).

## Troubleshooting

| Symptom in the bot's log | Cause |
|---|---|
| `gunicorn … RuntimeError: SECRET_KEY environment variable is not set` | The image tagged `index-telegram-bot` is the web app, built from the wrong Dockerfile. Rebuild with `./build.sh telegram`. `docker image inspect index-telegram-bot:latest --format '{{.Config.Env}}'` should list `BOT_MODULE=telegram_bot.bot`. |
| `RuntimeError: TELEGRAM_BOT_TOKEN environment variable is not set` | The token is unset. Only this container stops; the rest of the stack keeps running. |
| `the index rejected the app password … DELEGATED_UPLOADERS` | The bot's account isn't in `DELEGATED_UPLOADERS`, or its app password is wrong. |
| The bot answers `/start` but indexes nothing | The sender isn't linked on the settings page, or is linked to another index account. |
| `error: environment variable TELEGRAM_API_ID is required` | The Bot API server has no api_id and api_hash. |
| `401 Unauthorized` from the Bot API server | The bot was never logged out of the cloud API; run the `logOut` call from the setup, once. |
| `… is not mounted in this container` | The `telegram_api_data` volume is missing from the bot, or mounted at a different path than in `telegram-bot-api`. |
| `… is not writable by uid 0`, or files pile up in the volume | The bot isn't running as user `101:101`. |

Some behaviour that can look like a fault:

- An unlinked sender is told why nothing happens at most once an hour.
- If the index can't be reached, the bot says so, rather than telling a
  linked user that they aren't linked. Nothing is downloaded in the
  meantime.
- If the index refuses the bot's app password, the bot stops calling it
  for `AUTH_RETRY_SECONDS` (15 minutes), so it never gets its container
  banned.
