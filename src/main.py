"""AI Content Changes Detector — Apify Actor (Python SDK v2/v3 async).

Production-grade web change monitor supporting Zero-Friction heuristic diffing
(no API key required) plus optional OpenRouter semantic AI analysis, persistent
Key-Value Store snapshots, regex noise filtering, keyword tracking, price delta
detection, smart Slack/Discord/generic webhook formatting, proxy fallback, and
Pay-Per-Event billing.
"""

from __future__ import annotations

import asyncio
import difflib
import hashlib
import json
import os
import re
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlparse

import httpx
from apify import Actor
from bs4 import BeautifulSoup

DEFAULT_STORE_NAME = 'ai-change-detector-state'
DEFAULT_WATCH_INSTRUCTION = (
    'Detect meaningful business changes such as pricing updates, new features, '
    'policy/ToS changes, or stock availability. Ignore ads, timestamps, and '
    'minor layout noise.'
)
DEFAULT_MODEL = 'google/gemma-4-31b-it:free'
FALLBACK_OPENROUTER_MODEL = 'openrouter/free'
OPENROUTER_API_URL = 'https://openrouter.ai/api/v1/chat/completions'

STRIP_TAGS = ('script', 'style', 'noscript', 'svg', 'nav', 'footer')
VALID_SEVERITIES = {'low', 'medium', 'high', 'critical'}
SEVERITY_RANK: dict[str, int] = {
    'low': 1,
    'medium': 2,
    'high': 3,
    'critical': 4,
}
DISCORD_SEVERITY_COLORS: dict[str, int] = {
    'low': 0x64748B,
    'medium': 0x0284C7,
    'high': 0xD97706,
    'critical': 0xDC2626,
}
VALID_CATEGORIES = {'pricing', 'policy', 'product', 'availability', 'content', 'noise'}

MAX_DIFF_CHARS = 6000
MAX_REPORTED_DIFF_LINES = 50
HTTP_TIMEOUT_SECONDS = 30.0
OPENROUTER_TIMEOUT_SECONDS = 60.0
WEBHOOK_TIMEOUT_SECONDS = 15.0

DESKTOP_BROWSER_HEADERS: dict[str, str] = {
    'User-Agent': (
        'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
        'AppleWebKit/537.36 (KHTML, like Gecko) '
        'Chrome/131.0.0.0 Safari/537.36'
    ),
    'Accept': (
        'text/html,application/xhtml+xml,application/xml;q=0.9,'
        'image/avif,image/webp,*/*;q=0.8'
    ),
    'Accept-Language': 'en-US,en;q=0.9',
    'Cache-Control': 'no-cache',
    'Upgrade-Insecure-Requests': '1',
    'Sec-Fetch-Dest': 'document',
    'Sec-Fetch-Mode': 'navigate',
    'Sec-Fetch-Site': 'none',
    'Sec-Fetch-User': '?1',
}

CURRENCY_PATTERN = re.compile(
    r'(?:(?P<sym>[$€£¥])\s*(?P<val1>(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d{1,2})?))'
    r'|(?:(?P<val2>(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d{1,2})?)\s*(?P<code>USD|EUR|GBP|CAD|AUD)\b)',
    flags=re.IGNORECASE,
)


