import os
import json
import re
import time
import requests

from bs4 import BeautifulSoup, Tag
from urllib.parse import urljoin, urlparse
from datetime import datetime, timezone
from playwright.sync_api import sync_playwright


# ============================================================
# CONFIG
# ============================================================

WEBHOOK = os.environ["DISCORD_WEBHOOK_URL"]

STATE_FILE = "seen.json"
STATE_VERSION = 3

# False = tylko nowe uploady ("Freshly Uploaded")
# True = również aktualizacje ("Recently Updated")
TRACK_UPDATES = False

SOURCES = [
    {
        "id": "ETS2",
        "name": "Euro Truck Simulator 2",
        "urls": [
            "https://www.modland.net/euro-truck-simulator-2/newest",
            "https://www.modland.net/euro-truck-simulator-2/newest/today",
        ],
    },
    {
        "id": "ATS",
        "name": "American Truck Simulator",
        "urls": [
            "https://www.modland.net/american-truck-simulator-mods/newest",
            "https://www.modland.net/american-truck-simulator-mods/newest/today",
        ],
    },
]


# ============================================================
# STATE
# ============================================================

def load_state():
    """
    Nowy format:
    {
        "version": 3,
        "seen": [...]
    }

    Jeśli znaleziony zostanie stary seen.json z poprzednich wersji,
    watcher zrobi bezpieczny bootstrap zamiast spamować Discorda.
    """
    if not os.path.exists(STATE_FILE):
        return set(), True

    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)

        if (
            isinstance(data, dict)
            and data.get("version") == STATE_VERSION
            and isinstance(data.get("seen"), list)
        ):
            return set(data["seen"]), False

        print("Old/incompatible seen.json detected -> safe bootstrap.")
        return set(), True

    except Exception as e:
        print("Could not read seen.json:", e)
        return set(), True


def save_state(seen):
    data = {
        "version": STATE_VERSION,
        "seen": sorted(seen),
    }

    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)


# ============================================================
# CLOUDFLARE / PAGE FETCHING
# ============================================================

def is_cloudflare_page(html):
    low = html.lower()

    indicators = [
        "just a moment",
        "cf-chl-",
        "challenge-platform",
        "cloudflare ray id",
        "verify you are human",
    ]

    return any(x in low for x in indicators)


def fetch_html(page, url):
    """
    Kilka prób. Jeśli ModLand pokaże chwilowy challenge Cloudflare,
    czekamy i próbujemy ponownie.
    """
    for attempt in range(1, 4):
        print(f"Opening ({attempt}/3): {url}")

        try:
            page.goto(
                url,
                wait_until="domcontentloaded",
                timeout=60000,
            )

            page.wait_for_timeout(5000)

            html = page.content()

            if not is_cloudflare_page(html):
                return html

            print("Cloudflare challenge detected.")

            page.wait_for_timeout(8000)

            html = page.content()

            if not is_cloudflare_page(html):
                return html

        except Exception as e:
            print("Page error:", e)

        page.wait_for_timeout(3000)

    return None


# ============================================================
# HELPERS
# ============================================================

def normalize_space(text):
    return re.sub(r"\s+", " ", text or "").strip()


def valid_mod_url(url, game_id):
    """
    Prawdziwa strona moda:
    /euro-truck-simulator-2/<category>/<mod>.html
    /american-truck-simulator-mods/<category>/<mod>.html
    """

    parsed = urlparse(url)
    path = parsed.path.strip("/")
    parts = path.split("/")

    if game_id == "ETS2":
        expected_root = "euro-truck-simulator-2"
    else:
        expected_root = "american-truck-simulator-mods"

    if len(parts) < 3:
        return False

    if parts[0] != expected_root:
        return False

    # Odrzuca kategorie / listingi / newest / version itp.
    if parts[1] in {
        "newest",
        "version",
        "top-rated",
        "top-downloaded",
        "trending",
    }:
        return False

    # ModLand używa .html na stronach modów
    if not parts[-1].lower().endswith(".html"):
        return False

    return True


