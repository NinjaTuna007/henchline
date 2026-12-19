"""The seal a phone puts a one-time password in, and this computer's X25519 key that opens it.

    sealed = eph_pub(32) || nonce(12) || AES-256-GCM ciphertext and its 16-byte tag

Its key is HKDF-SHA256 over the X25519 shared secret of an ephemeral key and host.x25519, salt eph_pub || host_pub,
info SEAL_INFO. Its associated data (`aad_of`) is the request id and the SHA-256 of the canonical JSON of the
commands, folder, mode and prompt, so a seal opens only for the request and exactly what its card showed. The
phone's PasswordSeal makes the same bytes (tests/fixtures/password-seal.json); `seal` here is for tests and that
vector. Only `handsfree password`, which waits for the answer, opens a seal: the call server only stores it.
"""

from __future__ import annotations

import hashlib
import os
import secrets
from pathlib import Path

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from call.canonical import canonical_json
from call.password_requests import Mode

HOST_KEY_NAME = "host.x25519"  # beside host.json's key_file (host.ed25519)
SEAL_INFO = b"henchline password v1"
EPHEMERAL_BYTES, NONCE_BYTES, TAG_BYTES = 32, 12, 16
MAX_PASSWORD_BYTES = 1024
MIN_SEALED_BYTES = EPHEMERAL_BYTES + NONCE_BYTES + 1 + TAG_BYTES  # a password of one byte: an empty one is refused
MAX_SEALED_BYTES = EPHEMERAL_BYTES + NONCE_BYTES + MAX_PASSWORD_BYTES + TAG_BYTES


# ---- this computer's X25519 key ----------------------------------------------------------------------------------

def host_key_path(key_file: Path) -> Path:
    """host.x25519, beside host.json's key_file."""
    return key_file.with_name(HOST_KEY_NAME)


def load_host_key(path: Path) -> X25519PrivateKey:
    """The raw 32-byte private key at path, which must be readable by this user only. FileNotFoundError when it
    isn't there; ValueError when it is open to others or isn't a key."""
    if path.stat().st_mode & 0o077:
        raise ValueError(f"{path} must be mode 0600")
    raw = path.read_bytes()
    if len(raw) != 32:
        raise ValueError(f"{path} is not a raw X25519 private key")
    return X25519PrivateKey.from_private_bytes(raw)


def load_or_create_host_key(path: Path) -> X25519PrivateKey:
    """load_host_key, made (0600) the first time: the call server does this as it starts, so the key is in its
    signed descriptor (password_key) before any request needs it."""
    try:
        return load_host_key(path)
    except FileNotFoundError:
        pass
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    key = X25519PrivateKey.generate()
    raw = key.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw,
                            serialization.NoEncryption())
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as output:
        output.write(raw)
    return key


def public_bytes(key: X25519PrivateKey) -> bytes:
    return key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)


# ---- the seal ----------------------------------------------------------------------------------------------------

def aad_of(request_id: str, commands: list[list[str]], folder: str, mode: Mode, prompt: str) -> bytes:
    """The seal's associated data: the request id's ASCII, then the raw SHA-256 of the RFC 8785 JSON of
    {"commands", "folder", "mode", "prompt"}, as the card showed them."""
    shown = {"commands": commands, "folder": folder, "mode": mode.value, "prompt": prompt}
    return request_id.encode("ascii") + hashlib.sha256(canonical_json(shown)).digest()


def _seal_key(shared: bytes, ephemeral_public: bytes, host_public: bytes) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=ephemeral_public + host_public,
                info=SEAL_INFO).derive(shared)


def seal(host_public: bytes, password: bytes, aad: bytes, ephemeral: X25519PrivateKey | None = None,
         nonce: bytes | None = None) -> bytes:
    """The phone's side (PasswordSeal), for tests and the shared vectors: password sealed to host_public.
    ephemeral and nonce are fresh unless given (only a fixed vector gives them)."""
    ephemeral = ephemeral or X25519PrivateKey.generate()
    nonce = nonce or secrets.token_bytes(NONCE_BYTES)
    ephemeral_public = public_bytes(ephemeral)
    key = _seal_key(ephemeral.exchange(X25519PublicKey.from_public_bytes(host_public)), ephemeral_public,
                    host_public)
    encryptor = Cipher(algorithms.AES(key), modes.GCM(nonce)).encryptor()
    encryptor.authenticate_additional_data(aad)
    body = encryptor.update(password) + encryptor.finalize()
    return ephemeral_public + nonce + body + encryptor.tag


def check_sealed_length(sealed: bytes) -> None:
    """ValueError when sealed can't hold a password: shorter than one byte's seal (an empty password), or longer
    than MAX_PASSWORD_BYTES' one."""
    if not MIN_SEALED_BYTES <= len(sealed) <= MAX_SEALED_BYTES:
        raise ValueError(f"a sealed password is {MIN_SEALED_BYTES}..{MAX_SEALED_BYTES} bytes")


def open_sealed(host_key: X25519PrivateKey, sealed: bytes, aad: bytes) -> bytearray:
    """The password in a seal made for host_key and aad, in a bytearray the caller overwrites once it is used.
    ValueError when the seal is malformed, for another key, or for other associated data."""
    check_sealed_length(sealed)
    ephemeral_public = sealed[:EPHEMERAL_BYTES]
    nonce = sealed[EPHEMERAL_BYTES:EPHEMERAL_BYTES + NONCE_BYTES]
    body, tag = sealed[EPHEMERAL_BYTES + NONCE_BYTES:-TAG_BYTES], sealed[-TAG_BYTES:]
    key = _seal_key(host_key.exchange(X25519PublicKey.from_public_bytes(ephemeral_public)), ephemeral_public,
                    public_bytes(host_key))
    decryptor = Cipher(algorithms.AES(key), modes.GCM(nonce, tag)).decryptor()
    decryptor.authenticate_additional_data(aad)
    # Decrypted into a buffer this code owns, so it can be overwritten; AESGCM.decrypt would return immutable bytes
    password = bytearray(len(body) + 15)  # update_into wants room for a block more than it writes
    try:
        written = decryptor.update_into(body, password)
        decryptor.finalize()
    except Exception:
        wipe(password)
        raise ValueError("the sealed password doesn't open with this computer's key for this request") from None
    password[written:] = b""
    return password


def wipe(buffer: bytearray) -> None:
    buffer[:] = bytes(len(buffer))
