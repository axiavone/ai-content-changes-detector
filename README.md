# AI Content Changes Detector

**Monitor any website for meaningful business changes—pricing updates, product launches, Terms of Service edits, stock availability, and watched keywords—for just $1.00 per 1,000 checks.**

Built on the **Apify Python SDK (async)** with **Zero-Friction Mode** (works immediately with **no API key required**), optional **OpenRouter semantic AI analysis**, persistent **Key-Value Store** snapshots, regex noise filters (`ignorePatterns`), automatic **currency/price delta detection**, and auto-formatted **Slack, Discord, Zapier, and n8n webhooks**.

---

## Why Buyers Switch to AI Content Changes Detector

- **Zero-Friction Out of the Box**: Leave `openRouterApiKey` empty and still get structured diffs, `added_lines`, `removed_lines`, `change_percent`, automatic currency/price deltas (`$29 -> $39 (+34.5%)`), and `keywords_added` / `keywords_removed`—charged only **$0.001 per page check**.
- **Zero-LLM Cost on Unchanged Pages**: Strips `<script>`, `<style>`, `<noscript>`, `<svg>`, `<nav>`, `<footer>`, plus your custom `ignorePatterns` regexes **before** computing a SHA-256 hash. Unchanged pages never trigger AI fees.
- **Resilient AI Analysis**: When you supply an OpenRouter key, the Actor classifies diffs into structured JSON (`is_meaningful_change`, `severity`, `category`, `summary`, `key_changes`), automatically retries with `openrouter/free` if your primary model fails, and degrades gracefully to Zero-Friction heuristics (never failing a run or charging `ai-change-analyzed` if an LLM fails).
- **Smart Auto-Formatted Webhooks**: Paste a Slack (`hooks.slack.com`), Discord (`discord.com/api/webhooks`), n8n, Zapier, or Make webhook URL—payloads are automatically formatted for each platform and only fire when `is_meaningful_change` is `true` and severity meets `minSeverityToAlert`.
- **Anti-Block Resilience**: Sends realistic desktop browser headers (tested against strict public sites like Wikipedia and Hacker News) and automatically retries directly if an Apify Proxy request fails.

---

## Transparent Pay-Per-Event Pricing

| Event Name | Unit Price | Per 1,000 Events | When It Is Charged |
| :--- | :---: | :---: | :--- |
| `page-checked` | **$0.001** | **$1.00 / 1,000 checks** | Charged once per URL successfully fetched and snapshotted. |
| `ai-change-analyzed` | **$0.010** | **$10.00 / 1,000 analyses** | Charged **only** when content changed AND OpenRouter AI analysis succeeds. Skipped in Zero-Friction mode. |

**Real-world monthly cost example:** Monitoring **50 competitor pages daily** (1,500 checks/month) where 5% change (75 changes/month):
- **Zero-Friction mode (no AI key):** `1,500 × $0.001 = $1.50 / month`
- **With OpenRouter AI enabled:** `(1,500 × $0.001) + (75 × $0.01) = $2.25 / month`

---

## Top Use Cases

1. **Competitor Pricing & Packaging Intelligence**: Track SaaS pricing pages daily with automatic currency delta extraction (`$29 -> $39 (+34.5%)`) and instant Slack alerts.
2. **E-Commerce Stock & Offer Tracking**: Add `watchedKeywords: ["in stock", "sold out", "discount", "free trial"]` to get exact `keywords_added` and `keywords_removed` signals.
3. **Legal, Compliance & Terms of Service Monitoring**: Watch vendor ToS, DPA, and Privacy Policy pages with `minSeverityToAlert: "high"` and `cssSelector: "main"`.
4. **Clean Automation Feeds (`onlyChanges: true`)**: Suppress `unchanged` dataset rows so Make, Zapier, n8n, and downstream data pipelines only process real changes.
5. **Autonomous AI Agents via MCP**: Give Claude, ChatGPT, and custom agents stateful website change detection over the Apify MCP Server.

---

## Input Reference

