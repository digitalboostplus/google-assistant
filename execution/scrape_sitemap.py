#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Sitemap Scraper — Crawls a website, discovers all pages, and saves each as markdown.

Usage:
    python execution/scrape_sitemap.py <url> [--output-dir <dir>] [--max-pages <n>] [--delay <seconds>] [--max-depth <n>]

Examples:
    python execution/scrape_sitemap.py https://example.com
    python execution/scrape_sitemap.py https://example.com --max-pages 50 --delay 1.0
    python execution/scrape_sitemap.py https://example.com --output-dir .tmp/sitemap/example --max-depth 5

Output:
    .tmp/sitemap/<domain>/
    ├── _sitemap.md          # Index of all discovered pages
    ├── index.md             # Homepage content
    ├── about.md             # /about page content
    ├── about-team.md        # /about/team page content
    └── ...                  # One .md per page

Dependencies:
    pip install requests beautifulsoup4 html2text
"""

import argparse
import os
import re
import sys
import time
from collections import deque
from urllib.parse import urljoin, urlparse, urlunparse

try:
    import requests
except ImportError:
    print("ERROR: 'requests' not installed. Run: pip install requests")
    sys.exit(1)

try:
    from bs4 import BeautifulSoup
except ImportError:
    print("ERROR: 'beautifulsoup4' not installed. Run: pip install beautifulsoup4")
    sys.exit(1)

try:
    import html2text
except ImportError:
    print("ERROR: 'html2text' not installed. Run: pip install html2text")
    sys.exit(1)

# Playwright is optional — only needed with --browser flag
PLAYWRIGHT_AVAILABLE = False
try:
    from playwright.sync_api import sync_playwright
    PLAYWRIGHT_AVAILABLE = True
except ImportError:
    pass


# ============ CONFIGURATION ============
DEFAULT_MAX_PAGES = 100
DEFAULT_DELAY = 0.5  # seconds between requests (be polite)
DEFAULT_MAX_DEPTH = 10
DEFAULT_OUTPUT_BASE = ".tmp/sitemap"

# File extensions to skip (not HTML pages)
SKIP_EXTENSIONS = {
    '.pdf', '.jpg', '.jpeg', '.png', '.gif', '.svg', '.webp', '.ico',
    '.mp4', '.mp3', '.avi', '.mov', '.wmv', '.flv', '.webm',
    '.zip', '.tar', '.gz', '.rar', '.7z',
    '.css', '.js', '.json', '.xml', '.rss', '.atom',
    '.woff', '.woff2', '.ttf', '.eot', '.otf',
    '.doc', '.docx', '.xls', '.xlsx', '.ppt', '.pptx',
    '.exe', '.dmg', '.apk', '.msi',
}

# Realistic browser User-Agent to avoid bot detection (403 blocks)
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"

# html2text configuration
H2T = html2text.HTML2Text()
H2T.ignore_links = False
H2T.ignore_images = False
H2T.ignore_emphasis = False
H2T.body_width = 0  # No line wrapping
H2T.skip_internal_links = False
H2T.inline_links = True
H2T.protect_links = True
H2T.wrap_links = False
H2T.unicode_snob = True


# ============ URL UTILITIES ============
def normalize_url(url, base_url=None):
    """Normalize a URL: remove fragments, trailing slashes, default ports."""
    if base_url:
        url = urljoin(base_url, url)

    parsed = urlparse(url)

    # Only follow http/https
    if parsed.scheme not in ('http', 'https'):
        return None

    # Remove fragment
    parsed = parsed._replace(fragment='')

    # Remove trailing slash from path (unless it's just '/')
    path = parsed.path
    if path != '/' and path.endswith('/'):
        path = path.rstrip('/')
    parsed = parsed._replace(path=path)

    # Remove default ports
    netloc = parsed.netloc
    if ':80' in netloc and parsed.scheme == 'http':
        netloc = netloc.replace(':80', '')
    elif ':443' in netloc and parsed.scheme == 'https':
        netloc = netloc.replace(':443', '')
    parsed = parsed._replace(netloc=netloc)

    return urlunparse(parsed)


def is_same_domain(url, base_domain):
    """Check if a URL belongs to the same domain (or subdomain)."""
    parsed = urlparse(url)
    url_domain = parsed.netloc.lower()
    base = base_domain.lower()

    # Exact match or subdomain match
    return url_domain == base or url_domain.endswith('.' + base)


def should_skip_url(url):
    """Check if URL should be skipped based on file extension."""
    parsed = urlparse(url)
    path = parsed.path.lower()

    for ext in SKIP_EXTENSIONS:
        if path.endswith(ext):
            return True

    # Skip common non-page paths
    skip_patterns = [
        '/wp-admin', '/wp-login', '/wp-json', '/feed',
        '/xmlrpc', '/trackback', '/cgi-bin',
        'mailto:', 'tel:', 'javascript:', 'data:',
    ]
    for pattern in skip_patterns:
        if pattern in url.lower():
            return True

    return False


def url_to_filename(url, base_url):
    """Convert a URL path to a safe filename.

    Examples:
        https://example.com/           → index.md
        https://example.com/about      → about.md
        https://example.com/about/team → about-team.md
        https://example.com/blog?p=1   → blog-p-1.md
    """
    parsed = urlparse(url)
    path = parsed.path.strip('/')

    if not path:
        return 'index'

    # Replace path separators with hyphens
    name = path.replace('/', '-')

    # Add query params if present
    if parsed.query:
        query_safe = re.sub(r'[^a-zA-Z0-9]', '-', parsed.query)
        name = f"{name}-{query_safe}"

    # Clean up: only alphanumeric and hyphens
    name = re.sub(r'[^a-zA-Z0-9\-]', '-', name)
    name = re.sub(r'-+', '-', name)  # collapse multiple hyphens
    name = name.strip('-')

    # Truncate if too long
    if len(name) > 100:
        name = name[:100].rstrip('-')

    return name if name else 'index'


# ============ SCRAPING ENGINE ============
class SitemapScraper:
    """BFS crawler that discovers pages and extracts content as markdown."""

    def __init__(self, start_url, output_dir=None, max_pages=DEFAULT_MAX_PAGES,
                 delay=DEFAULT_DELAY, max_depth=DEFAULT_MAX_DEPTH, use_browser=False):
        self.start_url = normalize_url(start_url)
        self.base_domain = urlparse(self.start_url).netloc
        self.max_pages = max_pages
        self.delay = delay
        self.max_depth = max_depth
        self.use_browser = use_browser

        # Output directory
        if output_dir:
            self.output_dir = output_dir
        else:
            domain_safe = re.sub(r'[^a-zA-Z0-9\.\-]', '_', self.base_domain)
            self.output_dir = os.path.join(DEFAULT_OUTPUT_BASE, domain_safe)

        # Crawl state
        self.visited = set()
        self.queue = deque()  # (url, depth, referrer_url)
        self.pages = []  # list of dicts: {url, title, filename, status, depth}
        self.errors = []

        # Session for connection pooling with realistic browser headers
        self.session = requests.Session()
        self.session.headers.update({
            'User-Agent': USER_AGENT,
            'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8',
            'Accept-Language': 'en-US,en;q=0.9',
            'Accept-Encoding': 'gzip, deflate',
            'DNT': '1',
            'Connection': 'keep-alive',
            'Upgrade-Insecure-Requests': '1',
            'Sec-Fetch-Dest': 'document',
            'Sec-Fetch-Mode': 'navigate',
            'Sec-Fetch-Site': 'none',
            'Sec-Fetch-User': '?1',
            'Sec-CH-UA': '"Google Chrome";v="131", "Chromium";v="131", "Not_A Brand";v="24"',
            'Sec-CH-UA-Mobile': '?0',
            'Sec-CH-UA-Platform': '"Windows"',
            'Cache-Control': 'max-age=0',
        })

        # Playwright browser (initialized lazily)
        self._playwright = None
        self._browser = None
        self._browser_context = None
        self._page = None

    def crawl(self):
        """Main BFS crawl loop."""
        print(f"\n{'='*60}")
        print(f"  SITEMAP SCRAPER")
        print(f"{'='*60}")
        print(f"  URL:        {self.start_url}")
        print(f"  Domain:     {self.base_domain}")
        print(f"  Max pages:  {self.max_pages}")
        print(f"  Max depth:  {self.max_depth}")
        print(f"  Delay:      {self.delay}s")
        print(f"  Mode:       {'Browser (Playwright)' if self.use_browser else 'HTTP (requests)'}")
        print(f"  Output:     {self.output_dir}")
        print(f"{'='*60}\n")

        # Create output directory
        os.makedirs(self.output_dir, exist_ok=True)

        # Establish session
        if self.use_browser:
            print(f"  Starting browser...")
            self._start_browser()
            print(f"  Browser ready.")
        else:
            print(f"  Establishing session...")
            try:
                init_resp = self.session.get(self.start_url, timeout=15, allow_redirects=True)
                print(f"  Session established (HTTP {init_resp.status_code}, cookies: {len(self.session.cookies)})")
            except requests.RequestException:
                print(f"  Warning: Could not establish initial session")

        # Seed the queue with referrer tracking
        self.queue.append((self.start_url, 0, None))
        self.visited.add(self.start_url)

        page_count = 0

        while self.queue and page_count < self.max_pages:
            url, depth, referrer = self.queue.popleft()

            if depth > self.max_depth:
                continue

            page_count += 1
            print(f"  [{page_count}/{self.max_pages}] Depth {depth}: {url}")

            try:
                page_data = self._process_page(url, depth, referrer)
                if page_data:
                    self.pages.append(page_data)

                # Be polite
                if self.delay > 0:
                    time.sleep(self.delay)

            except KeyboardInterrupt:
                print("\n  ⚠ Crawl interrupted by user. Saving progress...")
                break
            except Exception as e:
                error_msg = f"Unexpected error on {url}: {str(e)}"
                print(f"    ✗ {error_msg}")
                self.errors.append(error_msg)

        # Generate sitemap index
        self._generate_sitemap()

        # Print summary
        self._print_summary()

        # Cleanup browser if used
        self._stop_browser()

        return self.pages

    def _start_browser(self):
        """Initialize Playwright browser."""
        self._playwright = sync_playwright().start()
        self._browser = self._playwright.chromium.launch(headless=True)
        self._browser_context = self._browser.new_context(
            user_agent=USER_AGENT,
            viewport={'width': 1920, 'height': 1080},
        )
        self._page = self._browser_context.new_page()

    def _stop_browser(self):
        """Cleanup Playwright browser."""
        if self._browser_context:
            self._browser_context.close()
        if self._browser:
            self._browser.close()
        if self._playwright:
            self._playwright.stop()

    def _fetch_page(self, url, referrer=None):
        """Fetch a page using either requests or Playwright browser.
        Returns (html_content, status_code) or (None, status_code).
        """
        if self.use_browser:
            return self._fetch_with_browser(url, referrer)
        else:
            return self._fetch_with_requests(url, referrer)

    def _fetch_with_browser(self, url, referrer=None):
        """Fetch a page using Playwright headless browser."""
        try:
            if referrer:
                self._page.set_extra_http_headers({'Referer': referrer})

            response = self._page.goto(url, wait_until='networkidle', timeout=30000)

            if response is None:
                return None, 0

            status = response.status
            if status != 200:
                return None, status

            # Wait a bit for any dynamic content
            self._page.wait_for_timeout(1000)
            html_content = self._page.content()
            return html_content, status

        except Exception as e:
            print(f"    ✗ Browser error: {str(e)[:100]}")
            return None, 0

    def _fetch_with_requests(self, url, referrer=None):
        """Fetch a page using requests library."""
        try:
            req_headers = {}
            if referrer:
                req_headers['Referer'] = referrer
            else:
                req_headers['Referer'] = self.start_url

            response = self.session.get(url, timeout=15, allow_redirects=True,
                                        headers=req_headers)

            # Retry on 403 with same-origin headers
            if response.status_code == 403:
                time.sleep(1.5)
                retry_headers = {
                    'Referer': referrer or self.start_url,
                    'Sec-Fetch-Site': 'same-origin',
                    'Sec-Fetch-Mode': 'navigate',
                    'Sec-Fetch-Dest': 'document',
                }
                response = self.session.get(url, timeout=15, allow_redirects=True,
                                            headers=retry_headers)

            content_type = response.headers.get('Content-Type', '')
            if 'text/html' not in content_type and 'application/xhtml' not in content_type:
                return None, -1  # Not HTML

            if response.status_code != 200:
                return None, response.status_code

            return response.text, response.status_code

        except requests.RequestException as e:
            print(f"    ✗ Request failed: {str(e)[:100]}")
            return None, 0

    def _process_page(self, url, depth, referrer=None):
        """Fetch a page, extract links, convert content to markdown, and save."""
        html_content, status_code = self._fetch_page(url, referrer)

        if status_code == -1:
            print(f"    ↳ Skipped (not HTML)")
            return None

        if html_content is None:
            if status_code > 0:
                print(f"    ↳ HTTP {status_code}")
                self.errors.append(f"HTTP {status_code} for {url}")
            else:
                self.errors.append(f"Failed to fetch {url}")
            return None

        # Parse HTML
        soup = BeautifulSoup(html_content, 'html.parser')

        # Extract title
        title_tag = soup.find('title')
        title = title_tag.get_text(strip=True) if title_tag else 'Untitled'

        # Extract meta description
        meta_desc = ''
        meta_tag = soup.find('meta', attrs={'name': 'description'})
        if meta_tag:
            meta_desc = meta_tag.get('content', '')

        # Discover links (only if we haven't maxed out)
        if depth < self.max_depth:
            self._discover_links(soup, url, depth)

        # Convert content to markdown
        markdown_content = self._html_to_markdown(soup, url, title, meta_desc)

        # Save to file
        filename = url_to_filename(url, self.start_url)
        filepath = os.path.join(self.output_dir, f"{filename}.md")
        with open(filepath, 'w', encoding='utf-8') as f:
            f.write(markdown_content)

        print(f"    ✓ Saved: {filename}.md ({len(markdown_content)} chars)")

        return {
            'url': url,
            'title': title,
            'description': meta_desc,
            'filename': f"{filename}.md",
            'status': status_code,
            'depth': depth,
            'size': len(markdown_content),
        }

    def _discover_links(self, soup, current_url, current_depth):
        """Find all internal links on the page and add to queue."""
        for tag in soup.find_all('a', href=True):
            href = tag['href'].strip()

            # Skip empty, anchors-only, and special protocols
            if not href or href.startswith('#') or href.startswith('mailto:') or \
               href.startswith('tel:') or href.startswith('javascript:'):
                continue

            # Normalize
            full_url = normalize_url(href, current_url)
            if not full_url:
                continue

            # Must be same domain
            if not is_same_domain(full_url, self.base_domain):
                continue

            # Skip non-page resources
            if should_skip_url(full_url):
                continue

            # Skip already visited or queued
            if full_url not in self.visited:
                self.visited.add(full_url)
                self.queue.append((full_url, current_depth + 1, current_url))

    def _html_to_markdown(self, soup, url, title, meta_desc):
        """Convert page HTML to clean markdown with metadata header."""
        # Remove unwanted elements
        for tag_name in ['script', 'style', 'noscript', 'iframe', 'svg']:
            for tag in soup.find_all(tag_name):
                tag.decompose()

        # Try to find the main content area
        main_content = (
            soup.find('main') or
            soup.find('article') or
            soup.find(attrs={'role': 'main'}) or
            soup.find(id=re.compile(r'content|main', re.I)) or
            soup.find(class_=re.compile(r'content|main|post|article', re.I)) or
            soup.find('body')
        )

        if not main_content:
            main_content = soup

        # Convert HTML to markdown
        html_str = str(main_content)
        body_md = H2T.handle(html_str).strip()

        # Clean up excessive blank lines
        body_md = re.sub(r'\n{4,}', '\n\n\n', body_md)

        # Build the markdown file with frontmatter-style header
        lines = [
            f"# {title}",
            f"",
            f"> **Source:** {url}",
        ]

        if meta_desc:
            lines.append(f"> **Description:** {meta_desc}")

        lines.extend([
            f"",
            f"---",
            f"",
            body_md,
        ])

        return '\n'.join(lines)

    def _generate_sitemap(self):
        """Generate a _sitemap.md index file listing all discovered pages."""
        lines = [
            f"# Sitemap: {self.base_domain}",
            f"",
            f"> Crawled from: {self.start_url}",
            f"> Pages discovered: {len(self.pages)}",
            f"> Errors: {len(self.errors)}",
            f"",
            f"---",
            f"",
            f"## Pages",
            f"",
            f"| # | Page | Depth | File |",
            f"|---|------|-------|------|",
        ]

        for i, page in enumerate(self.pages, 1):
            title_short = page['title'][:60] + ('...' if len(page['title']) > 60 else '')
            lines.append(
                f"| {i} | [{title_short}]({page['url']}) | {page['depth']} | [{page['filename']}]({page['filename']}) |"
            )

        if self.errors:
            lines.extend([
                f"",
                f"---",
                f"",
                f"## Errors ({len(self.errors)})",
                f"",
            ])
            for error in self.errors:
                lines.append(f"- {error}")

        sitemap_content = '\n'.join(lines)
        sitemap_path = os.path.join(self.output_dir, '_sitemap.md')
        with open(sitemap_path, 'w', encoding='utf-8') as f:
            f.write(sitemap_content)

        print(f"\n  📄 Sitemap index saved: _sitemap.md")

    def _print_summary(self):
        """Print crawl summary."""
        print(f"\n{'='*60}")
        print(f"  CRAWL COMPLETE")
        print(f"{'='*60}")
        print(f"  Pages scraped:  {len(self.pages)}")
        print(f"  Errors:         {len(self.errors)}")
        print(f"  Output dir:     {os.path.abspath(self.output_dir)}")
        print(f"{'='*60}")

        if self.pages:
            print(f"\n  Files created:")
            for page in self.pages:
                print(f"    • {page['filename']:40s}  ({page['title'][:50]})")
        print()


# ============ CLI ============
def main():
    parser = argparse.ArgumentParser(
        description="Crawl a website, build a sitemap, and save each page as markdown.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python execution/scrape_sitemap.py https://example.com
  python execution/scrape_sitemap.py https://example.com --max-pages 50
  python execution/scrape_sitemap.py https://example.com --output-dir .tmp/sitemap/mysite --max-depth 3
        """
    )
    parser.add_argument('url', help='The starting URL to crawl')
    parser.add_argument('--output-dir', '-o', default=None,
                        help=f'Output directory (default: {DEFAULT_OUTPUT_BASE}/<domain>)')
    parser.add_argument('--max-pages', '-n', type=int, default=DEFAULT_MAX_PAGES,
                        help=f'Maximum pages to crawl (default: {DEFAULT_MAX_PAGES})')
    parser.add_argument('--delay', '-d', type=float, default=DEFAULT_DELAY,
                        help=f'Delay between requests in seconds (default: {DEFAULT_DELAY})')
    parser.add_argument('--max-depth', type=int, default=DEFAULT_MAX_DEPTH,
                        help=f'Maximum link depth to follow (default: {DEFAULT_MAX_DEPTH})')
    parser.add_argument('--browser', '-b', action='store_true',
                        help='Use headless browser (Playwright) instead of HTTP requests. '
                             'Required for sites with JavaScript bot protection. '
                             'Install: pip install playwright && python -m playwright install chromium')

    args = parser.parse_args()

    # Validate URL
    url = args.url
    if not url.startswith(('http://', 'https://')):
        url = 'https://' + url

    parsed = urlparse(url)
    if not parsed.netloc:
        print(f"ERROR: Invalid URL: {url}")
        sys.exit(1)

    # Check browser mode requirements
    if args.browser:
        if not PLAYWRIGHT_AVAILABLE:
            print("ERROR: Playwright is not installed.")
            print("  Install: pip install playwright")
            print("  Then:    python -m playwright install chromium")
            sys.exit(1)

    # Run crawler
    scraper = SitemapScraper(
        start_url=url,
        output_dir=args.output_dir,
        max_pages=args.max_pages,
        delay=args.delay,
        max_depth=args.max_depth,
        use_browser=args.browser,
    )

    scraper.crawl()


if __name__ == '__main__':
    main()
