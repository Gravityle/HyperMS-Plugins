"""Self-contained Quark drive plugin package."""
from __future__ import annotations

import asyncio
import base64
from collections import OrderedDict, deque
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import formatdate
import hashlib
import io
import json
import mimetypes
import re
import secrets
import threading
import time
from typing import Any, Callable
import unicodedata
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit
import uuid
import xml.etree.ElementTree as ET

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
    ReadBudgetExceeded,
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

QUARK_LOGIN_APPS = frozenset({'web', 'android', 'ios'})
REQUEST_TIMEOUT_SECONDS = 30.0
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
QUARK_MAX_PAGES = 200
STOKEN_CACHE_TTL_SECONDS = 1800
STOKEN_CACHE_MAX_SIZE = 1024
QUARK_FID_CACHE_MAX_SIZE = 20000
DEFAULT_USER_AGENT = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"
QUARK_PC_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "quark-cloud-drive/2.5.20 Chrome/100.0.4896.160 Electron/18.3.5.4-b478491100 Safari/537.36 "
    "Channel/pckk_other_ch"
)
_VIDEO_SUFFIXES = frozenset({
    "mp4", "mkv", "avi", "mov", "wmv", "flv", "m4v", "ts", "m2ts",
    "webm", "mpg", "mpeg", "rmvb", "iso",
})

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


class QuarkRecognitionProvider:
    RULES = ShareRules(
        content_platform='quark',
        hosts=frozenset({'pan.quark.cn'}),
        path_pattern=r'/(?:s|share)/([A-Za-z0-9]+)/?',
        code_pattern=r'[A-Za-z0-9]{4,64}',
        code_key='pwd',
        allowed_query=frozenset({'pwd', 'password'}),
        canonical_scheme='https',
        canonical_host='pan.quark.cn',
        canonical_path='/s/{share_id}',
    )

    @staticmethod
    def recognize_share_link(url: str, access_codes: tuple[str, ...] = ()) -> RecognitionMatch | None:
        return _recognize_share(url, access_codes, QuarkRecognitionProvider.RULES)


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
# Quark drive, login, share, transfer and playback adapters
# ---------------------------------------------------------------------------

