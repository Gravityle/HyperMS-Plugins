"""Self-contained Guangya drive plugin package."""
from __future__ import annotations

import asyncio
import base64
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
import io
import json
import re
import time
from typing import Any, Callable
import unicodedata
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit
import uuid

import httpx
from PIL import Image

from hms.sdk.v1.drives import (
    BIGINT_MAX,
    CONFLICT,
    INVALID,
    MAX_TIMESTAMP,
    DriveNode,
    FileResource,
    IndexDrive,
    LinkRecognitionError,
    NumericIdMapper,
    ReadBudget,
    ReadDrive,
    ReadFileResource,
    ReadShare,
    RecognitionMatch,
    RegisteredSharePlaybackContext,
    RegisteredShareResolution,
    ShareInfo,
    ShareNode,
    SharePlaybackResolution,
    TransferAlreadyReceived,
    TransferInputError,
    TransferRejected,
    TransferUncertain,
    global_numeric_mapper,
    playback_user_agent,
    rebuild_context as _rebuild,
    rebuild_share_playback_context,
)
from hms.sdk.v1.errors import AppError

GUANGYA_LOGIN_APPS = frozenset({'web', 'android', 'ios'})
REQUEST_TIMEOUT_SECONDS = 30.0
GUANGYA_MAX_PAGES = 200
GUANGYA_CACHE_MAX_SIZE = 10000
DEFAULT_USER_AGENT = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"
_VIDEO_SUFFIXES = frozenset({
    "mp4", "mkv", "avi", "mov", "wmv", "flv", "m4v", "ts", "m2ts",
    "webm", "mpg", "mpeg", "rmvb", "iso",
})
CLIENT_ID = "aMe-8VSlkrbQXpUR"
SHARE_PLAYBACK_CACHE_DIR_NAME = "HMS播放缓存"
_SHARE_STAGED_FID_CACHE: dict[tuple[str, str, str], str] = {}
_SHARE_CACHE_DIR_BY_TOKEN: dict[str, str] = {}

# ---------------------------------------------------------------------------
# Share link recognition
# ---------------------------------------------------------------------------

_LINK_CREDENTIAL_KEYS = frozenset({
    'pwd', 'password', 'passcode', 'receive_code', 'code',
    '提取码', '访问码', '密码',
})


def _link_unsafe(value: str, *, prose: bool = False, spaces: bool = False) -> bool:
    return '\\' in value or any(
        (unicodedata.category(c) in {'Cc', 'Cf', 'Cs'} and not (prose and c in '\n\r\t'))
        or (not prose and not spaces and c.isspace())
        for c in value
    )


def _link_access_code(pattern: str, values) -> str:
    values = tuple(values)
    if not values:
        return ''
    if any(not isinstance(value, str) or not re.fullmatch(pattern, value) for value in values):
        raise LinkRecognitionError(INVALID)
    if len(set(values)) != 1:
        raise LinkRecognitionError(CONFLICT)
    return values[0]


def _link_query_pairs(parsed):
    if re.search(r'%(?![A-Fa-f0-9]{2})', parsed.query):
        raise LinkRecognitionError(INVALID)
    return parse_qsl(parsed.query, keep_blank_values=True, errors='strict', max_num_fields=64)


def _link_share_authority(value, hosts):
    parsed = urlsplit(value)
    host = parsed.hostname or ''
    if (
        parsed.scheme.lower() not in {'http', 'https'}
        or parsed.netloc.lower() != host.lower()
        or host.lower() not in hosts
        or _link_unsafe(unquote(parsed.path, errors='strict'))
    ):
        return None
    if _link_unsafe(value) or _link_unsafe(unquote(value, errors='strict'), spaces=True):
        return None
    return parsed


@dataclass(frozen=True)
class ShareRules:
    content_platform: str
    hosts: frozenset[str]
    path_pattern: str
    code_pattern: str
    code_key: str = ''
    allowed_query: frozenset[str] | None = frozenset()
    canonical_scheme: str | None = None
    canonical_host: str | None = None
    canonical_path: str | None = None
    fragment_code: bool = False
    allow_fragment: bool = False
    query_parser: Callable = _link_query_pairs
    query_value_patterns: tuple[tuple[str, str], ...] = ()


def _recognize_share(value: str, codes: tuple[str, ...], rules: ShareRules):
    parsed = _link_share_authority(value, rules.hosts)
    if parsed is None:
        return None
    match = re.fullmatch(rules.path_pattern, parsed.path)
    if not match:
        return None
    pairs = rules.query_parser(parsed)
    collected = list(codes)
    for key, item in pairs:
        lowered = key.casefold()
        if lowered in _LINK_CREDENTIAL_KEYS:
            if rules.allowed_query is not None and lowered not in rules.allowed_query:
                raise LinkRecognitionError(INVALID)
            collected.append(item)
        if rules.allowed_query is not None and lowered not in rules.allowed_query:
            return None
        for query_key, pattern in rules.query_value_patterns:
            if lowered == query_key and not re.fullmatch(pattern, item):
                return None
        if any(marker in key + item for marker in ('://', 'magnet:', 'ed2k:')):
            return None
    fragment = parsed.fragment
    if fragment and rules.fragment_code:
        collected.append(fragment)
        fragment = ''
    elif fragment and not rules.allow_fragment:
        return None
    code = _link_access_code(rules.code_pattern, collected)
    canonical_pairs = [(key, item) for key, item in pairs if key.casefold() not in _LINK_CREDENTIAL_KEYS]
    if code and rules.code_key:
        canonical_pairs.append((rules.code_key, code))
    share_id = match.group(1)
    path = rules.canonical_path.format(share_id=share_id) if rules.canonical_path else parsed.path
    return RecognitionMatch(
        normalized_url=urlunsplit((
            rules.canonical_scheme or parsed.scheme.lower(),
            rules.canonical_host or parsed.hostname.lower(),
            path,
            urlencode(canonical_pairs),
            fragment,
        )),
        content_key=rules.content_platform + ':' + share_id,
        share_code=share_id,
        receive_code=code,
    )


class GuangyaRecognitionProvider:
    RULES = ShareRules(
        content_platform='guangya',
        hosts=frozenset({'guangyapan.com', 'www.guangyapan.com'}),
        path_pattern=r'/s/([A-Za-z0-9_-]+)/?',
        code_pattern=r'[A-Za-z0-9]{1,64}',
        code_key='code',
        allowed_query=frozenset({'code', 'pwd', 'password'}),
    )

    @staticmethod
    def recognize_share_link(url: str, access_codes: tuple[str, ...] = ()) -> RecognitionMatch | None:
        return _recognize_share(url, access_codes, GuangyaRecognitionProvider.RULES)


# ---------------------------------------------------------------------------
# Pure QR code encoder
# ---------------------------------------------------------------------------

def _build_qr_gf_tables() -> tuple[list[int], list[int]]:
    exp = [0] * 512
    log = [0] * 256
    x = 1
    for i in range(255):
        exp[i] = x
        exp[i + 255] = x
        log[x] = i
        x <<= 1
        if x & 256:
            x ^= 0x11D
    return exp, log


_QR_EXP, _QR_LOG = _build_qr_gf_tables()


def _qr_gf_mul(x: int, y: int) -> int:
    return _QR_EXP[_QR_LOG[x] + _QR_LOG[y]] if x and y else 0


def _qr_rs_poly(ec_count: int) -> list[int]:
    g = [1]
    for i in range(ec_count):
        g_next = [0] * (len(g) + 1)
        factor = _QR_EXP[i]
        for j in range(len(g)):
            g_next[j] ^= g[j]
            g_next[j + 1] ^= _qr_gf_mul(g[j], factor)
        g = g_next
    return g


def _qr_rs_encode(data: list[int], ec_count: int) -> list[int]:
    g = _qr_rs_poly(ec_count)
    buf = list(data) + [0] * ec_count
    for i in range(len(data)):
        lead = buf[i]
        if lead != 0:
            for j in range(len(g)):
                buf[i + j] ^= _qr_gf_mul(g[j], lead)
    return buf[len(data):]


_QR_RS_TABLE: dict[tuple[int, str], tuple[int, int, list[tuple[int, int]]]] = {
    (1, 'L'): (19, 7, [(1, 19)]),
    (2, 'L'): (34, 10, [(1, 34)]),
    (3, 'L'): (55, 15, [(1, 55)]),
    (4, 'L'): (80, 20, [(1, 80)]),
    (5, 'L'): (108, 26, [(1, 108)]),
    (6, 'L'): (136, 18, [(2, 68)]),
    (7, 'L'): (156, 20, [(2, 78)]),
    (8, 'L'): (194, 24, [(2, 97)]),
    (9, 'L'): (232, 30, [(2, 116)]),
    (10, 'L'): (274, 18, [(2, 68), (2, 69)]),
    (1, 'M'): (16, 10, [(1, 16)]),
    (2, 'M'): (28, 16, [(1, 28)]),
    (3, 'M'): (44, 26, [(1, 44)]),
    (4, 'M'): (64, 18, [(2, 32)]),
    (5, 'M'): (86, 24, [(2, 43)]),
    (6, 'M'): (108, 16, [(4, 27)]),
    (7, 'M'): (124, 18, [(4, 31)]),
    (8, 'M'): (154, 22, [(2, 38), (2, 39)]),
    (9, 'M'): (182, 22, [(3, 36), (2, 37)]),
    (10, 'M'): (216, 26, [(4, 43), (1, 44)]),
}

_QR_ALIGNMENT_COORDS: dict[int, list[int]] = {
    1: [],
    2: [6, 18],
    3: [6, 22],
    4: [6, 26],
    5: [6, 30],
    6: [6, 34],
    7: [6, 22, 38],
    8: [6, 24, 42],
    9: [6, 26, 46],
    10: [6, 28, 50],
}

_QR_REMAINDER_BITS: dict[int, int] = {
    1: 0, 2: 7, 3: 7, 4: 7, 5: 7, 6: 7, 7: 0, 8: 0, 9: 0, 10: 0,
}


def _qr_get_format_info(ec_level_bits: int, mask_pattern: int) -> int:
    data = (ec_level_bits << 3) | mask_pattern
    d = data << 10
    g = 0x537
    for i in range(4, -1, -1):
        if (d >> (i + 10)) & 1:
            d ^= g << i
    return ((data << 10) | d) ^ 0x5412


def _qr_get_version_info(version: int) -> int:
    d = version << 12
    g = 0x1F25
    for i in range(5, -1, -1):
        if (d >> (i + 12)) & 1:
            d ^= g << i
    return (version << 12) | d


def _qr_select_version_and_ec(raw_bytes: bytes) -> tuple[int, str]:
    n = len(raw_bytes)
    for ec in ('M', 'L'):
        for v in range(1, 11):
            cap, _, _ = _QR_RS_TABLE[(v, ec)]
            header_bits = 4 + (16 if v >= 10 else 8)
            needed_codewords = (header_bits + n * 8 + 4 + 7) // 8
            if needed_codewords <= cap:
                return v, ec
    raise ValueError(f"Payload too large for QR Version 1-10 ({n} bytes)")


def _qr_build_codeword_stream(raw_bytes: bytes, version: int, ec: str) -> list[int]:
    total_data_cap, ec_per_block, block_spec = _QR_RS_TABLE[(version, ec)]
    cci_bits = 16 if version >= 10 else 8

    bits = [0, 1, 0, 0]
    n = len(raw_bytes)
    for i in range(cci_bits - 1, -1, -1):
        bits.append((n >> i) & 1)
    for b in raw_bytes:
        for i in range(7, -1, -1):
            bits.append((b >> i) & 1)
    target_bits = total_data_cap * 8
    pad_zeros = min(4, target_bits - len(bits))
    bits.extend([0] * pad_zeros)
    if len(bits) % 8 != 0:
        bits.extend([0] * (8 - (len(bits) % 8)))

    codewords = []
    for i in range(0, len(bits), 8):
        byte_val = 0
        for b in bits[i:i + 8]:
            byte_val = (byte_val << 1) | b
        codewords.append(byte_val)

    pad_bytes = [0xEC, 0x11]
    pad_idx = 0
    while len(codewords) < total_data_cap:
        codewords.append(pad_bytes[pad_idx % 2])
        pad_idx += 1

    blocks_data = []
    blocks_ec = []
    offset = 0
    for num_blocks, data_len in block_spec:
        for _ in range(num_blocks):
            blk_data = codewords[offset:offset + data_len]
            offset += data_len
            blk_ec = _qr_rs_encode(blk_data, ec_per_block)
            blocks_data.append(blk_data)
            blocks_ec.append(blk_ec)

    interleaved = []
    max_data_len = max(len(b) for b in blocks_data)
    for i in range(max_data_len):
        for b in blocks_data:
            if i < len(b):
                interleaved.append(b[i])
    for i in range(ec_per_block):
        for ec_b in blocks_ec:
            interleaved.append(ec_b[i])

    return interleaved


