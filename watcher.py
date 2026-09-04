import os
import json
import re
import requests

from bs4 import BeautifulSoup
from urllib.parse import urljoin
from playwright.sync_api import sync_playwright


WEBHOOK = os.environ["DISCORD_WEBHOOK_URL"]

PAGES = [
    ("ETS2", "https://www.modland.net/euro-truck-simulator-2/newest/today"),
    ("ATS", "https://www.modland.net/american-truck-simulator-mods/newest/today"),
]

STATE_FILE = "seen.json"


def load_seen():
    if not os.path.exists(STATE_FILE):
        return None

    with open(STATE_FILE, "r", encoding="utf-8") as f:
        return set(json.load(f))


def save_seen(seen):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(sorted(seen), f, indent=2)


def fetch_html(page, url):
    print("Opening:", url)

    page.goto(
        url,
        wait_until="domcontentloaded",
        timeout=60000
    )

    page.wait_for_timeout(4000)

    return page.content()


def get_mod_links(page, url):
    html = fetch_html(page, url)
    soup = BeautifulSoup(html, "html.parser")

    results = []
    used = set()

    for a in soup.find_all("a", href=True):
        href = a.get("href", "").strip()
        text = a.get_text(" ", strip=True)

        if not href or not text:
            continue

        full = urljoin("https://www.modland.net", href)

        # Pomijamy listingi, kategorie i inne strony systemowe
        bad_parts = [
            "/newest",
            "/category/",
            "/categories/",
            "/cars-bus",
            "/cars-and-bus",
            "/trucks",
            "/trailers",
            "/sounds",
            "/maps",
        ]

        if any(full.rstrip("/").endswith(x) for x in bad_parts):
            continue

        # Musi należeć do ETS2 albo ATS
        if not (
            "/euro-truck-simulator-2/" in full
            or "/american-truck-simulator-mods/" in full
        ):
            continue

        # Link musi prowadzić głębiej niż tylko do kategorii
        path = full.split("modland.net", 1)[-1].strip("/")
        if path.count("/") < 2:
            continue

        if full not in used:
            used.add(full)
            results.append((text, full))

    print(f"Found {len(results)} possible mod links")
    return results

    for a in soup.find_all("a", href=True):
        href = a.get("href", "")
        text = a.get_text(" ", strip=True)

        if not text:
            continue

        if "/newest" in href:
            continue

        if (
            "/euro-truck-simulator-2/" in href
            or "/american-truck-simulator-mods/" in href
        ):
            full = urljoin("https://www.modland.net", href)

            results.append((text, full))

    unique = []
    used = set()

    for title, link in results:
        if link not in used:
            used.add(link)
            unique.append((title, link))

    print(f"Found {len(unique)} possible mod links")

    return unique


def get_details(page, title, url, game):
    try:
        html = fetch_html(page, url)
        if "cloudflare" in html.lower() and "just a moment" in html.lower():
            raise Exception("Cloudflare challenge detected")
        soup = BeautifulSoup(html, "html.parser")

        og_title = soup.find("meta", property="og:title")

        if og_title and og_title.get("content"):
            title = og_title["content"].strip()

        og_image = soup.find("meta", property="og:image")

        image = None

        if og_image and og_image.get("content"):
            image = urljoin(
                "https://www.modland.net",
                og_image["content"]
            )

        text = soup.get_text(" ", strip=True)

        version = "Unknown"
        game_version = "Unknown"
        category = "Other"
        uploader = "Unknown"

        match = re.search(
            r"Latest Version\s+([^\s]+)",
            text,
            re.IGNORECASE
        )

        if match:
            version = match.group(1)

        match = re.search(
            r"Game Version\s+([0-9.]+x?)",
            text,
            re.IGNORECASE
        )

        if match:
            game_version = match.group(1)

        match = re.search(
            r"Category\s+(.+?)\s+Game Version",
            text,
            re.IGNORECASE
        )

        if match:
            category = match.group(1).strip()

        match = re.search(
            r"\bby\s+([A-Za-z0-9_.-]+)",
            text,
            re.IGNORECASE
        )

        if match:
            uploader = match.group(1)

        return {
            "title": title,
            "url": url,
            "game": (
                "Euro Truck Simulator 2"
                if game == "ETS2"
                else "American Truck Simulator"
            ),
            "version": version,
            "game_version": game_version,
            "category": category,
            "uploader": uploader,
            "image": image,
        }

    except Exception as e:
        print("Detail error:", e)

        return {
            "title": title,
            "url": url,
            "game": game,
            "version": "Unknown",
            "game_version": "Unknown",
            "category": "Other",
            "uploader": "Unknown",
            "image": None,
        }


def send_discord(mod):
    embed = {
        "author": {
            "name": mod["uploader"]
        },

        "title": f"New Mod Uploaded: {mod['title']}",
        "url": mod["url"],

        "description": f"Version **{mod['version']}**",

        "fields": [
            {
                "name": "Game",
                "value": mod["game"],
                "inline": True,
            },
            {
                "name": "Category",
                "value": mod["category"],
                "inline": True,
            },
            {
                "name": "Supported Game Versions",
                "value": mod["game_version"],
                "inline": True,
            },
        ],

        "footer": {
            "text": "Provided by ModLand.net"
        },
    }

    if mod["image"]:
        embed["image"] = {
            "url": mod["image"]
        }

    payload = {
        "username": "ModLand.net",
        "embeds": [embed],
    }

    response = requests.post(
        WEBHOOK,
        json=payload,
        timeout=30
    )

    response.raise_for_status()


def main():
    old_seen = load_seen()

    current_seen = set()
    new_mods = []

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True
        )

        context = browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            ),
            locale="en-US",
            viewport={
                "width": 1920,
                "height": 1080
            }
        )

        page = context.new_page()

        for game, page_url in PAGES:
            mods = get_mod_links(page, page_url)

            if game == "ETS2" and mods:
                title, link = mods[0]
                mod = get_details(page, title, link, game)
                send_discord(mod)
                print("TEST SENT:", mod["title"])
                browser.close()
                return

            for title, link in mods:
                current_seen.add(link)

                if old_seen is not None and link not in old_seen:
                    new_mods.append(
                        (game, title, link)
                    )

        if old_seen is None:
            save_seen(current_seen)

            print(
                f"First run: saved "
                f"{len(current_seen)} existing mods."
            )

            browser.close()
            return

        print(
            f"New mods detected: {len(new_mods)}"
        )

        for game, title, link in reversed(new_mods):
            mod = get_details(
                page,
                title,
                link,
                game
            )

            send_discord(mod)

            print(
                "Sent:",
                mod["title"]
            )

        browser.close()

    save_seen(
        current_seen | old_seen
    )


if __name__ == "__main__":
    main()
