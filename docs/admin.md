# Admin panel

Admins see **Admin** in the navigation bar (`/admin`). Its tabs are
**Panel**, **Integrity**, **Duplicates**, **Site logins** and **Logs**.
Admins can also edit tags on and delete anyone's media, directly in the
gallery and the feed.

**Contents**

- [Panel](#panel)
- [Tags](#tags)
- [Integrity](#integrity)
- [Duplicate finder](#duplicate-finder)
- [Site logins](#site-logins)
- [Logs](#logs)
- [Maintenance scripts](#maintenance-scripts)

## Panel

**Overview:** numbers of users, media and tags, storage used and free disk
space, and the banned and watched IP addresses.

**Users:**

- **Create** accounts. Registration is closed by default, so this is how
  people get one. MediaIndex is built for [one to five
  people](../README.md#who-its-for) who know each other. Usernames are 1
  to 32 characters: letters, digits, `_`, `.` and `-`. You choose the
  first password; the user replaces it with their own when they first log
  in, and can't use the index before that.
- **Reset a password.** This also logs the user out on every device, and
  at their next login they replace the password you set with their own.
  Resetting your own password doesn't ask you again.
- **Make or remove admins.** You can't change your own admin status, so
  there is always at least one admin.
- **Delete a user.** You choose what happens to their media: delete it, or
  give it to another user. Private files given to someone else are
  re-encrypted with the new owner's key. If some can't be, because the
  disk is full for example, the user is kept and nothing is lost: fix the
  cause and delete them again to carry on.

**IP bans:** the addresses banned automatically after 10 failed logins,
and the addresses that are close to it. You can lift a ban, or ban an
address yourself. Automatic bans expire after `BAN_DURATION_HOURS` (24);
bans you set never expire. See [Security](security.md#logins-and-bans).

## Tags

**Rename** a tag across the whole library, or **remove** it everywhere.
Both have a dry run that shows what would change before anything does.
Admins also get rename and remove buttons next to each tag on the
[Tags page](using.md#tags).

## Integrity

**Integrity** (`/admin/integrity`) compares the database with the files on
disk and lists:

- **missing files:** items whose media file is gone;
- **orphaned files:** media files no item points to;
- **orphaned thumbnails:** thumbnails no item points to;
- **placeholder thumbnails:** items still showing the placeholder, for
  example because the server restarted while their thumbnail was being
  made, or because the file can't be decoded.

Each list has a one-click fix: remove the items, delete the files, or
render the thumbnails again. Files less than an hour old are never treated
as orphans, because an upload in progress looks like one for a moment.

If more than half of all media files are missing, removing the items is
turned off: the media folder is then most likely not mounted, or only
partly restored, and the items would be fine once it is back. The same
goes for deleting orphans when more than half of all media files have no
item: the database is then most likely empty or an old backup.

## Duplicate finder

Uploads with exactly the same bytes are rejected automatically. The
duplicate finder (`/admin/duplicates`) finds the rest: the same picture
saved at another size or quality, a screenshot of a video, a re-encoded
copy from another source.

**Scanning.** Press **Scan**. A scan computes three perceptual
fingerprints (pHash, dHash and aHash) for every public item that doesn't
have one yet, so after the first scan it only takes seconds. Photos and
GIFs are read from the original file at reduced size, which takes
milliseconds. Videos are sampled at five points from the file, so a
re-encoded copy is recognised even if its first frame differs. A few items
are fingerprinted at the same time.

- Photos and GIFs go first, so most of the library can be compared within
  a minute, while the videos carry on.
- The progress panel updates every second. It shows photos and videos
  done out of those left to do, items per second, the time left, and the
  videos being worked on. When the scan ends it says what happened.
- **Stop scan** takes effect within a second or two, even in the middle of
  a video. Everything fingerprinted until then is kept, and the next scan
  picks up where this one stopped. The same applies when the server
  restarts during a scan: the page says the scan stopped responding, and
  the scan slot is freed within 90 seconds.
- **Options → Rescan everything** recomputes every fingerprint. Each item
  keeps its old fingerprint until its new one is written, so stopping a
  rescan loses nothing.
- Black or single-colour video frames, such as fades, are not
  fingerprinted, because they look alike in every clip.
- A file that can't be read, or a video that takes longer than
  `DUPE_ITEM_TIMEOUT` (180 seconds), is listed under *Could not be read*
  and skipped by later scans. **Try these again** retries them.
- **Private media is never scanned**, and private thumbnails are never
  shown.

**Matching.** Choose how alike two items must be: *Exact copies*,
*Strict*, *Balanced* or *Loose*. Groups update immediately, without
scanning again. Filter by photos, GIFs and videos, sort by similarity,
space you would free, number of copies or date, or show only groups with
more than one uploader. **Advanced** has the fingerprint to compare (pHash,
dHash, aHash, or pHash and dHash together), the exact number of bits that
may differ, and the minimum number of copies per group. A match on the
chosen fingerprint also needs a second one (dHash for pHash, pHash for the
others) within that number plus 8 bits. Real copies are close on every
fingerprint, while two unrelated pictures with a similar layout can share
a pHash by chance. Because a video is
compared frame by frame, a short clip, or a GIF, that is part of a longer
video lands in that video's group, marked *part of a longer clip*. The
longer video is always the copy kept, even when the short clip is sharper.
A photo is never grouped with a video, not even a frame grab of it: neither
can stand in for the other.

**Groups** are built around the best copy, marked ★: the most pixels,
then the largest file, then the most tags, then the oldest. Every other
copy in a group matches that copy directly, with its match shown on its
tile. When A looks like B and B looks like C but A and C don't look alike,
A and C are not put in the same group. Each tile shows resolution, file
size, uploader, date and tags. Click another picture to keep that one
instead. **Export CSV** saves every group.

**Compare**, beside a group's tiles, opens every copy of that group side
by side at full quality, with its resolution, size and match. *Full size*
draws them all at the width of the largest copy and scrolls them
together, so you see the same spot of each copy and a smaller copy shows
as softer detail. Clicking a picture does the same around the spot you
clicked. *Play all* starts the videos together, muted. Pick the copy to
keep with **Keep this**, then resolve the group or mark it *Not
duplicates* from there. Esc closes it. On a phone two copies fit side by
side; swipe for the rest.

**Resolving takes two steps, and the first can be undone.**

1. **Keep · quarantine the others** keeps the chosen copy and moves the
   others to the **quarantine**. They are tagged `dupe` and `dupe-of:<id>`,
   and their old tags are saved, so a restore puts them back exactly. You
   can copy their tags onto the copy you keep first, so no tagging work is
   lost. **Undo** on the card reverses it, including the copied tags.
   **Resolve all** does this for every group at the current settings,
   after showing how many items it will move.
2. **Delete** in the quarantine removes items for good, files and
   thumbnails included. Nothing is deleted before that. An item whose
   kept copy no longer exists is not deleted, because it is the last one;
   restore it to keep it.

**Not duplicates** hides a group for good. Hidden pairs are listed under
*Not duplicates* and can be brought back; **Undo** on the card also brings
them back.

## Site logins

**Site logins** (`/admin/site-logins`) holds the logins the bots use to
download from YouTube, Instagram, X/Twitter, Facebook and Reddit, plus an
**Other sites** login used for every other site. [Link
downloads](link-downloads.md#site-logins) explains how the bots use them.

- **Upload** a Netscape-format `cookies.txt` (at most 1 MB) for a site.
  Only the cookies of that site's own domains are kept, so an export of the
  whole browser filed under YouTube keeps YouTube's cookies and nothing
  else. *Other sites* keeps everything.
- Each site shows its status: logged in, no login cookie found, expired,
  or unreadable. It also shows who uploaded the login and when the bots
  last refreshed it.
- **Remove** deletes a login.

Logins are stored encrypted with a key derived from `SECRET_KEY`, so a
database backup holds no usable session. After `SECRET_KEY` changes, the
logins show as *unreadable* until they are uploaded again.

## Logs

**Logs** (`/admin/logs`) shows the end of the current log file, an older
one, or one day of the security log, with a filter for the number of lines
and for text. See [Operations](operations.md#logs) for what the application
log contains, and [Security log](operations.md#security-log) for how to
read the security log.

## Maintenance scripts

The scripts in [`scripts/`](../scripts/) do from the command line what the
admin panel does, plus a few repairs. The database is only reachable
inside the stack, so run them in the web container:

```bash
docker exec -it mediaindex-web python scripts/<script> <arguments>
```

| Script | What it does |
|---|---|
| `set_password.py <username>` | Sets a user's password. It asks for the password, so it never appears on the command line. Logs the user out everywhere. Unlike a reset on the admin panel, it doesn't make the user choose a new password. |
| `set_password_hash.py <username>` | Stores a ready-made Werkzeug password hash, read from standard input. |
| `tags.py rename <old> <new> [--dry-run]`<br>`tags.py remove <tag> [--dry-run]`<br>`tags.py normalize [--dry-run]` | Renames a tag everywhere, removes a tag everywhere, or rewrites the tag strings that aren't in the stored form (for example with spaces around the commas), so every tag can be found. `normalize` changes only rows that need it, and never reorders or adds a tag. |
| `regen_image_thumbs.py [--dry-run] [--all]` | Renders image thumbnails again: by default those of photos with an EXIF rotation, with `--all` every image, private ones included. Each new thumbnail gets a new file name, so browsers don't keep showing the old one. |

Run a script with `--dry-run` first where it has one.
