import os
import json
import re
import time
import requests

from bs4 import BeautifulSoup, Tag
from urllib.parse import urljoin, urlparse
from datetime import datetime, timezone
from playwright.sync_api import sync_playwright


WEBHOOK = os.environ["DISCORD_WEBHOOK_URL"]

STATE_FILE = "seen.json"

# False = tylko nowe uploady.
# True = także aktualizacje już istniejących modów.
TRACK_UPDATES = False

SOURCES = [
    {
        "id": "ETS2",
        "name": "Euro Truck Simulator 2",
        "urls": [
            "https://www.modland.net/euro-truck-simulator-2/newest/today",
            "https://www.modland.net/euro-truck-simulator-2/newest",
        ],
    },
    {
        "id": "ATS",
        "name": "American Truck Simulator",
        "urls": [
            "https://www.modland.net/american-truck-simulator-mods/newest/today",
            "https://www.modland.net/american-truck-simulator-mods/newest",
        ],
    },
]


# =========================================================
# STATE
# =========================================================

def load_seen():
    if not os.path.exists(STATE_FILE):
        return set()

    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)

        # Obsługa starego formatu: zwykła lista.
        if isinstance(data, list):
            return set(data)

        # Gdyby później seen.json był dict.
        if isinstance(data, dict):
            values = data.get("seen", [])
            if isinstance(values, list):
                return set(values)

    except Exception as e:
        print("Could not load seen.json:", e)

    return set()


def save_seen(seen):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(
            sorted(seen),
            f,
            indent=2,
            ensure_ascii=False
        )


# =========================================================
# BASIC HELPERS
# =========================================================

def normalize_space(text):
    return re.sub(r"\s+", " ", text or "").strip()


def clean_title(text):
    text = normalize_space(text)

    # Usuwa np.:
    # Mercedes-Benz Atego MP4 2766 - 7 - 3
    text = re.sub(
        r"(?:\s*-\s*\d+){1,}\s*$",
        "",
        text
    ).strip()

    # Sporadyczne liczniki na końcu bez myślników.
    text = re.sub(
        r"\s+\d+\s+\d+\s*$",
        "",
        text
    ).strip()

    return text


def source_root(game_id):
    if game_id == "ETS2":
        return "euro-truck-simulator-2"

    return "american-truck-simulator-mods"


def valid_mod_url(url, game_id):
    parsed = urlparse(url)
    parts = parsed.path.strip("/").split("/")

    root = source_root(game_id)

    if len(parts) < 3:
        return False

    if parts[0] != root:
        return False

    if parts[1] in {
        "newest",
        "version",
        "category",
        "categories",
        "top-rated",
        "top-downloaded",
        "trending",
    }:
        return False

    if not parts[-1].lower().endswith(".html"):
        return False

    return True


def category_from_url(url):
    parts = urlparse(url).path.strip("/").split("/")

    if len(parts) < 3:
        return "Other"

    slug = parts[1].lower()

    mapping = {
        "trucks": "Trucks",
        "trailers": "Trailers",
        "sounds": "Sounds",
        "maps": "Maps",
        "cars": "Cars",
        "cars-bus": "Cars & Bus",
        "cars-and-bus": "Cars & Bus",
        "interiors": "Interiors",
        "graphics": "Graphics",
        "skins": "Skins",
        "traffic": "Traffic",
        "tuning": "Tuning",
        "parts-tuning": "Parts / Tuning",
        "parts-and-tuning": "Parts / Tuning",
        "tools": "Tools",
        "other": "Other",
    }

    return mapping.get(
        slug,
        slug.replace("-", " ").title()
    )


# =========================================================
# CLOUDFLARE DETECTION
# =========================================================

def looks_like_cloudflare(page, html):
    """
    Ważne:
    nie wystarczy znaleźć słowo "Cloudflare" w HTML,
    bo normalna strona może mieć ich skrypty.

    Sprawdzamy faktyczny challenge.
    """
    try:
        title = (page.title() or "").lower()
    except Exception:
        title = ""

    low = html.lower()

    if "just a moment" in title:
        return True

    if "attention required" in title:
        return True

    strong_signals = [
        "verify you are human",
        "performing security verification",
        "checking if the site connection is secure",
        "enable javascript and cookies to continue",
    ]

    return any(x in low for x in strong_signals)


