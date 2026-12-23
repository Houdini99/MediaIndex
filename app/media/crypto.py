"""AES-256-CTR encryption for private media files.

CTR mode is chosen so encrypted videos can still be streamed with HTTP
byte-range requests: each plaintext byte offset maps to a deterministic
counter block, so the server can decrypt arbitrary ranges without first
reading the whole file.

On-disk layout: `nonce(16 bytes) || ciphertext`. No auth tag — integrity
of media bytes is not the goal here (we already trust our own disk); the
goal is confidentiality of file contents at rest.
"""
import contextlib
import os
import secrets
from typing import Iterator, Optional

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from ..config import Config
from ..files import remove_if_exists

KEY_BYTES = 32          # AES-256
NONCE_BYTES = 16        # AES block size; serves as initial counter block
BLOCK_SIZE = 16
CHUNK_SIZE = 64 * 1024  # streaming chunk for encrypt/decrypt I/O

#: Suffix marking a stored file as encrypted. A private upload is stored as
#: `<sha256>.<ext>.enc` (and its thumbnail as `<sha256>.png.enc`), so the
#: suffix is the on-disk tell for "this needs a key". It lives here because
#: it is part of the encryption contract, not a naming convention the rest
#: of the app is free to reinterpret: the constant and the two helpers below
#: had four definitions and five hand-rolled slicing copies between them.
ENC_SUFFIX = '.enc'


def new_key() -> bytes:
    return os.urandom(KEY_BYTES)


def strip_enc(name: str) -> str:
    """Original filename for a possibly '.enc'-suffixed stored name."""
    return name[:-len(ENC_SUFFIX)] if name.endswith(ENC_SUFFIX) else name


def enc_name(name: str) -> str:
    """'.enc'-suffixed form of a stored name. Idempotent, so a name that is
    already suffixed is returned unchanged rather than doubled."""
    return name if name.endswith(ENC_SUFFIX) else name + ENC_SUFFIX


def _counter_at(nonce: bytes, byte_offset: int) -> bytes:
    """Counter block for the CTR position covering `byte_offset` (rounded
    down to a 16-byte boundary)."""
    n = int.from_bytes(nonce, 'big')
    advance = byte_offset // BLOCK_SIZE
    return ((n + advance) % (1 << 128)).to_bytes(NONCE_BYTES, 'big')


@contextlib.contextmanager
def _whole_file(dst_path: str):
    """Open a scratch file beside `dst_path` for writing and rename it over
    `dst_path` when the block succeeds; on an error, remove it.

    So `dst_path` only ever holds a complete file. Two writers of one path
    each finish their own copy instead of mixing their bytes in one, which
    in CTR mode, with no auth tag, is silent and permanent corruption.
    """
    tmp = f"{dst_path}.{secrets.token_hex(4)}.part"
    try:
        with open(tmp, 'wb') as fh:
            yield fh
        os.replace(tmp, dst_path)
    except BaseException:
        remove_if_exists(tmp)
        raise


def encrypt_file(src_path: str, dst_path: str, key: bytes) -> None:
    """Encrypt `src_path` to `dst_path`, which appears complete or not at
    all (see _whole_file)."""
    nonce = os.urandom(NONCE_BYTES)
    cipher = Cipher(algorithms.AES(key), modes.CTR(nonce)).encryptor()
    with open(src_path, 'rb') as src, _whole_file(dst_path) as dst:
        dst.write(nonce)
        while True:
            chunk = src.read(CHUNK_SIZE)
            if not chunk:
                break
            dst.write(cipher.update(chunk))
        dst.write(cipher.finalize())


def plaintext_size(enc_path: str) -> int:
    """Plaintext size = file size minus the 16-byte nonce prefix."""
    return max(0, os.path.getsize(enc_path) - NONCE_BYTES)


def iter_decrypted(
    enc_path: str,
    key: bytes,
    start: int = 0,
    end: Optional[int] = None,
) -> Iterator[bytes]:
    """Yield decrypted bytes for the half-open plaintext range [start, end)."""
    psize = plaintext_size(enc_path)
    if end is None or end > psize:
        end = psize
    if start < 0 or start >= end:
        return

    block_start = (start // BLOCK_SIZE) * BLOCK_SIZE
    skip = start - block_start
    to_read = end - block_start

    with open(enc_path, 'rb') as f:
        nonce = f.read(NONCE_BYTES)
        if len(nonce) != NONCE_BYTES:
            return
        f.seek(NONCE_BYTES + block_start)
        cipher = Cipher(algorithms.AES(key), modes.CTR(_counter_at(nonce, block_start))).decryptor()

        first = True
        while to_read > 0:
            chunk = f.read(min(CHUNK_SIZE, to_read))
            if not chunk:
                break
            to_read -= len(chunk)
            plain = cipher.update(chunk)
            if first:
                plain = plain[skip:]
                first = False
            if plain:
                yield plain
        tail = cipher.finalize()
        if tail:
            yield tail


def decrypt_file(src_path: str, dst_path: str, key: bytes) -> None:
    """Write the whole plaintext of `src_path` to `dst_path`, streamed in
    chunks — the inverse of encrypt_file, and like it all or nothing."""
    with _whole_file(dst_path) as out:
        for chunk in iter_decrypted(src_path, key):
            out.write(chunk)


@contextlib.contextmanager
def plaintext_copy(src_path: str, key: bytes, name: str) -> Iterator[str]:
    """Decrypt `src_path` to `name` in the non-served scratch dir
    (Config.tmp_dir()), yield that path, and delete it afterwards, also
    when the block raises.

    Code that needs a whole private file in plaintext (to render a
    thumbnail, to re-encrypt it under another key) goes through here, so
    the plaintext never lands in UPLOAD_FOLDER or THUMB_FOLDER, where a
    request could reach it before it is cleaned up.
    """
    tmp = os.path.join(Config.tmp_dir(), name)
    try:
        decrypt_file(src_path, tmp, key)
        yield tmp
    finally:
        remove_if_exists(tmp)
