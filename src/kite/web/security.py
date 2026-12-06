"""Passwords (argon2), TOTP codes (RFC 6238), session tokens, and sealing small secrets at rest."""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
from pathlib import Path
import secrets as token_secrets
import struct
import time
from urllib.parse import quote

TOTP_STEP = 30
TOTP_DIGITS = 6
MIN_PASSWORD = 12


# ---------------------------------------------------------------- passwords
def _hasher():
    from argon2 import PasswordHasher

    return PasswordHasher()        # argon2id with the library's current defaults


def hash_password(password: str) -> str:
    return _hasher().hash(password)


def verify_password(hashed: str | None, password: str) -> bool:
    """Constant work whether or not the user exists (``hashed`` None compares against a dummy)."""
    from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

    try:
        return _hasher().verify(hashed or _dummy_hash(), password) and hashed is not None
    except (VerifyMismatchError, VerificationError, InvalidHashError, UnicodeError):
        # A password that is not valid UTF-8 (a lone surrogate from a JSON
        # body) can never match a stored hash — it is a wrong password,
        # counted like any other, not a codec error escaping to the caller.
        return False


_DUMMY: list[str] = []


def _dummy_hash() -> str:
    if not _DUMMY:
        _DUMMY.append(hash_password(token_secrets.token_urlsafe(16)))
    return _DUMMY[0]


def password_problem(password: str) -> str | None:
    try:
        password.encode("utf-8")
    except UnicodeEncodeError:
        return "mật khẩu phải là văn bản UTF-8 hợp lệ"
    if len(password) < MIN_PASSWORD:
        return f"mật khẩu cần ít nhất {MIN_PASSWORD} ký tự"
    if len(set(password)) < 6:
        return "mật khẩu quá đơn giản"
    return None


# ---------------------------------------------------------------- TOTP (RFC 6238, SHA-1, 30 s, 6 digits)
def new_totp_secret() -> str:
    return base64.b32encode(token_secrets.token_bytes(20)).decode("ascii").rstrip("=")


def _key(secret: str) -> bytes:
    padded = secret.upper() + "=" * (-len(secret) % 8)
    return base64.b32decode(padded)


