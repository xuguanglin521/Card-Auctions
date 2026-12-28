"""
Daily eBay auction fetcher for sports cards.

Finds auctions ending soon, plus newly listed Best Offer (Buy It Now + offers)
listings, that match the watchlist, and writes:
  - auctions.json  (full data, for the analyst step)
  - auctions.md    (readable list)

Needs two environment variables (set as GitHub secrets):
  EBAY_CLIENT_ID      -> your eBay app's App ID (Client ID), Production keyset
  EBAY_CLIENT_SECRET  -> your eBay app's Cert ID (Client Secret), Production keyset

Uses only the Python standard library, nothing to install.
"""

import base64
import json
import os
import re
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

# ---------------------------------------------------------------------------
# SETTINGS - edit these to change what gets fetched
# ---------------------------------------------------------------------------

# One search per entry. Use the spelling sellers use in titles.
# Core terms get the full per-term cap; extended terms (added 2026-12-28:
# popular soccer/basketball stars + Spurs/Man Utd names) get one page each
# so total runtime stays in the few-minutes range.
CORE_TERMS = [
    # basketball
    "Cooper Flagg", "Wembanyama", "Stephen Curry", "LeBron James",
    "Luka Doncic", "Gilgeous-Alexander", "Anthony Edwards",
    # soccer
    "Messi", "Lamine Yamal", "Cristiano Ronaldo", "Haaland", "World Cup",
]
EXTENDED_TERMS = [
    # popular soccer
    "Mbappe", "Jude Bellingham", "Vinicius Junior", "Bukayo Saka",
    "Harry Kane", "Kevin De Bruyne", "Mohamed Salah", "Son Heung", "Neymar",
    # Manchester United
    "Bruno Fernandes", "Marcus Rashford", "Wayne Rooney", "David Beckham",
    "Eric Cantona", "Paul Scholes", "Ryan Giggs", "Alejandro Garnacho",
    "Kobbie Mainoo",
    # popular basketball
    "Jayson Tatum", "Ja Morant", "Giannis", "Jokic", "Kevin Durant",
    "Anthony Davis",
    # San Antonio Spurs
    "Tim Duncan", "Tony Parker", "Manu Ginobili", "David Robinson",
    "Stephon Castle", "Dylan Harper",
]
SEARCH_TERMS = CORE_TERMS + EXTENDED_TERMS


MIN_PRICE = 50          # price / current bid must be at least this (USD)
# Cap is configurable: set CARD_MAX_PRICE env (e.g. in the workflow) to change;
# default stays 1500. Empty/"none" = no cap.
_max = os.environ.get("CARD_MAX_PRICE", "1500").strip().lower()
MAX_PRICE = None if _max in ("", "none") else int(_max)
HOURS_AHEAD = 24        # auctions: only those ending within this many hours

INCLUDE_BEST_OFFER = True   # also fetch Buy It Now listings that accept offers
NEW_LISTING_HOURS = 24      # best offer: only listings created in the last N hours
MAX_PER_TERM = 600      # safety cap on results per core search term
MAX_PER_EXTENDED_TERM = 200  # one page per extended term (runtime guard)
ITEM_COUNTRY = "US"     # only items physically located in this country

# eBay category 261328 = Sports Trading Card Singles (excludes boxes, lots, supplies)
CATEGORY_IDS = "261328"

# Titles containing any of these words are dropped
EXCLUDE_WORDS = [
    "reprint", "rp", "custom", "digital", "lot of", "you pick", "u pick",
    # junk / off-brand grading companies (not PSA/BGS/SGC/CGC) - "grade 10" traps
    "majesty grading", "gma grading", "wcg", "pro grading", "pgs", "hga",
    "pick your", "facsimile", "proxy", "break", "mystery", "repack",
]

# Keep only cards that are numbered (/99, /25, 1/1 ...) OR autographed.
# Set either to False to turn that rule off; both False = keep everything.
KEEP_NUMBERED = True
KEEP_AUTOS = True
AUTO_WORDS = ["auto", "autos", "autograph", "autographed", "autographs",
              "signed", "signature", "signatures", "on card auto", "rpa"]

# Only keep cards from these brands (matched in the title).
# Bowman is a Topps brand; remove "bowman" to exclude it.
BRANDS = ["topps", "bowman", "upper deck", "ud", "prizm"]
# "Prizm" is also a parallel name in other Panini sets (Select, Optic, Mosaic...).
# If a title only matches "prizm", it is dropped when one of these appears.
OTHER_PANINI = ["select", "optic", "mosaic", "donruss", "chronicles", "obsidian",
                "hoops", "contenders", "certified", "crown royale", "revolution",
                "spectra", "recon", "flux", "court kings", "immaculate",
                "national treasures", "flawless", "noir", "one and one",
                "one & one", "photogenic", "silhouette", "threads", "kaleidoscope"]

