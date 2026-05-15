#!/usr/bin/env python3
"""
Gallery media scraper for 1818california.com
Downloads all images and videos from the Gallery section.

Requirements:
    pip install requests beautifulsoup4 playwright
    playwright install chromium
"""

import os
import re
import sys
import time
import hashlib
import mimetypes
import argparse
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

OUTPUT_DIR = "gallery_downloads"
BASE_URL = "https://1818california.com/"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": BASE_URL,
}

IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".avif", ".svg", ".bmp", ".tiff"}
VIDEO_EXTENSIONS = {".mp4", ".webm", ".ogg", ".mov", ".avi", ".mkv", ".m4v"}


def is_media_url(url: str, exts: set) -> bool:
    path = urlparse(url).path.lower()
    return any(path.endswith(ext) for ext in exts)


def safe_filename(url: str, content_type: str = "") -> str:
    parsed = urlparse(url)
    name = os.path.basename(parsed.path) or hashlib.md5(url.encode()).hexdigest()
    if "." not in name:
        ext = mimetypes.guess_extension(content_type.split(";")[0].strip()) or ""
        name += ext
    # Sanitise
    name = re.sub(r'[<>:"/\\|?*]', "_", name)
    return name


def download_file(session: requests.Session, url: str, dest_dir: Path) -> bool:
    try:
        resp = session.get(url, stream=True, timeout=30, headers=HEADERS)
        resp.raise_for_status()
        content_type = resp.headers.get("content-type", "")
        filename = safe_filename(url, content_type)
        filepath = dest_dir / filename
        # Avoid overwriting duplicates — append hash suffix
        if filepath.exists():
            stem, suffix = filepath.stem, filepath.suffix
            short_hash = hashlib.md5(url.encode()).hexdigest()[:6]
            filepath = dest_dir / f"{stem}_{short_hash}{suffix}"
        with open(filepath, "wb") as f:
            for chunk in resp.iter_content(chunk_size=8192):
                f.write(chunk)
        size_kb = filepath.stat().st_size // 1024
        print(f"  [OK] {filename} ({size_kb} KB)")
        return True
    except Exception as exc:
        print(f"  [FAIL] {url} — {exc}")
        return False


def extract_media_urls_from_html(html: str, page_url: str) -> tuple[set, set]:
    """Return (image_urls, video_urls) found in HTML."""
    soup = BeautifulSoup(html, "html.parser")
    images: set[str] = set()
    videos: set[str] = set()

    # ── Locate the gallery section ──────────────────────────────────────────
    gallery_section = (
        soup.find(id=re.compile(r"gallery", re.I))
        or soup.find(class_=re.compile(r"gallery", re.I))
        or soup.find("section", string=re.compile(r"gallery", re.I))
        # fall back to the full page so nothing is missed
        or soup
    )

    def abs_url(href: str) -> str:
        return urljoin(page_url, href)

    # <img src / data-src / data-lazy-src / srcset>
    for img in gallery_section.find_all("img"):
        for attr in ("src", "data-src", "data-lazy-src", "data-original", "data-full-src"):
            val = img.get(attr, "").strip()
            if val and not val.startswith("data:"):
                images.add(abs_url(val))
        srcset = img.get("srcset", "")
        for part in srcset.split(","):
            url_part = part.strip().split()[0]
            if url_part:
                images.add(abs_url(url_part))

    # <a href> pointing directly at an image or video
    for a in gallery_section.find_all("a", href=True):
        href = a["href"].strip()
        if is_media_url(href, IMAGE_EXTENSIONS):
            images.add(abs_url(href))
        elif is_media_url(href, VIDEO_EXTENSIONS):
            videos.add(abs_url(href))

    # CSS background-image in style attributes
    for tag in gallery_section.find_all(style=True):
        matches = re.findall(r'url\(["\']?([^"\')\s]+)["\']?\)', tag["style"])
        for m in matches:
            if is_media_url(m, IMAGE_EXTENSIONS):
                images.add(abs_url(m))

    # <video> and <source>
    for video in gallery_section.find_all("video"):
        src = video.get("src", "").strip()
        if src:
            videos.add(abs_url(src))
        poster = video.get("poster", "").strip()
        if poster:
            images.add(abs_url(poster))
    for source in gallery_section.find_all("source"):
        src = source.get("src", "").strip()
        if src:
            if is_media_url(src, VIDEO_EXTENSIONS):
                videos.add(abs_url(src))
            elif is_media_url(src, IMAGE_EXTENSIONS):
                images.add(abs_url(src))

    # Embedded URLs in <script> blocks (JSON / JS literals)
    for script in gallery_section.find_all("script"):
        text = script.get_text()
        for pattern in (r'https?://[^\s\'"<>]+\.(?:jpg|jpeg|png|gif|webp|avif)',
                        r'https?://[^\s\'"<>]+\.(?:mp4|webm|mov|m4v)'):
            for m in re.finditer(pattern, text, re.I):
                url = m.group(0).rstrip(",;)")
                if is_media_url(url, IMAGE_EXTENSIONS):
                    images.add(url)
                elif is_media_url(url, VIDEO_EXTENSIONS):
                    videos.add(url)

    # Filter out obvious placeholders / tracking pixels
    images = {u for u in images if len(urlparse(u).path) > 4}

    return images, videos


