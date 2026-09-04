import os
import json
import re
import requests

from bs4 import BeautifulSoup
from urllib.parse import urljoin, urlparse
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


def category_from_url(url):
    path = urlparse(url).path.strip("/")
    parts = path.split("/")

    if len(parts) < 3:
        return "Other"

    category = parts[1]

    names = {
        "sounds": "Sounds",
        "trucks": "Trucks",
        "trailers": "Trailers",
        "maps": "Maps",
        "cars": "Cars",
        "cars-bus": "Cars & Bus",
        "cars-and-bus": "Cars & Bus",
        "interiors": "Interiors",
        "tuning": "Tuning",
        "graphics": "Graphics",
        "other": "Other",
        "tools": "Tools",
        "skins": "Skins",
        "traffic": "Traffic",
    }

    return names.get(
        category,
        category.replace("-", " ").title()
    )


def find_card(anchor):
    node = anchor

    for _ in range(5):
        if node is None:
            break

        if hasattr(node, "find") and node.find("img"):
            return node

        node = node.parent

    return anchor


def clean_title(anchor):
    # Najpierw próbujemy znaleźć normalny nagłówek
    heading = anchor.find(["h1", "h2", "h3", "h4", "h5"])

    if heading:
        title = heading.get_text(" ", strip=True)
        if title:
            return title

    # Jeżeli ModLand nie używa headingu,
    # bierzemy pierwszy sensowny kawałek tekstu
    strings = list(anchor.stripped_strings)

    for text in strings:
        text = text.strip()

        if not text:
            continue

        if text.lower() in [
            "view mod",
            "download",
            "read more"
        ]:
            continue

        if len(text) >= 5:
            return text

    return "Unknown Mod"


def extract_mods(page, page_url, game):
    html = fetch_html(page, page_url)

    if "just a moment" in html.lower():
        print(f"{game}: Cloudflare challenge - skipping")
        return []

    soup = BeautifulSoup(html, "html.parser")

    mods = []
    used = set()

    if game == "ETS2":
        required_path = "/euro-truck-simulator-2/"
    else:
        required_path = "/american-truck-simulator-mods/"

    for a in soup.find_all("a", href=True):
        href = a.get("href", "").strip()

        if not href:
            continue

        full = urljoin("https://www.modland.net", href)

        if required_path not in full:
            continue

        if "/newest" in full:
            continue

        path = urlparse(full).path.strip("/")
        parts = path.split("/")

        # np.:
        # euro-truck-simulator-2/sounds/mod-name.html
        # Muszą być co najmniej 3 części
        if len(parts) < 3:
            continue

        # Większość prawdziwych stron modów ModLand kończy się .html
        if not parts[-1].lower().endswith(".html"):
            continue

        if full in used:
            continue

        used.add(full)

        title = clean_title(a)
        card = find_card(a)

        card_text = card.get_text(
            " ",
            strip=True
        )

        # VERSION
        version = "Unknown"

        version_match = re.search(
            r"\bv\d+(?:\.\d+)*(?:[A-Za-z0-9._-]*)?",
            card_text,
            re.IGNORECASE
        )

        if version_match:
            version = version_match.group(0)

        # GAME VERSION
        game_version = "Unknown"

        gv_matches = re.findall(
            r"\b1\.\d{2}(?:\.[0-9xX]+)?\b",
            card_text
        )

        if gv_matches:
            game_version = gv_matches[-1]

        # UPLOADER
        uploader = "Unknown"

        uploader_match = re.search(
            r"\bby\s+([A-Za-z0-9_.-]+)",
            card_text,
            re.IGNORECASE
        )

        if uploader_match:
            uploader = uploader_match.group(1)

        # IMAGE
        image = None
        img = card.find("img")

        if img:
            image_url = (
                img.get("data-src")
                or img.get("data-lazy-src")
                or img.get("src")
            )

            if image_url:
                image = urljoin(
                    "https://www.modland.net",
                    image_url
                )

        mods.append({
            "title": title,
            "url": full,
            "game": (
                "Euro Truck Simulator 2"
                if game == "ETS2"
                else "American Truck Simulator"
            ),
            "short_game": game,
            "version": version,
            "game_version": game_version,
            "category": category_from_url(full),
            "uploader": uploader,
            "image": image,
        })

    print(f"{game}: Found {len(mods)} mod pages")

    return mods


def send_discord(mod):
    embed = {
        "author": {
            "name": (
                mod["uploader"]
                if mod["uploader"] != "Unknown"
                else "ModLand.net"
            )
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
    all_mods = []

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
            mods = extract_mods(
                page,
                page_url,
                game
            )

            all_mods.extend(mods)

            for mod in mods:
                current_seen.add(mod["url"])

                if (
                    old_seen is not None
                    and mod["url"] not in old_seen
                ):
                    new_mods.append(mod)

        # Ręczne odpalenie w Actions = TEST
        # Wyśle jeden najnowszy istniejący mod.
        if (
            os.getenv("GITHUB_EVENT_NAME") == "workflow_dispatch"
            and all_mods
        ):
            send_discord(all_mods[0])

            print(
                "MANUAL TEST SENT:",
                all_mods[0]["title"]
            )

            save_seen(
                current_seen
                | (old_seen or set())
            )

            browser.close()
            return

        # Pierwsze automatyczne uruchomienie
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

        for mod in reversed(new_mods):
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