class QuarkLoginAdapter(_ClientOwner):
    """Quark QR code login adapter."""

    _st_cache: dict[str, str] = {}

    def __init__(
        self,
        client: httpx.AsyncClient | None = None,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        super().__init__(client, transport=transport)

    async def start(self, app: str = "web") -> dict:
        req_id = uuid.uuid4().hex
        url = f"https://uop.quark.cn/cas/ajax/getTokenForQrcodeLogin?client_id=532&v=1.2&request_id={req_id}"
        async with self as owner:
            assert owner._client is not None
            resp = await owner._client.get(url, headers={"User-Agent": DEFAULT_USER_AGENT})
            resp.raise_for_status()
            data = resp.json()
            data_dict = data if isinstance(data, dict) else {}
            inner_data = data_dict.get("data")
            inner_dict = inner_data if isinstance(inner_data, dict) else {}
            members = inner_dict.get("members")
            members_dict = members if isinstance(members, dict) else {}
            token = (
                members_dict.get("token")
                or inner_dict.get("token")
                or data_dict.get("token")
            )
            if not token or not isinstance(token, str):
                raise AppError("获取夸克二维码登录令牌失败", 502, "ExternalServiceError")
            qr_url = (
                f"https://su.quark.cn/4_eMHBJ?token={token}&client_id=532&ssb=weblogin"
                f"&uc_param_str=&uc_biz_str=S%3Acustom%7CC%3Atitlebar_hover_2"
            )
            qrcode_b64 = encode_qr_png_base64(qr_url)
            token_data = {"uid": token, "token": token, "request_id": req_id}
            return {
                "token_data": token_data,
                "qrcode": qrcode_b64,
            }

    async def poll(self, token_data: dict) -> str:
        token = token_data.get("token") or token_data.get("uid")
        req_id = token_data.get("request_id") or uuid.uuid4().hex
        if not token:
            raise AppError("夸克二维码参数无效", 400, "ValidationError")
        url = (
            f"https://uop.quark.cn/cas/ajax/getServiceTicketByQrcodeToken"
            f"?client_id=532&v=1.2&token={token}&request_id={req_id}"
        )
        async with self as owner:
            assert owner._client is not None
            resp = await owner._client.get(url, headers={"User-Agent": DEFAULT_USER_AGENT})
            resp.raise_for_status()
            res_data = resp.json()
            status = res_data.get("status")
            if status is None:
                status = res_data.get("code")

            if status == 2000000:
                res_dict = res_data if isinstance(res_data, dict) else {}
                inner_data = res_dict.get("data")
                inner_dict = inner_data if isinstance(inner_data, dict) else {}
                members = inner_dict.get("members")
                members_dict = members if isinstance(members, dict) else {}
                st = (
                    members_dict.get("service_ticket")
                    or inner_dict.get("service_ticket")
                    or res_dict.get("service_ticket")
                )
                if st:
                    QuarkLoginAdapter._st_cache[token] = str(st)
                return "confirmed"
            if status == 50004002:
                return "scanned"
            if status in (50004004, 50004005):
                return "expired"
            if status == 50004001:
                return "waiting"
            return "waiting"

    async def result(self, uid: str, app: str = "web") -> dict:
        st = QuarkLoginAdapter._st_cache.get(uid, uid)
        url = f"https://pan.quark.cn/account/info?st={st}&lw=scan"
        async with self as owner:
            assert owner._client is not None
            resp = await owner._client.get(url, headers={"User-Agent": DEFAULT_USER_AGENT})
            resp.raise_for_status()
            cookie_dict = dict(resp.cookies)
            for set_cookie in resp.headers.get_list("set-cookie"):
                parts = set_cookie.split(";", 1)[0].split("=", 1)
                if len(parts) == 2:
                    cookie_dict[parts[0].strip()] = parts[1].strip()

            if "__puus" not in cookie_dict:
                try:
                    cur_cookie_str = "; ".join(f"{k}={v}" for k, v in cookie_dict.items())
                    member_url = "https://drive-pc.quark.cn/1/clouddrive/member?pr=ucpro&fr=pc&fetch_subscribe=true&_ch=home"
                    m_resp = await owner._client.get(
                        member_url,
                        headers={"User-Agent": DEFAULT_USER_AGENT, "Cookie": cur_cookie_str},
                    )
                    cookie_dict.update(dict(m_resp.cookies))
                    for set_cookie in m_resp.headers.get_list("set-cookie"):
                        parts = set_cookie.split(";", 1)[0].split("=", 1)
                        if len(parts) == 2:
                            cookie_dict[parts[0].strip()] = parts[1].strip()
                except Exception:
                    pass

            cookie_str = "; ".join(f"{k}={v}" for k, v in cookie_dict.items())
            body = resp.json()
            user_data = body.get("data") or body
            user_id = str(user_data.get("user_id") or user_data.get("uid") or cookie_dict.get("b-user-id", "") or "")
            user_name = _clean_text(user_data.get("user_name") or user_data.get("nickname") or user_data.get("username") or "")
            return {
                "cookie": cookie_str,
                "user_info": {
                    "user_id": user_id,
                    "user_name": user_name,
                },
            }


def parse_and_normalize_quark_cookie(raw_cookie: str) -> tuple[str, str]:
    if not isinstance(raw_cookie, str) or not raw_cookie.strip() or len(raw_cookie) > 16384:
        raise AppError("夸克 Cookie 格式无效", 400, "ValidationError")
    pairs = [part.strip().split("=", 1) for part in raw_cookie.split(";") if part.strip()]
    fields: dict[str, str] = {}
    for p in pairs:
        if len(p) == 2:
            k, v = p[0].strip(), p[1].strip()
            if k and v:
                fields[k] = v
    if not any(k in fields for k in ("__puus", "__kps", "__kp", "b-user-id")):
        raise AppError("夸克 Cookie 缺少核心认证字段", 400, "ValidationError")
    normalized = "; ".join(f"{k}={v}" for k, v in fields.items())
    uid = fields.get("b-user-id", "")
    return normalized, uid


async def verify_quark_cookie_account(
    cookie: str,
    parsed_uid: str = "",
    *,
    client: httpx.AsyncClient | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> dict:
    normalized, uid = parse_and_normalize_quark_cookie(cookie)
    owner = _ClientOwner(client, transport=transport)
    try:
        async with owner:
            assert owner._client is not None
            headers = {"Cookie": normalized, "User-Agent": DEFAULT_USER_AGENT}
            resp = await owner._client.get(
                "https://pan.quark.cn/account/info?fr=pc&platform=pc",
                headers=headers,
            )
            resp.raise_for_status()
            data = resp.json()
            user_info = data.get("data") or data
            user_id = str(user_info.get("user_id") or user_info.get("uid") or uid or parsed_uid)
            username = _clean_text(user_info.get("user_name") or user_info.get("nickname") or user_info.get("username") or "")

            return {
                "available": True,
                "uid": user_id,
                "username": username,
                "user_name": username,
            }
    except Exception:
        raise AppError("夸克 Cookie 验证未通过或已失效，请检查后重试", 400, "ConfigurationError") from None


def _set_bounded_cache(cache: OrderedDict, key: Any, value: Any, max_size: int) -> None:
    if key in cache:
        cache.move_to_end(key)
    cache[key] = value
    while len(cache) > max_size:
        cache.popitem(last=False)


def _extract_quark_total(body: dict[str, Any], data: dict[str, Any]) -> int | None:
    metadata = body.get("metadata") if isinstance(body.get("metadata"), dict) else {}
    for candidate in (metadata.get("_total"), data.get("total"), body.get("total")):
        if isinstance(candidate, int) and not isinstance(candidate, bool) and candidate >= 0:
            return candidate
    return None


def _extract_quark_has_more(body: dict[str, Any], data: dict[str, Any]) -> bool | None:
    metadata = body.get("metadata") if isinstance(body.get("metadata"), dict) else {}
    for candidate in (
        data.get("has_more"),
        data.get("hasMore"),
        data.get("has_next"),
        data.get("hasNext"),
        metadata.get("has_more"),
        metadata.get("_has_more"),
    ):
        if isinstance(candidate, bool):
            return candidate
    return None


def _raise_for_quark_response(resp: httpx.Response, *, default_msg: str = "夸克网盘接口请求失败") -> dict[str, Any]:
    if resp.status_code in (401, 403):
        raise AppError("夸克网盘登录凭据已失效或已过期，请前往设置重新登录", 400, "ConfigurationError")
    body: Any = None
    try:
        body = resp.json()
    except Exception:
        body = None
    if resp.is_error:
        if isinstance(body, dict):
            code = body.get("code")
            status = body.get("status")
            msg = str(body.get("message") or body.get("msg") or "")
            if code in (31001, 401, 403) or status in (401, 403) or any(tok in msg for tok in ("未登录", "过期", "失效")):
                raise AppError("夸克网盘登录凭据已失效或已过期，请前往设置重新登录", 400, "ConfigurationError")
            if resp.status_code == 404 or code in (31002, 41008, 404) or status == 404 or "不存在" in msg:
                raise AppError(msg or "夸克目录或资源不存在", 404, "NotFoundError")
            raise AppError(msg or f"{default_msg}（HTTP {resp.status_code}）", 502, "ExternalServiceError")
        if resp.status_code == 404:
            raise AppError("夸克目录或资源不存在", 404, "NotFoundError")
        raise AppError(f"{default_msg}（HTTP {resp.status_code}）", 502, "ExternalServiceError")
    if not isinstance(body, dict):
        raise AppError(default_msg, 502, "ExternalServiceError")
    code = body.get("code")
    status = body.get("status")
    if (code is not None and code not in (0, 200)) or (status is not None and status not in (0, 200)):
        msg = str(body.get("message") or body.get("msg") or "")
        if code in (31001, 401, 403) or status in (401, 403) or any(tok in msg for tok in ("未登录", "过期", "失效")):
            raise AppError("夸克网盘登录凭据已失效或已过期，请前往设置重新登录", 400, "ConfigurationError")
        if code in (31002, 41008, 404) or status == 404 or "不存在" in msg:
            raise AppError(msg or "夸克目录或资源不存在", 404, "NotFoundError")
        raise AppError(msg or default_msg, 502, "ExternalServiceError")
    return body


class QuarkReadAdapter(_ClientOwner):
    """Adapter for reading and indexing Quark Cloud Drive directories."""

    def __init__(
        self,
        cookie: str,
        client: httpx.AsyncClient | None = None,
        *,
        read_budget: ReadBudget | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        if not isinstance(cookie, str) or not cookie.strip():
            raise AppError("夸克 Cookie 无效", 400, "ConfigurationError")
        self._cookie = cookie.strip()
        self._read_budget = read_budget
        self._mapper = global_numeric_mapper
        self._path_cache: dict[str, str] = {"0": "/"}
        super().__init__(client, transport=transport)

    async def _get_json(self, client: httpx.AsyncClient, url: str, params: dict) -> dict:
        if self._read_budget is not None:
            self._read_budget.check()
        headers = {
            "Cookie": self._cookie,
            "User-Agent": DEFAULT_USER_AGENT,
            "Accept": "application/json",
        }
        resp = await client.get(url, params=params, headers=headers)
        if self._read_budget is not None:
            self._read_budget.check()
        return _raise_for_quark_response(resp, default_msg="读取夸克目录失败")

    async def browse(self, parent_id: str = "0") -> list[DriveNode]:
        if not re.fullmatch(r"0|[1-9][0-9]{0,24}", parent_id):
            raise AppError("目录标识无效", 400, "ValidationError")
        raw_pdir = self._mapper.from_numeric_id(parent_id)
        parent_meta = self._mapper.get_meta(parent_id)
        parent_path = parent_meta["path"] if parent_meta and parent_meta.get("path") else self._path_cache.get(parent_id, "/")

        nodes: list[DriveNode] = []
        seen_fids: set[str] = set()
        declared_total: int | None = None
        page = 1
        page_size = 50

        async with self as owner:
            assert owner._client is not None
            for _ in range(QUARK_MAX_PAGES):
                params = {
                    "pr": "ucpro",
                    "fr": "pc",
                    "pdir_fid": raw_pdir,
                    "_page": page,
                    "_size": page_size,
                    "_fetch_total": 1,
                    "_fetch_sub_dirs": 0,
                    "_sort": "file_type:asc,updated_at:desc",
                }
                body = await self._get_json(
                    owner._client,
                    "https://drive-pc.quark.cn/1/clouddrive/file/sort",
                    params,
                )
                data = body.get("data") or {}
                raw_items = data.get("list")
                if raw_items is None:
                    items = []
                elif isinstance(raw_items, list):
                    items = raw_items
                else:
                    raise AppError("夸克目录分页列表格式无效", 502, "ExternalServiceError")
                total = _extract_quark_total(body, data)
                if total is not None:
                    declared_total = max(declared_total, total) if declared_total is not None else total
                has_more = _extract_quark_has_more(body, data)
                page_new = 0

                for it in items:
                    raw_fid = str(it.get("fid", ""))
                    if not raw_fid or raw_fid in seen_fids:
                        continue
                    seen_fids.add(raw_fid)
                    page_new += 1
                    num_fid = self._mapper.to_numeric_id(raw_fid)
                    name = _clean_text(it.get("file_name") or "未命名")
                    is_dir = bool(it.get("file_type") == 0 or it.get("dir") is True)
                    size = 0 if is_dir else int(it.get("size", 0))
                    item_path = f"{parent_path.rstrip('/')}/{name}"
                    if is_dir:
                        self._path_cache[num_fid] = item_path
                    self._mapper.set_meta(num_fid, name=name, path=item_path, parent_id=parent_id)

                    node: DriveNode = {
                        "file_id": num_fid,
                        "parent_id": parent_id,
                        "name": name,
                        "path": item_path,
                        "is_dir": is_dir,
                        "size_bytes": size,
                        "modified_at": _format_timestamp(it.get("updated_at")),
                        "is_video": not is_dir and name.rsplit(".", 1)[-1].lower() in _VIDEO_SUFFIXES,
                    }
                    nodes.append(node)

                if items and page_new == 0:
                    raise AppError("夸克目录分页返回重复数据，已中止读取", 502, "ExternalServiceError")
                if declared_total is not None and len(nodes) < declared_total and (not items or len(items) < page_size):
                    raise AppError("夸克目录分页结果不完整，未达到声明总数", 502, "ExternalServiceError")
                if has_more is True and (not items or len(items) < page_size):
                    raise AppError("夸克目录分页声明仍有后续数据但返回空页或短页", 502, "ExternalServiceError")
                if declared_total is not None and len(nodes) >= declared_total and has_more is not True:
                    break
                if has_more is False or not items or len(items) < page_size:
                    break
                page += 1
            else:
                raise AppError("夸克目录分页超过上限，已中止读取", 502, "ExternalServiceError")

        return nodes

    async def item(self, item_id: str) -> DriveNode:
        return await self.validate_directory(item_id)

    async def validate_directory(self, directory_id: str) -> DriveNode:
        if directory_id == "0":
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
        raw_fid = self._mapper.from_numeric_id(directory_id)
        meta = self._mapper.get_meta(directory_id)
        name = meta.get("name") if meta else ""
        path = meta.get("path") if meta else ""
        parent_id = meta.get("parent_id", "0") if meta else "0"

        if not path:
            path = self._path_cache.get(directory_id, f"/dir_{directory_id}")
        if not name:
            name = path.rstrip("/").rsplit("/", 1)[-1] or f"dir_{directory_id}"

        async with self as owner:
            assert owner._client is not None
            params = {
                "pr": "ucpro",
                "fr": "pc",
                "pdir_fid": raw_fid,
                "_page": 1,
                "_size": 1,
            }
            body = await self._get_json(
                owner._client,
                "https://drive-pc.quark.cn/1/clouddrive/file/sort",
                params,
            )
            if body.get("code") not in (None, 0, 200) or body.get("status") not in (None, 0, 200):
                raise AppError("夸克目录不存在或无法访问", 404, "NotFoundError")

            if not meta or not meta.get("name") or name.startswith("dir_"):
                try:
                    info_params = {
                        "pr": "ucpro",
                        "fr": "pc",
                        "fid": raw_fid,
                    }
                    info_headers = {
                        "Cookie": self._cookie,
                        "User-Agent": DEFAULT_USER_AGENT,
                        "Referer": "https://pan.quark.cn/",
                    }
                    info_resp = await owner._client.get(
                        "https://drive-pc.quark.cn/1/clouddrive/file/info",
                        params=info_params,
                        headers=info_headers,
                    )
                    if 200 <= info_resp.status_code < 300:
                        info_body = info_resp.json()
                        info_data = info_body.get("data") or {}
                        real_name = _clean_text(info_data.get("file_name") or "")
                        raw_pdir_fid = str(info_data.get("pdir_fid") or "0")
                        if real_name:
                            name = real_name
                            parent_num_id = self._mapper.to_numeric_id(raw_pdir_fid) if raw_pdir_fid != "0" else "0"
                            parent_meta = self._mapper.get_meta(parent_num_id)
                            parent_dir_path = parent_meta["path"] if parent_meta and parent_meta.get("path") else "/"
                            path = f"{parent_dir_path.rstrip('/')}/{name}"
                            parent_id = parent_num_id
                            self._mapper.set_meta(directory_id, name=name, path=path, parent_id=parent_id)
                            self._path_cache[directory_id] = path
                except Exception:
                    pass

        return {
            "file_id": directory_id,
            "parent_id": parent_id,
            "name": name,
            "path": path,
            "is_dir": True,
            "size_bytes": 0,
            "modified_at": None,
            "is_video": False,
        }

    async def status(self) -> dict:
        async with self as owner:
            assert owner._client is not None
            params = {
                "pr": "ucpro",
                "fr": "pc",
                "fetch_subscribe": "true",
                "_ch": "home",
            }
            body = await self._get_json(
                owner._client,
                "https://drive-pc.quark.cn/1/clouddrive/member",
                params,
            )
            data = body.get("data") or {}

            if "total_capacity" in data and data["total_capacity"] is not None:
                total_bytes = int(data["total_capacity"])
                used_bytes = int(data.get("use_capacity") or 0)
                remain_bytes = max(0, total_bytes - used_bytes)
                total = _format_bytes(total_bytes)
                used = _format_bytes(used_bytes)
                remain = _format_bytes(remain_bytes)
            else:
                cap = data.get("capacity") or {}
                total = str(cap.get("total", ""))
                used = str(cap.get("used", ""))
                remain = str(cap.get("remain", ""))

            uname = _clean_text(data.get("nickname") or data.get("user_name") or data.get("username") or "")
            if not uname:
                try:
                    headers = {
                        "Cookie": self._cookie,
                        "User-Agent": DEFAULT_USER_AGENT,
                        "Referer": "https://pan.quark.cn/",
                    }
                    u_resp = await owner._client.get(
                        "https://pan.quark.cn/account/info?fr=pc&platform=pc",
                        headers=headers,
                    )
                    if 200 <= u_resp.status_code < 300:
                        u_data = u_resp.json().get("data") or u_resp.json()
                        uname = _clean_text(
                            u_data.get("nickname") or u_data.get("user_name") or u_data.get("username") or ""
                        )
                except Exception:
                    pass

            uid = str(data.get("user_id", ""))
            return {
                "configured": True,
                "available": True,
                "drive_type": "quark",
                "uid": uid,
                "username": uname,
                "user_name": uname,
                "nickname": uname,
                "account_label": uname,
                "space_total": total,
                "space_used": used,
                "space_remain": remain,
            }


class QuarkShareReader(_ClientOwner):
    """Adapter for reading public or access-code protected Quark shares."""

    _stoken_cache: OrderedDict[tuple[str, str], Any] = OrderedDict()
    _fid_token_cache: OrderedDict[str, str] = OrderedDict()
    _fid_pdir_cache: OrderedDict[str, str] = OrderedDict()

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
            m = re.search(r"/(?:s|share)/([A-Za-z0-9]+)", candidate)
            if m:
                return m.group(1)
        return candidate.strip()

    async def _get_stoken_with_origin(
        self,
        client: httpx.AsyncClient,
        pwd_id: str,
        passcode: str,
        *,
        force_refresh: bool = False,
    ) -> tuple[str, bool]:
        key = (pwd_id, passcode)
        if not force_refresh and key in QuarkShareReader._stoken_cache:
            cached = QuarkShareReader._stoken_cache[key]
            if isinstance(cached, str) and cached:
                QuarkShareReader._stoken_cache.move_to_end(key)
                return cached, True
            if (
                isinstance(cached, tuple)
                and len(cached) == 2
                and isinstance(cached[0], str)
                and cached[0]
                and (time.monotonic() - float(cached[1])) < STOKEN_CACHE_TTL_SECONDS
            ):
                QuarkShareReader._stoken_cache.move_to_end(key)
                return cached[0], True
            QuarkShareReader._stoken_cache.pop(key, None)

        if self._read_budget is not None:
            self._read_budget.check()
        resp = await client.post(
            "https://drive-pc.quark.cn/1/clouddrive/share/sharepage/token?pr=ucpro&fr=pc",
            json={"pwd_id": pwd_id, "passcode": passcode},
            headers={"User-Agent": DEFAULT_USER_AGENT},
        )
        if self._read_budget is not None:
            self._read_budget.check()
        body = _raise_for_quark_response(resp, default_msg="获取夸克分享令牌失败或访问码错误")
        stoken = (body.get("data") or {}).get("stoken")
        if not stoken:
            raise AppError("获取夸克分享令牌失败或访问码错误", 400, "ValidationError")
        stoken_str = str(stoken)
        _set_bounded_cache(
            QuarkShareReader._stoken_cache,
            key,
            (stoken_str, time.monotonic()),
            STOKEN_CACHE_MAX_SIZE,
        )
        return stoken_str, False

    async def _get_stoken(
        self,
        client: httpx.AsyncClient,
        pwd_id: str,
        passcode: str,
        *,
        force_refresh: bool = False,
    ) -> str:
        stoken, _ = await self._get_stoken_with_origin(
            client,
            pwd_id,
            passcode,
            force_refresh=force_refresh,
        )
        return stoken

    async def _fetch_share_detail(
        self,
        client: httpx.AsyncClient,
        *,
        pwd_id: str,
        passcode: str,
        stoken: str,
        from_cache: bool,
        pdir_fid: str,
        page: int,
        page_size: int,
        fetch_share: bool = False,
    ) -> tuple[dict[str, Any], str, bool]:
        cur_token = stoken
        cur_cached = from_cache
        for attempt in range(2):
            params: dict[str, Any] = {
                "pr": "ucpro",
                "fr": "pc",
                "pwd_id": pwd_id,
                "stoken": cur_token,
                "pdir_fid": pdir_fid,
                "_page": page,
                "_size": page_size,
            }
            if fetch_share:
                params["_fetch_share"] = 1
            if self._read_budget is not None:
                self._read_budget.check()
            resp = await client.get(
                "https://drive-pc.quark.cn/1/clouddrive/share/sharepage/detail",
                params=params,
                headers={"User-Agent": DEFAULT_USER_AGENT},
            )
            if self._read_budget is not None:
                self._read_budget.check()
            try:
                body = _raise_for_quark_response(resp, default_msg="读取夸克分享列表失败")
                return body, cur_token, cur_cached
            except AppError as err:
                if cur_cached and attempt == 0 and err.status != 404:
                    QuarkShareReader._stoken_cache.pop((pwd_id, passcode), None)
                    cur_token, cur_cached = await self._get_stoken_with_origin(
                        client,
                        pwd_id,
                        passcode,
                        force_refresh=True,
                    )
                    continue
                raise
        raise AppError("读取夸克分享列表失败", 502, "ExternalServiceError")

    async def info(
        self,
        *args,
        share_code: str | None = None,
        receive_code: str | None = None,
        **kwargs,
    ) -> ShareInfo:
        target_code = share_code or (args[0] if args else kwargs.get("url", ""))
        target_pass = receive_code or (args[1] if len(args) > 1 else kwargs.get("access_code", ""))
        pwd_id = self._extract_share_code(str(target_code))
        passcode = str(target_pass or "")

        async with self as owner:
            assert owner._client is not None
            stoken, from_cache = await self._get_stoken_with_origin(owner._client, pwd_id, passcode)
            body, _, _ = await self._fetch_share_detail(
                owner._client,
                pwd_id=pwd_id,
                passcode=passcode,
                stoken=stoken,
                from_cache=from_cache,
                pdir_fid="0",
                page=1,
                page_size=1,
                fetch_share=True,
            )
            data = body.get("data") or {}
            share_obj = data.get("share") if isinstance(data.get("share"), dict) else {}

            raw_title = share_obj.get("title") or data.get("title") or "夸克分享"
            title = _clean_text(raw_title, maximum=512) or "夸克分享"

            raw_size = share_obj.get("size") if "size" in share_obj else data.get("size")
            size_bytes: int | None = None
            if raw_size is not None:
                try:
                    s_val = int(raw_size)
                    if 0 <= s_val <= BIGINT_MAX:
                        size_bytes = s_val
                except (ValueError, TypeError):
                    pass

            raw_expiry = (
                share_obj.get("expired_at")
                or share_obj.get("expire_at")
                or data.get("expired_at")
                or data.get("expire_at")
            )
            expiry = None
            if raw_expiry is not None:
                try:
                    exp_val = int(raw_expiry)
                    if exp_val > 10_000_000_000:
                        exp_val //= 1000
                    if 0 < exp_val <= MAX_TIMESTAMP:
                        expiry = exp_val
                except (ValueError, TypeError):
                    pass
            return ShareInfo(title=title, size_bytes=size_bytes, expire_at=expiry)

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
        pwd_id = self._extract_share_code(str(target_code))
        passcode = str(target_pass or "")
        dir_id = parent_id or kwargs.get("dir_id", "0")

        raw_pdir = self._mapper.from_numeric_id(dir_id)
        nodes: list[ShareNode] = []
        seen_fids: set[str] = set()
        page = 1
        page_size = 50

        async with self as owner:
            assert owner._client is not None
            declared_total: int | None = None
            stoken, from_cache = await self._get_stoken_with_origin(owner._client, pwd_id, passcode)
            for _ in range(QUARK_MAX_PAGES):
                body, stoken, from_cache = await self._fetch_share_detail(
                    owner._client,
                    pwd_id=pwd_id,
                    passcode=passcode,
                    stoken=stoken,
                    from_cache=from_cache,
                    pdir_fid=raw_pdir,
                    page=page,
                    page_size=page_size,
                )
                data = body.get("data") or {}
                raw_items = data.get("list")
                if raw_items is None:
                    items = []
                elif isinstance(raw_items, list):
                    items = raw_items
                else:
                    raise AppError("夸克分享分页列表格式无效", 502, "ExternalServiceError")
                total = _extract_quark_total(body, data)
                if total is not None:
                    declared_total = max(declared_total, total) if declared_total is not None else total
                has_more = _extract_quark_has_more(body, data)
                page_new = 0

                for it in items:
                    raw_fid = str(it.get("fid", ""))
                    if not raw_fid or raw_fid in seen_fids:
                        continue
                    seen_fids.add(raw_fid)
                    page_new += 1
                    num_fid = self._mapper.to_numeric_id(raw_fid)
                    _set_bounded_cache(QuarkShareReader._fid_pdir_cache, raw_fid, raw_pdir, QUARK_FID_CACHE_MAX_SIZE)
                    share_fid_token = it.get("share_fid_token")
                    if share_fid_token:
                        _set_bounded_cache(
                            QuarkShareReader._fid_token_cache,
                            raw_fid,
                            str(share_fid_token),
                            QUARK_FID_CACHE_MAX_SIZE,
                        )

                    name = _clean_text(it.get("file_name") or "未命名")
                    is_dir = bool(it.get("file_type") == 0 or it.get("dir") is True)
                    size = 0 if is_dir else int(it.get("size", 0))
                    node_path = f"/{name}"
                    node = ShareNode(
                        file_id=num_fid,
                        parent_id=dir_id,
                        name=name,
                        path=node_path,
                        is_dir=is_dir,
                        size_bytes=size,
                        modified_at=_format_timestamp(it.get("updated_at")),
                        is_video=not is_dir and name.rsplit(".", 1)[-1].lower() in _VIDEO_SUFFIXES,
                    )
                    nodes.append(node)

                if items and page_new == 0:
                    raise AppError("夸克分享分页返回重复数据，已中止读取", 502, "ExternalServiceError")
                if page == 1 and not items and declared_total is not None and declared_total > 0 and has_more is not True:
                    break
                if declared_total is not None and len(nodes) < declared_total and (not items or len(items) < page_size):
                    raise AppError("夸克分享分页结果不完整，未达到声明总数", 502, "ExternalServiceError")
                if has_more is True and (not items or len(items) < page_size):
                    raise AppError("夸克分享分页声明仍有后续数据但返回空页或短页", 502, "ExternalServiceError")
                if declared_total is not None and len(nodes) >= declared_total and has_more is not True:
                    break
                if has_more is False or not items or len(items) < page_size:
                    break
                page += 1
            else:
                raise AppError("夸克分享分页超过上限，已中止读取", 502, "ExternalServiceError")

        return nodes


class QuarkTransferAdapter(_ClientOwner):
    """Adapter for executing file/share transfers into Quark Drive."""

    def __init__(
        self,
        cookie: str,
        client: httpx.AsyncClient | None = None,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        if not isinstance(cookie, str) or not cookie.strip():
            raise TransferInputError()
        self._cookie = cookie.strip()
        self._mapper = global_numeric_mapper
        super().__init__(client, transport=transport)

    async def _execute_save_and_poll(
        self,
        client: httpx.AsyncClient,
        post_data: dict,
    ) -> None:
        headers = {
            "Cookie": self._cookie,
            "User-Agent": DEFAULT_USER_AGENT,
            "Referer": "https://pan.quark.cn/",
            "Accept": "application/json",
        }
        try:
            resp = await client.post(
                "https://drive-pc.quark.cn/1/clouddrive/share/sharepage/save?pr=ucpro&fr=pc",
                json=post_data,
                headers=headers,
            )
        except Exception:
            raise TransferUncertain() from None

        body: dict = {}
        try:
            parsed = resp.json()
            if isinstance(parsed, dict):
                body = parsed
        except Exception:
            pass

        code = body.get("code") if body.get("code") is not None else body.get("status")

        if code in (4100024, 23001) or "已保存" in str(body):
            raise TransferAlreadyReceived()

        if 400 <= resp.status_code < 500:
            if code is not None and code not in (0, 200):
                raise TransferRejected()
            raise TransferUncertain()

        if not 200 <= resp.status_code < 300:
            raise TransferUncertain()

        if code == 23018:
            raise TransferRejected()
        if code not in (0, 200, None):
            raise TransferRejected()

        data = body.get("data") if isinstance(body.get("data"), dict) else {}
        task_id = data.get("task_id") or body.get("task_id")
        if not task_id:
            return

        for idx in range(15):
            await asyncio.sleep(0.1)
            try:
                task_resp = await client.get(
                    f"https://drive-pc.quark.cn/1/clouddrive/task?pr=ucpro&fr=pc&task_id={task_id}&retry_index={idx}",
                    headers=headers,
                )
                if 200 <= task_resp.status_code < 300:
                    t_body = task_resp.json()
                    t_data = t_body.get("data") if isinstance(t_body.get("data"), dict) else t_body
                    task_status = t_data.get("status")
                    if task_status == 2:
                        return
                    if task_status == 3:
                        raise TransferRejected()
            except (TransferRejected, TransferAlreadyReceived):
                raise
            except (httpx.HTTPError, ValueError):
                pass
        raise TransferUncertain()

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
        share_reader = QuarkShareReader(self._client, transport=self._transport)
        async with self as owner:
            assert owner._client is not None
            stoken = await share_reader._get_stoken(owner._client, share_code, receive_code)
            fid_token = QuarkShareReader._fid_token_cache.get(raw_fid, "")
            if not fid_token:
                await share_reader.browse(
                    share_code=share_code,
                    receive_code=receive_code,
                    parent_id="0",
                )
                fid_token = QuarkShareReader._fid_token_cache.get(raw_fid, "")

            share_pdir = QuarkShareReader._fid_pdir_cache.get(raw_fid, "0")
            post_data = {
                "pwd_id": share_code,
                "stoken": stoken,
                "to_pdir_fid": raw_cid,
                "pdir_fid": share_pdir,
                "scene": "link",
                "fid_list": [raw_fid],
                "fid_token_list": [fid_token] if fid_token else [],
            }
            await self._execute_save_and_poll(owner._client, post_data)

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
        share_reader = QuarkShareReader(self._client, transport=self._transport)
        async with self as owner:
            assert owner._client is not None
            nodes = await share_reader.browse(
                share_code=share_code,
                receive_code=receive_code,
                parent_id="0",
            )
            raw_fids = [self._mapper.from_numeric_id(n.file_id) for n in nodes]
            fid_tokens = [QuarkShareReader._fid_token_cache.get(rf, "") for rf in raw_fids]
            stoken = await share_reader._get_stoken(owner._client, share_code, receive_code)

            post_data = {
                "pwd_id": share_code,
                "stoken": stoken,
                "to_pdir_fid": raw_cid,
                "pdir_fid": "0",
                "pdir_save_all": True,
                "scene": "link",
                "fid_list": raw_fids,
                "fid_token_list": fid_tokens,
            }
            await self._execute_save_and_poll(owner._client, post_data)


def _merge_cookie_str(base_cookie: str, set_cookie_headers: list[str]) -> str:
    if not set_cookie_headers:
        return base_cookie
    jar: dict[str, str] = {}
    order: list[str] = []
    for part in str(base_cookie or "").split(";"):
        if "=" in part:
            k, v = part.split("=", 1)
            k = k.strip()
            if k:
                if k not in jar:
                    order.append(k)
                jar[k] = v.strip()
    for sc in set_cookie_headers:
        kv = sc.split(";", 1)[0]
        if "=" in kv:
            k, v = kv.split("=", 1)
            k = k.strip()
            if k:
                if k not in jar:
                    order.append(k)
                jar[k] = v.strip()
    return "; ".join(f"{k}={jar[k]}" for k in order if jar.get(k) is not None)


_QUARK_PUUS_REFRESH_TTL_SECONDS = 1800
_QUARK_PUUS_REFRESH_CACHE_MAX = 512
_QUARK_PUUS_REFRESHED_AT: OrderedDict[str, float] = OrderedDict()


def _quark_cookie_digest(cookie: str) -> str:
    return hashlib.sha256(cookie.strip().encode("utf-8", errors="ignore")).hexdigest()


def _mark_quark_puus_refreshed(cookie: str, *, now: float | None = None) -> None:
    cleaned = str(cookie or "").strip()
    if not cleaned:
        return
    ts = time.time() if now is None else now
    _set_bounded_cache(_QUARK_PUUS_REFRESHED_AT, _quark_cookie_digest(cleaned), ts, _QUARK_PUUS_REFRESH_CACHE_MAX)


def _quark_needs_cookie_refresh(cookie: str, *, now: float | None = None) -> bool:
    cleaned = str(cookie or "").strip()
    if not cleaned or "__puus=" not in cleaned:
        return False
    ts = time.time() if now is None else now
    last_ts = _QUARK_PUUS_REFRESHED_AT.get(_quark_cookie_digest(cleaned))
    if last_ts is None:
        return True
    return (ts - last_ts) >= _QUARK_PUUS_REFRESH_TTL_SECONDS


async def _refresh_quark_puus_cookie(client: httpx.AsyncClient, cookie: str) -> tuple[str, bool]:
    if not cookie or not cookie.strip():
        return cookie, False
    try:
        resp = await client.get(
            "https://drive-pc.quark.cn/1/clouddrive/member?pr=ucpro&fr=pc&fetch_subscribe=true&_ch=home",
            headers={
                "Cookie": cookie,
                "User-Agent": QUARK_PC_USER_AGENT,
                "Referer": "https://pan.quark.cn/",
            },
        )
        if resp.status_code >= 400:
            return cookie, False
        set_cookies = resp.headers.get_list("set-cookie")
        merged = _merge_cookie_str(cookie, set_cookies) if set_cookies else cookie
        _mark_quark_puus_refreshed(merged)
        return merged, True
    except Exception:
        return cookie, False


async def refresh_quark_cookie(raw_cookie: str, *, transport: httpx.AsyncBaseTransport | None = None) -> str | None:
    cleaned = str(raw_cookie or "").strip()
    if not cleaned or "__puus=" not in cleaned:
        return None
    async with httpx.AsyncClient(
        timeout=REQUEST_TIMEOUT_SECONDS,
        follow_redirects=False,
        transport=transport,
    ) as client:
        merged, ok = await _refresh_quark_puus_cookie(client, cleaned)
        return merged if ok else None


class QuarkFileResourceAdapter(QuarkReadAdapter):
    """Adapter for obtaining direct playback/download URLs for owned files."""

    def _merge_set_cookies(self, set_cookie_headers: list[str]) -> None:
        if not set_cookie_headers:
            return
        jar: dict[str, str] = {}
        order: list[str] = []
        for part in self._cookie.split(";"):
            seg = part.strip()
            if "=" not in seg:
                continue
            k, v = seg.split("=", 1)
            k = k.strip()
            if k not in jar:
                order.append(k)
            jar[k] = v.strip()
        changed = False
        for raw_sc in set_cookie_headers:
            pair = raw_sc.split(";", 1)[0].strip()
            if "=" not in pair:
                continue
            k, v = pair.split("=", 1)
            k, v = k.strip(), v.strip()
            if k and v and jar.get(k) != v:
                if k not in jar:
                    order.append(k)
                jar[k] = v
                changed = True
        if changed:
            self._cookie = "; ".join(f"{k}={jar[k]}" for k in order if jar.get(k) is not None)

    async def resolve(
        self,
        *,
        parent_id: str,
        file_id: str,
        user_agent: str | None = None,
    ) -> FileResource:
        raw_fid = self._mapper.from_numeric_id(file_id)
        ua = playback_user_agent(user_agent) if user_agent else QUARK_PC_USER_AGENT
        async with self as owner:
            assert owner._client is not None
            fresh_cookie, _refreshed = await _refresh_quark_puus_cookie(owner._client, self._cookie)
            if fresh_cookie != self._cookie:
                self._cookie = fresh_cookie
            resp = await owner._client.post(
                "https://drive-pc.quark.cn/1/clouddrive/file/download?pr=ucpro&fr=pc",
                json={"fids": [raw_fid]},
                headers={
                    "Cookie": self._cookie,
                    "User-Agent": QUARK_PC_USER_AGENT,
                    "Referer": "https://pan.quark.cn/",
                },
            )
            if resp.status_code >= 400:
                raise AppError(f"夸克直链获取失败 ({resp.status_code})", 502, "ExternalServiceError")
            self._merge_set_cookies(resp.headers.get_list("set-cookie"))
            body = resp.json()
            code = body.get("code") or body.get("status")
            if code not in (0, 200, None):
                raise AppError(f"夸克直链获取失败: {body.get('message', '')}", 502, "ExternalServiceError")
            data = body.get("data") or []
            if not isinstance(data, list) or not data:
                raise AppError("夸克直链获取失败", 502, "ExternalServiceError")
            item = data[0]
            url = item.get("download_url") or item.get("url")
            if not url or not isinstance(url, str) or not url.startswith("https://"):
                raise AppError("夸克返回的直链无效", 502, "ExternalServiceError")
            name = _clean_text(item.get("file_name") or "file") or "file"
            size = int(item.get("size", 0))

            return FileResource(
                file_id=file_id,
                parent_id=parent_id,
                name=name,
                size_bytes=size,
                url=url,
                headers={"User-Agent": ua},
                expires_at=None,
            )


async def _resolve_quark_share_resource(
    client: httpx.AsyncClient | None,
    *,
    parent_id: str,
    file_id: str,
    share_code: str,
    receive_code: str,
    cookie: str,
    user_agent: str | None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> tuple[FileResource, int]:
    raw_fid = global_numeric_mapper.from_numeric_id(file_id)
    ua = playback_user_agent(user_agent) if user_agent else QUARK_PC_USER_AGENT
    share_reader = QuarkShareReader(client, transport=transport)
    owner = _ClientOwner(client, transport=transport)
    async with owner:
        assert owner._client is not None
        fresh_cookie, _refreshed = await _refresh_quark_puus_cookie(owner._client, cookie)
        stoken = await share_reader._get_stoken(owner._client, share_code, receive_code)
        fid_token = QuarkShareReader._fid_token_cache.get(raw_fid, "")
        if not fid_token:
            await share_reader.browse(
                share_code=share_code,
                receive_code=receive_code,
                parent_id=parent_id or "0",
            )
            fid_token = QuarkShareReader._fid_token_cache.get(raw_fid, "")
        if not fid_token and parent_id != "0":
            await share_reader.browse(
                share_code=share_code,
                receive_code=receive_code,
                parent_id="0",
            )
            fid_token = QuarkShareReader._fid_token_cache.get(raw_fid, "")

        resp = await owner._client.post(
            "https://drive-pc.quark.cn/1/clouddrive/file/download?pr=ucpro&fr=pc",
            json={
                "fids": [raw_fid],
                "pwd_id": share_code,
                "stoken": stoken,
                "fid_token_list": [fid_token] if fid_token else [],
            },
            headers={
                "Cookie": fresh_cookie,
                "User-Agent": QUARK_PC_USER_AGENT,
                "Referer": "https://pan.quark.cn/",
            },
        )
        if resp.status_code >= 400:
            raise AppError(f"夸克直链获取失败 ({resp.status_code})", 502, "ExternalServiceError")
        body = resp.json()
        code = body.get("code") or body.get("status")
        if code not in (0, 200, None):
            raise AppError("夸克直链获取失败", 502, "ExternalServiceError")
        data = body.get("data") or []
        if not isinstance(data, list) or not data:
            raise AppError("夸克直链获取失败", 502, "ExternalServiceError")
        item = data[0]
        url = item.get("download_url") or item.get("url")
        if not url or not isinstance(url, str) or not url.startswith("https://"):
            raise AppError("夸克返回的直链无效", 502, "ExternalServiceError")
        name = _clean_text(item.get("file_name") or "file") or "file"
        size = int(item.get("size", 0))
        resolved_at = int(time.time())

        return FileResource(
            file_id=file_id,
            parent_id=parent_id,
            name=name,
            size_bytes=size,
            url=url,
            headers={"User-Agent": ua},
            expires_at=None,
        ), resolved_at


class QuarkSharePlaybackAdapter(_ClientOwner):
    """Consume core's current private context for Quark fixed account playback."""

    async def resolve(self, *, context):
        try:
            context = rebuild_share_playback_context(context)
            user_agent = context.user_agent.get_secret_value() if context.user_agent is not None else QUARK_PC_USER_AGENT
            snapshot = context.snapshot
            target = snapshot.target
            reference = target.reference
            if (
                target.playback_mode_key != "quark.share.account.pc"
                or target.credential_mode != "account"
                or reference.platform != "quark"
                or snapshot.share_reader_key != "quark.share"
                or context.credential is None
            ):
                raise AppError("夸克分享播放上下文无效", 400, "ValidationError")
            resource, resolved_at = await _resolve_quark_share_resource(
                self._client,
                parent_id=reference.parent_id,
                file_id=reference.file_id,
                share_code=context.share_code.get_secret_value(),
                receive_code=context.receive_code.get_secret_value(),
                cookie=context.credential.get_secret_value(),
                user_agent=user_agent,
                transport=self._transport,
            )
            return SharePlaybackResolution(snapshot=snapshot, resource=resource, resolved_at=resolved_at)
        except (TimeoutError, httpx.TimeoutException):
            raise AppError("夸克分享播放解析超时，请稍后重试", 504, "ExternalServiceError") from None
        except Exception:
            raise AppError("夸克分享播放解析失败", 502, "ExternalServiceError") from None


class QuarkCurrentSharePlaybackAdapter(_ClientOwner):
    """Adapter for resolving registered share playback with current Quark credential."""

    async def resolve(self, *, context):
        try:
            context = _rebuild(context, RegisteredSharePlaybackContext)
            if (
                context.mode_key != "quark.share.current.pc"
                or context.reader_key != "quark.share"
                or context.reference.platform != "quark"
            ):
                raise ValueError("Invalid Quark current share context")
            user_agent = context.user_agent.get_secret_value()
            resource, resolved_at = await _resolve_quark_share_resource(
                self._client,
                parent_id=context.reference.parent_id,
                file_id=context.reference.file_id,
                share_code=context.share_code.get_secret_value(),
                receive_code=context.receive_code.get_secret_value(),
                cookie=context.credential.get_secret_value(),
                user_agent=user_agent,
                transport=self._transport,
            )
            return RegisteredShareResolution(
                reference=context.reference,
                request_id=context.request_id,
                resource=resource,
                resolved_at=resolved_at,
            )
        except (TimeoutError, httpx.TimeoutException):
            raise AppError("夸克分享播放解析超时，请稍后重试", 504, "ExternalServiceError") from None
        except Exception:
            raise AppError("夸克分享播放解析失败", 502, "ExternalServiceError") from None


# ---------------------------------------------------------------------------
# Quark cloud share CRUD adapter
# ---------------------------------------------------------------------------

QUARK_SHARE_LIST_ENDPOINT = "https://drive-pc.quark.cn/1/clouddrive/share/mypage/detail"
QUARK_SHARE_CREATE_ENDPOINT = "https://drive-pc.quark.cn/1/clouddrive/share"
QUARK_SHARE_TASK_ENDPOINT = "https://drive-pc.quark.cn/1/clouddrive/task"
QUARK_SHARE_PASSWORD_ENDPOINT = "https://drive-pc.quark.cn/1/clouddrive/share/password"
QUARK_SHARE_DELETE_ENDPOINT = "https://drive-pc.quark.cn/1/clouddrive/share/delete"

_QUARK_SHARE_CODE_RE = re.compile(r"^[A-Za-z0-9_-]{4,128}$")
_QUARK_SHARE_ID_RE = re.compile(r"^[0-9a-f]{32}$", re.IGNORECASE)
_QUARK_CLOUD_SHARE_VALID_DURATIONS = frozenset({1, 7, -1})
_QUARK_CLOUD_SHARE_RECEIVE_CODE_RE = re.compile(r"^[A-Za-z0-9]{4}$")


def _validate_quark_share_duration(duration: object) -> int | None:
    if duration is None:
        return None
    if type(duration) is not int or duration not in _QUARK_CLOUD_SHARE_VALID_DURATIONS:
        raise AppError("分享有效期仅支持 1 天、7 天或长期（-1）", 400, "ValidationError")
    return duration


def _validate_quark_receive_code(receive_code: object) -> str | None:
    if receive_code is None or receive_code == "":
        return None
    if not isinstance(receive_code, str) or not _QUARK_CLOUD_SHARE_RECEIVE_CODE_RE.fullmatch(receive_code):
        raise AppError("提取码须为 4 位字母或数字", 400, "ValidationError")
    return receive_code


def _quark_share_headers(cookie: str) -> dict[str, str]:
    return {
        "Cookie": cookie,
        "User-Agent": QUARK_PC_USER_AGENT,
        "Referer": "https://pan.quark.cn/",
        "Origin": "https://pan.quark.cn",
        "Content-Type": "application/json;charset=UTF-8",
    }


def _quark_share_to_int(value: Any, default: int = 0) -> int:
    try:
        if isinstance(value, bool) or value is None:
            return default
        return max(0, int(value))
    except (ValueError, TypeError):
        return default


def _normalize_quark_duration(expired_type: Any) -> int:
    mapping = {
        1: -1,
        2: 1,
        3: 7,
        4: 30,
    }
    try:
        return mapping.get(int(expired_type), -1)
    except (ValueError, TypeError):
        return -1


def _to_quark_expired_type(duration: int | None) -> int:
    if duration is None or duration == -1:
        return 1
    if duration == 1:
        return 2
    if duration == 7:
        return 3
    if duration == 30:
        return 4
    return 1


def _check_quark_share_response(resp: httpx.Response, fallback_msg: str) -> dict[str, Any]:
    if resp.status_code in (401, 403):
        raise AppError("夸克网盘登录凭据已失效或已过期，请前往设置重新登录", 400, "ConfigurationError")
    if resp.is_error:
        raise AppError(fallback_msg, 502, "ExternalServiceError")
    body = resp.json() if resp.content else {}
    if not isinstance(body, dict):
        raise AppError(fallback_msg, 502, "ExternalServiceError")
    code = body.get("code")
    status = body.get("status")
    if (code not in (None, 0)) or (status is not None and status not in (200, 0)):
        msg = str(body.get("message") or "").strip()
        if "登录" in msg or "cookie" in msg.lower() or "auth" in msg.lower():
            raise AppError("夸克网盘登录凭据已失效或已过期，请前往设置重新登录", 400, "ConfigurationError")
        raise AppError(msg or fallback_msg, 502, "ExternalServiceError")
    return body


class QuarkCloudShareAdapter(_ClientOwner):
    """Provider adapter for Quark cloud share CRUD on an authenticated Quark account."""

    def __init__(self, cookie: str, client: httpx.AsyncClient | None = None):
        if not isinstance(cookie, str) or not cookie.strip() or len(cookie) > 16_384:
            raise AppError("夸克 Cookie 无效", 400, "ConfigurationError")
        self._cookie = cookie.strip()
        super().__init__(client)

    async def list_shares(self, *, offset: int = 0, limit: int = 20) -> dict[str, Any]:
        if type(offset) is not int or not 0 <= offset <= 100_000:
            raise AppError("分页偏移量无效", 400, "ValidationError")
        if type(limit) is not int or not 1 <= limit <= 100:
            raise AppError("每页条数须为 1–100", 400, "ValidationError")

        page = (offset // limit) + 1
        params = {
            "pr": "ucpro",
            "fr": "pc",
            "_page": page,
            "_size": limit,
            "_order_field": "created_at",
            "_order_type": "desc",
        }
        try:
            async with asyncio.timeout(REQUEST_TIMEOUT_SECONDS), self as owner:
                assert owner._client is not None
                resp = await owner._client.get(
                    QUARK_SHARE_LIST_ENDPOINT,
                    params=params,
                    headers=_quark_share_headers(self._cookie),
                )
        except AppError:
            raise
        except (httpx.HTTPError, ValueError, TimeoutError):
            raise AppError("读取夸克云端分享列表失败，请稍后重试", 502, "ExternalServiceError") from None

        body = _check_quark_share_response(resp, "读取夸克云端分享列表失败，请稍后重试")
        data = body.get("data") if isinstance(body.get("data"), dict) else {}
        metadata = body.get("metadata") if isinstance(body.get("metadata"), dict) else {}
        raw_list = data.get("list") or []
        if not isinstance(raw_list, list):
            raise AppError("夸克云端分享列表响应格式无效", 502, "ExternalServiceError")

        items: list[dict[str, Any]] = []
        for raw in raw_list:
            if not isinstance(raw, dict):
                continue
            pwd_id = str(raw.get("pwd_id") or "").strip()
            share_id = str(raw.get("share_id") or "").strip()
            share_code = pwd_id or share_id
            if not share_code:
                continue
            share_url = str(raw.get("share_url") or "").strip()
            if not share_url and pwd_id:
                share_url = f"https://pan.quark.cn/s/{pwd_id}"
            receive_code = str(raw.get("passcode") or "").strip()
            title = _clean_text(str(raw.get("title") or "未命名分享")) or "未命名分享"
            created_ms = _quark_share_to_int(raw.get("created_at"), default=0)
            create_time = created_ms // 1000 if created_ms > 10_000_000_000 else created_ms
            receive_count = _quark_share_to_int(
                raw.get("save_pv") if raw.get("save_pv") is not None else raw.get("click_pv"),
                default=0,
            )
            items.append({
                "share_code": share_code,
                "share_id": share_id,
                "share_title": title,
                "share_url": share_url,
                "receive_code": receive_code,
                "expire_duration": _normalize_quark_duration(raw.get("expired_type")),
                "share_state": _quark_share_to_int(raw.get("status"), default=1),
                "create_time": create_time,
                "receive_count": receive_count,
            })

        total = _quark_share_to_int(
            metadata.get("_total") if metadata.get("_total") is not None else data.get("total"),
            default=len(items),
        )
        if total < len(items):
            total = len(items)
        return {
            "items": items,
            "total": total,
            "offset": offset,
            "limit": limit,
        }

    async def _fetch_share_link_with_client(
        self,
        client: httpx.AsyncClient,
        share_id: str,
        *,
        checked_code: str | None,
        title: str,
    ) -> dict[str, Any]:
        pwd_resp = await client.post(
            QUARK_SHARE_PASSWORD_ENDPOINT,
            params={"pr": "ucpro", "fr": "pc"},
            json={"share_id": share_id},
            headers=_quark_share_headers(self._cookie),
        )
        pwd_body = _check_quark_share_response(pwd_resp, "获取夸克分享链接失败")
        pdata = pwd_body.get("data") if isinstance(pwd_body.get("data"), dict) else {}
        pwd_id = str(pdata.get("pwd_id") or "").strip()
        share_url = str(pdata.get("share_url") or "").strip()
        if not share_url and pwd_id:
            share_url = f"https://pan.quark.cn/s/{pwd_id}"
        if not share_url:
            raise AppError("获取夸克分享链接失败", 502, "ExternalServiceError")
        passcode = str(pdata.get("passcode") or checked_code or "").strip()
        return {
            "share_code": pwd_id or share_id,
            "share_id": share_id,
            "share_url": share_url,
            "receive_code": passcode,
            "share_title": _clean_text(str(pdata.get("title") or title)) or title,
        }

    async def get_share_link(
        self,
        share_id: str,
        *,
        receive_code: str | None = None,
        title: str = "夸克分享",
    ) -> dict[str, Any]:
        sid = share_id.strip() if isinstance(share_id, str) else ""
        if not sid or len(sid) > 128 or any(ord(c) < 32 or ord(c) == 127 for c in sid):
            raise AppError("夸克分享标识无效", 400, "ValidationError")
        checked_code = _validate_quark_receive_code(receive_code)
        cleaned_title = _clean_text(str(title or "夸克分享")) or "夸克分享"
        try:
            async with asyncio.timeout(REQUEST_TIMEOUT_SECONDS), self as owner:
                assert owner._client is not None
                return await self._fetch_share_link_with_client(
                    owner._client,
                    sid,
                    checked_code=checked_code,
                    title=cleaned_title,
                )
        except AppError:
            raise
        except (httpx.HTTPError, ValueError, TimeoutError):
            raise AppError("获取夸克分享链接失败，请稍后重试", 502, "ExternalServiceError") from None

    async def create_share(
        self,
        *,
        file_ids: list[str],
        duration: int | None = None,
        receive_code: str | None = None,
    ) -> dict[str, Any]:
        if not isinstance(file_ids, list) or not 1 <= len(file_ids) <= 100:
            raise AppError("请选择 1–100 个网盘文件或目录进行分享", 400, "ValidationError")
        _validate_quark_share_duration(duration)
        checked_code = _validate_quark_receive_code(receive_code)
        mapper = global_numeric_mapper
        raw_fids = [mapper.from_numeric_id(fid.strip()) for fid in file_ids]
        first_meta = mapper.get_meta(file_ids[0].strip()) or {}
        title = _clean_text(str(first_meta.get("name") or "夸克分享")) or "夸克分享"

        payload: dict[str, Any] = {
            "fid_list": raw_fids,
            "title": title,
            "url_type": 2 if checked_code else 1,
            "expired_type": _to_quark_expired_type(duration),
        }
        if checked_code:
            payload["passcode"] = checked_code

        try:
            async with self as owner:
                assert owner._client is not None
                headers = _quark_share_headers(self._cookie)
                async with asyncio.timeout(REQUEST_TIMEOUT_SECONDS):
                    resp = await owner._client.post(
                        QUARK_SHARE_CREATE_ENDPOINT,
                        params={"pr": "ucpro", "fr": "pc"},
                        json=payload,
                        headers=headers,
                    )
                    body = _check_quark_share_response(resp, "创建夸克云端分享失败，请稍后重试")
                    data = body.get("data") if isinstance(body.get("data"), dict) else {}
                    share_id = str(data.get("share_id") or "").strip()
                    task_id = str(data.get("task_id") or "").strip()

                    if not share_id and task_id:
                        for retry_index in range(15):
                            task_resp = await owner._client.get(
                                QUARK_SHARE_TASK_ENDPOINT,
                                params={"pr": "ucpro", "fr": "pc", "task_id": task_id, "retry_index": retry_index},
                                headers=headers,
                            )
                            task_body = _check_quark_share_response(task_resp, "查询夸克分享任务失败")
                            tdata = task_body.get("data") if isinstance(task_body.get("data"), dict) else {}
                            if tdata.get("share_id"):
                                share_id = str(tdata["share_id"]).strip()
                                break
                            if int(tdata.get("status") or 0) == 2:
                                share_id = str(tdata.get("share_id") or "").strip()
                                break
                            await asyncio.sleep(0.4)

                if not share_id:
                    raise AppError("夸克分享创建未返回分享标识", 502, "ExternalServiceError")

                try:
                    async with asyncio.timeout(REQUEST_TIMEOUT_SECONDS):
                        return await self._fetch_share_link_with_client(
                            owner._client,
                            share_id,
                            checked_code=checked_code,
                            title=title,
                        )
                except Exception:
                    err = AppError("夸克分享已创建，但获取分享链接失败", 502, "ExternalServiceError")
                    err.created_share_id = share_id
                    raise err from None
        except AppError:
            raise
        except (httpx.HTTPError, ValueError, TimeoutError):
            raise AppError("创建夸克云端分享失败，请稍后重试", 502, "ExternalServiceError") from None

    async def update_share(
        self,
        share_code: str,
        *,
        duration: int | None = None,
        receive_code: str | None = None,
        auto_fill_recv_code: bool | None = None,
    ) -> dict[str, Any]:
        raise AppError("夸克网盘暂不支持修改已有分享，请取消后重新创建", 400, "ValidationError")

    async def cancel_share(self, share_code: str) -> dict[str, Any]:
        code = (share_code or "").strip()
        if not _QUARK_SHARE_CODE_RE.fullmatch(code):
            raise AppError("夸克分享码无效", 400, "ValidationError")
        share_id = code
        if not _QUARK_SHARE_ID_RE.fullmatch(code):
            listing = await self.list_shares(offset=0, limit=100)
            matched = next(
                (item.get("share_id") for item in listing["items"] if item.get("share_code") == code and item.get("share_id")),
                None,
            )
            if not matched:
                raise AppError("未找到对应的夸克云端分享记录", 404, "NotFoundError")
            share_id = str(matched)

        try:
            async with asyncio.timeout(REQUEST_TIMEOUT_SECONDS), self as owner:
                assert owner._client is not None
                resp = await owner._client.post(
                    QUARK_SHARE_DELETE_ENDPOINT,
                    params={"pr": "ucpro", "fr": "pc"},
                    json={"share_ids": [share_id]},
                    headers=_quark_share_headers(self._cookie),
                )
        except AppError:
            raise
        except (httpx.HTTPError, ValueError, TimeoutError):
            raise AppError("取消夸克云端分享失败，请稍后重试", 502, "ExternalServiceError") from None

        _check_quark_share_response(resp, "取消夸克云端分享失败，请稍后重试")
        return {"share_code": code, "cancelled": True, "updated_at": int(time.time())}


# ---------------------------------------------------------------------------
# Plugin entrypoint
# ---------------------------------------------------------------------------

class QuarkCompanionAdapter(QuarkFileResourceAdapter):
    async def _download(self, resource, maximum):
        if type(maximum) is not int or not 0<maximum<=64*1024*1024:
            raise AppError('伴随文件大小限制无效',400)
        headers=dict(resource.headers)
        headers.update({'Cookie':self._cookie,'Referer':'https://pan.quark.cn/'})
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
        resource,_=await _resolve_quark_share_resource(self._client,parent_id=parent_id,file_id=file_id,
            share_code=share_code,receive_code=receive_code,cookie=self._cookie,user_agent=QUARK_PC_USER_AGENT,transport=self._transport)
        return await self._download(resource,maximum)


_STRM_PLAIN_FIELD_RE = re.compile(r'^[A-Za-z0-9._-]+$')
_STRM_B64_FIELD_RE = re.compile(r'^[A-Za-z0-9_-]+$')


def _strm_enc_field(value: object, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        raise ValueError('Invalid STRM field')
    if value == '':
        if allow_empty:
            return ''
        raise ValueError('Empty STRM field')
    if len(value) > 1024:
        raise ValueError('STRM field too long')
    if _STRM_PLAIN_FIELD_RE.fullmatch(value) is not None:
        return value
    encoded = base64.urlsafe_b64encode(value.encode('utf-8')).decode('ascii').rstrip('=')
    return '~' + encoded


def _strm_dec_field(encoded: str, *, allow_empty: bool = False) -> str:
    if type(encoded) is not str:
        raise ValueError('Invalid STRM field')
    if encoded == '':
        if allow_empty:
            return ''
        raise ValueError('Empty STRM field')
    if encoded.startswith('~'):
        b64 = encoded[1:]
        if not b64 or _STRM_B64_FIELD_RE.fullmatch(b64) is None:
            raise ValueError('Invalid encoded STRM field')
        raw_bytes = base64.urlsafe_b64decode(b64 + '=' * (-len(b64) % 4))
        if base64.urlsafe_b64encode(raw_bytes).decode('ascii').rstrip('=') != b64:
            raise ValueError('Non-canonical STRM field')
        decoded = raw_bytes.decode('utf-8')
        if not decoded or len(decoded) > 1024:
            raise ValueError('Invalid decoded STRM field')
        return decoded
    if len(encoded) > 1024 or _STRM_PLAIN_FIELD_RE.fullmatch(encoded) is None:
        raise ValueError('Invalid plain STRM field')
    return encoded


# ---------------------------------------------------------------------------
# Quark peer file & peer move adapters (in-memory rapid/streaming upload)
# ---------------------------------------------------------------------------

_QUARK_DIRECT_MEM_LIMIT = 64 * 1024 * 1024
_QUARK_DEFAULT_PART_SIZE = 4 * 1024 * 1024
_QUARK_MAX_CHALLENGE_BYTES = 8 * 1024 * 1024
_QUARK_OSS_USER_AGENT = "aliyun-sdk-js/6.6.1 ..."
_QUARK_TRUSTED_UPLOAD_SUFFIXES = (".aliyuncs.com", ".quark.cn")
_QUARK_MAX_OSS_PARTS = 10_000


def _quark_json_headers(cookie: str, user_agent: str = QUARK_PC_USER_AGENT) -> dict[str, str]:
    return {
        "Cookie": cookie,
        "User-Agent": user_agent,
        "Referer": "https://pan.quark.cn/",
        "Origin": "https://pan.quark.cn",
        "Accept": "application/json",
        "Content-Type": "application/json;charset=UTF-8",
    }


def _quark_node_dict(file_id: str, parent_id: str, name: str, is_dir: bool, size_bytes: int) -> dict[str, Any]:
    return {
        "file_id": str(file_id),
        "parent_id": str(parent_id),
        "name": str(name),
        "is_dir": bool(is_dir),
        "size_bytes": max(0, int(size_bytes or 0)),
        "sha1": "",
        "pickcode": "",
    }


def _quark_parse_range(byte_range: object) -> tuple[int, int]:
    if not isinstance(byte_range, str):
        raise AppError("不支持的文件校验范围", 400, "ValidationError")
    match = re.fullmatch(r"(\d{1,20})-(\d{1,20})", byte_range.strip())
    if not match:
        raise AppError("不支持的文件校验范围", 400, "ValidationError")
    start, end = int(match.group(1)), int(match.group(2))
    if not 0 <= start <= end or end - start >= _QUARK_MAX_CHALLENGE_BYTES:
        raise AppError("不支持的文件校验范围", 400, "ValidationError")
    return start, end


def _quark_validate_source_url(url: object) -> str:
    if not isinstance(url, str) or not url.strip():
        raise AppError("源文件地址无效", 502, "ExternalServiceError")
    parsed = urlsplit(url.strip())
    if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password:
        raise AppError("源文件地址无效", 502, "ExternalServiceError")
    return url.strip()


def _quark_build_oss_upload_url(upload_url: str, bucket: str, obj_key: str) -> tuple[str, str]:
    raw_url = (upload_url or "").strip()
    if not raw_url:
        raise AppError("夸克上传地址缺失", 502, "ExternalServiceError")
    if "://" not in raw_url:
        raw_url = "https://" + raw_url
    parsed = urlsplit(raw_url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or not host or parsed.username or parsed.password:
        raise AppError("夸克上传地址无效", 502, "ExternalServiceError")
    if bucket and not host.startswith(f"{bucket.lower()}."):
        full_host = f"{bucket}.{host}"
    else:
        full_host = host
    if not full_host.lower().endswith(_QUARK_TRUSTED_UPLOAD_SUFFIXES):
        raise AppError("夸克上传域名不受信任", 502, "ExternalServiceError")
    clean_key = (obj_key or "").lstrip("/")
    if not clean_key or "\\" in clean_key or any(ord(c) < 32 for c in clean_key):
        raise AppError("夸克上传对象路径无效", 502, "ExternalServiceError")
    if any(seg == ".." for seg in clean_key.split("/")):
        raise AppError("夸克上传对象路径无效", 502, "ExternalServiceError")
    return f"https://{full_host}/{clean_key}", full_host


def _quark_encode_callback(callback: Any) -> str:
    if isinstance(callback, dict) and callback:
        return base64.b64encode(json.dumps(callback, separators=(",", ":")).encode("utf-8")).decode("ascii")
    if isinstance(callback, str):
        stripped = callback.strip()
        if not stripped:
            return ""
        if stripped.startswith("{"):
            return base64.b64encode(stripped.encode("utf-8")).decode("ascii")
        return stripped
    return ""


def _quark_complete_multipart_xml(parts: list[tuple[int, str]]) -> bytes:
    root = ET.Element("CompleteMultipartUpload")
    for part_num, etag in parts:
        part_el = ET.SubElement(root, "Part")
        ET.SubElement(part_el, "PartNumber").text = str(part_num)
        clean_etag = etag.strip().strip('"')
        ET.SubElement(part_el, "ETag").text = f'"{clean_etag}"'
    return ET.tostring(root, encoding="utf-8", xml_declaration=False)


def _quark_next_conflict_name(name: str, existing: dict[str, Any]) -> str:
    if name not in existing:
        return name
    dot = name.rfind(".")
    stem, ext = (name[:dot], name[dot:]) if dot > 0 else (name, "")
    counter = 1
    while True:
        candidate = f"{stem} ({counter}){ext}"
        if candidate not in existing:
            return candidate
        counter += 1


def _quark_temp_overwrite_name(name: str, existing: dict[str, Any]) -> str:
    dot = name.rfind(".")
    stem, ext = (name[:dot], name[dot:]) if dot > 0 else (name, "")
    while True:
        tag = f".hms-{secrets.token_hex(4)}"
        if len(tag) + len(ext) < 240:
            candidate = f"{stem[:240 - len(tag) - len(ext)]}{tag}{ext}"
        else:
            candidate = f"hms-tmp-{secrets.token_hex(8)}"
        if candidate != name and candidate not in existing:
            return candidate


def _quark_backup_overwrite_name(
    name: str,
    existing: dict[str, Any],
    *,
    exclude: set[str] | frozenset[str] = frozenset(),
) -> str:
    dot = name.rfind(".")
    stem, ext = (name[:dot], name[dot:]) if dot > 0 else (name, "")
    reserved = {name, *exclude}
    while True:
        tag = f".hms-bak-{uuid.uuid4().hex[:8]}"
        if len(tag) + len(ext) < 240:
            candidate = f"{stem[:240 - len(tag) - len(ext)]}{tag}{ext}"
        else:
            candidate = f"hms-bak-{uuid.uuid4().hex[:16]}"
        if candidate not in reserved and candidate not in existing:
            return candidate


def _quark_receipt(
    *,
    status: str,
    mode: str,
    parent_id: str,
    name: str,
    size_bytes: int,
    file_id: str = "",
    sha1: str = "",
    reason: str = "",
    message: str = "",
) -> dict[str, Any]:
    return {
        "status": status,
        "mode": mode,
        "reason": reason,
        "message": message,
        "file_id": file_id,
        "parent_id": parent_id,
        "name": name,
        "size_bytes": size_bytes,
        "sha1": sha1.upper() if sha1 else "",
        "pickcode": "",
    }


def _quark_safe_json(resp: httpx.Response) -> dict[str, Any]:
    try:
        parsed = resp.json()
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


class QuarkPeerFileAdapter(QuarkFileResourceAdapter):
    """Peer file reader adapter exposing stat/list/resolve/challenge for Quark."""

    async def stat_file(self, *, file_id: str, checkpoint) -> dict[str, Any]:
        checkpoint()
        fid_str = str(file_id or "")
        if fid_str == "0":
            return _quark_node_dict("0", "", "根目录", True, 0)
        if not re.fullmatch(r"0|[1-9][0-9]{0,24}", fid_str):
            raise AppError("夸克文件标识无效", 400, "ValidationError")
        raw_fid = self._mapper.from_numeric_id(fid_str)
        async with self as owner:
            assert owner._client is not None
            resp = await owner._client.get(
                "https://drive-pc.quark.cn/1/clouddrive/file/info",
                params={"pr": "ucpro", "fr": "pc", "fid": raw_fid},
                headers=_quark_json_headers(self._cookie),
            )
            checkpoint()
            body = _raise_for_quark_response(resp, default_msg="获取夸克文件信息失败")
            info = body.get("data")
            if not isinstance(info, dict) or not (info.get("file_name") or info.get("fid")):
                raise AppError("夸克文件或目录不存在", 404, "NotFoundError")
            actual_raw = str(info.get("fid") or raw_fid)
            num_fid = self._mapper.to_numeric_id(actual_raw)
            raw_pdir = str(info.get("pdir_fid") or "0")
            parent_num_id = self._mapper.to_numeric_id(raw_pdir) if raw_pdir and raw_pdir != "0" else "0"
            name = _clean_text(info.get("file_name") or "未命名") or "未命名"
            is_dir = bool(info.get("file_type") == 0 or info.get("dir") is True)
            size_bytes = 0 if is_dir else int(info.get("size") or 0)
            parent_meta = self._mapper.get_meta(parent_num_id)
            parent_path = parent_meta["path"] if parent_meta and parent_meta.get("path") else "/"
            item_path = f"{parent_path.rstrip('/')}/{name}"
            self._mapper.set_meta(num_fid, name=name, path=item_path, parent_id=parent_num_id)
            return _quark_node_dict(num_fid, parent_num_id, name, is_dir, size_bytes)

    async def list_children(self, *, parent_id: str, checkpoint) -> list[dict[str, Any]]:
        checkpoint()
        pid = str(parent_id or "0")
        rows = await self.browse(pid)
        checkpoint()
        return [
            _quark_node_dict(
                str(row["file_id"]),
                str(row.get("parent_id") or pid),
                str(row["name"]),
                bool(row.get("is_dir")),
                int(row.get("size_bytes") or 0),
            )
            for row in rows
        ]

    async def resolve(self, *, node: dict, user_agent: str, checkpoint) -> dict[str, Any]:
        checkpoint()
        file_id = str((node or {}).get("file_id") or "")
        parent_id = str((node or {}).get("parent_id") or "0")
        if not file_id:
            raise AppError("夸克文件标识无效", 400, "ValidationError")
        resource = await super().resolve(parent_id=parent_id, file_id=file_id, user_agent=QUARK_PC_USER_AGENT)
        checkpoint()
        return {
            "file_id": str(resource.file_id),
            "parent_id": str(resource.parent_id),
            "name": str(resource.name or (node or {}).get("name") or "file"),
            "size_bytes": int(resource.size_bytes or (node or {}).get("size_bytes") or 0),
            "url": resource.url,
            "headers": {
                "Cookie": self._cookie,
                "Referer": "https://pan.quark.cn/",
                "User-Agent": QUARK_PC_USER_AGENT,
            },
            "expires_at": resource.expires_at,
            "drive_type": "quark",
        }

    async def challenge(self, *, node: dict, challenge: dict, user_agent: str, checkpoint) -> str:
        if not isinstance(challenge, dict) or challenge.get("algorithm") != "sha1":
            raise AppError("不支持此文件校验方式", 400, "ValidationError")
        start, end = _quark_parse_range(challenge.get("range", ""))
        byte_range = f"{start}-{end}"
        expected_len = end - start + 1
        resource = await self.resolve(node=node, user_agent=user_agent, checkpoint=checkpoint)
        src_url = _quark_validate_source_url(resource.get("url"))
        checkpoint()
        headers = {**dict(resource.get("headers") or {}), "Range": f"bytes={byte_range}"}
        async with self as owner:
            assert owner._client is not None
            async with owner._client.stream("GET", src_url, headers=headers, follow_redirects=False) as response:
                content_range = response.headers.get("content-range", "").split("/")[0].strip().lower()
                if response.status_code != 206 or content_range != f"bytes {byte_range}":
                    raise AppError("源文件分片校验读取失败", 502, "ExternalServiceError")
                content = bytearray()
                async for chunk in response.aiter_bytes():
                    checkpoint()
                    content.extend(chunk)
                    if len(content) > _QUARK_MAX_CHALLENGE_BYTES:
                        raise AppError("源文件分片校验大小超出限制", 502, "ExternalServiceError")
        if len(content) != expected_len:
            raise AppError("源文件分片校验长度不匹配", 502, "ExternalServiceError")
        checkpoint()
        return hashlib.sha1(content).hexdigest().upper()


class QuarkPeerMoveAdapter(QuarkReadAdapter):
    """Peer move adapter uploading into Quark via instant hash check and in-memory OSS multipart."""

    async def _create_folder(self, client: httpx.AsyncClient, raw_parent: str, name: str, parent_num_id: str, checkpoint) -> str:
        resp = await client.post(
            "https://drive-pc.quark.cn/1/clouddrive/file?pr=ucpro&fr=pc",
            json={"pdir_fid": raw_parent, "file_name": name, "dir_path": "", "dir_init_lock": False},
            headers=_quark_json_headers(self._cookie),
        )
        checkpoint()
        body = _raise_for_quark_response(resp, default_msg="创建夸克目录失败")
        data = body.get("data") if isinstance(body.get("data"), dict) else {}
        raw_fid = str(data.get("fid") or "")
        if not raw_fid:
            raise AppError("创建夸克目录未返回标识", 502, "ExternalServiceError")
        num_fid = self._mapper.to_numeric_id(raw_fid)
        parent_meta = self._mapper.get_meta(parent_num_id)
        parent_path = parent_meta["path"] if parent_meta and parent_meta.get("path") else "/"
        item_path = f"{parent_path.rstrip('/')}/{name}"
        self._path_cache[num_fid] = item_path
        self._mapper.set_meta(num_fid, name=name, path=item_path, parent_id=parent_num_id)
        return num_fid

    async def _delete_files(self, client: httpx.AsyncClient, raw_fids: list[str]) -> None:
        resp = await client.post(
            "https://drive-pc.quark.cn/1/clouddrive/file/delete?pr=ucpro&fr=pc",
            json={"action_type": 2, "filelist": raw_fids, "exclude_fids": []},
            headers=_quark_json_headers(self._cookie),
        )
        _raise_for_quark_response(resp, default_msg="删除夸克文件失败")

    async def _rename_file(self, client: httpx.AsyncClient, raw_fid: str, new_name: str) -> None:
        resp = await client.post(
            "https://drive-pc.quark.cn/1/clouddrive/file/rename?pr=ucpro&fr=pc",
            json={"fid": raw_fid, "file_name": new_name},
            headers=_quark_json_headers(self._cookie),
        )
        _raise_for_quark_response(resp, default_msg="重命名夸克文件失败")

    async def _upload_auth(self, client: httpx.AsyncClient, task_id: str, auth_info: str, auth_meta: str) -> str:
        resp = await client.post(
            "https://drive-pc.quark.cn/1/clouddrive/file/upload/auth?pr=ucpro&fr=pc",
            json={"task_id": task_id, "auth_info": auth_info, "auth_meta": auth_meta},
            headers=_quark_json_headers(self._cookie),
        )
        body = _raise_for_quark_response(resp, default_msg="获取夸克上传签名失败")
        data = body.get("data") if isinstance(body.get("data"), dict) else {}
        auth_key = str(data.get("auth_key") or "")
        if not auth_key:
            raise AppError("获取夸克上传签名失败", 502, "ExternalServiceError")
        return auth_key

    async def _upload_part(
        self,
        client: httpx.AsyncClient,
        *,
        task_id: str,
        auth_info: str,
        bucket: str,
        obj_key: str,
        upload_id: str,
        upload_base_url: str,
        part_num: int,
        data: bytes,
        checkpoint,
    ) -> str:
        date_str = formatdate(usegmt=True)
        auth_meta = (
            f"PUT\n\napplication/octet-stream\n{date_str}\n"
            f"x-oss-date:{date_str}\n"
            f"x-oss-user-agent:{_QUARK_OSS_USER_AGENT}\n"
            f"/{bucket}/{obj_key}?partNumber={part_num}&uploadId={upload_id}"
        )
        auth_key = await self._upload_auth(client, task_id, auth_info, auth_meta)
        part_url = f"{upload_base_url}?partNumber={part_num}&uploadId={upload_id}"
        resp = await client.put(
            part_url,
            content=data,
            headers={
                "Authorization": auth_key,
                "Content-Type": "application/octet-stream",
                "x-oss-date": date_str,
                "x-oss-user-agent": _QUARK_OSS_USER_AGENT,
                "Referer": "https://pan.quark.cn/",
            },
            follow_redirects=False,
        )
        if not 200 <= resp.status_code < 300:
            raise AppError(f"夸克分片上传失败（HTTP {resp.status_code}）", 502, "ExternalServiceError")
        etag = resp.headers.get("etag") or resp.headers.get("ETag") or ""
        if not etag:
            raise AppError("夸克分片上传未返回 ETag", 502, "ExternalServiceError")
        checkpoint()
        return etag

    async def _complete_multipart(
        self,
        client: httpx.AsyncClient,
        *,
        task_id: str,
        auth_info: str,
        bucket: str,
        obj_key: str,
        upload_id: str,
        upload_base_url: str,
        callback: Any,
        parts: list[tuple[int, str]],
        checkpoint,
    ) -> None:
        xml_bytes = _quark_complete_multipart_xml(parts)
        content_md5 = base64.b64encode(hashlib.md5(xml_bytes).digest()).decode("ascii")
        date_str = formatdate(usegmt=True)
        oss_headers: dict[str, str] = {
            "x-oss-date": date_str,
            "x-oss-user-agent": _QUARK_OSS_USER_AGENT,
        }
        callback_b64 = _quark_encode_callback(callback)
        if callback_b64:
            oss_headers["x-oss-callback"] = callback_b64
        canon_headers = "\n".join(f"{k}:{oss_headers[k]}" for k in sorted(oss_headers))
        auth_meta = (
            f"POST\n{content_md5}\napplication/xml\n{date_str}\n"
            f"{canon_headers}\n"
            f"/{bucket}/{obj_key}?uploadId={upload_id}"
        )
        auth_key = await self._upload_auth(client, task_id, auth_info, auth_meta)
        post_headers = {
            "Authorization": auth_key,
            "Content-Type": "application/xml",
            "Content-MD5": content_md5,
            **oss_headers,
            "Referer": "https://pan.quark.cn/",
        }
        resp = await client.post(
            f"{upload_base_url}?uploadId={upload_id}",
            content=xml_bytes,
            headers=post_headers,
            follow_redirects=False,
        )
        if not 200 <= resp.status_code < 300:
            raise AppError(f"夸克分片合并失败（HTTP {resp.status_code}）", 502, "ExternalServiceError")
        checkpoint()

    async def _stat_file_with_client(
        self,
        client: httpx.AsyncClient,
        raw_fid: str,
        checkpoint,
    ) -> dict[str, Any]:
        resp = await client.get(
            "https://drive-pc.quark.cn/1/clouddrive/file/info",
            params={"pr": "ucpro", "fr": "pc", "fid": raw_fid},
            headers=_quark_json_headers(self._cookie),
        )
        checkpoint()
        body = _raise_for_quark_response(resp, default_msg="获取夸克文件信息失败")
        info = body.get("data")
        if not isinstance(info, dict) or not (info.get("file_name") or info.get("fid")):
            raise AppError("夸克文件或目录不存在", 404, "NotFoundError")
        actual_raw = str(info.get("fid") or raw_fid)
        num_fid = self._mapper.to_numeric_id(actual_raw)
        raw_pdir = str(info.get("pdir_fid") or "0")
        parent_num_id = self._mapper.to_numeric_id(raw_pdir) if raw_pdir and raw_pdir != "0" else "0"
        name = _clean_text(info.get("file_name") or "未命名") or "未命名"
        is_dir = bool(info.get("file_type") == 0 or info.get("dir") is True)
        raw_size = info.get("size")
        if is_dir:
            size_bytes = 0
        elif isinstance(raw_size, bool):
            size_bytes = -1
        elif type(raw_size) is int and raw_size >= 0:
            size_bytes = raw_size
        elif isinstance(raw_size, str) and raw_size.isdigit():
            size_bytes = int(raw_size)
        else:
            size_bytes = -1
        node = _quark_node_dict(num_fid, parent_num_id, name, is_dir, max(0, size_bytes))
        if size_bytes < 0:
            node["size_bytes"] = -1
        sha1_val = str(info.get("sha1") or info.get("sha") or "").upper()
        if sha1_val:
            node["sha1"] = sha1_val
        parent_meta = self._mapper.get_meta(parent_num_id)
        parent_path = parent_meta["path"] if parent_meta and parent_meta.get("path") else "/"
        item_path = f"{parent_path.rstrip('/')}/{name}"
        self._mapper.set_meta(num_fid, name=name, path=item_path, parent_id=parent_num_id)
        return node

    async def stat_file(self, *, file_id: str, checkpoint) -> dict[str, Any]:
        checkpoint()
        fid_str = str(file_id or "")
        if fid_str == "0":
            return _quark_node_dict("0", "", "根目录", True, 0)
        if not re.fullmatch(r"0|[1-9][0-9]{0,24}", fid_str):
            raise AppError("夸克文件标识无效", 400, "ValidationError")
        raw_fid = self._mapper.from_numeric_id(fid_str)
        if self._client is not None:
            return await self._stat_file_with_client(self._client, raw_fid, checkpoint)
        async with _ClientOwner(None, transport=self._transport) as owner:
            assert owner._client is not None
            return await self._stat_file_with_client(owner._client, raw_fid, checkpoint)

    async def _verify_uploaded_file(
        self,
        *,
        file_id: str,
        parent_id: str,
        expected_name: str,
        expected_size: int,
        expected_sha1: str,
        exclude_ids: set[str] | frozenset[str] = frozenset(),
        checkpoint,
    ) -> dict[str, Any] | None:
        if not file_id or file_id in exclude_ids:
            return None
        try:
            info = await self.stat_file(file_id=file_id, checkpoint=checkpoint)
        except Exception as exc:
            if getattr(exc, "error_type", "") == "TaskCancelled":
                raise
            return None
        if not isinstance(info, dict) or info.get("is_dir"):
            return None
        actual_id = str(info.get("file_id") or "")
        if not actual_id or actual_id != file_id or actual_id in exclude_ids:
            return None
        if str(info.get("parent_id") or "") != parent_id:
            return None
        if str(info.get("name") or "") != expected_name:
            return None
        actual_size = info.get("size_bytes")
        if expected_size > 0 and (type(actual_size) is not int or actual_size != expected_size):
            return None
        actual_sha1 = str(info.get("sha1") or "").upper()
        if expected_sha1 and actual_sha1 and actual_sha1 != expected_sha1.upper():
            return None
        return info

    async def _find_file_id_by_name(
        self,
        parent_id: str,
        target_name: str,
        *,
        exclude_ids: set[str] | frozenset[str] = frozenset(),
        expected_size: int = 0,
    ) -> str:
        try:
            rows = await self.browse(parent_id)
        except Exception as exc:
            if getattr(exc, "error_type", "") == "TaskCancelled":
                raise
            return ""
        for row in rows:
            if row.get("is_dir") or row.get("name") != target_name:
                continue
            fid = str(row.get("file_id") or "")
            if not fid or fid in exclude_ids:
                continue
            if expected_size > 0:
                raw_size = row.get("size_bytes")
                if type(raw_size) is not int or raw_size != expected_size:
                    continue
            return fid
        return ""

    async def _finalize_overwrite(
        self,
        client: httpx.AsyncClient,
        *,
        parent_id: str,
        upload_name: str,
        final_name: str,
        new_fid: str,
        overwrite_existing: dict[str, Any] | None,
        checkpoint,
        expected_size: int = 0,
        expected_sha1: str = "",
        existing_files: dict[str, Any] | None = None,
    ) -> str:
        if overwrite_existing is None:
            return new_fid
        old_num_id = str(overwrite_existing.get("file_id") or "")
        exclude_ids = {old_num_id} if old_num_id else frozenset()
        resolved_fid = new_fid or await self._find_file_id_by_name(
            parent_id,
            upload_name,
            exclude_ids=exclude_ids,
            expected_size=expected_size,
        )
        if not resolved_fid or not old_num_id or resolved_fid == old_num_id:
            return ""
        verified = await self._verify_uploaded_file(
            file_id=resolved_fid,
            parent_id=parent_id,
            expected_name=upload_name,
            expected_size=expected_size,
            expected_sha1=expected_sha1,
            exclude_ids=exclude_ids,
            checkpoint=checkpoint,
        )
        if verified is None:
            return ""
        backup_name = _quark_backup_overwrite_name(
            final_name,
            existing_files if isinstance(existing_files, dict) else {},
            exclude={upload_name},
        )
        raw_old = self._mapper.from_numeric_id(old_num_id)
        raw_new = self._mapper.from_numeric_id(resolved_fid)
        checkpoint()
        await self._rename_file(client, raw_old, backup_name)
        checkpoint()
        try:
            await self._rename_file(client, raw_new, final_name)
        except Exception:
            try:
                await self._rename_file(client, raw_old, final_name)
            except Exception:
                pass
            raise
        checkpoint()
        after = await self._verify_uploaded_file(
            file_id=resolved_fid,
            parent_id=parent_id,
            expected_name=final_name,
            expected_size=expected_size,
            expected_sha1=expected_sha1,
            exclude_ids=exclude_ids,
            checkpoint=checkpoint,
        )
        if after is None:
            try:
                await self._rename_file(client, raw_new, upload_name)
            except Exception:
                pass
            try:
                await self._rename_file(client, raw_old, final_name)
            except Exception:
                pass
            return ""
        checkpoint()
        try:
            await self._delete_files(client, [raw_old])
        except Exception as exc:
            if getattr(exc, "error_type", "") == "TaskCancelled":
                raise
        return resolved_fid

    async def _confirm_and_finalize(
        self,
        client: httpx.AsyncClient,
        *,
        parent_id: str,
        upload_name: str,
        final_name: str,
        raw_new_fid: str,
        expected_size: int,
        expected_sha1: str,
        overwrite_existing: dict[str, Any] | None,
        existing_files: dict[str, Any] | None,
        checkpoint,
        mode: str,
        receipt_sha1: str = "",
    ) -> dict[str, Any]:
        old_num_id = str(overwrite_existing.get("file_id") or "") if overwrite_existing is not None else ""
        exclude_ids = {old_num_id} if old_num_id else frozenset()
        new_fid = self._mapper.to_numeric_id(raw_new_fid) if raw_new_fid else ""
        if not new_fid:
            new_fid = await self._find_file_id_by_name(
                parent_id,
                upload_name,
                exclude_ids=exclude_ids,
                expected_size=expected_size,
            )
        if not new_fid or (old_num_id and new_fid == old_num_id):
            return _quark_receipt(
                status="failed",
                mode="failed",
                parent_id=parent_id,
                name=final_name,
                size_bytes=expected_size,
                sha1=receipt_sha1,
                reason="unverified_new_file",
                message="新上传文件未通过核验，已保留原文件",
            )
        if overwrite_existing is not None:
            try:
                final_fid = await self._finalize_overwrite(
                    client,
                    parent_id=parent_id,
                    upload_name=upload_name,
                    final_name=final_name,
                    new_fid=new_fid,
                    overwrite_existing=overwrite_existing,
                    checkpoint=checkpoint,
                    expected_size=expected_size,
                    expected_sha1=expected_sha1,
                    existing_files=existing_files,
                )
            except Exception as exc:
                if getattr(exc, "error_type", "") == "TaskCancelled":
                    raise
                return _quark_receipt(
                    status="failed",
                    mode="failed",
                    parent_id=parent_id,
                    name=final_name,
                    size_bytes=expected_size,
                    sha1=receipt_sha1,
                    reason="overwrite_failed",
                    message="覆盖替换重命名失败，已尝试保留原文件",
                )
            if not final_fid or final_fid == old_num_id:
                return _quark_receipt(
                    status="failed",
                    mode="failed",
                    parent_id=parent_id,
                    name=final_name,
                    size_bytes=expected_size,
                    sha1=receipt_sha1,
                    reason="unverified_new_file",
                    message="新上传文件未通过核验，已保留原文件",
                )
            new_fid = final_fid
        else:
            verified = await self._verify_uploaded_file(
                file_id=new_fid,
                parent_id=parent_id,
                expected_name=upload_name,
                expected_size=expected_size,
                expected_sha1=expected_sha1,
                exclude_ids=exclude_ids,
                checkpoint=checkpoint,
            )
            if verified is None:
                return _quark_receipt(
                    status="failed",
                    mode="failed",
                    parent_id=parent_id,
                    name=final_name,
                    size_bytes=expected_size,
                    sha1=receipt_sha1,
                    reason="unverified_new_file",
                    message="新上传文件未通过核验，已保留原文件",
                )
        return _quark_receipt(
            status="succeeded",
            mode=mode,
            parent_id=parent_id,
            name=final_name,
            size_bytes=expected_size,
            file_id=new_fid,
            sha1=receipt_sha1,
        )

    async def ensure_folder(self, *, parent_id: str, name: str, checkpoint) -> tuple[str, bool]:
        checkpoint()
        pid = str(parent_id or "0")
        if not re.fullmatch(r"0|[1-9][0-9]{0,24}", pid):
            raise AppError("目录标识无效", 400, "ValidationError")
        clean_name = _clean_text(name)
        if not clean_name:
            raise AppError("目录名称无效", 400, "ValidationError")
        rows = await self.browse(pid)
        for row in rows:
            if row.get("is_dir") and row.get("name") == clean_name:
                return str(row["file_id"]), False
        raw_parent = self._mapper.from_numeric_id(pid)
        async with self as owner:
            assert owner._client is not None
            folder_id = await self._create_folder(owner._client, raw_parent, clean_name, pid, checkpoint)
        checkpoint()
        return folder_id, True

    async def list_existing_files(self, *, parent_id: str, checkpoint) -> dict[str, dict[str, Any]]:
        checkpoint()
        pid = str(parent_id or "0")
        rows = await self.browse(pid)
        existing: dict[str, dict[str, Any]] = {}
        for row in rows:
            if row.get("is_dir"):
                continue
            name = row.get("name")
            if isinstance(name, str) and name:
                existing[name] = _quark_node_dict(str(row["file_id"]), pid, name, False, int(row.get("size_bytes") or 0))
        return existing

    async def rapid_transfer_file(
        self,
        *,
        target: dict,
        parent_id: str,
        challenge,
        checkpoint,
        conflict_policy: str = "skip",
        existing_files: dict[str, dict] | None = None,
        download=None,
        allow_direct_fallback: bool = False,
    ) -> dict[str, Any]:
        del challenge, allow_direct_fallback
        pid = str(parent_id or "0")
        raw_name = target.get("name") if isinstance(target, dict) else ""
        raw_size = target.get("size_bytes") if isinstance(target, dict) else 0
        size_bytes = raw_size if type(raw_size) is int and raw_size > 0 else 0
        name = _clean_text(str(raw_name or ""))
        if not re.fullmatch(r"0|[1-9][0-9]{0,24}", pid) or not name or size_bytes <= 0:
            return _quark_receipt(
                status="failed",
                mode="failed",
                parent_id=pid,
                name=name or str(raw_name or ""),
                size_bytes=size_bytes,
                reason="invalid_target",
                message="缺少有效的文件名、大小或目标目录",
            )
        if conflict_policy not in ("skip", "rename", "overwrite"):
            raise AppError("不支持的冲突处理策略", 400, "ValidationError")

        checkpoint()
        if existing_files is None:
            existing_files = await self.list_existing_files(parent_id=pid, checkpoint=checkpoint)
        final_name = name
        upload_name = name
        overwrite_existing: dict[str, Any] | None = None
        existing = existing_files.get(name) if isinstance(existing_files, dict) else None
        if existing is not None:
            if conflict_policy == "skip":
                return _quark_receipt(
                    status="skipped",
                    mode="skipped",
                    parent_id=pid,
                    name=name,
                    size_bytes=size_bytes,
                    file_id=str(existing.get("file_id") or ""),
                    reason="already_exists",
                    message="目标目录已存在同名文件",
                )
            if conflict_policy == "rename":
                final_name = _quark_next_conflict_name(name, existing_files)
                upload_name = final_name
            else:
                overwrite_existing = existing
                upload_name = _quark_temp_overwrite_name(name, existing_files)

        checksums = target.get("checksums") if isinstance(target, dict) and isinstance(target.get("checksums"), dict) else {}
        target_sha1 = str((target.get("sha1") if isinstance(target, dict) else "") or checksums.get("sha1") or "").upper()
        raw_parent = self._mapper.from_numeric_id(pid)
        mime_type = mimetypes.guess_type(upload_name)[0] or "application/octet-stream"
        now_ms = int(time.time() * 1000)

        async with self as owner:
            assert owner._client is not None
            client = owner._client
            pre_resp = await client.post(
                "https://drive-pc.quark.cn/1/clouddrive/file/upload/pre?pr=ucpro&fr=pc",
                json={
                    "ccp_hash_update": True,
                    "dir_name": "",
                    "file_name": upload_name,
                    "format_type": mime_type,
                    "l_created_at": now_ms,
                    "l_updated_at": now_ms,
                    "pdir_fid": raw_parent,
                    "size": size_bytes,
                },
                headers=_quark_json_headers(self._cookie),
            )
            checkpoint()
            pre_body = _quark_safe_json(pre_resp)
            pre_code = pre_body.get("code")
            pre_msg = str(pre_body.get("message") or pre_body.get("msg") or "")
            if pre_resp.status_code in (401, 403) or pre_code in (31001, 401, 403):
                raise AppError("夸克网盘登录凭据已失效或已过期，请前往设置重新登录", 400, "ConfigurationError")
            if pre_resp.status_code >= 400 or (pre_code is not None and pre_code not in (0, 200)):
                if pre_code == 32003 or "capacity limit" in pre_msg.lower():
                    return _quark_receipt(
                        status="failed",
                        mode="failed",
                        parent_id=pid,
                        name=final_name,
                        size_bytes=size_bytes,
                        reason="quota_exceeded",
                        message=pre_msg or "夸克网盘存储空间不足",
                    )
                reason = f"quark_error_{pre_code}" if pre_code not in (None, 0) else f"http_{pre_resp.status_code}"
                return _quark_receipt(
                    status="failed",
                    mode="failed",
                    parent_id=pid,
                    name=final_name,
                    size_bytes=size_bytes,
                    reason=reason,
                    message=pre_msg or f"夸克上传预处理失败（HTTP {pre_resp.status_code}）",
                )

            data = pre_body.get("data") if isinstance(pre_body.get("data"), dict) else {}
            if data.get("finish"):
                raw_new_fid = str(data.get("fid") or "")
                return await self._confirm_and_finalize(
                    client,
                    parent_id=pid,
                    upload_name=upload_name,
                    final_name=final_name,
                    raw_new_fid=raw_new_fid,
                    expected_size=size_bytes,
                    expected_sha1=target_sha1,
                    overwrite_existing=overwrite_existing,
                    existing_files=existing_files,
                    checkpoint=checkpoint,
                    mode="instant_reuse",
                )

            if download is None:
                return _quark_receipt(
                    status="failed",
                    mode="failed",
                    parent_id=pid,
                    name=final_name,
                    size_bytes=size_bytes,
                    reason="download_required",
                    message="夸克上传需要开启回源读取以计算摘要或上传文件",
                )

            task_id = str(data.get("task_id") or "")
            obj_key = str(data.get("obj_key") or "")
            upload_id = str(data.get("upload_id") or "")
            bucket = str(data.get("bucket") or "")
            upload_url = str(data.get("upload_url") or "")
            auth_info = str(data.get("auth_info") or "")
            callback = data.get("callback")
            metadata = pre_body.get("metadata") if isinstance(pre_body.get("metadata"), dict) else {}
            raw_part_size = metadata.get("part_size") or data.get("part_size") or _QUARK_DEFAULT_PART_SIZE
            try:
                part_size = int(raw_part_size)
            except (TypeError, ValueError):
                part_size = _QUARK_DEFAULT_PART_SIZE
            if part_size < 1 or part_size > _QUARK_DIRECT_MEM_LIMIT:
                part_size = _QUARK_DEFAULT_PART_SIZE
            if size_bytes > part_size * _QUARK_MAX_OSS_PARTS:
                part_size = (size_bytes + _QUARK_MAX_OSS_PARTS - 1) // _QUARK_MAX_OSS_PARTS

            resource = await download()
            checkpoint()
            src_url = _quark_validate_source_url((resource or {}).get("url"))
            src_headers = dict((resource or {}).get("headers") or {})
            sha1_upper = ""
            parts: list[tuple[int, str]] = []

            if size_bytes <= _QUARK_DIRECT_MEM_LIMIT:
                buf = bytearray()
                md5_h = hashlib.md5()
                sha1_h = hashlib.sha1()
                async with client.stream("GET", src_url, headers=src_headers, follow_redirects=False) as src_resp:
                    if src_resp.status_code != 200:
                        return _quark_receipt(
                            status="failed",
                            mode="failed",
                            parent_id=pid,
                            name=final_name,
                            size_bytes=size_bytes,
                            reason="source_download_failed",
                            message=f"源文件读取失败（HTTP {src_resp.status_code}）",
                        )
                    async for chunk in src_resp.aiter_bytes(1024 * 1024):
                        checkpoint()
                        if len(buf) + len(chunk) > _QUARK_DIRECT_MEM_LIMIT:
                            return _quark_receipt(
                                status="failed",
                                mode="failed",
                                parent_id=pid,
                                name=final_name,
                                size_bytes=size_bytes,
                                reason="source_size_mismatch",
                                message="源文件大小超出内存直传限制",
                            )
                        buf.extend(chunk)
                        md5_h.update(chunk)
                        sha1_h.update(chunk)
                if len(buf) != size_bytes:
                    return _quark_receipt(
                        status="failed",
                        mode="failed",
                        parent_id=pid,
                        name=final_name,
                        size_bytes=size_bytes,
                        reason="source_size_mismatch",
                        message="源文件实际大小与元数据不一致",
                    )
                sha1_upper = sha1_h.hexdigest().upper()
                checkpoint()
                hash_resp = await client.post(
                    "https://drive-pc.quark.cn/1/clouddrive/file/update/hash?pr=ucpro&fr=pc",
                    json={"md5": md5_h.hexdigest(), "sha1": sha1_h.hexdigest(), "task_id": task_id},
                    headers=_quark_json_headers(self._cookie),
                )
                checkpoint()
                hash_body = _raise_for_quark_response(hash_resp, default_msg="夸克秒传哈希校验失败")
                hash_data = hash_body.get("data") if isinstance(hash_body.get("data"), dict) else {}
                if hash_data.get("finish"):
                    raw_new_fid = str(hash_data.get("fid") or data.get("fid") or "")
                    return await self._confirm_and_finalize(
                        client,
                        parent_id=pid,
                        upload_name=upload_name,
                        final_name=final_name,
                        raw_new_fid=raw_new_fid,
                        expected_size=size_bytes,
                        expected_sha1=sha1_upper or target_sha1,
                        overwrite_existing=overwrite_existing,
                        existing_files=existing_files,
                        checkpoint=checkpoint,
                        mode="instant_reuse",
                        receipt_sha1=sha1_upper,
                    )

                upload_base_url, _ = _quark_build_oss_upload_url(upload_url, bucket, obj_key)
                part_num = 1
                for offset in range(0, len(buf), part_size):
                    etag = await self._upload_part(
                        client,
                        task_id=task_id,
                        auth_info=auth_info,
                        bucket=bucket,
                        obj_key=obj_key,
                        upload_id=upload_id,
                        upload_base_url=upload_base_url,
                        part_num=part_num,
                        data=bytes(buf[offset:offset + part_size]),
                        checkpoint=checkpoint,
                    )
                    parts.append((part_num, etag))
                    part_num += 1
            else:
                upload_base_url, _ = _quark_build_oss_upload_url(upload_url, bucket, obj_key)
                chunk_buf = bytearray()
                part_num = 1
                total_sent = 0
                async with client.stream("GET", src_url, headers=src_headers, follow_redirects=False) as src_resp:
                    if src_resp.status_code != 200:
                        return _quark_receipt(
                            status="failed",
                            mode="failed",
                            parent_id=pid,
                            name=final_name,
                            size_bytes=size_bytes,
                            reason="source_download_failed",
                            message=f"源文件读取失败（HTTP {src_resp.status_code}）",
                        )
                    async for block in src_resp.aiter_bytes(1024 * 1024):
                        checkpoint()
                        chunk_buf.extend(block)
                        total_sent += len(block)
                        while len(chunk_buf) >= part_size:
                            piece = bytes(chunk_buf[:part_size])
                            del chunk_buf[:part_size]
                            etag = await self._upload_part(
                                client,
                                task_id=task_id,
                                auth_info=auth_info,
                                bucket=bucket,
                                obj_key=obj_key,
                                upload_id=upload_id,
                                upload_base_url=upload_base_url,
                                part_num=part_num,
                                data=piece,
                                checkpoint=checkpoint,
                            )
                            parts.append((part_num, etag))
                            part_num += 1
                if chunk_buf:
                    etag = await self._upload_part(
                        client,
                        task_id=task_id,
                        auth_info=auth_info,
                        bucket=bucket,
                        obj_key=obj_key,
                        upload_id=upload_id,
                        upload_base_url=upload_base_url,
                        part_num=part_num,
                        data=bytes(chunk_buf),
                        checkpoint=checkpoint,
                    )
                    parts.append((part_num, etag))
                if total_sent != size_bytes:
                    return _quark_receipt(
                        status="failed",
                        mode="failed",
                        parent_id=pid,
                        name=final_name,
                        size_bytes=size_bytes,
                        reason="source_size_mismatch",
                        message="源文件实际大小与元数据不一致",
                    )

            await self._complete_multipart(
                client,
                task_id=task_id,
                auth_info=auth_info,
                bucket=bucket,
                obj_key=obj_key,
                upload_id=upload_id,
                upload_base_url=upload_base_url,
                callback=callback,
                parts=parts,
                checkpoint=checkpoint,
            )
            fin_resp = await client.post(
                "https://drive-pc.quark.cn/1/clouddrive/file/upload/finish?pr=ucpro&fr=pc",
                json={"obj_key": obj_key, "task_id": task_id},
                headers=_quark_json_headers(self._cookie),
            )
            checkpoint()
            fin_body = _raise_for_quark_response(fin_resp, default_msg="夸克上传完成确认失败")
            fin_data = fin_body.get("data") if isinstance(fin_body.get("data"), dict) else {}
            raw_new_fid = str(fin_data.get("fid") or data.get("fid") or "")
            return await self._confirm_and_finalize(
                client,
                parent_id=pid,
                upload_name=upload_name,
                final_name=final_name,
                raw_new_fid=raw_new_fid,
                expected_size=size_bytes,
                expected_sha1=sha1_upper or target_sha1,
                overwrite_existing=overwrite_existing,
                existing_files=existing_files,
                checkpoint=checkpoint,
                mode="direct",
                receipt_sha1=sha1_upper,
            )

    async def move_file(self, *, target: dict, parent_id: str, download, challenge, checkpoint) -> dict[str, Any]:
        receipt = await self.rapid_transfer_file(
            target=target,
            parent_id=parent_id,
            challenge=challenge,
            checkpoint=checkpoint,
            conflict_policy="skip",
            download=download,
            allow_direct_fallback=True,
        )
        if receipt.get("status") == "failed":
            raise AppError(receipt.get("message") or "夸克文件迁移失败", 502, "ExternalServiceError")
        return receipt


# ---------------------------------------------------------------------------
# QuarkTV direct playback OAuth, token refresh, and share staging
# ---------------------------------------------------------------------------

QUARK_TV_API_BASE = "https://open-api-drive.quark.cn"
QUARK_TV_TOKEN_URL = "https://api.extscreen.com/quarkdrive/token"
QUARK_TV_CLIENT_ID = "d3194e61504e493eb6222857bccfed94"
QUARK_TV_SIGN_KEY = "kw2dvtd7p4t3pjl2d9ed9yc8yej8kw2d"
QUARK_TV_APP_VER = "1.8.2.2"
QUARK_TV_CHANNEL = "GENERAL"
QUARK_TV_USER_AGENT = (
    "Mozilla/5.0 (Linux; U; Android 13; zh-cn; M2004J7AC Build/UKQ1.231108.001) "
    "AppleWebKit/533.1 (KHTML, like Gecko) Mobile Safari/533.1"
)

_QUARK_TV_PENDING_QR_TTL_SECONDS = 180
_QUARK_TV_PENDING_QR_MAX_SIZE = 64
_QUARK_TV_STAGED_FID_TTL_SECONDS = 1800
_QUARK_TV_STAGED_FID_MAX_SIZE = 512
_QUARK_TV_CACHE_DIR_NAME = "HMS播放缓存"
_QUARK_TV_CACHE_DIR_MAX_SIZE = 64
_QUARK_TV_TOKEN_REFRESH_MARGIN_SECONDS = 300
_QUARK_TV_SHARE_BFS_MAX_DEPTH = 3
_QUARK_TV_SHARE_BFS_MAX_DIRS = 50
_QUARK_TV_LIST_MAX_PAGES = 20
_QUARK_TV_LIST_PAGE_SIZE = 100
_QUARK_TV_TASK_POLL_MAX_ATTEMPTS = 20
_QUARK_TV_TASK_POLL_INTERVAL_SECONDS = 0.25
_QUARK_TV_HEX_FID_RE = re.compile(r"^[0-9a-f]{32}$", re.IGNORECASE)

_QUARK_TV_STATE_LOCK = threading.Lock()
_QUARK_TV_PENDING_QR_BY_ACCOUNT: OrderedDict[str, dict[str, Any]] = OrderedDict()
_QUARK_TV_STAGED_FID_CACHE: OrderedDict[tuple[str, str, str], tuple[str, float]] = OrderedDict()
_QUARK_TV_CACHE_DIR_BY_ACCOUNT: OrderedDict[str, str] = OrderedDict()


def _quark_tv_sign_headers(method: str, pathname: str, device_id: str) -> tuple[dict[str, str], str]:
    ts = str(int(time.time() * 1000))
    req_id = hashlib.md5((device_id + ts).encode("utf-8")).hexdigest()
    token_raw = f"{method}&{pathname}&{ts}&{QUARK_TV_SIGN_KEY}"
    x_pan_token = hashlib.sha256(token_raw.encode("utf-8")).hexdigest()
    headers = {
        "User-Agent": QUARK_TV_USER_AGENT,
        "Accept": "application/json",
        "x-pan-tm": ts,
        "x-pan-token": x_pan_token,
        "x-pan-client-id": QUARK_TV_CLIENT_ID,
    }
    return headers, req_id


def _quark_tv_base_params(device_id: str, req_id: str) -> dict[str, str]:
    return {
        "req_id": req_id,
        "app_ver": QUARK_TV_APP_VER,
        "device_id": device_id,
        "device_brand": "Xiaomi",
        "platform": "tv",
        "device_name": "M2004J7AC",
        "device_model": "M2004J7AC",
        "build_device": "M2004J7AC",
        "build_product": "M2004J7AC",
        "device_gpu": "Adreno (TM) 550",
        "activity_rect": "{}",
        "channel": QUARK_TV_CHANNEL,
    }


def _quark_tv_decode_fid(file_id: str) -> str:
    cleaned = str(file_id or "").strip()
    if not cleaned:
        return ""
    if _QUARK_TV_HEX_FID_RE.fullmatch(cleaned):
        return cleaned.lower()
    try:
        decoded = str(global_numeric_mapper.from_numeric_id(cleaned) or "").strip()
        return decoded.lower() if _QUARK_TV_HEX_FID_RE.fullmatch(decoded) else ""
    except Exception:
        return ""


def _quark_tv_envelope_ok(body: Any) -> bool:
    if not isinstance(body, dict):
        return False
    code = body.get("code")
    status = body.get("status")
    return code in (None, 0, 200) and status in (None, 0, 200)


def _quark_tv_extract_expires_at(raw_expires_in: Any) -> int:
    if isinstance(raw_expires_in, bool):
        return 0
    try:
        ttl = int(raw_expires_in or 0)
    except (TypeError, ValueError):
        return 0
    return int(time.time()) + ttl if ttl > 0 else 0


async def _quark_tv_exchange_token(
    client: httpx.AsyncClient,
    *,
    device_id: str,
    code: str = "",
    refresh_token: str = "",
) -> dict[str, Any] | None:
    ts = str(int(time.time() * 1000))
    req_id = hashlib.md5((device_id + ts).encode("utf-8")).hexdigest()
    payload = _quark_tv_base_params(device_id, req_id)
    if code:
        payload["code"] = code
    elif refresh_token:
        payload["refresh_token"] = refresh_token
    else:
        return None
    try:
        resp = await client.post(
            QUARK_TV_TOKEN_URL,
            json=payload,
            headers={
                "User-Agent": QUARK_TV_USER_AGENT,
                "Accept": "application/json",
                "Content-Type": "application/json",
            },
        )
    except httpx.HTTPError:
        return None
    if resp.is_error:
        return None
    try:
        body = resp.json()
    except ValueError:
        return None
    if not _quark_tv_envelope_ok(body):
        return None
    data = body.get("data") if isinstance(body.get("data"), dict) else {}
    access_token = str(data.get("access_token") or "").strip()
    new_refresh = str(data.get("refresh_token") or "").strip() or (refresh_token.strip() if refresh_token else "")
    if not access_token or not new_refresh:
        return None
    return {
        "device_id": device_id,
        "access_token": access_token,
        "refresh_token": new_refresh,
        "expires_at": _quark_tv_extract_expires_at(data.get("expires_in")),
    }


def _quark_tv_prune_pending_locked(now_mono: float) -> None:
    expired = [
        key for key, entry in _QUARK_TV_PENDING_QR_BY_ACCOUNT.items()
        if float(entry.get("expires_at") or 0) <= now_mono
    ]
    for key in expired:
        _QUARK_TV_PENDING_QR_BY_ACCOUNT.pop(key, None)


def _quark_tv_get_staged_fid(key: tuple[str, str, str]) -> str:
    now_mono = time.monotonic()
    with _QUARK_TV_STATE_LOCK:
        entry = _QUARK_TV_STAGED_FID_CACHE.get(key)
        if not entry:
            return ""
        fid, exp = entry
        if exp <= now_mono or not _QUARK_TV_HEX_FID_RE.fullmatch(fid):
            _QUARK_TV_STAGED_FID_CACHE.pop(key, None)
            return ""
        _QUARK_TV_STAGED_FID_CACHE.move_to_end(key)
        return fid


def _quark_tv_set_staged_fid(key: tuple[str, str, str], fid: str) -> None:
    cleaned = str(fid or "").strip().lower()
    if not _QUARK_TV_HEX_FID_RE.fullmatch(cleaned):
        return
    with _QUARK_TV_STATE_LOCK:
        _set_bounded_cache(
            _QUARK_TV_STAGED_FID_CACHE,
            key,
            (cleaned, time.monotonic() + _QUARK_TV_STAGED_FID_TTL_SECONDS),
            _QUARK_TV_STAGED_FID_MAX_SIZE,
        )


def _quark_tv_pop_staged_fid(key: tuple[str, str, str]) -> None:
    with _QUARK_TV_STATE_LOCK:
        _QUARK_TV_STAGED_FID_CACHE.pop(key, None)


def _quark_tv_web_headers(cookie: str) -> dict[str, str]:
    return {
        "Cookie": cookie,
        "User-Agent": QUARK_PC_USER_AGENT,
        "Referer": "https://pan.quark.cn/",
        "Origin": "https://pan.quark.cn",
        "Accept": "application/json",
    }


def _quark_tv_is_dir(item: dict[str, Any]) -> bool:
    return bool(item.get("file_type") == 0 or item.get("dir") is True)


async def _quark_tv_list_owned_dir(
    client: httpx.AsyncClient,
    cookie: str,
    pdir_fid: str,
) -> tuple[list[dict[str, Any]] | None, str]:
    items_out: list[dict[str, Any]] = []
    seen_fids: set[str] = set()
    cur_cookie = cookie
    for page in range(1, _QUARK_TV_LIST_MAX_PAGES + 1):
        try:
            resp = await client.get(
                "https://drive-pc.quark.cn/1/clouddrive/file/sort",
                params={
                    "pr": "ucpro",
                    "fr": "pc",
                    "pdir_fid": pdir_fid,
                    "_page": page,
                    "_size": _QUARK_TV_LIST_PAGE_SIZE,
                    "_fetch_total": 1,
                    "_fetch_sub_dirs": 0,
                },
                headers=_quark_tv_web_headers(cur_cookie),
            )
        except httpx.HTTPError:
            return None, cur_cookie
        cur_cookie = _merge_cookie_str(cur_cookie, resp.headers.get_list("set-cookie"))
        if resp.is_error:
            return None, cur_cookie
        try:
            body = resp.json()
        except ValueError:
            return None, cur_cookie
        if not _quark_tv_envelope_ok(body):
            return None, cur_cookie
        data = body.get("data") if isinstance(body.get("data"), dict) else {}
        page_items = data.get("list")
        if not isinstance(page_items, list):
            return items_out, cur_cookie
        for it in page_items:
            if not isinstance(it, dict):
                continue
            fid = str(it.get("fid") or "").strip().lower()
            if fid and fid in seen_fids:
                continue
            if fid:
                seen_fids.add(fid)
            items_out.append(it)
        total = _extract_quark_total(body, data)
        if not page_items or len(page_items) < _QUARK_TV_LIST_PAGE_SIZE:
            break
        if total is not None and len(items_out) >= total:
            break
    return items_out, cur_cookie


async def _quark_tv_ensure_cache_dir(
    client: httpx.AsyncClient,
    account_id: str,
    cookie: str,
    *,
    bypass_cache: bool = False,
) -> tuple[str, str]:
    cur_cookie = cookie
    if not bypass_cache:
        with _QUARK_TV_STATE_LOCK:
            cached_dir = _QUARK_TV_CACHE_DIR_BY_ACCOUNT.get(account_id, "")
            if cached_dir and _QUARK_TV_HEX_FID_RE.fullmatch(cached_dir):
                _QUARK_TV_CACHE_DIR_BY_ACCOUNT.move_to_end(account_id)
                return cached_dir, cur_cookie

    root_items, cur_cookie = await _quark_tv_list_owned_dir(client, cur_cookie, "0")
    if root_items is not None:
        for it in root_items:
            if _quark_tv_is_dir(it) and str(it.get("file_name") or "") == _QUARK_TV_CACHE_DIR_NAME:
                fid = str(it.get("fid") or "").strip().lower()
                if _QUARK_TV_HEX_FID_RE.fullmatch(fid):
                    with _QUARK_TV_STATE_LOCK:
                        _set_bounded_cache(_QUARK_TV_CACHE_DIR_BY_ACCOUNT, account_id, fid, _QUARK_TV_CACHE_DIR_MAX_SIZE)
                    return fid, cur_cookie

    try:
        resp = await client.post(
            "https://drive-pc.quark.cn/1/clouddrive/file?pr=ucpro&fr=pc",
            json={
                "pdir_fid": "0",
                "file_name": _QUARK_TV_CACHE_DIR_NAME,
                "dir_path": "",
                "dir_init_lock": False,
            },
            headers=_quark_tv_web_headers(cur_cookie),
        )
    except httpx.HTTPError:
        return "", cur_cookie
    cur_cookie = _merge_cookie_str(cur_cookie, resp.headers.get_list("set-cookie"))
    if resp.is_error:
        return "", cur_cookie
    try:
        body = resp.json()
    except ValueError:
        return "", cur_cookie
    if not _quark_tv_envelope_ok(body):
        return "", cur_cookie
    data = body.get("data") if isinstance(body.get("data"), dict) else {}
    fid = str(data.get("fid") or "").strip().lower()
    if not _QUARK_TV_HEX_FID_RE.fullmatch(fid):
        return "", cur_cookie
    with _QUARK_TV_STATE_LOCK:
        _set_bounded_cache(_QUARK_TV_CACHE_DIR_BY_ACCOUNT, account_id, fid, _QUARK_TV_CACHE_DIR_MAX_SIZE)
    return fid, cur_cookie


def _quark_tv_match_cached_file(items: list[dict[str, Any]], file_name: str, size_bytes: int) -> str:
    if not file_name:
        return ""
    target_size = max(0, int(size_bytes or 0))
    for it in items:
        if _quark_tv_is_dir(it):
            continue
        if str(it.get("file_name") or "") != file_name:
            continue
        if target_size > 0 and _quark_share_to_int(it.get("size"), default=0) != target_size:
            continue
        fid = str(it.get("fid") or "").strip().lower()
        if _QUARK_TV_HEX_FID_RE.fullmatch(fid):
            return fid
    return ""


def _quark_tv_extract_saved_fid(data: dict[str, Any]) -> str:
    save_as = data.get("save_as")
    if not isinstance(save_as, dict):
        return ""
    top_fids = save_as.get("save_as_top_fids")
    if not isinstance(top_fids, list):
        return ""
    for candidate in top_fids:
        fid = str(candidate or "").strip().lower()
        if _QUARK_TV_HEX_FID_RE.fullmatch(fid):
            return fid
    return ""


async def _quark_tv_find_share_file(
    client: httpx.AsyncClient,
    cookie: str,
    *,
    share_code: str,
    stoken: str,
    raw_fid: str,
    file_name: str,
    size_bytes: int,
) -> tuple[str, str, str, str]:
    """BFS share directories (max 3 levels) returning (fid, pdir_fid, fid_token, cookie)."""
    cur_cookie = cookie
    queue: deque[tuple[str, int]] = deque([("0", 0)])
    visited: set[str] = set()
    target_size = max(0, int(size_bytes or 0))
    fallback: tuple[str, str, str] | None = None

    while queue and len(visited) < _QUARK_TV_SHARE_BFS_MAX_DIRS:
        pdir_fid, depth = queue.popleft()
        if pdir_fid in visited:
            continue
        visited.add(pdir_fid)
        for page in range(1, _QUARK_TV_LIST_MAX_PAGES + 1):
            try:
                resp = await client.get(
                    "https://drive-pc.quark.cn/1/clouddrive/share/sharepage/detail",
                    params={
                        "pr": "ucpro",
                        "fr": "pc",
                        "pwd_id": share_code,
                        "stoken": stoken,
                        "pdir_fid": pdir_fid,
                        "_page": page,
                        "_size": _QUARK_TV_LIST_PAGE_SIZE,
                    },
                    headers=_quark_tv_web_headers(cur_cookie),
                )
            except httpx.HTTPError:
                return "", "", "", cur_cookie
            cur_cookie = _merge_cookie_str(cur_cookie, resp.headers.get_list("set-cookie"))
            if resp.is_error:
                break
            try:
                body = resp.json()
            except ValueError:
                break
            if not _quark_tv_envelope_ok(body):
                break
            data = body.get("data") if isinstance(body.get("data"), dict) else {}
            items = data.get("list")
            if not isinstance(items, list) or not items:
                break
            for it in items:
                if not isinstance(it, dict):
                    continue
                it_fid = str(it.get("fid") or "").strip().lower()
                if not it_fid:
                    continue
                if _quark_tv_is_dir(it):
                    if depth < _QUARK_TV_SHARE_BFS_MAX_DEPTH and it_fid not in visited:
                        queue.append((it_fid, depth + 1))
                    continue
                it_token = str(it.get("share_fid_token") or "")
                if raw_fid and it_fid == raw_fid and _QUARK_TV_HEX_FID_RE.fullmatch(it_fid):
                    return it_fid, pdir_fid, it_token, cur_cookie
                if (
                    fallback is None
                    and file_name
                    and str(it.get("file_name") or "") == file_name
                    and (target_size <= 0 or _quark_share_to_int(it.get("size"), default=0) == target_size)
                    and _QUARK_TV_HEX_FID_RE.fullmatch(it_fid)
                ):
                    if not raw_fid:
                        return it_fid, pdir_fid, it_token, cur_cookie
                    fallback = (it_fid, pdir_fid, it_token)
            total = _extract_quark_total(body, data)
            if len(items) < _QUARK_TV_LIST_PAGE_SIZE or (total is not None and page * _QUARK_TV_LIST_PAGE_SIZE >= total):
                break

    if fallback is not None:
        return fallback[0], fallback[1], fallback[2], cur_cookie
    return "", "", "", cur_cookie


async def _quark_tv_stage_share_file(
    client: httpx.AsyncClient,
    *,
    account_id: str,
    web_cookie: str,
    share_code: str,
    receive_code: str,
    raw_fid: str,
    file_name: str,
    size_bytes: int,
) -> str:
    if not web_cookie or not web_cookie.strip() or not share_code:
        return ""
    cur_cookie, _refreshed = await _refresh_quark_puus_cookie(client, web_cookie.strip())
    cache_dir_fid = ""
    cache_items: list[dict[str, Any]] | None = None
    for attempt in range(2):
        cache_dir_fid, cur_cookie = await _quark_tv_ensure_cache_dir(
            client,
            account_id,
            cur_cookie,
            bypass_cache=(attempt > 0),
        )
        if not cache_dir_fid:
            return ""
        cache_items, cur_cookie = await _quark_tv_list_owned_dir(client, cur_cookie, cache_dir_fid)
        if cache_items is not None:
            break
        with _QUARK_TV_STATE_LOCK:
            _QUARK_TV_CACHE_DIR_BY_ACCOUNT.pop(account_id, None)
    if cache_items is None:
        return ""

    existing_fid = _quark_tv_match_cached_file(cache_items, file_name, size_bytes)
    if existing_fid:
        return existing_fid

    try:
        tok_resp = await client.post(
            "https://drive-pc.quark.cn/1/clouddrive/share/sharepage/token?pr=ucpro&fr=pc",
            json={"pwd_id": share_code, "passcode": receive_code or ""},
            headers=_quark_tv_web_headers(cur_cookie),
        )
    except httpx.HTTPError:
        return ""
    cur_cookie = _merge_cookie_str(cur_cookie, tok_resp.headers.get_list("set-cookie"))
    if tok_resp.is_error:
        return ""
    try:
        tok_body = tok_resp.json()
    except ValueError:
        return ""
    if not _quark_tv_envelope_ok(tok_body):
        return ""
    stoken = str(((tok_body.get("data") if isinstance(tok_body.get("data"), dict) else {}) or {}).get("stoken") or "")
    if not stoken:
        return ""

    target_fid, target_pdir, target_token, cur_cookie = await _quark_tv_find_share_file(
        client,
        cur_cookie,
        share_code=share_code,
        stoken=stoken,
        raw_fid=raw_fid,
        file_name=file_name,
        size_bytes=size_bytes,
    )
    if not target_fid:
        return ""

    save_payload: dict[str, Any] = {
        "pwd_id": share_code,
        "stoken": stoken,
        "to_pdir_fid": cache_dir_fid,
        "pdir_fid": target_pdir,
        "scene": "link",
        "fid_list": [target_fid],
        "fid_token_list": [target_token] if target_token else [],
    }
    try:
        save_resp = await client.post(
            "https://drive-pc.quark.cn/1/clouddrive/share/sharepage/save?pr=ucpro&fr=pc",
            json=save_payload,
            headers=_quark_tv_web_headers(cur_cookie),
        )
    except httpx.HTTPError:
        return ""
    cur_cookie = _merge_cookie_str(cur_cookie, save_resp.headers.get_list("set-cookie"))
    try:
        save_body = save_resp.json()
    except ValueError:
        return ""
    if not isinstance(save_body, dict):
        return ""
    save_code = save_body.get("code") if save_body.get("code") is not None else save_body.get("status")
    if save_code in (4100024, 23001) or "已保存" in str(save_body.get("message") or ""):
        refreshed_items, _cur_cookie = await _quark_tv_list_owned_dir(client, cur_cookie, cache_dir_fid)
        return _quark_tv_match_cached_file(refreshed_items or [], file_name, size_bytes)
    if save_resp.is_error or not _quark_tv_envelope_ok(save_body):
        return ""
    save_data = save_body.get("data") if isinstance(save_body.get("data"), dict) else {}
    direct_fid = _quark_tv_extract_saved_fid(save_data)
    if direct_fid:
        return direct_fid
    task_id = str(save_data.get("task_id") or save_body.get("task_id") or "").strip()
    if not task_id:
        refreshed_items, _cur_cookie = await _quark_tv_list_owned_dir(client, cur_cookie, cache_dir_fid)
        return _quark_tv_match_cached_file(refreshed_items or [], file_name, size_bytes)

    for idx in range(_QUARK_TV_TASK_POLL_MAX_ATTEMPTS):
        if idx > 0:
            await asyncio.sleep(_QUARK_TV_TASK_POLL_INTERVAL_SECONDS)
        try:
            task_resp = await client.get(
                "https://drive-pc.quark.cn/1/clouddrive/task",
                params={"pr": "ucpro", "fr": "pc", "task_id": task_id, "retry_index": idx},
                headers=_quark_tv_web_headers(cur_cookie),
            )
        except httpx.HTTPError:
            continue
        cur_cookie = _merge_cookie_str(cur_cookie, task_resp.headers.get_list("set-cookie"))
        if task_resp.is_error:
            continue
        try:
            task_body = task_resp.json()
        except ValueError:
            continue
        if not isinstance(task_body, dict):
            continue
        t_data = task_body.get("data") if isinstance(task_body.get("data"), dict) else {}
        t_status = t_data.get("status")
        if t_status == 2:
            saved_fid = _quark_tv_extract_saved_fid(t_data)
            if saved_fid:
                return saved_fid
            refreshed_items, _cur_cookie = await _quark_tv_list_owned_dir(client, cur_cookie, cache_dir_fid)
            return _quark_tv_match_cached_file(refreshed_items or [], file_name, size_bytes)
        if t_status == 3:
            return ""
    return ""


_QUARK_TV_RESOLUTION_PRIORITY: tuple[str, ...] = ("4k", "2k", "super", "high", "normal", "low")


def _quark_tv_pick_best_streaming_url(data: dict[str, Any]) -> str | None:
    raw_items = data.get("video_info")
    candidates: list[dict[str, Any]] = []
    if isinstance(raw_items, list):
        candidates.extend(it for it in raw_items if isinstance(it, dict))
    elif isinstance(raw_items, dict):
        candidates.append(raw_items)
    if not candidates:
        video_list = data.get("video_list")
        if isinstance(video_list, list):
            for entry in video_list:
                if not isinstance(entry, dict):
                    continue
                nested = entry.get("video_info")
                if isinstance(nested, dict):
                    merged = dict(nested)
                    if not merged.get("resolution") and entry.get("resolution"):
                        merged["resolution"] = entry.get("resolution")
                    candidates.append(merged)
                elif entry.get("url"):
                    candidates.append(entry)

    rank_map = {res: idx for idx, res in enumerate(_QUARK_TV_RESOLUTION_PRIORITY)}
    playable: list[tuple[tuple[int, int, float], str]] = []
    for item in candidates:
        url = item.get("url")
        if not isinstance(url, str) or not url.startswith("https://"):
            continue
        accessable = item.get("accessable")
        if accessable is False or accessable == 0:
            continue
        trans_status = str(item.get("trans_status") or "").strip().lower()
        if trans_status and trans_status != "success":
            continue
        res_key = str(item.get("resolution") or "").strip().lower()
        res_rank = rank_map.get(res_key, len(_QUARK_TV_RESOLUTION_PRIORITY))
        try:
            pixels = int(item.get("width") or 0) * int(item.get("height") or 0)
        except (TypeError, ValueError):
            pixels = 0
        try:
            bitrate = float(item.get("bitrate") or 0.0)
        except (TypeError, ValueError):
            bitrate = 0.0
        playable.append(((res_rank, -pixels, -bitrate), url))
    if not playable:
        return None
    playable.sort(key=lambda pair: pair[0])
    return playable[0][1]


def _quark_tv_is_token_invalid(body: dict[str, Any]) -> bool:
    status = body.get("status")
    errno = body.get("errno")
    err_info = str(body.get("error_info") or body.get("message") or "").lower()
    return (
        (status == -1 and errno in (10001, 11001))
        or "access token" in err_info
        or "token无效" in err_info
    )


async def _quark_tv_request_file_api(
    client: httpx.AsyncClient,
    auth: dict[str, Any],
    owned_fid: str,
    *,
    method: str,
) -> tuple[dict[str, Any] | None, bool]:
    pathname = "/file"
    headers, req_id = _quark_tv_sign_headers("GET", pathname, auth["device_id"])
    params = {
        **_quark_tv_base_params(auth["device_id"], req_id),
        "access_token": auth["access_token"],
        "method": method,
        "group_by": "source",
        "fid": owned_fid,
        "resolution": "low,normal,high,super,2k,4k",
        "support": "dolby_vision",
    }
    try:
        resp = await client.get(f"{QUARK_TV_API_BASE}{pathname}", params=params, headers=headers)
    except httpx.HTTPError:
        return None, False
    if resp.status_code in (401, 403):
        return None, True
    if resp.is_error:
        return None, False
    try:
        body = resp.json()
    except ValueError:
        return None, False
    if not isinstance(body, dict):
        return None, False
    if _quark_tv_is_token_invalid(body):
        return None, True
    status = body.get("status")
    errno = body.get("errno")
    if status not in (None, 0, 200) or errno not in (None, 0):
        return None, False
    data = body.get("data")
    if not isinstance(data, dict):
        return None, False
    return data, False


async def _quark_tv_request_streaming_url(
    client: httpx.AsyncClient,
    auth: dict[str, Any],
    owned_fid: str,
) -> tuple[str | None, bool]:
    data, token_invalid = await _quark_tv_request_file_api(client, auth, owned_fid, method="streaming")
    if token_invalid or data is None:
        return None, token_invalid
    return _quark_tv_pick_best_streaming_url(data), False


async def _quark_tv_request_download_url(
    client: httpx.AsyncClient,
    auth: dict[str, Any],
    owned_fid: str,
) -> tuple[str | None, bool]:
    data, token_invalid = await _quark_tv_request_file_api(client, auth, owned_fid, method="download")
    if token_invalid or data is None:
        return None, token_invalid
    dl_url = data.get("download_url") or data.get("url")
    if isinstance(dl_url, str) and dl_url.startswith("https://"):
        return dl_url, False
    return None, False


class QuarkPlugin:
    id = 'quark'
    name = '夸克网盘'
    kind = 'drive_adapter'
    version = '1.1.9'
    type_contract_version = 1
    sdk_version = 1
    content_types = ('video', 'anime', 'music', 'novel', 'book')
    resource_types = ('quark',)
    capabilities = (
        'resource_actions',
        'drive_read',
        'drive_index',
        'drive_login',
        'link_recognition',
        'linked_share_read',
        'share_update_watch',
        'owned_file_resource',
        'peer_files',
        'peer_move',
    )
    config_fields = ()
    login_apps = QUARK_LOGIN_APPS
    supports_cloud_share_edit = False
    login_devices = ()
    cookie_hint = '粘贴包含 __puus=... 的完整 Cookie'
    share_url_template = 'https://pan.quark.cn/s/{share_code}'
    share_code_query_param = 'pwd'
    share_durations = (-1, 7, 1)
    share_receive_code_pattern = r'^[A-Za-z0-9]{4}$'
    share_playback_account_mode_key = 'quark.share.account.pc'
    share_playback_account_mode_label = '夸克分享直连（PC）'
    share_playback_current_mode_key = 'quark.share.current.pc'
    direct_playback_auth_label = 'TV 直连授权'

    def __init__(self, config=None):
        self.config = config or {}

    @staticmethod
    def encode_strm_locator(target):
        if not isinstance(target, dict):
            return None
        kind = str(target.get('kind') or '').strip().lower()
        try:
            if kind == 'file':
                parent = _strm_enc_field(str(target.get('parent_id') or '0'))
                fid = _strm_enc_field(str(target.get('file_id') or ''))
                return f'f:{parent}:{fid}'
            if kind == 'share':
                sc = _strm_enc_field(str(target.get('share_code') or ''))
                rc = _strm_enc_field(str(target.get('receive_code') or ''), allow_empty=True)
                parent = _strm_enc_field(str(target.get('parent_id') or '0'))
                fid = _strm_enc_field(str(target.get('file_id') or ''))
                return f's:{sc}:{rc}:{parent}:{fid}'
        except ValueError:
            return None
        return None

    @staticmethod
    def decode_strm_locator(prefix, locator):
        if prefix not in {'s', 'd'} or type(locator) is not str or not locator or len(locator) > 4096:
            return None
        parts = locator.split(':')
        try:
            if parts[0] == 'f' and len(parts) == 3:
                return {
                    'kind': 'file',
                    'parent_id': _strm_dec_field(parts[1]),
                    'file_id': _strm_dec_field(parts[2]),
                }
            if parts[0] == 's' and len(parts) == 5:
                return {
                    'kind': 'share',
                    'share_code': _strm_dec_field(parts[1]),
                    'receive_code': _strm_dec_field(parts[2], allow_empty=True),
                    'parent_id': _strm_dec_field(parts[3]),
                    'file_id': _strm_dec_field(parts[4]),
                }
        except ValueError:
            return None
        return None

    @staticmethod
    def recognize_share_link(url: str, access_codes: tuple[str, ...] = ()) -> RecognitionMatch | None:
        return QuarkRecognitionProvider.recognize_share_link(url, access_codes)

    def resource_actions(self, resource):
        if resource.get('platform')=='quark' and resource.get('resource_kind')=='share' and resource.get('plugin_id')==self.id:
            return [{'action':a,'drive_type':'quark'} for a in ('transfer','organize')]
        return []

    def drive_adapters(self):
        return [{'key': 'quark', 'name': self.name, 'plugin_id': self.id, 'root_id':'0'}]

    def drive_login_adapters(self):
        return [{'key': 'quark', 'name': self.name, 'plugin_id': self.id, 'apps': list(self.login_apps)}]

    def read_adapter(self, cookie):
        return QuarkReadAdapter(cookie)

    def index_read_adapter(self, cookie, read_budget):
        return QuarkReadAdapter(cookie, read_budget=read_budget)

    def login_adapter(self):
        return QuarkLoginAdapter()

    @staticmethod
    def share_read_adapter():
        return QuarkShareReader()

    @staticmethod
    def share_scan_adapter(read_budget):
        return QuarkShareReader(read_budget=read_budget)

    @staticmethod
    def share_playback_adapter():
        return QuarkSharePlaybackAdapter()

    @staticmethod
    def registered_share_playback_adapter():
        return QuarkCurrentSharePlaybackAdapter()

    @staticmethod
    def file_resource_adapter(cookie):
        return QuarkFileResourceAdapter(cookie)

    @staticmethod
    def companion_adapter(cookie):
        return QuarkCompanionAdapter(cookie)

    @staticmethod
    def peer_file_adapter(cookie):
        return QuarkPeerFileAdapter(cookie)

    @staticmethod
    def peer_move_adapter(cookie):
        return QuarkPeerMoveAdapter(cookie)

    @staticmethod
    def transfer_capabilities():
        return ('file', 'directory', 'share')

    @staticmethod
    def transfer_adapter(cookie):
        return QuarkTransferAdapter(cookie)

    @staticmethod
    def cloud_share_adapter(cookie):
        return QuarkCloudShareAdapter(cookie)

    @staticmethod
    def parse_and_normalize_cookie(cookie):
        return parse_and_normalize_quark_cookie(cookie)

    @staticmethod
    def playback_profile(raw_cookie, *, user_agent=None):
        cleaned = (raw_cookie or '').strip()
        puus_parts = [p.strip() for p in cleaned.split(';') if p.strip().startswith('__puus=')]
        minimal = '; '.join(puus_parts) if puus_parts else cleaned
        return {
            'cookie': minimal,
            'full_cookie': cleaned,
            'user_agent': user_agent or QUARK_PC_USER_AGENT,
            'referer': 'https://pan.quark.cn/',
        }

    @staticmethod
    def needs_cookie_refresh(raw_cookie: str) -> bool:
        return _quark_needs_cookie_refresh(raw_cookie)

    @staticmethod
    async def refresh_cookie(raw_cookie: str, *, transport=None) -> str | None:
        return await refresh_quark_cookie(raw_cookie, transport=transport)

    @staticmethod
    async def direct_playback_auth_start(
        account_id: str,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> dict[str, Any]:
        acc_id = str(account_id or "").strip()
        if not acc_id:
            raise AppError("缺少账号标识", 400, "ValidationError")
        device_id = hashlib.md5(f"hms-quark-tv:{acc_id}:{time.time_ns()}".encode("utf-8")).hexdigest()
        pathname = "/oauth/authorize"
        headers, req_id = _quark_tv_sign_headers("GET", pathname, device_id)
        params = {
            **_quark_tv_base_params(device_id, req_id),
            "auth_type": "code",
            "client_id": QUARK_TV_CLIENT_ID,
            "scope": "netdisk",
            "qrcode": "1",
            "qr_width": "460",
            "qr_height": "460",
        }
        async with _ClientOwner(transport=transport) as owner:
            assert owner._client is not None
            try:
                resp = await owner._client.get(f"{QUARK_TV_API_BASE}{pathname}", params=params, headers=headers)
            except httpx.HTTPError:
                raise AppError("获取夸克 TV 授权二维码失败", 502, "ExternalServiceError") from None
        if resp.is_error:
            raise AppError("获取夸克 TV 授权二维码失败", 502, "ExternalServiceError")
        try:
            body = resp.json()
        except ValueError:
            raise AppError("获取夸克 TV 授权二维码失败", 502, "ExternalServiceError") from None
        if not _quark_tv_envelope_ok(body):
            raise AppError("获取夸克 TV 授权二维码失败", 502, "ExternalServiceError")
        data = body.get("data") if isinstance(body.get("data"), dict) else {}
        qr_data = body.get("qr_data") or data.get("qr_data")
        query_token = body.get("query_token") or data.get("query_token")
        if not isinstance(qr_data, str) or not qr_data or not isinstance(query_token, str) or not query_token:
            raise AppError("获取夸克 TV 授权二维码失败", 502, "ExternalServiceError")
        now_mono = time.monotonic()
        with _QUARK_TV_STATE_LOCK:
            _quark_tv_prune_pending_locked(now_mono)
            _set_bounded_cache(
                _QUARK_TV_PENDING_QR_BY_ACCOUNT,
                acc_id,
                {
                    "device_id": device_id,
                    "query_token": query_token,
                    "expires_at": now_mono + _QUARK_TV_PENDING_QR_TTL_SECONDS,
                },
                _QUARK_TV_PENDING_QR_MAX_SIZE,
            )
        return {"qrcode": qr_data, "expires_in": 120}

    @staticmethod
    async def direct_playback_auth_poll(
        account_id: str,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> dict[str, Any]:
        acc_id = str(account_id or "").strip()
        if not acc_id:
            return {"status": "expired"}
        now_mono = time.monotonic()
        with _QUARK_TV_STATE_LOCK:
            _quark_tv_prune_pending_locked(now_mono)
            pending = _QUARK_TV_PENDING_QR_BY_ACCOUNT.get(acc_id)
            if not pending:
                return {"status": "expired"}
            device_id = str(pending.get("device_id") or "")
            query_token = str(pending.get("query_token") or "")
        if not device_id or not query_token:
            with _QUARK_TV_STATE_LOCK:
                _QUARK_TV_PENDING_QR_BY_ACCOUNT.pop(acc_id, None)
            return {"status": "expired"}

        pathname = "/oauth/code"
        headers, req_id = _quark_tv_sign_headers("GET", pathname, device_id)
        params = {
            **_quark_tv_base_params(device_id, req_id),
            "client_id": QUARK_TV_CLIENT_ID,
            "scope": "netdisk",
            "query_token": query_token,
        }
        async with _ClientOwner(transport=transport) as owner:
            assert owner._client is not None
            try:
                resp = await owner._client.get(f"{QUARK_TV_API_BASE}{pathname}", params=params, headers=headers)
            except httpx.HTTPError:
                raise AppError("查询夸克 TV 授权状态失败", 502, "ExternalServiceError") from None
            if resp.is_error:
                raise AppError("查询夸克 TV 授权状态失败", 502, "ExternalServiceError")
            try:
                body = resp.json()
            except ValueError:
                raise AppError("查询夸克 TV 授权状态失败", 502, "ExternalServiceError") from None
            if not isinstance(body, dict):
                return {"status": "waiting"}
            data = body.get("data") if isinstance(body.get("data"), dict) else {}
            raw_code = body.get("code") if isinstance(body.get("code"), str) else data.get("code")
            code = raw_code.strip() if isinstance(raw_code, str) else ""
            if not code:
                if body.get("errno") in (10002, 10003):
                    with _QUARK_TV_STATE_LOCK:
                        _QUARK_TV_PENDING_QR_BY_ACCOUNT.pop(acc_id, None)
                    return {"status": "expired"}
                return {"status": "waiting"}

            auth_payload = await _quark_tv_exchange_token(
                owner._client,
                device_id=device_id,
                code=code,
            )
            with _QUARK_TV_STATE_LOCK:
                _QUARK_TV_PENDING_QR_BY_ACCOUNT.pop(acc_id, None)
            if auth_payload is None:
                raise AppError("夸克 TV 授权换票失败", 502, "ExternalServiceError")
            return {
                "status": "authorized",
                "auth": auth_payload,
                "expires_at": auth_payload["expires_at"],
            }

    @staticmethod
    async def resolve_direct_playback_url(
        *,
        auth: dict[str, Any],
        account_id: str,
        source_kind: str,
        web_cookie: str,
        file_id: str,
        file_name: str,
        size_bytes: int,
        share_code: str = "",
        receive_code: str = "",
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> dict[str, Any]:
        if not isinstance(auth, dict):
            return {"url": None, "auth": None}
        device_id = str(auth.get("device_id") or "").strip()
        refresh_token = str(auth.get("refresh_token") or "").strip()
        access_token = str(auth.get("access_token") or "").strip()
        raw_expires_at = auth.get("expires_at")
        expires_at = raw_expires_at if isinstance(raw_expires_at, int) and not isinstance(raw_expires_at, bool) else 0
        if not device_id or not refresh_token:
            return {"url": None, "auth": None}

        cur_auth: dict[str, Any] = {
            "device_id": device_id,
            "access_token": access_token,
            "refresh_token": refresh_token,
            "expires_at": expires_at,
        }
        updated_auth: dict[str, Any] | None = None
        is_owned = str(source_kind or "").strip().lower() == "owned"
        raw_fid = _quark_tv_decode_fid(file_id)
        if is_owned and not raw_fid:
            return {"url": None, "auth": None}
        if not is_owned and not str(share_code or "").strip():
            return {"url": None, "auth": None}

        acc_id = str(account_id or "").strip()
        sc = str(share_code or "").strip()
        rc = str(receive_code or "").strip()
        fname = str(file_name or "")
        fsize = max(0, int(size_bytes or 0))
        stage_key = (acc_id, sc, raw_fid or f"{fname}:{fsize}")

        async with _ClientOwner(transport=transport) as owner:
            assert owner._client is not None
            client = owner._client

            now = int(time.time())
            if not cur_auth["access_token"] or (
                cur_auth["expires_at"] > 0
                and cur_auth["expires_at"] <= now + _QUARK_TV_TOKEN_REFRESH_MARGIN_SECONDS
            ):
                refreshed = await _quark_tv_exchange_token(
                    client,
                    device_id=cur_auth["device_id"],
                    refresh_token=cur_auth["refresh_token"],
                )
                if refreshed is None:
                    return {"url": None, "auth": None}
                cur_auth = refreshed
                updated_auth = dict(refreshed)

            refreshed_on_invalid = False

            async def _call_with_refresh(fetcher, target_fid: str) -> tuple[str | None, bool]:
                nonlocal cur_auth, updated_auth, refreshed_on_invalid
                url, token_invalid = await fetcher(client, cur_auth, target_fid)
                if token_invalid and not refreshed_on_invalid:
                    refreshed_on_invalid = True
                    new_auth = await _quark_tv_exchange_token(
                        client,
                        device_id=cur_auth["device_id"],
                        refresh_token=cur_auth["refresh_token"],
                    )
                    if new_auth is None:
                        return None, True
                    cur_auth = new_auth
                    updated_auth = dict(new_auth)
                    url, token_invalid = await fetcher(client, cur_auth, target_fid)
                return url, token_invalid

            async def _resolve_with_refresh(target_fid: str) -> tuple[str | None, bool]:
                # Prefer method=streaming (highest playable resolution, avoids sp=100 open-ended download throttle).
                strm_url, token_invalid = await _call_with_refresh(_quark_tv_request_streaming_url, target_fid)
                if strm_url or token_invalid:
                    return strm_url, token_invalid
                return await _call_with_refresh(_quark_tv_request_download_url, target_fid)

            used_cached_stage = False
            if is_owned:
                owned_fid = raw_fid
            else:
                cached_fid = _quark_tv_get_staged_fid(stage_key)
                if cached_fid:
                    owned_fid = cached_fid
                    used_cached_stage = True
                else:
                    owned_fid = await _quark_tv_stage_share_file(
                        client,
                        account_id=acc_id,
                        web_cookie=web_cookie,
                        share_code=sc,
                        receive_code=rc,
                        raw_fid=raw_fid,
                        file_name=fname,
                        size_bytes=fsize,
                    )
                    if owned_fid:
                        _quark_tv_set_staged_fid(stage_key, owned_fid)

            if not owned_fid:
                return {"url": None, "auth": updated_auth}

            dl_url, token_invalid = await _resolve_with_refresh(owned_fid)
            if not dl_url and not is_owned and used_cached_stage and not token_invalid:
                _quark_tv_pop_staged_fid(stage_key)
                re_staged_fid = await _quark_tv_stage_share_file(
                    client,
                    account_id=acc_id,
                    web_cookie=web_cookie,
                    share_code=sc,
                    receive_code=rc,
                    raw_fid=raw_fid,
                    file_name=fname,
                    size_bytes=fsize,
                )
                if re_staged_fid:
                    _quark_tv_set_staged_fid(stage_key, re_staged_fid)
                    dl_url, _token_invalid = await _resolve_with_refresh(re_staged_fid)

            return {"url": dl_url, "auth": updated_auth}

    async def verify_cookie(self, cookie, *, transport=None):
        norm_cookie, uid = parse_and_normalize_quark_cookie(cookie)
        return await verify_quark_cookie_account(norm_cookie, uid, transport=transport)
