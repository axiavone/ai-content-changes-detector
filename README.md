# AI Content Changes Detector

Monitor any website for **meaningful business changes**—pricing tiers, product launches, Terms of Service updates, and stock availability—without false-positive alerts from ads, dynamic timestamps, or layout noise.

Built on the **Apify Python SDK (async)** with persistent **Key-Value Store** snapshots, **SHA-256 hash gating**, concise **unified diffs**, **OpenRouter LLM semantic classification**, conditional **webhook delivery**, and transparent **Pay-Per-Event** pricing.

---

## Why Use AI Content Changes Detector?

Traditional website change monitors break down because every page reload shifts timestamps, cookie banners, tracking scripts, or ad slots. **AI Content Changes Detector** solves this with a two-stage pipeline:

1. **Zero-LLM Cost on Unchanged Pages**: HTML noise (`<script>`, `<style>`, `<noscript>`, `<svg>`, `<nav>`, `<footer>`) is stripped before computing a deterministic **SHA-256 hash**. If nothing changed since the last scheduled run, the Actor exits that URL immediately with status `unchanged`—**no LLM tokens spent and no AI analysis fee charged**.
2. **Semantic Diff Classification**: When a page hash changes, the Actor computes a concise unified diff (capped to 6,000 characters) and sends only the delta to your chosen **OpenRouter model** alongside your custom `watchInstruction`. The AI classifies whether the change is truly meaningful, assigns a severity (`low`, `medium`, `high`, `critical`) and category (`pricing`, `policy`, `product`, `availability`, `content`, `noise`), and produces an executive summary with bulleted key changes.
3. **Noise-Free Webhooks**: Configure `webhookUrl` (Slack, n8n, Make, Zapier, or your backend) to receive a structured JSON POST **only when `is_meaningful_change` is `true`**.

---

## Ideal Use Cases

- **Competitor Pricing & Packaging Intelligence**: Track SaaS pricing pages daily and alert Slack only when seat prices, plan limits, or free tiers change.
- **Legal, Compliance & ToS Monitoring**: Watch vendor Terms of Service, Privacy Policies, and DPA pages for material legal obligations.
- **Product Changelog & Feature Tracking**: Monitor competitor release notes, documentation, and roadmap pages using optional `cssSelector` targeting.
- **E-Commerce Stock & Offer Availability**: Detect restocks, price drops, or shipping threshold updates on product detail pages.
- **Autonomous AI Agent Monitoring (MCP)**: Give AI agents a stateful tool to track external web pages over time and return structured JSON verdicts.

---

## Pay-Per-Event Pricing

This Actor uses transparent **Pay-Per-Event** billing defined in `.actor/pay_per_event.json`:

| Event Name | Price (USD) | When It Is Charged |
| :--- | :---: | :--- |
| `page-checked` | **$0.005** | Charged once per URL after successfully fetching and snapshotting the page. |
| `ai-change-analyzed` | **$0.020** | Charged **only** when the cleaned content hash changed and AI semantic diff analysis runs. |

**Cost efficiency example:** Monitoring 20 competitor pricing pages daily where 1 page actually changes per day costs `(20 × $0.005) + (1 × $0.02) = $0.12/day` (~$3.60/month). Unchanged pages never incur `ai-change-analyzed`.

---

## Input Configuration

| Field | Type | Required | Default | Description |
| :--- | :--- | :---: | :--- | :--- |
| `urls` | `array<string>` | Yes | — | HTTP/HTTPS URLs to monitor. Deduplicated automatically. |
| `storeName` | `string` | No | `ai-change-detector-state` | Named Apify Key-Value Store for persisting snapshots across runs. |
| `watchInstruction` | `string` | No | *"Detect meaningful business changes..."* | Natural-language instructions describing what changes matter and what noise to ignore. |
| `openRouterApiKey` | `string` (secret) | No | `OPENROUTER_API_KEY` env | OpenRouter API key used when a page hash changes. |
| `model` | `string` | No | `google/gemma-4-31b-it:free` | Any OpenRouter model ID (e.g. `google/gemma-4-31b-it:free`, `openai/gpt-4o-mini`, `anthropic/claude-3.5-haiku`). |
| `cssSelector` | `string` | No | `null` | Restrict monitoring to a specific DOM region (e.g. `main`, `#pricing-table`, `.terms-body`). |
| `webhookUrl` | `string` | No | `null` | Endpoint receiving a JSON `POST` only when `is_meaningful_change` is `true`. |
| `useApifyProxy` | `boolean` | No | `true` | Route HTTP requests through Apify Proxy to reduce blocking. |

