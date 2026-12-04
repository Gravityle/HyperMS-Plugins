"""115 wire RSA + XOR transport codec (adapted from MIT-licensed 115driver v1.2.0)."""
from __future__ import annotations

import base64
import secrets

MODULUS = int(
    '8686980c0f5a24c4b9d43020cd2c22703ff3f450756529058b1cf88f09b86021'
    '36477198a6e2683149659bd122c33592fdb5ad47944ad1ea4d36c6b172aad633'
    '8c3bb6ac6227502d010993ac967d1aef00f0c8e038de2e4d3bc2ec368af2e9f1'
    '0a6f1eda4f7262f136420c07c331b871bf139f74f3010e3c4fe57df3afb71683',
    16,
)
EXPONENT = 65537
BLOCK_BYTES = 128
MAX_PLAINTEXT_BYTES = 64 * 1024
MAX_CIPHERTEXT_BYTES = 128 * 1024
_SEED = bytes.fromhex(
    'f0e569aebfdcbf8a1a45e8be7da673b8de8fe7c445da86c49b648b146ab4f1aa'
    '3801359e26692c86006b4fa5363462a62a966818f24afdbd6b978f4d8f8913b7'
    '6c8e93ed0e0d483ed72f88d8fefe7e8650954fd1eb832634db667b9c7e9d7a81'
    '32eab633de3aa95934663baaba816048b9d5819cf86c8477ff5478265fbee81e'
    '369f34805c452c9b76d51b8fccc3b8f5'
)
_CLIENT_KEY = bytes.fromhex('7806ad4c33865d184c013f46')


def _derive(seed: bytes, size: int) -> bytes:
    return bytes(
        ((seed[i] + _SEED[size * i]) & 255) ^ _SEED[size * (size - i - 1)]
        for i in range(size)
    )


def _xor(data: bytes, key: bytes) -> bytes:
    remainder = len(data) % 4
    return bytes(
        value ^ key[(i if i < remainder else i - remainder) % len(key)]
        for i, value in enumerate(data)
    )


def encode(plaintext: bytes) -> tuple[str, bytes]:
    if type(plaintext) is not bytes or not 1 <= len(plaintext) <= MAX_PLAINTEXT_BYTES:
        raise ValueError('Invalid 115 protocol data')
    key = secrets.token_bytes(16)
    transformed = key + _xor(_xor(plaintext, _derive(key, 4))[::-1], _CLIENT_KEY)
    encrypted = bytearray()
    for start in range(0, len(transformed), BLOCK_BYTES - 11):
        chunk = transformed[start:start + BLOCK_BYTES - 11]
        padding = bytes(secrets.randbelow(255) + 1 for _ in range(BLOCK_BYTES - len(chunk) - 3))
        block = b'\x00\x02' + padding + b'\x00' + chunk
        encrypted.extend(pow(int.from_bytes(block, 'big'), EXPONENT, MODULUS).to_bytes(BLOCK_BYTES, 'big'))
    return base64.b64encode(encrypted).decode('ascii'), key


def decode(ciphertext: str, key: bytes) -> bytes:
    if (type(ciphertext) is not str or not ciphertext
            or len(ciphertext) > ((MAX_CIPHERTEXT_BYTES + 2) // 3) * 4
            or type(key) is not bytes or len(key) != 16):
        raise ValueError('Invalid 115 protocol data')
    encrypted = base64.b64decode(ciphertext, validate=True)
    if (not encrypted or len(encrypted) > MAX_CIPHERTEXT_BYTES
            or len(encrypted) % BLOCK_BYTES
            or base64.b64encode(encrypted).decode('ascii') != ciphertext):
        raise ValueError('Invalid 115 protocol data')
    recovered = bytearray()
    for start in range(0, len(encrypted), BLOCK_BYTES):
        value = int.from_bytes(encrypted[start:start + BLOCK_BYTES], 'big')
        if value >= MODULUS:
            raise ValueError('Invalid 115 protocol data')
        block = pow(value, EXPONENT, MODULUS).to_bytes(BLOCK_BYTES, 'big')
        delimiter = block.find(b'\x00', 2)
        if block[:2] != b'\x00\x01' or delimiter < 10 or block[2:delimiter] != b'\xff' * (delimiter - 2):
            raise ValueError('Invalid 115 protocol data')
        recovered.extend(block[delimiter + 1:])
        if len(recovered) > MAX_PLAINTEXT_BYTES + 16:
            raise ValueError('Invalid 115 protocol data')
    if len(recovered) <= 16:
        raise ValueError('Invalid 115 protocol data')
    server_key, payload = bytes(recovered[:16]), bytes(recovered[16:])
    return _xor(_xor(payload, _derive(server_key, 12))[::-1], _derive(key, 4))
