"""Bounded Perplexity transport and text rendering for the web tools."""

from ipaddress import ip_address
import json
import os
from urllib.parse import urlsplit

import requests

from utils.tool_args import get_bool


class WebError(ValueError):
    """An actionable web tool failure safe to show to the model."""


def public_url(url):
    """Only accept absolute HTTP(S) URLs without embedded credentials."""
    if not isinstance(url, str) or len(url) > 4096 or any(c.isspace() for c in url):
        return False
    try:
        parts = urlsplit(url)
        host = (parts.hostname or '').rstrip('.')
        if (not host or parts.scheme not in ('http', 'https') or parts.username is not None
                or parts.port not in (None, 80, 443) or '\\' in url or '%' in host):
            return False
    except ValueError:
        return False
    # No local DNS lookups. Perplexity, not this process, retrieves the URL.
    try:
        address = ip_address(host)
    except ValueError:
        return ('.' in host and not host.rsplit('.', 1)[-1].isdigit()
                and not host.endswith(('.local', '.internal', '.localhost', '.home.arpa')))
    return address.is_global and not address.is_multicast


def post(session, endpoint, payload, *, before_send=None):
    """Use only Perplexity settings, never credentials from the active chat model."""
    def setting(name):
        return session.get_option_from_provider(name, 'Perplexity')

    if not get_bool({'active': setting('active')}, 'active', False):
        raise WebError('Enable [Perplexity] active in config.ini to use web tools.')
    key = setting('api_key') or os.getenv('PERPLEXITY_API_KEY')
    if not key:
        raise WebError('Set PERPLEXITY_API_KEY or [Perplexity] api_key.')
    base = (setting('base_url') or 'https://api.perplexity.ai').rstrip('/')
    if base.endswith('/v1'):
        base = base[:-3]
    token = session.get_cancellation_token()
    if token and token.is_cancelled():
        raise InterruptedError('Web request cancelled')
    if before_send:
        before_send()
    try:
        with requests.post(base + endpoint, json=payload, stream=True, timeout=(8, 90),
                           allow_redirects=False, headers={'Authorization': f'Bearer {key}'}) as r:
            if r.status_code != 200:
                raise WebError(f'Perplexity {endpoint} returned HTTP {r.status_code}.')
            data = bytearray()
            for chunk in r.iter_content(65536):
                if token and token.is_cancelled():
                    raise InterruptedError('Web request cancelled')
                if len(data) + len(chunk) > 4_000_000:
                    raise WebError('Perplexity response exceeds the 4 MB download limit.')
                data.extend(chunk)
    except requests.RequestException as exc:
        raise WebError(f'Perplexity request failed ({type(exc).__name__}).') from None
    try:
        result = json.loads(data)
    except ValueError:
        raise WebError('Invalid JSON from Perplexity.') from None
    if not isinstance(result, dict) or result.get('error'):
        raise WebError('Invalid or failed Perplexity response.')
    return result


def _items(value):
    if not isinstance(value, list):
        raise WebError('Missing or malformed Perplexity results.')
    if any(not isinstance(item, dict) for item in value):
        raise WebError('Invalid item in Perplexity response.')
    return value


def _line(text, size):
    return ' '.join(str(text or '').split())[:size]


def ranked(data):
    """Keep snippets short so a lookup doesn't import entire pages."""
    rows = _items(data.get('results'))
    entries = []
    for row in rows[:5]:
        url = row.get('url')
        if public_url(url):
            title = _line(row.get('title'), 180)
            date = _line(row.get('date'), 32)
            snippet = _line(row.get('snippet'), 600)
            entries.append(f'[{len(entries)+1}] {title} {date}\n{url}\n{snippet}'.strip())
    if rows and not entries:
        raise WebError('Search returned no usable URLs.')
    return '\n\n'.join(entries) or 'No matching search results.'


def answer(data, citations):
    """Preserve the Agent API's source IDs, including across multiple search steps."""
    if data.get('status') not in (None, 'completed'):
        raise WebError('Perplexity did not complete the search.')
    messages, sources = [], {}
    for item in _items(data.get('output', [])):
        if item.get('type') == 'message':
            for part in _items(item.get('content')):
                if part.get('type') == 'output_text' and isinstance(part.get('text'), str):
                    messages.append(part['text'])
        elif citations and item.get('type') == 'search_results':
            for row in _items(item.get('results')):
                url = row.get('url')
                if public_url(url):
                    label = _line(row.get('id'), 32) or str(len(sources) + 1)
                    source = f'[{label}] {_line(row.get("title"), 120)} {url}'
                    sources.setdefault((label, url), source)
    text = '\n'.join(messages).strip() or data.get('output_text')
    if not isinstance(text, str) or not text.strip():
        raise WebError('Perplexity returned no answer.')
    if sources:
        text += '\n\nSources:\n' + '\n'.join(sources.values())
    return text


def page(data, url, offset, size):
    """Return one character range of a page, with an explicit continuation offset."""
    rows = _items(data.get('results'))
    if len(rows) != 1:
        raise WebError('Expected one page from Perplexity.')
    row = rows[0]
    status = row.get('status')
    if not isinstance(status, dict) or status.get('type') != 'ok':
        raise WebError('Perplexity could not fetch this page.')
    body = row.get('markdown')
    if not isinstance(body, str) or not body.strip():
        raise WebError('Page contains no readable Markdown.')
    if offset >= len(body):
        raise WebError(f'Offset out of range for {len(body)} characters.')
    end = min(len(body), offset + size)
    more = f' Next offset={end}.' if end < len(body) else ''
    metadata = row.get('metadata') or {}
    if isinstance(metadata, dict) and metadata.get('fetched_at'):
        url += f"\nFetched {_line(metadata['fetched_at'], 40)}"
    return f'{url}\nCharacters {offset}–{end} of {len(body)}.{more}\n\n{body[offset:end]}'
