#!/usr/bin/env python3
"""
roofz_monitor.py - watch https://roofz.eu/huur/woningen for new rentals that
match your filters and push a notification (ntfy.sh and/or Telegram).

How it works
  1. roofz.eu is a client-rendered app (the raw HTML has no listings), so we
     load it in headless Chromium via Playwright and read the rendered cards.
  2. Walk all result pages (?page=1..N, 12 cards per page).
  3. Parse each card: address, postcode, city, rent, m2, energy label, rooms,
     status (Available / Under option), availability date, URL.
  4. Apply filters (max rent, excluded cities, allowed statuses, ...).
  5. Compare against a local state file (seen.json) and notify only for
     listings that match and have not been notified before.

Run once:        python roofz_monitor.py
Run forever:     python roofz_monitor.py --loop 600      (every ~10 min)
Dry run:         python roofz_monitor.py --dry-run -v    (print, don't notify)
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import random
import re
import sys
import time
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

# ---------------------------------------------------------------------------
# Filters - edit here or override with environment variables
# ---------------------------------------------------------------------------
MAX_RENT = int(os.getenv("ROOFZ_MAX_RENT", "1600"))              # EUR per month, inclusive
EXCLUDE_CITIES = {c.strip().upper() for c in
                  os.getenv("ROOFZ_EXCLUDE_CITIES", "MAASTRICHT,EINDHOVEN").split(",") if c.strip()}
# Empty = all cities allowed. e.g. "AMSTERDAM,AMSTELVEEN,DIEMEN"
INCLUDE_CITIES = {c.strip().upper() for c in
                  os.getenv("ROOFZ_INCLUDE_CITIES", "").split(",") if c.strip()}
# "Under option" means someone else already holds an option on it.
ALLOWED_STATUSES = {s.strip().lower() for s in
                    os.getenv("ROOFZ_STATUSES", "Available").split(",") if s.strip()}
MIN_SIZE_M2 = int(os.getenv("ROOFZ_MIN_SIZE", "0"))
MIN_ROOMS = int(os.getenv("ROOFZ_MIN_ROOMS", "0"))

# ---------------------------------------------------------------------------
# Notification channels - set whichever you use
# ---------------------------------------------------------------------------
NTFY_TOPIC = os.getenv("NTFY_TOPIC", "")            # e.g. "yukun-roofz-8f3k2" (pick something unguessable)
NTFY_SERVER = os.getenv("NTFY_SERVER", "https://ntfy.sh")
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")

BASE = "https://roofz.eu"
LIST_URL = f"{BASE}/huur/woningen"
STATE_FILE = Path(os.getenv("ROOFZ_STATE", Path(__file__).with_name("seen.json")))
MAX_PAGES = 30  # safety cap
STATUS_WORDS = ("available", "under option", "rented", "verhuurd", "onder optie", "beschikbaar", "reserved")


# ---------------------------------------------------------------------------
# Data model + parsing
# ---------------------------------------------------------------------------
@dataclass
class Listing:
    slug: str
    url: str
    address: str
    postcode: str
    city: str
    rent: int | None
    size_m2: int | None
    energy_label: str
    rooms: int | None
    status: str
    available: str
    is_new: bool = False

    def short(self) -> str:
        rent = f"€{self.rent}" if self.rent is not None else "€?"
        size = f"{self.size_m2} m²" if self.size_m2 else "? m²"
        rooms = f"{self.rooms} room(s)" if self.rooms is not None else ""
        tag = "[NEW] " if self.is_new else ""
        return f"{tag}{self.address}, {self.city} — {rent}/m, {size}, {rooms} [{self.status}] {self.available}".strip()


def parse_price(s: str) -> int | None:
    """'€ 1.051 p/m' -> 1051 ; '€ 1,051.50 p/m' -> 1051 ; Dutch '.' = thousands."""
    m = re.search(r"€\s*([\d.,]+)", s) or re.search(r"([\d.,]+)\s*p/m", s)
    if not m:
        return None
    raw = m.group(1)
    if re.fullmatch(r"\d{1,3}(\.\d{3})+(,\d+)?", raw):      # 1.051 / 1.051,50
        raw = raw.replace(".", "").split(",")[0]
    elif re.fullmatch(r"\d{1,3}(,\d{3})+(\.\d+)?", raw):    # 1,051 / 1,051.50
        raw = raw.replace(",", "").split(".")[0]
    else:
        raw = re.split(r"[.,]", raw)[0]
    return int(raw) if raw.isdigit() else None


def parse_card(href: str, link_text: str, card_text: str) -> Listing:
    """
    link_text is the info block of a card, e.g.
        Brede Hilledijk 124 J
        3072 NE, ROTTERDAM
        € 1.051 p/m
        47 m²
        A+
        1
        Available from: 1-1-2027
    card_text is the whole card (also contains the status badge).
    """
    lines = [l.strip() for l in link_text.splitlines() if l.strip()]
    address = lines[0] if lines else ""

    postcode, city = "", ""
    m = re.search(r"\b(\d{4}\s?[A-Z]{2}),\s*([^\n€]+)", link_text)
    if m:
        postcode, city = m.group(1).strip(), m.group(2).strip().upper()

    size = None
    m = re.search(r"(\d+)\s*m(?:²|2|\u00b2)", link_text)
    if m:
        size = int(m.group(1))

    energy = ""
    m = re.search(r"^\s*([A-G]\+*)\s*$", link_text, re.M)
    if m:
        energy = m.group(1)

    # rooms = a line that is just a small integer, after the m² line
    rooms = None
    after_size = False
    for l in lines:
        if re.search(r"\d\s*m(?:²|2)\b|\d\s*m²", l):
            after_size = True
            continue
        if after_size and re.fullmatch(r"\d{1,2}", l):
            rooms = int(l)
            break

    available = ""
    m = re.search(r"(Available from:[^\n]*|Immediately available|Beschikbaar[^\n]*|Direct beschikbaar)",
                  link_text, re.I)
    if m:
        available = m.group(1).strip()

    # Status badge lives outside the info link; strip the link text and look
    # for a known status word in what's left.
    status = ""
    rest = card_text.replace(link_text, "\n")
    for l in (x.strip() for x in rest.splitlines()):
        if l and l.lower() in STATUS_WORDS:
            status = l
            break

    # Roofz may put a "New"/"Nieuw" badge on fresh listings; record it if present
    is_new = any(x.strip().lower() in ("new", "nieuw") for x in rest.splitlines())

    slug = href.rstrip("/").split("/")[-1]
    return Listing(
        slug=slug,
        url=urllib.parse.urljoin(BASE, href),
        address=address,
        postcode=postcode,
        city=city,
        rent=parse_price(link_text),
        size_m2=size,
        energy_label=energy,
        rooms=rooms,
        status=status or "unknown",
        available=available,
        is_new=is_new,
    )


def matches(l: Listing) -> tuple[bool, str]:
    if l.rent is None:
        return False, "no price"
    if l.rent > MAX_RENT:
        return False, f"rent {l.rent} > {MAX_RENT}"
    if l.city in EXCLUDE_CITIES:
        return False, f"city {l.city} excluded"
    if INCLUDE_CITIES and l.city not in INCLUDE_CITIES:
        return False, f"city {l.city} not in include list"
    if ALLOWED_STATUSES and l.status.lower() not in ALLOWED_STATUSES:
        return False, f"status {l.status}"
    if MIN_SIZE_M2 and (l.size_m2 or 0) < MIN_SIZE_M2:
        return False, f"size {l.size_m2} < {MIN_SIZE_M2}"
    if MIN_ROOMS and (l.rooms or 0) < MIN_ROOMS:
        return False, f"rooms {l.rooms} < {MIN_ROOMS}"
    return True, "ok"


# ---------------------------------------------------------------------------
# Scraping (Playwright)
# ---------------------------------------------------------------------------
EXTRACT_JS = r"""
() => {
  // Collect every visible text node on its own line, so the result does not
  // depend on whether the site lays fields out as blocks or inline spans.
  const lines = (el) => {
    const w = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
    const parts = [];
    while (w.nextNode()) {
      const t = w.currentNode.nodeValue.replace(/\s+/g, " ").trim();
      if (t) parts.push(t);
    }
    return parts.join("\n");
  };
  const out = [];
  const seen = new Set();
  for (const a of document.querySelectorAll('a[href*="/huur/woningen/"]')) {
    const text = lines(a);
    if (!text.includes("p/m")) continue;          // the info link, not the photo link
    const href = a.getAttribute("href");
    if (seen.has(href)) continue;
    seen.add(href);
    // climb to the card container: the first ancestor that also holds the photo link
    let card = a.parentElement;
    for (let i = 0; i < 6 && card; i++) {
      if (card.querySelectorAll(`a[href="${href}"]`).length > 1) break;
      card = card.parentElement;
    }
    out.push({ href, linkText: text, cardText: lines(card || a) });
  }
  const h = [...document.querySelectorAll("h1,h2,h3")].find(e => /properties found|woningen gevonden|resultaten/i.test(e.innerText));
  const total = h ? parseInt((h.innerText.match(/\d+/) || ["0"])[0], 10) : null;
  return { total, cards: out };
}
"""


async def fetch_page(page, n: int, verbose: bool) -> dict:
    url = LIST_URL if n == 1 else f"{LIST_URL}?page={n}"
    await page.goto(url, wait_until="domcontentloaded", timeout=45_000)
    try:
        await page.wait_for_selector('a[href*="/huur/woningen/"]:has-text("p/m")', timeout=30_000)
    except Exception:
        # maybe the page legitimately has zero results
        if verbose:
            print(f"  page {n}: no cards appeared", file=sys.stderr)
    await page.wait_for_timeout(800)  # let the list settle
    data = await page.evaluate(EXTRACT_JS)
    if verbose:
        print(f"  page {n}: {len(data['cards'])} cards (total reported: {data['total']})", file=sys.stderr)
    return data


async def scrape(verbose: bool = False, url_override: str | None = None) -> list[Listing]:
    from playwright.async_api import async_playwright

    global LIST_URL
    if url_override:
        LIST_URL = url_override

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        ctx = await browser.new_context(
            locale="en-GB",
            user_agent=("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"),
        )
        page = await ctx.new_page()
        if verbose:
            # handy for discovering the JSON API behind the page
            page.on("response", lambda r: print(f"    xhr {r.status} {r.url}", file=sys.stderr)
                    if r.request.resource_type in ("xhr", "fetch") else None)

        # Roofz lists "Available" first and "Under option" after it, so walk
        # the pages only until the first page that contains a non-Available
        # card. Everything after that is Under option, which we ignore.
        first = await fetch_page(page, 1, verbose)
        per_page = max(len(first["cards"]), 1)
        total = first["total"] or len(first["cards"])
        n_pages = min(max(math.ceil(total / per_page), 1), MAX_PAGES)

        def reached_non_available(cards) -> bool:
            return any(parse_card(c["href"], c["linkText"], c["cardText"]).status.lower() != "available"
                       for c in cards)

        raw = list(first["cards"])
        n = 1
        while n < n_pages and not reached_non_available(raw[-per_page:] if n > 1 else first["cards"]):
            n += 1
            await asyncio.sleep(random.uniform(1.0, 2.5))  # be polite
            raw += (await fetch_page(page, n, verbose))["cards"]
        if verbose:
            print(f"  stopped after page {n} of {n_pages} (reached Under option)", file=sys.stderr)
        await browser.close()

    listings: dict[str, Listing] = {}
    for c in raw:
        l = parse_card(c["href"], c["linkText"], c["cardText"])
        listings[l.slug] = l
    return list(listings.values())


# ---------------------------------------------------------------------------
# Notifications
# ---------------------------------------------------------------------------
def _post(url: str, data: bytes, headers: dict) -> None:
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=20) as r:
        r.read()


def notify(title: str, body: str, click_url: str | None = None, dry_run: bool = False) -> None:
    print(f"[notify] {title}\n{body}\n")
    if dry_run:
        return
    sent = False
    if NTFY_TOPIC:
        headers = {"Title": title.encode("utf-8").decode("latin-1", "ignore"),
                   "Tags": "house", "Priority": "high"}
        if click_url:
            headers["Click"] = click_url
        try:
            _post(f"{NTFY_SERVER.rstrip('/')}/{NTFY_TOPIC}", body.encode("utf-8"), headers)
            sent = True
        except Exception as e:
            print(f"ntfy failed: {e}", file=sys.stderr)
    if TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID:
        text = f"{title}\n{body}" + (f"\n{click_url}" if click_url else "")
        payload = urllib.parse.urlencode({"chat_id": TELEGRAM_CHAT_ID, "text": text,
                                          "disable_web_page_preview": "false"}).encode()
        try:
            _post(f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage", payload,
                  {"Content-Type": "application/x-www-form-urlencoded"})
            sent = True
        except Exception as e:
            print(f"telegram failed: {e}", file=sys.stderr)
    if not sent and not (NTFY_TOPIC or TELEGRAM_BOT_TOKEN):
        print("(no notification channel configured - set NTFY_TOPIC or TELEGRAM_* env vars)", file=sys.stderr)


# ---------------------------------------------------------------------------
# State + main loop
# ---------------------------------------------------------------------------
def load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text())
    except FileNotFoundError:
        return {"listings": {}, "last_error_alert": 0}


def save_state(state: dict) -> None:
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2, ensure_ascii=False))
    tmp.replace(STATE_FILE)


def run_once(args) -> int:
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    state = load_state()
    known: dict = state.setdefault("listings", {})

    try:
        listings = asyncio.run(scrape(verbose=args.verbose, url_override=args.url))
    except Exception as e:
        print(f"{now} scrape failed: {e!r}", file=sys.stderr)
        listings = []

    # Site down or layout changed -> alert at most once every 6 h
    if not listings:
        if time.time() - state.get("last_error_alert", 0) > 6 * 3600:
            notify("roofz monitor: 0 listings parsed",
                   "The site may be down or its layout changed. Check the script.", LIST_URL, args.dry_run)
            state["last_error_alert"] = time.time()
            save_state(state)
        return 1

    new_matches = []
    for l in listings:
        ok, why = matches(l)
        rec = known.get(l.slug)
        if rec is None:
            rec = known[l.slug] = {"first_seen": now, "notified": False}
        rec.update(status=l.status, rent=l.rent, city=l.city)  # no timestamp: keeps seen.json stable so git only commits real changes
        # notify once per listing, the first time it matches (incl. when an
        # "Under option" listing becomes "Available" again, or price drops)
        if ok and not rec["notified"]:
            new_matches.append(l)
            if not args.dry_run:
                rec["notified"] = True
                rec["notified_at"] = now

    available = [l for l in listings if l.status.lower() == "available"]
    if args.verbose:
        # Available only: matches first, then everything else by rent
        available.sort(key=lambda l: (not matches(l)[0], l.rent if l.rent is not None else 10**9))
        print(f"\n  {len(available)} Available listings:", file=sys.stderr)
        for l in available:
            ok, why = matches(l)
            print(f"  {'MATCH' if ok else '     '} {l.short()}  ({why})", file=sys.stderr)
        print("", file=sys.stderr)

    if args.baseline:
        print(f"{now} baseline: marked {len(new_matches)} current matches as seen, no alerts sent")
    elif new_matches:
        if len(new_matches) == 1:
            l = new_matches[0]
            notify(f"New Roofz: {l.address}, {l.city} €{l.rent}", l.short(), l.url, args.dry_run)
        else:
            body = "\n\n".join(f"{l.short()}\n{l.url}" for l in new_matches)
            notify(f"{len(new_matches)} new Roofz listings ≤ €{MAX_RENT}", body, LIST_URL, args.dry_run)

    save_state(state)
    print(f"{now} {len(available)} available, "
          f"{sum(matches(l)[0] for l in listings)} match filters, {len(new_matches)} new")
    return 0


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--loop", type=int, metavar="SECONDS",
                    help="keep running, checking every SECONDS (±20%% jitter)")
    ap.add_argument("--dry-run", action="store_true", help="don't send notifications or mark as notified")
    ap.add_argument("--baseline", action="store_true",
                    help="mark everything currently matching as seen without alerting (first run)")
    ap.add_argument("-v", "--verbose", action="store_true", help="print every listing + XHR URLs")
    ap.add_argument("--url", help=argparse.SUPPRESS)  # for testing against a local copy
    args = ap.parse_args()

    if not args.loop:
        sys.exit(run_once(args))
    while True:
        try:
            run_once(args)
        except Exception as e:  # never die in loop mode
            print(f"unexpected error: {e!r}", file=sys.stderr)
        args.baseline = False
        time.sleep(args.loop * random.uniform(0.8, 1.2))


if __name__ == "__main__":
    main()