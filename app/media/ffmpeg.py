"""ffprobe / ffmpeg as bounded, killable subprocesses.

Every video this app decodes arrived from outside, and ffmpeg is not
trustworthy on media it did not produce: a malformed file can make it block
forever. All three callers run that decode on a thread other work depends
on — the upload thumbnail worker and the WebDAV staging scanner are single
shared threads, and the near-duplicate scan must stay cancellable — so every
call here has a hard deadline and dies with its process when it passes.

Calling ffmpeg directly is what makes that containment cheap: the decoder
is its own process, holding no app state, and a SIGKILL ends it. A Python
wrapper that hides ffmpeg behind a blocking read with no timeout would
leave nothing to kill short of forking the whole multi-threaded gunicorn
worker, database pool, logging locks and all.
"""
import io
import json
import subprocess
import time

from PIL import Image

#: Executables, overridable (tests point them at stand-ins).
FFMPEG = 'ffmpeg'
FFPROBE = 'ffprobe'

#: How often a waiting call wakes to check its deadline and `keepalive`.
_POLL = 0.5


class Cancelled(Exception):
    """Raised when `keepalive` asked the call to stop."""


class Deadline:
    """One time budget shared by several calls on the same file. `left()`
    returns the seconds remaining, to pass as the next call's timeout, and
    raises TimeoutError(message) once the budget is spent."""

    def __init__(self, timeout, message):
        self._end = time.monotonic() + timeout
        self._message = message

    def left(self):
        remaining = self._end - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(self._message)
        return remaining


def run(args, timeout, keepalive=None, what='ffmpeg'):
    """Run `args`, returning its stdout; kill it past `timeout` seconds.

    `keepalive`, when given, is called about twice a second while waiting;
    returning False kills the process and raises `Cancelled`.

    Raises `TimeoutError` past the deadline, `Cancelled` on cancel, and
    `RuntimeError` (carrying the tail of stderr) on a non-zero exit.
    """
    proc = subprocess.Popen(
        args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, start_new_session=True)
    deadline = time.monotonic() + max(0.0, timeout)
    try:
        while True:
            try:
                out, err = proc.communicate(
                    timeout=min(_POLL, max(0.01, deadline - time.monotonic())))
                break
            except subprocess.TimeoutExpired:
                if time.monotonic() >= deadline:
                    raise TimeoutError(
                        f'gave up after {timeout:.0f}s — the {what} stopped '
                        'responding') from None
                if keepalive is not None and not keepalive():
                    raise Cancelled() from None
    except BaseException:
        proc.kill()
        proc.communicate()              # reap it; never leave a zombie
        raise
    if proc.returncode != 0:
        tail = err.decode('utf-8', 'replace').strip()[-300:]
        raise RuntimeError(f'{what} failed (exit {proc.returncode}): {tail}')
    return out


def duration(path, timeout, keepalive=None):
    """Container duration in seconds, or None when the file does not say."""
    out = run([FFPROBE, '-v', 'error', '-show_entries', 'format=duration',
               '-of', 'default=noprint_wrappers=1:nokey=1', path],
              timeout, keepalive, what='video prober')
    try:
        value = float(out.decode().strip())
    except ValueError:                  # "N/A" on broken metadata
        return None
    return value if value > 0 else None


def probe(path, timeout, keepalive=None):
    """Duration and upright frame size of a video in one ffprobe call.

    Returns {'duration': float|None, 'width': int|None, 'height': int|None}.
    The size is the displayed one: a phone clip stored landscape with a
    90° rotation flag reports portrait dimensions, as its frames decode.
    """
    out = run([FFPROBE, '-v', 'error', '-select_streams', 'v:0',
               '-show_entries',
               'format=duration:stream=width,height'
               ':stream_tags=rotate:stream_side_data=rotation',
               '-of', 'json', path],
              timeout, keepalive, what='video prober')
    try:
        info = json.loads(out.decode('utf-8', 'replace') or '{}')
    except ValueError:
        info = {}
    stream = (info.get('streams') or [{}])[0]
    width, height = stream.get('width'), stream.get('height')
    rotation = (stream.get('tags') or {}).get('rotate')
    for side in stream.get('side_data_list') or ():
        rotation = side.get('rotation', rotation)
    try:
        if width and height and abs(int(float(rotation or 0))) % 180 == 90:
            width, height = height, width
    except ValueError:
        pass
    try:
        dur = float((info.get('format') or {}).get('duration'))
    except (TypeError, ValueError):     # "N/A" on broken metadata
        dur = None
    return {'duration': dur if dur and dur > 0 else None,
            'width': width or None, 'height': height or None}


def frame_at(path, seconds, timeout, keepalive=None, max_side=None):
    """The frame at `seconds` into the video, as an RGB PIL image.

    ffmpeg applies the stream's rotation metadata itself, so the frame is
    upright. With `max_side`, ffmpeg also shrinks the frame to fit that box
    (never enlarging it), so a 4K frame is not piped across as a 24 MB
    bitmap only to be thrown away by a caller that needs a small image.
    Raises ValueError when no frame exists there (past the end, or an
    undecodable stream).
    """
    scale = []
    if max_side:
        side = int(max_side)
        scale = ['-vf', f"scale='min({side},iw)':'min({side},ih)'"
                        ':force_original_aspect_ratio=decrease:flags=area']
    out = run([FFMPEG, '-v', 'error', '-nostdin',
               '-ss', f'{max(0.0, seconds):.3f}', '-i', path,
               '-an', '-sn', '-frames:v', '1', *scale,
               '-f', 'image2pipe', '-c:v', 'bmp', '-'],
              timeout, keepalive, what='video decoder')
    if not out:
        raise ValueError(f'no frame at {seconds:.1f}s')
    img = Image.open(io.BytesIO(out))
    img.load()
    return img.convert('RGB')
