# price_monitor

Competitor price monitor for beauty products at **Douglas.nl** and **Notino.nl**.
It runs two approaches side by side and compares them, so you can see how far each one can be trusted.

| | Google Shopping (Serper `/shopping`) | Page scrape (Serper scrape endpoint) |
|---|---|---|
| What it reads | Retailer product feeds as shown in Google | The product page, fetched by Serper |
| Parsing | Structured fields from the API | Plain code: Douglas page text, Notino JSON-LD |
| Strength | Cheap, structured | Closer to the retailer's own page, gives size and per-shade prices |
| Weakness | Patchy coverage (Notino often missing), several listings per product with unclear size | Costs more credits, layout changes can break the parser |

## Important: where the prices come from

Douglas and Notino return HTTP 403 to plain requests, and this project does **not** try to get around that
(no browser automation, no proxies, no CAPTCHA solving). Prices are therefore **not read directly from the
retailers' sites by your machine**. Serper fetches them. Describe them as
"Google Shopping / scraped via Serper, fetched on <date>", never as "live site prices".

Check the retailers' terms of use and your company's policy before running this regularly or for company decisions.

## Price definitions

- `list_price_eur`: what the customer pays now.
- `rrp_eur`: the manufacturer's recommended price (Dutch "adviesprijs"), only when a page states it (Douglas).
- `crossed_out_eur`: a struck-through price. On Notino this can be a promo reference, so it is not called RRP.

## Status values

| status | meaning |
|---|---|
| `agree` | Both sources match each other, and the confirmed price if you set one |
| `conflict` | Sources disagree. A price is chosen only if one side matches your confirmed price |
| `shopping_only` / `scrape_only` | One source found it, and it is not far from the confirmed price |
| `review` | Far from the confirmed price: check by hand |
| `not_found` | Neither source returned a usable price |

Always check a sample by hand. Matching is by title words and size only, so wrong-product matches are still possible.

## Setup

```bash
uv add requests python-dotenv          # if not already in your project
cp .env.example .env                   # then put your SERPER_API_KEY in .env
```

## Run

```bash
uv run python price_monitor/price_monitor.py                 # both approaches
uv run python price_monitor/price_monitor.py --no-scrape     # Google Shopping only (cheaper)
uv run python price_monitor/price_monitor.py --retailers Douglas
uv run python price_monitor/price_monitor.py --products my_products.json
```

Results are written to `price_monitor/output/prices_<timestamp>.csv` and `.json` after every product,
so a failure part-way keeps what was already paid for. Output is git-ignored.

## products.json

```json
{
  "id": "unique-id",
  "name": "Display name",
  "search_names": ["full name to search", "shorter fallback"],
  "must_contain": ["words", "that must be in a listing title"],
  "size": "30 ml",
  "variant": "1W2 Sand",
  "page_urls": {"Douglas": "https://www.douglas.nl/nl/p/..."},
  "anchors": {"Douglas": 41.99}
}
```

- `variant` is required for Notino pages that list many shades or sizes.
- `anchors` are prices you confirmed by hand. They decide between conflicting sources and flag drift (over 15%).
- Product page URLs are found with one site search and cached in `output/url_cache.json`.

## Cost

Each run, per product and retailer: one or two shopping searches, a page-URL search the first time, and one scrape.
In testing a scrape cost about 2 credits on Douglas and about 10 on Notino. Use `--no-scrape` for cheap daily checks.
The run prints how many searches and scrape credits it used.

## Known limits

- Google Shopping does not say how fresh a price is.
- Partner-shipped Douglas pages can come back without a price.
- Douglas parsing relies on the discounted-price layout (price, RRP, "Dit is X% lager dan de adviesprijs").
  Products not on offer need another layout, and are reported as no price instead of guessed.