# =========================================================
# FETCHING
# =========================================================

def fetch_html(page, url):
    print("Opening:", url)

    try:
        page.goto(
            url,
            wait_until="domcontentloaded",
            timeout=60000
        )

        page.wait_for_timeout(5000)

        html = page.content()

        if not looks_like_cloudflare(page, html):
            return html

        print("Cloudflare challenge detected - waiting...")

        # Jedna spokojna próba zamiast 3 reloadów,
        # które mogą tylko pogorszyć challenge.
        page.wait_for_timeout(10000)

        html = page.content()

        if not looks_like_cloudflare(page, html):
            return html

        print("Cloudflare still active.")
        return None

    except Exception as e:
        print("Fetch error:", e)
        return None


# =========================================================
# CARD DETECTION
# =========================================================

def find_best_card(anchor, mod_url):
    """
    Idziemy po rodzicach anchoru i próbujemy znaleźć najmniejszy
    kontener, który zawiera:
    - obrazek,
    - tekst moda,
    - informację by/updated/added/version.
    """

    node = anchor

    best = anchor.parent

    for _ in range(8):
        if node is None:
            break

        node = node.parent

        if not isinstance(node, Tag):
            break

        text = normalize_space(
            node.get_text(" ", strip=True)
        )

        img = node.find("img")

        has_metadata = bool(
            re.search(
                r"\b(?:by|added|updated|version|downloads?)\b",
                text,
                re.I
            )
        )

        links_to_same_mod = 0

        for a in node.find_all("a", href=True):
            full = urljoin(
                "https://www.modland.net",
                a.get("href", "")
            )

            if full.rstrip("/") == mod_url.rstrip("/"):
                links_to_same_mod += 1

        if img and has_metadata and links_to_same_mod >= 1:
            best = node

            # Nie chcemy zbyt wielkiego kontenera wielu kart.
            h2_count = len(node.find_all(["h2", "h3"]))

            if h2_count <= 2:
                return node

    return best


def extract_title(anchor, card):
    # 1. Heading z linkiem do tego moda.
    for heading in card.find_all(
        ["h1", "h2", "h3", "h4", "h5"]
    ):
        text = clean_title(
            heading.get_text(" ", strip=True)
        )

        if len(text) >= 4:
            if text.lower() not in {
                "recently updated",
                "freshly uploaded",
            }:
                return text

    # 2. Alt obrazka.
    img = anchor.find("img")

    if img:
        alt = clean_title(img.get("alt", ""))

        if len(alt) >= 4:
            return alt

    # 3. Tekst samego linku.
    text = clean_title(
        anchor.get_text(" ", strip=True)
    )

    if len(text) >= 4:
        return text

    return "Unknown Mod"


def extract_status(card_text):
    low = card_text.lower()

    if "freshly uploaded" in low:
        return "new"

    if "recently updated" in low:
        return "updated"

    # Fallback.
    if re.search(r"\badded\b", low):
        return "new"

    if re.search(r"\bupdated\b", low):
        return "updated"

    # Jeśli listing jest newest, a karta nie ma badge'a,
    # traktujemy ją jako nowy wpis.
    return "new"


def extract_uploader(card_text):
    patterns = [
        r"\bby\s+([A-Za-z0-9_.-]+)",
        r"\buploader\s*:?\s*([A-Za-z0-9_.-]+)",
    ]

    for pattern in patterns:
        match = re.search(
            pattern,
            card_text,
            re.I
        )

        if match:
            name = match.group(1)

            if name.lower() not in {
                "modland",
                "modland.net",
            }:
                return name

    return "ModLand.net"


def extract_game_version(card):
    """
    Preferujemy anchor do /version/.
    """
    for a in card.find_all("a", href=True):
        href = a.get("href", "")
        text = normalize_space(
            a.get_text(" ", strip=True)
        )

        if "/version/" in href:
            match = re.search(
                r"\b1\.\d{2}(?:\.[0-9xX]+)?\b",
                text
            )

            if match:
                return match.group(0)

    text = normalize_space(
        card.get_text(" ", strip=True)
    )

    matches = re.findall(
        r"\b1\.\d{2}(?:\.[0-9xX]+)?\b",
        text
    )

    if matches:
        return matches[-1]

    return "Not specified"