def totp_code(secret: str, counter: int) -> str:
    digest = hmac.new(_key(secret), struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    value = struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF
    return str(value % 10 ** TOTP_DIGITS).zfill(TOTP_DIGITS)


def totp_now(secret: str, now: float | None = None) -> str:
    return totp_code(secret, int((time.time() if now is None else now) // TOTP_STEP))


def verify_totp(secret: str, code: str, *, now: float, last_counter: int = 0) -> int | None:
    """The counter the code matches (one step of clock drift either way), or None. A code at or before
    ``last_counter`` was already used: refused, so a code seen over someone's shoulder is spent."""
    # ASCII digits only: str.isdigit() also keeps fullwidth digits, and
    # hmac.compare_digest on non-ASCII str raises TypeError — a typed
    # fullwidth code must be a wrong code (401), never a 500.
    code = "".join(ch for ch in str(code) if "0" <= ch <= "9")
    if len(code) != TOTP_DIGITS:
        return None
    current = int(now // TOTP_STEP)
    for counter in (current, current - 1, current + 1):
        if counter > last_counter and hmac.compare_digest(totp_code(secret, counter), code):
            return counter
    return None


def otpauth_uri(secret: str, username: str, issuer: str = "Kite") -> str:
    return (f"otpauth://totp/{quote(issuer)}:{quote(username)}?secret={secret}&issuer={quote(issuer)}"
            f"&algorithm=SHA1&digits={TOTP_DIGITS}&period={TOTP_STEP}")


# ---------------------------------------------------------------- tokens
def new_token() -> str:
    return token_secrets.token_urlsafe(32)


def digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------- recovery codes (one-time, in place of TOTP)
RECOVERY_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"     # no 0/O/1/I/L: read aloud without confusion
RECOVERY_COUNT = 10


RECOVERY_MAX_TRIES_PER_CODE = 100   # duplicate draws tolerated per code before giving up


def new_recovery_codes(count: int = RECOVERY_COUNT) -> list[str]:
    """Fresh one-time codes, shown to the owner exactly once; only their digests are ever stored.
    Codes within a set are distinct by construction: a repeated code would store the same digest
    twice, and the second row would let that one code sign in twice — breaking the one-time
    promise the login route relies on.

    The de-duplication loop is capped: with a working random source a
    duplicate draw is vanishingly rare (31^12 codes), so
    ``RECOVERY_MAX_TRIES_PER_CODE`` repeats in a row for one slot mean the
    source is degenerate. That raises RuntimeError — fail closed with a
    clear error instead of spinning forever."""
    codes: list[str] = []
    seen: set[str] = set()
    tries = 0
    while len(codes) < count:
        raw = "".join(token_secrets.choice(RECOVERY_ALPHABET) for _ in range(12))
        code = f"{raw[:4]}-{raw[4:8]}-{raw[8:]}"
        if code in seen:
            tries += 1
            if tries >= RECOVERY_MAX_TRIES_PER_CODE:
                raise RuntimeError(
                    "cannot generate distinct recovery codes: the random source looks degenerate "
                    f"({RECOVERY_MAX_TRIES_PER_CODE} duplicate draws for one code)")
            continue
        tries = 0
        seen.add(code)
        codes.append(code)
    return codes


def recovery_digest(code: str) -> str:
    """The stored form of a recovery code: the digest of the code with dashes and case removed, so the
    owner can type it back sloppily and it still matches — and a database copy alone cannot log in."""
    return digest("".join(ch for ch in str(code).upper() if ch.isalnum()))


# ---------------------------------------------------------------- sealing under a passphrase (key backups)
def seal_with_passphrase(text: str, passphrase: str) -> str:
    """Encrypt ``text`` under a passphrase the owner types (PBKDF2-HMAC-SHA256 + AES-256-GCM), for
    backups that leave the machine — the web key export. The blob is salt|nonce|ciphertext, base64."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

    salt, nonce = token_secrets.token_bytes(16), token_secrets.token_bytes(12)
    key = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt,
                     iterations=600_000).derive(passphrase.encode("utf-8"))
    return base64.b64encode(salt + nonce + AESGCM(key).encrypt(nonce, text.encode(), b"kite-web-backup")).decode()


def unseal_with_passphrase(blob: str, passphrase: str) -> str:
    """What :func:`seal_with_passphrase` sealed; a wrong passphrase raises ValueError."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

    try:
        raw = base64.b64decode(blob)
        key = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=raw[:16],
                         iterations=600_000).derive(passphrase.encode("utf-8"))
        return AESGCM(key).decrypt(raw[16:28], raw[28:], b"kite-web-backup").decode()
    except Exception as exc:
        raise ValueError("cannot open the backup (wrong passphrase or damaged text)") from exc


# ---------------------------------------------------------------- sealing (AES-GCM, key in a 0600 file)
class Sealer:
    """Encrypts small secrets kept in the database (the TOTP secret) with a key that never leaves the
    machine: a database copy alone does not give the second factor away."""

    def __init__(self, key_file: Path) -> None:
        self.key_file = Path(key_file)

    def _read_key(self) -> bytes | None:
        """The stored key, or None when there is no usable key file yet.

        A symlinked key file is refused outright (RuntimeError): following
        it would seal every secret under a key somebody else chose, and
        tightening its mode would chmod the link's target. The read itself
        uses O_NOFOLLOW so the check cannot be raced."""
        if self.key_file.is_symlink():
            raise RuntimeError(f"{self.key_file} is a symlink; restore the real key file from a backup")
        try:
            fd = os.open(self.key_file, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        except OSError:
            return None
        try:
            with os.fdopen(fd, "r", encoding="ascii") as stream:
                key = base64.b64decode(stream.read().strip())
        except (OSError, ValueError):
            return None
        if len(key) != 32:
            return None
        if os.stat(self.key_file).st_mode & 0o077:
            os.chmod(self.key_file, 0o600)  # a loose key file (copied in by hand) is tightened on use
        return key

    def _key(self) -> bytes:
        key = self._read_key()
        if key is not None:
            return key
        if self.key_file.exists() or self.key_file.is_symlink():
            raise RuntimeError(f"{self.key_file} is damaged; restore it from a backup")
        if self.key_file.parent.is_symlink():
            raise RuntimeError(f"{self.key_file.parent} is a symlink; the secrets folder must be a real folder")
        key = token_secrets.token_bytes(32)
        self.key_file.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(self.key_file.parent, 0o700)
        try:
            fd = os.open(self.key_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            # Another process created the key first: adopt the winner's key
            # instead of crashing (or worse, sealing under a different one).
            winner = self._read_key()
            if winner is None:
                raise RuntimeError(f"{self.key_file} is damaged; restore it from a backup") from None
            return winner
        with os.fdopen(fd, "w", encoding="ascii") as stream:
            stream.write(base64.b64encode(key).decode("ascii") + "\n")
        return key

    def fingerprint(self) -> str:
        """A short identifier of the current key, safe to store next to sealed data: it names the key
        without giving it away, so a swapped or regenerated key file is detectable (see the canary
        the CLI keeps in the settings table)."""
        return hashlib.sha256(self._key()).hexdigest()[:16]

    def key_text(self) -> str:
        """The key itself, base64 — only for the owner's passphrase-encrypted backup (web admin)."""
        return base64.b64encode(self._key()).decode("ascii")

    def seal(self, text: str) -> str:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        nonce = token_secrets.token_bytes(12)
        return base64.b64encode(nonce + AESGCM(self._key()).encrypt(nonce, text.encode(), b"kite-web")).decode()

    def unseal(self, blob: str) -> str:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        raw = base64.b64decode(blob)
        return AESGCM(self._key()).decrypt(raw[:12], raw[12:], b"kite-web").decode()
