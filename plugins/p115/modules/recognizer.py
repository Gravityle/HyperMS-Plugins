"""Self-contained 115 share, magnet, and ED2K link recognizers."""
from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Callable
import unicodedata
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit

from hms.sdk.v1.drives import (
    CONFLICT,
    INVALID,
    LinkRecognitionError,
    RecognitionMatch,
)

_CREDENTIAL_KEYS = frozenset({
    'pwd', 'password', 'passcode', 'receive_code', 'code', '提取码', '访问码', '密码',
})


def _unsafe(value: str, *, prose=False, spaces=False):
    return '\\' in value or any(
        (unicodedata.category(c) in {'Cc', 'Cf', 'Cs'} and not (prose and c in '\n\r\t'))
        or (not prose and not spaces and c.isspace())
        for c in value
    )


def _access_code(pattern: str, values):
    values = tuple(values)
    if not values:
        return ''
    if any(not isinstance(value, str) or not re.fullmatch(pattern, value) for value in values):
        raise LinkRecognitionError(INVALID)
    if len(set(values)) != 1:
        raise LinkRecognitionError(CONFLICT)
    return values[0]


def _query_pairs(parsed):
    if re.search(r'%(?![A-Fa-f0-9]{2})', parsed.query):
        raise LinkRecognitionError(INVALID)
    return parse_qsl(parsed.query, keep_blank_values=True, errors='strict', max_num_fields=64)


def _share_authority(value, hosts):
    parsed = urlsplit(value)
    host = parsed.hostname or ''
    if (parsed.scheme.lower() not in {'http', 'https'}
            or parsed.netloc.lower() != host.lower()
            or host.lower() not in hosts
            or _unsafe(unquote(parsed.path, errors='strict'))):
        return None
    if _unsafe(value) or _unsafe(unquote(value, errors='strict'), spaces=True):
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
    query_parser: Callable = _query_pairs
    query_value_patterns: tuple[tuple[str, str], ...] = ()


def _recognize_share(value: str, codes: tuple[str, ...], rules: ShareRules):
    parsed = _share_authority(value, rules.hosts)
    if parsed is None:
        return None
    match = re.fullmatch(rules.path_pattern, parsed.path)
    if not match:
        return None
    pairs = rules.query_parser(parsed)
    collected = list(codes)
    for key, item in pairs:
        lowered = key.casefold()
        if lowered in _CREDENTIAL_KEYS:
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
    code = _access_code(rules.code_pattern, collected)
    canonical_pairs = [(key, item) for key, item in pairs if key.casefold() not in _CREDENTIAL_KEYS]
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


_ED2K_SPAN = re.compile(
    r'''ed2k://\|file\|[^|\r\n<>]+\|[0-9]+\|[A-Fa-f0-9]{32,40}\|/?[^\s<>"'，。；、“”‘’【】（）]*''',
    re.I,
)


def extract_ed2k_spans(text: str) -> tuple[tuple[int, int], ...]:
    return tuple((match.start(), match.end()) for match in _ED2K_SPAN.finditer(text))


def recognize_magnet_link(url: str, access_codes: tuple[str, ...] = ()) -> RecognitionMatch | None:
    if not url.lower().startswith('magnet:'):
        return None
    if _unsafe(url) or _unsafe(unquote(url, errors='strict'), spaces=True):
        return None
    parsed = urlsplit(url)
    if parsed.netloc or parsed.path or parsed.fragment:
        return None
    pairs = _query_pairs(parsed)
    hashes = [item for key, item in pairs if key.lower() == 'xt']
    if len(hashes) != 1 or not re.fullmatch(r'urn:btih:[A-Fa-f0-9]{40}', hashes[0], re.I):
        return None
    if access_codes:
        raise LinkRecognitionError(INVALID)
    normalized = 'magnet:?' + parsed.query
    return RecognitionMatch(normalized_url=normalized, content_key='magnet:' + normalized)


def recognize_ed2k_link(url: str, access_codes: tuple[str, ...] = ()) -> RecognitionMatch | None:
    if not url.lower().startswith('ed2k:'):
        return None
    if _unsafe(url, spaces=True) or _unsafe(unquote(url, errors='strict'), spaces=True):
        return None
    if not re.fullmatch(r'ed2k://\|file\|[^|]+\|[0-9]+\|[A-Fa-f0-9]{32,40}\|/?', url, re.I):
        return None
    if access_codes:
        raise LinkRecognitionError(INVALID)
    normalized = 'ed2k:' + url.split(':', 1)[1]
    return RecognitionMatch(normalized_url=normalized, content_key='ed2k:' + normalized)


RULES = ShareRules(
    content_platform='115',
    hosts=frozenset({'115cdn.com', '115.com', 'anxia.com'}),
    path_pattern=r'/s/([A-Za-z0-9]{4,11})/?',
    code_pattern=r'[A-Za-z0-9]{4}',
    code_key='password',
    allowed_query=frozenset({'password'}),
    canonical_scheme='https',
    canonical_host='115cdn.com',
    canonical_path='/s/{share_id}',
    fragment_code=True,
)


def recognize_share_link(url: str, access_codes: tuple[str, ...] = ()) -> RecognitionMatch | None:
    custom = re.fullmatch(
        r'115://(?:(?:s|share)/)?([A-Za-z0-9]{4,11})((?:\?[^\s<>"\']*)?(?:#[A-Za-z0-9]{4})?)',
        url,
        re.I,
    )
    if custom:
        url = 'https://115.com/s/' + custom[1] + custom[2]
    return _recognize_share(url, access_codes, RULES)
