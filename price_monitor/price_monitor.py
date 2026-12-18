"""Competitor price monitor for Douglas.nl and Notino.nl.

Two ways to get a price, run side by side so you can compare them:

  1. Google Shopping through Serper  (cheap, structured, coverage is patchy)
  2. Page scrape through Serper's scrape endpoint, parsed with plain code
     (closer to the retailer's own page, costs more credits)

Prices are labelled with their source. They are NOT read directly from the
retailer's site by this machine: Serper fetches the page for us.

Prices (as used in this project):
  list_price = what the customer pays now
  rrp        = manufacturer's recommended price ("adviesprijs"), when shown

Usage:
  uv run python price_monitor/price_monitor.py
  uv run python price_monitor/price_monitor.py --no-scrape
  uv run python price_monitor/price_monitor.py --products other.json --retailers Douglas
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sys
import time
from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from pathlib import Path

import requests
from dotenv import load_dotenv

HERE = Path(__file__).resolve().parent
OUTPUT_DIR = HERE / "output"
SERPER_SEARCH = "https://google.serper.dev"
SERPER_SCRAPE = "https://scrape.serper.dev"
RETAILER_DOMAINS = {"Douglas": "douglas.nl", "Notino": "notino.nl"}
AGREE_TOLERANCE = 0.02  # prices within 2% count as the same price
ANCHOR_TOLERANCE = 0.15  # more than 15% away from a confirmed price -> review
SCRAPE_DELAY_SECONDS = 2.0
TIMEOUT = 45


# ---------------------------------------------------------------- helpers

def parse_eur(value) -> float | None:
    """'€ 1.234,56' -> 1234.56, '€ 41,99' -> 41.99, 36 -> 36.0, junk -> None."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    cleaned = re.sub(r"[^\d,.]", "", str(value))
    if "," in cleaned:
        cleaned = cleaned.replace(".", "").replace(",", ".")
    elif re.fullmatch(r"\d{1,3}(\.\d{3})+", cleaned):  # '1.299' is 1299 in Dutch
        cleaned = cleaned.replace(".", "")
    try:
        return float(cleaned)
    except ValueError:
        return None


def close(a: float | None, b: float | None, tol: float) -> bool:
    if a is None or b is None or b == 0:
        return False
    return abs(a - b) / b <= tol


