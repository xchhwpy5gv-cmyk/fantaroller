"""Parsing and scoring helpers for RollerGames final classification pages."""

import re
import unicodedata
from urllib.parse import parse_qs, unquote, urljoin, urlparse

from bs4 import BeautifulSoup


POINTS_BY_PLACE = {
    1: 100,
    2: 85,
    3: 75,
    4: 65,
    5: 55,
    6: 50,
    7: 45,
    8: 40,
    9: 35,
    10: 30,
}

PENALTIES = {
    "ammonizione": 10,
    "diffida": 20,
    "espulsione": 50,
    "squalifica": 50,
}

CATEGORY_BY_FILE_PREFIX = {
    "RAF": "Ragazze Femminile",
    "R1F": "Ragazze Femminile",
    "RAM": "Ragazzi Maschi",
    "R1M": "Ragazzi Maschi",
    "ALF": "Allieve Femminile",
    "ALM": "Allievi Maschi",
    "JUF": "Junior Femminile",
    "JUM": "Junior Maschi",
    "SEF": "Senior Femminile",
    "SEM": "Senior Maschi",
}


def normalize_name(value):
    value = unicodedata.normalize("NFKD", str(value or ""))
    value = "".join(char for char in value if not unicodedata.combining(char))
    value = value.casefold().replace("'", "").replace("’", "")
    return " ".join(re.sub(r"[^a-z0-9]+", " ", value).split())


def match_unique_athlete(name, category, by_category_name, by_name):
    """Prefer category matches; fall back only if the full name is globally unique."""
    normalized = normalize_name(name)
    category_matches = by_category_name.get((category, normalized), [])
    if len(category_matches) == 1:
        return category_matches[0]
    name_matches = by_name.get(normalized, [])
    return name_matches[0] if len(name_matches) == 1 else None


def category_from_result_url(url):
    query = parse_qs(urlparse(url).query)
    filename = unquote(query.get("fn", [urlparse(url).path.rsplit("/", 1)[-1]])[0])
    prefix = filename.rsplit("/", 1)[-1].split("_", 1)[0].upper()
    return CATEGORY_BY_FILE_PREFIX.get(prefix)


def final_classification_links(index_html, index_url):
    """Return only eligible age/gender final classification links."""
    soup = BeautifulSoup(index_html, "html.parser")
    links = {}
    for anchor in soup.find_all("a", href=True):
        label = normalize_name(anchor.get_text(" ", strip=True))
        if "classifica finale" not in label:
            continue
        url = urljoin(index_url, anchor["href"])
        category = category_from_result_url(url)
        if category:
            links[url] = {"url": url, "categoria": category}
    return list(links.values())


def parse_final_classification(html, category):
    """Parse placement, bib and athlete name; ignore FISR's separate points column."""
    soup = BeautifulSoup(html, "html.parser")
    page_text = soup.get_text(" ", strip=True)
    if "classifica finale" not in normalize_name(page_text):
        return None

    results = []
    participants = []
    penalties = {}
    for row in soup.find_all("tr"):
        cells = row.find_all("td")
        if len(cells) < 3:
            continue
        place_text = cells[0].get_text(" ", strip=True)
        bib = cells[1].get_text(" ", strip=True)
        name = cells[2].get_text(" ", strip=True)
        if not bib.isdigit() or not name or name.isdigit():
            continue

        position = int(place_text) if place_text.isdigit() and int(place_text) > 0 else None
        participants.append({"posizione": position, "pettorale": bib, "nome": name})
        if position is not None:
            results.append({"posizione": position, "pettorale": bib, "nome": name})

        row_text = normalize_name(" ".join(cell.get_text(" ", strip=True) for cell in cells))
        for penalty, points in PENALTIES.items():
            if penalty in row_text:
                penalties[(bib, penalty)] = {"pettorale": bib, "tipo": penalty, "punti": points}

    # Some RollerGames pages print sanctions below the table instead of in the row.
    normalized_text = normalize_name(page_text)
    for penalty, points in PENALTIES.items():
        pattern = rf"{penalty}\s+(?:al\s+)?n\s*(\d+)"
        for bib in re.findall(pattern, normalized_text):
            penalties[(bib, penalty)] = {"pettorale": bib, "tipo": penalty, "punti": points}

    if not results and not penalties:
        return None
    return {
        "categoria": category,
        "titolo": page_text[:240],
        "partecipanti": participants,
        "risultati": results,
        "sanzioni": list(penalties.values()),
    }


def points_for_place(position):
    position = int(position)
    return POINTS_BY_PLACE.get(position, 20 if position <= 20 else 5)
