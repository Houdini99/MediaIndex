# Link downloads

Both bots can index what a link points at, not just files sent to them
directly. This page describes how a link becomes a file. It is the same
code in both bots (`bots_common/`), with the differences noted. For the
settings, see [Configuration](configuration.md#discord-bot-discord-bot).

**Contents**

- [How a link is handled](#how-a-link-is-handled)
- [Video sites (yt-dlp)](#video-sites-yt-dlp)
- [Bunkr](#bunkr)
- [Filester](#filester)
- [GoFile](#gofile)
- [MEGA](#mega)
  - [Real-Debrid through Cloudflare WARP](#real-debrid-through-cloudflare-warp)
- [Site logins](#site-logins)
- [YouTube PO tokens](#youtube-po-tokens)
- [Limits](#limits)
- [Which addresses are fetched](#which-addresses-are-fetched)
- [When yt-dlp breaks for a site](#when-yt-dlp-breaks-for-a-site)

## How a link is handled

1. **A link that names a media file** (`…/cat.gif`, or a
   `…?format=jpg`-style link) is downloaded directly. If it answers with a
   web page instead of the file, it is refused rather than indexed as a
   broken file. [Bunkr](#bunkr) links are the exception: they are pages,
   and the bots fetch the file behind them. A Bunkr album link becomes one
   download per file. [MEGA](#mega) file and folder links are read through
   MEGA's own API, and [GoFile](#gofile) links through GoFile's; a folder
   becomes one download per file.
2. **A link a yt-dlp extractor claims** (YouTube, TikTok, Reddit, X and the
   other sites yt-dlp supports) is downloaded with yt-dlp.
3. **Any other link** is asked what it serves, with one `HEAD` request, the
   way Discord's own link previews work. If the answer is an image or video
   type the index accepts, it is downloaded directly, under the filename the
   server offers if it offers one. This is how CDN links such as
   `https://files.example/ab/cd/<md5>`, which name no file, are recognised.
   A Bunkr link that names no file, and a [Filester](#filester) link,
   are asked through the site's own API instead.
   At most 4 links per message are asked, each with a 15-second timeout.
4. **What is left** is checked for a video with yt-dlp's generic
   extractor, fetching metadata only: a page with its own video player
   (an HTML5 `<video>` tag, an HLS stream) is downloaded if it holds
   exactly one video, and tagged with the site's address
   (`example.com`). A page with several videos is refused rather than
   guessed at. At most `DISCORD_YTDLP_MAX_PROBES` or
   `TELEGRAM_YTDLP_MAX_PROBES` links per message are checked. The
   Telegram bot checks when the link arrives, so it can say straight
   away that nothing is there; the download still waits for tags.

Article pages and other links without media end up refused, with a 🚫
in Discord or a reply in Telegram.

## Links sent again

The index remembers which link each file came from, for links that name
one fixed file: a MEGA file (alone or in a folder), a Bunkr file page,
a Filester file, and a file in a GoFile folder. Paste the same MEGA or
GoFile folder a week later and the bots
download only the files that are new. The rest are skipped before a byte
is downloaded:

- On Discord, a folder's or album's status message says how many it
  skipped ("♻️ 480 already in the index from an earlier time — not
  downloaded again"). A single link says which item it is.
- On Telegram, the bot says so in one reply and asks for tags only for
  the new files.

The index stores a hash of the bot's id for the link (`mega:<folder>/<file>`,
`bunkr:<slug>`, `gofile:<file>`), never the link itself or its MEGA key. A file sent again
and rejected as a duplicate also records its link, so files indexed before
this feature are skipped from their next time on. Deleting an item forgets
its links. Video-site pages and plain media links are fetched every time,
as before: the content behind them can change.

## Video sites (yt-dlp)

- Separate video and audio streams are merged into one MP4 with ffmpeg.
- The site the video came from is added as a tag (`youtube`, `tiktok`, …),
  next to any tags in the message.
- The resolution is capped at `*_YTDLP_QUALITY` (1080 by default). The cap
  is a preference, not a filter: a vertical 1080p video still qualifies.
  H.264 is preferred at every height, so the file plays in every browser.
- A site that refuses non-browser clients with HTTP 403 is tried once more
  with a Chrome browser fingerprint.
- Some sites sign a download link for whoever loaded the page, so a copied
  download link fails from the server. For those, the bots download from
  the video page instead (see `bots_common/parsing.py`).
- Progress is written to the container log: per-stream progress, the
  merge, and the final size.
- When yt-dlp reports a link as having nothing to download (*no video in
  this post*, *video unavailable*, a private video), the link is answered
  with 🚫 and not retried. Real failures are logged with their details,
  and retried ([Discord](discord-bot.md#retries),
  [Telegram](telegram-bot.md#retries-and-stop)).

The bot images install the newest yt-dlp when they are built; run
`./build.sh` again to update it.

## Bunkr

yt-dlp has no Bunkr support, so the bots handle Bunkr themselves
(`bots_common/bunkr.py`). A Bunkr link is a page, even when it ends in
`.mp4`, and the file behind it needs a download token that expires after a
few hours. The bots get the file the way the page's Download button does:

1. The page gives the file's id and the address of Bunkr's signing service.
2. Bunkr's API gives the file's address on its CDN and its original name.
3. The signing service adds a fresh token to that address.

This runs right before every download, so a Telegram link waiting for its
tags, or a Discord retry hours later, still gets a working token. File
pages (`/f/…`, and the older `/v/…` and `/i/…`) and the Download button's
own link (`dl.bunkr…/file/<id>`) work on any Bunkr domain. Each file counts
against the direct-link limit (`*_LINK_MAX_MB`), and every request is
checked like any other download (see
[Which addresses are fetched](#which-addresses-are-fetched)).

### Albums

An album link (`/a/…`) is read once, with one request for its list of
files, and each image or video in it is then downloaded as above, as if
its link had been sent on its own. The tags in the message apply to every
file.

- Files are taken in album order, up to `*_ALBUM_MAX_FILES` per album
  (20 by default). `0` turns albums off.
- Files the index doesn't take (archives, documents) are skipped.
- When files are left out, the bot says so, naming the album and how
  many files it took. In Discord this is the top of the album's one
  status message, which then lists each file as it is done (see
  [Discord bot](discord-bot.md#reactions-and-the-bot-logs-channel)); in
  Telegram it is a reply.
- An album that can't be read, or holds nothing the index takes, is
  answered with a 🚫 and the reason.
- At most 4 albums per message are read.
- In Telegram, an album sent without tags waits for them like any other
  link, one waiting item per file. Replying to the bot's "send tags"
  prompt tags the whole album.

Bunkr changes its pages every few months. When it does, the link is
answered with a 🚫 or a reply saying the page could not be read, and the
container log has a `bunkr:` line naming the step that failed.

## Filester

yt-dlp has no Filester support either, so the bots handle Filester file
links (`https://filester.gg/d/…`, or the same on `filester.me`)
themselves (`bots_common/filester.py`). The link is a page, and the file
behind it needs a download token that expires after half an hour. The
bots ask Filester's API for the file the way the page's Download button
does, with the link's own id, and the answer names the file, its
original filename and a fresh token.

As with Bunkr, the token is asked for right before every download, so a
Telegram link waiting for its tags, or a Discord retry later on, still
works. Each file counts against the direct-link limit (`*_LINK_MAX_MB`),
and every request is checked like any other download. Folder links
(`/f/…`) are not handled.

A link Filester has no file for (deleted, or a mistyped id) is refused
like any other page link, and the container log has a `filester:` line
with Filester's reason. If the file goes away while a link waits for its
tags or a retry, the 🚫 or reply gives that reason ("File not found").

## GoFile

yt-dlp dropped GoFile in its 2026.12 release, and now answers every
`gofile.io` link with "This website is no longer supported since it has
been determined to be primarily used for piracy". So the bots read GoFile
links themselves (`bots_common/gofile.py`), the way GoFile's own page
does:

1. GoFile hands the bot a guest account, which it keeps while it runs.
2. GoFile's API lists the folder behind the link
   (`https://gofile.io/d/<code>`).
3. Each file is downloaded from the GoFile server the listing names, with
   the guest account's token as a cookie.

A GoFile link is always a folder, even when it holds one video. Its
images and videos are taken like a [Bunkr album's](#albums):

- In order, by name: the folder's own files first, then its sub-folders'
  (at most 20 folders are read per link).
- At most `*_ALBUM_MAX_FILES` (20) per link. Files the index doesn't take
  are skipped, and the bot says what it left out.
- In Discord, a folder of several files gets one status message. A folder
  of one reports like a single file.
- With `*_ALBUM_MAX_FILES` set to `0`, a folder that holds one image or
  video is still taken, and one with more is refused.
- At most 10 GoFile links per message are read.

The folder is listed again right before each download (a listing is
reused for 10 minutes), so a Telegram link waiting for its tags, or a
Discord retry after a restart, still works. When a GoFile server turns
the guest account down, the bot gets a new account and tries once more.
Each file counts against the direct-link limit (`*_LINK_MAX_MB`), checked
against the size GoFile names before anything is transferred, and every
request is checked like any other download.

A folder that is gone, password-protected or private is answered with a
🚫 or a reply that says so. Password-protected folders are not handled.
When GoFile limits how often the bot can ask, the reply says to try
again in a while; if that happens during a download, the bot answers ⏳
and tries again later on its own. GoFile changes its page's script now
and then. When a change breaks the bots, the reply says the site may have
changed, and the container log has a `gofile:` line naming the step that
failed.

## MEGA

yt-dlp has no MEGA support, so the bots handle MEGA links themselves
(`bots_common/mega.py`). MEGA encrypts everything, file names included,
with the key after the `#` in the link:

| Link | What it is |
|---|---|
| `https://mega.nz/file/<id>#<key>` | one file |
| `https://mega.nz/folder/<id>#<key>` | a folder, with all its sub-folders |
| `https://mega.nz/folder/<id>#<key>/folder/<sub>` | one sub-folder of it |
| `https://mega.nz/folder/<id>#<key>/file/<file>` | one file in it |

The older `https://mega.nz/#!<id>!<key>` and `#F!<id>!<key>` forms and
`mega.co.nz` work too.

**A link without its key** can't even be named, so the bot asks for the
key. Send the key (the part after `#`) as your next message, or reply
with it to the bot's question when more than one link waits for a key.
A wrong key is said to be wrong, and the link keeps waiting. The link is
then handled as if it had been sent whole, with the tags of its own
message. The Discord bot waits 15 minutes for a key and marks the waiting
message with 🔑; the Telegram bot keeps the link like an untagged item
(`TELEGRAM_PENDING_TTL`), and `/pending` and `/cancel` include it.

**A folder** is read with one request, which lists every file in it and
in its sub-folders at any depth. The images and videos in it are taken
in order: a folder's own files first, then each sub-folder, each by name.
As with a [Bunkr album](#albums), at most `*_ALBUM_MAX_FILES` (20) are
taken per link, files the index doesn't take are skipped, the bot says
what it left out, and in Discord the folder gets one status message.
Raise `*_ALBUM_MAX_FILES` to take bigger folders whole. Each file is
downloaded on its own, so MEGA's *Download as ZIP* isn't needed.

**Downloads** go through Real-Debrid when `REAL_DEBRID_API_KEY` is set,
always over [Cloudflare WARP](#real-debrid-through-cloudflare-warp):
Real-Debrid fetches the file with its premium access and serves it
already decrypted, so MEGA's free download quota doesn't apply. When the
key isn't set, or Real-Debrid can't deliver the file, it comes straight
from MEGA instead: the bot decrypts it while it downloads and checks it
against the checksum in its key. A file that doesn't match is not kept.

- When Real-Debrid refuses the account (a wrong token, a locked account,
  no traffic left), the bots stop asking it for 15 minutes and download
  straight from MEGA meanwhile. The container log has a `real-debrid:`
  line with the reason. The Discord bot's startup line says which account
  it uses.
- Should Real-Debrid ever refuse WARP's address ("ip_not_allowed"), the
  bots ask again with the account's *remote traffic*, which works when it
  has some.
- Straight from MEGA, one address can only download a few GB in a few
  hours. Past that, MEGA refuses, and the bot answers ⏳ with "MEGA's free
  transfer quota for this server is used up for now". Both bots try it
  again later on their own.

Each file counts against the direct-link limit (`*_LINK_MAX_MB`), checked
against the size MEGA or Real-Debrid names before anything is
transferred. Every request is checked like any other download. The log
names a MEGA link by its id only, without its key. Password-protected
links (`#P!…`) are not handled.

### Real-Debrid through Cloudflare WARP

Real-Debrid refuses requests from server addresses like a VPS's
("ip_not_allowed") and accepts Cloudflare WARP's. So the bots never talk
to Real-Debrid from the server's own address: every request to it — the
API, and the download link it hands out, every redirect included — goes
through the stack's `warp` service, an HTTP proxy whose only way out is
a WARP tunnel (`REAL_DEBRID_PROXY`, `http://warp:8080`).

- **No fallback to the server's address.** Real-Debrid exists in a bot
  only with a proxy set; without one it stays off, even with a token. The
  proxy has no direct path: when the tunnel is down, a request through it
  fails. A failed request is never retried without the proxy.
- **Checked before use.** Before a bot first asks Real-Debrid, and again
  every 5 minutes, it asks Cloudflare's trace page through the proxy
  whether the request arrived through WARP (`warp=on`). When it didn't,
  or the proxy doesn't answer, Real-Debrid is left alone for 5 minutes
  and MEGA files come straight from MEGA. A download that WARP drops
  halfway is started again straight from MEGA. The log says why in a
  `real-debrid:` line.
- **The rest of the server is untouched.** `warp` runs the WireGuard
  tunnel in user space ([wireproxy](https://github.com/windtf/wireproxy)):
  no network interface, no route, no capability, no firewall rule. Only
  what is sent to its proxy goes through Cloudflare; the bots' other
  downloads and everything else on the server leave as before. Its
  network holds only it and the two bots, and its port is never
  published.
- **One WARP device.** On its first start, `warp` registers a free WARP
  device with Cloudflare ([wgcf](https://github.com/ViRb3/wgcf)) and keeps
  it in the `warp_data` volume. Delete the volume to register a new one.
- **Health.** `docker ps` shows `warp` as healthy while its tunnel
  answers pings through Cloudflare.

MEGA itself is never asked through WARP: the folder listings, and files
that come straight from MEGA, use the server's own address as before.

## Site logins

YouTube, Instagram, X, Facebook and Reddit hide much of their content
behind a login. Without one, yt-dlp gets "Sign in to confirm you're not a
bot", "login required" or HTTP 403. An admin can store a login for each of
these sites, plus one for *Other sites*, on **Admin → Site logins**; see
[Admin](admin.md#site-logins).

A login is a Netscape-format `cookies.txt` exported from a browser that is
signed in to the site. How the bots use it:

- Right before resolving a link, the bot asks the index for the login of
  that link's site (or the *Other sites* login). yt-dlp gets a private
  copy for that one download, deleted afterwards.
- After a download that used the login and worked, the bot sends back the
  cookies the site changed, so the session stays alive. The index refuses
  that update if an admin replaced or removed the login in the meantime,
  or if it would log the site out.
- If a YouTube link fails with the stored login for a login or format
  reason, it is tried once more without the login, through the PO-token
  path below.
- If the index can't be reached, the link is reported as failed and
  retried. It is never downloaded without the login instead.
- A failure caused by the login says so, and names the admin page to fix
  it.

**Exporting a login:** use a spare account, export the cookies from a
private browser window, and close that window right after. A browser that
keeps using the session changes its cookies and ends the copy you
uploaded.

A mounted `cookies.txt` (`*_YTDLP_COOKIES`) can still be used as a fallback
for sites without a stored login.

## YouTube PO tokens

YouTube asks servers to prove they aren't bots. The `bgutil` service in
the stack answers that challenge, and the bot images carry its yt-dlp
plugin. With it, most public YouTube videos download without any login.

The plugin in the bot images and the `bgutil` server must have the same
major version, or YouTube downloads silently go without PO tokens. Both
are pinned (the server by digest in the compose file, the plugin in
`bots_common/Dockerfile`); update them together. The Discord bot's
startup line says whether PO tokens are on.

`*_YTDLP_POT_PROVIDER` set to an empty value turns this off.

## Limits

| Limit | Discord | Telegram |
|---|---|---|
| Direct file links | `DISCORD_LINK_MAX_MB` (512 MB) | `TELEGRAM_LINK_MAX_MB` (512 MB) |
| Files per Bunkr album or MEGA folder | `DISCORD_ALBUM_MAX_FILES` (20) | `TELEGRAM_ALBUM_MAX_FILES` (20) |
| yt-dlp downloads | `DISCORD_YTDLP_MAX_MB` (512 MB) | `TELEGRAM_YTDLP_MAX_MB` (512 MB) |
| No progress for | `DISCORD_YTDLP_STALL_TIMEOUT` (120 s) | `TELEGRAM_YTDLP_STALL_TIMEOUT` (120 s) |
| Not downloading yet after | `DISCORD_YTDLP_MAX_DURATION` (1800 s) | `TELEGRAM_YTDLP_MAX_DURATION` (1800 s) |

A download is only stopped when it stops making progress, never for being
long, so a large file on a slow but working connection finishes. Size
limits are checked before and during the download.

## Which addresses are fetched

The bots run inside the stack's networks, so a link must not be able to
point them at the web app, the database or anything else on the server.

- Before the `HEAD` request in step 3, the generic-extractor check in step
  4, and every direct download (including the Discord bot's attachments
  and embeds), the host is looked up and refused unless all its addresses
  are public. Loopback, private ranges, link-local addresses such as
  `169.254.169.254`, and IPv6 unique-local addresses are refused.
- Redirects are followed one hop at a time, and every hop is checked again.
- Only members with the Discord ingest role, and only linked users in
  Telegram, can make a bot fetch anything at all.

See [Security](security.md#known-limitations) for what this doesn't cover.

## When yt-dlp breaks for a site

Sites change their pages, and yt-dlp's extractor for a site sometimes
stops working until yt-dlp releases a fix. `bots_common/ytdlp_fixes.py`
holds small stopgaps for such cases. A stopgap only steps in when yt-dlp's
own extractor finds no video, so it goes quiet by itself once yt-dlp is
fixed. Each time it is used it logs `ytdlp_fixes: … stepped in`; when that
line no longer appears after a yt-dlp update, the stopgap can be removed.