def _qr_create_matrix(version: int):
    size = 17 + version * 4
    matrix: list[list[int | None]] = [[None] * size for _ in range(size)]
    is_function = [[False] * size for _ in range(size)]

    def set_finder(r0: int, c0: int):
        for r in range(-1, 8):
            for c in range(-1, 8):
                rf, cf = r0 + r, c0 + c
                if 0 <= rf < size and 0 <= cf < size:
                    is_function[rf][cf] = True
                    if 0 <= r <= 6 and 0 <= c <= 6:
                        if r in (0, 6) or c in (0, 6) or (2 <= r <= 4 and 2 <= c <= 4):
                            matrix[rf][cf] = 1
                        else:
                            matrix[rf][cf] = 0
                    else:
                        matrix[rf][cf] = 0

    set_finder(0, 0)
    set_finder(0, size - 7)
    set_finder(size - 7, 0)

    for i in range(8, size - 8):
        if not is_function[6][i]:
            matrix[6][i] = 1 if i % 2 == 0 else 0
            is_function[6][i] = True
        if not is_function[i][6]:
            matrix[i][6] = 1 if i % 2 == 0 else 0
            is_function[i][6] = True

    coords = _QR_ALIGNMENT_COORDS.get(version, [])
    for r in coords:
        for c in coords:
            if (r < 9 and c < 9) or (r < 9 and c >= size - 9) or (r >= size - 9 and c < 9):
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    is_function[r + dr][c + dc] = True
                    if max(abs(dr), abs(dc)) in (0, 2):
                        matrix[r + dr][c + dc] = 1
                    else:
                        matrix[r + dr][c + dc] = 0

    matrix[4 * version + 9][8] = 1
    is_function[4 * version + 9][8] = True

    for c in range(9):
        if not is_function[8][c]:
            is_function[8][c] = True
    for r in range(9):
        if not is_function[r][8]:
            is_function[r][8] = True
    for c in range(size - 8, size):
        is_function[8][c] = True
    for r in range(size - 7, size):
        is_function[r][8] = True

    if version >= 7:
        for r in range(6):
            for c in range(size - 11, size - 8):
                is_function[r][c] = True
        for c in range(6):
            for r in range(size - 11, size - 8):
                is_function[r][c] = True

    return matrix, is_function


def _qr_place_data(matrix, is_function, bit_stream):
    size = len(matrix)
    bit_idx = 0
    num_bits = len(bit_stream)
    col = size - 1
    upward = True
    while col > 0:
        if col == 6:
            col -= 1
        rows = range(size - 1, -1, -1) if upward else range(size)
        for r in rows:
            for c in (col, col - 1):
                if not is_function[r][c]:
                    if bit_idx < num_bits:
                        matrix[r][c] = bit_stream[bit_idx]
                        bit_idx += 1
                    else:
                        matrix[r][c] = 0
        upward = not upward
        col -= 2


