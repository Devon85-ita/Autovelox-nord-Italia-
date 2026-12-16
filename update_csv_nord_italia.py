import csv
from datetime import datetime, timezone
import io
import json
import os
import re
import time
from urllib.parse import urljoin

from bs4 import BeautifulSoup
from geopy.geocoders import Nominatim
from pypdf import PdfReader
import requests

BASE_URL = "https://www.poliziadistato.it/articolo/autovelox-e-tutor-dove-sono"
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; AutoveloxCsvUpdater/1.0)"}
CSV_FILE = "autovelox_nord_italia.csv"

TARGET_REGIONS = {
    "emilia-romagna": ["emilia", "romagna", "bologna", "modena", "parma", "reggio emilia", "ferrara", "ravenna", "forlì", "forli", "cesena", "rimini", "piacenza"],
    "veneto": ["veneto", "venezia", "verona", "padova", "vicenza", "treviso", "belluno", "rovigo"],
    "lombardia": ["lombardia", "milano", "brescia", "bergamo", "como", "varese", "monza", "pavia", "cremona", "mantova", "lecco", "lodi", "sondrio"],
    "piemonte": ["piemonte", "torino", "cuneo", "alessandria", "asti", "novara", "biella", "verbania", "vercelli"],
    "liguria": ["liguria", "genova", "savona", "la spezia", "imperia"],
}

CSV_FIELDS = [
    "id",
    "region",
    "title",
    "query_used",
    "lat",
    "lng",
    "source_url",
    "first_seen",
    "last_seen",
]


def make_key(region: str, title: str) -> str:
    norm_title = re.sub(r"\s+", " ", (title or "").strip().lower())
    return f"{region.strip().lower()}::{norm_title}"


def detect_region(text: str) -> str | None:
    low = text.lower()
    for region, keywords in TARGET_REGIONS.items():
        if any(kw in low for kw in keywords):
            return region
    return None


def find_pdf_links(page_url: str) -> list[str]:
    resp = requests.get(page_url, headers=HEADERS, timeout=20)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")

    links = []
    for a in soup.find_all("a", href=True):
        href = urljoin(page_url, a["href"])
        if href.lower().endswith(".pdf") and href not in links:
            links.append(href)
    return links


def extract_candidates_from_pdf(pdf_url: str) -> list[dict]:
    resp = requests.get(pdf_url, headers=HEADERS, timeout=30)
    resp.raise_for_status()
    reader = PdfReader(io.BytesIO(resp.content))

    current_region = None
    items = []

    for page in reader.pages:
        txt = page.extract_text() or ""
        for raw_line in txt.splitlines():
            line = re.sub(r"\s+", " ", raw_line).strip()
            if len(line) < 6:
                continue

            detected = detect_region(line)
            if detected and len(line) <= 45:
                current_region = detected

            region_for_line = detected or current_region
            if region_for_line in TARGET_REGIONS:
                items.append({
                    "region": region_for_line,
                    "title": line[:140],
                    "source_url": pdf_url,
                })

    return items


def clean_geocode_query(line: str, region: str) -> str:
    cleaned = re.sub(r"\b(km\.?\s*\d+[,\d]*|dir\.?\s*[a-zA-Zàèéìòù\s-]+)\b", "", line, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" -–—/;,.")
    return f"{cleaned}, {region.replace('-', ' ').title()}, Italia"


def load_existing_csv(path: str) -> dict[str, dict]:
    if not os.path.exists(path):
        return {}
    existing = {}
    with open(path, "r", newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            key = make_key(row.get("region", ""), row.get("title", ""))
            if key:
                existing[key] = row
    return existing


def geocode_new_items(
    candidates: list[dict],
    existing_map: dict[str, dict],
    limit_per_region: int = 25,
) -> list[dict]:
    geolocator = Nominatim(user_agent="polizia_autovelox_csv_updater_v1")
    road_pattern = re.compile(
        r"\b(A\d+|SS\s*\d+|SR\s*\d+|SP\s*\d+|autostrada|strada|km|dir\.|direzione)\b",
        re.IGNORECASE,
    )

    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    counts_by_region = {r: 0 for r in TARGET_REGIONS}
    seen_in_run = set()
    fresh_records = []

    for item in candidates:
        region = item["region"]
        title = item["title"]
        key = make_key(region, title)

        if key in seen_in_run or counts_by_region[region] >= limit_per_region:
            continue
        if not road_pattern.search(title):
            continue

        seen_in_run.add(key)

        # Riutilizza coordinate già geocodificate se presenti nello storico CSV
        if key in existing_map and existing_map[key].get("lat") and existing_map[key].get("lng"):
            old = existing_map[key]
            fresh_records.append({
                "id": old.get("id", ""),
                "region": region,
                "title": title,
                "query_used": old.get("query_used", ""),
                "lat": old["lat"],
                "lng": old["lng"],
                "source_url": item["source_url"],
                "first_seen": old.get("first_seen") or now_iso,
                "last_seen": now_iso,
            })
            counts_by_region[region] += 1
            continue

        query = clean_geocode_query(title, region)
        try:
            loc = geolocator.geocode(query, timeout=10)
            if loc:
                fresh_records.append({
                    "id": "",
                    "region": region,
                    "title": title,
                    "query_used": query,
                    "lat": round(loc.latitude, 6),
                    "lng": round(loc.longitude, 6),
                    "source_url": item["source_url"],
                    "first_seen": now_iso,
                    "last_seen": now_iso,
                })
                counts_by_region[region] += 1
        except Exception:
            pass

        time.sleep(1.1)

    return fresh_records


def write_auto_updating_csv(records: list[dict], path: str = CSV_FILE) -> None:
    # Ordina per regione e titolo per mantenere un diff pulito in Git/CSV
    records_sorted = sorted(records, key=lambda r: (r["region"], r["title"].lower()))
    for idx, rec in enumerate(records_sorted, start=1):
        rec["id"] = f"VEL-{idx:04d}"

    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_FIELDS)
        writer.writeheader()
        writer.writerows(records_sorted)


def main():
    existing_map = load_existing_csv(CSV_FILE)
    pdf_links = find_pdf_links(BASE_URL)

    all_candidates = []
    for url in pdf_links:
        try:
            all_candidates.extend(extract_candidates_from_pdf(url))
        except Exception as e:
            print(f"Errore su {url}: {e}")

    updated_records = geocode_new_items(all_candidates, existing_map, limit_per_region=25)
    write_auto_updating_csv(updated_records, CSV_FILE)

    with open("autovelox_nord_italia.json", "w", encoding="utf-8") as f:
        json.dump(updated_records, f, indent=2, ensure_ascii=False)

    print(f"CSV aggiornato: {CSV_FILE} ({len(updated_records)} righe)")


if __name__ == "__main__":
    main()