def scrape_with_requests(session: requests.Session) -> tuple[set, set]:
    print(f"Fetching {BASE_URL} with requests...")
    resp = session.get(BASE_URL, timeout=30, headers=HEADERS)
    resp.raise_for_status()
    return extract_media_urls_from_html(resp.text, BASE_URL)


def scrape_with_playwright() -> tuple[set, set]:
    """Use Playwright to render JS-heavy pages."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("Playwright not installed. Run: pip install playwright && playwright install chromium")
        return set(), set()

    print("Launching headless browser (Playwright)...")
    images: set[str] = set()
    videos: set[str] = set()

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(extra_http_headers={"Referer": BASE_URL})

        # Capture network responses for media files
        def on_response(response):
            url = response.url
            ct = response.headers.get("content-type", "")
            if any(ext in url.lower() for ext in IMAGE_EXTENSIONS):
                images.add(url)
            elif any(ext in url.lower() for ext in VIDEO_EXTENSIONS):
                videos.add(url)
            elif "image" in ct:
                images.add(url)
            elif "video" in ct:
                videos.add(url)

        page.on("response", on_response)
        page.goto(BASE_URL, wait_until="networkidle", timeout=60000)

        # Click the Gallery nav link and wait for images to load
        gallery_nav = page.get_by_role("link", name=re.compile(r"navigate to gallery section", re.I))
        if gallery_nav.count() == 0:
            # Broader fallback: any element with the aria-label
            gallery_nav = page.locator('[aria-label="Navigate to Gallery section"]')
        if gallery_nav.count() > 0:
            print('Clicking "Navigate to Gallery section"...')
            gallery_nav.first.click()
            print("Waiting 5 seconds for gallery images to load...")
            time.sleep(5)
        else:
            print('Warning: could not find "Navigate to Gallery section" element — scraping full page.')

        # Scroll to trigger any remaining lazy loading
        for _ in range(5):
            page.evaluate("window.scrollBy(0, window.innerHeight)")
            time.sleep(0.5)

        # Also parse the rendered DOM
        html = page.content()
        dom_images, dom_videos = extract_media_urls_from_html(html, BASE_URL)
        images |= dom_images
        videos |= dom_videos

        browser.close()

    return images, videos


def main():
    parser = argparse.ArgumentParser(description="Download gallery media from 1818california.com")
    parser.add_argument("--output", default=OUTPUT_DIR, help="Output directory (default: gallery_downloads)")
    parser.add_argument("--js", action="store_true", help="Force Playwright (JS rendering) even if requests succeeds")
    parser.add_argument("--images-only", action="store_true", help="Download images only")
    parser.add_argument("--videos-only", action="store_true", help="Download videos only")
    args = parser.parse_args()

    out_dir = Path(args.output)
    img_dir = out_dir / "images"
    vid_dir = out_dir / "videos"
    img_dir.mkdir(parents=True, exist_ok=True)
    vid_dir.mkdir(parents=True, exist_ok=True)

    session = requests.Session()
    session.headers.update(HEADERS)

    images: set[str] = set()
    videos: set[str] = set()

    if args.js:
        images, videos = scrape_with_playwright()
    else:
        try:
            images, videos = scrape_with_requests(session)
            if not images and not videos:
                print("No media found with requests — trying Playwright...")
                images, videos = scrape_with_playwright()
        except requests.HTTPError as exc:
            print(f"HTTP error ({exc.response.status_code}) — falling back to Playwright...")
            images, videos = scrape_with_playwright()

    print(f"\nFound {len(images)} image(s) and {len(videos)} video(s).")

    if not args.videos_only:
        print(f"\nDownloading images → {img_dir}")
        for url in sorted(images):
            download_file(session, url, img_dir)

    if not args.images_only:
        print(f"\nDownloading videos → {vid_dir}")
        for url in sorted(videos):
            download_file(session, url, vid_dir)

    total = sum(1 for _ in out_dir.rglob("*") if _.is_file())
    print(f"\nDone. {total} file(s) saved to '{out_dir}/'.")


if __name__ == "__main__":
    main()
