# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Architecture

This repo uses a **3-layer architecture** that separates human intent from LLM decision-making from deterministic execution:

1. **Directives** (`directives/`) — SOPs in Markdown. Define goals, inputs, tools, outputs, and edge cases. These are living documents; update them when you learn something (API limits, edge cases, better approaches), but never create/overwrite without asking.
2. **Orchestration** (you) — Read directives, call execution scripts in the right order, handle errors, ask for clarification. You don't do the work yourself; you route to the right script.
3. **Execution** (`execution/`) — Deterministic Python scripts that handle API calls, data processing, file operations. Always check `execution/` for an existing tool before writing a new script.

**Key principle:** Push complexity into deterministic code. 90% accuracy per LLM step = 59% over 5 steps. Scripts are reliable; you focus on decisions.

## Directory Structure

- `directives/` — SOP markdown files (instruction set)
- `execution/` — Python scripts (deterministic tools)
- `.agent/skills/` — Installable skill packages (e.g., `ui-ux-pro-max`)
- `.agent/workflows/` — Workflow definitions for multi-step tasks
- `.tmp/` — All intermediate/temp files. Never commit; always regeneratable
- `.env` — Environment variables and API keys (gitignored)
- `execution/credentials.json`, `execution/token.json` — Google OAuth (gitignored)

**Deliverables go to cloud services** (Google Sheets, Slides, etc.), not local files. Everything in `.tmp/` is disposable.

## Python Environment

- Python 3.11+ with venv at `.venv/`
- Activate: `.venv\Scripts\activate` (Windows)
- Run scripts: `python execution/<script>.py`

## Available Execution Scripts

### `execution/scrape_sitemap.py`
Crawls a website via BFS, saves each page as markdown. Workflow doc: `.agent/workflows/scrape-sitemap.md`
```bash
python execution/scrape_sitemap.py <URL> [--max-pages N] [--max-depth D] [--browser] [--delay S] [--output-dir DIR]
```
Dependencies: `requests`, `beautifulsoup4`, `html2text` (optional: `playwright` for `--browser` mode)

### `execution/review_gmail.py`
Fetches recent Gmail, categorizes/prioritizes, extracts action items. Workflow doc: `.agent/workflows/review-gmail.md`
```bash
python execution/review_gmail.py [--hours N] [--max-results N] [--labels LABELS] [--output-dir DIR] [--no-color]
```
Dependencies: `google-auth-oauthlib`, `google-api-python-client`

### `execution/organize_gmail.py`
Audits Gmail inbox patterns and applies labels using a rules engine. Workflow doc: `.agent/workflows/organize-gmail.md`
```bash
python execution/organize_gmail.py --audit --since 2026-01-01
python execution/organize_gmail.py --organize --dry-run --since 2026-01-01
python execution/organize_gmail.py --organize --since 2026-01-01 [--rules PATH] [--delete-unused]
```
Dependencies: `google-auth-oauthlib`, `google-api-python-client`

## Self-Annealing Protocol

When something breaks:
1. Read the error and stack trace
2. Fix the script (check with user first if it uses paid tokens/credits)
3. Test the fix
4. Update the directive with what you learned
5. System is now stronger

## UI/UX Skill (`ui-ux-pro-max`)

Any UI/UX work **must** follow this workflow. Full docs: `.agent/skills/ui-ux-pro-max/SKILL.md`

**Required first step** — generate a design system:
```bash
python .agent/skills/ui-ux-pro-max/scripts/search.py "<product_type> <industry> <keywords>" --design-system [-p "Project Name"]
```

Persist with `--persist` to create `design-system/MASTER.md`. Page overrides go in `design-system/pages/<page>.md` and take precedence over Master.

Supplemental searches: `--domain <domain>` (product, style, typography, color, landing, chart, ux, react, web, icons)
Stack guidelines: `--stack <name>` (default: `html-tailwind`; also react, nextjs, vue, svelte, shadcn, etc.)

**Hard rules for UI code:**
- SVG icons only (Heroicons, Lucide, Simple Icons) — never emojis as UI icons
- `cursor-pointer` on all clickable elements; smooth transitions (150-300ms)
- Light mode: `bg-white/80`+ for glass cards, `slate-900` body text, `border-gray-200`
- Floating navbar: `top-4 left-4 right-4` (not edge-stuck)
- Responsive at 375px, 768px, 1024px, 1440px; no horizontal scroll on mobile

## Email Organizer Skill (`email-organizer`)

Gmail inbox organizer with audit + label workflow. Full docs: `.agent/skills/email-organizer/SKILL.md`

**Workflow:** audit → dry-run → organize. Rules are in `.agent/skills/email-organizer/data/rules.json` (21 label rules, editable). The script auto-discovers this file; override with `--rules <path>`.

```bash
# Audit inbox patterns
python execution/organize_gmail.py --audit --since 2026-01-01

# Dry-run labeling
python execution/organize_gmail.py --organize --dry-run --since 2026-01-01

# Apply labels
python execution/organize_gmail.py --organize --since 2026-01-01
```

## Windows Notes

- Unicode issues: set `$env:PYTHONIOENCODING='utf-8'` in PowerShell before running scripts
- Use backslashes or raw strings for file paths in Python when needed