def extract_mod_version(title, card_text, game_version):
    """
    Szukamy:
    v1.3
    V2.0
    version 1.4.0
    """

    patterns = [
        r"\b[vV]\s*([0-9]+(?:\.[0-9A-Za-z]+){1,5})\b",
        r"\bversion\s+([0-9]+(?:\.[0-9A-Za-z]+){1,5})\b",
    ]

    combined = f"{title} {card_text}"

    for pattern in patterns:
        match = re.search(
            pattern,
            combined,
            re.I
        )

        if match:
            return "v" + match.group(1)

    # Końcowa liczba z tytułu np. "Sound Pack 1.3"
    trailing = re.search(
        r"(?<!\d)(\d+(?:\.\d+){1,4})\s*$",
        title
    )

    if trailing:
        candidate = trailing.group(1)

        if candidate != game_version:
            return candidate

    return "Not listed"


def get_img_url(img):
    if not img:
        return None

    for attr in [
        "data-src",
        "data-lazy-src",
        "data-original",
        "src",
    ]:
        value = img.get(attr)

        if (
            value
            and not value.startswith("data:")
        ):
            return urljoin(
                "https://www.modland.net",
                value
            )

    srcset = img.get("srcset")

    if srcset:
        parts = [
            x.strip().split(" ")[0]
            for x in srcset.split(",")
            if x.strip()
        ]

        if parts:
            return urljoin(
                "https://www.modland.net",
                parts[-1]
            )

    return None


def extract_image(card, mod_url):
    # Najpierw obrazek będący częścią linku do moda.
    for a in card.find_all("a", href=True):
        full = urljoin(
            "https://www.modland.net",
            a.get("href", "")
        )

        if full.rstrip("/") == mod_url.rstrip("/"):
            url = get_img_url(a.find("img"))

            if url:
                return url

    # Fallback.
    for img in card.find_all("img"):
        url = get_img_url(img)

        if not url:
            continue

        low = url.lower()

        if any(
            x in low
            for x in [
                "avatar",
                "icon",
                "logo",
                "flag",
            ]
        ):
            continue

        return url

    return None


# =========================================================
# SCRAPER
# =========================================================

def parse_listing(html, game_id, game_name):
    soup = BeautifulSoup(
        html,
        "html.parser"
    )

    candidates = {}

    for a in soup.find_all("a", href=True):
        href = a.get("href", "").strip()

        if not href:
            continue

        full = urljoin(
            "https://www.modland.net",
            href
        )

        if not valid_mod_url(
            full,
            game_id
        ):
            continue

        # Zbieramy wszystkie anchory prowadzące do tego samego moda.
        candidates.setdefault(
            full,
            []
        ).append(a)

    print(
        f"{game_id}: {len(candidates)} unique mod URLs"
    )

    mods = []

    for mod_url, anchors in candidates.items():
        # Wybieramy anchor z największą ilością sensownego tekstu/obrazka.
        def anchor_score(a):
            score = len(
                normalize_space(
                    a.get_text(" ", strip=True)
                )
            )

            if a.find("img"):
                score += 100

            if a.find(
                ["h1", "h2", "h3", "h4"]
            ):
                score += 200

            return score

        anchor = max(
            anchors,
            key=anchor_score
        )

        card = find_best_card(
            anchor,
            mod_url
        )

        card_text = normalize_space(
            card.get_text(" ", strip=True)
        )

        title = extract_title(
            anchor,
            card
        )

        # Nie przyjmujemy nagłówków sekcji jako tytułu moda.
        if title.lower() in {
            "recently updated",
            "freshly uploaded",
            "view mod",
        }:
            continue

        status = extract_status(
            card_text
        )

        if (
            status == "updated"
            and not TRACK_UPDATES
        ):
            continue

        game_version = extract_game_version(
            card
        )

        version = extract_mod_version(
            title,
            card_text,
            game_version
        )

        uploader = extract_uploader(
            card_text
        )

        image = extract_image(
            card,
            mod_url
        )

        mod = {
            "title": title,
            "url": mod_url,
            "game": game_name,
            "game_id": game_id,
            "category": category_from_url(
                mod_url
            ),
            "game_version": game_version,
            "version": version,
            "uploader": uploader,
            "image": image,
            "status": status,
        }

        mods.append(mod)

    print(
        f"{game_id}: parsed {len(mods)} mods"
    )

    return mods


