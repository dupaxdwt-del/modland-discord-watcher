import os
import json
import re
import requests
from bs4 import BeautifulSoup
from urllib.parse import urljoin

WEBHOOK = os.environ["DISCORD_WEBHOOK_URL"]

PAGES = [
    ("ETS2", "https://www.modland.net/euro-truck-simulator-2/newest/today"),
    ("ATS", "https://www.modland.net/american-truck-simulator-mods/newest/today"),
]

HEADERS = {
    "User-Agent": "Mozilla/5.0"
}

STATE_FILE = "seen.json"


def load_seen():
    if not os.path.exists(STATE_FILE):
        return None

    with open(STATE_FILE, "r", encoding="utf-8") as f:
        return set(json.load(f))


def save_seen(seen):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(sorted(seen), f, indent=2)


def get_mod_links(url):
    r = requests.get(url, headers=HEADERS, timeout=30)
    r.raise_for_status()

    soup = BeautifulSoup(r.text, "html.parser")

    results = []

    for a in soup.find_all("a", href=True):
        href = a["href"]

        if (
            "/euro-truck-simulator-2/" in href
            or "/american-truck-simulator-mods/" in href
        ):
            full = urljoin("https://www.modland.net", href)

            text = a.get_text(" ", strip=True)

            if text and "/newest" not in full:
                results.append((text, full))

    unique = []
    used = set()

    for title, link in results:
        if link not in used:
            used.add(link)
            unique.append((title, link))

    return unique


def get_details(title, url, game):
    try:
        r = requests.get(url, headers=HEADERS, timeout=30)
        r.raise_for_status()
        soup = BeautifulSoup(r.text, "html.parser")

        og_title = soup.find("meta", property="og:title")
        if og_title and og_title.get("content"):
            title = og_title["content"].strip()

        og_image = soup.find("meta", property="og:image")
        image = og_image["content"] if og_image else None

        text = soup.get_text(" ", strip=True)

        version = "Unknown"
        game_version = "Unknown"
        category = "Other"

        m = re.search(r"Latest Version\s+([^\s]+)", text, re.I)
        if m:
            version = m.group(1)

        m = re.search(r"Game Version\s+([0-9.]+x?)", text, re.I)
        if m:
            game_version = m.group(1)

        m = re.search(r"Category\s+([A-Za-z &/-]+?)\s+Game Version", text, re.I)
        if m:
            category = m.group(1).strip()

        return {
            "title": title,
            "url": url,
            "game": "Euro Truck Simulator 2" if game == "ETS2" else "American Truck Simulator",
            "version": version,
            "game_version": game_version,
            "category": category,
            "image": image,
        }

    except Exception:
        return {
            "title": title,
            "url": url,
            "game": game,
            "version": "Unknown",
            "game_version": "Unknown",
            "category": "Other",
            "image": None,
        }


def send_discord(mod):
    embed = {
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
        embed["image"] = {"url": mod["image"]}

    payload = {
        "username": "ModLand.net",
        "embeds": [embed],
    }

    r = requests.post(WEBHOOK, json=payload, timeout=30)
    r.raise_for_status()


def main():
    old_seen = load_seen()
    current_seen = set()
    new_mods = []

    for game, page in PAGES:
        for title, link in get_mod_links(page):
            current_seen.add(link)

            if old_seen is not None and link not in old_seen:
                new_mods.append((game, title, link))

    # Pierwsze uruchomienie tylko zapamiętuje obecne mody.
    # Dzięki temu Discord nie dostanie nagle kilkudziesięciu starych wpisów.
    if old_seen is None:
        save_seen(current_seen)
        print(f"First run: saved {len(current_seen)} existing mods.")
        return

    for game, title, link in reversed(new_mods):
        mod = get_details(title, link, game)
        send_discord(mod)
        print("Sent:", mod["title"])

    save_seen(current_seen | old_seen)


if __name__ == "__main__":
    main()