def category_from_url(url):
    path = urlparse(url).path.strip("/")
    parts = path.split("/")

    if len(parts) < 3:
        return "Other"

    slug = parts[1].lower()

    categories = {
        "cars-bus": "Cars & Bus",
        "cars-and-bus": "Cars & Bus",
        "cars": "Cars",
        "bus": "Bus",
        "interiors": "Interiors",
        "maps": "Maps",
        "news": "News",
        "other": "Other",
        "parts-tuning": "Parts / Tuning",
        "parts-and-tuning": "Parts / Tuning",
        "skins": "Skins",
        "sounds": "Sounds",
        "trailers": "Trailers",
        "trucks": "Trucks",
        "tutorials": "Tutorials",
        "tutorials-cheats": "Tutorials & Cheats",
        "graphics": "Graphics",
        "traffic": "Traffic",
        "tuning": "Tuning",
        "tools": "Tools",
    }

    return categories.get(
        slug,
        slug.replace("-", " ").title()
    )


def find_card(h2):
    """
    Idziemy w górę drzewa HTML i szukamy NAJMNIEJSZEGO
    kontenera zawierającego:
    - dokładnie ten mod,
    - View Mod,
    - added/updated.
    """

    node = h2

    for _ in range(9):
        node = node.parent

        if not isinstance(node, Tag):
            break

        text = normalize_space(
            node.get_text(" ", strip=True)
        )

        h2_count = len(node.find_all("h2"))

        has_action = "View Mod" in text

        has_date = (
            re.search(r"\badded\b", text, re.I)
            or re.search(r"\bupdated\b", text, re.I)
        )

        # Kluczowe: kontener nie może obejmować wielu kart.
        if has_action and has_date and h2_count == 1:
            return node

    return h2.parent


def detect_status(card_text):
    low = card_text.lower()

    if "freshly uploaded" in low:
        return "new"

    if "recently updated" in low:
        return "updated"

    # fallback, jeśli label nie znajduje się dokładnie w kontenerze
    if re.search(r"\badded\s+", low):
        return "new"

    if re.search(r"\bupdated\s+", low):
        return "updated"

    return None


def extract_uploader(card_text):
    """
    Typowe:
    added 8 hours ago by mods82 ETS 2 » Trucks 1.60.x
    """

    match = re.search(
        r"\b(?:added|updated)\b.+?\bby\s+(.+?)"
        r"(?=\s+(?:ETS\s*2|ATS)\s*»)",
        card_text,
        re.IGNORECASE,
    )

    if match:
        return normalize_space(match.group(1))

    return "Unknown uploader"


def extract_game_version(card):
    """
    Najpierw bierzemy anchor wersji, a nie liczby z tytułu,
    downloadów, lajków itd.
    """

    for a in card.find_all("a", href=True):
        href = a.get("href", "")
        text = normalize_space(a.get_text(" ", strip=True))

        if "/version/" in href:
            match = re.search(
                r"\b\d+\.\d+(?:\.[xX0-9]+)?"
                r"(?:-\d+\.\d+(?:\.[xX0-9]+)?)?\b",
                text,
            )

            if match:
                return match.group(0)

    # fallback z całej karty
    text = normalize_space(
        card.get_text(" ", strip=True)
    )

    # Szukamy wersji stojącej za "ETS 2 » Category" / "ATS » Category"
    match = re.search(
        r"(?:ETS\s*2|ATS)\s*»\s*[^»]+?"
        r"\s+(\d+\.\d+(?:\.[xX0-9]+)?"
        r"(?:-\d+\.\d+(?:\.[xX0-9]+)?)?)",
        text,
        re.IGNORECASE,
    )

    if match:
        return match.group(1)

    return "Not specified"


def extract_mod_version(title, game_version):
    """
    ModLand często trzyma wersję moda bezpośrednio w tytule.
    Preferujemy jawne v1.2 / V2.0 itd.

    Jeśli jej nie ma, próbujemy rozsądnie odczytać końcową liczbę.
    """

    explicit = re.search(
        r"\bv\s*([0-9]+(?:\.[0-9A-Za-z]+){1,5})\b",
        title,
        re.IGNORECASE,
    )

    if explicit:
        return "v" + explicit.group(1)

    # np. "... Sound Pack 1.3"
    trailing = re.search(
        r"(?<!\d)(\d+(?:\.\d+){1,4})\s*$",
        title,
    )

    if trailing:
        candidate = trailing.group(1)

        # Nie traktujemy kompatybilności 1.60 jako wersji moda.
        gv_clean = re.sub(
            r"[^0-9.]",
            "",
            game_version or ""
        ).strip(".")

        if candidate != gv_clean:
            return candidate

    return "Not listed"


