"""dhe1.py -- the DHE1 end-to-end envelope used on the remote link.

    "DHE1" | nonce (12 random bytes) | AES-256-GCM ciphertext | tag (16)

AAD = the full MQTT topic string (UTF-8), e.g. "displayhub/Mabel-a1b2c3/msg".
Plaintext is the v1 payload unchanged (JSON for msg/mode/status, the DHG1
blob for gif). Needs the `cryptography` package.

StreamDecryptor mirrors, line for line, the chunking/hold-back logic of
GcmStream in src/main.cpp (section 10b) so tests can drive it with every
possible fragmentation of a message.
"""
from __future__ import annotations

import os

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

MAGIC = b"DHE1"
NONCE_LEN = 12
TAG_LEN = 16
OVERHEAD = len(MAGIC) + NONCE_LEN + TAG_LEN   # 32


class AuthError(ValueError):
    pass


def parse_key(hex_key: str) -> bytes:
    if len(hex_key) != 64:
        raise ValueError("key must be 64 hex chars")
    return bytes.fromhex(hex_key)


def seal(key: bytes, topic: str, plaintext: bytes, nonce: bytes | None = None) -> bytes:
    nonce = os.urandom(NONCE_LEN) if nonce is None else nonce
    return MAGIC + nonce + AESGCM(key).encrypt(nonce, plaintext, topic.encode())


def is_envelope(data: bytes) -> bool:
    return data[:4] == MAGIC


def open_(key: bytes, topic: str, data: bytes) -> bytes:
    if len(data) < OVERHEAD or data[:4] != MAGIC:
        raise AuthError("not a DHE1 envelope")
    try:
        return AESGCM(key).decrypt(data[4:16], data[16:], topic.encode())
    except Exception as e:   # cryptography.exceptions.InvalidTag
        raise AuthError("authentication failed") from e


class StreamDecryptor:
    """Python twin of struct GcmStream (src/main.cpp).

    Input is staged; after each append everything except the trailing 16..31
    bytes is decrypted in whole 16-byte blocks. finish() decrypts the 0..15
    byte partial block and compares the 16-byte tag in constant time.
    """
    STAGE = 528

    def __init__(self, key: bytes, nonce: bytes, aad: bytes):
        # `cryptography` compares the tag itself in finalize_with_tag(); the
        # staging / hold-back logic below is what mirrors the firmware.
        self._ctx = Cipher(algorithms.AES(key), modes.GCM(nonce)).decryptor()
        self._ctx.authenticate_additional_data(aad)
        self.stage = bytearray()
        self.updates = []        # sizes passed to update(), for assertions

    def feed(self, data: bytes) -> bytes:
        out = bytearray()
        data = memoryview(data)
        while len(data):
            take = min(len(data), self.STAGE - len(self.stage))
            self.stage += data[:take]
            data = data[take:]
            if len(self.stage) > 16:
                nb = (len(self.stage) - 16) & ~15
                if nb:
                    self.updates.append(nb)
                    out += self._ctx.update(bytes(self.stage[:nb]))
                    del self.stage[:nb]
        return bytes(out)

    def finish(self) -> bytes:
        if len(self.stage) < 16:
            raise AuthError("short message")
        r = len(self.stage) - 16
        tail = bytes(self.stage[:r])
        tag = bytes(self.stage[r:])
        out = b""
        if r:
            self.updates.append(r)
            out = self._ctx.update(tail)
        try:
            self._ctx.finalize_with_tag(tag)
        except Exception as e:
            raise AuthError("authentication failed") from e
        return out