def norm(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").replace("\xa0", " ")).strip().lower()


@dataclass
class PriceResult:
    product_id: str
    retailer: str
    method: str  # "google_shopping" or "page_scrape"
    list_price_eur: float | None = None
    rrp_eur: float | None = None
    crossed_out_eur: float | None = None
    size: str | None = None
    title: str | None = None
    link: str | None = None
    note: str = ""
    fetched_on: str = field(default_factory=lambda: date.today().isoformat())


class Serper:
    """Thin Serper client. Stops with a clear message if the key is missing."""

    def __init__(self, api_key: str):
        self.headers = {"X-API-KEY": api_key, "Content-Type": "application/json"}
        self.scrape_credits_used = 0
        self.search_calls = 0

    def search(self, endpoint: str, body: dict) -> dict:
        self.search_calls += 1
        r = requests.post(f"{SERPER_SEARCH}/{endpoint}", headers=self.headers, json=body, timeout=TIMEOUT)
        r.raise_for_status()
        return r.json()

    def scrape(self, url: str) -> dict:
        r = requests.post(SERPER_SCRAPE, headers=self.headers,
                          json={"url": url, "includeMarkdown": True}, timeout=TIMEOUT)
        r.raise_for_status()
        data = r.json()
        self.scrape_credits_used += int(data.get("credits") or 0)
        return data


# ------------------------------------------------- approach 1: Google Shopping

def title_matches(title: str, product: dict) -> bool:
    """Every word in product['must_contain'] has to appear in the listing title."""
    t = norm(title)
    return all(norm(w) in t for w in product.get("must_contain", []))


def shopping_prices(serper: Serper, product: dict, retailer: str) -> list[PriceResult]:
    """All Google Shopping listings from this retailer for the product.

    Listings with the same title but different prices are usually different
    sizes, so we return every one and let the caller pick using the anchor.
    """
    domain_word = retailer.lower()
    seen: dict[tuple, PriceResult] = {}
    for name in product["search_names"]:
        data = serper.search("shopping", {"q": f"{name} {retailer}", "gl": "nl", "hl": "nl", "num": 40})
        for item in data.get("shopping", []):
            if domain_word not in norm(item.get("source", "")):
                continue
            if not title_matches(item.get("title", ""), product):
                continue
            price = parse_eur(item.get("price"))
            if price is None:
                continue
            original = parse_eur(item.get("originalPrice"))
            key = (norm(item.get("title", "")), price)
            seen.setdefault(key, PriceResult(
                product_id=product["id"], retailer=retailer, method="google_shopping",
                list_price_eur=price, rrp_eur=original, title=item.get("title"),
                link=item.get("link"),
                note="size not shown in the listing" if not re.search(r"\d+\s?ml", item.get("title", ""), re.I) else "",
            ))
        if seen:
            break  # first search name that returns something is enough
    return list(seen.values())


def pick_listing(listings: list[PriceResult], anchor: float | None) -> PriceResult | None:
    """Choose one listing. Without an anchor, only an unambiguous result is returned."""
    if not listings:
        return None
    if anchor is not None:
        best = min(listings, key=lambda r: abs(r.list_price_eur - anchor))
        if close(best.list_price_eur, anchor, ANCHOR_TOLERANCE):
            return best
        best.note = (best.note + f" nearest listing is far from the confirmed price {anchor:.2f}").strip()
        return best
    if len({r.list_price_eur for r in listings}) == 1:
        return listings[0]
    listings[0].note = (listings[0].note + f" {len(listings)} listings with different prices, size unknown").strip()
    return listings[0]


# ------------------------------------------------------ approach 2: page scrape

def is_product_url(link: str, retailer: str) -> bool:
    """Douglas: /nl/p/<digits>. Notino: /brand/product-name/ (two path parts, not reviews)."""
    path = re.sub(r"^https?://[^/]+", "", link).split("?")[0]
    if RETAILER_DOMAINS[retailer] not in link:
        return False
    if retailer == "Douglas":
        return re.fullmatch(r"/nl/p/\d+/?", path) is not None
    parts = [x for x in path.split("/") if x]
    return len(parts) == 2 and parts[0] != "reviews"


def find_product_url(serper: Serper, product: dict, retailer: str) -> str | None:
    """One site search to find the product page, for when no URL is configured."""
    domain = RETAILER_DOMAINS[retailer]
    for words in (product["search_names"][-1], product["search_names"][-1].split()[:4]):
        query = words if isinstance(words, str) else " ".join(words)
        data = serper.search("search", {"q": f"site:{domain} {query}", "gl": "nl", "hl": "nl", "num": 5})
        for hit in data.get("organic", []):
            link = hit.get("link", "")
            if is_product_url(link, retailer):
                return link
    return None


def parse_douglas(markdown: str) -> dict:
    """Douglas shows: '€ 60,00', '€ 41,99', 'Dit is 30% lager dan de adviesprijs', '30 ml'."""
    text = markdown.replace("\xa0", " ")
    block = re.search(
        r"€\s?([\d.]+,\d\d)\s+€\s?([\d.]+,\d\d)\s+Dit is (\d+)% lager dan de adviesprijs\s+(\d+\s?ml)?",
        text, re.I)
    if block:
        rrp, price = parse_eur(block.group(1)), parse_eur(block.group(2))
        pct = int(block.group(3))
        if rrp and price and abs((1 - price / rrp) * 100 - pct) <= 2:
            return {"rrp": rrp, "price": price, "size": block.group(4), "note": ""}
        return {"rrp": None, "price": None, "size": None,
                "note": "price block found but the discount percentage does not match the two prices"}
    if len(text) < 500 and "€" not in text:
        return {"rrp": None, "price": None, "size": None,
                "note": "page returned no price (often a partner-shipped product or a page that did not fully load)"}
    return {"rrp": None, "price": None, "size": None,
            "note": "no discounted price block (product may not be on offer, or the layout changed)"}


def _as_list(x) -> list:
    return x if isinstance(x, list) else ([] if x is None else [x])


def _offers_from(jsonld) -> list[dict]:
    """JSON-LD can be a dict, a list of dicts, or have an @graph wrapper."""
    found = []
    for node in _as_list(jsonld):
        if isinstance(node, dict):
            nodes = _as_list(node.get("@graph")) if "@graph" in node else [node]
            for n in nodes:
                if isinstance(n, dict):
                    found += [o for o in _as_list(n.get("offers")) if isinstance(o, dict)]
    return found


def parse_notino(jsonld, variant: str | None) -> dict:
    """Notino embeds one schema.org Offer per variant. Pick the one that matches.

    Returns the crossed-out price as 'crossed_out' (not the manufacturer RRP).
    """
    empty = {"crossed_out": None, "price": None, "size": None, "title": None}
    offers = _offers_from(jsonld)
    if not offers:
        return {**empty, "note": "no offers in page data"}
    if variant:
        wanted = [re.compile(rf"(?<!\w){re.escape(t)}(?!\w)") for t in norm(variant).split()]
        offers = [o for o in offers if all(w.search(norm(o.get("name", ""))) for w in wanted)]
        if not offers:
            return {**empty, "note": f"variant '{variant}' not found on the page"}
    if len({o.get("price") for o in offers}) > 1:
        return {**empty, "note": f"{len(offers)} variants with different prices; set 'variant' in products.json"}
    offer = offers[0]
    crossed = None
    for spec in _as_list(offer.get("priceSpecification")):
        if isinstance(spec, dict) and "Strikethrough" in str(spec.get("priceType", "")):
            crossed = parse_eur(spec.get("price"))
    return {"crossed_out": crossed, "price": parse_eur(offer.get("price")), "size": None,
            "title": offer.get("name"),
            "note": "crossed-out price on Notino may be a promo reference, not the manufacturer RRP" if crossed else ""}


def scrape_price(serper: Serper, product: dict, retailer: str, url: str) -> PriceResult:
    result = PriceResult(product_id=product["id"], retailer=retailer, method="page_scrape", link=url)
    try:
        data = serper.scrape(url)
    except (requests.RequestException, ValueError) as exc:
        result.note = f"scrape failed: {type(exc).__name__}"
        return result
    if retailer == "Douglas":
        parsed = parse_douglas(data.get("markdown") or data.get("text") or "")
    else:
        parsed = parse_notino(data.get("jsonld"), product.get("variant"))
    result.list_price_eur = parsed["price"]
    result.rrp_eur = parsed.get("rrp")  # Douglas "adviesprijs" only
    result.crossed_out_eur = parsed.get("crossed_out")  # Notino strikethrough
    result.size = parsed.get("size")
    wanted_size = norm(product.get("size") or "").replace(" ", "")
    if result.list_price_eur is not None and result.size and wanted_size \
            and norm(result.size).replace(" ", "") != wanted_size:
        parsed["note"] = (parsed["note"] + f" page size {result.size} differs from {product['size']}").strip()
        result.list_price_eur = result.rrp_eur = None
    result.title = parsed.get("title") or (data.get("metadata") or {}).get("title")
    result.note = parsed["note"]
    return result


# -------------------------------------------------------------- compare + save

def compare(shop: PriceResult | None, scrape: PriceResult | None, anchor: float | None) -> tuple[str, float | None, str]:
    """Return (status, chosen list price, which source it came from).

    A price is only called 'agree' when both sources match each other AND, if a
    human-confirmed price exists, also match that. Conflicts never pick a winner
    silently: with no confirmed price the chosen price stays empty.
    """
    sp = shop.list_price_eur if shop else None
    cp = scrape.list_price_eur if scrape else None
    near = lambda x: anchor is None or close(x, anchor, ANCHOR_TOLERANCE)
    if sp is not None and cp is not None:
        if close(sp, cp, AGREE_TOLERANCE):
            if near(cp):
                return "agree", cp, "page_scrape + google_shopping"
            return "review", cp, "page_scrape + google_shopping (both far from the confirmed price)"
        if anchor is not None and near(cp) and not near(sp):
            return "conflict", cp, "page_scrape (matches confirmed price; shopping differs)"
        if anchor is not None and near(sp) and not near(cp):
            return "conflict", sp, "google_shopping (matches confirmed price; scrape differs)"
        return "conflict", None, "sources disagree; no price chosen"
    if cp is not None:
        return ("scrape_only" if near(cp) else "review"), cp, "page_scrape"
    if sp is not None:
        return ("shopping_only" if near(sp) else "review"), sp, "google_shopping"
    return "not_found", None, ""


def save(rows: list[dict], stem: str) -> tuple[Path, Path]:
    OUTPUT_DIR.mkdir(exist_ok=True)
    json_path, csv_path = OUTPUT_DIR / f"{stem}.json", OUTPUT_DIR / f"{stem}.csv"
    json_path.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    if rows:
        with open(csv_path, "w", newline="", encoding="utf-8-sig") as f:
            writer = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
            writer.writeheader()
            writer.writerows(rows)
    return json_path, csv_path


def load_url_cache() -> dict:
    path = OUTPUT_DIR / "url_cache.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def save_url_cache(cache: dict) -> None:
    OUTPUT_DIR.mkdir(exist_ok=True)
    (OUTPUT_DIR / "url_cache.json").write_text(json.dumps(cache, indent=2), encoding="utf-8")


def validate_products(products: list[dict]) -> None:
    for p in products:
        for key in ("id", "name", "search_names"):
            if key not in p:
                sys.exit(f"products file: every product needs '{key}' (problem near: {p.get('name') or p})")
        for retailer, value in (p.get("anchors") or {}).items():
            if not isinstance(value, (int, float)):
                sys.exit(f"products file: anchor for {retailer} in '{p['id']}' must be a number")


def run(products_file: Path, retailers: list[str], scrape: bool, stem: str) -> list[dict]:
    load_dotenv(HERE.parent / ".env")
    load_dotenv()
    key = os.getenv("SERPER_API_KEY")
    if not key:
        sys.exit("SERPER_API_KEY is not set. Put it in a .env file (it must never be committed).")
    serper = Serper(key)
    products = json.loads(products_file.read_text(encoding="utf-8"))
    validate_products(products)
    url_cache = load_url_cache()
    rows: list[dict] = []

    try:
        for product in products:
            for retailer in retailers:
                anchor = (product.get("anchors") or {}).get(retailer)
                notes: list[str] = []
                shop = page = None
                try:
                    shop = pick_listing(shopping_prices(serper, product, retailer), anchor)
                    if shop and shop.note:
                        notes.append(shop.note)
                except requests.RequestException as exc:
                    notes.append(f"shopping search failed: {type(exc).__name__}")

                if scrape:
                    cache_key = f"{product['id']}|{retailer}"
                    url = (product.get("page_urls") or {}).get(retailer) or url_cache.get(cache_key)
                    try:
                        if not url:
                            url = find_product_url(serper, product, retailer)
                            if url:
                                url_cache[cache_key] = url
                                save_url_cache(url_cache)
                        if url:
                            page = scrape_price(serper, product, retailer, url)
                            time.sleep(SCRAPE_DELAY_SECONDS)
                        else:
                            notes.append("product page URL not found")
                    except requests.RequestException as exc:
                        notes.append(f"url search failed: {type(exc).__name__}")
                    if page and page.note:
                        notes.append(page.note)

                status, price, source = compare(shop, page, anchor)
                rows.append({
                    "date": date.today().isoformat(),
                    "product_id": product["id"],
                    "retailer": retailer,
                    "list_price_eur": price,
                    "rrp_eur": page.rrp_eur if page else None,
                    "crossed_out_eur": (page.crossed_out_eur if page and page.crossed_out_eur is not None
                                        else (shop.rrp_eur if shop else None)),
                    "status": status,
                    "source": source,
                    "shopping_price_eur": shop.list_price_eur if shop else None,
                    "scrape_price_eur": page.list_price_eur if page else None,
                    "confirmed_price_eur": anchor,
                    "size": (page.size if page and page.size else product.get("size")),
                    "link": (page.link if page and page.link else (shop.link if shop else None)),
                    "notes": " | ".join(notes),
                })
                print(f"{retailer:8} {product['id'][:34]:34} {status:13} price={price} rrp={rows[-1]['rrp_eur']}")
                save(rows, stem)  # keep what has been paid for even if a later step crashes
    finally:
        print(f"Serper calls: {serper.search_calls} searches, scrape credits used: {serper.scrape_credits_used}")
    return rows


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--products", type=Path, default=HERE / "products.json")
    parser.add_argument("--retailers", nargs="+", default=list(RETAILER_DOMAINS), choices=list(RETAILER_DOMAINS))
    parser.add_argument("--no-scrape", action="store_true", help="Google Shopping only (cheaper)")
    args = parser.parse_args()

    stem = f"prices_{datetime.now():%Y%m%d_%H%M%S}"
    rows = run(args.products, args.retailers, scrape=not args.no_scrape, stem=stem)
    if rows:
        print(f"Saved {OUTPUT_DIR / (stem + '.csv')} and {OUTPUT_DIR / (stem + '.json')}")
    else:
        print("No rows produced, nothing saved.")


if __name__ == "__main__":
    main()