def utc_now_iso() -> str:
    """Return the current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).isoformat()


def validate_http_url(url: str) -> str:
    """Validate and normalize an HTTP/HTTPS URL."""
    cleaned = url.strip()
    parsed = urlparse(cleaned)
    if parsed.scheme not in {'http', 'https'} or not parsed.netloc:
        raise ValueError(f'Invalid HTTP/HTTPS URL: {url!r}')
    return cleaned


def build_snapshot_key(url: str, css_selector: str | None) -> str:
    """Create a deterministic, Apify Key-Value Store safe record key for a URL."""
    key_material = f'{url}|{css_selector or ""}'
    digest = hashlib.sha256(key_material.encode('utf-8')).hexdigest()[:32]
    return f'snapshot-{digest}'


def apply_ignore_patterns(text: str, ignore_patterns: list[str] | None) -> str:
    """Strip dynamic noise matching user-supplied regex patterns before hashing."""
    if not ignore_patterns:
        return text

    filtered = text
    for raw_pattern in ignore_patterns:
        pattern = str(raw_pattern).strip()
        if not pattern:
            continue
        try:
            filtered = re.sub(pattern, '', filtered, flags=re.MULTILINE)
        except re.error as exc:
            Actor.log.warning('Ignoring invalid regex in ignorePatterns (%r): %s', pattern, exc)

    normalized_lines: list[str] = []
    for line in filtered.splitlines():
        collapsed = re.sub(r'\s+', ' ', line).strip()
        if collapsed:
            normalized_lines.append(collapsed)
    return '\n'.join(normalized_lines)


def clean_html_and_hash(
    html: str,
    css_selector: str | None = None,
    ignore_patterns: list[str] | None = None,
) -> tuple[str, str]:
    """Extract normalized text from HTML, strip noise tags + ignorePatterns, and compute SHA-256."""
    soup = BeautifulSoup(html, 'lxml')

    if css_selector:
        matched_elements = soup.select(css_selector)
        if not matched_elements:
            raise ValueError(f'CSS selector {css_selector!r} matched no elements on the page.')
        fragment = BeautifulSoup('', 'lxml')
        container = fragment.new_tag('div')
        for element in matched_elements:
            container.append(element)
        target_root = container
    else:
        target_root = soup.body if soup.body is not None else soup

    for tag in target_root.find_all(STRIP_TAGS):
        tag.decompose()

    raw_text = target_root.get_text(separator='\n')
    normalized_lines: list[str] = []
    for line in raw_text.splitlines():
        collapsed = re.sub(r'\s+', ' ', line).strip()
        if collapsed:
            normalized_lines.append(collapsed)

    cleaned_text = '\n'.join(normalized_lines)
    if ignore_patterns:
        cleaned_text = apply_ignore_patterns(cleaned_text, ignore_patterns)

    content_hash = hashlib.sha256(cleaned_text.encode('utf-8')).hexdigest()
    return cleaned_text, content_hash


def generate_capped_unified_diff(
    previous_text: str,
    current_text: str,
    max_chars: int = MAX_DIFF_CHARS,
) -> tuple[str, bool]:
    """Generate a concise unified diff capped to max_chars characters."""
    diff_lines = list(
        difflib.unified_diff(
            previous_text.splitlines(),
            current_text.splitlines(),
            fromfile='previous_snapshot',
            tofile='current_snapshot',
            n=2,
            lineterm='',
        )
    )
    diff_text = '\n'.join(diff_lines)
    if len(diff_text) <= max_chars:
        return diff_text, False

    truncation_notice = '\n... [diff truncated to 6000 chars]'
    budget = max(0, max_chars - len(truncation_notice))
    return diff_text[:budget] + truncation_notice, True


def extract_diff_stats(
    previous_text: str,
    current_text: str,
) -> tuple[list[str], list[str], float]:
    """Extract added lines, removed lines, and percentage of lines changed."""
    prev_lines = previous_text.splitlines()
    curr_lines = current_text.splitlines()
    matcher = difflib.SequenceMatcher(None, prev_lines, curr_lines)

    added_lines: list[str] = []
    removed_lines: list[str] = []
    changed_line_slots = 0

    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == 'equal':
            continue
        if tag in {'replace', 'delete'}:
            removed_lines.extend(prev_lines[i1:i2])
        if tag in {'replace', 'insert'}:
            added_lines.extend(curr_lines[j1:j2])
        changed_line_slots += max(i2 - i1, j2 - j1)

    denominator = max(len(prev_lines), len(curr_lines), 1)
    change_percent = round(min(100.0, (changed_line_slots / denominator) * 100.0), 1)
    return added_lines, removed_lines, change_percent


def detect_watched_keyword_changes(
    previous_text: str,
    current_text: str,
    watched_keywords: list[str] | None,
) -> tuple[list[str], list[str]]:
    """Detect which watched keywords appeared or disappeared (case-insensitive)."""
    if not watched_keywords:
        return [], []

    prev_lower = previous_text.lower()
    curr_lower = current_text.lower()
    keywords_added: list[str] = []
    keywords_removed: list[str] = []

    seen: set[str] = set()
    for raw_kw in watched_keywords:
        kw = str(raw_kw).strip()
        if not kw:
            continue
        kw_lower = kw.lower()
        if kw_lower in seen:
            continue
        seen.add(kw_lower)

        in_prev = kw_lower in prev_lower
        in_curr = kw_lower in curr_lower
        if in_curr and not in_prev:
            keywords_added.append(kw)
        elif in_prev and not in_curr:
            keywords_removed.append(kw)

    return keywords_added, keywords_removed


def _extract_prices_from_lines(lines: list[str]) -> list[tuple[str, float, str]]:
    """Extract (unit_label, float_value, display_str) tuples from text lines."""
    prices: list[tuple[str, float, str]] = []
    for line in lines:
        for match in CURRENCY_PATTERN.finditer(line):
            sym = match.group('sym')
            code = match.group('code')
            raw_val = match.group('val1') or match.group('val2')
            if not raw_val:
                continue
            try:
                num = float(raw_val.replace(',', ''))
            except ValueError:
                continue
            unit = sym if sym else str(code).upper()
            display = f'{sym}{raw_val}' if sym else f'{raw_val} {unit}'
            prices.append((unit, num, display))
    return prices


def detect_price_changes(removed_lines: list[str], added_lines: list[str]) -> list[str]:
    """Automatically detect currency/price deltas between removed and added lines."""
    old_prices = _extract_prices_from_lines(removed_lines)
    new_prices = _extract_prices_from_lines(added_lines)

    if not old_prices and not new_prices:
        return []

    deltas: list[str] = []
    pair_count = min(len(old_prices), len(new_prices))
    for idx in range(pair_count):
        old_unit, old_val, old_disp = old_prices[idx]
        new_unit, new_val, new_disp = new_prices[idx]
        if old_val == new_val and old_unit == new_unit:
            continue
        if old_unit == new_unit and old_val > 0:
            pct = ((new_val - old_val) / old_val) * 100.0
            sign = '+' if pct >= 0 else ''
            deltas.append(f'{old_disp} -> {new_disp} ({sign}{pct:.1f}%)')
        else:
            deltas.append(f'{old_disp} -> {new_disp}')

    if len(new_prices) > pair_count:
        for _, _, new_disp in new_prices[pair_count : pair_count + 3]:
            deltas.append(f'New price detected: {new_disp}')
    if len(old_prices) > pair_count:
        for _, _, old_disp in old_prices[pair_count : pair_count + 3]:
            deltas.append(f'Removed price: {old_disp}')

    return deltas


def build_heuristic_analysis(
    *,
    added_lines: list[str],
    removed_lines: list[str],
    change_percent: float,
    price_changes: list[str],
    keywords_added: list[str],
    keywords_removed: list[str],
) -> dict[str, Any]:
    """Produce structured heuristic change classification with zero LLM dependency."""
    combined_lower = ' '.join(removed_lines + added_lines).lower()

    key_changes: list[str] = []
    for p in price_changes[:4]:
        key_changes.append(f'Price change: {p}')
    if keywords_added:
        key_changes.append(f'Watched keywords added: {", ".join(keywords_added)}')
    if keywords_removed:
        key_changes.append(f'Watched keywords removed: {", ".join(keywords_removed)}')

    max_line_pairs = min(4, max(len(removed_lines), len(added_lines)))
    for i in range(max_line_pairs):
        if len(key_changes) >= 6:
            break
        old_line = removed_lines[i] if i < len(removed_lines) else None
        new_line = added_lines[i] if i < len(added_lines) else None
        if old_line and new_line:
            key_changes.append(f'Updated "{old_line[:90]}" -> "{new_line[:90]}"')
        elif new_line:
            key_changes.append(f'Added "{new_line[:100]}"')
        elif old_line:
            key_changes.append(f'Removed "{old_line[:100]}"')

    # Classify category & severity
    if price_changes or re.search(
        r'\b(pricing|per seat|/mo|/month|annual discount|billing|subscription|tier|plan)\b',
        combined_lower,
    ):
        category = 'pricing'
        severity = 'high'
        is_meaningful = True
        summary = (
            f'Detected {len(price_changes)} price change(s) ({price_changes[0]}).'
            if price_changes
            else f'Pricing or plan content changed ({change_percent:.1f}% of lines updated).'
        )
    elif re.search(
        r'\b(terms of service|privacy policy|arbitration|gdpr|liability|refund|data retention|compliance|opt-out)\b',
        combined_lower,
    ):
        category = 'policy'
        severity = 'critical'
        is_meaningful = True
        summary = f'Legal, policy, or Terms of Service text changed ({change_percent:.1f}% of lines updated).'
    elif re.search(
        r'\b(in stock|out of stock|sold out|back in stock|ships in|limited inventory|pre-order|unavailable)\b',
        combined_lower,
    ):
        category = 'availability'
        severity = 'medium'
        is_meaningful = True
        summary = f'Product availability or stock wording changed ({len(added_lines)} added, {len(removed_lines)} removed lines).'
    elif re.search(
        r'\b(new feature|release|changelog|api|sso|webhook|integration|beta|launch|free trial|discount)\b',
        combined_lower,
    ):
        category = 'product'
        severity = 'medium'
        is_meaningful = True
        summary = f'Product feature or offering copy changed ({change_percent:.1f}% of lines updated).'
    elif keywords_added or keywords_removed:
        category = 'content'
        severity = 'high'
        is_meaningful = True
        summary = (
            f'Watched keyword alert: added={keywords_added or "none"}, '
            f'removed={keywords_removed or "none"}.'
        )
    else:
        noise_only = bool(
            re.search(r'\b(updated|last checked|copyright|session|cookie|advertisement|sponsored)\b', combined_lower)
            and len(added_lines) <= 2
            and len(removed_lines) <= 2
            and change_percent < 5.0
        )
        if noise_only:
            category = 'noise'
            severity = 'low'
            is_meaningful = False
            summary = 'Minor timestamp, banner, or layout noise detected.'
        else:
            category = 'content'
            severity = 'high' if change_percent >= 25.0 else 'medium'
            is_meaningful = True
            summary = (
                f'Content changed across {change_percent:.1f}% of lines '
                f'(+{len(added_lines)} / -{len(removed_lines)} lines).'
            )

    return {
        'is_meaningful_change': is_meaningful,
        'severity': severity,
        'category': category,
        'summary': summary,
        'key_changes': key_changes,
    }


def should_send_response_format(model: str) -> bool:
    """Avoid sending response_format=json_object to Gemma or :free OpenRouter models."""
    lowered = model.strip().lower()
    if 'gemma' in lowered or ':free' in lowered or lowered == FALLBACK_OPENROUTER_MODEL:
        return False
    return True


def _extract_json_object(raw_content: str) -> dict[str, Any]:
    """Parse a JSON object from an LLM response, tolerating markdown fences and prose."""
    text = raw_content.strip()

    # Check fenced code blocks first if present anywhere in the response
    fenced_match = re.search(r'```(?:json)?\s*(\{[\s\S]*?\})\s*```', text, flags=re.IGNORECASE)
    if fenced_match:
        text = fenced_match.group(1).strip()
    elif text.startswith('```'):
        text = re.sub(r'^```(?:json)?\s*', '', text, flags=re.IGNORECASE)
        text = re.sub(r'\s*```$', '', text).strip()

    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        start = text.find('{')
        end = text.rfind('}')
        if start == -1 or end == -1 or end <= start:
            raise ValueError('OpenRouter response did not contain a valid JSON object.')
        parsed = json.loads(text[start : end + 1])

    if not isinstance(parsed, dict):
        raise ValueError('OpenRouter response JSON root must be an object.')
    return parsed


def normalize_ai_analysis(raw: dict[str, Any]) -> dict[str, Any]:
    """Validate and coerce OpenRouter JSON fields to the required schema."""
    is_meaningful = raw.get('is_meaningful_change')
    if isinstance(is_meaningful, str):
        is_meaningful_bool = is_meaningful.strip().lower() in {'true', '1', 'yes'}
    else:
        is_meaningful_bool = bool(is_meaningful)

    severity = str(raw.get('severity', 'low')).strip().lower()
    if severity not in VALID_SEVERITIES:
        severity = 'medium' if is_meaningful_bool else 'low'

    category = str(raw.get('category', 'content' if is_meaningful_bool else 'noise')).strip().lower()
    if category not in VALID_CATEGORIES:
        category = 'content' if is_meaningful_bool else 'noise'

    summary = str(raw.get('summary', '')).strip()
    if not summary:
        summary = (
            'Meaningful content changes were detected on the monitored page.'
            if is_meaningful_bool
            else 'Only minor or non-meaningful content changes were detected.'
        )

    raw_changes = raw.get('key_changes', [])
    if isinstance(raw_changes, list):
        key_changes = [str(item).strip() for item in raw_changes if str(item).strip()]
    elif isinstance(raw_changes, str) and raw_changes.strip():
        key_changes = [raw_changes.strip()]
    else:
        key_changes = []

    return {
        'is_meaningful_change': is_meaningful_bool,
        'severity': severity,
        'category': category,
        'summary': summary,
        'key_changes': key_changes,
    }


async def _single_http_fetch(url: str, proxy_url: str | None) -> tuple[str, int, str]:
    """Execute a single httpx GET request with realistic desktop browser headers."""
    async with httpx.AsyncClient(
        proxy=proxy_url,
        headers=DESKTOP_BROWSER_HEADERS,
        follow_redirects=True,
        timeout=HTTP_TIMEOUT_SECONDS,
    ) as client:
        response = await client.get(url)
        response.raise_for_status()
        return response.text, response.status_code, str(response.url)


async def fetch_page_html(url: str, proxy_url: str | None) -> tuple[str, int, str]:
    """Fetch page HTML with optional Apify Proxy, retrying once directly if proxy fails."""
    if not proxy_url:
        return await _single_http_fetch(url, None)

    try:
        return await _single_http_fetch(url, proxy_url)
    except Exception as proxy_exc:
        Actor.log.warning(
            'Proxy fetch failed for %s (%s: %s); retrying once directly without proxy.',
            url,
            type(proxy_exc).__name__,
            proxy_exc,
        )
        return await _single_http_fetch(url, None)


async def _call_openrouter_once(
    *,
    api_key: str,
    model: str,
    url: str,
    watch_instruction: str,
    diff_text: str,
) -> dict[str, Any]:
    """Call OpenRouter Chat Completions API once for a specific model."""
    system_prompt = (
        'You are a precise web content change analyst. Compare the unified diff of a '
        'monitored web page against the user watch instruction and classify whether '
        'the change is meaningful.\n\n'
        'Return ONLY a raw JSON object (no markdown fences, no extra commentary) matching:\n'
        '{\n'
        '  "is_meaningful_change": boolean,\n'
        '  "severity": "low" | "medium" | "high" | "critical",\n'
        '  "category": "pricing" | "policy" | "product" | "availability" | "content" | "noise",\n'
        '  "summary": "Concise 1-2 sentence executive summary of what changed.",\n'
        '  "key_changes": ["Specific bullet item 1", "Specific bullet item 2"]\n'
        '}\n'
        'If the diff only reflects timestamps, session IDs, dynamic counters, ads, '
        'or minor formatting edits, set is_meaningful_change to false, severity to "low", '
        'and category to "noise".'
    )

    user_prompt = (
        f'Monitored URL: {url}\n'
        f'Watch Instruction: {watch_instruction}\n\n'
        f'Unified Diff:\n{diff_text}'
    )

    headers = {
        'Authorization': f'Bearer {api_key}',
        'Content-Type': 'application/json',
        'HTTP-Referer': 'https://apify.com',
        'X-Title': 'AI Content Changes Detector',
    }

    payload: dict[str, Any] = {
        'model': model,
        'temperature': 0.1,
        'messages': [
            {'role': 'system', 'content': system_prompt},
            {'role': 'user', 'content': user_prompt},
        ],
    }

    if should_send_response_format(model):
        payload['response_format'] = {'type': 'json_object'}

    async with httpx.AsyncClient(timeout=OPENROUTER_TIMEOUT_SECONDS) as client:
        response = await client.post(OPENROUTER_API_URL, headers=headers, json=payload)

        # Auto-retry without response_format on HTTP 400 if response_format was sent
        if response.status_code == 400 and 'response_format' in payload:
            Actor.log.warning(
                'OpenRouter model %s returned HTTP 400 with response_format; retrying without response_format.',
                model,
            )
            payload.pop('response_format', None)
            response = await client.post(OPENROUTER_API_URL, headers=headers, json=payload)

        response.raise_for_status()
        data = response.json()

    choices = data.get('choices') or []
    if not choices:
        raise ValueError('OpenRouter returned an empty choices array.')

    message_content = choices[0].get('message', {}).get('content', '')
    if not isinstance(message_content, str) or not message_content.strip():
        raise ValueError('OpenRouter returned empty message content.')

    raw_analysis = _extract_json_object(message_content)
    return normalize_ai_analysis(raw_analysis)


async def analyze_diff_with_openrouter(
    *,
    api_key: str,
    model: str,
    url: str,
    watch_instruction: str,
    diff_text: str,
) -> tuple[dict[str, Any], str]:
    """Call OpenRouter with automatic single fallback to openrouter/free on failure."""
    try:
        analysis = await _call_openrouter_once(
            api_key=api_key,
            model=model,
            url=url,
            watch_instruction=watch_instruction,
            diff_text=diff_text,
        )
        return analysis, model
    except Exception as primary_exc:
        if model.strip().lower() == FALLBACK_OPENROUTER_MODEL:
            raise

        Actor.log.warning(
            'OpenRouter primary model %s failed for %s (%s: %s); retrying once with %s.',
            model,
            url,
            type(primary_exc).__name__,
            primary_exc,
            FALLBACK_OPENROUTER_MODEL,
        )
        analysis = await _call_openrouter_once(
            api_key=api_key,
            model=FALLBACK_OPENROUTER_MODEL,
            url=url,
            watch_instruction=watch_instruction,
            diff_text=diff_text,
        )
        return analysis, FALLBACK_OPENROUTER_MODEL


def meets_severity_threshold(severity: str | None, min_severity: str) -> bool:
    """Return True if detected severity is >= min_severity."""
    detected_rank = SEVERITY_RANK.get(str(severity or 'low').lower(), 1)
    min_rank = SEVERITY_RANK.get(str(min_severity or 'medium').lower(), 2)
    return detected_rank >= min_rank


def detect_webhook_target(webhook_url: str) -> str:
    """Detect whether webhook_url targets Discord, Slack, or a generic JSON endpoint."""
    lowered = webhook_url.lower()
    if 'discord.com/api/webhooks' in lowered or 'discordapp.com/api/webhooks' in lowered:
        return 'discord'
    if 'hooks.slack.com' in lowered:
        return 'slack'
    return 'generic'


def format_webhook_payload(webhook_url: str, result_item: dict[str, Any]) -> dict[str, Any]:
    """Auto-format rich webhook payloads for Discord, Slack, or generic n8n/Zapier endpoints."""
    target = detect_webhook_target(webhook_url)
    url = str(result_item.get('url') or '')
    severity = str(result_item.get('severity') or 'medium').upper()
    severity_lower = severity.lower()
    category = str(result_item.get('category') or 'content')
    summary = str(result_item.get('summary') or 'Content change detected.')
    change_pct = result_item.get('change_percent', 0.0)
    key_changes = result_item.get('key_changes') or []
    price_changes = result_item.get('price_changes') or []
    kw_added = result_item.get('keywords_added') or []
    kw_removed = result_item.get('keywords_removed') or []

    if target == 'discord':
        fields: list[dict[str, Any]] = [
            {'name': 'Severity', 'value': severity, 'inline': True},
            {'name': 'Category', 'value': category, 'inline': True},
            {'name': 'Change %', 'value': f'{change_pct}%', 'inline': True},
        ]
        if price_changes:
            fields.append({
                'name': 'Price Changes',
                'value': '\n'.join(f'- {p}' for p in price_changes[:5])[:1024],
                'inline': False,
            })
        if kw_added or kw_removed:
            kw_lines = []
            if kw_added:
                kw_lines.append(f'Added: {", ".join(kw_added)}')
            if kw_removed:
                kw_lines.append(f'Removed: {", ".join(kw_removed)}')
            fields.append({
                'name': 'Watched Keywords',
                'value': '\n'.join(kw_lines)[:1024],
                'inline': False,
            })
        if key_changes:
            fields.append({
                'name': 'Key Changes',
                'value': '\n'.join(f'- {c}' for c in key_changes[:6])[:1024],
                'inline': False,
            })
        return {
            'content': f'[{severity}] Website change detected on {url}'[:2000],
            'embeds': [
                {
                    'title': f'Content Change Detected ({category})',
                    'url': url,
                    'description': summary[:4096],
                    'color': DISCORD_SEVERITY_COLORS.get(severity_lower, 0x0284C7),
                    'fields': fields,
                    'timestamp': result_item.get('checked_at'),
                }
            ],
        }

    if target == 'slack':
        blocks: list[dict[str, Any]] = [
            {
                'type': 'header',
                'text': {
                    'type': 'plain_text',
                    'text': f'[{severity}] Website Change Detected',
                    'emoji': False,
                },
            },
            {
                'type': 'section',
                'fields': [
                    {'type': 'mrkdwn', 'text': f'*URL:*\n<{url}|{url}>'},
                    {'type': 'mrkdwn', 'text': f'*Category:*\n{category}'},
                    {'type': 'mrkdwn', 'text': f'*Severity:*\n{severity}'},
                    {'type': 'mrkdwn', 'text': f'*Change %:*\n{change_pct}%'},
                ],
            },
            {
                'type': 'section',
                'text': {'type': 'mrkdwn', 'text': f'*Summary:*\n{summary}'},
            },
        ]
        if price_changes:
            blocks.append({
                'type': 'section',
                'text': {
                    'type': 'mrkdwn',
                    'text': '*Price Changes:*\n' + '\n'.join(f'• {p}' for p in price_changes[:5]),
                },
            })
        if kw_added or kw_removed:
            kw_parts = []
            if kw_added:
                kw_parts.append(f'*Added:* {", ".join(kw_added)}')
            if kw_removed:
                kw_parts.append(f'*Removed:* {", ".join(kw_removed)}')
            blocks.append({
                'type': 'section',
                'text': {'type': 'mrkdwn', 'text': '*Watched Keywords:*\n' + ' | '.join(kw_parts)},
            })
        if key_changes:
            blocks.append({
                'type': 'section',
                'text': {
                    'type': 'mrkdwn',
                    'text': '*Key Changes:*\n' + '\n'.join(f'• {c}' for c in key_changes[:6]),
                },
            })
        return {
            'text': f'[{severity}] Website change detected on {url}: {summary}',
            'blocks': blocks,
        }

    # Generic JSON payload for n8n, Zapier, Make, or custom HTTP APIs
    return result_item


async def send_webhook_notification(
    webhook_url: str,
    result_item: dict[str, Any],
) -> tuple[bool, int | None, str | None, str]:
    """POST auto-formatted payload to webhook_url without crashing the run."""
    webhook_format = detect_webhook_target(webhook_url)
    try:
        validated_webhook = validate_http_url(webhook_url)
        formatted_payload = format_webhook_payload(validated_webhook, result_item)
        async with httpx.AsyncClient(timeout=WEBHOOK_TIMEOUT_SECONDS) as client:
            response = await client.post(
                validated_webhook,
                json=formatted_payload,
                headers={'Content-Type': 'application/json'},
            )
            response.raise_for_status()
            return True, response.status_code, None, webhook_format
    except Exception as exc:
        status_code = (
            exc.response.status_code
            if isinstance(exc, httpx.HTTPStatusError) and exc.response is not None
            else None
        )
        Actor.log.warning('Webhook delivery (%s) to %s failed: %s', webhook_format, webhook_url, exc)
        return False, status_code, str(exc), webhook_format


async def charge_event(event_name: str) -> bool:
    """Charge a Pay-Per-Event billing event and return whether the charge limit was reached."""
    charge_result = await Actor.charge(event_name=event_name)
    limit_reached = bool(getattr(charge_result, 'event_charge_limit_reached', False))
    if limit_reached:
        Actor.log.warning(
            'Pay-Per-Event charge limit reached after event %r; stopping further processing.',
            event_name,
        )
    return limit_reached


async def main() -> None:
    """Main async Actor entrypoint."""
    async with Actor:
        actor_input = await Actor.get_input() or {}

        raw_urls = actor_input.get('urls') or []
        if not isinstance(raw_urls, list) or not raw_urls:
            Actor.log.warning('No URLs provided in input "urls". Exiting cleanly.')
            return

        urls: list[str] = []
        seen_urls: set[str] = set()
        for entry in raw_urls:
            if isinstance(entry, str) and entry.strip():
                candidate = entry.strip()
                if candidate not in seen_urls:
                    seen_urls.add(candidate)
                    urls.append(candidate)

        if not urls:
            Actor.log.warning('Input "urls" contained no non-empty strings. Exiting cleanly.')
            return

        store_name = str(actor_input.get('storeName') or DEFAULT_STORE_NAME).strip() or DEFAULT_STORE_NAME
        watch_instruction = (
            str(actor_input.get('watchInstruction') or DEFAULT_WATCH_INSTRUCTION).strip()
            or DEFAULT_WATCH_INSTRUCTION
        )
        openrouter_api_key = (
            str(actor_input.get('openRouterApiKey') or '').strip()
            or os.getenv('OPENROUTER_API_KEY', '').strip()
        )
        model = str(actor_input.get('model') or DEFAULT_MODEL).strip() or DEFAULT_MODEL
        css_selector = str(actor_input.get('cssSelector') or '').strip() or None
        webhook_url = str(actor_input.get('webhookUrl') or '').strip() or None
        use_apify_proxy = bool(actor_input.get('useApifyProxy', True))
        only_changes = bool(actor_input.get('onlyChanges', False))
        reset_baseline = bool(actor_input.get('resetBaseline', False))

        raw_min_severity = str(actor_input.get('minSeverityToAlert') or 'medium').strip().lower()
        min_severity_to_alert = raw_min_severity if raw_min_severity in VALID_SEVERITIES else 'medium'

        raw_keywords = actor_input.get('watchedKeywords') or []
        watched_keywords = [
            str(k).strip() for k in raw_keywords if isinstance(k, str) and k.strip()
        ] if isinstance(raw_keywords, list) else []

        raw_ignore_patterns = actor_input.get('ignorePatterns') or []
        ignore_patterns = [
            str(p).strip() for p in raw_ignore_patterns if isinstance(p, str) and p.strip()
        ] if isinstance(raw_ignore_patterns, list) else []

        Actor.log.info(
            'Starting AI Content Changes Detector for %d URL(s) | store=%s | ai_enabled=%s | onlyChanges=%s | resetBaseline=%s',
            len(urls),
            store_name,
            bool(openrouter_api_key),
            only_changes,
            reset_baseline,
        )

        kv_store = await Actor.open_key_value_store(name=store_name)

        proxy_configuration = None
        if use_apify_proxy:
            try:
                proxy_configuration = await Actor.create_proxy_configuration()
                if proxy_configuration is None:
                    Actor.log.info(
                        'Apify Proxy configuration unavailable in current environment; using direct HTTP.'
                    )
            except Exception as exc:
                Actor.log.warning(
                    'Failed to initialize Apify Proxy (%s); falling back to direct HTTP.',
                    exc,
                )

        for raw_url in urls:
            checked_at = utc_now_iso()
            try:
                url = validate_http_url(raw_url)
                snapshot_key = build_snapshot_key(url, css_selector)

                proxy_url = (
                    await proxy_configuration.new_url()
                    if proxy_configuration is not None
                    else None
                )

                Actor.log.info('Fetching %s', url)
                html, http_status, final_url = await fetch_page_html(url, proxy_url)

                # Charge page-checked immediately after a successful page fetch
                page_limit_reached = await charge_event('page-checked')

                cleaned_text, content_hash = clean_html_and_hash(
                    html,
                    css_selector=css_selector,
                    ignore_patterns=ignore_patterns,
                )
                previous_snapshot = await kv_store.get_value(snapshot_key)

                new_snapshot = {
                    'url': url,
                    'final_url': final_url,
                    'css_selector': css_selector,
                    'hash': content_hash,
                    'cleaned_text': cleaned_text,
                    'last_checked_at': checked_at,
                }

                # Case 1: resetBaseline=True OR first run for this URL
                is_first_run = not isinstance(previous_snapshot, dict) or not previous_snapshot.get('hash')
                if reset_baseline or is_first_run:
                    await kv_store.set_value(snapshot_key, new_snapshot)
                    baseline_summary = (
                        'Baseline snapshot forcibly reset and saved. No alerts fired.'
                        if reset_baseline
                        else 'Initial baseline snapshot saved. Future runs will compare against this version.'
                    )
                    await Actor.push_data(
                        {
                            'url': url,
                            'final_url': final_url,
                            'status': 'baseline_saved',
                            'http_status': http_status,
                            'css_selector': css_selector,
                            'store_name': store_name,
                            'snapshot_key': snapshot_key,
                            'current_hash': content_hash,
                            'previous_hash': (
                                str(previous_snapshot.get('hash'))
                                if isinstance(previous_snapshot, dict) and previous_snapshot.get('hash')
                                else None
                            ),
                            'is_meaningful_change': False,
                            'severity': None,
                            'category': None,
                            'summary': baseline_summary,
                            'key_changes': [],
                            'added_lines': [],
                            'removed_lines': [],
                            'change_percent': 0.0,
                            'price_changes': [],
                            'keywords_added': [],
                            'keywords_removed': [],
                            'diff': None,
                            'diff_truncated': False,
                            'ai_used': False,
                            'ai_fallback_reason': None,
                            'model': None,
                            'webhook_delivered': False,
                            'webhook_format': None,
                            'webhook_status_code': None,
                            'webhook_error': None,
                            'checked_at': checked_at,
                            'previous_checked_at': (
                                previous_snapshot.get('last_checked_at')
                                if isinstance(previous_snapshot, dict)
                                else None
                            ),
                            'error': None,
                        }
                    )
                    Actor.log.info(
                        'Baseline %s for %s (hash=%s)',
                        'reset' if reset_baseline else 'saved',
                        url,
                        content_hash[:12],
                    )
                    if page_limit_reached:
                        break
                    continue

                previous_hash = str(previous_snapshot.get('hash', ''))
                previous_text = str(previous_snapshot.get('cleaned_text', ''))
                previous_checked_at = previous_snapshot.get('last_checked_at')

                # Case 2: Hash unchanged — skip LLM call and honor onlyChanges filter
                if previous_hash == content_hash:
                    previous_snapshot['last_checked_at'] = checked_at
                    await kv_store.set_value(snapshot_key, previous_snapshot)
                    if not only_changes:
                        await Actor.push_data(
                            {
                                'url': url,
                                'final_url': final_url,
                                'status': 'unchanged',
                                'http_status': http_status,
                                'css_selector': css_selector,
                                'store_name': store_name,
                                'snapshot_key': snapshot_key,
                                'current_hash': content_hash,
                                'previous_hash': previous_hash,
                                'is_meaningful_change': False,
                                'severity': None,
                                'category': None,
                                'summary': 'No content change detected; AI analysis skipped.',
                                'key_changes': [],
                                'added_lines': [],
                                'removed_lines': [],
                                'change_percent': 0.0,
                                'price_changes': [],
                                'keywords_added': [],
                                'keywords_removed': [],
                                'diff': None,
                                'diff_truncated': False,
                                'ai_used': False,
                                'ai_fallback_reason': None,
                                'model': None,
                                'webhook_delivered': False,
                                'webhook_format': None,
                                'webhook_status_code': None,
                                'webhook_error': None,
                                'checked_at': checked_at,
                                'previous_checked_at': previous_checked_at,
                                'error': None,
                            }
                        )
                    Actor.log.info(
                        'No change for %s (hash=%s)%s',
                        url,
                        content_hash[:12],
                        ' [suppressed by onlyChanges]' if only_changes else '',
                    )
                    if page_limit_reached:
                        break
                    continue

                # Case 3: Hash changed — compute deterministic diff, price deltas, and keywords
                diff_text, diff_truncated = generate_capped_unified_diff(
                    previous_text=previous_text,
                    current_text=cleaned_text,
                    max_chars=MAX_DIFF_CHARS,
                )
                added_lines, removed_lines, change_percent = extract_diff_stats(
                    previous_text=previous_text,
                    current_text=cleaned_text,
                )
                keywords_added, keywords_removed = detect_watched_keyword_changes(
                    previous_text=previous_text,
                    current_text=cleaned_text,
                    watched_keywords=watched_keywords,
                )
                price_changes = detect_price_changes(
                    removed_lines=removed_lines,
                    added_lines=added_lines,
                )

                ai_used = False
                used_model: str | None = None
                ai_fallback_reason: str | None = None
                ai_limit_reached = False
                analysis: dict[str, Any]

                if openrouter_api_key and not page_limit_reached:
                    Actor.log.info(
                        'Content changed for %s (%s -> %s); running OpenRouter model %s',
                        url,
                        previous_hash[:12],
                        content_hash[:12],
                        model,
                    )
                    try:
                        analysis, used_model = await analyze_diff_with_openrouter(
                            api_key=openrouter_api_key,
                            model=model,
                            url=url,
                            watch_instruction=watch_instruction,
                            diff_text=diff_text,
                        )
                        ai_used = True
                        ai_limit_reached = await charge_event('ai-change-analyzed')
                    except Exception as ai_exc:
                        ai_fallback_reason = f'{type(ai_exc).__name__}: {ai_exc}'
                        Actor.log.warning(
                            'All OpenRouter attempts failed for %s (%s); falling back to Zero-Friction heuristic diff mode (no AI charge).',
                            url,
                            ai_fallback_reason,
                        )
                        analysis = build_heuristic_analysis(
                            added_lines=added_lines,
                            removed_lines=removed_lines,
                            change_percent=change_percent,
                            price_changes=price_changes,
                            keywords_added=keywords_added,
                            keywords_removed=keywords_removed,
                        )
                else:
                    if page_limit_reached and openrouter_api_key:
                        ai_fallback_reason = 'Pay-Per-Event charge limit reached before AI analysis.'
                        Actor.log.warning(
                            'Charge limit reached for %s; returning Zero-Friction heuristic diff without AI charge.',
                            url,
                        )
                    else:
                        ai_fallback_reason = 'Zero-Friction mode (no OpenRouter API key provided).'
                        Actor.log.info(
                            'No OpenRouter API key configured for %s; using Zero-Friction heuristic diff mode (no AI charge).',
                            url,
                        )
                    analysis = build_heuristic_analysis(
                        added_lines=added_lines,
                        removed_lines=removed_lines,
                        change_percent=change_percent,
                        price_changes=price_changes,
                        keywords_added=keywords_added,
                        keywords_removed=keywords_removed,
                    )

                # Always persist updated snapshot for changed pages
                await kv_store.set_value(snapshot_key, new_snapshot)

                result_item: dict[str, Any] = {
                    'url': url,
                    'final_url': final_url,
                    'status': 'changed',
                    'http_status': http_status,
                    'css_selector': css_selector,
                    'store_name': store_name,
                    'snapshot_key': snapshot_key,
                    'current_hash': content_hash,
                    'previous_hash': previous_hash,
                    'is_meaningful_change': analysis['is_meaningful_change'],
                    'severity': analysis['severity'],
                    'category': analysis['category'],
                    'summary': analysis['summary'],
                    'key_changes': analysis['key_changes'],
                    'added_lines': added_lines[:MAX_REPORTED_DIFF_LINES],
                    'removed_lines': removed_lines[:MAX_REPORTED_DIFF_LINES],
                    'change_percent': change_percent,
                    'price_changes': price_changes,
                    'keywords_added': keywords_added,
                    'keywords_removed': keywords_removed,
                    'diff': diff_text,
                    'diff_truncated': diff_truncated,
                    'ai_used': ai_used,
                    'ai_fallback_reason': ai_fallback_reason,
                    'model': used_model,
                    'webhook_delivered': False,
                    'webhook_format': None,
                    'webhook_status_code': None,
                    'webhook_error': None,
                    'checked_at': checked_at,
                    'previous_checked_at': previous_checked_at,
                    'error': None,
                }

                # Deliver webhook ONLY when configured, meaningful, and >= minSeverityToAlert
                if (
                    webhook_url
                    and analysis['is_meaningful_change']
                    and meets_severity_threshold(analysis['severity'], min_severity_to_alert)
                ):
                    delivered, wh_status, wh_error, wh_format = await send_webhook_notification(
                        webhook_url,
                        result_item,
                    )
                    result_item['webhook_delivered'] = delivered
                    result_item['webhook_format'] = wh_format
                    result_item['webhook_status_code'] = wh_status
                    result_item['webhook_error'] = wh_error

                await Actor.push_data(result_item)
                Actor.log.info(
                    'Processed change for %s | ai_used=%s | meaningful=%s | severity=%s | category=%s | change=%.1f%%',
                    url,
                    ai_used,
                    analysis['is_meaningful_change'],
                    analysis['severity'],
                    analysis['category'],
                    change_percent,
                )

                if page_limit_reached or ai_limit_reached:
                    break

            except Exception as exc:
                Actor.log.exception('Failed to process URL %s: %s', raw_url, exc)
                await Actor.push_data(
                    {
                        'url': raw_url,
                        'final_url': None,
                        'status': 'error',
                        'http_status': (
                            exc.response.status_code
                            if isinstance(exc, httpx.HTTPStatusError) and exc.response is not None
                            else None
                        ),
                        'css_selector': css_selector,
                        'store_name': store_name,
                        'snapshot_key': None,
                        'current_hash': None,
                        'previous_hash': None,
                        'is_meaningful_change': False,
                        'severity': None,
                        'category': None,
                        'summary': None,
                        'key_changes': [],
                        'added_lines': [],
                        'removed_lines': [],
                        'change_percent': 0.0,
                        'price_changes': [],
                        'keywords_added': [],
                        'keywords_removed': [],
                        'diff': None,
                        'diff_truncated': False,
                        'ai_used': False,
                        'ai_fallback_reason': None,
                        'model': None,
                        'webhook_delivered': False,
                        'webhook_format': None,
                        'webhook_status_code': None,
                        'webhook_error': None,
                        'checked_at': checked_at,
                        'previous_checked_at': None,
                        'error': f'{type(exc).__name__}: {exc}',
                    }
                )


if __name__ == '__main__':
    asyncio.run(main())