### Example Input JSON

```json
{
  "urls": [
    "https://competitor.example.com/pricing",
    "https://vendor.example.com/legal/terms"
  ],
  "storeName": "competitor-monitor-state",
  "watchInstruction": "Detect pricing tier changes, seat price increases, new enterprise features, or Terms of Service arbitration updates. Ignore marketing banner copy and footer dates.",
  "openRouterApiKey": "sk-or-v1-...",
  "model": "google/gemma-4-31b-it:free",
  "cssSelector": "main",
  "webhookUrl": "https://hooks.example.com/change-alerts",
  "useApifyProxy": true
}
```

---

## Output Dataset Schema

Every URL produces one structured item in the default Apify Dataset with a clear `status`:
- `baseline_saved` — First time the URL was seen; snapshot stored for future comparisons.
- `unchanged` — SHA-256 hash matched the stored snapshot; LLM skipped.
- `changed` — Hash changed and AI semantic diff analysis completed.
- `error` — Network, HTTP, selector, or API error isolated to that single URL (never crashes the rest of the run).

### Example Output (`changed` with Meaningful Business Impact)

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
  "summary": "Pro plan monthly price increased from $29 to $39 per seat and annual discount dropped from 20% to 15%.",
  "key_changes": [
    "Pro plan increased from $29/seat/mo to $39/seat/mo (+34%)",
    "Annual billing discount reduced from 20% to 15%",
    "SSO moved from Pro tier to Enterprise tier"
  ],
  "diff": "--- previous_snapshot\n+++ current_snapshot\n@@ -12,4 +12,4 @@\n Pro Plan\n-$29 / seat / month\n+$39 / seat / month",
  "diff_truncated": false,
  "model": "google/gemma-4-31b-it:free",
  "webhook_delivered": true,
  "webhook_status_code": 200,
  "webhook_error": null,
  "checked_at": "2026-12-19T18:30:00+00:00",
  "previous_checked_at": "2026-12-18T18:30:00+00:00",
  "error": null
}
```

---

## Using with AI Agents via MCP (Model Context Protocol)

This Actor is designed for direct discovery and invocation by autonomous AI agents connected through the **Apify MCP Server** (`https://mcp.apify.com`).

- **Agent Capability**: Stateful webpage change monitoring with persistent cross-run memory (`storeName`), noise-filtered diffs, and structured boolean verdicts (`is_meaningful_change`, `severity`, `category`, `summary`, `key_changes`).
- **Deterministic Tool Contract**: Always returns JSON dataset records with explicit status enums (`baseline_saved`, `unchanged`, `changed`, `error`), allowing agents to branch cleanly without scraping HTML themselves.
- **Recommended Agent Workflow**:
  1. Call `ai-content-changes-detector` once with target `urls` and a dedicated `storeName` to initialize baselines (`status: "baseline_saved"`).
  2. Call periodically (or via Apify Schedules) with the same `storeName`.
  3. Filter dataset items where `is_meaningful_change == true` and act on `severity`, `category`, `summary`, and `key_changes`.

---

## Deploy Directly from GitHub to Apify Console

1. Push this repository (containing `.actor/`, `Dockerfile`, `requirements.txt`, `src/`, and `README.md`) to GitHub.
2. Open **Apify Console → Actors → Create new → Link Git repository**.
3. Paste your GitHub repository URL and select your branch (e.g. `main`).
4. Optionally add `OPENROUTER_API_KEY` under **Settings → Environment variables** (marked as secret) so runs do not need to pass `openRouterApiKey` in every input payload.
5. Under **Monetization**, enable **Pay per event**—Apify automatically reads `.actor/pay_per_event.json` (`page-checked` at `$0.005` and `ai-change-analyzed` at `$0.02`).
6. Click **Build**, then configure a daily or hourly **Apify Schedule** for automated continuous monitoring.

---

## Local Development

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# Provide input via Apify CLI or storage/key_value_stores/default/INPUT.json
apify run
```