def _qr_mask_condition(pattern: int, r: int, c: int) -> bool:
    if pattern == 0:
        return (r + c) % 2 == 0
    if pattern == 1:
        return r % 2 == 0
    if pattern == 2:
        return c % 3 == 0
    if pattern == 3:
        return (r + c) % 3 == 0
    if pattern == 4:
        return (r // 2 + c // 3) % 2 == 0
    if pattern == 5:
        return (r * c) % 2 + (r * c) % 3 == 0
    if pattern == 6:
        return ((r * c) % 2 + (r * c) % 3) % 2 == 0
    if pattern == 7:
        return ((r + c) % 2 + (r * c) % 3) % 2 == 0
    return False


def _qr_write_format_info(matrix, ec_level_bits: int, mask_pattern: int):
    size = len(matrix)
    fmt = _qr_get_format_info(ec_level_bits, mask_pattern)
    for i in range(15):
        bit = (fmt >> i) & 1
        if i < 6:
            matrix[i][8] = bit
        elif i == 6:
            matrix[7][8] = bit
        elif i == 7:
            matrix[8][8] = bit
        elif i == 8:
            matrix[8][7] = bit
        else:
            matrix[8][14 - i] = bit

        if i < 8:
            matrix[8][size - 1 - i] = bit
        else:
            matrix[size - 15 + i][8] = bit


def _qr_write_version_info(matrix, version: int):
    if version < 7:
        return
    size = len(matrix)
    vinfo = _qr_get_version_info(version)
    for i in range(18):
        bit = (vinfo >> i) & 1
        r = i // 3
        c = size - 11 + (i % 3)
        matrix[r][c] = bit
        matrix[c][r] = bit


def _qr_calculate_penalty(matrix) -> int:
    size = len(matrix)
    score = 0
    for r in range(size):
        run = 1
        for c in range(1, size):
            if matrix[r][c] == matrix[r][c - 1]:
                run += 1
            else:
                if run >= 5:
                    score += 3 + (run - 5)
                run = 1
        if run >= 5:
            score += 3 + (run - 5)

    for c in range(size):
        run = 1
        for r in range(1, size):
            if matrix[r][c] == matrix[r - 1][c]:
                run += 1
            else:
                if run >= 5:
                    score += 3 + (run - 5)
                run = 1
        if run >= 5:
            score += 3 + (run - 5)

    for r in range(size - 1):
        for c in range(size - 1):
            val = matrix[r][c]
            if matrix[r + 1][c] == val and matrix[r][c + 1] == val and matrix[r + 1][c + 1] == val:
                score += 3

    pat1 = [1, 0, 1, 1, 1, 0, 1, 0, 0, 0, 0]
    pat2 = [0, 0, 0, 0, 1, 0, 1, 1, 1, 0, 1]
    for r in range(size):
        row = matrix[r]
        for c in range(size - 10):
            window = row[c:c + 11]
            if window == pat1 or window == pat2:
                score += 40
    for c in range(size):
        col = [matrix[r][c] for r in range(size)]
        for r in range(size - 10):
            window = col[r:r + 11]
            if window == pat1 or window == pat2:
                score += 40

    dark_count = sum(row.count(1) for row in matrix)
    percent = (dark_count * 100) // (size * size)
    score += (abs(percent - 50) // 5) * 10

    return score


def encode_qr_png_base64(text: str) -> str:
    """Generate pure QR code PNG byte stream and return as base64 string."""
    raw_bytes = text.encode('utf-8')
    version, ec = _qr_select_version_and_ec(raw_bytes)
    ec_level_bits = 1 if ec == 'L' else 0
    codewords = _qr_build_codeword_stream(raw_bytes, version, ec)

    bit_stream = []
    for cw in codewords:
        for i in range(7, -1, -1):
            bit_stream.append((cw >> i) & 1)
    remainder = _QR_REMAINDER_BITS[version]
    bit_stream.extend([0] * remainder)

    base_matrix, is_function = _qr_create_matrix(version)
    _qr_place_data(base_matrix, is_function, bit_stream)

    best_score = float('inf')
    best_matrix = None
    size = len(base_matrix)

    for mask_pat in range(8):
        m = [row[:] for row in base_matrix]
        for r in range(size):
            for c in range(size):
                if not is_function[r][c]:
                    if _qr_mask_condition(mask_pat, r, c):
                        m[r][c] ^= 1
        _qr_write_format_info(m, ec_level_bits, mask_pat)
        _qr_write_version_info(m, version)

        score = _qr_calculate_penalty(m)
        if score < best_score:
            best_score = score
            best_matrix = m

    scale = 8
    border = 4
    img_size = (size + border * 2) * scale
    img = Image.new('L', (img_size, img_size), color=255)
    pixels = img.load()

    assert best_matrix is not None
    for r in range(size):
        for c in range(size):
            if best_matrix[r][c] == 1:
                x0 = (c + border) * scale
                y0 = (r + border) * scale
                for dx in range(scale):
                    for dy in range(scale):
                        pixels[x0 + dx, y0 + dy] = 0

    buf = io.BytesIO()
    img.save(buf, format='PNG')
    return base64.b64encode(buf.getvalue()).decode('ascii')


# ---------------------------------------------------------------------------
# HTTP lifecycle owner and formatting helpers
# ---------------------------------------------------------------------------

class _ClientOwner:
    """Manages AsyncClient lifecycle and optional transport injection."""

    def __init__(
        self,
        client: httpx.AsyncClient | None = None,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self._client = client
        self._transport = transport
        self._owned_client: httpx.AsyncClient | None = None

    async def __aenter__(self):
        if self._client is None:
            kwargs = {
                "trust_env": False,
                "follow_redirects": False,
                "timeout": REQUEST_TIMEOUT_SECONDS,
            }
            if self._transport is not None:
                kwargs["transport"] = self._transport
            self._owned_client = self._client = httpx.AsyncClient(**kwargs)
            await self._owned_client.__aenter__()
        return self

    async def aclose(self):
        if self._owned_client is not None:
            owned = self._owned_client
            self._owned_client = None
            self._client = None
            await owned.aclose()

    async def close(self):
        await self.aclose()

    async def __aexit__(self, exc_type, exc, traceback):
        await self.aclose()


def _format_bytes(num_bytes: int) -> str:
    if num_bytes <= 0:
        return "0 B"
    units = ["B", "KB", "MB", "GB", "TB", "PB"]
    val = float(num_bytes)
    for unit in units:
        if val < 1024.0 or unit == units[-1]:
            if unit == "B":
                return f"{int(val)} B"
            formatted = f"{val:.2f}"
            if formatted.endswith(".00"):
                formatted = formatted[:-3]
            elif formatted.endswith("0"):
                formatted = formatted[:-1]
            return f"{formatted} {unit}"
        val /= 1024.0
    return f"{val:.2f} PB"


def _format_timestamp(ts: object) -> str | None:
    if ts in (None, "", 0, "0"):
        return None
    try:
        val = int(ts)
        if val > 10_000_000_000:
            val //= 1000
        return datetime.fromtimestamp(val, timezone.utc).isoformat()
    except (OverflowError, OSError, ValueError):
        return None


def _clean_text(value: object, maximum: int = 4096) -> str:
    if not isinstance(value, str):
        return ""
    cleaned = "".join(
        ch for ch in value.strip()
        if unicodedata.category(ch) not in ("Cc", "Cf", "Cs")
    )[:maximum].strip()
    return cleaned


# ---------------------------------------------------------------------------
# Guangya drive, login, share, transfer and playback adapters
# ---------------------------------------------------------------------------

def _modern_headers(token: str | None = None, user_agent: str = DEFAULT_USER_AGENT) -> dict[str, str]:
    headers = {
        "dt": "4",
        "x-client-id": CLIENT_ID,
        "User-Agent": user_agent,
        "Content-Type": "application/json",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _parse_expire_at(raw_expiry: Any) -> int | None:
    if raw_expiry is None:
        return None
    try:
        exp_val = int(raw_expiry)
        if exp_val > 10_000_000_000:
            exp_val //= 1000
        if 0 < exp_val <= MAX_TIMESTAMP:
            return exp_val
    except (ValueError, TypeError):
        pass
    return None


def _extract_access_token(cookie_or_token: str) -> str:
    token_str = cookie_or_token.strip()
    if token_str.startswith("{") and token_str.endswith("}"):
        try:
            parsed = json.loads(token_str)
            if isinstance(parsed, dict) and "access_token" in parsed:
                return str(parsed["access_token"])
        except Exception:
            pass
    if token_str.lower().startswith("bearer "):
        return token_str[7:].strip()
    if "access_token=" in token_str:
        for part in token_str.split(";"):
            part = part.strip()
            if part.startswith("access_token="):
                return part.split("=", 1)[1].strip()
    return token_str


def parse_and_normalize_guangya_cookie(raw_cookie: str) -> tuple[str, str]:
    if not isinstance(raw_cookie, str) or not raw_cookie.strip() or len(raw_cookie) > 16384:
        raise AppError("光鸭凭证格式无效", 400, "ValidationError")
    token = _extract_access_token(raw_cookie)
    if not token or len(token) < 8:
        raise AppError("光鸭凭证缺少有效的 Access Token", 400, "ValidationError")
    return token, ""


class GuangyaLoginAdapter(_ClientOwner):
    """Guangya QR code / Device Code login adapter."""

    _token_cache: dict[str, str] = {}
    _device_id_cache: dict[str, str] = {}
    _sub_cache: dict[str, str] = {}

    def __init__(
        self,
        client: httpx.AsyncClient | None = None,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        super().__init__(client, transport=transport)

    async def start(self, app: str = "web") -> dict:
        device_id = uuid.uuid4().hex
        url = "https://account.guangyapan.com/v1/auth/device/code"
        headers = {
            "User-Agent": DEFAULT_USER_AGENT,
            "x-client-id": CLIENT_ID,
            "x-sdk-version": "9.1.3",
            "x-protocol-version": "301",
            "x-device-id": device_id,
            "Content-Type": "application/json",
        }
        body = {"client_id": CLIENT_ID, "scope": "user"}
        async with self as owner:
            assert owner._client is not None
            resp = await owner._client.post(url, json=body, headers=headers)
            if resp.status_code >= 400:
                raise AppError("获取光鸭二维码登录令牌失败", 502, "ExternalServiceError")
            res_json = resp.json() if isinstance(resp.json(), dict) else {}
            data = res_json.get("data") if isinstance(res_json.get("data"), dict) else res_json
            device_code = str(data.get("device_code") or res_json.get("device_code") or "")
            qr_url = str(
                data.get("short_uri_complete")
                or data.get("verification_uri_complete")
                or res_json.get("short_uri_complete")
                or res_json.get("verification_uri_complete")
                or ""
            )
            if not device_code or not qr_url:
                raise AppError("获取光鸭二维码登录令牌失败", 502, "ExternalServiceError")

            qrcode_b64 = encode_qr_png_base64(qr_url)
            GuangyaLoginAdapter._device_id_cache[device_code] = device_id
            return {
                "token_data": {
                    "uid": device_code,
                    "device_code": device_code,
                    "device_id": device_id,
                },
                "qrcode": qrcode_b64,
            }

    async def poll(self, token_data: dict) -> str:
        device_code = str(token_data.get("device_code") or token_data.get("uid") or "")
        device_id = str(
            token_data.get("device_id")
            or GuangyaLoginAdapter._device_id_cache.get(device_code)
            or uuid.uuid4().hex
        )
        if not device_code:
            raise AppError("光鸭二维码参数无效", 400, "ValidationError")

        url = "https://account.guangyapan.com/v1/auth/token"
        headers = {
            "User-Agent": DEFAULT_USER_AGENT,
            "x-client-id": CLIENT_ID,
            "x-sdk-version": "9.1.3",
            "x-protocol-version": "301",
            "x-device-id": device_id,
            "Content-Type": "application/json",
        }
        body = {
            "client_id": CLIENT_ID,
            "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
            "device_code": device_code,
        }
        async with self as owner:
            assert owner._client is not None
            resp = await owner._client.post(url, json=body, headers=headers)
            status = resp.status_code
            if 200 <= status < 300:
                res_data = resp.json() if isinstance(resp.json(), dict) else {}
                data = res_data.get("data") if isinstance(res_data.get("data"), dict) else res_data
                access_token = data.get("access_token") or res_data.get("access_token")
                sub = data.get("sub") or res_data.get("sub")
                if access_token:
                    GuangyaLoginAdapter._token_cache[device_code] = str(access_token)
                    GuangyaLoginAdapter._device_id_cache[device_code] = device_id
                    if sub:
                        GuangyaLoginAdapter._sub_cache[device_code] = str(sub)
                    return "confirmed"
                return "waiting"
            elif status == 400:
                res_data = resp.json() if isinstance(resp.json(), dict) else {}
                data = res_data.get("data") if isinstance(res_data.get("data"), dict) else res_data
                error = data.get("error") or res_data.get("error")
                if error in ("authorization_pending", "slow_down"):
                    details = data.get("details") or res_data.get("details")
                    is_scanned = False
                    if isinstance(details, list):
                        is_scanned = any(isinstance(d, dict) and d.get("state") == "scanned" for d in details)
                    elif isinstance(details, dict):
                        is_scanned = details.get("state") == "scanned"
                    return "scanned" if is_scanned else "waiting"
                elif error == "access_denied":
                    return "cancelled"
                elif error in ("expired_token", "invalid_grant"):
                    return "expired"
                return "waiting"
            elif status >= 500:
                raise AppError("光鸭服务暂时不可用，请稍后重试", 502, "ExternalServiceError")
            return "waiting"

    async def result(self, uid: str, app: str = "web") -> dict:
        access_token = GuangyaLoginAdapter._token_cache.get(uid)
        cached_sub = GuangyaLoginAdapter._sub_cache.get(uid, "")
        async with self as owner:
            assert owner._client is not None
            if not access_token:
                device_id = GuangyaLoginAdapter._device_id_cache.get(uid, uuid.uuid4().hex)
                url = "https://account.guangyapan.com/v1/auth/token"
                headers = {
                    "User-Agent": DEFAULT_USER_AGENT,
                    "x-client-id": CLIENT_ID,
                    "x-sdk-version": "9.1.3",
                    "x-protocol-version": "301",
                    "x-device-id": device_id,
                    "Content-Type": "application/json",
                }
                body = {
                    "client_id": CLIENT_ID,
                    "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                    "device_code": uid,
                }
                resp = await owner._client.post(url, json=body, headers=headers)
                if 200 <= resp.status_code < 300:
                    res_data = resp.json() if isinstance(resp.json(), dict) else {}
                    data = res_data.get("data") if isinstance(res_data.get("data"), dict) else res_data
                    token_candidate = data.get("access_token") or res_data.get("access_token")
                    if token_candidate:
                        access_token = str(token_candidate)
                        GuangyaLoginAdapter._token_cache[uid] = access_token
                        sub = data.get("sub") or res_data.get("sub")
                        if sub:
                            cached_sub = str(sub)
                            GuangyaLoginAdapter._sub_cache[uid] = cached_sub

            if not access_token:
                raise AppError("光鸭扫码登录尚未确认完成", 409, "ConflictError")

            cookie_str = f"access_token={access_token}"
            acc_info = await verify_guangya_cookie_account(
                cookie_str,
                parsed_uid=cached_sub,
                client=owner._client,
                transport=self._transport,
            )
            user_id = str(acc_info.get("uid") or acc_info.get("user_id") or "")
            user_name = str(acc_info.get("user_name") or acc_info.get("username") or "")
            return {
                "cookie": cookie_str,
                "user_info": {
                    "user_id": user_id,
                    "user_name": user_name,
                },
            }


async def verify_guangya_cookie_account(
    cookie: str,
    parsed_uid: str = "",
    *,
    client: httpx.AsyncClient | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> dict:
    token, _ = parse_and_normalize_guangya_cookie(cookie)
    owner = _ClientOwner(client, transport=transport)
    try:
        async with owner:
            assert owner._client is not None
            new_headers = {
                "x-client-id": CLIENT_ID,
                "Authorization": f"Bearer {token}",
                "User-Agent": DEFAULT_USER_AGENT,
            }
            resp = await owner._client.get(
                "https://account.guangyapan.com/v1/user/me",
                headers=new_headers,
            )
            if resp.status_code == 404:
                old_headers = {
                    "X-Client-Id": CLIENT_ID,
                    "Authorization": f"Bearer {token}",
                    "User-Agent": DEFAULT_USER_AGENT,
                }
                resp = await owner._client.get(
                    "https://api.guangyapan.com/nd.bizuserres.s/v1/user/info",
                    headers=old_headers,
                )
                resp.raise_for_status()
                data = resp.json().get("data") or {}
                user_id = str(data.get("userId") or data.get("uid") or parsed_uid or "guangya_user")
                username = _clean_text(data.get("nickname") or data.get("userName") or data.get("username") or "")
                return {
                    "available": True,
                    "uid": user_id,
                    "username": username,
                    "user_name": username,
                }

            resp.raise_for_status()
            res_json = resp.json() if isinstance(resp.json(), dict) else {}
            data = res_json.get("data") if isinstance(res_json.get("data"), dict) else res_json
            user_id = str(data.get("sub") or data.get("userId") or data.get("uid") or parsed_uid or "guangya_user")
            username = _clean_text(
                data.get("nickname") or data.get("name") or data.get("userName") or data.get("phone_number") or ""
            )
            return {
                "available": True,
                "uid": user_id,
                "username": username,
                "user_name": username,
            }
    except Exception:
        raise AppError("光鸭凭据验证未通过或已失效，请检查后重试", 400, "ConfigurationError") from None


def _raise_for_guangya_http_status(resp: httpx.Response) -> None:
    """Translate upstream Guangya HTTP errors into actionable AppError without leaking 500."""
    if resp.status_code in (401, 403):
        raise AppError("光鸭网盘登录凭据已失效或已过期，请前往设置重新登录", 400, "ConfigurationError")
    if resp.is_error:
        raise AppError(f"光鸭网盘接口请求失败（HTTP {resp.status_code}）", 502, "ExternalServiceError")


def _set_bounded_cache(cache: OrderedDict, key: Any, value: Any, max_size: int) -> None:
    if key in cache:
        cache.move_to_end(key)
    cache[key] = value
    while len(cache) > max_size:
        cache.popitem(last=False)


def _raise_for_guangya_body(
    body: Any,
    *,
    not_found_msg: str = "光鸭目录不存在或无法访问",
    default_msg: str = "读取光鸭目录失败",
) -> dict[str, Any]:
    if not isinstance(body, dict):
        raise AppError(default_msg, 502, "ExternalServiceError")
    code = body.get("code")
    if code not in (None, 0, 200):
        msg = str(body.get("msg") or body.get("message") or "")
        lower_msg = msg.lower()
        if code in (401, 403, 10001, 10002) or any(tok in lower_msg for tok in ("未登录", "过期", "失效", "token")):
            raise AppError("光鸭网盘登录凭据已失效或已过期，请前往设置重新登录", 400, "ConfigurationError")
        if code == 143 or "不存在" in msg:
            raise AppError(not_found_msg, 404, "NotFoundError")
        raise AppError(msg or default_msg, 502, "ExternalServiceError")
    return body


class GuangyaReadAdapter(_ClientOwner):
    """Adapter for reading Guangya Drive folders."""

    _node_info_cache: OrderedDict[str, dict[str, Any]] = OrderedDict()
    _file_gcid_cache: OrderedDict[str, str] = OrderedDict()

    def __init__(
        self,
        cookie: str,
        client: httpx.AsyncClient | None = None,
        *,
        read_budget: ReadBudget | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        if not isinstance(cookie, str) or not cookie.strip():
            raise AppError("光鸭凭据无效", 400, "ConfigurationError")
        self._token = _extract_access_token(cookie)
        self._read_budget = read_budget
        self._mapper = global_numeric_mapper
        self._path_cache: dict[str, str] = {"0": "/"}
        super().__init__(client, transport=transport)

    def _build_and_cache_node(self, raw_item: dict[str, Any], parent_id: str, parent_path: str) -> DriveNode | None:
        raw_id = str(raw_item.get("fileId") or raw_item.get("id") or "")
        if not raw_id:
            return None
        num_id = self._mapper.to_numeric_id(raw_id)
        name = _clean_text(raw_item.get("fileName") or raw_item.get("name") or "未命名") or "未命名"
        is_dir = bool(
            raw_item.get("resType") == 2
            or raw_item.get("isDir") is True
            or raw_item.get("type") in ("dir", 2)
        )
        size = 0 if is_dir else int(raw_item.get("fileSize") or raw_item.get("size") or 0)
        item_path = f"{parent_path.rstrip('/')}/{name}"
        if is_dir:
            self._path_cache[num_id] = item_path
        gcid = raw_item.get("gcid")
        if isinstance(gcid, str) and gcid:
            _set_bounded_cache(GuangyaReadAdapter._file_gcid_cache, raw_id, gcid, GUANGYA_CACHE_MAX_SIZE)
        self._mapper.set_meta(num_id, name=name, path=item_path, parent_id=parent_id)

        node: DriveNode = {
            "file_id": num_id,
            "parent_id": parent_id,
            "name": name,
            "path": item_path,
            "is_dir": is_dir,
            "size_bytes": size,
            "modified_at": _format_timestamp(
                raw_item.get("utime") or raw_item.get("updatedAt") or raw_item.get("modifyTime")
            ),
            "is_video": not is_dir and name.rsplit(".", 1)[-1].lower() in _VIDEO_SUFFIXES,
        }
        _set_bounded_cache(GuangyaReadAdapter._node_info_cache, num_id, dict(node), GUANGYA_CACHE_MAX_SIZE)
        return node

    async def _post_json(self, client: httpx.AsyncClient, url: str, json_data: dict) -> dict:
        if self._read_budget is not None:
            self._read_budget.check()
        resp = await client.post(url, json=json_data, headers=_modern_headers(self._token))
        if self._read_budget is not None:
            self._read_budget.check()
        resp.raise_for_status()
        return resp.json()

    async def browse(self, parent_id: str = "0") -> list[DriveNode]:
        if not re.fullmatch(r"0|[1-9][0-9]{0,24}", parent_id):
            raise AppError("目录标识无效", 400, "ValidationError")
        raw_pdir = self._mapper.from_numeric_id(parent_id)
        parent_meta = self._mapper.get_meta(parent_id)
        parent_path = (
            parent_meta["path"]
            if parent_meta and parent_meta.get("path")
            else self._path_cache.get(parent_id, "/")
        )

        nodes: list[DriveNode] = []
        seen_ids: set[str] = set()
        page_zero = 0
        page_one = 1
        page_size_new = 100
        page_size_old = 50
        use_fallback = False

        async with self as owner:
            assert owner._client is not None
            for _ in range(GUANGYA_MAX_PAGES):
                if self._read_budget is not None:
                    self._read_budget.check()

                if not use_fallback:
                    req_body = {
                        "parentId": "" if raw_pdir == "0" else raw_pdir,
                        "page": page_zero,
                        "pageSize": page_size_new,
                    }
                    resp = await owner._client.post(
                        "https://api.guangyapan.com/userres/v1/file/get_file_list",
                        json=req_body,
                        headers=_modern_headers(self._token),
                    )
                    if self._read_budget is not None:
                        self._read_budget.check()
                    if resp.status_code == 404:
                        use_fallback = True
                    else:
                        _raise_for_guangya_http_status(resp)
                        body = _raise_for_guangya_body(resp.json())
                        data = body.get("data") or {}
                        items = data.get("list") or data.get("items") or []
                        total = data.get("total")
                        page_new = 0

                        for it in items:
                            node = self._build_and_cache_node(it, parent_id, parent_path)
                            if node is not None and node["file_id"] not in seen_ids:
                                seen_ids.add(node["file_id"])
                                nodes.append(node)
                                page_new += 1

                        if items and page_new == 0:
                            raise AppError("光鸭目录分页返回重复数据，已中止读取", 502, "ExternalServiceError")
                        if not items or len(items) < page_size_new or (isinstance(total, int) and not isinstance(total, bool) and len(nodes) >= total):
                            break
                        page_zero += 1
                        continue

                old_headers = {
                    "X-Client-Id": CLIENT_ID,
                    "Authorization": f"Bearer {self._token}",
                    "User-Agent": DEFAULT_USER_AGENT,
                    "Content-Type": "application/json",
                }
                req_body = {
                    "dirId": raw_pdir,
                    "page": page_one,
                    "pageSize": page_size_old,
                }
                resp = await owner._client.post(
                    "https://api.guangyapan.com/nd.bizuserres.s/v1/file/get_file_list",
                    json=req_body,
                    headers=old_headers,
                )
                if self._read_budget is not None:
                    self._read_budget.check()
                _raise_for_guangya_http_status(resp)
                body = _raise_for_guangya_body(resp.json())
                data = body.get("data") or {}
                items = data.get("list") or data.get("items") or []
                total = data.get("total")
                page_new = 0

                for it in items:
                    node = self._build_and_cache_node(it, parent_id, parent_path)
                    if node is not None and node["file_id"] not in seen_ids:
                        seen_ids.add(node["file_id"])
                        nodes.append(node)
                        page_new += 1

                if items and page_new == 0:
                    raise AppError("光鸭目录分页返回重复数据，已中止读取", 502, "ExternalServiceError")
                if not items or len(items) < page_size_old or (isinstance(total, int) and not isinstance(total, bool) and len(nodes) >= total):
                    break
                page_one += 1
            else:
                raise AppError("光鸭目录分页超过上限，已中止读取", 502, "ExternalServiceError")

        return nodes

    async def item(self, item_id: str) -> DriveNode:
        if item_id == "0":
            return {
                "file_id": "0",
                "parent_id": "",
                "name": "根目录",
                "path": "/",
                "is_dir": True,
                "size_bytes": 0,
                "modified_at": None,
                "is_video": False,
            }
        if not re.fullmatch(r"0|[1-9][0-9]{0,24}", item_id):
            raise AppError("目录或文件标识无效", 400, "ValidationError")

        raw_id = self._mapper.from_numeric_id(item_id)
        cached = GuangyaReadAdapter._node_info_cache.get(item_id)
        meta = self._mapper.get_meta(item_id)

        async with self as owner:
            assert owner._client is not None
            try:
                if self._read_budget is not None:
                    self._read_budget.check()
                resp = await owner._client.post(
                    "https://api.guangyapan.com/userres/v1/file/get_file_detail",
                    json={"fileId": raw_id},
                    headers=_modern_headers(self._token),
                )
                if self._read_budget is not None:
                    self._read_budget.check()
                if 200 <= resp.status_code < 300:
                    body = resp.json()
                    code = body.get("code")
                    if code not in (None, 0, 200):
                        if code == 143 or "不存在" in str(body.get("msg", "")):
                            raise AppError("光鸭文件或目录不存在", 404, "NotFoundError")
                        raise AppError(str(body.get("msg") or "获取光鸭文件详情失败"), 502, "ExternalServiceError")
                    d = body.get("data") or {}
                    finfo = d.get("fileInfo") or d
                    rname = _clean_text(finfo.get("fileName") or finfo.get("name") or "")
                    if rname:
                        raw_pdir = str(finfo.get("parentId") or "")
                        parent_num_id = self._mapper.to_numeric_id(raw_pdir) if raw_pdir and raw_pdir != "0" else "0"
                        location = d.get("location")
                        if isinstance(location, str) and location.strip():
                            item_path = "/" + location.strip().lstrip("/")
                        else:
                            parent_meta = self._mapper.get_meta(parent_num_id)
                            parent_path = (
                                parent_meta["path"]
                                if parent_meta and parent_meta.get("path")
                                else ("/" if parent_num_id == "0" else self._path_cache.get(parent_num_id, "/"))
                            )
                            item_path = f"{parent_path.rstrip('/')}/{rname}"
                        gcid = finfo.get("gcid")
                        if isinstance(gcid, str) and gcid:
                            GuangyaReadAdapter._file_gcid_cache[raw_id] = gcid
                        is_dir = bool(
                            finfo.get("resType") == 2
                            or finfo.get("isDir") is True
                            or finfo.get("type") in ("dir", 2)
                        )
                        size = 0 if is_dir else int(finfo.get("fileSize") or finfo.get("size") or 0)
                        modified_at = _format_timestamp(
                            finfo.get("utime") or finfo.get("updatedAt") or finfo.get("modifyTime")
                        )
                        if is_dir:
                            self._path_cache[item_id] = item_path
                        self._mapper.set_meta(item_id, name=rname, path=item_path, parent_id=parent_num_id)
                        node: DriveNode = {
                            "file_id": item_id,
                            "parent_id": parent_num_id,
                            "name": rname,
                            "path": item_path,
                            "is_dir": is_dir,
                            "size_bytes": size,
                            "modified_at": modified_at,
                            "is_video": not is_dir and rname.rsplit(".", 1)[-1].lower() in _VIDEO_SUFFIXES,
                        }
                        GuangyaReadAdapter._node_info_cache[item_id] = dict(node)
                        return node
            except AppError:
                raise
            except Exception:
                pass

        if cached:
            return dict(cached)  # type: ignore[return-value]
        if meta and meta.get("name"):
            return {
                "file_id": item_id,
                "parent_id": meta.get("parent_id", "0"),
                "name": meta.get("name", f"dir_{item_id}"),
                "path": meta.get("path", f"/dir_{item_id}"),
                "is_dir": True,
                "size_bytes": 0,
                "modified_at": None,
                "is_video": False,
            }

        path = self._path_cache.get(item_id, f"/dir_{item_id}")
        name = path.rstrip("/").rsplit("/", 1)[-1] or f"dir_{item_id}"
        return {
            "file_id": item_id,
            "parent_id": "0",
            "name": name,
            "path": path,
            "is_dir": True,
            "size_bytes": 0,
            "modified_at": None,
            "is_video": False,
        }

    async def validate_directory(self, directory_id: str) -> DriveNode:
        node = await self.item(directory_id)
        if not node["is_dir"]:
            raise AppError("目标不是有效目录", 400, "ValidationError")
        return node

    async def status(self) -> dict:
        async with self as owner:
            assert owner._client is not None
            user_info = await verify_guangya_cookie_account(
                self._token,
                client=owner._client,
                transport=self._transport,
            )
            space_total = ""
            space_used = ""
            space_remain = ""
            try:
                asset_headers = {
                    "dt": "4",
                    "x-client-id": CLIENT_ID,
                    "Authorization": f"Bearer {self._token}",
                    "User-Agent": DEFAULT_USER_AGENT,
                    "Content-Type": "application/json",
                }
                resp = await owner._client.post(
                    "https://api.guangyapan.com/assets/v1/get_assets",
                    json={},
                    headers=asset_headers,
                )
                if 200 <= resp.status_code < 300:
                    adata = resp.json().get("data") if isinstance(resp.json(), dict) else {}
                    if not adata and isinstance(resp.json(), dict):
                        adata = resp.json()
                    total_bytes = adata.get("totalSpaceSize") or adata.get("total_space") or adata.get("total")
                    used_bytes = adata.get("usedSpaceSize") or adata.get("used_space") or adata.get("used")
                    if total_bytes is not None:
                        t_int = int(total_bytes)
                        u_int = int(used_bytes or 0)
                        space_total = _format_bytes(t_int)
                        space_used = _format_bytes(u_int)
                        space_remain = _format_bytes(max(0, t_int - u_int))
            except Exception:
                pass

            return {
                "configured": True,
                "available": True,
                "drive_type": "guangya",
                "uid": user_info["uid"],
                "username": user_info["username"],
                "user_name": user_info["username"],
                "account_label": user_info["username"] or user_info["uid"],
                "space_total": space_total,
                "space_used": space_used,
                "space_remain": space_remain,
            }


class GuangyaShareReader(_ClientOwner):
    """Adapter for reading Guangya shares."""

    _share_node_cache: dict[str, dict[str, Any]] = {}
    _share_path_cache: dict[tuple[str, str], str] = {}
    _share_gcid_cache: dict[str, str] = {}

    def __init__(
        self,
        client: httpx.AsyncClient | None = None,
        *,
        read_budget: ReadBudget | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self._read_budget = read_budget
        self._mapper = global_numeric_mapper
        super().__init__(client, transport=transport)

    def _extract_share_code(self, candidate: str) -> str:
        if "/" in candidate:
            m = re.search(r"/s/([A-Za-z0-9_-]+)", candidate)
            if m:
                return m.group(1)
        return candidate.strip()

    async def _get_share_access_token(
        self,
        client: httpx.AsyncClient,
        code: str,
        passcode: str,
        headers: dict[str, str],
    ) -> str | None:
        """Returns share access token on modern API, or None on 404 (needs legacy fallback)."""
        if self._read_budget is not None:
            self._read_budget.check()
        token_resp = await client.post(
            "https://api.guangyapan.com/userres/v1/get_share_access_token",
            json={"shareId": code, "code": passcode},
            headers=headers,
        )
        if self._read_budget is not None:
            self._read_budget.check()
        if token_resp.status_code == 404:
            return None
        if not 200 <= token_resp.status_code < 300:
            raise AppError("获取光鸭分享令牌失败", 400, "ValidationError")
        t_json = token_resp.json()
        if t_json.get("code") not in (None, 0, 200):
            raise AppError(str(t_json.get("msg") or "获取光鸭分享令牌失败或访问码错误"), 400, "ValidationError")
        t_data = t_json.get("data") or t_json
        share_token = str(t_data.get("accessToken") or t_data.get("access_token") or "")
        if not share_token:
            raise AppError("获取光鸭分享令牌失败", 400, "ValidationError")
        return share_token

    async def info(
        self,
        *args,
        share_code: str | None = None,
        receive_code: str | None = None,
        **kwargs,
    ) -> ShareInfo:
        target_code = share_code or (args[0] if args else kwargs.get("url", ""))
        target_pass = receive_code or (args[1] if len(args) > 1 else kwargs.get("access_code", ""))
        code = self._extract_share_code(str(target_code))
        passcode = str(target_pass or "")

        async with self as owner:
            assert owner._client is not None
            if self._read_budget is not None:
                self._read_budget.check()

            resp = await owner._client.post(
                "https://api.guangyapan.com/userres/v1/get_share_summary",
                json={"shareId": code},
                headers=_modern_headers(),
            )
            if resp.status_code == 404:
                old_headers = {"X-Client-Id": CLIENT_ID, "User-Agent": DEFAULT_USER_AGENT}
                resp = await owner._client.post(
                    "https://api.guangyapan.com/nd.bizuserres.s/v1/share/get_share_info",
                    json={"shareId": code, "accessCode": passcode},
                    headers=old_headers,
                )
            if self._read_budget is not None:
                self._read_budget.check()
            resp.raise_for_status()
            body = resp.json()
            if body.get("code") not in (None, 0, 200):
                raise AppError(str(body.get("msg") or "光鸭分享不存在或已失效"), 404, "NotFoundError")
            data = body.get("data") or {}
            share_status = data.get("shareStatus")
            if share_status is not None and share_status != 1:
                raise AppError("光鸭分享已取消或已失效", 404, "NotFoundError")

            title = _clean_text(data.get("shareTitle") or data.get("title") or "光鸭分享", maximum=512) or "光鸭分享"
            raw_size = data.get("totalFileSize") if "totalFileSize" in data else data.get("size")
            size_bytes: int | None = None
            if raw_size is not None:
                try:
                    s_val = int(raw_size)
                    if 0 <= s_val <= BIGINT_MAX:
                        size_bytes = s_val
                except (ValueError, TypeError):
                    pass

            expiry: int | None = None
            left_time = data.get("leftTime")
            if left_time is not None:
                try:
                    lt_val = int(left_time)
                    if lt_val == -1:
                        expiry = -1
                    elif lt_val > 0:
                        expiry = min(MAX_TIMESTAMP, int(time.time()) + lt_val)
                except (ValueError, TypeError):
                    pass
            if expiry is None:
                expiry = _parse_expire_at(data.get("expireAt") or data.get("expireTime"))

            return ShareInfo(title=title, size_bytes=size_bytes, expire_at=expiry)

    def _build_and_cache_share_node(
        self,
        raw_item: dict[str, Any],
        share_code: str,
        dir_id: str,
        parent_path: str,
    ) -> ShareNode | None:
        raw_id = str(raw_item.get("fileId") or raw_item.get("id") or "")
        if not raw_id:
            return None
        num_id = self._mapper.to_numeric_id(raw_id)
        name = _clean_text(raw_item.get("fileName") or raw_item.get("name") or "未命名") or "未命名"
        is_dir = bool(
            raw_item.get("resType") == 2
            or raw_item.get("isDir") is True
            or raw_item.get("type") in ("dir", 2)
        )
        size = 0 if is_dir else int(raw_item.get("fileSize") or raw_item.get("size") or 0)
        item_path = f"{parent_path.rstrip('/')}/{name}"
        if is_dir:
            GuangyaShareReader._share_path_cache[(share_code, num_id)] = item_path
        gcid = raw_item.get("gcid")
        if isinstance(gcid, str) and gcid:
            GuangyaShareReader._share_gcid_cache[raw_id] = gcid
        self._mapper.set_meta(num_id, name=name, path=item_path, parent_id=dir_id)

        node = ShareNode(
            file_id=num_id,
            parent_id=dir_id,
            name=name,
            path=item_path,
            is_dir=is_dir,
            size_bytes=size,
            modified_at=_format_timestamp(
                raw_item.get("utime") or raw_item.get("updatedAt") or raw_item.get("modifyTime")
            ),
            is_video=not is_dir and name.rsplit(".", 1)[-1].lower() in _VIDEO_SUFFIXES,
        )
        GuangyaShareReader._share_node_cache[num_id] = {
            **node.model_dump(),
            "raw_id": raw_id,
            "gcid": gcid if isinstance(gcid, str) else "",
        }
        return node

    async def browse(
        self,
        *args,
        share_code: str | None = None,
        receive_code: str | None = None,
        parent_id: str = "0",
        **kwargs,
    ) -> list[ShareNode]:
        target_code = share_code or (args[0] if args else kwargs.get("url", ""))
        target_pass = receive_code or (args[1] if len(args) > 1 else kwargs.get("access_code", ""))
        code = self._extract_share_code(str(target_code))
        passcode = str(target_pass or "")
        dir_id = parent_id or kwargs.get("dir_id", "0")
        raw_pdir = self._mapper.from_numeric_id(dir_id)
        parent_path = "/" if dir_id == "0" else GuangyaShareReader._share_path_cache.get((code, dir_id), "/")

        nodes: list[ShareNode] = []
        seen_ids: set[str] = set()

        async with self as owner:
            assert owner._client is not None
            headers_new = _modern_headers()
            share_token = await self._get_share_access_token(owner._client, code, passcode, headers_new)
            if share_token is not None:
                cursor: int | None = None
                page_size = 100
                new_route_failed = False
                for _ in range(GUANGYA_MAX_PAGES):
                    if self._read_budget is not None:
                        self._read_budget.check()
                    page_req: dict[str, Any] = {
                        "accessToken": share_token,
                        "parentId": "" if raw_pdir == "0" else raw_pdir,
                        "pageSize": page_size,
                        "orderBy": 0,
                        "sortType": 0,
                    }
                    if cursor is not None:
                        page_req["cursor"] = cursor
                    p_resp = await owner._client.post(
                        "https://api.guangyapan.com/userres/v1/get_share_page_files_list",
                        json=page_req,
                        headers=headers_new,
                    )
                    if self._read_budget is not None:
                        self._read_budget.check()
                    if p_resp.status_code == 404:
                        new_route_failed = True
                        break
                    _raise_for_guangya_http_status(p_resp)
                    p_json = _raise_for_guangya_body(
                        p_resp.json(),
                        not_found_msg="光鸭分享不存在或已失效",
                        default_msg="读取光鸭分享列表失败",
                    )
                    data = p_json.get("data") or {}
                    items = data.get("list") or data.get("items") or []
                    total = data.get("total")
                    has_more = data.get("hasMore")
                    raw_next = data.get("cursor")
                    if isinstance(raw_next, int):
                        next_cursor = raw_next if raw_next > 0 else None
                    elif isinstance(raw_next, str) and raw_next.isdigit():
                        val = int(raw_next)
                        next_cursor = val if val > 0 else None
                    else:
                        next_cursor = None

                    page_new = 0
                    for it in items:
                        node = self._build_and_cache_share_node(it, code, dir_id, parent_path)
                        if node is not None and node.file_id not in seen_ids:
                            seen_ids.add(node.file_id)
                            nodes.append(node)
                            page_new += 1

                    if items and page_new == 0:
                        raise AppError("光鸭分享分页返回重复数据，已中止读取", 502, "ExternalServiceError")
                    if (
                        not items
                        or has_more is False
                        or next_cursor is None
                        or (isinstance(total, int) and not isinstance(total, bool) and len(nodes) >= total)
                        or (has_more is None and len(items) < page_size)
                        or next_cursor == cursor
                    ):
                        break
                    cursor = next_cursor
                else:
                    raise AppError("光鸭分享分页超过上限，已中止读取", 502, "ExternalServiceError")

                if not new_route_failed:
                    return nodes

            nodes.clear()
            seen_ids.clear()
            headers = {"X-Client-Id": CLIENT_ID, "User-Agent": DEFAULT_USER_AGENT}
            page = 1
            page_size = 50
            for _ in range(GUANGYA_MAX_PAGES):
                if self._read_budget is not None:
                    self._read_budget.check()
                resp = await owner._client.post(
                    "https://api.guangyapan.com/nd.bizuserres.s/v1/share/get_share_file_list",
                    json={
                        "shareId": code,
                        "accessCode": passcode,
                        "dirId": raw_pdir,
                        "page": page,
                        "pageSize": page_size,
                    },
                    headers=headers,
                )
                if self._read_budget is not None:
                    self._read_budget.check()
                _raise_for_guangya_http_status(resp)
                body = _raise_for_guangya_body(
                    resp.json(),
                    not_found_msg="光鸭分享不存在或已失效",
                    default_msg="读取光鸭分享列表失败",
                )
                data = body.get("data") or {}
                items = data.get("list") or data.get("items") or []
                total = data.get("total")
                page_new = 0

                for it in items:
                    node = self._build_and_cache_share_node(it, code, dir_id, parent_path)
                    if node is not None and node.file_id not in seen_ids:
                        seen_ids.add(node.file_id)
                        nodes.append(node)
                        page_new += 1

                if items and page_new == 0:
                    raise AppError("光鸭分享分页返回重复数据，已中止读取", 502, "ExternalServiceError")
                if not items or len(items) < page_size or (isinstance(total, int) and not isinstance(total, bool) and len(nodes) >= total):
                    break
                page += 1
            else:
                raise AppError("光鸭分享分页超过上限，已中止读取", 502, "ExternalServiceError")

            return nodes


async def _poll_restore_task(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    task_id: str,
) -> dict[str, Any]:
    """Poll /userres/v1/get_task_status until succeeded or raise Transfer* errors."""
    for attempt in range(60):
        await asyncio.sleep(0.05 if attempt < 5 else 0.25)
        status_resp = await client.post(
            "https://api.guangyapan.com/userres/v1/get_task_status",
            json={"taskId": task_id},
            headers=headers,
        )
        if not 200 <= status_resp.status_code < 300:
            continue
        s_body = status_resp.json()
        if s_body.get("code") not in (None, 0, 200):
            continue
        s_data = s_body.get("data") if isinstance(s_body.get("data"), dict) else s_body
        status = s_data.get("status")
        detail = s_data.get("detail") if isinstance(s_data.get("detail"), dict) else {}
        detail_code = detail.get("code") if "code" in detail else s_data.get("code")
        err_msg = str(
            detail.get("msg")
            or s_data.get("error")
            or s_body.get("msg")
            or s_body.get("message")
            or ""
        )
        if status in (2, 3) and detail_code not in (None, 0):
            if (
                detail_code in (4100024, 23001)
                or "已保存" in err_msg
                or "already" in err_msg.lower()
                or "重复" in err_msg
            ):
                raise TransferAlreadyReceived()
            raise TransferRejected()
        if status == 2:
            return s_data
        if status == 3:
            raise TransferRejected()
    raise TransferUncertain()


class GuangyaTransferAdapter(_ClientOwner):
    """Adapter for receiving share content into Guangya Drive."""

    def __init__(
        self,
        cookie: str,
        client: httpx.AsyncClient | None = None,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        if not isinstance(cookie, str) or not cookie.strip():
            raise TransferInputError()
        self._token = _extract_access_token(cookie)
        self._mapper = global_numeric_mapper
        super().__init__(client, transport=transport)

    async def _try_restore_share(
        self,
        client: httpx.AsyncClient,
        *,
        share_code: str,
        receive_code: str,
        file_ids: list[str] | None,
        save_all: bool,
        raw_cid: str,
    ) -> bool:
        """Attempts transfer using new /userres/v1/ API. Returns True if handled, False if 404 (needs fallback)."""
        headers = _modern_headers(self._token)
        token_resp = await client.post(
            "https://api.guangyapan.com/userres/v1/get_share_access_token",
            json={"shareId": share_code, "code": receive_code},
            headers=headers,
        )
        if token_resp.status_code == 404:
            return False
        if not 200 <= token_resp.status_code < 300:
            raise TransferUncertain()
        t_json = token_resp.json()
        if t_json.get("code") not in (None, 0, 200):
            raise TransferRejected()
        t_data = t_json.get("data") or t_json
        share_token = str(t_data.get("accessToken") or t_data.get("access_token") or "")
        if not share_token:
            raise TransferRejected()

        target_file_ids = list(file_ids or [])
        if save_all and not target_file_ids:
            reader = GuangyaShareReader(client, transport=self._transport)
            root_nodes = await reader.browse(
                share_code=share_code,
                receive_code=receive_code,
                parent_id="0",
            )
            target_file_ids = [self._mapper.from_numeric_id(n.file_id) for n in root_nodes]
            if not target_file_ids:
                return True

        req_body: dict[str, Any] = {
            "accessToken": share_token,
            "fileIds": target_file_ids,
            "parentId": "" if raw_cid == "0" else raw_cid,
        }
        if receive_code:
            req_body["shareCode"] = receive_code

        resp = await client.post(
            "https://api.guangyapan.com/userres/v1/restore_share",
            json=req_body,
            headers=headers,
        )
        if resp.status_code == 404:
            return False
        if not 200 <= resp.status_code < 300:
            raise TransferUncertain()

        body = resp.json()
        code = body.get("code")
        err_msg = str(body.get("msg") or body.get("message") or "")
        if code not in (0, 200, None):
            if code in (4100024, 23001) or "已保存" in err_msg or "already" in err_msg.lower() or "重复" in err_msg:
                raise TransferAlreadyReceived()
            raise TransferRejected()

        data = body.get("data") if isinstance(body.get("data"), dict) else body
        task_id = str(data.get("taskId") or data.get("id") or "")
        if not task_id:
            return True

        await _poll_restore_task(client, headers, task_id)
        return True

    async def transfer_file(
        self,
        *,
        share_code: str,
        receive_code: str,
        file_id: str,
        directory_id: str,
    ) -> None:
        raw_cid = self._mapper.from_numeric_id(directory_id)
        raw_fid = self._mapper.from_numeric_id(file_id)
        async with self as owner:
            assert owner._client is not None
            try:
                handled = await self._try_restore_share(
                    owner._client,
                    share_code=share_code,
                    receive_code=receive_code,
                    file_ids=[raw_fid],
                    save_all=False,
                    raw_cid=raw_cid,
                )
                if handled:
                    return

                headers = {
                    "X-Client-Id": CLIENT_ID,
                    "Authorization": f"Bearer {self._token}",
                    "User-Agent": DEFAULT_USER_AGENT,
                }
                resp = await owner._client.post(
                    "https://api.guangyapan.com/nd.bizuserres.s/v1/share/save_share_file",
                    json={
                        "shareId": share_code,
                        "accessCode": receive_code,
                        "fileIds": [raw_fid],
                        "toDirId": raw_cid,
                    },
                    headers=headers,
                )
                if not 200 <= resp.status_code < 300:
                    raise TransferUncertain()
                body = resp.json()
                code = body.get("code")
                if code in (4100024, 23001) or "已保存" in str(body):
                    raise TransferAlreadyReceived()
                if code not in (0, 200, None):
                    raise TransferRejected()
            except (TransferRejected, TransferAlreadyReceived, TransferUncertain):
                raise
            except Exception:
                raise TransferUncertain() from None

    async def transfer_directory(self, *, share_code, receive_code, file_id, directory_id) -> None:
        # The platform saves a directory by its original item ID, including its subtree.
        await self.transfer_file(share_code=share_code, receive_code=receive_code,
                                 file_id=file_id, directory_id=directory_id)

    async def transfer_share(
        self,
        *,
        share_code: str,
        receive_code: str,
        directory_id: str,
    ) -> None:
        raw_cid = self._mapper.from_numeric_id(directory_id)
        async with self as owner:
            assert owner._client is not None
            try:
                handled = await self._try_restore_share(
                    owner._client,
                    share_code=share_code,
                    receive_code=receive_code,
                    file_ids=None,
                    save_all=True,
                    raw_cid=raw_cid,
                )
                if handled:
                    return

                headers = {
                    "X-Client-Id": CLIENT_ID,
                    "Authorization": f"Bearer {self._token}",
                    "User-Agent": DEFAULT_USER_AGENT,
                }
                resp = await owner._client.post(
                    "https://api.guangyapan.com/nd.bizuserres.s/v1/share/save_share_file",
                    json={
                        "shareId": share_code,
                        "accessCode": receive_code,
                        "saveAll": True,
                        "toDirId": raw_cid,
                    },
                    headers=headers,
                )
                if not 200 <= resp.status_code < 300:
                    raise TransferUncertain()
                body = resp.json()
                code = body.get("code")
                if code in (4100024, 23001) or "已保存" in str(body):
                    raise TransferAlreadyReceived()
                if code not in (0, 200, None):
                    raise TransferRejected()
            except (TransferRejected, TransferAlreadyReceived, TransferUncertain):
                raise
            except Exception:
                raise TransferUncertain() from None


async def _fetch_res_download_data(
    client: httpx.AsyncClient,
    token: str,
    raw_fid: str,
    ua: str,
) -> tuple[dict[str, Any] | None, int | None, str]:
    """Call /userres/v1/get_res_download_url; returns (data, code, msg)."""
    resp = await client.post(
        "https://api.guangyapan.com/userres/v1/get_res_download_url",
        json={"fileId": raw_fid},
        headers=_modern_headers(token, ua),
    )
    if resp.status_code == 404:
        return None, 404, "Not Found"
    resp.raise_for_status()
    body = resp.json()
    code = body.get("code")
    msg = str(body.get("msg") or "")
    if code not in (None, 0, 200):
        return None, code if isinstance(code, int) else -1, msg
    data = body.get("data")
    return (data if isinstance(data, dict) else {}), 0, msg


class GuangyaFileResourceAdapter(GuangyaReadAdapter):
    """Adapter for obtaining direct playback/download URLs for owned files."""

    async def resolve(
        self,
        *,
        parent_id: str,
        file_id: str,
        user_agent: str | None = None,
    ) -> FileResource:
        raw_fid = self._mapper.from_numeric_id(file_id)
        ua = playback_user_agent(user_agent) if user_agent else DEFAULT_USER_AGENT
        async with self as owner:
            assert owner._client is not None
            data, code, msg = await _fetch_res_download_data(owner._client, self._token, raw_fid, ua)
            if code == 404:
                old_headers = {
                    "X-Client-Id": CLIENT_ID,
                    "Authorization": f"Bearer {self._token}",
                    "User-Agent": ua,
                }
                resp = await owner._client.post(
                    "https://api.guangyapan.com/nd.bizuserres.s/v1/get_res_download_url",
                    json={"fileId": raw_fid},
                    headers=old_headers,
                )
                resp.raise_for_status()
                old_body = resp.json()
                old_code = old_body.get("code")
                if old_code not in (None, 0, 200):
                    raise AppError(f"光鸭直链获取失败: {old_body.get('msg') or old_code}", 502, "ExternalServiceError")
                data = old_body.get("data") or {}
            elif code != 0 or data is None:
                raise AppError(f"光鸭直链获取失败: {msg or code}", 502, "ExternalServiceError")

            url = data.get("signedURL") or data.get("downloadUrl") or data.get("url")
            if not url or not isinstance(url, str) or not url.startswith("https://"):
                raise AppError("光鸭返回的直链无效", 502, "ExternalServiceError")

            raw_name = data.get("fileName")
            raw_size = data.get("fileSize") if "fileSize" in data else data.get("size")
            if not raw_name or raw_size is None:
                try:
                    det_resp = await owner._client.post(
                        "https://api.guangyapan.com/userres/v1/file/get_file_detail",
                        json={"fileId": raw_fid},
                        headers=_modern_headers(self._token, ua),
                    )
                    if 200 <= det_resp.status_code < 300:
                        det_body = det_resp.json()
                        if det_body.get("code") in (None, 0, 200):
                            det_data = det_body.get("data") or {}
                            finfo = det_data.get("fileInfo") or det_data
                            if not raw_name:
                                raw_name = finfo.get("fileName") or finfo.get("name")
                            if raw_size is None:
                                raw_size = finfo.get("fileSize") if "fileSize" in finfo else finfo.get("size")
                except Exception:
                    pass
            if not raw_name or raw_size is None:
                cached = GuangyaReadAdapter._node_info_cache.get(file_id)
                if cached:
                    if not raw_name:
                        raw_name = cached.get("name")
                    if raw_size is None:
                        raw_size = cached.get("size_bytes")
            if not raw_name:
                meta = self._mapper.get_meta(file_id)
                if meta:
                    raw_name = meta.get("name")

            name = _clean_text(raw_name or "file") or "file"
            size = int(raw_size or 0)
            exp = _parse_expire_at(data.get("expireAt"))

            return FileResource(
                file_id=file_id,
                parent_id=parent_id,
                name=name,
                size_bytes=size,
                url=url,
                headers={"User-Agent": ua},
                expires_at=exp,
            )


async def _list_modern_items(
    client: httpx.AsyncClient,
    token: str,
    raw_parent_id: str,
    ua: str,
) -> list[dict[str, Any]]:
    items_all: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    page = 0
    page_size = 100
    headers = _modern_headers(token, ua)
    for _ in range(GUANGYA_MAX_PAGES):
        resp = await client.post(
            "https://api.guangyapan.com/userres/v1/file/get_file_list",
            json={"parentId": raw_parent_id, "page": page, "pageSize": page_size},
            headers=headers,
        )
        _raise_for_guangya_http_status(resp)
        body = _raise_for_guangya_body(resp.json())
        data = body.get("data") or {}
        items = data.get("list") or data.get("items") or []
        total = data.get("total")
        page_new = 0
        for it in items:
            raw_id = str(it.get("fileId") or it.get("id") or "")
            if raw_id:
                if raw_id in seen_ids:
                    continue
                seen_ids.add(raw_id)
            page_new += 1
            items_all.append(it)
        if items and page_new == 0:
            raise AppError("光鸭目录分页返回重复数据，已中止读取", 502, "ExternalServiceError")
        if not items or len(items) < page_size or (isinstance(total, int) and not isinstance(total, bool) and len(items_all) >= total):
            break
        page += 1
    else:
        raise AppError("光鸭目录分页超过上限，已中止读取", 502, "ExternalServiceError")
    return items_all


async def _ensure_share_cache_dir(
    client: httpx.AsyncClient,
    token: str,
    token_key: str,
    ua: str,
) -> str:
    cached_dir = _SHARE_CACHE_DIR_BY_TOKEN.get(token_key)
    if cached_dir:
        try:
            det_resp = await client.post(
                "https://api.guangyapan.com/userres/v1/file/get_file_detail",
                json={"fileId": cached_dir},
                headers=_modern_headers(token, ua),
            )
            if 200 <= det_resp.status_code < 300:
                det_body = det_resp.json()
                det_data = det_body.get("data") or {}
                finfo = det_data.get("fileInfo") or det_data
                if (
                    det_body.get("code") in (None, 0, 200)
                    and _clean_text(finfo.get("fileName") or finfo.get("name") or "") == SHARE_PLAYBACK_CACHE_DIR_NAME
                ):
                    return cached_dir
        except Exception:
            pass
        _SHARE_CACHE_DIR_BY_TOKEN.pop(token_key, None)

    root_items = await _list_modern_items(client, token, "", ua)
    for it in root_items:
        if (
            it.get("resType") == 2 or it.get("isDir") is True or it.get("type") in ("dir", 2)
        ) and _clean_text(it.get("fileName") or it.get("name") or "") == SHARE_PLAYBACK_CACHE_DIR_NAME:
            dir_id = str(it.get("fileId") or it.get("id") or "")
            if dir_id:
                _SHARE_CACHE_DIR_BY_TOKEN[token_key] = dir_id
                return dir_id

    c_resp = await client.post(
        "https://api.guangyapan.com/userres/v1/file/create_dir",
        json={"parentId": "", "dirName": SHARE_PLAYBACK_CACHE_DIR_NAME, "failIfNameExist": False},
        headers=_modern_headers(token, ua),
    )
    c_resp.raise_for_status()
    c_body = c_resp.json()
    c_data = c_body.get("data") if isinstance(c_body.get("data"), dict) else {}
    dir_id = str(c_data.get("fileId") or "")
    if not dir_id or c_body.get("code") == 159:
        root_items = await _list_modern_items(client, token, "", ua)
        for it in root_items:
            if (
                it.get("resType") == 2 or it.get("isDir") is True or it.get("type") in ("dir", 2)
            ) and _clean_text(it.get("fileName") or it.get("name") or "") == SHARE_PLAYBACK_CACHE_DIR_NAME:
                dir_id = str(it.get("fileId") or it.get("id") or "")
                if dir_id:
                    break
    if not dir_id:
        raise AppError("无法创建光鸭播放缓存目录", 502, "ExternalServiceError")
    _SHARE_CACHE_DIR_BY_TOKEN[token_key] = dir_id
    return dir_id


def _match_cached_file_id(
    items: list[dict[str, Any]],
    *,
    gcid: str,
    clean_name: str,
    target_size: int | None,
    before_ids: set[str] | None = None,
) -> str:
    if gcid:
        for it in items:
            if it.get("resType") == 2 or it.get("isDir") is True:
                continue
            fid = str(it.get("fileId") or it.get("id") or "")
            it_gcid = str(it.get("gcid") or GuangyaReadAdapter._file_gcid_cache.get(fid) or "")
            if it_gcid and it_gcid == gcid:
                return fid
    if clean_name and target_size is not None:
        for it in items:
            if it.get("resType") == 2 or it.get("isDir") is True:
                continue
            fid = str(it.get("fileId") or it.get("id") or "")
            it_gcid = str(it.get("gcid") or GuangyaReadAdapter._file_gcid_cache.get(fid) or "")
            if gcid and it_gcid and it_gcid != gcid:
                continue
            it_name = _clean_text(it.get("fileName") or it.get("name") or "")
            it_size = int(it.get("fileSize") or it.get("size") or -1)
            if it_name == clean_name and it_size == target_size:
                return fid
    if before_ids is not None:
        for it in items:
            if it.get("resType") == 2 or it.get("isDir") is True:
                continue
            fid = str(it.get("fileId") or it.get("id") or "")
            if fid and fid not in before_ids:
                it_size = int(it.get("fileSize") or it.get("size") or -1)
                if target_size is None or it_size == target_size:
                    return fid
    return ""


async def _stage_and_resolve_share_file(
    client: httpx.AsyncClient,
    *,
    token: str,
    ua: str,
    share_token: str,
    share_code: str,
    receive_code: str,
    raw_fid: str,
    raw_name: str | None,
    raw_size: int | None,
    gcid: str,
) -> dict[str, Any]:
    token_key = sha256(token.encode("utf-8")).hexdigest()[:16]
    cache_key = (token_key, share_code, raw_fid)
    staged_fid = _SHARE_STAGED_FID_CACHE.get(cache_key)
    if staged_fid:
        data, code, _msg = await _fetch_res_download_data(client, token, staged_fid, ua)
        if code == 0 and data and isinstance(data.get("signedURL") or data.get("downloadUrl") or data.get("url"), str):
            return data
        _SHARE_STAGED_FID_CACHE.pop(cache_key, None)

    cache_dir_id = await _ensure_share_cache_dir(client, token, token_key, ua)
    clean_name = _clean_text(raw_name or "")
    target_size = int(raw_size) if raw_size is not None else None
    existing_items = await _list_modern_items(client, token, cache_dir_id, ua)
    matched_fid = _match_cached_file_id(
        existing_items,
        gcid=gcid,
        clean_name=clean_name,
        target_size=target_size,
    )
    if matched_fid:
        data, code, _msg = await _fetch_res_download_data(client, token, matched_fid, ua)
        if code == 0 and data and isinstance(data.get("signedURL") or data.get("downloadUrl") or data.get("url"), str):
            _SHARE_STAGED_FID_CACHE[cache_key] = matched_fid
            return data

    before_ids = {
        str(it.get("fileId") or it.get("id") or "")
        for it in existing_items
        if it.get("fileId") or it.get("id")
    }
    headers = _modern_headers(token, ua)
    req_body: dict[str, Any] = {
        "accessToken": share_token,
        "fileIds": [raw_fid],
        "parentId": cache_dir_id,
    }
    if receive_code:
        req_body["shareCode"] = receive_code

    r_resp = await client.post(
        "https://api.guangyapan.com/userres/v1/restore_share",
        json=req_body,
        headers=headers,
    )
    r_resp.raise_for_status()
    r_body = r_resp.json()
    r_code = r_body.get("code")
    r_msg = str(r_body.get("msg") or "")
    already_saved = r_code in (4100024, 23001) or "已保存" in r_msg or "already" in r_msg.lower()
    if r_code not in (None, 0, 200) and not already_saved:
        raise AppError(f"光鸭分享缓存转存失败: {r_msg or r_code}", 502, "ExternalServiceError")

    if not already_saved:
        r_data = r_body.get("data") if isinstance(r_body.get("data"), dict) else {}
        task_id = str(r_data.get("taskId") or r_data.get("id") or "")
        if task_id:
            try:
                await _poll_restore_task(client, headers, task_id)
            except TransferAlreadyReceived:
                pass
            except (TransferRejected, TransferUncertain):
                raise AppError("光鸭分享缓存转存任务失败", 502, "ExternalServiceError") from None

    after_items = await _list_modern_items(client, token, cache_dir_id, ua)
    staged_fid = _match_cached_file_id(
        after_items,
        gcid=gcid,
        clean_name=clean_name,
        target_size=target_size,
        before_ids=before_ids,
    )
    if not staged_fid:
        raise AppError("未在光鸭播放缓存目录找到已转存文件", 502, "ExternalServiceError")

    data, code, msg = await _fetch_res_download_data(client, token, staged_fid, ua)
    if code != 0 or data is None:
        raise AppError(f"光鸭直链获取失败: {msg or code}", 502, "ExternalServiceError")
    _SHARE_STAGED_FID_CACHE[cache_key] = staged_fid
    return data


async def _resolve_guangya_share_resource(
    client: httpx.AsyncClient | None,
    *,
    parent_id: str,
    file_id: str,
    share_code: str,
    receive_code: str,
    credential: str,
    user_agent: str | None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> tuple[FileResource, int]:
    token, _ = parse_and_normalize_guangya_cookie(credential)
    raw_fid = global_numeric_mapper.from_numeric_id(file_id)
    ua = playback_user_agent(user_agent) if user_agent else DEFAULT_USER_AGENT
    owner = _ClientOwner(client, transport=transport)
    async with owner:
        assert owner._client is not None
        use_fallback = True
        data: dict[str, Any] | None = None
        raw_name: str | None = None
        raw_size: int | None = None
        gcid = GuangyaShareReader._share_gcid_cache.get(raw_fid, "")

        if share_code:
            token_resp = await owner._client.post(
                "https://api.guangyapan.com/userres/v1/get_share_access_token",
                json={"shareId": share_code, "code": receive_code},
                headers=_modern_headers(token, ua),
            )
            if token_resp.status_code != 404:
                use_fallback = False
                token_resp.raise_for_status()
                t_json = token_resp.json()
                if t_json.get("code") not in (None, 0, 200):
                    raise AppError(str(t_json.get("msg") or "获取光鸭分享令牌失败"), 502, "ExternalServiceError")
                t_data = t_json.get("data") or t_json
                share_token = str(t_data.get("accessToken") or t_data.get("access_token") or "")
                if not share_token:
                    raise AppError("获取光鸭分享令牌失败", 502, "ExternalServiceError")

                try:
                    dl_resp = await owner._client.post(
                        "https://api.guangyapan.com/userres/v1/get_share_download_url",
                        json={"accessToken": share_token, "fileId": raw_fid},
                        headers=_modern_headers(token, ua),
                    )
                    if 200 <= dl_resp.status_code < 300:
                        dl_body = dl_resp.json()
                        if dl_body.get("code") in (None, 0, 200):
                            dl_data = dl_body.get("data") if isinstance(dl_body.get("data"), dict) else {}
                            candidate_url = dl_data.get("signedURL") or dl_data.get("downloadUrl") or dl_data.get("url")
                            if isinstance(candidate_url, str) and candidate_url.startswith("https://"):
                                data = dl_data
                            raw_name = dl_data.get("fileName") or raw_name
                            if "fileSize" in dl_data or "size" in dl_data:
                                raw_size = int(dl_data.get("fileSize") or dl_data.get("size") or 0)
                except Exception:
                    pass

                if data is None or not raw_name or raw_size is None:
                    try:
                        det_resp = await owner._client.post(
                            "https://api.guangyapan.com/userres/v1/get_share_file_detail",
                            json={"accessToken": share_token, "fileId": raw_fid},
                            headers=_modern_headers(token, ua),
                        )
                        if 200 <= det_resp.status_code < 300:
                            det_body = det_resp.json()
                            if det_body.get("code") in (None, 0, 200):
                                det_data = det_body.get("data") or {}
                                finfo = det_data.get("fileInfo") or det_data
                                raw_name = raw_name or finfo.get("fileName") or finfo.get("name")
                                if raw_size is None and ("fileSize" in finfo or "size" in finfo):
                                    raw_size = int(finfo.get("fileSize") or finfo.get("size") or 0)
                                finfo_gcid = finfo.get("gcid")
                                if isinstance(finfo_gcid, str) and finfo_gcid:
                                    gcid = finfo_gcid
                                    GuangyaShareReader._share_gcid_cache[raw_fid] = finfo_gcid
                    except Exception:
                        pass

                    if not raw_name or raw_size is None:
                        cached_s = GuangyaShareReader._share_node_cache.get(file_id)
                        if cached_s:
                            raw_name = raw_name or cached_s.get("name")
                            if raw_size is None:
                                raw_size = cached_s.get("size_bytes")
                            gcid = gcid or str(cached_s.get("gcid") or "")

                if data is None:
                    owned_data, owned_code, _ = await _fetch_res_download_data(owner._client, token, raw_fid, ua)
                    if (
                        owned_code == 0
                        and owned_data
                        and isinstance(
                            owned_data.get("signedURL") or owned_data.get("downloadUrl") or owned_data.get("url"),
                            str,
                        )
                    ):
                        data = owned_data

                if data is None:
                    data = await _stage_and_resolve_share_file(
                        owner._client,
                        token=token,
                        ua=ua,
                        share_token=share_token,
                        share_code=share_code,
                        receive_code=receive_code,
                        raw_fid=raw_fid,
                        raw_name=raw_name,
                        raw_size=raw_size,
                        gcid=gcid,
                    )

        if use_fallback:
            headers = {
                "X-Client-Id": CLIENT_ID,
                "Authorization": f"Bearer {token}",
                "User-Agent": ua,
            }
            body_old: dict[str, Any] = {"fileId": raw_fid}
            if share_code:
                body_old["shareId"] = share_code
            if receive_code:
                body_old["accessCode"] = receive_code
            resp = await owner._client.post(
                "https://api.guangyapan.com/nd.bizuserres.s/v1/get_res_download_url",
                json=body_old,
                headers=headers,
            )
            resp.raise_for_status()
            data = resp.json().get("data") or {}

        assert data is not None
        url = data.get("signedURL") or data.get("downloadUrl") or data.get("url")
        if not url or not isinstance(url, str) or not url.startswith("https://"):
            raise AppError("光鸭返回的直链无效", 502, "ExternalServiceError")
        if not raw_name:
            raw_name = data.get("fileName")
        if raw_size is None:
            raw_size = data.get("fileSize") if "fileSize" in data else data.get("size")
        name = _clean_text(raw_name or "file") or "file"
        size = int(raw_size or 0)
        exp = _parse_expire_at(data.get("expireAt"))
        resolved_at = int(time.time())
        return FileResource(
            file_id=file_id,
            parent_id=parent_id,
            name=name,
            size_bytes=size,
            url=url,
            headers={"User-Agent": ua},
            expires_at=exp,
        ), resolved_at


class GuangyaSharePlaybackAdapter(_ClientOwner):
    """Adapter for resolving playback resource using fixed Guangya account."""

    async def resolve(self, *, context):
        try:
            context = rebuild_share_playback_context(context)
            user_agent = context.user_agent.get_secret_value() if context.user_agent is not None else DEFAULT_USER_AGENT
            snapshot = context.snapshot
            target = snapshot.target
            reference = target.reference
            if (
                target.playback_mode_key != "guangya.share.account.pc"
                or target.credential_mode != "account"
                or reference.platform != "guangya"
                or snapshot.share_reader_key != "guangya.share"
                or context.credential is None
            ):
                raise AppError("光鸭分享播放上下文无效", 400, "ValidationError")
            resource, resolved_at = await _resolve_guangya_share_resource(
                self._client,
                parent_id=reference.parent_id,
                file_id=reference.file_id,
                share_code=context.share_code.get_secret_value(),
                receive_code=context.receive_code.get_secret_value(),
                credential=context.credential.get_secret_value(),
                user_agent=user_agent,
                transport=self._transport,
            )
            return SharePlaybackResolution(snapshot=snapshot, resource=resource, resolved_at=resolved_at)
        except AppError:
            raise
        except (TimeoutError, httpx.TimeoutException):
            raise AppError("光鸭分享播放解析超时，请稍后重试", 504, "ExternalServiceError") from None
        except Exception:
            raise AppError("光鸭分享播放解析失败", 502, "ExternalServiceError") from None


class GuangyaCurrentSharePlaybackAdapter(_ClientOwner):
    """Adapter for resolving registered share playback with current Guangya credential."""

    async def resolve(self, *, context):
        try:
            context = _rebuild(context, RegisteredSharePlaybackContext)
            if (
                context.mode_key != "guangya.share.current.pc"
                or context.reader_key != "guangya.share"
                or context.reference.platform != "guangya"
            ):
                raise ValueError("Invalid Guangya registered share context")
            user_agent = context.user_agent.get_secret_value()
            resource, resolved_at = await _resolve_guangya_share_resource(
                self._client,
                parent_id=context.reference.parent_id,
                file_id=context.reference.file_id,
                share_code=context.share_code.get_secret_value(),
                receive_code=context.receive_code.get_secret_value(),
                credential=context.credential.get_secret_value(),
                user_agent=user_agent,
                transport=self._transport,
            )
            return RegisteredShareResolution(
                reference=context.reference,
                request_id=context.request_id,
                resource=resource,
                resolved_at=resolved_at,
            )
        except AppError:
            raise
        except (TimeoutError, httpx.TimeoutException):
            raise AppError("光鸭分享播放解析超时，请稍后重试", 504, "ExternalServiceError") from None
        except Exception:
            raise AppError("光鸭分享播放解析失败", 502, "ExternalServiceError") from None


# ---------------------------------------------------------------------------
# Guangya cloud share CRUD adapter
# ---------------------------------------------------------------------------

GUANGYA_SHARE_LIST_ENDPOINT = "https://api.guangyapan.com/nd.bizuserres.s/v1/get_share_list"
GUANGYA_SHARE_CREATE_ENDPOINT = "https://api.guangyapan.com/nd.bizuserres.s/v1/share_file"
GUANGYA_SHARE_UPDATE_ENDPOINT = "https://api.guangyapan.com/nd.bizuserres.s/v1/update_share"
GUANGYA_SHARE_DELETE_ENDPOINT = "https://api.guangyapan.com/nd.bizuserres.s/v1/delete_share"

_GUANGYA_SHARE_CODE_RE = re.compile(r"^[A-Za-z0-9_-]{2,128}$")
_GUANGYA_CLOUD_SHARE_VALID_DURATIONS = frozenset({1, 7, -1})
_GUANGYA_CLOUD_SHARE_RECEIVE_CODE_RE = re.compile(r"^[A-Za-z0-9]{4}$")


def _validate_guangya_share_duration(duration: object) -> int | None:
    if duration is None:
        return None
    if type(duration) is not int or duration not in _GUANGYA_CLOUD_SHARE_VALID_DURATIONS:
        raise AppError("分享有效期仅支持 1 天、7 天或长期（-1）", 400, "ValidationError")
    return duration


def _validate_guangya_receive_code(receive_code: object) -> str | None:
    if receive_code is None or receive_code == "":
        return None
    if not isinstance(receive_code, str) or not _GUANGYA_CLOUD_SHARE_RECEIVE_CODE_RE.fullmatch(receive_code):
        raise AppError("提取码须为 4 位字母或数字", 400, "ValidationError")
    return receive_code


def _guangya_share_to_int(value: Any, default: int = 0) -> int:
    try:
        if isinstance(value, bool) or value is None:
            return default
        return max(0, int(value))
    except (ValueError, TypeError):
        return default


def _check_guangya_json(resp: httpx.Response, fallback_msg: str) -> dict[str, Any]:
    _raise_for_guangya_http_status(resp)
    body = resp.json() if resp.content else {}
    if not isinstance(body, dict):
        raise AppError(fallback_msg, 502, "ExternalServiceError")
    code = body.get("code")
    if code not in (None, 0, 200):
        msg = str(body.get("msg") or body.get("message") or "").strip()
        raise AppError(msg or fallback_msg, 502, "ExternalServiceError")
    return body


def _canonical_guangya_share_url(raw_url: Any, share_code: str) -> str:
    text = str(raw_url or "").strip()
    if text.startswith("http://") or text.startswith("https://"):
        return text
    return f"https://www.guangyapan.com/s/{share_code}"


class GuangyaCloudShareAdapter(_ClientOwner):
    """Provider adapter for Guangya cloud share CRUD on an authenticated Guangya account."""

    def __init__(self, cookie: str, client: httpx.AsyncClient | None = None):
        token = _extract_access_token(cookie or "")
        if not token or len(token) < 8:
            raise AppError("光鸭凭证无效", 400, "ConfigurationError")
        self._token = token
        super().__init__(client)

    async def list_shares(self, *, offset: int = 0, limit: int = 20) -> dict[str, Any]:
        if type(offset) is not int or not 0 <= offset <= 100_000:
            raise AppError("分页偏移量无效", 400, "ValidationError")
        if type(limit) is not int or not 1 <= limit <= 100:
            raise AppError("每页条数须为 1–100", 400, "ValidationError")

        page = offset // limit
        try:
            async with asyncio.timeout(REQUEST_TIMEOUT_SECONDS), self as owner:
                assert owner._client is not None
                resp = await owner._client.post(
                    GUANGYA_SHARE_LIST_ENDPOINT,
                    json={
                        "page": page,
                        "pageSize": limit,
                        "orderType": 1,
                        "sortType": 1,
                    },
                    headers=_modern_headers(self._token),
                )
        except AppError:
            raise
        except (httpx.HTTPError, ValueError, TimeoutError):
            raise AppError("读取光鸭云端分享列表失败，请稍后重试", 502, "ExternalServiceError") from None

        body = _check_guangya_json(resp, "读取光鸭云端分享列表失败，请稍后重试")
        data = body.get("data") if isinstance(body.get("data"), dict) else {}
        raw_list = data.get("list") or data.get("items") or []
        if not isinstance(raw_list, list):
            raise AppError("光鸭云端分享列表响应格式无效", 502, "ExternalServiceError")

        items: list[dict[str, Any]] = []
        for raw in raw_list:
            if not isinstance(raw, dict):
                continue
            share_id = str(raw.get("id") or raw.get("shareId") or raw.get("shareCode") or "").strip()
            if not share_id:
                continue
            receive_code = str(raw.get("code") or raw.get("extractCode") or "").strip()
            title = _clean_text(str(raw.get("title") or raw.get("name") or "未命名分享")) or "未命名分享"
            raw_dur = raw.get("validateDuration")
            if raw_dur in (None, 0, -1):
                expire_duration = -1
            else:
                dur_int = _guangya_share_to_int(raw_dur, default=0)
                expire_duration = -1 if dur_int == 0 else (dur_int // 86400 if dur_int > 365 else dur_int)
            raw_ct = _guangya_share_to_int(raw.get("createTime") or raw.get("ctime"), default=0)
            create_time = raw_ct // 1000 if raw_ct > 10_000_000_000 else raw_ct
            receive_count = _guangya_share_to_int(raw.get("restoreCount") or raw.get("viewCount") or 0, default=0)
            items.append({
                "share_code": share_id,
                "share_title": title,
                "share_url": _canonical_guangya_share_url(raw.get("shareUrl") or raw.get("url"), share_id),
                "receive_code": receive_code,
                "expire_duration": expire_duration,
                "share_state": _guangya_share_to_int(raw.get("status"), default=1),
                "create_time": create_time,
                "receive_count": receive_count,
            })

        total = _guangya_share_to_int(data.get("total") or data.get("count"), default=len(items))
        if total < len(items):
            total = len(items)
        return {
            "items": items,
            "total": total,
            "offset": offset,
            "limit": limit,
        }

    async def create_share(
        self,
        *,
        file_ids: list[str],
        duration: int | None = None,
        receive_code: str | None = None,
    ) -> dict[str, Any]:
        if not isinstance(file_ids, list) or not 1 <= len(file_ids) <= 100:
            raise AppError("请选择 1–100 个网盘文件或目录进行分享", 400, "ValidationError")
        _validate_guangya_share_duration(duration)
        checked_code = _validate_guangya_receive_code(receive_code)
        mapper = global_numeric_mapper
        raw_fids = [mapper.from_numeric_id(fid.strip()) for fid in file_ids]
        first_meta = mapper.get_meta(file_ids[0].strip()) or {}
        title = _clean_text(str(first_meta.get("name") or "光鸭分享")) or "光鸭分享"
        validate_dur = 0 if (duration is None or duration == -1) else int(duration)

        try:
            async with asyncio.timeout(REQUEST_TIMEOUT_SECONDS), self as owner:
                assert owner._client is not None
                resp = await owner._client.post(
                    GUANGYA_SHARE_CREATE_ENDPOINT,
                    json={
                        "fileIds": raw_fids,
                        "title": title,
                        "validateDuration": validate_dur,
                        "shareType": 1,
                        "code": checked_code or "",
                        "autoFillCode": bool(checked_code),
                        "trafficLimit": "0",
                        "maxRestoreCount": 0,
                        "downloadType": 1,
                    },
                    headers=_modern_headers(self._token),
                )
        except AppError:
            raise
        except (httpx.HTTPError, ValueError, TimeoutError):
            raise AppError("创建光鸭云端分享失败，请稍后重试", 502, "ExternalServiceError") from None

        body = _check_guangya_json(resp, "创建光鸭云端分享失败，请稍后重试")
        data = body.get("data") if isinstance(body.get("data"), dict) else body
        share_id = str(data.get("id") or data.get("shareId") or data.get("shareCode") or "").strip()
        if not share_id:
            raise AppError("光鸭分享创建未返回分享标识", 502, "ExternalServiceError")
        share_url = _canonical_guangya_share_url(data.get("shareUrl") or data.get("url"), share_id)
        code = str(data.get("code") or checked_code or "").strip()
        return {
            "share_code": share_id,
            "share_url": share_url,
            "receive_code": code,
            "share_title": _clean_text(str(data.get("title") or title)) or title,
        }

    async def update_share(
        self,
        share_code: str,
        *,
        duration: int | None = None,
        receive_code: str | None = None,
        auto_fill_recv_code: bool | None = None,
    ) -> dict[str, Any]:
        code = (share_code or "").strip()
        if not _GUANGYA_SHARE_CODE_RE.fullmatch(code):
            raise AppError("光鸭分享码无效", 400, "ValidationError")
        checked_duration = _validate_guangya_share_duration(duration)
        checked_code = _validate_guangya_receive_code(receive_code)
        validate_dur = 0 if (checked_duration is None or checked_duration == -1) else int(checked_duration) * 86400
        try:
            async with asyncio.timeout(REQUEST_TIMEOUT_SECONDS), self as owner:
                assert owner._client is not None
                resp = await owner._client.post(
                    GUANGYA_SHARE_UPDATE_ENDPOINT,
                    json={
                        "id": code,
                        "title": "光鸭分享",
                        "validateDuration": validate_dur,
                        "shareType": 1,
                        "code": checked_code or "",
                        "autoFillCode": bool(auto_fill_recv_code) if auto_fill_recv_code is not None else bool(checked_code),
                        "trafficLimit": "0",
                        "maxRestoreCount": 0,
                        "downloadType": 1,
                    },
                    headers=_modern_headers(self._token),
                )
        except AppError:
            raise
        except (httpx.HTTPError, ValueError, TimeoutError):
            raise AppError("更新光鸭云端分享失败，请稍后重试", 502, "ExternalServiceError") from None

        _check_guangya_json(resp, "更新光鸭云端分享失败，请稍后重试")
        return {
            "share_code": code,
            "duration": checked_duration,
            "receive_code": checked_code or "",
        }

    async def cancel_share(self, share_code: str) -> dict[str, Any]:
        code = (share_code or "").strip()
        if not _GUANGYA_SHARE_CODE_RE.fullmatch(code):
            raise AppError("光鸭分享码无效", 400, "ValidationError")
        try:
            async with asyncio.timeout(REQUEST_TIMEOUT_SECONDS), self as owner:
                assert owner._client is not None
                resp = await owner._client.post(
                    GUANGYA_SHARE_DELETE_ENDPOINT,
                    json={"ids": [code]},
                    headers=_modern_headers(self._token),
                )
        except AppError:
            raise
        except (httpx.HTTPError, ValueError, TimeoutError):
            raise AppError("取消光鸭云端分享失败，请稍后重试", 502, "ExternalServiceError") from None

        _check_guangya_json(resp, "取消光鸭云端分享失败，请稍后重试")
        return {"share_code": code, "cancelled": True, "updated_at": int(time.time())}


# ---------------------------------------------------------------------------
# Plugin entrypoint
# ---------------------------------------------------------------------------

class GuangyaCompanionAdapter(GuangyaFileResourceAdapter):
    async def _download(self, resource, maximum):
        if type(maximum) is not int or not 0<maximum<=64*1024*1024:
            raise AppError('伴随文件大小限制无效',400)
        headers=dict(resource.headers)
        content=bytearray()
        owner=_ClientOwner(self._client,transport=self._transport)
        async with owner:
            async with owner._client.stream('GET',resource.url,headers=headers,follow_redirects=False) as response:
                if response.status_code!=200:raise AppError('伴随文件下载失败',502)
                async for chunk in response.aiter_bytes():
                    content.extend(chunk)
                    if len(content)>maximum:raise AppError('伴随文件超过大小限制',502)
        if not content:raise AppError('伴随文件为空',502)
        return bytes(content)

    async def read_owned(self, *, parent_id,file_id,maximum):
        resource=await self.resolve(parent_id=parent_id,file_id=file_id)
        return await self._download(resource,maximum)

    async def read_share(self, *, share_code,receive_code,parent_id,file_id,maximum):
        resource,_=await _resolve_guangya_share_resource(self._client,parent_id=parent_id,file_id=file_id,
            share_code=share_code,receive_code=receive_code,credential=self._token,user_agent=DEFAULT_USER_AGENT,transport=self._transport)
        return await self._download(resource,maximum)


class GuangyaPlugin:
    id = 'guangya'
    name = '光鸭网盘'
    kind = 'drive_adapter'
    version = '1.1.1'
    type_contract_version = 1
    sdk_version = 1
    content_types = ('video', 'anime', 'music', 'novel', 'book')
    resource_types = ('guangya',)
    capabilities = (
        'resource_actions',
        'drive_read',
        'drive_index',
        'drive_login',
        'link_recognition',
        'linked_share_read',
        'owned_file_resource',
    )
    config_fields = ()
    login_apps = GUANGYA_LOGIN_APPS
    share_playback_account_mode_key = 'guangya.share.account.pc'
    share_playback_current_mode_key = 'guangya.share.current.pc'

    def __init__(self, config=None):
        self.config = config or {}

    @staticmethod
    def recognize_share_link(url: str, access_codes: tuple[str, ...] = ()) -> RecognitionMatch | None:
        return GuangyaRecognitionProvider.recognize_share_link(url, access_codes)

    def resource_actions(self, resource):
        if resource.get('platform')=='guangya' and resource.get('resource_kind')=='share' and resource.get('plugin_id')==self.id:
            return [{'action':a,'drive_type':'guangya'} for a in ('transfer','organize')]
        return []

    def drive_adapters(self):
        return [{'key': 'guangya', 'name': self.name, 'plugin_id': self.id, 'root_id':'0'}]

    def drive_login_adapters(self):
        return [{'key': 'guangya', 'name': self.name, 'plugin_id': self.id, 'apps': list(self.login_apps)}]

    def read_adapter(self, cookie):
        return GuangyaReadAdapter(cookie)

    def index_read_adapter(self, cookie, read_budget):
        return GuangyaReadAdapter(cookie, read_budget=read_budget)

    def login_adapter(self):
        return GuangyaLoginAdapter()

    @staticmethod
    def share_read_adapter():
        return GuangyaShareReader()

    @staticmethod
    def share_scan_adapter(read_budget):
        return GuangyaShareReader(read_budget=read_budget)

    @staticmethod
    def share_playback_adapter():
        return GuangyaSharePlaybackAdapter()

    @staticmethod
    def registered_share_playback_adapter():
        return GuangyaCurrentSharePlaybackAdapter()

    @staticmethod
    def file_resource_adapter(cookie):
        return GuangyaFileResourceAdapter(cookie)

    @staticmethod
    def companion_adapter(cookie):
        return GuangyaCompanionAdapter(cookie)

    @staticmethod
    def transfer_capabilities():
        return ('file', 'directory', 'share')

    @staticmethod
    def transfer_adapter(cookie):
        return GuangyaTransferAdapter(cookie)

    @staticmethod
    def cloud_share_adapter(cookie):
        return GuangyaCloudShareAdapter(cookie)

    @staticmethod
    def parse_and_normalize_cookie(cookie):
        return parse_and_normalize_guangya_cookie(cookie)

    async def verify_cookie(self, cookie, *, transport=None):
        norm_cookie, uid = parse_and_normalize_guangya_cookie(cookie)
        return await verify_guangya_cookie_account(norm_cookie, uid, transport=transport)