def extract_image(card, mod_url):
    """
    Najpierw szukamy obrazka wewnątrz linku prowadzącego
    dokładnie do danego moda. To zapobiega braniu avatara autora,
    reklamy czy ikonki.
    """

    def image_url_from_tag(img):
        if not img:
            return None

        for attr in [
            "data-src",
            "data-lazy-src",
            "data-original",
            "src",
        ]:
            value = img.get(attr)

            if value and not value.startswith("data:"):
                return urljoin(
                    "https://www.modland.net",
                    value
                )

        srcset = img.get("srcset")

        if srcset:
            candidates = [
                part.strip().split(" ")[0]
                for part in srcset.split(",")
                if part.strip()
            ]

            if candidates:
                return urljoin(
                    "https://www.modland.net",
                    candidates[-1]
                )

        return None

    # Najlepsza opcja
    for a in card.find_all("a", href=True):
        target = urljoin(
            "https://www.modland.net",
            a.get("href", "")
        )

        if target.rstrip("/") == mod_url.rstrip("/"):
            img = a.find("img")
            url = image_url_from_tag(img)

            if url:
                return url

    # Fallback: pierwszy duży sensowny obrazek z karty
    for img in card.find_all("img"):
        url = image_url_from_tag(img)

        if not url:
            continue

        low = url.lower()

        bad_words = [
            "avatar",
            "profile",
            "logo",
            "icon",
            "flag",
        ]

        if any(word in low for word in bad_words):
            continue

        return url

    return None


def event_key(mod):
    """
    Dla nowych uploadów URL wystarczy.
    Dla update'ów dodajemy wersję, żeby nowa wersja mogła pojawić się
    jako nowy event, ale ten sam update nie spamował co 15 minut.
    """

    if mod["status"] == "updated":
        return (
            f"updated|{mod['url']}|"
            f"{mod['version']}|{mod['game_version']}"
        )

    return f"new|{mod['url']}"


# ============================================================
# SCRAPER
# ============================================================

def extract_mods_from_html(html, game_id, game_name):
    soup = BeautifulSoup(html, "html.parser")

    mods = []
    used_urls = set()

    # KLUCZOWA ZMIANA:
    # nie chodzimy po wszystkich <a>.
    # Bierzemy wyłącznie tytuły kart modów znajdujące się w <h2>.
    for h2 in soup.find_all("h2"):
        link_tag = h2.find("a", href=True)

        if not link_tag:
            continue

        mod_url = urljoin(
            "https://www.modland.net",
            link_tag.get("href", "")
        )

        if not valid_mod_url(mod_url, game_id):
            continue

        if mod_url in used_urls:
            continue

        card = find_card(h2)

        if not card:
            continue

        card_text = normalize_space(
            card.get_text(" ", strip=True)
        )

        status = detect_status(card_text)

        if status is None:
            continue

        # Użytkownik chce przede wszystkim NOWE uploady.
        if status == "updated" and not TRACK_UPDATES:
            continue

        # Tytuł jest WYŁĄCZNIE z H2.
        # Dzięki temu nie dokleja -7, -3, downloadów itd.
        title = normalize_space(
            h2.get_text(" ", strip=True)
        )

        if not title:
            continue

        game_version = extract_game_version(card)
        version = extract_mod_version(
            title,
            game_version
        )

        uploader = extract_uploader(card_text)
        category = category_from_url(mod_url)
        image = extract_image(card, mod_url)

        mod = {
            "title": title,
            "url": mod_url,
            "game": game_name,
            "game_id": game_id,
            "category": category,
            "game_version": game_version,
            "version": version,
            "uploader": uploader,
            "image": image,
            "status": status,
        }

        used_urls.add(mod_url)
        mods.append(mod)

    print(
        f"{game_id}: parsed {len(mods)} "
        f"{'new/updated' if TRACK_UPDATES else 'fresh uploads'}"
    )

    return mods