| Field | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `urls` *(required)* | `array<string>` | — | HTTP/HTTPS URLs to monitor (automatically deduplicated). |
| `storeName` | `string` | `ai-change-detector-state` | Named Apify Key-Value Store for persistent snapshots across runs. |
| `watchInstruction` | `string` | *Business changes default* | Custom instructions guiding the AI semantic classifier. |
| `onlyChanges` | `boolean` | `false` | Suppress `unchanged` rows from dataset output (only push baselines, changes, and errors). |
| `watchedKeywords` | `array<string>` | `[]` | Case-insensitive keywords to monitor (`keywords_added` / `keywords_removed`). |
| `ignorePatterns` | `array<string>` | `[]` | Regex patterns stripped from text **before** SHA-256 hashing to eliminate dynamic timestamp/counter noise. |
| `resetBaseline` | `boolean` | `false` | Overwrite stored baselines without calling AI or firing webhooks. |
| `minSeverityToAlert` | `enum` | `medium` | Minimum severity (`low`, `medium`, `high`, `critical`) required to fire webhooks. |
| `openRouterApiKey` | `string` *(secret)* | `""` | Optional OpenRouter API key. Leave blank for Zero-Friction mode ($0.001/check). |
| `model` | `string` | `google/gemma-4-31b-it:free` | OpenRouter model ID (auto-falls back to `openrouter/free` on errors). |
| `cssSelector` | `string` | `null` | Restrict extraction to a specific DOM region (`main`, `#pricing`, `.legal-body`). |
| `webhookUrl` | `string` | `null` | Slack, Discord, n8n, Zapier, or generic HTTP webhook URL. |
| `useApifyProxy` | `boolean` | `true` | Route requests through Apify Proxy with automatic single direct fallback. |

---

## Sample Output JSON

```json
{
  "url": "https://competitor.example.com/pricing",
  "final_url": "https://competitor.example.com/pricing",
  "status": "changed",
  "http_status": 200,
  "css_selector": "main",
  "store_name": "competitor-monitor-state",
  "snapshot_key": "snapshot-8f3c1e2a9b4d7c01a52e4f8b9c1d2e3f",
  "current_hash": "d92c4e1a8f31b76...",
  "previous_hash": "4a18bc902f71e04...",
  "is_meaningful_change": true,
  "severity": "high",
  "category": "pricing",
  "summary": "Pro plan monthly price increased from $29 to $39 per seat (+34.5%) and free trial keyword was removed.",
  "key_changes": [
    "Price change: $29 -> $39 (+34.5%)",
    "Watched keywords removed: free trial"
  ],
  "added_lines": ["$39 / seat / month"],
  "removed_lines": ["$29 / seat / month", "Start your 14-day free trial"],
  "change_percent": 18.2,
  "price_changes": ["$29 -> $39 (+34.5%)"],
  "keywords_added": [],
  "keywords_removed": ["free trial"],
  "diff": "--- previous_snapshot\n+++ current_snapshot\n@@ -4,3 +4,2 @@\n Pro Plan\n-$29 / seat / month\n+$39 / seat / month",
  "diff_truncated": false,
  "ai_used": true,
  "ai_fallback_reason": null,
  "model": "google/gemma-4-31b-it:free",
  "webhook_delivered": true,
  "webhook_format": "slack",
  "webhook_status_code": 200,
  "webhook_error": null,
  "checked_at": "2026-12-19T22:00:00+00:00",
  "previous_checked_at": "2026-12-18T22:00:00+00:00",
  "error": null
}
```

---

## Slack, Discord, Zapier, n8n & MCP Integration

### Slack & Discord Auto-Formatting
Simply paste your Slack (`https://hooks.slack.com/services/...`) or Discord (`https://discord.com/api/webhooks/...`) URL into `webhookUrl`:
- **Slack**: Receives rich Block Kit messages with header, URL link, Severity, Category, Change %, Price Changes, Watched Keywords, and bulleted Key Changes.
- **Discord**: Receives color-coded Embeds (`low` slate, `medium` blue, `high` amber, `critical` red) with structured fields and timestamp.
- **Zapier / n8n / Make**: Any other URL receives the complete structured JSON record above.

### AI Agents via Apify MCP Server (`https://mcp.apify.com`)

```json
{
  "tool": "apify/ai-content-changes-detector",
  "arguments": {
    "urls": ["https://competitor.example.com/pricing"],
    "storeName": "agent-watchlist-state",
    "onlyChanges": true,
    "watchedKeywords": ["free trial", "discount", "sold out"],
    "ignorePatterns": ["Updated \\d+ (mins|hours) ago", "\\d{4}-\\d{2}-\\d{2}"],
    "minSeverityToAlert": "medium"
  }
}
```

---

## Deploy Directly from GitHub to Apify Console

1. Push this repository (or click **Push to GitHub** in the workbench) to GitHub.
2. In **Apify Console**, navigate to **Actors → Create new → Link Git repository**.
3. Under **Monetization**, enable **Pay per event**—Apify imports `page-checked` (`$0.001`) and `ai-change-analyzed` (`$0.01`) automatically from `.actor/pay_per_event.json`.
4. Optionally add `OPENROUTER_API_KEY` as a secret environment variable, click **Build**, and attach an **Apify Schedule**.
