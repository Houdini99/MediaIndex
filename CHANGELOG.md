# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project
uses [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [1.6.2] — 2026-12-23

Fixes several ways files could be lost: overlapping privacy changes,
handing a deleted user's media to someone else, a failed save from the
WebDAV queue, and three cleanups that could delete too much. Updating is
recommended for everyone. The bots download GoFile links again, private
videos no longer slip into Discord announcements, scrolling the gallery
skips nothing, and pages load faster.

### Upgrading from 1.6.1

- Rebuild every image with `./build.sh --pull --no-cache`, so the security
  updates below are included. Nothing changes in the database or the
  settings.
- The compose file now limits each container's memory (`mem_limit`) and
  log size. Copy both into your own compose file, and lower the limits on
  a small server.

### Changed

- CSS and JavaScript are cached by the browser and sent compressed.
  Until now every page downloaded all of it again. Their URLs change with
  their content, so an update still shows at once.
- The compose file gives every container a memory limit, so one runaway
  job can't take the whole server's memory, and keeps at most 30 MB of
  logs per container.

### Security

- The WARP proxy image builds its two tools with fixed versions of
  `golang.org/x/net` and `klauspost/compress`, whose pinned versions had
  known vulnerabilities, and takes Alpine's latest security fixes.

### Fixed

- Both bots download GoFile links (`gofile.io/d/…`) again. yt-dlp 2026.12
  dropped GoFile and answers every GoFile link with "This website is no
  longer supported since it has been determined to be primarily used for
  piracy", so the bots now read GoFile folders themselves, through
  GoFile's own API with a guest account. A folder becomes one download
  per image or video, sub-folders included, like a MEGA folder, and a
  folder pasted again downloads only its new files. A folder of one video
  still works with albums turned off (`*_ALBUM_MAX_FILES=0`). See
  [Link downloads](docs/link-downloads.md#gofile).
- Making the same item private or public twice at once, with a second
  click or a retry of a slow bulk change, could garble its file for good
  without any error. Changes to one item now wait for each other, and an
  encrypted or decrypted file is only put in place once it is complete.
- Deleting a user and giving their media to someone else could make their
  private files unreadable when it was interrupted, by a full disk or a
  restart, and trying again made that permanent. Each item now changes
  hands in one step, once its new files are complete. If some can't be
  handed over, the user is kept and you can try again.
- Saving a file from the **Untagged** queue no longer loses it from the
  queue when saving fails. The WebDAV copy is deleted only after the item
  is in the index.
- Duplicate finder: deleting from the quarantine no longer deletes the
  last copy of an item. It is skipped when the copy kept instead is gone,
  and a copy that is itself in the quarantine can't be chosen as the one
  to keep.
- **Integrity** refuses to remove items with missing files when more than
  half of all files are missing, which means the media folder isn't
  mounted rather than that the files are gone.
- Two first private uploads of an account without an encryption key could
  each get their own key, leaving one file unreadable. Accounts created
  on the admin panel always had a key and were not affected.
- **Integrity** also refuses to delete orphaned files when more than half
  of all media files have no item, which means the database is empty or
  outdated.
- A video that was made private or deleted while its thumbnail was still
  being made was announced on Discord anyway, with its name, tags and
  uploader. The bot also skips an announcement whose item was hidden or
  deleted while the bot was offline.
- The gallery skipped items when you deleted some while scrolling, and
  repeated some after an upload. A page that failed to load was skipped
  for good; it now offers **Try again**.
- Bulk actions on more than 500 items silently left out the rest. They
  now run in parts until everything is done, and show how far they are.
  The server refuses a longer list instead of cutting it.
- Private videos: a request for the last bytes of a file returned the
  first ones, and one that ran past the end was refused.
- The bots try an upload again when the index answers "too many requests",
  which a big album can cause, instead of giving that file up.
- A search or a form with a NUL character caused a server error.
- The time a failed login took told whether the user name exists.
- One file with an unusable name in a WebDAV folder stopped the scan of
  everyone's folders.
- One test wrote small images into the real `media_files` and
  `thumbnails` folders when the suite ran on the server. No test can
  reach those folders any more. Leftovers are called `keep.png`,
  `keep (2).png` and so on; **Integrity** lists them as orphaned files.

## [1.6.1] — 2026-12-15

Uploaded files keep their original name instead of a hash, from every
way in, and weird names are made safe without breaking links. The
duplicate finder gets a **Compare** view, and it no longer offers a video
for the quarantine because of a frame grab or a short clip of it.

### Upgrading from 1.6.0

- Rebuild the web image and both bot images with `./build.sh web discord
  telegram`, and deploy the web app before the bots. A bot from 1.6.0
  still works with the new web app, except that the Telegram bot's reply
  links to a file name that no longer exists.
- Nothing changes in the database or the settings, and no rescan is
  needed. Files indexed before keep their hash names.

### Added

- Duplicate finder: a **Compare** button beside each group's tiles opens
  every copy of the group side by side at full quality, so you no longer
  open them one by one in new tabs. *Full size* shows them all at the
  largest copy's width and scrolls them together, to compare detail on
  the same spot; *Play all* starts the videos together. You can pick the
  copy to keep and resolve or dismiss the group from there. See
  [Duplicate finder](docs/admin.md#duplicate-finder).

### Changed

- Uploaded files keep their original name instead of being renamed to
  their hash. This works the same for the upload page, WebDAV and both
  bots, and the name is also what a download is saved as. A name that's
  already taken gets a number, like `IMG_0001 (2).jpg`. Characters
  Windows doesn't allow become `_`, control and text-direction characters
  are removed, folder parts are dropped, and very long names are
  shortened. Two uploads with the same name at the same moment never
  overwrite each other. Files that are already indexed keep their hash
  names. See [Upload](docs/using.md#upload).
- The bots send the file name as its own form field, because their HTTP
  library percent-encodes the multipart filename (`My clip.mp4` arrived
  as `My%20clip.mp4`). `/api/upload` accepts `filename` / `filename_<i>`
  and reports the stored name as `filepath`. The Telegram bot's reply
  links that name, and the bots' links are now URL-encoded. See
  [Upload API](docs/api.md#upload-api).
- Media links in the app now carry `?v=<hash prefix>`. A name can be
  reused after its item is deleted, so only such a link is cached by the
  browser for a year. Other `/media/` links are checked with the server
  each time. Thumbnails are still cached for a year.

### Fixed

- Duplicate finder: a photo taken from a video, such as a frame grab, was
  grouped with the video as a duplicate. The photo usually has more
  pixels, so it was the copy to keep, and resolving the group, or
  **Resolve all**, moved the video to the quarantine. Photos are no longer
  grouped with videos.
- Duplicate finder: two pictures that look nothing alike could be offered
  as an 81% match on *Loose*. Pictures with a similar layout can share a
  pHash by chance, even though the other fingerprints see nothing alike. A
  match now also needs a second fingerprint (dHash for pHash, pHash for
  the others) within the setting plus 8 bits. On a library of 3,000 photos
  this removed 25 of 534 *Loose* matches and 7 of 306 *Balanced* ones,
  and no video match.
- Duplicate finder: when a short clip or a GIF matched part of a longer
  video, the sharper short clip could be the copy to keep, so resolving
  moved the full video to the quarantine. The longer video is now always
  kept. *Part of a longer clip* is now shown on the short clip, not on
  whichever copy wasn't kept.

## [1.6.0] — 2026-12-09

The bots download MEGA files and folders, through Real-Debrid when you
have an account (always over Cloudflare WARP), and Filester files. A link
sent again downloads only what is new, a Discord retry only what failed,
and both bots can be told to stop. The Telegram bot retries failed items
and no longer makes everyone wait for one user's download. The duplicate
finder is reworked: about three times faster, with live progress, groups
that only hold real copies of the kept item, and resolving in place with
Undo.

### Upgrading from 1.5.0

- Back up the database. On startup the web app adds the
  `media.media_source` table and a `detail` column to `media.dupe_job`.
  Nothing existing changes.
- Rebuild every image with `./build.sh --pull --no-cache`, so the
  security updates below are included. This now also builds the new WARP
  proxy image, `index-warp`. The bots now install `cryptography` to
  decrypt MEGA files.
- Add the `warp` service, the `warp` network and the `warp_data` volume
  from `docker-compose.yml.example`. Also add the `warp` network,
  `depends_on: warp` and `REAL_DEBRID_PROXY` to both bots.
- To use Real-Debrid, set `REAL_DEBRID_API_KEY` in the stack environment
  and in both bot services.
- Optional: the `TELEGRAM_INGEST_RETRY*` lines for the Telegram bot from
  `docker-compose.yml.example`. Without them the defaults apply (retries
  on).
- Optional: `TELEGRAM_YTDLP_MAX_PROBES` and `TELEGRAM_YTDLP_PROBE_TIMEOUT`
  for the Telegram bot from `docker-compose.yml.example`. Without them the
  defaults apply (4 pages per message, 45 seconds each).
- Deploy the web app before the bots, or the bots skip nothing until it
  is updated.
- Run **Scan** once on Admin → Duplicates. Fingerprints are computed
  differently now, so the existing index no longer counts. A library of
  4,000 items takes about 5 minutes.

### Added

- Both bots download Filester files (`filester.gg/d/…` and
  `filester.me/d/…`). yt-dlp has no Filester support, so the Discord bot
  answered these links with "Unsupported URL". The bots now ask
  Filester's API for the file the way its Download button does, with a
  fresh download token right before each download. See
  [Link downloads](docs/link-downloads.md#filester).
- Both bots download MEGA links: single files, and whole folders
  including their sub-folders (`mega.nz/file/…`, `mega.nz/folder/…`,
  and the older `#!` and `#F!` forms). A folder counts against
  `*_ALBUM_MAX_FILES` the same way a Bunkr album does: on Discord it gets
  one status message, and its files are taken folder by folder, each
  folder's own files first. MEGA encrypts names and files with the key
  after the `#`. When a link comes without its key, the bot asks for it
  (Discord reacts 🔑 and waits 15 minutes for the key as your next
  message or as a reply; Telegram keeps the link like an untagged item,
  for `TELEGRAM_PENDING_TTL`, and lists it in `/pending`),
  checks the key against MEGA, and then downloads. A wrong key gets
  "That key doesn't open …" and the bot keeps waiting. Each file's
  checksum is verified after the download. See
  [Link downloads](docs/link-downloads.md#mega).
- New optional `REAL_DEBRID_API_KEY` for both bots. With it, MEGA
  downloads go through Real-Debrid first, so MEGA's transfer quota for
  free users doesn't apply. Real-Debrid refuses server addresses, so the
  bots only ever reach it through Cloudflare WARP: the API and every
  download link, with no fallback to the server's own address. When
  Real-Debrid can't help, the bot logs why, leaves it alone for a while,
  and downloads straight from MEGA. That covers a refused account, a WARP
  proxy that isn't connected, and a tunnel that is down. The startup line
  says which mode is active. A file that MEGA's quota stops is answered
  with ⏳ and a hint to try again later, and Discord retries it on its
  own. See [Link downloads](docs/link-downloads.md#real-debrid-through-cloudflare-warp).
- New `warp` service (`index-warp`, built from `warp/Dockerfile`): an
  HTTP proxy for the bots' Real-Debrid traffic whose only way out is a
  Cloudflare WARP tunnel. The tunnel runs in user space (wgcf and
  wireproxy), with no network interface, route, capability or firewall
  rule, so the rest of the server's traffic is untouched. It sits on its
  own network with the two bots and publishes no port. Before using
  Real-Debrid, a bot asks Cloudflare through the proxy whether the
  request arrived through WARP, and every 5 minutes after that. The new
  `REAL_DEBRID_PROXY` (`http://warp:8080` in the compose file) points the
  bots at it. Without it, Real-Debrid stays off.
- Discord bot: react 🛑 to your message, or delete it, to stop what the
  bot is doing for it. That stops the downloads still running (a MEGA
  folder or Bunkr album stops at the file it is on, a video download
  within a few seconds), its queued retry, a forward waiting for its
  tags, and MEGA links waiting for their key. Files already in the index
  stay. In the ingest channel, the sender or someone allowed to delete
  messages may stop it. Before, the only way to stop a 500-file MEGA
  folder was to stop the bot. See
  [Stopping an ingest](docs/discord-bot.md#stopping-an-ingest).
- Telegram bot: items that fail for a reason that may pass are tried
  again later, the way Discord does it: a network error, a server error
  from the site, MEGA's transfer quota, Telegram not handing over the
  file, or the index restarting. Only the failed items are retried, up to
  5 times with growing waits, and the queue survives a restart. Before,
  the bot said "send it again later" and dropped the item. New
  `TELEGRAM_INGEST_RETRY*` variables. See
  [Retries and /stop](docs/telegram-bot.md#retries-and-stop).
- Telegram bot: `/stop` stops the running download, the messages waiting
  their turn, an album still arriving, and your queued retries. Files
  already in the index stay.
- The index remembers which link each file came from, so a MEGA folder,
  Bunkr album or file link sent again downloads only what is new. Before,
  both bots downloaded every file again, and the index discarded each one
  as a duplicate. The skipped files are counted in Discord's status
  message, or named in one Telegram reply, without downloading anything.
  The index stores a hash of the link's id (never the link or its MEGA
  key) in the new `media.media_source` table. Files indexed earlier pick
  up their link the next time they are sent. New `source` upload field
  and `POST /api/sources/known` bot endpoint. See
  [Links sent again](docs/link-downloads.md#links-sent-again).

### Changed

- Telegram bot: messages are handled as they arrive instead of strictly
  one at a time for everybody. Each sender's messages still go in order,
  but another user's 500-file folder no longer holds you up, and commands
  such as `/pending` and `/stop` answer in the middle of a long download.
  Before, the bot read nothing else, from anyone, until the download
  finished.
- The duplicate finder (Admin → Duplicates) is reworked to be faster and
  simpler. See [Duplicate finder](docs/admin.md#duplicate-finder).
  - Scans run about three times faster. A few items are fingerprinted at
    the same time, photos are read at reduced size, and video frames are
    shrunk by the decoder. A full scan of 4,000 items takes about 5
    minutes instead of 16. Photos and GIFs go first, so most of the
    library can be compared within the first minute.
  - One **Scan** button scans only what isn't fingerprinted yet, so later
    scans take seconds. The *hash source*, *frames per video* and *media
    types* scan settings are gone. Photos are always read from the
    original file. Every scan covers all types, and *Show* filters the
    results.
  - The progress panel updates every second. It shows photos and videos
    done out of those left to do, items per second, the time left, and
    the videos being worked on. When the scan ends it says how it ended.
    Starting and stopping a scan no longer reloads the page.
  - Choose how alike copies must be with *Exact copies*, *Strict*,
    *Balanced* or *Loose*. The fingerprint, the exact bit distance and
    the minimum group size are under **Advanced**.
  - Resolving a group or marking it *Not duplicates* happens in place,
    with an **Undo** that also takes back the tags copied to the kept
    copy. The counters, the quarantine and the other lists update without
    a reload. **Resolve all** no longer reloads the page either.
  - Each copy shows how closely it matches the best copy, and the best
    resolution and file size in a group are highlighted.
  - Items that could not be read can be tried again with **Try these
    again**.

### Fixed

- Both bots download the video from a page with its own video player
  (an HTML5 `<video>` tag) that no yt-dlp site extractor knows, such as
  a WordPress video post. The Discord bot answered "no video behind that
  link": yt-dlp's generic extractor found the video, but reports no
  codec or resolution for it, and the bot only counted a video that had
  both. The Telegram bot didn't check such pages at all and answered
  "I can't download anything from that". It now checks them the way the
  Discord bot does, when the link arrives, at most
  `TELEGRAM_YTDLP_MAX_PROBES` per message. A video from such a page is
  tagged with the site's address (`example.com`) instead of
  `html5mediaembed` or `generic`. See
  [Link downloads](docs/link-downloads.md#how-a-link-is-handled).
- Discord bot: a retry downloads only what failed. It used to handle the
  whole message again, so one network error near the end of a 500-file
  MEGA folder sent all 500 files through the download again, only for the
  index to answer "already indexed" for each. The retry now remembers
  which files already settled, as short hashes rather than the links, and
  skips them. The folder's status message says how many it skipped and
  counts on from there. A network error now also says whether the
  download or the upload to the index failed, and the log has the error's
  text. See [Retries](docs/discord-bot.md#retries).
- Duplicate finder: **Rehash everything** emptied the fingerprint index
  before it started. Stopping it, or starting it while another scan was
  running, left most of the library unfingerprinted. Now each item keeps
  its fingerprint until its new one is written.
- Duplicate finder: the progress bar counted items that were already
  fingerprinted. It jumped to 90% at once, then crawled, with a wrong time
  left. When the scan finished or was stopped, the bar disappeared
  without a word. It now counts only the items still to do and reports
  how each scan ended.
- Duplicate finder: a group could hold copies that don't look like the
  copy being kept. When A looked like B and B like C, all three were
  grouped even if A and C looked nothing alike, and **Resolve all** moved C
  to the quarantine as a duplicate of A. Every copy in a group now
  matches the kept copy directly.
- Duplicate finder: black or single-colour video frames, such as fades,
  matched every other clip with one. They could join unrelated videos and
  fill the comparison limit, which left the results incomplete. Such
  frames are no longer fingerprinted. Placeholder thumbnails no longer
  match each other either, because photos are fingerprinted from the
  original file.
- Duplicate finder: after a server restart during a scan, the page showed
  a frozen progress bar and refused new scans for 5 minutes. It now says
  the scan stopped responding, and the slot is freed within 90 seconds.
  A video stuck past its deadline no longer holds up the rest of the
  scan.

### Security

- Dependencies with known vulnerabilities are updated in the web app and
  bot images: Pillow 11.3.0 → 13.0.0 (one of them critical), cryptography
  49.0.0 → 50.0.0, and aiohttp 3.11.11 → 3.14.4 in the Telegram bot. Both
  Dockerfiles now also install Debian's security updates on top of the
  Python base image (ffmpeg, OpenSSL, zstd), and a current setuptools in
  place of the base image's outdated one.

## [1.5.0] — 2026-11-29

The feed loads ahead and recovers by itself: the next page arrives while
three slides are still left, the next video buffers in advance, a
loading file shows its thumbnail instead of black, and a failed page is
tried again on its own. Turning fullscreen on or off on a phone keeps
you on the same slide. The Discord bot waits for a link's preview
instead of giving up on image-host pages.

### Upgrading from 1.4.0

- Rebuild the web app and Discord bot images with
  `./build.sh web discord`. The Telegram bot and the database are
  untouched.

### Changed

- The feed fetches the next page while three slides are still left to
  watch, instead of on the last one, so a quick swipe no longer lands on
  "Loading more…".
- The next video in the feed starts buffering while the current slide is
  on screen, so it is ready to play when you swipe to it.
- While a photo or video in the feed is still loading, its thumbnail is
  shown, blurred, in its place instead of a black screen.
- The video progress bar in the feed moves smoothly instead of in
  quarter-second steps.

### Fixed

- Changing the feed's filters while a page was still loading no longer
  mixes the old filters' slides into the new feed or leaves "Loading
  feed…" stuck above the first slide.
- A feed page that never answers (a phone changing networks) now gives up
  after 20 seconds. A failed page is tried again by itself, waiting a
  little longer each time, and at once when the connection comes back, so
  a running slideshow no longer stops at the first network blip.
- Swiping quickly past a video with sound on no longer mutes the feed.
- The feed no longer requests pages in an endless loop when everything
  matching its filters has been deleted in the meantime; it shows the
  empty message instead.
- The feed no longer shows the same file twice in one pass when the
  library changes while you scroll. The server keeps a feed's shuffled
  order for as long as it is being read, instead of rebuilding it every
  5 minutes.
- Pressing ↓ or ↑ several times quickly in the feed moves that many
  slides; presses made while the previous scroll was still moving were
  lost.
- Turning feed fullscreen on or off on a phone no longer scrolls the feed
  to another photo or video. The browser's own fullscreen changes the
  screen size a moment after the button, which changed every slide's
  height; the feed now holds the slide you are on through that, through
  turning the phone, and through resizing the window on a computer, where
  the fullscreen toggle also no longer animates its way back to the slide.
- A file that fails to load in the feed shows "Could not load this file"
  instead of a broken-image icon.
- The Discord bot no longer gives up on an image-host page link (such as
  ImagePond) before Discord has shown its preview, the case where posting
  the same link a second time worked. It used to look at the message once
  more after 3 seconds, and only when nothing else in it was ingestible;
  it now waits up to 10 seconds until every page link has its preview,
  goes on as soon as they do, and waits also when the message carries
  other media. Links yt-dlp handles itself, such as YouTube, no longer
  wait for a preview at all.

## [1.4.0] — 2026-11-23

The gallery's toolbar stays at the bottom of the screen, so search,
filters and Select are in reach however far you scroll. Videos in the
gallery's full-size view play on a loop. `.m4v` videos are accepted
everywhere and play like MP4.

### Upgrading from 1.3.0

- Rebuild the web app and both bot images with `./build.sh`. The database
  is untouched.

### Added

- `.m4v` videos. Uploads, the WebDAV inbox and both bots accept them, and
  they play inline like MP4. The web app serves them as `video/mp4`: its
  image has no system MIME table, and Python's own has no `.m4v`, so
  they would otherwise go out as `application/octet-stream`. A link that
  names no file and answers `video/x-m4v` is ingested as `.m4v`.

### Changed

- The gallery's toolbar (search, filters, Select) is docked to the bottom
  of the screen instead of scrolling away with the top of the page. In
  select mode the selection bar sits on top of it. On a phone it sits
  above the tab bar, the folded filters open upward, and a tap outside
  folds them again.
- Videos in the gallery's full-size view play on a loop, as they already
  did in the feed. A slideshow still plays each video once before it moves
  on, and stopping the slideshow turns the loop back on.

## [1.3.0] — 2026-11-21

The web app works properly on a phone now. Page links sit in a tab bar
at the bottom of the screen instead of a top bar that hid most of them.
The gallery's filters fold away, and the lightbox fills the screen and
responds to swipes and the Back gesture. The feed runs from the top of
the screen down to the tab bar. Uploads show their progress, and the admin
tables turn into cards you can read without scrolling sideways. Desktop
layouts are unchanged apart from the fixes below.

### Upgrading from 1.2.0

- Rebuild the web app image with `./build.sh`. The bots and the database
  are untouched.

### Added

- Phone layout (screens up to 760px wide). A slim top bar with the
  account button, and Gallery, Feed, Upload, Untagged and Tags as a tab
  bar along the bottom edge. Between 761px and
  1023px, Settings, Admin Panel and Sign Out move into a menu behind the
  user chip, so the top bar no longer runs off the screen.
- "Add to Home Screen" opens MediaIndex full screen like an installed
  app, with its own icon (a web app manifest and touch icons).
- Gallery on a phone: the search box, Filters and Select share one row,
  and the other filters open under Filters, which shows how many are
  set. Cards are two to a row with their tags kept to two lines.
- Lightbox: on a phone it fills the screen with icon buttons. Swipe
  sideways for the next or previous file and swipe down to close. The
  Back button or gesture closes it at any width, instead of leaving the
  gallery and every page infinite scroll had loaded.
- Lightbox: "Edit tags" edits the open file's tags in place. Edit and
  Delete only show on files you own (or as an admin).
- Upload: a progress bar with bytes sent, then "Processing…" while the
  server works. The results show on the same page. On a phone the drop
  zone says "tap to pick" rather than "drag", previews stay compact rows,
  and the upload button stays in reach above the tab bar.
- Feed on a phone: slides run from the top edge to the tab bar, and the
  settings open as a sheet from the bottom. Fullscreen also hides the
  browser's bars where the browser allows it, and its button stays on
  screen as the way out, since a phone has no Escape key. The video
  scrubber is easier to grab with a finger.
- Admin pages on a phone: every table row becomes a card with labelled
  values and full-width actions, the tabs scroll sideways in one row,
  and the forms use the full width.

### Changed

- Deleting a file or saving its tags in the gallery updates the page in
  place instead of reloading it, so you keep your place.
- Every form field is 16px on a phone, so iOS no longer zooms the page
  in when you tap into one.
- Hover effects (cards lifting, buttons growing) only happen with a
  mouse. On a touch screen they used to stick to whatever was tapped
  last.
- `POST /upload` and `POST /edit/<id>` answer scripted callers
  (`X-Requested-With: XMLHttpRequest`) with JSON. Upload returns the
  result messages and per-status counts, edit returns the stored tags.
  `/mediadata/<id>` gains `can_edit`. Plain form posts behave as before.

### Fixed

- Buttons with the `hidden` attribute still showed, for example "Cancel
  scan" and the groups pager on Near Duplicates, or Revoke with no
  WebDAV password set.
- The feed's slideshow and fullscreen buttons drew both of their icons on
  top of each other.
- In the feed, a private file's badge sat under the toolbar, and the
  "Scroll" hint covered the tags.
- The gallery toolbar's type and sort menus took a full row each.
- The admin Users table ran wider than the screen at tablet widths.

## [1.2.0] — 2026-11-20

Both bots can now download from Bunkr, single files and whole albums.
Before, a Bunkr link was indexed as a broken video: the bots saved the
site's web page under the video's name. A link that answers with a web
page instead of a file is now refused on every site. In Discord, an
album reports into one status message instead of a line per file, and in
Telegram, a reply to the tag prompt tags everything the prompt asked
about.

### Upgrading from 1.1.0

- Rebuild the bot images with `./build.sh`. Only the bots changed: the
  web app image and the database are untouched.
- Optional: add `DISCORD_ALBUM_MAX_FILES` and `TELEGRAM_ALBUM_MAX_FILES`
  to your compose file (both default to 20).

### Added

- Both bots download Bunkr files. A Bunkr link is a page, even when it
  ends in `.mp4`, so the bots used to index that page as a broken video.
  They now ask Bunkr for the file the way its Download button does, with a
  fresh download token right before each download. File pages (`/f/…`,
  `/v/…`, `/i/…`) and Download links (`dl.bunkr…/file/<id>`) work on any
  Bunkr domain. See [Link downloads](docs/link-downloads.md#bunkr).
- Bunkr albums: an album link (`/a/…`) downloads the album's images and
  videos, each as its own item, under the message's tags. New settings
  `DISCORD_ALBUM_MAX_FILES` and `TELEGRAM_ALBUM_MAX_FILES` (default 20)
  cap the files taken from one album; `0` turns albums off. When files are
  left out, the bot says how many. See
  [Link downloads](docs/link-downloads.md#albums).
- Discord: an album's files report into one status message, edited as
  each file is done, instead of posting a line per file. Who the files
  were indexed for and their tags are said once at the top. A new message
  starts only when the list would pass Discord's 2000-character limit.

### Fixed

- A direct file link that answers with a web page instead of the file is
  refused with a 🚫 or a reply, instead of being indexed as a broken file.
- Telegram: replying to the bot's "send tags" prompt now tags everything
  that prompt asked about (a photo album, several links in one message).
  It used to tag only one of them and leave the rest waiting.

## [1.1.0] — 2026-10-22

A maintenance release from a full code audit. The Discord bot now checks
every link it downloads, both bots behave and word their messages the
same way, and a number of small bugs are fixed. Most of the work is
behind the scenes: the two bots share one download path, settings reader,
index client and yt-dlp wrapper, and the app lost its duplicated helpers,
stylesheets and dead code. The test suite grew from 954 to 1120 tests
along the way.

### Upgrading from 1.0.0

- Rebuild all three images with `./build.sh`. The bots now build from one
  Dockerfile, `bots_common/Dockerfile`; a stack that builds the bot images
  itself instead needs the change described under *Changed*.
- No database migration is needed. A database from before 1.0.0 has to
  run 1.0.0 once first (see *Removed*).
- Optional: drop `FLASK_APP` from your compose file, and set
  `DISCORD_LINK_MAX_MB` if 512 MB is not the limit you want.
- `DISCORD_LOG_CHANNEL_ID`, when set, has to be a number now.
- The tag scripts are now `scripts/tags.py rename|remove|normalize`.

### Added

- `DISCORD_LINK_MAX_MB` (default 512): the size limit for a file the
  Discord bot downloads from a link or an embed, like the Telegram bot's
  `TELEGRAM_LINK_MAX_MB`. Attachments stay limited by Discord's own upload
  limit.

### Changed

- The three tag scripts are one, `scripts/tags.py`, with the subcommands
  `rename <old> <new>`, `remove <tag>` and `normalize`, each with
  `--dry-run`. `rename_tag.py`, `remove_tag.py` and `normalize_tags.py`
  are gone. Every script that uses the database now stops with the
  `docker exec` command to run it in the web container when
  `DATABASE_URL` is not set, as the password scripts already did.
- A privacy flag now reads `yes` and any capitalisation (`TRUE`, `On`)
  as on, like the duplicate finder's switches already did: the upload
  form's checkboxes, the upload API's `private` and `private_<n>` fields
  and the queue's promote form. Before, only `1`, `on` and `true` counted.
- Both bot images build from one Dockerfile, `bots_common/Dockerfile`,
  with a `BOT` build argument (`discord` or `telegram`); `./build.sh`
  passes it. A stack that builds the bot images itself needs
  `dockerfile: bots_common/Dockerfile` and `args: {BOT: …}` instead of the
  per-bot Dockerfiles, which are gone. The Discord bot now keeps yt-dlp's
  and deno's caches under `/tmp/.cache`, like the Telegram bot.
- Messages on the sign-in pages (a wrong password, "please log in", the
  welcome on the choose-a-password page) look like the rest of the app's,
  with an icon.
- The first page of the gallery badges each item with its stored type,
  like the cards that load while scrolling. An old item whose type is
  unknown is now badged *unknown* instead of *image*.
- `/delete-bulk`, `/privacy-bulk` and `/edit-bulk` answer a body without a
  usable `ids` list with one message, "ids must be a non-empty list of
  integers", instead of two.
- The gallery, feed and lightbox APIs read each item's stored type instead
  of working it out from the file name for every row, and the duplicate
  finder counts items per type in one query.
- After the index rejects a bot's app password, the bot pauses for
  `AUTH_RETRY_SECONDS` counted from that rejection, and its "backing off"
  lines name the seconds actually left. Before, the bots kept a second
  clock that each message arriving during the pause could start over
  (a DM, or a Telegram sender whose account link was not cached), so a
  busy bot stayed paused for longer.
- The bots word a failed link download the same way. A link that hangs
  before downloading reads "it hung for 1800s without downloading
  anything" on Discord too, and an unexpected failure reads "unexpected
  error: … (see container log)" on Telegram too.
- When the index answers an upload with 404 (in practice a wrong
  `INDEX_INTERNAL_URL`), the Discord bot fails that file with "the index
  returned HTTP 404", like the Telegram bot and any other refused upload.
  Before, it stopped calling the index for `AUTH_RETRY_SECONDS`, as if its
  app password had been rejected, and asked for an index upgrade.
- A `DISCORD_LOG_CHANNEL_ID` that is not a number now stops the Discord
  bot at startup with a message naming the variable, like the bots' other
  number settings. Before, it turned the log channel off without a word.
- Code clean-up from the audit, with no change in behaviour:
  - Bots: one download path (one downloader class, and one redirect
    walker that checks every hop), one module that reads their settings
    (`bots_common/env.py`), one client for the index's API with the
    account-link cache (`bots_common/index_client.py`), one wrapper
    around the yt-dlp download (`resolver.resolve_async()`), whose
    download step runs its first try and its impersonated retry in one
    loop, and shared tag and file-extension helpers. The upload event
    carries the item's stored type, which the Discord announcement reads
    instead of guessing it from the file name.
  - App: one helper each for decrypting a private file, parsing id
    lists, checking the bots' API accounts, checking an app password
    (WebDAV and the upload API) and deleting files (`app/files.py`); one
    place for the minimum password length (the forms, their inputs and
    `set_password.py`); one reader for the gallery's filters, shared by
    the page and its API, and one for the duplicate finder's settings;
    one deadline for the two video decodes (`ffmpeg.Deadline`) and one
    `user:<name>` helper for the stored item and its announcement.
    Logging takes its folder from `LOG_FOLDER`, and logging out leaves
    deleting the session cookie to Flask.
  - Database: the modules lost their wrapper and set-up functions and
    their hand-made cursors and commits; a private file is served after
    one lookup instead of two, and the admin's user actions look each
    account up once.
  - Front end: the pages share one header, one set of card and button
    styles, and the sign-in pages one layout; the gallery lightbox and
    the feed share one click-to-zoom (`MI.zoom` in `common.js`); the
    lightbox deletes through the card's delete and uses the media URL
    the server sends; the gallery's two card builders (the first page's
    template and the cards loaded while scrolling) match again, down to
    "No tags" and "Edit tags".
  - Dead code removed.

### Removed

- The startup code that upgraded databases created before 1.0.0 (added
  columns, rewritten foreign keys, a fill-in of each item's stored type).
  A database that has run 1.0.0 already has all of it; a fresh database
  gets the same schema as before. To upgrade from an earlier version, run
  1.0.0 once first.
- `/api/feed` no longer reads the old single `type` parameter, only
  `types` (the feed page and `docs/api.md` already used only `types`).
- `FLASK_APP` is no longer set in the image or the example compose;
  nothing used it. A stack that copied it can drop the line. For the
  Flask command line, use `flask --app run:app`.

### Fixed

- A file that disappeared between the app's check and its delete (for
  example a queued file deleted over WebDAV while it was being rejected
  in the queue) made the request fail with a server error. Deleting
  something that is already gone is no longer an error.
- The Telegram bot gave no answer at all when the index's reply to its
  account lookup was unreadable; it logged an unhandled error. It now
  tells the sender it can't reach the index right now, as for any other
  outage.
- `scripts/set_password_hash.py` accepted `plain` hashes, which the
  pinned Werkzeug can no longer check: every login of that user then
  failed with a server error. It accepts only `scrypt` and `pbkdf2` now.
- Tag suggestions on the Untagged page stopped after the first comma. The
  page now uses the same tag autocomplete as every other page.
- The tag count on the Tags page read "12 von 40 Tags" while filtering;
  it reads "12 of 40 Tags".
- On phones, the Tags and Upload pages padded the top bar differently from
  every other page.

### Security

- The Discord bot now checks every link it downloads, attachments and
  embeds included, against the same public-address rule as the bots'
  other link paths, one redirect hop at a time. Before, a link ending in a
  media extension was fetched without it, so a member with the ingest
  role could make the bot fetch a service inside the stack.

## [1.0.0] — 2026-10-21

### Initial Stable Release Summary

MediaIndex is a self-hosted, login-only gallery for images, GIFs and
videos, made for private use by one to five people who want their media
tagged, searchable and under their own control. It runs as a Docker
Compose stack behind a reverse proxy, and takes media in from the browser,
a network folder, Discord and Telegram.

#### Core capabilities

- [Gallery](docs/using.md#gallery) with infinite scrolling, tag search,
  tag exclusion, type filters, newest, oldest and random order, a *Hide AI*
  filter, and bulk delete, tagging and privacy changes.
- [Vertical feed](docs/using.md#feed) with autoplay, a custom video player,
  include and exclude filters, slideshow, fullscreen and keyboard
  shortcuts.
- [Tag list](docs/using.md#tags) with usage counts.
- [Upload page](docs/using.md#upload) for many files at once, with tags and
  a private option per file; duplicates are recognised by content hash.
- [Private media](docs/using.md#private-media), encrypted on disk with a
  key per user (AES-256-CTR), streamed and seekable without a decrypted
  copy, and reversible after upload.
- [WebDAV inbox](docs/webdav.md): a personal network folder per user, with
  an *Untagged* queue to tag files before they are indexed.
- [Duplicate finder](docs/admin.md#duplicate-finder) using perceptual
  hashes, which recognises re-encoded videos and frames taken from them,
  with a quarantine that can be undone.

#### Supported integrations

- [Discord bot](docs/discord-bot.md): announcements of new public media,
  ingest from a channel for members with a chosen role, private ingest by
  direct message, verified account linking, tags from message text, and
  retries for temporary failures.
- [Telegram bot](docs/telegram-bot.md): ingest by private chat for linked
  users, tags from captions, albums, and files up to 2000 MB through a
  local Bot API server.
- [Link downloads](docs/link-downloads.md) in both bots: direct file links,
  video sites through yt-dlp, links that serve a file without naming one,
  stored site logins, YouTube PO tokens, and a resolution cap that prefers
  H.264.
- [Upload API](docs/api.md#upload-api) for scripts, authenticated with an
  app password.

#### Administration

- [Admin panel](docs/admin.md): users and admins, password resets, user
  deletion with a choice to keep their media, IP bans, tag rename and
  removal, an integrity check with one-click fixes, site logins, and a log
  viewer.
- [Maintenance scripts](docs/admin.md#maintenance-scripts) for passwords,
  tags and thumbnails.

#### Security

- [Sessions and logins](docs/security.md#accounts-and-sessions): closed
  registration, a new password chosen at the next login after an admin
  creates an account or resets its password, a password change on
  Settings, rolling sessions that a password change ends everywhere, and
  separate app passwords for programs.
- [Rate limits and IP bans](docs/security.md#logins-and-bans) on logins,
  WebDAV and the API.
- [Security log](docs/operations.md#security-log): every failed and
  successful sign-in with the username and address, bans and account
  changes, one file per day that is never deleted.
- [Trusted-proxy handling](docs/security.md#reverse-proxy-and-client-addresses),
  so clients can't choose the address that bans and limits apply to.
- [Web protections](docs/security.md#web-protections): CSRF tokens, a
  Content Security Policy without inline scripts, and strict security
  headers.
- [Site logins](docs/security.md#site-logins) encrypted with AES-GCM under
  a key derived from `SECRET_KEY`.
- [Hardened containers](docs/security.md#containers) with dropped
  capabilities and `no-new-privileges`, and Redis protected by a password
  on an internal network.

#### Deployment

- [Docker Compose and Portainer](docs/installation.md) stack: the web app,
  PostgreSQL 17, Redis, daily `pg_dump` backups, and the optional bots,
  Telegram Bot API server and PO-token service.
- [Configuration](docs/configuration.md) through environment variables,
  and [operations](docs/operations.md) guidance for backups, restores,
  PostgreSQL upgrades and logs.

#### Known limitations

- Built for private use by one to five people who trust its admin: there
  are no storage quotas and no email.
- Private media is encrypted but not authenticated, and the keys are
  stored in the same database as the media records.
- The web app runs as root inside its container, with one capability.
- The bots' address checks don't stop DNS rebinding, and the Discord bot
  doesn't apply them to links that end in a media file extension.
- Tags are stored as one text field per item, which suits a personal
  library rather than hundreds of thousands of items.

See [Security model](docs/security.md#known-limitations) for details.

[Unreleased]: https://github.com/Houdini99/MediaIndex/compare/v1.6.2...HEAD
[1.6.2]: https://github.com/Houdini99/MediaIndex/compare/v1.6.1...v1.6.2
[1.6.1]: https://github.com/Houdini99/MediaIndex/compare/v1.6.0...v1.6.1
[1.6.0]: https://github.com/Houdini99/MediaIndex/compare/v1.5.0...v1.6.0
[1.5.0]: https://github.com/Houdini99/MediaIndex/compare/v1.4.0...v1.5.0
[1.4.0]: https://github.com/Houdini99/MediaIndex/compare/v1.3.0...v1.4.0
[1.3.0]: https://github.com/Houdini99/MediaIndex/compare/v1.2.0...v1.3.0
[1.2.0]: https://github.com/Houdini99/MediaIndex/compare/v1.1.0...v1.2.0
[1.1.0]: https://github.com/Houdini99/MediaIndex/compare/v1.0.0...v1.1.0
[1.0.0]: https://github.com/Houdini99/MediaIndex/releases/tag/v1.0.0