def fetch_source(page, source):
    """
    Próbujemy /newest.
    Jeśli Cloudflare akurat blokuje ten URL,
    próbujemy /newest/today.
    """

    for url in source["urls"]:
        html = fetch_html(page, url)

        if html:
            mods = extract_mods_from_html(
                html,
                source["id"],
                source["name"],
            )

            # Strona mogła się załadować, ale przez challenge
            # lub zmianę HTML dać zero. Próbujemy fallback.
            if mods:
                print(
                    f"{source['id']}: using {url}"
                )
                return mods

            print(
                f"{source['id']}: no valid cards at {url}, "
                "trying fallback..."
            )

    print(
        f"WARNING: {source['id']} could not be parsed."
    )

    return None


# ============================================================
# DISCORD
# ============================================================

def send_discord(mod):
    if mod["status"] == "updated":
        heading = "New Version / Updated"
    else:
        heading = "New Mod Uploaded"

    embed = {
        "author": {
            "name": mod["uploader"]
        },

        "title": f"{heading}: {mod['title']}"[:256],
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

    # Discord może chwilowo zwrócić 429.
    # Robimy retry zamiast wywalać cały watcher.
    for attempt in range(1, 4):
        response = requests.post(
            WEBHOOK,
            json=payload,
            timeout=30,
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
                f"Discord rate limit. "
                f"Waiting {wait}s..."
            )

            time.sleep(wait)
            continue

        response.raise_for_status()
        return

    raise RuntimeError(
        "Discord webhook failed after retries."
    )


# ============================================================
# MAIN
# ============================================================

def main():
    old_seen, bootstrap_required = load_state()

    current_seen = set()
    discovered = []
    source_success = False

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
                "height": 1080,
            },
        )

        for source in SOURCES:
            # Osobna karta dla każdego źródła.
            # Pomaga, jeśli jedna strona dostanie challenge.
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

            source_success = True

            for mod in mods:
                key = event_key(mod)

                current_seen.add(key)
                discovered.append(mod)

        browser.close()

    if not source_success:
        raise RuntimeError(
            "Neither ETS2 nor ATS listing could be parsed. "
            "State was NOT modified."
        )

    # --------------------------------------------------------
    # MANUAL RUN = TEST
    # --------------------------------------------------------
    #
    # Kliknięcie "Run workflow" ręcznie wyśle dokładnie
    # JEDEN najnowszy znaleziony mod jako test.
    #
    # Harmonogram GitHub Actions nie robi testów.
    #
    manual_run = (
        os.getenv("GITHUB_EVENT_NAME")
        == "workflow_dispatch"
    )

    if manual_run:
        if discovered:
            test_mod = discovered[0]

            print(
                "Manual test -> sending:",
                test_mod["title"]
            )

            send_discord(test_mod)

        else:
            print(
                "Manual test: no fresh uploads found."
            )

        # Jednocześnie zapisujemy aktualny stan,
        # żeby schedule później nie wysłał wszystkiego naraz.
        save_state(
            old_seen | current_seen
        )

        return

    # --------------------------------------------------------
    # SAFE BOOTSTRAP
    # --------------------------------------------------------

    if bootstrap_required:
        save_state(current_seen)

        print(
            f"Bootstrap complete: "
            f"saved {len(current_seen)} current events."
        )

        print(
            "Nothing sent to Discord on bootstrap."
        )

        return

    # --------------------------------------------------------
    # NORMAL AUTOMATIC RUN
    # --------------------------------------------------------

    new_mods = []

    for mod in discovered:
        key = event_key(mod)

        if key not in old_seen:
            new_mods.append(mod)

    print(
        f"New mods detected: {len(new_mods)}"
    )

    # reversed = jeśli ModLand pokazuje od najnowszego,
    # Discord dostanie kilka nowych w kolejności starszy -> najnowszy.
    for mod in reversed(new_mods):
        print(
            "Sending:",
            mod["title"]
        )

        send_discord(mod)

        # Mała przerwa przy wielu postach
        time.sleep(1)

    save_state(
        old_seen | current_seen
    )


if __name__ == "__main__":
    main()
