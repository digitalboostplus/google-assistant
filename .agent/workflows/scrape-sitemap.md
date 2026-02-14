---
description: Crawl a website URL, build a complete sitemap, and save every page as a markdown file
---

# Scrape Sitemap

Crawls a given website, discovers every page via BFS link-following, and saves the content of each page as a clean `{pageName}.md` file. Also generates a `_sitemap.md` index of all discovered pages.

## Prerequisites

// turbo
1. Make sure the required Python packages are installed:
```bash
pip install requests beautifulsoup4 html2text
```

2. **(Optional — only if `--browser` mode is needed)** Install Playwright for sites with bot protection:
```bash
pip install playwright
python -m playwright install chromium
```

## Usage

3. Ask the user for the website URL they want to scrape. Confirm:
   - The **URL** (must start with `http://` or `https://`, will be auto-prefixed if not)
   - **Max pages** (default: 100) — how many pages to crawl at most
   - **Max depth** (default: 10) — how deep to follow links from the starting page
   - **Browser mode** — ask if the site has bot protection (getting 403 errors). If yes, add `--browser`
   - **Output directory** (default: `.tmp/sitemap/<domain>/`) — where to save the files

4. Run the scraper script:
```bash
python execution/scrape_sitemap.py "<URL>" --max-pages <N> --max-depth <D> [--browser] [--output-dir <DIR>] [--delay <SECONDS>]
```

### Examples
```bash
# Basic — crawl up to 100 pages (fast HTTP mode)
python execution/scrape_sitemap.py https://example.com

# Browser mode — for sites with bot protection (Squarespace, GoHighLevel, etc.)
python execution/scrape_sitemap.py https://referee365.com --browser

# Limited — only 20 pages, 3 levels deep
python execution/scrape_sitemap.py https://example.com --max-pages 20 --max-depth 3

# Custom output location
python execution/scrape_sitemap.py https://example.com --output-dir .tmp/sitemap/my-project

# Faster crawling (0.2s delay) — use cautiously
python execution/scrape_sitemap.py https://example.com --delay 0.2
```

## Output

5. The script creates the following structure:
```
.tmp/sitemap/<domain>/
├── _sitemap.md          ← Index of ALL discovered pages (URLs, titles, depths)
├── index.md             ← Homepage content as markdown
├── about.md             ← /about page
├── about-team.md        ← /about/team page
├── services.md          ← /services page
├── blog-my-post.md      ← /blog/my-post page
└── ...                  ← One .md file per page
```

Each `.md` file contains:
- Page title as `# heading`
- Source URL and meta description in a blockquote
- Full page content converted to markdown (headings, paragraphs, lists, links, images preserved)

The `_sitemap.md` file contains:
- Total pages discovered
- Table of all pages with: title, URL, crawl depth, and filename
- Any errors encountered during crawling

## After Crawling

6. Report the results to the user:
   - How many pages were found
   - Where the files were saved
   - Any errors encountered
   - Offer to review specific page files or the sitemap index

## Parameters Reference

| Parameter | Flag | Default | Description |
|-----------|------|---------|-------------|
| URL | (positional) | *required* | Starting URL to crawl |
| Browser | `--browser` or `-b` | off | Use headless Chromium browser (bypasses bot protection) |
| Max pages | `--max-pages` or `-n` | 100 | Maximum number of pages to scrape |
| Max depth | `--max-depth` | 10 | How many link-levels deep to follow |
| Delay | `--delay` or `-d` | 0.5s | Seconds between requests (rate limiting) |
| Output dir | `--output-dir` or `-o` | `.tmp/sitemap/<domain>` | Where to save output files |

## Two Modes

### HTTP mode (default)
- Uses `requests` library — fast, lightweight, no browser needed
- Works for most standard websites
- Sends realistic browser headers to avoid basic bot detection

### Browser mode (`--browser`)
- Uses Playwright headless Chromium — executes JavaScript, handles cookies, passes bot protection
- **Required** for sites built on GoHighLevel, Squarespace, Wix, and other platforms with JS-based bot protection
- Slower but more reliable — if HTTP mode gets 403 errors, switch to browser mode
- Requires: `pip install playwright && python -m playwright install chromium`

## How It Works

- **BFS crawling**: Starts at the given URL, discovers all `<a href>` links on each page, and follows internal links breadth-first
- **Referrer tracking**: Passes the correct Referer header for each page (the page that linked to it)
- **Same-domain only**: Never follows links to external websites
- **Smart content extraction**: Finds the `<main>`, `<article>`, or primary content area — avoids navbars, footers, and boilerplate
- **Clean markdown conversion**: Uses `html2text` to produce readable markdown with headings, lists, links, and images preserved
- **URL normalization**: Handles trailing slashes, fragments (#), query params, and default ports
- **Skips non-pages**: Automatically ignores PDFs, images, CSS, JS, fonts, and other binary files
- **Rate limited**: Waits between requests to be polite to the server (configurable)

## Troubleshooting

- **403 errors on subpages** → Use `--browser` mode: `python execution/scrape_sitemap.py <URL> --browser`
- **"playwright not installed"** → Run `pip install playwright && python -m playwright install chromium`
- **"requests not installed"** → Run `pip install requests beautifulsoup4 html2text`
- **Crawl is too slow** → Reduce `--delay` to `0.2` (but be respectful of the server)
- **Too many pages** → Lower `--max-pages` or `--max-depth`
- **Missing pages** → Some pages may be loaded via JavaScript. Use `--browser` mode and increase `--max-depth`
- **Unicode errors in terminal** → Set `$env:PYTHONIOENCODING='utf-8'` before running (Windows PowerShell)