# ---------------------------------------------------------------------------

API = "https://api.ebay.com"
SCOPE = "https://api.ebay.com/oauth/api_scope"


def get_token(client_id: str, client_secret: str) -> str:
    """Application token via client-credentials grant."""
    creds = base64.b64encode(f"{client_id}:{client_secret}".encode()).decode()
    body = urllib.parse.urlencode(
        {"grant_type": "client_credentials", "scope": SCOPE}
    ).encode()
    req = urllib.request.Request(
        f"{API}/identity/v1/oauth2/token",
        data=body,
        headers={
            "Authorization": f"Basic {creds}",
            "Content-Type": "application/x-www-form-urlencoded",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)["access_token"]


def build_filter(now: datetime, kind: str) -> str:
    fmt = "%Y-%m-%dT%H:%M:%SZ"
    price = f"[{MIN_PRICE}..{MAX_PRICE}]" if MAX_PRICE else f"[{MIN_PRICE}]"
    parts = [
        f"price:{price}",
        "priceCurrency:USD",
        f"itemLocationCountry:{ITEM_COUNTRY}",
    ]
    if kind == "auction":
        end = now + timedelta(hours=HOURS_AHEAD)
        parts.append("buyingOptions:{AUCTION}")
        parts.append(f"itemEndDate:[{now.strftime(fmt)}..{end.strftime(fmt)}]")
    else:
        parts.append("buyingOptions:{BEST_OFFER}")
    return ",".join(parts)


def search(token: str, term: str, flt: str, sort: str = "endingSoonest",
           stop_before: str | None = None, max_per_term: int = MAX_PER_TERM) -> list:
    items, offset, limit = [], 0, 200
    while offset < max_per_term:
        params = urllib.parse.urlencode({
            "q": term,
            "category_ids": CATEGORY_IDS,
            "filter": flt,
            "sort": sort,
            "limit": limit,
            "offset": offset,
        })
        req = urllib.request.Request(
            f"{API}/buy/browse/v1/item_summary/search?{params}",
            headers={
                "Authorization": f"Bearer {token}",
                "X-EBAY-C-MARKETPLACE-ID": "EBAY_US",
            },
        )
        with urllib.request.urlopen(req, timeout=30) as r:
            data = json.load(r)
        batch = data.get("itemSummaries", [])
        items.extend(batch)
        if stop_before and batch and (batch[-1].get("itemCreationDate") or "") < stop_before:
            break  # newest-first results are now older than the window
        if len(batch) < limit or offset + limit >= data.get("total", 0):
            break
        offset += limit
    return items


def excluded(title: str) -> bool:
    words = f" {title.lower()} "
    for w in EXCLUDE_WORDS:
        if f" {w} " in words or (" " in w and w in words):
            return True
    return False


SERIAL_RE = re.compile(r"(?<![\w/])(?:#\s?)?(\d{1,3})?\s?/\s?(\d{1,4})(?![\w/])")


def is_numbered(title: str) -> bool:
    for m in SERIAL_RE.finditer(title):
        num, den = m.group(1), int(m.group(2))
        if num and len(num) == 2 and len(m.group(2)) == 2 and int(num) + 1 == den:
            continue  # looks like a season, e.g. 24/25
        if den >= 1 and (num is None or int(num) <= den):
            return True
    return False


def is_auto(title: str) -> bool:
    t = title.lower()
    # Topps "Signature Class" is a printed-signature insert, not an autograph;
    # strip the phrase so "signature" alone does not mark it auto. A real auto
    # in that product still matches via "auto"/"autograph" elsewhere in title.
    t = t.replace("signature class", " ")
    words = " " + re.sub(r"[^a-z0-9]+", " ", t) + " "
    return any(f" {w} " in words for w in AUTO_WORDS)


def brand_ok(title: str) -> bool:
    words = " " + re.sub(r"[^a-z0-9&]+", " ", title.lower()) + " "
    hits = [b for b in BRANDS if f" {b} " in words]
    if not hits:
        return False
    if hits == ["prizm"] and any(f" {o} " in words for o in OTHER_PANINI):
        return False
    return True


def wanted(title: str) -> bool:
    if not brand_ok(title):
        return False
    if not (KEEP_NUMBERED or KEEP_AUTOS):
        return True
    return (KEEP_NUMBERED and is_numbered(title)) or (KEEP_AUTOS and is_auto(title))


def money(obj) -> float | None:
    try:
        return float(obj["value"])
    except (TypeError, KeyError, ValueError):
        return None


GRADE_RE = re.compile(r"\b(PSA|BGS|SGC|CGC)\s?(10|9\.5|9|8\.5|8)\b", re.I)
ROOKIE_WORDS = ["rookie", " rc ", " rc#", "1st bowman", "first bowman"]

def parse_grade(title: str):
    m = GRADE_RE.search(title or "")
    return f"{m.group(1).upper()} {m.group(2)}" if m else None

def serial_denominator(title: str):
    dens = []
    for m in SERIAL_RE.finditer(title or ""):
        num, den = m.group(1), int(m.group(2))
        if num and len(num) == 2 and len(m.group(2)) == 2 and int(num) + 1 == den:
            continue
        if den >= 1 and (num is None or int(num) <= den):
            dens.append(den)
    return min(dens) if dens else None

def is_rookie(title: str) -> bool:
    t = " " + (title or "").lower() + " "
    return any(w in t for w in ROOKIE_WORDS)

def candidate_score(r: dict, now: datetime) -> float:
    """Heuristic shortlist score (NOT a comp): surfaces likely-mispriced cards
    for the analyst step, which verifies real sold comps before recommending.
    eBay Browse API has no sold-price access, so true comp filtering happens
    downstream; this just ranks 500+ rows down to a reviewable shortlist."""
    score = 0.0
    price = r.get("current_bid") or 9999
    if r["listing_type"] == "auction":
        bids = r.get("bid_count") or 0
        score += max(0, 30 - bids * 6)          # few/no bids = less competition
        try:
            ends = datetime.fromisoformat((r["ends_utc"] or "").replace("Z", "+00:00"))
            hrs = (ends - now).total_seconds() / 3600
            if 0 < hrs <= 6: score += 20        # ending soon, price may stay low
            elif hrs <= 12: score += 10
        except ValueError:
            pass
    else:
        score += 12                              # new BIN+offer: seller may accept low offer
    if r.get("grade"): score += 15              # graded = no condition risk, easy comp
    if (r.get("grade") or "").endswith("10"): score += 8
    den = r.get("serial_denominator")
    if den:
        score += 20 if den <= 25 else 14 if den <= 99 else 8 if den <= 199 else 3
    if r.get("auto"): score += 12
    if r.get("rookie"): score += 10
    if price <= 100: score += 10                # cheap enough for fee-adjusted flip
    elif price <= 250: score += 6
    elif price > 800: score -= 8                # capital-heavy, thinner buyer pool
    if r.get("matched") == "World Cup":
        score -= 25  # keyword matches any player; analyst can still rescue real stars
    fb = r.get("seller_feedback_score") or 0
    if fb >= 500: score += 5
    elif fb < 50: score -= 8                    # thin-feedback seller risk
    return round(score, 1)


def simplify(it: dict, term: str, kind: str) -> dict:
    seller = it.get("seller", {})
    bid = money(it.get("currentBidPrice")) or money(it.get("price"))
    return {
        "listing_type": kind,          # "auction" or "best_offer"
        "item_id": it.get("itemId"),
        "matched": term,
        "title": it.get("title"),
        "current_bid": bid,
        "bid_count": it.get("bidCount"),
        "ends_utc": it.get("itemEndDate"),
        "listed_utc": it.get("itemCreationDate"),
        "seller": seller.get("username"),
        "seller_feedback_pct": seller.get("feedbackPercentage"),
        "seller_feedback_score": seller.get("feedbackScore"),
        "numbered": is_numbered(it.get("title") or ""),
        "auto": is_auto(it.get("title") or ""),
        "condition": it.get("condition"),
        "grade": parse_grade(it.get("title") or ""),
        "serial_denominator": serial_denominator(it.get("title") or ""),
        "rookie": is_rookie(it.get("title") or ""),
        "shipping": money((it.get("shippingOptions") or [{}])[0].get("shippingCost")),
        "url": it.get("itemWebUrl"),
        "image": (it.get("image") or {}).get("imageUrl"),
    }


def write_markdown(rows: list, generated: str) -> None:
    auctions = [r for r in rows if r["listing_type"] == "auction"]
    offers = [r for r in rows if r["listing_type"] == "best_offer"]
    rng = f"${MIN_PRICE}-{MAX_PRICE}" if MAX_PRICE else f"${MIN_PRICE}+"
    lines = [
        f"# Card list: {len(auctions)} auctions, {len(offers)} best offer listings",
        f"_Generated {generated} UTC. Price {rng}. Auctions ending within {HOURS_AHEAD}h; "
        f"best offer listings created in the last {NEW_LISTING_HOURS}h._",
        "",
        "## Auctions ending soon",
        "| Ends (UTC) | Bid | Bids | Title | Seller |",
        "|---|---|---|---|---|",
    ]
    for r in auctions:
        ends = (r["ends_utc"] or "")[:16].replace("T", " ")
        bid = f"${r['current_bid']:,.2f}" if r["current_bid"] else "?"
        title = (r["title"] or "").replace("|", "/")
        seller = f"{r['seller']} ({r['seller_feedback_pct']}%)"
        lines.append(f"| {ends} | {bid} | {r['bid_count']} | [{title}]({r['url']}) | {seller} |")
    lines += [
        "",
        "## New best offer listings",
        "| Listed (UTC) | Asking | Title | Seller |",
        "|---|---|---|---|",
    ]
    for r in offers:
        listed = (r["listed_utc"] or "")[:16].replace("T", " ")
        ask = f"${r['current_bid']:,.2f}" if r["current_bid"] else "?"
        title = (r["title"] or "").replace("|", "/")
        seller = f"{r['seller']} ({r['seller_feedback_pct']}%)"
        lines.append(f"| {listed} | {ask} | [{title}]({r['url']}) | {seller} |")
    with open("auctions.md", "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def main() -> int:
    cid = os.environ.get("EBAY_CLIENT_ID")
    secret = os.environ.get("EBAY_CLIENT_SECRET")
    if not cid or not secret:
        print("Missing EBAY_CLIENT_ID / EBAY_CLIENT_SECRET", file=sys.stderr)
        return 1

    now = datetime.now(timezone.utc)
    token = get_token(cid, secret)
    cutoff = (now + timedelta(hours=HOURS_AHEAD)).strftime("%Y-%m-%dT%H:%M:%S")
    since = (now - timedelta(hours=NEW_LISTING_HOURS)).strftime("%Y-%m-%dT%H:%M:%S")
    kinds = ["auction"] + (["best_offer"] if INCLUDE_BEST_OFFER else [])

    seen, rows = set(), []
    for kind in kinds:
        flt = build_filter(now, kind)
        for term in SEARCH_TERMS:
            cap = MAX_PER_TERM if term in CORE_TERMS else MAX_PER_EXTENDED_TERM
            try:
                if kind == "auction":
                    found = search(token, term, flt, max_per_term=cap)
                else:
                    found = search(token, term, flt, sort="newlyListed",
                                   stop_before=since, max_per_term=cap)
            except Exception as e:  # keep going if one search fails
                print(f"{kind} search failed for {term!r}: {e}", file=sys.stderr)
                continue
            kept = 0
            for it in found:
                iid = it.get("itemId")
                title = it.get("title", "")
                if kind == "auction":
                    ends = (it.get("itemEndDate") or "")[:19]
                    if ends and ends > cutoff:
                        continue  # double-check the end-time window ourselves
                else:
                    listed = (it.get("itemCreationDate") or "")[:19]
                    if not listed or listed < since:
                        continue  # only new best offer listings
                if iid in seen or excluded(title) or not wanted(title):
                    continue
                seen.add(iid)
                rows.append(simplify(it, term, kind))
                kept += 1
            print(f"{kind} | {term}: {len(found)} found, {kept} kept")

    for r in rows:
        r["candidate_score"] = candidate_score(r, now)
    shortlist = sorted(rows, key=lambda r: -r["candidate_score"])[:80]
    # OBO hunting list (2026-12-28): top new Best Offer listings for the
    # analyst to price against sold comps and suggest ~20%-below-market offers.
    obo_shortlist = sorted(
        (r for r in rows if r["listing_type"] == "best_offer"),
        key=lambda r: -r["candidate_score"])[:40]
    with open("shortlist.json", "w", encoding="utf-8") as f:
        json.dump({"generated_utc": now.strftime("%Y-%m-%d %H:%M"),
                   "note": "Top 80 by heuristic candidate_score; verify sold comps before buying",
                   "count": len(shortlist), "items": shortlist},
                  f, indent=1, ensure_ascii=False)
    rows.sort(key=lambda r: (r["listing_type"] != "auction",
                             r["ends_utc"] or "" if r["listing_type"] == "auction"
                             else "~" + (r["listed_utc"] or "")))
    generated = now.strftime("%Y-%m-%d %H:%M")
    with open("auctions.json", "w", encoding="utf-8") as f:
        json.dump({"generated_utc": generated, "count": len(rows), "items": rows,
                   "shortlist": shortlist, "obo_shortlist": obo_shortlist},
                  f, indent=1, ensure_ascii=False)
    write_markdown(rows, generated)
    n_auc = sum(r["listing_type"] == "auction" for r in rows)
    print(f"Total: {n_auc} auctions + {len(rows) - n_auc} best offer listings written")
    return 0


if __name__ == "__main__":
    sys.exit(main())