def fetch_source(page, source):
    for url in source["urls"]:
        html = fetch_html(
            page,
            url
        )

        if html is None:
            continue

        mods = parse_listing(
            html,
            source["id"],
            source["name"]
        )

        if mods:
            print(
                f"{source['id']}: using {url}"
            )
            return mods

    print(
        f"WARNING: {source['id']} unavailable."
    )

    return None


# =========================================================
# EVENT KEY
# =========================================================

def event_key(mod):
    if mod["status"] == "updated":
        return (
            "updated|"
            + mod["url"]
            + "|"
            + mod["version"]
            + "|"
            + mod["game_version"]
        )

    return "new|" + mod["url"]


# =========================================================
# DISCORD
# =========================================================

def send_discord(mod):
    if mod["status"] == "updated":
        heading = "New Version / Updated"
    else:
        heading = "New Mod Uploaded"

    embed = {
        "author": {
            "name": mod["uploader"]
        },

        "title": (
            f"{heading}: {mod['title']}"
        )[:256],

        "url": mod["url"],

        "description": (
            f"Version **{mod['version']}**"
        ),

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

        "timestamp": datetime.now(
            timezone.utc
        ).isoformat(),
    }

    if mod["image"]:
        embed["image"] = {
            "url": mod["image"]
        }

    payload = {
        "username": "ModLand.net",
        "embeds": [embed],
    }

    for attempt in range(3):
        response = requests.post(
            WEBHOOK,
            json=payload,
            timeout=30
        )

        if response.status_code == 429:
            try:
                wait = float(
                    response.json().get(
                        "retry_after",
                        2
                    )
                )
            except Exception:
                wait = 2

            print(
                f"Discord rate limit: "
                f"waiting {wait}s"
            )

            time.sleep(wait)
            continue

        response.raise_for_status()
        return

    raise RuntimeError(
        "Discord webhook failed after retries."
    )


# =========================================================
# MAIN
# =========================================================

def main():
    old_seen = load_seen()

    discovered = []
    current_keys = set()

    successful_sources = 0

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True
        )

        context = browser.new_context(
            user_agent=(
                "Mozilla/5.0 "
                "(Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 "
                "(KHTML, like Gecko) "
                "Chrome/131.0.0.0 "
                "Safari/537.36"
            ),
            locale="en-US",
            viewport={
                "width": 1920,
                "height": 1080
            }
        )

        for source in SOURCES:
            page = context.new_page()

            try:
                mods = fetch_source(
                    page,
                    source
                )
            finally:
                page.close()

            if mods is None:
                continue

            successful_sources += 1

            for mod in mods:
                discovered.append(mod)
                current_keys.add(
                    event_key(mod)
                )

        browser.close()

    # Jeśli dziś Cloudflare zablokuje oba źródła:
    # NIE kasujemy seen.json i NIE wywalamy workflow.
    if successful_sources == 0:
        print(
            "Both ModLand sources are temporarily unavailable."
        )
        print(
            "State preserved. Nothing sent."
        )
        return

    manual_run = (
        os.getenv("GITHUB_EVENT_NAME")
        == "workflow_dispatch"
    )

    # Ręczny Run workflow = jeden test.
    if manual_run:
        if discovered:
            test_mod = discovered[0]

            print(
                "MANUAL TEST:",
                test_mod["title"]
            )

            send_discord(
                test_mod
            )

        else:
            print(
                "Manual test: no mods parsed."
            )

        save_seen(
            old_seen | current_keys
        )

        return

    # Jeśli seen.json jest pusty, pierwszy automatyczny run
    # tylko zapamięta obecną listę.
    if not old_seen:
        save_seen(
            current_keys
        )

        print(
            f"Bootstrap: saved "
            f"{len(current_keys)} existing mods."
        )

        print(
            "Nothing sent on first automatic run."
        )

        return

    new_mods = []

    for mod in discovered:
        key = event_key(mod)

        if key not in old_seen:
            new_mods.append(mod)

    print(
        f"New mods detected: {len(new_mods)}"
    )

    for mod in reversed(
        new_mods
    ):
        print(
            "Sending:",
            mod["title"]
        )

        send_discord(
            mod
        )

        time.sleep(1)

    save_seen(
        old_seen | current_keys
    )


if __name__ == "__main__":
    main()
