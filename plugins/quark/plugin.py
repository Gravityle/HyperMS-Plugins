"""Self-contained Quark drive plugin package."""
from __future__ import annotations

import asyncio
import base64
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timezone
import io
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
                items = data.get("list") or []
                total = _extract_quark_total(body, data)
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
                if not items or len(items) < page_size or (total is not None and len(nodes) >= total):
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
                items = data.get("list") or []
                total = _extract_quark_total(body, data)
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
                if not items or len(items) < page_size or (total is not None and len(nodes) >= total):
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


class QuarkFileResourceAdapter(QuarkReadAdapter):
    """Adapter for obtaining direct playback/download URLs for owned files."""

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
                "Cookie": cookie,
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
            async with asyncio.timeout(REQUEST_TIMEOUT_SECONDS), self as owner:
                assert owner._client is not None
                headers = _quark_share_headers(self._cookie)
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

                pwd_resp = await owner._client.post(
                    QUARK_SHARE_PASSWORD_ENDPOINT,
                    params={"pr": "ucpro", "fr": "pc"},
                    json={"share_id": share_id},
                    headers=headers,
                )
                pwd_body = _check_quark_share_response(pwd_resp, "获取夸克分享链接失败")
                pdata = pwd_body.get("data") if isinstance(pwd_body.get("data"), dict) else {}
        except AppError:
            raise
        except (httpx.HTTPError, ValueError, TimeoutError):
            raise AppError("创建夸克云端分享失败，请稍后重试", 502, "ExternalServiceError") from None

        pwd_id = str(pdata.get("pwd_id") or "").strip()
        share_url = str(pdata.get("share_url") or "").strip()
        if not share_url and pwd_id:
            share_url = f"https://pan.quark.cn/s/{pwd_id}"
        passcode = str(pdata.get("passcode") or checked_code or "").strip()
        return {
            "share_code": pwd_id or share_id,
            "share_id": share_id,
            "share_url": share_url,
            "receive_code": passcode,
            "share_title": _clean_text(str(pdata.get("title") or title)) or title,
        }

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


class QuarkPlugin:
    id = 'quark'
    name = '夸克网盘'
    kind = 'drive_adapter'
    version = '1.1.1'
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
        'owned_file_resource',
    )
    config_fields = ()
    login_apps = QUARK_LOGIN_APPS
    share_playback_account_mode_key = 'quark.share.account.pc'
    share_playback_current_mode_key = 'quark.share.current.pc'

    def __init__(self, config=None):
        self.config = config or {}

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

    async def verify_cookie(self, cookie, *, transport=None):
        norm_cookie, uid = parse_and_normalize_quark_cookie(cookie)
        return await verify_quark_cookie_account(norm_cookie, uid, transport=transport)
