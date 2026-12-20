"""AI Content Changes Detector — Apify Actor (Python SDK v2/v3 async).

Monitors target web pages for meaningful business changes using persistent
Key-Value Store snapshots, BeautifulSoup HTML normalization, SHA-256 content
hashing, unified diffs, OpenRouter semantic AI analysis, Pay-Per-Event billing,
and conditional webhook alerts.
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
OPENROUTER_API_URL = 'https://openrouter.ai/api/v1/chat/completions'

STRIP_TAGS = ('script', 'style', 'noscript', 'svg', 'nav', 'footer')
VALID_SEVERITIES = {'low', 'medium', 'high', 'critical'}
VALID_CATEGORIES = {'pricing', 'policy', 'product', 'availability', 'content', 'noise'}

MAX_DIFF_CHARS = 6000
HTTP_TIMEOUT_SECONDS = 30.0
OPENROUTER_TIMEOUT_SECONDS = 60.0
WEBHOOK_TIMEOUT_SECONDS = 15.0

USER_AGENT = (
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
    'AppleWebKit/537.36 (KHTML, like Gecko) '
    'Chrome/131.0.0.0 Safari/537.36'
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


def clean_html_and_hash(html: str, css_selector: str | None = None) -> tuple[str, str]:
    """Extract normalized text from HTML after stripping noise tags, and compute SHA-256."""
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


def _extract_json_object(raw_content: str) -> dict[str, Any]:
    """Parse a JSON object from an LLM response, tolerating markdown code fences."""
    text = raw_content.strip()
    if text.startswith('```'):
        text = re.sub(r'^```(?:json)?\s*', '', text, flags=re.IGNORECASE)
        text = re.sub(r'\s*```$', '', text)
        text = text.strip()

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


async def fetch_page_html(url: str, proxy_url: str | None) -> tuple[str, int, str]:
    """Fetch page HTML with httpx using optional Apify Proxy."""
    headers = {
        'User-Agent': USER_AGENT,
        'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
        'Accept-Language': 'en-US,en;q=0.9',
    }
    async with httpx.AsyncClient(
        proxy=proxy_url,
        headers=headers,
        follow_redirects=True,
        timeout=HTTP_TIMEOUT_SECONDS,
    ) as client:
        response = await client.get(url)
        response.raise_for_status()
        return response.text, response.status_code, str(response.url)


async def analyze_diff_with_openrouter(
    *,
    api_key: str,
    model: str,
    url: str,
    watch_instruction: str,
    diff_text: str,
) -> dict[str, Any]:
    """Call OpenRouter Chat Completions API to classify a unified content diff."""
    system_prompt = (
        'You are a precise web content change analyst. Compare the unified diff of a '
        'monitored web page against the user watch instruction and classify whether '
        'the change is meaningful.\n\n'
        'Return ONLY a valid JSON object matching this exact schema:\n'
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
        'response_format': {'type': 'json_object'},
        'messages': [
            {'role': 'system', 'content': system_prompt},
            {'role': 'user', 'content': user_prompt},
        ],
    }

    async with httpx.AsyncClient(timeout=OPENROUTER_TIMEOUT_SECONDS) as client:
        response = await client.post(OPENROUTER_API_URL, headers=headers, json=payload)

        # Some free OpenRouter endpoints reject response_format; retry once without it.
        if response.status_code == 400 and 'response_format' in response.text.lower():
            Actor.log.warning(
                'Model %s rejected response_format=json_object; retrying with prompt-enforced JSON.',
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


async def send_webhook_notification(
    webhook_url: str,
    payload: dict[str, Any],
) -> tuple[bool, int | None, str | None]:
    """POST the structured change payload to webhook_url without crashing the run."""
    try:
        validated_webhook = validate_http_url(webhook_url)
        async with httpx.AsyncClient(timeout=WEBHOOK_TIMEOUT_SECONDS) as client:
            response = await client.post(
                validated_webhook,
                json=payload,
                headers={'Content-Type': 'application/json'},
            )
            response.raise_for_status()
            return True, response.status_code, None
    except Exception as exc:
        status_code = (
            exc.response.status_code
            if isinstance(exc, httpx.HTTPStatusError) and exc.response is not None
            else None
        )
        Actor.log.warning('Webhook delivery to %s failed: %s', webhook_url, exc)
        return False, status_code, str(exc)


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

        # Deduplicate while preserving input order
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

        Actor.log.info(
            'Starting AI Content Changes Detector for %d URL(s) | store=%s | model=%s | proxy=%s',
            len(urls),
            store_name,
            model,
            use_apify_proxy,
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

                cleaned_text, content_hash = clean_html_and_hash(html, css_selector=css_selector)
                previous_snapshot = await kv_store.get_value(snapshot_key)

                new_snapshot = {
                    'url': url,
                    'final_url': final_url,
                    'css_selector': css_selector,
                    'hash': content_hash,
                    'cleaned_text': cleaned_text,
                    'last_checked_at': checked_at,
                }

                # Case 1: First run for this URL — save baseline snapshot
                if not isinstance(previous_snapshot, dict) or not previous_snapshot.get('hash'):
                    await kv_store.set_value(snapshot_key, new_snapshot)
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
                            'previous_hash': None,
                            'is_meaningful_change': False,
                            'severity': None,
                            'category': None,
                            'summary': 'Initial baseline snapshot saved. Future runs will compare against this version.',
                            'key_changes': [],
                            'diff': None,
                            'diff_truncated': False,
                            'model': None,
                            'webhook_delivered': False,
                            'webhook_status_code': None,
                            'webhook_error': None,
                            'checked_at': checked_at,
                            'previous_checked_at': None,
                            'error': None,
                        }
                    )
                    Actor.log.info('Baseline saved for %s (hash=%s)', url, content_hash[:12])
                    if page_limit_reached:
                        break
                    continue

                previous_hash = str(previous_snapshot.get('hash', ''))
                previous_text = str(previous_snapshot.get('cleaned_text', ''))
                previous_checked_at = previous_snapshot.get('last_checked_at')

                # Case 2: Hash unchanged — skip LLM call and save cost
                if previous_hash == content_hash:
                    previous_snapshot['last_checked_at'] = checked_at
                    await kv_store.set_value(snapshot_key, previous_snapshot)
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
                            'diff': None,
                            'diff_truncated': False,
                            'model': None,
                            'webhook_delivered': False,
                            'webhook_status_code': None,
                            'webhook_error': None,
                            'checked_at': checked_at,
                            'previous_checked_at': previous_checked_at,
                            'error': None,
                        }
                    )
                    Actor.log.info('No change for %s (hash=%s)', url, content_hash[:12])
                    if page_limit_reached:
                        break
                    continue

                # Case 3: Hash changed — compute unified diff and analyze with OpenRouter
                if page_limit_reached:
                    Actor.log.warning(
                        'Skipping AI analysis for %s because the run charge limit was already reached.',
                        url,
                    )
                    await Actor.push_data(
                        {
                            'url': url,
                            'final_url': final_url,
                            'status': 'charge_limit_reached',
                            'http_status': http_status,
                            'css_selector': css_selector,
                            'store_name': store_name,
                            'snapshot_key': snapshot_key,
                            'current_hash': content_hash,
                            'previous_hash': previous_hash,
                            'is_meaningful_change': False,
                            'severity': None,
                            'category': None,
                            'summary': 'Content hash changed, but run charge limit was reached before AI analysis.',
                            'key_changes': [],
                            'diff': None,
                            'diff_truncated': False,
                            'model': None,
                            'webhook_delivered': False,
                            'webhook_status_code': None,
                            'webhook_error': None,
                            'checked_at': checked_at,
                            'previous_checked_at': previous_checked_at,
                            'error': 'Pay-Per-Event charge limit reached before AI analysis.',
                        }
                    )
                    break

                diff_text, diff_truncated = generate_capped_unified_diff(
                    previous_text=previous_text,
                    current_text=cleaned_text,
                    max_chars=MAX_DIFF_CHARS,
                )

                if not openrouter_api_key:
                    raise ValueError(
                        'Content changed, but no OpenRouter API key was provided in input '
                        '"openRouterApiKey" or environment variable OPENROUTER_API_KEY.'
                    )

                Actor.log.info(
                    'Content changed for %s (%s -> %s); running OpenRouter model %s',
                    url,
                    previous_hash[:12],
                    content_hash[:12],
                    model,
                )

                analysis = await analyze_diff_with_openrouter(
                    api_key=openrouter_api_key,
                    model=model,
                    url=url,
                    watch_instruction=watch_instruction,
                    diff_text=diff_text,
                )

                # Charge ai-change-analyzed when AI analysis executes
                ai_limit_reached = await charge_event('ai-change-analyzed')

                # Persist updated snapshot after successful AI analysis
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
                    'diff': diff_text,
                    'diff_truncated': diff_truncated,
                    'model': model,
                    'webhook_delivered': False,
                    'webhook_status_code': None,
                    'webhook_error': None,
                    'checked_at': checked_at,
                    'previous_checked_at': previous_checked_at,
                    'error': None,
                }

                # Deliver webhook POST only when webhookUrl is configured AND change is meaningful
                if webhook_url and analysis['is_meaningful_change']:
                    delivered, wh_status, wh_error = await send_webhook_notification(
                        webhook_url,
                        result_item,
                    )
                    result_item['webhook_delivered'] = delivered
                    result_item['webhook_status_code'] = wh_status
                    result_item['webhook_error'] = wh_error

                await Actor.push_data(result_item)
                Actor.log.info(
                    'Analyzed change for %s | meaningful=%s | severity=%s | category=%s',
                    url,
                    analysis['is_meaningful_change'],
                    analysis['severity'],
                    analysis['category'],
                )

                if ai_limit_reached:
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
                        'diff': None,
                        'diff_truncated': False,
                        'model': None,
                        'webhook_delivered': False,
                        'webhook_status_code': None,
                        'webhook_error': None,
                        'checked_at': checked_at,
                        'previous_checked_at': None,
                        'error': f'{type(exc).__name__}: {exc}',
                    }
                )


if __name__ == '__main__':
    asyncio.run(main())
