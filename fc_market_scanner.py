"""
EA FC market scanner: finds price dips on special cards and posts them to a Discord webhook.

Alert types (one post per criterion; inside it cards are grouped by version: Icon, Hero, TOTW,
holo ...; each title names the period it compares against):
    📉 Dip Alert         · vs 6 h ago        OFF by default (FC_DIP6H_ALERTS=1): regular cards, down >=8% vs 6 h ago
    ⚡ Fast Drop          · vs prev. update   down 10%+ against the previous price update (~5-6 min), with a tier hint
    💎 Premium Dip        · vs 4-day sold     Icons/Heroes/pricey promo cards vs real sale prices
                                              (thin cards: vs 24 h median)
    💰 Your Card Spiked   · vs your buy price held cards (purchased.json) up 15%+
    🎯 Watchlist Buy/Sell · vs 24 h median    watched cards buy signal & sell when target hit
    👁 Watchlist Prices   · now               current price of every watched card
    🕒 Buy Windows        · next 24 h         cheapest and best-entry hours per card type, daily (FC_WINDOWS_POST_HOURS)
    📊 Market Index       · 24 h trend        whole-market index by segment, posted every 3 h (FC_INDEX_POST_HOURS)
    (🚀 Rise Alert and ⚡ Quick Spike exist but are off unless FC_SPIKE_ALERTS=1)

    fut.gg's data has no holo flag, so holo cards are labelled from holo_ids.json.
    Cards new to the list stay muted for FC_NEW_CARD_DAYS (4) days.

    pip install requests
    export DISCORD_WEBHOOK_URL="https://discord.com/api/webhooks/..."
    export FC_PLATFORM=pc            # pc (default) or ps
    export FC_NOTIFY_EACH_RUN=1      # post a short "scan ran" line to Discord each run (0 = off)

    python fc_market_scanner.py --once --runs 13 --run-gap 60   # one launch (GitHub Actions)
    python fc_market_scanner.py --dry-run          # print embeds instead of posting
    python fc_market_scanner.py --demo --dry-run   # fake data, to preview the output
    python fc_market_scanner.py --interval 60 --max-scans 10 --db test.db --dry-run

How it works
  1. Each scan reads current prices from fut.gg's static price files (skipped when the feed
     has not changed) and labels them using players.json (see setup.py / build_players.py).
  2. Prices are saved to SQLite; sales_model.py infers real sales from floor-price moves.
  3. Dips, crashes, premium dips and held-card spikes are judged against the
     periods above and posted as Discord embeds.
"""
import argparse
import collections
import json
import math
import os
import random
import re
import sqlite3
import statistics
import sys
import time
from dataclasses import dataclass

import requests

import sales_model as sm      # sale inference from floor moves + fixed listing durations


if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL", "")
NOTIFY_EACH_RUN = os.environ.get("FC_NOTIFY_EACH_RUN", "1") == "1"   # "scan ran" line in Discord
HERE = os.path.dirname(os.path.abspath(__file__))   # data files live next to the script
PLATFORMS = {"pc": ("🖥️ PC", "pc"), "ps": ("🎮 PS", "ps5")}   # name -> (label, fut.gg file key)
PLATFORM = os.environ.get("FC_PLATFORM", "pc").lower()
if PLATFORM not in PLATFORMS:
    raise SystemExit(f"FC_PLATFORM must be one of {list(PLATFORMS)}, got {PLATFORM!r}")
PLATFORM_LABEL, PRICE_KEY = PLATFORMS[PLATFORM]
DB_PATH = os.path.join(HERE, f"market_{PLATFORM}.db")      # separate history per platform
POLL_SECONDS = 15 * 60
COMPARE_HOURS = 6                # compare today's price with this many hours ago
HISTORY_HOURS = 24               # window for "usually" / price range / 24h high
MIN_SAMPLES = 12                 # snapshots needed before a card is judged

# ---- premium card settings (Icons, Heroes) ---------------------------------
# A card is premium if its fut.gg rarity name contains one of these words
# (case-insensitive). The real names are e.g. "Base Icon", "Debut International
# Icon" and "Base Hero", so exact-name matching would never match. "Base Hall of
# FUT" is not included; add "hall of fut" here if you want it.
PREMIUM_WORDS = ("icon", "hero")
# 24 h window: enough history without diluting recent price moves
PREMIUM_HISTORY_HOURS = 24
# A premium dip must be this deep vs the 24 h median to be worth alerting
PREMIUM_DIP_MIN_PCT = 8.0
# Liquidity gate: at least this many consecutive-snapshot price changes in 24 h
# (proxy for active trading – icons that don't move are untradeable at the dip)
PREMIUM_MIN_PRICE_CHANGES = 4
# Minimum snapshots required in the 24 h window for the liquidity check
PREMIUM_MIN_SNAPSHOTS_24H = 8

def parse_price(val: str | int | float | None) -> int | None:
    """Parse an integer or shorthand price string ('15k', '1.5M') into an int."""
    if val is None or val == "" or str(val).strip().lower() in ("none", "0", "unlimited"):
        return None
    if isinstance(val, (int, float)):
        return int(val)
    s = str(val).strip().lower().replace(",", "")
    if s.endswith("m"):
        return int(float(s[:-1]) * 1_000_000)
    if s.endswith("k"):
        return int(float(s[:-1]) * 1_000)
    return int(float(s))


# Price range for cards of interest (set via FC_MIN_PRICE / FC_MAX_PRICE or --min-price / --max-price)
# Cards outside this range are ignored for alerts. Supports e.g. "15k", "1.5M", 50000.
MIN_PRICE = parse_price(os.environ.get("FC_MIN_PRICE", 15_000))
MAX_PRICE = parse_price(os.environ.get("FC_MAX_PRICE", None))  # None = no upper bound

# ---- TOTW fodder filter ----------------------------------------------------
# TOTW cards below this price produce noisy min-price fluctuations → skip them
TOTW_MIN_PRICE = 15_000
# fut.gg's rarity name is "Team of the week" (lower-case w), so match loosely.

DIP_MIN_PCT = 8.0
# Liquidity gate: at least this many consecutive-snapshot price changes in 24 h
# (proxy for active trading – icons that don't move are untradeable at the dip)
PREMIUM_MIN_PRICE_CHANGES = 4
# Minimum snapshots required in the 24 h window for the liquidity check
PREMIUM_MIN_SNAPSHOTS_24H = 8

def parse_price(val: str | int | float | None) -> int | None:
    """Parse an integer or shorthand price string ('15k', '1.5M') into an int."""
    if val is None or val == "" or str(val).strip().lower() in ("none", "0", "unlimited"):
        return None
    if isinstance(val, (int, float)):
        return int(val)
    s = str(val).strip().lower().replace(",", "")
    if s.endswith("m"):
        return int(float(s[:-1]) * 1_000_000)
    if s.endswith("k"):
        return int(float(s[:-1]) * 1_000)
    return int(float(s))


# Price range for cards of interest (set via FC_MIN_PRICE / FC_MAX_PRICE or --min-price / --max-price)
# Cards outside this range are ignored for alerts. Supports e.g. "15k", "1.5M", 50000.
MIN_PRICE = parse_price(os.environ.get("FC_MIN_PRICE", 15_000))
MAX_PRICE = parse_price(os.environ.get("FC_MAX_PRICE", None))  # None = no upper bound

# ---- TOTW fodder filter ----------------------------------------------------
# TOTW cards below this price produce noisy min-price fluctuations → skip them
TOTW_MIN_PRICE = 15_000
# fut.gg's rarity name is "Team of the week" (lower-case w), so match loosely.

DIP_MIN_PCT = 8.0                # drop vs COMPARE_HOURS ago
SPIKE_MIN_PCT = 8.0              # jump vs COMPARE_HOURS ago
MAX_LINES = int(os.environ.get("FC_MAX_LINES", 16))   # per card-version group (0 = unlimited)

def _limit(items: list) -> list:
    """Limit the number of cards shown per embed/section, or return all if MAX_LINES <= 0."""
    return items[:MAX_LINES] if MAX_LINES > 0 else items

# ---- micro-spike / dip / crash (single scan-to-scan delta, ~15 min window) -
FLASH_SPIKE_PCT = 8.0            # jump between last two snapshots to count as micro-spike
FLASH_DIP_PCT = float(os.environ.get("FC_FLASH_DIP_PCT", "10"))   # fast drop vs the last 5 minutes (8-10% drops did not pay after tax)
FAST_MIN_NET = float(os.environ.get("FC_FAST_MIN_NET", "5"))   # selling at the 4-day sold median must net at least this % after the 5 % EA tax
FAST_LIQUID_N24 = int(os.environ.get("FC_FAST_LIQUID_N24", "10"))           # liquid card: this many sales/24 h skips the sold-median filter
FAST_LIQUID_MIN_NET = float(os.environ.get("FC_FAST_LIQUID_MIN_NET", "3"))   # liquid / volume cards: same, looser
FAST_VOLUME_DIP_PCT = float(os.environ.get("FC_FAST_VOLUME_DIP_PCT", "8"))  # drop % that is enough on a volume-list card


# The volume list is fully dynamic: a card qualifies when ALL hold (re-checked hourly)
VOL_MIN_N24 = int(os.environ.get("FC_VOLUME_MIN_N24", "60"))        # inferred sales in the last 24 h
VOL_MIN_N96 = int(os.environ.get("FC_VOLUME_MIN_N96", "40"))        # ... and in 96 h (not a one-day burst)
VOL_MIN_PRICE = 12_000                                              # floor price range worth trading
VOL_MAX_PRICE = int(os.environ.get("FC_VOLUME_MAX_PRICE", "160000"))
VOL_MAX_SIGMA = float(os.environ.get("FC_VOLUME_MAX_SIGMA", "10"))  # sale-price noise (%): the sold median must mean something
VOL_KEEP_H = 48                                                     # stays on the list this long after last qualifying
_VOL_AUTO: set[str] = set()


def refresh_volume_cards(db, cards, now: float) -> None:
    """Hourly: rebuild the automatic part of the volume list from the sales model."""
    global _VOL_AUTO
    last = get_meta(db, "vol_auto_ts")
    cache = json.loads(get_meta(db, "vol_auto") or "{}")
    if not last or now - float(last) >= 3600:
        for c in cards:
            if not VOL_MIN_PRICE <= c.price <= VOL_MAX_PRICE:
                continue
            st = sm.sale_stats(db, c.card_id, now, 96, 24)
            if st and st["n24"] >= VOL_MIN_N24 and st["n"] >= VOL_MIN_N96 and st["sigma_pct"] <= VOL_MAX_SIGMA:
                cache[c.card_id] = now
        cache = {k_: t for k_, t in cache.items() if now - t < VOL_KEEP_H * 3600}
        set_meta(db, "vol_auto", json.dumps(cache))
        set_meta(db, "vol_auto_ts", now)
    _VOL_AUTO = set(cache)


def load_volume_list() -> set[str]:
    """The volume list is fully automatic: whatever refresh_volume_cards last selected."""
    return set(_VOL_AUTO)

FAST_MIN_SALES = 8                                                          # sales in 4 days needed to know that median
DIP6H_ALERTS = os.environ.get("FC_DIP6H_ALERTS", "0") == "1"      # the 6 h dip alert is off by default
FLASH_MIN_PRICE = 10_000         # ignore cheap cards for flash alerts
FLASH_WINDOW_MIN = float(os.environ.get("FC_FLASH_WINDOW_MIN", "1"))   # reference = median price of the last N minutes

# ---- watchlist -------------------------------------------------------------
WATCHLIST_FILE = os.path.join(HERE, "watchlist.json")   # auto-loaded if it exists
EMPTY_MARKET: list = []   # known cards with nothing listed right now (price 0)
UNLISTED: list = []   # watchlist cards with no current listing (filled by fetch_market)


@dataclass
class Card:
    card_id: str
    name: str
    rating: int
    kind: str                    # "Hero", "Icon", "TOTW", ...
    price: int
    url: str = ""
    image_url: str = ""


# ----------------------------------------------------------- fut.gg source --
FUTGG_YEAR = "27"
R2 = f"https://r2.fut.gg/{FUTGG_YEAR}/"
FUTGG_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/133.0.0.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Origin": "https://www.fut.gg",
    "Referer": "https://www.fut.gg/",
    "Sec-Fetch-Dest": "empty",
    "Sec-Fetch-Mode": "cors",
    "Sec-Fetch-Site": "same-site",
    "sec-ch-ua": '"Not(A:Brand";v="99", "Google Chrome";v="133", "Chromium";v="133"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
}
# Player names/ratings/images. Save this by hand from your browser (Ctrl+S) at
#   https://www.fut.gg/api/fut/players/v2/27/?response_format=card-image
# That API is disallowed for bots in fut.gg's robots.txt, so the script reads
# your saved copy instead of calling it. Re-save it when new cards release.
PLAYERS_FILE = os.environ.get("FUTGG_PLAYERS_FILE", os.path.join(HERE, "players.json"))
# Optional: holo_ids.json = a JSON list of card (EA) ids to label as holographic,
# e.g. [162895, 50578336]. The id is the last number in the card's fut.gg URL
# (.../players/226362-louisa-necib/27-84112442/ -> 84112442). A holo card is
# tracked as its own card only if it has its own id; if it shares the id of the
# normal card there is just one price and it can only be labelled.
HOLO_FILE = os.environ.get("FC_HOLO_FILE", os.path.join(HERE, "holo_ids.json"))
MIN_TRACK_PRICE = 5_000          # ignore cheaper cards (keeps the DB small)
_cache: dict = {}
_session = None


def _get_session():
    global _session
    if _session is None:
        try:
            import importlib
            cffi_requests = importlib.import_module("curl_cffi.requests")
            _session = cffi_requests.Session(impersonate="chrome")
        except Exception:
            _session = requests.Session()
        _session.headers.update(FUTGG_HEADERS)
    return _session


def _get_json(url: str, retries: int = 3):
    s = _get_session()
    last_err = None
    for attempt in range(retries):
        try:
            r = s.get(url, timeout=30)
            if r.status_code == 200:
                return r.json()
            r.raise_for_status()
        except Exception as e:
            last_err = e
            if attempt < retries - 1:
                time.sleep(1.5 * (attempt + 1))
    if last_err is not None:
        raise last_err
    raise RuntimeError(f"Failed to fetch {url}")


def _r2(name: str, manifest: dict):
    return _get_json(f"{R2}{name}.v1.{manifest[name]}.json")


def _load_players() -> dict[int, dict]:
    if "players" not in _cache:
        if not os.path.exists(PLAYERS_FILE):
            raise SystemExit(f"Save the fut.gg player list as {PLAYERS_FILE} "
                             "(see comments above PLAYERS_FILE).")
        with open(PLAYERS_FILE, encoding="utf-8") as f:
            raw = json.load(f)
        rows = raw["data"] if isinstance(raw, dict) else raw
        _cache["players"] = {row["eaId"]: row for row in rows}
        print(f"[info] loaded {len(_cache['players'])} players from {PLAYERS_FILE}")
    return _cache["players"]


def _load_holo(players: dict) -> set[int]:
    if "holo" not in _cache:
        ids: set[int] = set()
        if os.path.exists(HOLO_FILE):
            with open(HOLO_FILE, encoding="utf-8") as f:
                ids = {int(i) for i in json.load(f)}
            missing = sorted(i for i in ids if i not in players)
            print(f"[info] {len(ids)} holo id(s) loaded from {HOLO_FILE}")
            if missing:
                print(f"[warn] holo ids not in players.json (add their pages): {missing}")
        _cache["holo"] = ids
    return _cache["holo"]


def _load_ids(manifest: dict, players: dict) -> list[int]:
    """Price index = first id + gaps between sorted ids (delta encoding)."""
    h = manifest["player-prices-index"]
    if _cache.get("ids_hash") != h:
        idx = _r2("player-prices-index", manifest)
        ids = [idx["id0"]]
        for gap in idx["d"]:
            ids.append(ids[-1] + gap)
        found = sum(i in players for i in ids)
        if players and found < 0.8 * len(players):     # decoding sanity check
            raise RuntimeError(
                f"Only {found}/{len(players)} players matched the price index "
                "- the file format may have changed.")
        _cache["ids_hash"], _cache["ids"] = h, ids
    return _cache["ids"]


def fetch_market(watchlist: set[str] | None = None, last_hash: str | None = None):
    """Current prices for tracked cards, from fut.gg's static price files."""
    manifest = _get_json(R2 + "manifest.json")      # maps names -> current hashes
    _cache["dyn_hash"] = manifest.get(f"player-prices-{PRICE_KEY}-dyn")
    if last_hash and _cache["dyn_hash"] == last_hash:
        return None                                  # fut.gg has not published new prices
    players = _load_players()
    ids = _load_ids(manifest, players)
    holo = _load_holo(players)
    prices = _r2(f"player-prices-{PRICE_KEY}-dyn", manifest)["p"]
    if len(prices) != len(ids):
        raise RuntimeError(f"{len(prices)} prices vs {len(ids)} ids - files out of sync")
    cards = []
    UNLISTED.clear()
    EMPTY_MARKET.clear()
    watch = watchlist or set()
    for ea_id, price in zip(ids, prices):
        meta = players.get(ea_id)
        if meta is None:
            continue                                 # unknown card
        watched = str(ea_id) in watch
        if price <= 0:
            EMPTY_MARKET.append(Card(str(ea_id), meta["commonName"], meta["overall"],
                                     meta["rarityName"] + (" 🃏 Holo" if ea_id in holo else ""),
                                     0, "", ""))     # nothing listed: lets the sales model see listings vanish
        if price < MIN_TRACK_PRICE and not watched:
            continue                                 # no price or cheap
        kind = meta["rarityName"] + (" 🃏 Holo" if ea_id in holo else "")
        card = Card(str(ea_id), meta["commonName"], meta["overall"], kind, price,
                    "https://www.fut.gg" + meta["url"], meta["cardImageUrl"])
        if price <= 0:
            UNLISTED.append(card)                    # watched but nothing on the market
        else:
            cards.append(card)
    return cards


# ---------------------------------------------------------------- storage --
def open_db(path: str) -> sqlite3.Connection:
    db = sqlite3.connect(path)
    db.execute("create table if not exists prices(card_id text, ts real, price int)")
    db.execute("create index if not exists ix on prices(card_id, ts)")
    db.execute("create table if not exists prices_hourly(card_id text, hour_ts real, price int, "
               "primary key(card_id, hour_ts))")
    db.execute("create table if not exists outcomes(id integer primary key autoincrement, "
               "card_id text, kind text, ts real, price int, depth real, mkt real, "
               "g text, band text, dbin text, dtype text, "
               "r1 real, r3 real, r6 real, done int default 0)")
    if "slot" not in {r[1] for r in db.execute("pragma table_info(outcomes)")}:
        db.execute("alter table outcomes add column slot text")
    db.execute("create table if not exists prices_daily(card_id text, day integer, open int, high int, "
               "low int, med int, close int, hours integer, moves integer, primary key(card_id, day))")
    db.execute("create table if not exists dip_events(id integer primary key autoincrement, card_id text, "
               "ts real, price int, usual int, dip real, mkt real, typ text, seg text, band text, "
               "persist int, fair int, sale_near int, wd int, hr int, x3 real, x6 real, x12 real)")
    db.execute("create index if not exists dx on dip_events(card_id, ts)")
    have = {r[1] for r in db.execute("pragma table_info(dip_events)")}
    for col in ("xm15", "xm60", "best3", "d6"):             # quick-flip outcomes, and the 6 h-ago dip %, added later
        if col not in have:
            db.execute(f"alter table dip_events add column {col} real")
    for col, typ in (("verdict", "text"), ("v_h", "text"), ("v_n", "integer"), ("v_mean", "real"),
                     ("v_lb", "real"), ("v_win", "real"), ("v_lvl", "integer")):   # shadow scorer verdict
        if col not in have:
            db.execute(f"alter table dip_events add column {col} {typ}")
    db.execute("create table if not exists index_ret(seg text, hour_ts integer, ret real, n integer, "
               "primary key(seg, hour_ts))")                    # permanent hourly index returns
    db.execute("create index if not exists ox on outcomes(card_id, ts)")
    sm.init(db)
    db.execute("create table if not exists meta(k text primary key, v text)")
    db.execute("create table if not exists seen(card_id text primary key, first_ts real)")
    db.execute("create table if not exists watch_auto(card_id text primary key, added_ts real)")
    db.execute("create table if not exists watch_positions(card_id text primary key, buy_price int, "
               "target_price int, buy_ts real, est_hours real)")
    if "est_hours" not in {r[1] for r in db.execute("pragma table_info(watch_positions)")}:
        db.execute("alter table watch_positions add column est_hours real")
    if "warned" not in {r[1] for r in db.execute("pragma table_info(watch_positions)")}:
        db.execute("alter table watch_positions add column warned int default 0")
    db.execute("create table if not exists alerts(card_id text, kind text, ts real, price int)")
    db.execute("create table if not exists held(card_id text primary key, price int, target int, ts real)")
    for col, typ in (("ctx", "text"), ("note", "text")):
        if col not in {r[1] for r in db.execute("pragma table_info(held)")}:
            db.execute(f"alter table held add column {col} {typ}")
    db.execute("create table if not exists regime(hour_ts integer primary key, mode text, med6 real, med24 real, "
               "share_down real, n integer)")
    db.execute("create table if not exists posts(msg_id text primary key, card_id text, price int, ts real, kind text, "
               "drop_pct real, under real, outcome text, seen_ts real)")
    db.execute("create table if not exists weekly_calls(week text, card_id text, buy_ts real, buy_price int, norm_pct real, "
               "norm int, thu_ts real, thu_price int, fri_ts real, fri_price int, primary key(week, card_id))")
    db.execute("create table if not exists market_state(hour_ts integer primary key, ts real, ch1 real, ch3 real, ch6 real, "
               "ch12 real, ch24 real, down6 real, down24 real, up24 real, n int, new_cards int, sales24 int, lvl real, extra text)")
    db.execute("create table if not exists market_pred(hour_ts integer, h int, med real, p_up real, n int, key text, "
               "actual real, primary key(hour_ts, h))")
    db.execute("create table if not exists calls(id integer primary key autoincrement, ts real, card_id text, price int, "
               "buy_cap int, target int, stretch int, hold_h real, exp_net real, win real, n int, key text, "
               "r_net real, hit int, done int default 0)")
    db.execute("create table if not exists shadow_alerts(id integer primary key autoincrement, ts real, card_id text, "
               "kind text, grp text, price int, drop_pct real, under real, mode text, l1 int, l2 int, would_pass int, "
               "reason text, x1 real, x3 real)")
    db.execute("create table if not exists gate(key text primary key, on_ int, med real, n int, ts real)")
    db.execute("create table if not exists trades(id integer primary key autoincrement, card_id text, buy_price int, "
               "buy_ts real, sell_price int, sell_ts real, net real, profit int, hold_h real, ctx text, note text)")
    for tbl in ("dip_events", "shadow_alerts"):                   # alive: 1 = the dip listing was still there at the next update
        if "alive" not in {r[1] for r in db.execute(f"pragma table_info({tbl})")}:
            db.execute(f"alter table {tbl} add column alive int")
    return db


# ---- new-card filter ---------------------------------------------------------
# Freshly released cards crash/swing wildly in their first days, which floods the
# alerts. A card counts as "new" for NEW_CARD_DAYS after it first shows up in
# players.json. The first run on an empty DB treats every existing card as old.
NEW_CARD_DAYS = float(os.environ.get("FC_NEW_CARD_DAYS", "4"))
# Safety valve: if more than this many ids appear at once it is a bulk update of
# players.json (re-running setup, adding holos), not a promo drop - treat them as old.
NEW_CARD_MAX_BATCH = int(os.environ.get("FC_NEW_CARD_MAX_BATCH", "120"))


def register_cards(db, ids, now: float) -> None:
    """Record when each card id was first seen in the player list."""
    empty = db.execute("select 1 from seen limit 1").fetchone() is None
    known = {r[0] for r in db.execute("select card_id from seen")}
    fresh = [str(i) for i in ids if str(i) not in known]
    bulk = len(fresh) > NEW_CARD_MAX_BATCH
    ts = 0.0 if (empty or bulk) else now
    if fresh:
        db.executemany("insert into seen values (?,?)", [(i, ts) for i in fresh])
        db.commit()
        if bulk and not empty:
            print(f"[info] {len(fresh)} new ids at once (> {NEW_CARD_MAX_BATCH}): "
                  "treated as a bulk update, not muted")
        elif not empty:
            print(f"[info] {len(fresh)} new card id(s) registered; muted for {NEW_CARD_DAYS:g} days")


def new_card_ids(db, now: float) -> set[str]:
    if NEW_CARD_DAYS <= 0:
        return set()
    return {r[0] for r in db.execute(
        "select card_id from seen where first_ts > ?", (now - NEW_CARD_DAYS * 86400,))}


# Dips: a card stays quiet this long after an alert unless it falls further.
DIP_COOLDOWN_MIN = float(os.environ.get("FC_DIP_COOLDOWN_MIN", "15"))
DIP_REALERT_PCT = 3.0            # ...or its price drops this much below the last alert


# Dip cooldown by behaviour type: busy cards can re-alert soon, quiet ones (and unclassified) wait longer.
DIP_COOLDOWN_BY_TYPE = {
    "Active": float(os.environ.get("FC_DIP_COOLDOWN_ACTIVE", "5")),
    "Mixed": float(os.environ.get("FC_DIP_COOLDOWN_MIXED", "10")),
    "Quiet": float(os.environ.get("FC_DIP_COOLDOWN_QUIET", str(DIP_COOLDOWN_MIN))),
}


def dip_cooldown_min(types: dict, card_id: str) -> float:
    return DIP_COOLDOWN_BY_TYPE.get(types.get(card_id), DIP_COOLDOWN_MIN)


# Premium-list and watched cards have no cooldown: they post again whenever the price has moved
# at least REPEAT_MOVE_PCT since the last post (up or down), or after REPEAT_SAME_MIN minutes if not.
REPEAT_MOVE_PCT = 1.0
REPEAT_SAME_MIN = 30


def repeat_blocked(db, card_id: str, kind: str, price: float, now: float) -> bool:
    row = db.execute("select price from alerts where card_id=? and kind=? and ts>=? order by ts desc limit 1",
                     (card_id, kind, now - REPEAT_SAME_MIN * 60)).fetchone()
    return bool(row and row[0] > 0 and abs(price / row[0] - 1) * 100 < REPEAT_MOVE_PCT)


WATCH_SELL = os.environ.get("FC_WATCH_SELL", "0") == "1"      # 🎯 Watchlist Sell: off, your logged buys drive Your Card · Sell Now
QUIET_HOURS = float(os.environ.get("FC_QUIET_HOURS", "6"))        # a card you hold / watch posts once, then waits this long...
QUIET_MOVE_PCT = float(os.environ.get("FC_QUIET_MOVE_PCT", "5"))  # ...unless its price moved this much since the last post


# ---- card-level falling-knife guard ------------------------------------------
# A card that is already sliding (e.g. a promo card losing 70 % in a day) keeps "dipping under its 4-day sold price" at
# every step, so each step fires an alert. If the card was already down KNIFE_DROP % from its 6 h high half an hour ago and
# its price has not gone flat since, the alert goes to the 🔹 low-confidence list instead. A fresh sudden drop on a
# card that was steady (the case the drop alerts are for) is not affected. 0 = off.
KNIFE_DROP = float(os.environ.get("FC_KNIFE_DROP", "25"))
KNIFE_FLAT = float(os.environ.get("FC_KNIFE_FLAT", "3"))      # % range over the previous hour that counts as flat again


def falling_knife(db, card_id: str, now: float) -> str:
    """Reason text if the card is in a slide (see above), else ''."""
    if not KNIFE_DROP:
        return ""
    rows = db.execute("select ts, price from prices where card_id=? and ts>=? order by ts", (card_id, now - 6 * 3600)).fetchall()
    if len(rows) < 6:
        return ""
    before = [(t, p) for t, p in rows if t <= now - 1800]
    if len(before) < 4:
        return ""
    hi = max(p for _, p in rows)
    p_before = before[-1][1]
    fall = (p_before / hi - 1) * 100
    if fall > -KNIFE_DROP:
        return ""
    hour = [p for t, p in before if t >= now - 5400]
    if len(hour) >= 3 and (max(hour) / min(hour) - 1) * 100 <= KNIFE_FLAT:
        return ""                                      # flat for the hour before: the slide has stopped
    return f"falling knife: already {fall:.0f}% from its 6 h high and still moving, no flat hour yet"



def quiet_blocked(db, card_id: str, kind: str, price: float, now: float) -> bool:
    """Per-card cooldown for owned / watchlist posts: no repeat inside QUIET_HOURS unless the price moved QUIET_MOVE_PCT."""
    row = db.execute("select price from alerts where card_id=? and kind=? and ts>=? order by ts desc limit 1",
                     (card_id, kind, now - QUIET_HOURS * 3600)).fetchone()
    return bool(row and row[0] > 0 and abs(price / row[0] - 1) * 100 < QUIET_MOVE_PCT)


def fresh_dips(db, items, now: float, kind: str):
    out = []
    try:
        types = _behaviour_cached(db, now)
    except Exception:
        types = {}
    for item in items:
        c = item[0]
        if kind == "prem":                        # premium list: no cooldown, only a price-change filter
            if repeat_blocked(db, c.card_id, kind, c.price, now):
                continue
            out.append(item)
            db.execute("insert into alerts values (?,?,?,?)", (c.card_id, kind, now, c.price))
            continue
        row = db.execute(
            "select price from alerts where card_id=? and kind=? and ts>=? "
            "order by ts desc limit 1",
            (c.card_id, kind, now - dip_cooldown_min(types, c.card_id) * 60)).fetchone()
        if row and c.price > row[0] * (1 - DIP_REALERT_PCT / 100):
            continue                              # same dip, already posted
        out.append(item)
        db.execute("insert into alerts values (?,?,?,?)", (c.card_id, kind, now, c.price))
    db.commit()
    return out


# A card already alerted as a spike stays quiet this long unless it rises further.
SPIKE_COOLDOWN_HOURS = float(os.environ.get("FC_SPIKE_COOLDOWN_HOURS", "6"))
SPIKE_REALERT_PCT = 5.0          # ...or climbs this much above the price last alerted


EA_TAX = 0.05
# Standalone spike alerts are off by default (set FC_SPIKE_ALERTS=1 to bring back).
SPIKE_ALERTS = os.environ.get("FC_SPIKE_ALERTS", "0") == "1"


# ---- auto-watchlist: liquid cards whose dips have paid back ------------------------------
# Every AUTO_REFRESH_H hours the last AUTO_LOOKBACK_DAYS of hourly prices are replayed for each
# liquid card: buy when the hourly price is AUTO_DIP_PCT below its trailing 24 h median (at most one
# buy per 6 h), sell 3, 6, 12 or 24 hours later, net of the 5% tax and the exit haircut.
# Cards whose dips pay (average above AUTO_MIN_MEAN %, wins in at least AUTO_MIN_WIN) at two or more holds
# are watched. New cards are left out (their prices are still finding a level).
AUTO_DIP_PCT = 6.0
AUTO_HOLDS = (3, 6, 12, 24)      # hold times tested, in hours
AUTO_MIN_HOLDS = 2               # a card must pay at this many of them (no single hold decides)
AUTO_GAP_H = 6                   # at most one replayed buy per card per this many hours
AUTO_MIN_EVENTS = int(os.environ.get("FC_AUTO_MIN_EVENTS", "3"))
AUTO_MIN_MEAN = 2.0
AUTO_MIN_WIN = 0.55
AUTO_MIN_SALES = 30              # inferred sales in 4 days (liquidity)
AUTO_MIN_PRICE = 30_000
AUTO_MAX = int(os.environ.get("FC_AUTO_MAX", "20"))
AUTO_LOOKBACK_DAYS = 7
AUTO_REFRESH_H = 6
AUTO_WATCH_DAYS = 3              # stay watched this long after last qualifying (avoids flicker)


def dip_replay(series: dict, thr_pct: float = AUTO_DIP_PCT, hold_h: int = 6) -> list[float]:
    """Net % (after tax and haircut) of each replayed dip-buy in one card's hourly price series."""
    out, last_h = [], -10 ** 9
    for h in sorted(series):
        if h - last_h < AUTO_GAP_H or series[h] < AUTO_MIN_PRICE:
            continue
        win = [series[x] for x in range(h - 24, h) if x in series]
        if len(win) < 12 or series[h] > statistics.median(win) * (1 - thr_pct / 100):
            continue
        if (h + hold_h) in series:
            out.append((series[h + hold_h] * (1 - EA_TAX) / series[h] - 1) * 100 - EXIT_HAIRCUT_PCT)
            last_h = h
    return out


def auto_watch_update(db, cards, now: float, skip: set | None = None) -> None:
    """Refresh the auto-watchlist (see above). Runs at most every AUTO_REFRESH_H hours."""
    last = get_meta(db, "auto_watch_ts")
    if not get_meta(db, "auto_watch_reset_v2"):          # one-time clean start: drop the round-trip list
        db.execute("delete from watch_auto")
        set_meta(db, "auto_watch_reset_v2", now)
        last = None
    if not get_meta(db, "auto_seed_v3"):                 # one-time: the starting list gets a grace period
        try:
            seed = json.load(open(os.path.join(HERE, "watch_seed.json")))
        except (OSError, ValueError):
            seed = []
        for cid in seed:
            db.execute("insert or replace into watch_auto values (?,?)", (str(cid), now))
        set_meta(db, "auto_seed_v3", now)
        last = None
    if last and now - float(last) < AUTO_REFRESH_H * 3600 - 120:
        return
    skip = skip or set()
    sales = dict(db.execute("select card_id, count(*) from sales_inferred where kind='sale' and ts>=? "
                            "group by card_id", (now - 96 * 3600,)))
    px = _hourly_px(db, now - AUTO_LOOKBACK_DAYS * 86400)
    picks = []
    for c in cards:
        if c.card_id in skip or c.price < AUTO_MIN_PRICE or sales.get(c.card_id, 0) < AUTO_MIN_SALES:
            continue
        ok = []
        for hold in AUTO_HOLDS:
            ev = dip_replay(px.get(c.card_id, {}), AUTO_DIP_PCT, hold)
            if len(ev) >= AUTO_MIN_EVENTS:
                mean, win = statistics.mean(ev), sum(1 for x in ev if x > 0) / len(ev)
                if mean > AUTO_MIN_MEAN and win >= AUTO_MIN_WIN:
                    ok.append((hold, len(ev), mean, win))
        if len(ok) >= AUTO_MIN_HOLDS:
            top = max(ok, key=lambda r: r[2] * r[3])
            picks.append((top[2] * top[3] * len(ok), c, top[1], top[2], top[3], top[0], len(ok)))
    picks.sort(key=lambda r: -r[0])
    for _, c, n, mean, win, hold, holds in picks[:AUTO_MAX]:
        db.execute("insert or replace into watch_auto values (?,?)", (c.card_id, now))
        print(f"[info] auto-watch: {c.name} ({holds} holds pay; best {hold}h: {n} dips, avg net {mean:+.1f}%, {win * 100:.0f}% won)")
    db.execute("delete from watch_auto where added_ts < ?", (now - AUTO_WATCH_DAYS * 86400,))
    set_meta(db, "auto_watch_ts", now)
    db.commit()


def auto_watch_ids(db, now: float) -> set[str]:
    return {r[0] for r in db.execute(
        "select card_id from watch_auto where added_ts>=?", (now - AUTO_WATCH_DAYS * 86400,))}


WATCH_BUY_MIN_NET = 4.0          # a watched card signals a buy when selling at fair value nets this much
WATCH_REASSESS_HOURS = float(os.environ.get("FC_WATCH_REASSESS_HOURS", "36"))   # target not reached by now: one reassess note
WATCH_POSITION_EXPIRE_HOURS = float(os.environ.get("FC_WATCH_EXPIRE_HOURS", "72"))


def target_line(price: float, fair: float, ref: str) -> str:
    """Where to list it: fair value, the net after the 5% EA tax, and the price that breaks even."""
    net = (fair * (1 - EA_TAX) / price - 1) * 100
    return (f"🎯 sell **{k(fair)}** ({ref}) · net {net:+.1f}% after tax · "
            f"break-even {k(price / (1 - EA_TAX))}")


def sell_target(db, card: Card, now: float, usual: float | None):
    """(fair value, label, net %) for a card: its 4-day sold median, else its 24 h median."""
    st = sm.sale_stats(db, card.card_id, now, PREMIUM_SALE_WINDOW_H, PREMIUM_HALFLIFE_H)
    if st and st["n"] >= 4:
        fair, ref = st["fair"], f"{PREMIUM_SALE_WINDOW_H // 24}-day sold"
    elif usual:
        fair, ref = usual, f"{PREMIUM_HISTORY_HOURS} h median"
    else:
        return None
    return fair, ref, (fair * (1 - EA_TAX) / card.price - 1) * 100


def estimate_sell_hours(db, card: Card, target_price: float, now: float) -> float:
    """Estimate how many hours it will take for a dipped card to reach target_price.

    Uses:
    1. Historical recovery time of past dips for this card in the last 7 days.
    2. Inferred sales velocity from the sales model (sales/hour to absorb floor listings).
    3. Default fallback of AUTO_GAP_H (6 hours).
    """
    try:
        since = now - AUTO_LOOKBACK_DAYS * 86400
        rows = db.execute(
            "select hour_ts, price from prices_hourly where card_id=? and hour_ts>=? order by hour_ts",
            (card.card_id, since)
        ).fetchall()
        if not rows:
            rows = db.execute(
                "select ts, price from prices where card_id=? and ts>=? order by ts",
                (card.card_id, since)
            ).fetchall()
        if len(rows) >= 6:
            recoveries = []
            dip_start = None
            for ts, price in rows:
                if dip_start is None:
                    if price <= target_price * (1 - AUTO_DIP_PCT / 100):
                        dip_start = ts
                else:
                    if price >= target_price:
                        recoveries.append((ts - dip_start) / 3600)
                        dip_start = None
            if recoveries:
                med_rec = statistics.median(recoveries)
                if med_rec > 0:
                    return float(round(max(1.0, min(24.0, med_rec)), 1))
    except Exception:
        pass

    try:
        st = sm.sale_stats(db, card.card_id, now, PREMIUM_SALE_WINDOW_H, PREMIUM_HALFLIFE_H)
        if st and st.get("n24", 0) >= 4:
            rate = st["n24"] / 24.0
            if rate > 0:
                est = 2.5 / rate
                return float(round(max(1.0, min(24.0, est)), 1))
    except Exception:
        pass

    return float(AUTO_GAP_H)


def watch_dip(db, card: Card, now: float):
    """Buy-signal rule for a watched card.

    Alerts only when the card is AUTO_DIP_PCT (6%) below its 24 h median AND
    selling at fair value (4-day sold or 24 h median) would net at least
    WATCH_BUY_MIN_NET (4%) after the 5% EA tax.  The watchlist has its own
    criterion — it does not reuse the 6 h / premium / flash dip rules.
    """
    ws = card_stats(db, card, now)
    usual = ws["usual"] if ws else None
    if not usual:
        return None
    tgt = sell_target(db, card, now, usual)
    if not tgt or card.price > usual * (1 - AUTO_DIP_PCT / 100) or tgt[2] < WATCH_BUY_MIN_NET:
        return None
    pct = (card.price - usual) / usual * 100
    kind = "watch"
    if quiet_blocked(db, card.card_id, kind, card.price, now):
        return None
    est_h = estimate_sell_hours(db, card, tgt[0], now)
    est_ts = now + est_h * 3600
    db.execute("insert into alerts values (?,?,?,?)", (card.card_id, kind, now, card.price))
    if WATCH_SELL:                    # make-believe position that later fires a Watchlist Sell
        db.execute(
            "insert or replace into watch_positions(card_id, buy_price, target_price, buy_ts, est_hours) "
            "values (?,?,?,?,?)",
            (card.card_id, card.price, int(tgt[0]), now, est_h)
        )
    db.commit()
    return {"pct": pct, "why": f"vs {k(usual)} **{PREMIUM_HISTORY_HOURS} h median**", "ref": usual,
            "extra": f" · net {tgt[2]:+.1f}% at fair value",
            "icon": "🎯",
            "target": target_line(card.price, tgt[0], tgt[1]),
            "est_hours": est_h,
            "est_ts": est_ts,
            "sold": None}


def watch_sell(db, card: Card, now: float):
    """Sell-signal rule for a watched card with an active buy position.

    Fires when the card's price reaches or exceeds the target fair value established
    at buy time, completing the trading cycle.
    """
    row = db.execute(
        "select buy_price, target_price, buy_ts, est_hours, warned from watch_positions where card_id=?",
        (card.card_id,)
    ).fetchone()
    if not row:
        return None
    buy_price, target_price, buy_ts, est_hours, warned = row
    if card.price < target_price:
        held = (now - buy_ts) / 3600
        if held < WATCH_REASSESS_HOURS or warned:
            return None
        # target not reached in time: one reassess note, the position stays open until it expires
        db.execute("update watch_positions set warned=1 where card_id=?", (card.card_id,))
        db.commit()
        return {"stale": True, "buy_price": buy_price, "target_price": target_price,
                "net": (card.price * (1 - EA_TAX) - buy_price) / buy_price * 100,
                "held_h": held, "buy_ts": buy_ts, "est_hours": est_hours or 0.0}

    net = (card.price * (1 - EA_TAX) - buy_price) / buy_price * 100
    gross = (card.price - buy_price) / buy_price * 100
    held_h = max(0.1, (now - buy_ts) / 3600)

    db.execute("delete from watch_positions where card_id=?", (card.card_id,))
    db.execute("insert into alerts values (?,?,?,?)", (card.card_id, "watch_sell", now, card.price))
    db.commit()

    return {
        "buy_price": buy_price,
        "target_price": target_price,
        "net": net,
        "gross": gross,
        "held_h": held_h,
        "buy_ts": buy_ts,
        "est_hours": est_hours or 0.0,
    }


def build_watch_dips(items, auto: set[str]) -> list[dict]:
    items = _limit(sorted(items, key=lambda i: (i[0].card_id in auto, i[1]["pct"])))   # your own picks first
    if not items:
        return []
    lines = [f"🎯 **{AUTO_DIP_PCT:.0f}%+** below 24 h median · fair value nets **{WATCH_BUY_MIN_NET:.0f}%+** after tax", ""]
    for c, d in items:
        tag = " 🔁" if c.card_id in auto else " ⭐"
        lines.append(f"### {k(c.price)} · {c.name} · {c.kind}{tag}")
        lines.append(f"{d.get('icon', '🎯')} `{d['pct']:+.1f}%` · {d['why']}{d.get('extra', '')}{open_link(c)}")
        if d.get("target"):
            lines.append(f"↳ {d['target']}")
        lines.append(facts_line(c))
        if d.get("est_ts"):
            eh = d["est_hours"]
            eh_str = f"{eh:.1f}h" if eh % 1 != 0 else f"{int(eh)}h"
            lines.append(f"↳ ⏱ est. sell <t:{int(d['est_ts'])}:t> (~{eh_str}, <t:{int(d['est_ts'])}:R>)")
        lines.append(name_block(c))
    lines += ["", "⭐ = on your watchlist · 🔁 = auto-watched"]
    e = {"title": f"🎯 Watchlist Buy Signal · {PLATFORM_LABEL}",
         "description": "\n".join(lines), "color": 0x9B59B6,
         "footer": {"text": f"Buy signal: {AUTO_DIP_PCT:.0f}%+ under 24 h median · "
                             f"fair value nets {WATCH_BUY_MIN_NET:.0f}%+ after 5% EA tax"}}
    if items[0][0].image_url:
        e["thumbnail"] = {"url": items[0][0].image_url}
    return [e]


def build_watch_sells(items, auto: set[str]) -> list[dict]:
    items = _limit(sorted(items, key=lambda i: (bool(i[1].get("stale")), i[0].card_id in auto, -i[1]["net"])))
    if not items:
        return []
    lines = ["🎯 **Target reached** · time to list and take profit  ·  ⏰ **Target not reached** · reassess", ""]
    for c, d in items:
        tag = " 🔁" if c.card_id in auto else " ⭐"
        lines.append(f"### {k(c.price)} · {c.name} · {c.kind}{tag}")
        if d.get("stale"):
            lines.append(f"⏰ `{d['net']:+.1f}%` net after tax if sold now · target **{k(d['target_price'])}** "
                         f"not reached in {int(round(d['held_h']))}h{open_link(c)}")
            lines.append(f"↳ bought at **{k(d['buy_price'])}** <t:{int(d['buy_ts'])}:R> · "
                         "consider exiting or lowering the target")
            continue
        lines.append(f"💰 `{d['net']:+.1f}%` net after tax · target **{k(d['target_price'])}** reached!{open_link(c)}")
        held_h = d["held_h"]
        held_str = f"{held_h:.1f}h" if held_h < 10 else f"{int(round(held_h))}h"
        est_str = f"~{int(round(d['est_hours']))}h" if d.get("est_hours") else ""
        timing = f"held ~{held_str}" + (f" (est. was {est_str})" if est_str else "")
        lines.append(f"↳ bought at **{k(d['buy_price'])}** <t:{int(d['buy_ts'])}:R> · {timing}")
    lines += ["", "⭐ = on your watchlist · 🔁 = auto-watched"]
    e = {"title": f"🎯 Watchlist Sell · {PLATFORM_LABEL}",
         "description": "\n".join(lines), "color": 0x2ECC71,
         "footer": {"text": "Watchlist cycle complete · net profit after 5% EA tax · target reached"}}
    if items[0][0].image_url:
        e["thumbnail"] = {"url": items[0][0].image_url}
    return [e]


def fresh_spikes(db, items, now: float, kind: str):
    """Keep only spike items not already alerted recently; record the kept ones."""
    out = []
    for item in items:
        c = item[0]
        row = db.execute(
            "select price from alerts where card_id=? and kind=? and ts>=? "
            "order by ts desc limit 1",
            (c.card_id, kind, now - SPIKE_COOLDOWN_HOURS * 3600)).fetchone()
        if row and c.price < row[0] * (1 + SPIKE_REALERT_PCT / 100):
            continue                              # same spike, already posted
        out.append(item)
        db.execute("insert into alerts values (?,?,?,?)", (c.card_id, kind, now, c.price))
    db.execute("delete from alerts where ts < ?", (now - 8 * 86400,))
    db.commit()
    return out


def get_meta(db, key: str):
    row = db.execute("select v from meta where k=?", (key,)).fetchone()
    return row[0] if row else None


def set_meta(db, key: str, value) -> None:
    db.execute("insert or replace into meta values (?,?)", (key, str(value)))
    db.commit()


def save_snapshot(db, cards: list[Card], now: float) -> None:
    db.executemany("insert into prices values (?,?,?)",
                   [(c.card_id, now, c.price) for c in cards])
    compact_history(db, now)
    db.commit()


# Raw snapshots are kept RAW_HOURS; older data is squeezed into one median per card per hour
# and kept HOURLY_KEEP_DAYS (4 weeks); older hours are rolled up into one row per card per day
# (prices_daily) that is kept HISTORY_DAYS (8 weeks). The hourly market index per segment and per
# behaviour type (index_ret), the daily sales summaries and the dip-event ledger also keep 8 weeks.
RAW_HOURS = max(HISTORY_HOURS, PREMIUM_HISTORY_HOURS) + 2
HISTORY_DAYS = 56                # one history length (8 weeks) for every long-term table
HOURLY_KEEP_DAYS = 28            # per-card hourly prices (Active/Mixed); older hours roll up to daily rows
QUIET_HOURLY_KEEP_DAYS = 0       # Quiet cards barely move: hourly rows only for the current day, then daily rows
RETENTION_HOURS = HOURLY_KEEP_DAYS * 24
DAILY_KEEP_DAYS = HISTORY_DAYS
OUTCOME_KEEP_DAYS = 30           # dip outcomes older than this are dropped


def compact_history(db, now: float) -> None:
    cut = int((now - RAW_HOURS * 3600) // 3600) * 3600        # whole hours only
    rows = db.execute("select card_id, ts, price from prices where ts < ?", (cut,)).fetchall()
    if rows:
        buckets: dict = {}
        for cid, ts, price in rows:
            buckets.setdefault((cid, int(ts // 3600) * 3600), []).append(price)
        db.executemany("insert or replace into prices_hourly values (?,?,?)",
                       [(cid, h, int(statistics.median(v))) for (cid, h), v in buckets.items()])
        db.execute("delete from prices where ts < ?", (cut,))
    roll_up_old_hours(db, now)
    db.execute("delete from outcomes where ts < ?", (now - OUTCOME_KEEP_DAYS * 86400,))


def roll_up_old_hours(db, now: float) -> None:
    """Hourly medians older than RETENTION_HOURS (Quiet cards: QUIET_HOURLY_KEEP_DAYS; whole UTC days) become one row per card per day:
    open, high, low, median, close, hours present and hour-to-hour price changes. Also squeezes
    old inferred sales. Runs at most once an hour."""
    last = get_meta(db, "rollup_ts")
    if last and now - float(last) < 3600:
        return
    cut = int((now - RETENTION_HOURS * 3600) // 86400) * 86400
    cut_quiet = int((now - QUIET_HOURLY_KEEP_DAYS * 86400) // 86400) * 86400
    try:
        quiet = {c for c, t in _behaviour_cached(db, now).items() if t == "Quiet"}
    except Exception:
        quiet = set()
    rows = db.execute("select card_id, hour_ts, price from prices_hourly where hour_ts < ? "
                      "order by card_id, hour_ts", (max(cut, cut_quiet),)).fetchall()
    by: dict = {}
    for cid, h, p in rows:
        if h < (cut_quiet if cid in quiet else cut):      # Quiet cards roll up to daily sooner
            by.setdefault((cid, int(h // 86400)), []).append(p)
    if by:
        db.executemany("insert or replace into prices_daily values (?,?,?,?,?,?,?,?,?)",
                       [(cid, day, v[0], max(v), min(v), int(statistics.median(v)), v[-1], len(v),
                         sum(1 for a, b in zip(v, v[1:]) if a != b)) for (cid, day), v in by.items()])
        db.execute("delete from prices_hourly where hour_ts < ?", (cut,))
        db.executemany("delete from prices_hourly where card_id=? and hour_ts < ?",
                       [(c, cut_quiet) for c in quiet])
    db.execute("delete from prices_daily where day < ?", (int((now - DAILY_KEEP_DAYS * 86400) // 86400),))
    try:                                          # hourly sale summaries, every card, built before the
        sm.roll_sales_hourly(db, now, None)       # raw rows age out (Active ones are trimmed after ~26 h)
    except Exception as e:
        print(f"[warn] hourly sales summary failed: {e}")
    sm.compact_sales(db, now)
    set_meta(db, "rollup_ts", now)


def card_flash_stats(db, card: Card, now: float | None = None):
    """Reference price for micro-dip / crash detection: the median of the snapshots from the
    last FLASH_WINDOW_MIN minutes (or the newest one if it is older than that), so a crash
    that happens in two steps still adds up. scan() runs BEFORE the current prices are
    saved, so these rows are all earlier scans."""
    now = time.time() if now is None else now
    rows = db.execute(
        "select ts, price from prices where card_id=? and ts>=? order by ts desc",
        (card.card_id, now - FLASH_WINDOW_MIN * 60)).fetchall()
    if not rows:
        rows = db.execute(
            "select ts, price from prices where card_id=? order by ts desc limit 1",
            (card.card_id,)).fetchall()
    if not rows:
        return None
    return {"prev_price": statistics.median(p for _, p in rows), "prev_ts": rows[0][0],
            "age_min": (now - rows[0][0]) / 60}


# ---- purchased list: spike alerts only for cards you hold ------------------------
PURCHASED_FILE = os.path.join(HERE, "purchased.json")
OWNED_SPIKE_PCT = float(os.environ.get("FC_OWNED_SPIKE_PCT", "15"))   # spike = this % above your buy price


PURCHASED_TARGETS: dict[str, int] = {}      # optional per-card sell target from purchased.json
PURCHASED_PROBLEMS: list[str] = []      # entries that matched no card / several cards
_ALIASES = {"icon": "base icon", "hero": "base hero", "totw": "team of the week",
            "dfg": "destined for glory", "fs": "future stars", "sp": "star performer",
            "sf": "squad foundations"}


def _norm(t: str) -> str:
    import unicodedata
    t = unicodedata.normalize("NFKD", str(t)).encode("ascii", "ignore").decode().lower()
    return " ".join(t.replace(",", " ").replace("|", " ").replace("-", " ").split())


def resolve_card(query: str) -> tuple[str | None, str]:
    """'Mbappe destined for glory', 'ronaldo icon holo', 'x totw 91' -> (card id, '') or
    (None, reason). Every word must appear in 'name promo [holo] rating'; 'holo' picks the
    holographic card, otherwise the normal one is preferred."""
    players, holo = _load_players(), _load_holo(_load_players())
    q = _norm(query)
    want_holo = any(w in ("holo", "holographic") for w in q.split())
    toks = []
    for w in q.split():
        if w in ("holo", "holographic"):
            continue
        toks += _ALIASES.get(w, w).split()
    if not toks:
        return None, "empty"
    hits = []
    for eid, row in players.items():
        hay = _norm(f"{row['commonName']} {row['cardName']} {row['rarityName']} {row['overall']}")
        if all(t in hay for t in toks):
            hits.append((eid, row, eid in holo or bool(row.get("holographicType"))))
    pool = [h for h in hits if h[2] == want_holo] or ([] if want_holo else hits)
    if len(pool) == 1:
        return str(pool[0][0]), ""
    if not pool:
        return None, "no card found" + (" (no holo version)" if want_holo and hits else "")
    pool.sort(key=lambda h: -h[1]["overall"])
    cands = ", ".join(f"{h[1]['commonName']} {h[1]['overall']} {h[1]['rarityName']}"
                      f"{' holo' if h[2] else ''}" for h in pool[:5])
    return None, f"{len(pool)} cards match, add promo/rating/holo: {cands}"


def load_purchased(path: str | None = None) -> dict[str, int | None]:
    """purchased.json: {"<card id or name + promo>": <buy price or null>, ...}, e.g.
    {"Mbappe destined for glory": "180k", "Ronaldo icon holo": null, "67146440": 150000}.
    Also accepts a plain list, or {"x": {"price": N}}. Returns {card id: price|None}."""
    path = path or PURCHASED_FILE
    PURCHASED_PROBLEMS.clear()
    PURCHASED_TARGETS.clear()
    if not os.path.exists(path):
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
    except ValueError as e:
        print(f"[warn] purchased.json is not valid JSON, ignored: {e}")
        PURCHASED_PROBLEMS.append(f"file is not valid JSON: {e}")
        return {}
    items = raw.items() if isinstance(raw, dict) else [(i, None) for i in raw]
    out: dict[str, int | None] = {}
    for key, v in items:
        target = None
        if isinstance(v, dict):
            target = v.get("target")
            v = v.get("price")
        try:
            price = int(float(str(v).lower().replace("k", "e3").replace("m", "e6"))) if v else None
            target = int(float(str(target).lower().replace("k", "e3").replace("m", "e6"))) if target else None
        except ValueError:
            price, target = None, None
        key = str(key).strip()
        if key.isdigit():
            cid = key
        else:
            cid, why = resolve_card(key)
            if not cid:
                PURCHASED_PROBLEMS.append(f"“{key}”: {why}")
                continue
        out[cid] = price
        if target:
            PURCHASED_TARGETS[cid] = target
    print(f"[info] purchased list: {len(out)} card(s), {len(PURCHASED_PROBLEMS)} problem(s)")
    return out


def owned_spikes(db, cards_map: dict, purchased: dict, now: float) -> list:
    """Held cards whose price is OWNED_SPIKE_PCT or more above the price you paid."""
    out = []
    for cid, buy in purchased.items():
        c = cards_map.get(cid)
        if not c or c.price <= 0 or not buy:
            continue                                  # not listed, or no buy price given
        up = (c.price - buy) / buy * 100
        if up < OWNED_SPIKE_PCT:
            continue
        if quiet_blocked(db, cid, "owned", c.price, now):
            continue
        db.execute("insert into alerts values (?,?,?,?)", (cid, "owned", now, c.price))
        net = (c.price * (1 - EA_TAX) - buy) / buy * 100
        out.append((c, {"buy": buy, "up": up, "net": net}))
    db.commit()
    return out


OWNED_MIN_NET = 3.0              # default sell target must net at least this % over your buy price


def owned_sells(db, cards_map: dict, purchased: dict, now: float) -> list:
    """Held cards whose floor reached the sell target: the target in purchased.json, else the card's
    fair value (4-day sold / 24 h median), never below OWNED_MIN_NET % net over your buy price."""
    out = []
    for cid, buy in purchased.items():
        c = cards_map.get(cid)
        if not c or c.price <= 0 or not buy:
            continue
        target, ref = PURCHASED_TARGETS.get(cid), "your target"
        if not target:
            ws = card_stats(db, c, now)
            fair = sell_target(db, c, now, ws["usual"] if ws else None)
            floor_t = buy / (1 - EA_TAX) * (1 + OWNED_MIN_NET / 100)
            if fair and fair[0] >= floor_t:
                target, ref = fair[0], fair[1]
            else:
                target, ref = floor_t, f"+{OWNED_MIN_NET:.0f}% net"
        if c.price < target or quiet_blocked(db, cid, "owned_sell", c.price, now):
            continue
        db.execute("insert into alerts values (?,?,?,?)", (cid, "owned_sell", now, c.price))
        out.append((c, {"buy": buy, "target": target, "ref": ref,
                        "net": (c.price * (1 - EA_TAX) - buy) / buy * 100}))
    db.commit()
    return out


def build_owned_sells(items) -> list[dict]:
    if not items:
        return []
    items = sorted(items, key=lambda i: -i[1]["net"])
    lines = ["💰 The floor reached the sell target for a card you hold", ""]
    for c, d in items:
        lines.append(f"### {k(c.price)} · {c.name} · {c.kind}")
        lines.append(f"💰 `{d['net']:+.1f}%` net after tax · bought **{k(d['buy'])}** · "
                     f"target {k(d['target'])} ({d['ref']}){open_link(c)}")
    e = {"title": f"💰 Your Card · Sell Now · {PLATFORM_LABEL}", "description": "\n".join(lines),
         "color": 0x2ECC71,
         "footer": {"text": "Target: \"target\" in purchased.json, else fair value (min +3% net) · net = after 5% EA tax"}}
    if items[0][0].image_url:
        e["thumbnail"] = {"url": items[0][0].image_url}
    return [e]


def build_owned_spikes(items) -> list[dict]:
    if not items:
        return []
    items = sorted(items, key=lambda i: -i[1]["up"])
    lines = ["⏱ Compared with the price you **bought** at", ""]
    for c, d in items:
        lines.append(f"### {k(c.price)} · {c.name} · {c.kind}")
        lines.append(f"🚀 `{d['up']:+.1f}%` · vs **bought** {k(d['buy'])} · net after tax "
                     f"`{d['net']:+.1f}%`{open_link(c)}")
    e = {"title": f"💰 Your Card Spiked · vs your buy price · {PLATFORM_LABEL}", "description": "\n".join(lines),
         "color": 0x2ECC71,
         "footer": {"text": f"Spike = {OWNED_SPIKE_PCT:.0f}%+ above your buy price · "
                            "net = after 5% EA tax at the current floor"}}
    if items[0][0].image_url:
        e["thumbnail"] = {"url": items[0][0].image_url}
    return [e]


def load_watchlist(path: str | None) -> set[str]:
    """Load a JSON file containing a list of EA card IDs to always track.

    The file should be a JSON array of strings or ints, e.g.:
        ["158023", "20801", 231747]

    Returns an empty set if path is None or the file does not exist.
    """
    if not path:
        return set()
    if not os.path.exists(path):
        print(f"[warn] watchlist file not found: {path}")
        return set()
    with open(path, encoding="utf-8") as f:
        ids = json.load(f)
    result = {str(i) for i in ids}
    print(f"[info] watchlist loaded: {len(result)} card(s) from {path}")
    return result


# Outlier trimming for the baseline: snapshots far from the window's median
# (stale/inflated listings) are ignored so they can't distort the average.
OUTLIER_FACTOR = 5.0             # drop prices more than 5x the window median (no lower bound)
OUTLIER_ABS_MAX = 15_000_000     # and anything above this absolute cap


def trim_outliers(rows: list[tuple[float, int]]) -> list[tuple[float, int]]:
    """Drop snapshots far above the window median (or above the cap)."""
    if len(rows) < 3:
        return rows
    med = statistics.median(p for _, p in rows)
    kept = [(t, p) for t, p in rows
            if p <= med * OUTLIER_FACTOR and p <= OUTLIER_ABS_MAX]
    return kept or rows


def extract_recent_sales(rows: list[tuple[float, int]]) -> list[int]:
    """Extract distinct sale/trade price points by filtering consecutive identical prices.

    In the FC transfer market, when a card sells and clears the market,
    the live lowest BIN shifts to the next listed card. Deduplicating
    consecutive identical snapshot prices isolates the sequence of actual
    sales and market price changes.
    """
    if not rows:
        return []
    sales = [rows[0][1]]
    for _, price in rows[1:]:
        if price != sales[-1]:
            sales.append(price)
    return sales


def card_stats(db, card: Card, now: float, history_hours: int = HISTORY_HOURS):
    """Return price stats for a card over *history_hours*.

    Non-premium cards use the default HISTORY_HOURS window.
    Premium cards are handled by card_premium_dip_stats() instead.
    """
    rows = db.execute(
        "select ts, price from prices where card_id=? and ts>=? order by ts",
        (card.card_id, now - history_hours * 3600)).fetchall()
    if len(rows) < MIN_SAMPLES:
        return None
    older = [p for t, p in rows if t <= now - COMPARE_HOURS * 3600]
    if not older:
        return None
    # Reference = median of the hour just before the compare point, so one
    # blip snapshot can't set the baseline (falls back to the single snapshot).
    band = [p for t, p in rows
            if now - (COMPARE_HOURS + 1) * 3600 <= t <= now - COMPARE_HOURS * 3600]
    ref = statistics.median(band) if len(band) >= 3 else older[-1]
    rows = trim_outliers(rows)
    prices = [p for _, p in rows]
    sales = extract_recent_sales(rows)
    sales_avg = int(statistics.mean(sales)) if sales else int(statistics.median(prices))
    sales_count = max(0, len(sales) - 1)
    q = statistics.quantiles(prices, n=4)
    return {
        "ref": ref,                             # median price ~COMPARE_HOURS ago
        "usual": statistics.median(prices),
        "sales_avg": sales_avg,
        "sales_count": sales_count,
        "snapshots": len(rows),
        "low": q[0],
        "high": q[2],
        "high24": max(p for t, p in rows if t >= now - 24 * 3600),
    }


# Premium dips judged on real (inferred) sales: fair value = recency-weighted median of the
# sold prices over PREMIUM_SALE_WINDOW_H.
PREMIUM_SALE_WINDOW_H = 96       # 4 days of sales
PREMIUM_HALFLIFE_H = 24          # newer sales count more
PREMIUM_MIN_SALES = 4            # sales in the window before this rule applies
PREMIUM_SOLD_MIN_DIP = 10.0      # % below fair value
PREMIUM_SIGMA_K = 2.0            # ...and at least this many sale-price spreads deep
PREMIUM_MIN_NET = 5.0            # % profit after tax if resold at fair value
PREMIUM_MIN_P3 = 0.25            # chance of a sale within 3 h (from the card's sale rate)


def _premium_from_sales(card, st: dict):
    fair = st["fair"]
    if fair <= 0:
        return None
    dip = (fair - card.price) / fair * 100
    if dip < max(PREMIUM_SOLD_MIN_DIP, PREMIUM_SIGMA_K * st["sigma_pct"]):
        return None
    if st["n"] >= 6 and (fair - st["last3"]) / fair * 100 >= 0.5 * dip:
        return None                                  # recent sales already fell: market sliding
    net = (fair * (1 - EA_TAX) - card.price) / card.price * 100
    if net < PREMIUM_MIN_NET or st["p3"] < PREMIUM_MIN_P3:
        return None
    return {"sales_avg": int(fair), "sales_median": int(fair), "base_kind": "sold",
            "usual": fair, "low": card.price, "high": fair, "dip_pct": -dip, "raw_pct": -dip,
            "mkt": 0.0, "sales_count": st["n24"], "snapshots": 0,
            "net": net, "p3": st["p3"], "sellp": st["p3"], "rank": net * st["p3"]}


def card_premium_dip_stats(db, card: Card, now: float, mkt_adj: float = 0.0) -> dict | None:
    """Specialised stats for premium-card dip detection using recent sales history.

    Criteria applied here (all must pass):
    1. Enough snapshots in the 24 h window (PREMIUM_MIN_SNAPSHOTS_24H).
    2. Liquidity / Sales demand: at least PREMIUM_MIN_PRICE_CHANGES actual sales
       (price changes) in the 24h window. A card whose price never moved is
       illiquid and lacks buyer demand.
    3. Price dip: current price is at least PREMIUM_DIP_MIN_PCT below the
       24h Recent Sales Average (mean of actual traded price points).

    Returns a dict with stats, or None if any gate fails.
    """
    st = sm.sale_stats(db, card.card_id, now, PREMIUM_SALE_WINDOW_H, PREMIUM_HALFLIFE_H)
    if st and st["n"] >= PREMIUM_MIN_SALES:
        return _premium_from_sales(card, st)     # enough real sales: judge on them alone

    # fallback while sales are thin: floor-based rule over 24 h
    rows = db.execute(
        "select ts, price from prices where card_id=? and ts>=? order by ts",
        (card.card_id, now - PREMIUM_HISTORY_HOURS * 3600)).fetchall()
    if len(rows) < PREMIUM_MIN_SNAPSHOTS_24H:
        return None                              # not enough data yet

    rows = trim_outliers(rows)                   # ignore stale / inflated snapshots
    prices = [p for _, p in rows]
    sales = extract_recent_sales(rows)
    sales_count = max(0, len(sales) - 1)

    # ── liquidity / trading activity gate ───────────────────────────────────
    if sales_count < PREMIUM_MIN_PRICE_CHANGES:
        return None                              # price barely moved – illiquid

    # ── recent sales average ────────────────────────────────────────────────
    # Mean of the actual traded prices (filtering out stale idle periods)
    sales_avg = int(statistics.mean(sales))
    base = int(statistics.median(sales))         # median is the dip baseline
    sold = None
    if base <= 0:
        return None

    raw_pct = (card.price - base) / base * 100
    dip_pct = raw_pct - mkt_adj                  # dip beyond the market's own move
    if dip_pct > -PREMIUM_DIP_MIN_PCT:
        return None                              # not enough of a dip vs median

    q = statistics.quantiles(prices, n=4)
    return {
        "sales_avg": sales_avg,
        "sales_median": base,
        "base_kind": "sold" if sold else "median",
        "usual": statistics.median(prices),
        "low": q[0],
        "high": q[2],
        "dip_pct": dip_pct,
        "raw_pct": raw_pct,
        "mkt": mkt_adj,
        "sales_count": sales_count,
        "snapshots": len(rows),
    }


# ---------------------------------------------------------------- formats --
def k(n: float) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.2f}".rstrip("0").rstrip(".") + "M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}".rstrip("0").rstrip(".") + "k"
    return str(int(n))


def tier_emoji(pct: float) -> str:
    a = abs(pct)
    return "🔴" if a >= 15 else "🟠" if a >= 12 else "🟢"


def _premium_ref(s: dict) -> str:
    """Comparison period of a premium dip, in bold: 4-day sold price or 24 h median."""
    if s.get("base_kind") == "sold":
        return f"**{PREMIUM_SALE_WINDOW_H // 24}-day sold**"
    return f"**{PREMIUM_HISTORY_HOURS} h median**"


def net_tier(net: float) -> str:
    return "🔴" if net >= 20 else "🟠" if net >= 10 else "🟢"


def link(c: Card) -> str:
    return f"[{c.name}]({c.url})" if c.url else f"**{c.name}**"


def open_link(c: Card) -> str:
    return f" · [open]({c.url})" if c.url else ""


def name_block(c: Card) -> str:
    """The player name in a code block: Discord shows a copy button on it (hold to copy on mobile),
    ready to paste into the Web App's Transfer Market search (which has no search link)."""
    return f"```\n{c.name}\n```"


def _version_order(kind: str):
    """Icons first, then Heroes, then other promos; normal before holo within a promo."""
    base = kind.replace(" 🃏 Holo", "")
    return (0 if "Icon" in base else 1 if "Hero" in base else 2, base, "Holo" in kind)


def by_version(items) -> list:
    """Group (card, ...) items by card version (promo + holo), in a fixed order."""
    groups: dict[str, list] = {}
    for it in items:
        groups.setdefault(it[0].kind, []).append(it)
    return [(kind, groups[kind]) for kind in sorted(groups, key=_version_order)]


def _group_header(kind: str, n: int) -> str:
    return f"**__{kind}__** · {n}"



def build_dips(items) -> list[dict]:
    """One post for the 6 h criterion, grouped by card version (Icon, Hero, TOTW, holo ...)."""
    if not items:
        return []
    lines = [f"⏱ Compared with the price **{COMPARE_HOURS} h ago**"]
    first = None
    for kind, grp in by_version(items):
        grp = _limit(sorted(grp, key=lambda i: i[2]))                      # deepest first
        lines += ["", _group_header(kind, len(grp))]
        for c, s, pct in grp:
            first = first or c
            lines.append(f"### {k(c.price)} · {c.name} · {c.kind}")
            lines.append(f"{tier_emoji(pct)} `{pct:+.1f}%` · vs {k(s['ref'])} **{COMPARE_HOURS} h ago**{_sell_text(s)}{open_link(c)}")
            lines.append(facts_line(c))
            lines.append(name_block(c))
    lines += ["", "🔴 15%+ · 🟠 12–15% · 🟢 8–12% below"]
    e = {"title": f"📉 Dip Alert · vs {COMPARE_HOURS} h ago · {PLATFORM_LABEL}",
         "description": "\n".join(lines),
         "color": 0x2ECC71,
         "footer": {"text": f"Dip Alert · compared with {COMPARE_HOURS} h ago"}}
    if first and first.image_url:
        e["thumbnail"] = {"url": first.image_url}
    return [e]

def build_spikes(items) -> list[dict]:
    items = _limit(sorted(items, key=lambda i: -i[2]))
    if not items:
        return []
    lines = [f"⏱ {len(items)} cards up {SPIKE_MIN_PCT:.0f}%+ vs **{COMPARE_HOURS} h ago**", ""]
    for c, s, pct in items:
        verdict = ("well above usual – sell" if c.price > s["usual"] * 1.3
                   else "above usual – sell")
        lines.append(f"🔵 `▲{pct:.0f}%` {link(c)} {c.kind} · "
                     f"~~{k(s['ref'])}~~ → **{k(c.price)}**")
        lines.append(f"24h high {k(s['high24'])} · **{verdict}**")
    range_label = f" · {k(MIN_PRICE or 15_000)}–{k(MAX_PRICE) if MAX_PRICE else '∞'}"
    e = {"title": f"🚀 Rise Alert · vs {COMPARE_HOURS} h ago{range_label} · {PLATFORM_LABEL}",
         "description": "\n".join(lines),
         "color": 0xE67E22,
         "footer": {"text": f"Rise Alert · compared with {COMPARE_HOURS} h ago"}}
    if items[0][0].image_url:
        e["thumbnail"] = {"url": items[0][0].image_url}
    return [e]


# ---- one common shape for every buy alert ---------------------------------------------------------------------
#   ### price · name · promo
#   <trigger line: what moved>
#   ↳ <target line: where to sell, net after tax, break-even>
#   ↳ 🏷 <card type> · <list> · <size> · <sales/24 h>
#   name code block
_FACTS: dict[str, dict] = {}
BEH_LEGEND = "🏷 Active = floor moves often · Mixed · Quiet = floor rarely moves"


def fill_facts(db, items, beh_types: dict, vol: set, watch: set, now: float) -> None:
    """Card type, list and sales rate of every card that is about to be alerted."""
    _FACTS.clear()
    for c in items:
        if c.card_id in _FACTS:
            continue
        st = sm.sale_stats(db, c.card_id, now, PREMIUM_SALE_WINDOW_H, PREMIUM_HALFLIFE_H)
        lst = ("watchlist" if c.card_id in watch else "volume" if c.card_id in vol
               else "premium" if _in_premium_list(c) else "general")
        _FACTS[c.card_id] = {"beh": beh_types.get(c.card_id), "list": lst, "n24": st["n24"] if st else 0,
                             "fair": st["fair"] if st and st["n"] >= 4 else None}


def facts_line(c: Card) -> str:
    f = _FACTS.get(c.card_id, {})
    size = "<40k" if c.price < 40_000 else "40–100k" if c.price < 100_000 else "100k+"
    return (f"↳ 🏷 **{f.get('beh') or 'type n/a'}** · {f.get('list', '?')}{'' if f.get('list') == 'watchlist' else ' list'} · {size} · "
            f"{f.get('n24', 0)} sales/24 h" + (" · holo" if "Holo" in c.kind else ""))


def drop_tier(c: Card, beh: str | None, under: float, fair: float) -> str:
    """Target line of a fast / volume drop: where the new floor sits against the 4-day sold median
    (🟢 8%+ under, 🟡 5-8%, ⚪ liquid card with no sold filter; past 8%+ drops paid +27% net at 3 h),
    the net if sold there after tax, and the break-even price."""
    net = (fair * (1 - EA_TAX) / c.price - 1) * 100
    mark = "🟢" if net >= 8 else "🟡" if net >= FAST_MIN_NET else "⚪"
    rel = f"{under:.0f}% under" if under >= 0 else f"{-under:.0f}% over"
    return (f"{mark} **{rel}** 4-day sold {k(fair)} · 🎯 net {net:+.1f}% at sold · break-even {k(c.price / (1 - EA_TAX))}")


def build_flashes(spike_items, dip_items) -> list[dict]:
    """5-minute criterion: quick spikes, and quick dips + sharp crashes together, each grouped
    by card version. (Spikes are off unless FC_SPIKE_ALERTS=1.)"""
    embeds = []
    w = "the previous update"        # fut.gg publishes prices about every 5-6 min, so this is the last snapshot

    if spike_items:
        lines = [f"⏱ Up ≥{FLASH_SPIKE_PCT:.0f}% vs **{w}**"]
        for kind, grp in by_version(spike_items):
            grp = _limit(sorted(grp, key=lambda i: -i[2]))
            lines += ["", _group_header(kind, len(grp))]
            for c, f, pct in grp:
                lines.append(f"### ~~{k(f['prev_price'])}~~ → {k(c.price)} · {c.name} · {c.kind}")
                lines.append(f"⚡ `▲{pct:.1f}%` · vs **{w}**{open_link(c)}")
        e = {"title": f"⚡ Quick Spike · vs {w} · {PLATFORM_LABEL}", "description": "\n".join(lines),
             "color": 0xF1C40F, "footer": {"text": f"Quick Spike · compared with {w}"}}
        if spike_items[0][0].image_url:
            e["thumbnail"] = {"url": spike_items[0][0].image_url}
        embeds.append(e)

    def drop_embed(drops, vol: bool) -> dict:
        pct_need = FAST_VOLUME_DIP_PCT if vol else FLASH_DIP_PCT
        lines = [f"⏱ Down ≥{pct_need:.0f}% vs **{w}**"]
        for kind, grp in by_version(drops):
            grp = _limit(sorted(grp, key=lambda i: i[2]))             # deepest first
            lines += ["", _group_header(kind, len(grp))]
            for c, f, pct in grp:
                lines.append(f"### {k(c.price)} · {c.name} · {c.kind}")
                ago = f" ({f['age_min']:.0f} min ago)" if f.get("age_min") else ""
                lines.append(f"📉 `{pct:.1f}%` · was **{k(f['prev_price'])}**{ago}{open_link(c)}")
                if f.get("tier"):
                    lines.append(f"↳ {f['tier'].split(' · 🎯')[0] if f.get('call') else f['tier']}")   # the call already has net and prices
                if f.get("call"):
                    lines.append(f["call"])
                lines.append(facts_line(c))
                lines.append(name_block(c))
        if vol:
            lines += ["", "Volume list: high-turnover cards, no sold filter · small margin, quick flip"]
            title, color, foot = f"📦 Volume Drop · vs {w} · {PLATFORM_LABEL}", 0x3498DB, \
                f"Volume Drop · {FAST_VOLUME_DIP_PCT:.0f}%+ below {w}"
        else:
            lines += ["", "🟢 net 8%+ at 4-day sold · 🟡 net 5–8% · ⚪ liquid card, net 3–5% (after 5% tax)"]
            title, color, foot = f"⚡ Fast Drop · vs {w} · {PLATFORM_LABEL}", 0x1ABC9C, \
                f"Fast Drop · {FLASH_DIP_PCT:.0f}%+ below {w} · net {FAST_MIN_NET:.0f}%+ after tax at the 4-day sold price"
        e = {"title": title, "description": "\n".join(lines), "color": color, "footer": {"text": foot}}
        img = next((c.image_url for c, _, _ in drops if c.image_url), None)
        if img:
            e["thumbnail"] = {"url": img}
        return e

    drops = list(dip_items)
    if TRACK_FILLS and bot_on():                  # one message per card, so a reaction belongs to exactly one card
        for d in sorted(drops, key=lambda i: i[2]):
            e = drop_embed([d], bool(d[1].get("vol")))
            e["footer"] = {"text": e["footer"]["text"] + "  ·  React: ✅ bought · ❌ tried but missed (no reaction = offline)"}
            e["_track"] = {"card": d[0].card_id, "price": d[0].price, "kind": "volume" if d[1].get("vol") else "fast",
                           "drop": d[2], "under": d[1].get("under")}
            embeds.append(e)
        return embeds
    general = [d for d in drops if not d[1].get("vol")]
    volume = [d for d in drops if d[1].get("vol")]
    if general:
        embeds.append(drop_embed(general, False))
    if volume:
        embeds.append(drop_embed(volume, True))
    return embeds

def build_premium_dips(items, hot: bool = False) -> list[dict]:
    """Premium-list dips (Icons/Heroes and pricey promo cards), grouped by card version.
    hot=True: the cards that fell below their 4-day SOLD price (the strongest signal) in their own
    red embed; hot=False: the rest, judged against the 24 h median floor while sales are thin."""
    items = [(c, s) for c, s in (items or []) if ("net" in s) == hot]
    if not items:
        return []
    if hot:
        lines = [f"⏱ Below the **{PREMIUM_SALE_WINDOW_H // 24}-day sold price** · "
                 f"≥{PREMIUM_SOLD_MIN_DIP:.0f}% and ≥{PREMIUM_SIGMA_K:.0f} spreads deep"]
    else:
        lines = [f"⏱ Under {PREMIUM_MIN_SALES} sales in {PREMIUM_SALE_WINDOW_H // 24} days · "
                 f"compared with the **{PREMIUM_HISTORY_HOURS} h median** floor price"]
    first = None
    for kind, grp in by_version(items):
        grp = _limit(sorted(grp, key=lambda i: -i[1]["rank"] if i[1].get("rank") is not None else i[1]["dip_pct"]))
        lines += ["", _group_header(kind, len(grp))]
        for c, s in grp:
            first = first or c
            lines.append(f"### {k(c.price)} · {c.name} · {c.kind}")
            lines.append(
                f"{net_tier(s['net']) if 'net' in s else tier_emoji(s['dip_pct'])} `{s['dip_pct']:+.1f}%` · "
                f"vs {_premium_ref(s)} {k(s['sales_median'])}"
                f"{' · net %+.1f%%' % s['net'] if 'net' in s else ''}"
                f"{_sell_text(s)}{open_link(c)}"
            )
            lines.append(f"↳ {target_line(c.price, s['sales_median'], _premium_ref(s).strip('*'))}")
            lines.append(facts_line(c))
            lines.append(name_block(c))
    if hot:
        lines += ["", "vs sold: 🔴 net 20%+ · 🟠 10–20% · 🟢 5–10%"]
    else:
        lines += ["", "vs median: 🔴 15%+ · 🟠 12–15% · 🟢 8–12% below"]
    e = {
        "title": (f"🚨💎 PREMIUM BELOW 4-DAY SOLD · {PLATFORM_LABEL}" if hot
                  else f"💎 Premium Dip · vs 24 h median · {PLATFORM_LABEL}"),
        "description": "\n".join(lines),
        "color": 0xE74C3C if hot else 0x8E44AD,
        "footer": {"text": ("Net = profit after 5% tax if resold at the sold price" if hot else
                            f"Fallback while a card has under {PREMIUM_MIN_SALES} sales · "
                            f"≥{PREMIUM_DIP_MIN_PCT:.0f}% below the median")},
    }
    if first and first.image_url:
        e["thumbnail"] = {"url": first.image_url}
    return [e]


# ---- market index: how the whole market is moving -------------------------------
INDEX_POST_HOURS = float(os.environ.get("FC_INDEX_POST_HOURS", "0"))   # 0 = never post the index
INDEX_HOURS = 24                     # the index is 100 at the start of this window
INDEX_MIN_PRICE = 10_000             # cards cheaper than this are too noisy for the basket
INDEX_MIN_CARDS = 5                  # a segment needs this many cards in a step to move
INDEX_SEGMENTS = ["All specials", "Icons", "Heroes", "TOTW", "Other promos", "Holos"]
INDEX_WINDOWS = [("1 h", 1), ("6 h", 6), ("12 h", 12), ("24 h", INDEX_HOURS)]


def _index_segment(kind: str) -> str:
    if "Holo" in kind:
        return "Holos"
    if "Icon" in kind:
        return "Icons"
    if "Hero" in kind:
        return "Heroes"
    if "Team of the week" in kind:
        return "TOTW"
    return "Other promos"


def market_index(db, now: float) -> dict:
    """Chain-linked, equal-weighted price index per segment, built from the saved history.

    Hourly price per card (median of its snapshots in that hour); each step the segment moves by
    the trimmed mean of its cards' price changes since the previous hour, so cards entering or
    leaving the basket never make the index jump. 100 = INDEX_HOURS hours ago.
    Returns {"series": {segment: [(hour_ts, value), ...]}, "cards": {segment: n}}.
    """
    since = now - INDEX_HOURS * 3600
    players, holo = _load_players(), _load_holo(_load_players())
    seg_of = {}
    for eid, row in players.items():
        kind = row["rarityName"] + (" 🃏 Holo" if eid in holo else "")
        seg_of[str(eid)] = _index_segment(kind)

    per: dict[str, dict[int, list]] = {}                 # card -> hour -> [prices]
    for cid, h, price in db.execute("select card_id, hour_ts, price from prices_hourly where hour_ts>=?",
                                    (since - 3600,)):
        per.setdefault(cid, {}).setdefault(int(h // 3600), []).append(price)
    raw: dict[str, dict[int, list]] = {}
    for cid, ts, price in db.execute("select card_id, ts, price from prices where ts>=?", (since - 3600,)):
        raw.setdefault(cid, {}).setdefault(int(ts // 3600), []).append(price)
    for cid, hrs in raw.items():                        # raw snapshots win over old hourly medians
        per.setdefault(cid, {}).update(hrs)
    px = {cid: {h: statistics.median(v) for h, v in hrs.items()} for cid, hrs in per.items()
          if cid in seg_of}

    hours = sorted({h for hrs in px.values() for h in hrs})
    series = {seg: [] for seg in INDEX_SEGMENTS}
    value = {seg: 100.0 for seg in INDEX_SEGMENTS}
    for i, h in enumerate(hours):
        if i:
            prev = hours[i - 1]
            rets = {seg: [] for seg in INDEX_SEGMENTS}
            for cid, hrs in px.items():
                a, b = hrs.get(prev), hrs.get(h)
                if a and b and a >= INDEX_MIN_PRICE and b >= INDEX_MIN_PRICE:
                    r = max(-0.4, min(0.4, b / a - 1))
                    rets["All specials"].append(r)
                    rets[seg_of[cid]].append(r)
            for seg, rs in rets.items():
                if len(rs) >= INDEX_MIN_CARDS:
                    rs.sort()
                    cut = len(rs) // 10                      # drop the top and bottom 10%
                    rs = rs[cut:len(rs) - cut] or rs
                    value[seg] *= 1 + statistics.mean(rs)
        for seg in INDEX_SEGMENTS:
            series[seg].append((h * 3600, value[seg]))
    cards = {seg: 0 for seg in INDEX_SEGMENTS}
    last = hours[-1] if hours else None
    for cid, hrs in px.items():
        if last in hrs and hrs[last] >= INDEX_MIN_PRICE:
            cards["All specials"] += 1
            cards[seg_of[cid]] += 1
    return {"series": series, "cards": cards}


def _index_change(pts: list, hours: float, now: float):
    """% change of the index over the last `hours`, or None if the history is too short."""
    target = now - hours * 3600
    old = [v for t, v in pts if t <= target]
    if not old or not pts:
        return None
    return (pts[-1][1] / old[-1] - 1) * 100


def _spark(vals: list, width: int = 16) -> str:
    if len(vals) < 2:
        return ""
    step = (len(vals) - 1) / (width - 1)
    pick = [vals[round(i * step)] for i in range(width)]
    lo, hi = min(pick), max(pick)
    bars = "▁▂▃▄▅▆▇█"
    return "".join(bars[round((v - lo) / (hi - lo) * 7)] if hi > lo else bars[3] for v in pick)


def build_market_index(idx: dict, now: float) -> list[dict]:
    series, cards = idx["series"], idx["cards"]
    if not series["All specials"] or series["All specials"][-1][0] - series["All specials"][0][0] < 3 * 3600:
        return []                                         # not enough history yet
    head = f"{'':13}{'now':>6}" + "".join(f"{n:>8}" for n, _ in INDEX_WINDOWS) + f"  trend ({INDEX_HOURS} h)"
    rows = [head]
    for seg in INDEX_SEGMENTS:
        pts = series[seg]
        if not pts:
            continue
        cells = []
        for _, hrs in INDEX_WINDOWS:
            ch = _index_change(pts, hrs, now)
            cells.append(f"{'–':>8}" if ch is None else
                         f"{('▬' if round(ch, 1) == 0 else '▲' if ch > 0 else '▼') + f'{abs(ch):.1f}%':>8}")
        rows.append(f"{seg:13}{pts[-1][1]:6.1f}" + "".join(cells) + "  " + _spark([v for _, v in pts]))
    allpts = series["All specials"]
    ch6 = _index_change(allpts, 6, now)
    mood = "" if ch6 is None else (" 🟢 market rising" if ch6 > 0.5 else " 🔴 market falling" if ch6 < -0.5 else " ⚪ market flat")
    lines = [f"⏱ Index = 100 **{INDEX_HOURS} h ago** · changes over **1 h · 6 h · 12 h · 24 h**{mood}",
             "```", *rows, "```",
             "Basket: " + " · ".join(f"{seg} {cards[seg]}" for seg in INDEX_SEGMENTS if cards[seg])]
    return [{"title": f"📊 Market Index · {INDEX_HOURS} h trend · {PLATFORM_LABEL}",
             "description": "\n".join(lines), "color": 0x3498DB,
             "footer": {"text": "Equal-weighted basket of tracked special cards ≥10k, chained hourly · "
                                "mood = last 6 h"}}]


def maybe_post_index(db, now: float, dry_run: bool) -> None:
    """Post the market index every INDEX_POST_HOURS hours."""
    if INDEX_POST_HOURS <= 0:
        return
    last = get_meta(db, "index_post_ts")
    if last and now - float(last) < INDEX_POST_HOURS * 3600 - 120:
        return
    embeds = build_market_index(market_index(db, now), now)
    if embeds:
        post(embeds, dry_run)
        set_meta(db, "index_post_ts", now)


# ---- 12-hour summary: what moved, how the watchlist and the alerts are doing ----------------
SUMMARY_HOURS = os.environ.get("FC_SUMMARY_HOURS", "7,19")          # Austin hours to post at ("" = never)
SUMMARY_WINDOW_H = 12
SUMMARY_MIN_SALES = 30           # inferred sales in 4 days for a card to count as liquid
SUMMARY_TOP = 5


def _med(vals):
    return statistics.median(vals) if vals else None


def summary_data(db, now: float, hours: int = SUMMARY_WINDOW_H) -> dict:
    """Numbers for the summary: segment moves, top risers/fallers, watchlist, alert scorecard, held cards.
    Moves compare each card's price now (median of the last 2 hourly values) with `hours` hours ago
    (median of the 3 hours around that point), so one stray listing cannot set either end."""
    players = _load_players()
    holo = _load_holo(players)
    meta = {str(k): (v["commonName"], v["rarityName"] + (" 🃏 Holo" if k in holo else ""), v["overall"])
            for k, v in players.items()}
    px = _hourly_px(db, now - (hours + 30) * 3600)
    cur = int(now // 3600)
    sales = dict(db.execute("select card_id, count(*) from sales_inferred where kind='sale' and ts>=? "
                            "group by card_id", (now - PREMIUM_SALE_WINDOW_H * 3600,)))
    try:
        muted = new_card_ids(db, now)
    except Exception:
        muted = set()
    latest = dict(db.execute("select card_id, price from prices where ts=(select max(ts) from prices)"))
    out = {"moves": [], "seg": {}, "latest": latest, "meta": meta, "hours": hours}
    for cid, s_ in px.items():
        if cid not in meta or cid not in latest:
            continue
        a = _med([s_[h] for h in (cur - hours - 1, cur - hours, cur - hours + 1) if h in s_])
        b = _med([s_[h] for h in (cur - 1, cur) if h in s_]) or latest[cid]
        if not a or not b or a < 15_000 or b < 15_000:
            continue
        out["moves"].append((cid, a, b, (b / a - 1) * 100, sales.get(cid, 0) >= SUMMARY_MIN_SALES, cid in muted))
    liquid = [m for m in out["moves"] if m[4] and not m[5]]
    segs = {"All specials": liquid}
    for m in liquid:
        segs.setdefault(_index_segment(meta[m[0]][1]), []).append(m)
    out["seg"] = {g: (statistics.median(x[3] for x in v), sum(1 for x in v if x[3] > 0) / len(v), len(v))
                  for g, v in segs.items() if len(v) >= 5}
    newm = [m for m in out["moves"] if m[5]]
    out["new"] = (statistics.median(x[3] for x in newm), len(newm)) if len(newm) >= 5 else None
    out["liquid"] = liquid
    return out


def _net_now(price_now: float, bought: float) -> float:
    return (price_now * (1 - EA_TAX) / bought - 1) * 100 - EXIT_HAIRCUT_PCT


def build_summary(db, now: float) -> list[dict]:
    d = summary_data(db, now)
    if not d["liquid"]:
        return []
    meta, latest, hours = d["meta"], d["latest"], d["hours"]
    move_of = {m[0]: m for m in d["moves"]}
    lines = [f"⏱ Last **{hours} h** · compared with each card's price {hours} h ago · liquid cards (≥{SUMMARY_MIN_SALES} sales in 4 days)", ""]
    # -- market by segment
    rows = [f"{'':13}{'median':>8} {'rising':>7} {'cards':>6}"]
    for g in ["All specials"] + [x for x in INDEX_SEGMENTS if x != "All specials"]:
        if g in d["seg"]:
            med, up, n = d["seg"][g]
            rows.append(f"{g:13}{('▲' if med > 0 else '▼' if med < 0 else '▬') + f'{abs(med):.1f}%':>8} {up * 100:6.0f}% {n:6d}")
    lines += ["**Market**", "```", *rows, "```"]
    if d["new"]:
        lines.append(f"New cards (muted): median {d['new'][0]:+.1f}% over {d['new'][1]} cards")
    # -- risers / fallers
    liq = sorted(d["liquid"], key=lambda m: m[3])

    def fmt(m):
        nm, kind, ov = meta[m[0]]
        return f"`{m[3]:+5.0f}%` {k(m[2])} · {nm} · {kind}"
    lines += ["", "**Rose most**"] + [fmt(m) for m in reversed(liq[-SUMMARY_TOP:])]
    lines += ["", "**Fell most**"] + [fmt(m) for m in liq[:SUMMARY_TOP]]
    # -- watchlist
    try:
        watch = load_watchlist(WATCHLIST_FILE) | auto_watch_ids(db, now)
    except Exception:
        watch = set()
    wl = []
    for cid in watch:
        m = move_of.get(cid)
        if not m or cid not in meta:
            continue
        wl.append((cid, m))
    if wl:
        lines += ["", f"**Watchlist** ({len(watch)} cards)"]
        pos = {r[0]: r for r in db.execute("select card_id, buy_price, target_price, buy_ts from watch_positions")}
        for cid, m in sorted(wl, key=lambda x: x[1][3]):
            nm, kind, ov = meta[cid]
            line = f"`{m[3]:+5.0f}%` {k(m[2])} · {nm} · {kind}"
            if cid in pos:
                _, buy, tgt, bts = pos[cid]
                line += f" · **open buy** {k(buy)} → target {k(tgt)} · {_net_now(latest.get(cid, m[2]), buy):+.1f}% net now"
            lines.append(line)
    # -- how the alerts did
    since = now - hours * 3600
    sc, first = {}, set()
    for cid, kind, ts, price in db.execute("select card_id, kind, ts, price from alerts where ts>=? and ts<=? "
                                           "order by ts", (since, now - 3600)):
        if cid in latest and price > 0 and kind in ("flashdip", "flashcrash", "prem", "watch", "dip") \
                and (cid, kind) not in first:             # first alert per card, so re-posts do not count twice
            first.add((cid, kind))
            sc.setdefault(kind, []).append(_net_now(latest[cid], price))
    if sc:
        names = {"flashdip": "⚡ Fast Drop", "flashcrash": "💥 Fast crash", "prem": "💎 Premium",
                 "watch": "🎯 Watchlist buy", "dip": "📉 6 h dip"}
        lines += ["", "**Alerts of the last 12 h, if sold now at the floor** (first alert per card, older than 1 h; net after 5% tax + 1% haircut)"]
        for kind, v in sc.items():
            lines.append(f"{names[kind]}: {len(v)} alerts · avg `{statistics.mean(v):+.1f}%` · median `{statistics.median(v):+.1f}%` · "
                         f"{sum(1 for x in v if x > 0) / len(v) * 100:.0f}% in profit")
    # -- cards you hold
    try:
        held = held_cards(db)
    except Exception:
        held = {}
    hl = [(cid, b) for cid, b in held.items() if b and cid in latest and cid in meta]
    if hl:
        lines += ["", "**Cards you hold**"]
        for cid, b in hl:
            nm, kind, ov = meta[cid]
            tgt = PURCHASED_TARGETS.get(cid)
            lines.append(f"{nm} · {kind}: bought {k(b)} · floor {k(latest[cid])} · `{_net_now(latest[cid], b):+.1f}%` net if sold now"
                         + (f" · target {k(tgt)}" if tgt else ""))
    text = "\n".join(lines)
    return [{"title": f"🗞 {hours}-hour summary · {PLATFORM_LABEL}", "description": text[:DISCORD_DESC_MAX], "color": 0x95A5A6,
             "footer": {"text": "Medians of liquid cards ≥15k, unchained (each card vs its own price 12 h ago) · "
                                "alert results use today's floor, not what you could actually list at"}}]


# ---- bid sheet: sold-price reference per card, published for the userscript ------------
BID_SHEET_FILE = os.environ.get("FC_BID_SHEET", "bid_sheet.json")
BID_NETS = (3, 5, 8)             # target net profit % after tax + exit haircut
BID_MIN_SALES = 4                # fewer sales in 96 h: no reliable reference


def max_bid(sell: float, net_pct: float) -> int:
    """Highest buy price that still nets `net_pct` % when sold at `sell` (5% tax + exit haircut)."""
    return int(sell * (1 - EA_TAX) / (1 + (net_pct + EXIT_HAIRCUT_PCT) / 100))


def write_bid_sheet(db, cards, now: float) -> int:
    """bid_sheet.json: per card sold median, floor, sales rate and max bids. The workflow publishes it."""
    out = {}
    for c in cards:
        st = sm.sale_stats(db, c.card_id, now, 96, 24)
        if not st or st["n"] < BID_MIN_SALES:
            continue
        fair = int(st["fair"])
        out[c.card_id] = {"n": st["n"], "n24": st["n24"], "fair": fair, "floor": c.price,
                          "sig": round(st["sigma_pct"], 1),
                          "bid": [max_bid(fair, x) for x in BID_NETS]}
    if not out:
        return 0
    import json as _j
    tmp = BID_SHEET_FILE + ".tmp"
    with open(tmp, "w") as f:
        _j.dump({"ts": int(now), "nets": list(BID_NETS), "cards": out}, f, separators=(",", ":"))
    os.replace(tmp, BID_SHEET_FILE)
    return len(out)


HISTORY_FILE = os.environ.get("FC_HISTORY_FILE", "history.json")
CHART_DAYS = 5
CHART_PAGE = "https://{owner}.github.io/{repo}/chart.html?card={cid}"


def chart_url(cid: str) -> str:
    owner, _, repo = (os.environ.get("GITHUB_REPOSITORY") or "Art-of-FUgue/Contrapunctus_XII_FUT_Trader").partition("/")
    return CHART_PAGE.format(owner=owner.lower(), repo=repo, cid=cid)


def write_history(db, now: float) -> int:
    """history.json: hourly floor (low / high / average) and inferred sales of every card for the last
    CHART_DAYS days. The interactive chart page (docs/chart.html) reads it from the data branch."""
    t0 = now - CHART_DAYS * 86400
    h0 = int(t0 // 3600)
    n_h = int(now // 3600) - h0 + 1
    cards: dict[str, dict] = {}
    for cid, h, lo, hi, av in db.execute(
            "select card_id, cast(ts/3600 as int), min(price), max(price), avg(price) from prices "
            "where ts>=? group by card_id, cast(ts/3600 as int)", (t0,)):
        c = cards.get(cid)
        if c is None:
            c = cards[cid] = {"lo": [None] * n_h, "hi": [None] * n_h, "av": [None] * n_h}
        i = h - h0
        if 0 <= i < n_h:
            c["lo"][i], c["hi"][i], c["av"][i] = lo, hi, int(av)
    for cid, ht, pr in db.execute("select card_id, hour_ts, price from prices_hourly where hour_ts>=?", (t0,)):
        c = cards.get(cid)                                 # older hours: only the one stored hourly price
        if c is None:
            c = cards[cid] = {"lo": [None] * n_h, "hi": [None] * n_h, "av": [None] * n_h}
        i = int(ht // 3600) - h0
        if c is not None and 0 <= i < n_h and c["av"][i] is None:
            c["lo"][i] = c["hi"][i] = c["av"][i] = pr
    for cid, ts, pr in db.execute("select card_id, ts, price from sales_inferred where kind='sale' and ts>=? order by ts", (t0,)):
        if cid in cards:
            cards[cid].setdefault("s", []).append([int(ts), pr])
    for cid, c in cards.items():
        st = sm.sale_stats(db, cid, now, 96, 24)
        c["f"] = int(st["fair"]) if st and st["n"] >= BID_MIN_SALES else None
        c["l"] = _card_label(cid)
        if not c.get("s"):
            c.pop("s", None)
    if not cards:
        return 0
    tmp = HISTORY_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump({"ts": int(now), "t0": h0, "cards": cards}, f, separators=(",", ":"))
    os.replace(tmp, HISTORY_FILE)
    return len(cards)


def _write_history_safe(db) -> None:
    try:
        print(f"[info] history.json: {write_history(db, time.time())} cards")
    except Exception as e:
        print(f"[warn] history.json failed: {e}")


def maybe_post_summary(db, now: float, dry_run: bool) -> None:
    """Post the summary at the Austin hours in FC_SUMMARY_HOURS (default 7 and 19), once per slot."""
    if not SUMMARY_HOURS.strip():
        return
    from zoneinfo import ZoneInfo
    import datetime as _dt
    loc = _dt.datetime.fromtimestamp(now, ZoneInfo(TIMEZONE))
    hrs = {int(x) for x in SUMMARY_HOURS.split(",") if x.strip()}
    last = get_meta(db, "summary_post_ts")
    if loc.hour not in hrs or (last and now - float(last) < 10 * 3600):
        return
    embeds = build_summary(db, now)
    if embeds:
        post(embeds, dry_run)
        set_meta(db, "summary_post_ts", now)


# ---- card behaviour types + weekly/daily rhythm -> buy windows ----------------------
BEHAVIOURS = ["Active", "Mixed", "Quiet"]
BEH_ACTIVE_MAX_STAY = 0.30           # floor unchanged in <=30% of updates -> Active
BEH_QUIET_MIN_STAY = 0.60            # floor unchanged in >=60% of updates -> Quiet
BEH_MIN_SNAPSHOTS = 40
RHYTHM_SEGMENTS = ["All specials"] + BEHAVIOURS
INDEX_RET_KEEP_DAYS = HISTORY_DAYS
WINDOWS_POST_HOURS = float(os.environ.get("FC_WINDOWS_POST_HOURS", "0"))   # 0 = never post (data is still collected)
RHYTHM_WEEKLY_MIN_DAYS = 21          # data span before the hour-of-week pattern is used
RHYTHM_MIN_OBS = 3                   # observations per hour bin


def card_behaviour(db, now: float) -> dict:
    """Active = floor changes almost every update (busy, thin pile); Quiet = floor holds
    (deep pile or little trading); Mixed in between. From the raw snapshots of the last 26 h."""
    out, cur, ps = {}, None, []

    def flush():
        if cur is not None and len(ps) >= BEH_MIN_SNAPSHOTS and statistics.median(ps) >= INDEX_MIN_PRICE:
            same = sum(1 for a, b in zip(ps, ps[1:]) if a == b) / (len(ps) - 1)
            out[cur] = ("Active" if same <= BEH_ACTIVE_MAX_STAY
                        else "Quiet" if same >= BEH_QUIET_MIN_STAY else "Mixed")
    for cid, price in db.execute("select card_id, price from prices where ts>=? order by card_id, ts",
                                 (now - RAW_HOURS * 3600,)):
        if cid != cur:
            flush()
            cur, ps = cid, []
        ps.append(price)
    flush()
    return out


def _hourly_px(db, since: float) -> dict:
    """card -> {hour number: median price in that hour}, from raw snapshots over hourly medians."""
    per: dict = {}
    for cid, h, price in db.execute("select card_id, hour_ts, price from prices_hourly where hour_ts>=?", (since,)):
        per.setdefault(cid, {}).setdefault(int(h // 3600), []).append(price)
    raw: dict = {}
    for cid, ts, price in db.execute("select card_id, ts, price from prices where ts>=?", (since,)):
        raw.setdefault(cid, {}).setdefault(int(ts // 3600), []).append(price)
    for cid, hrs in raw.items():
        per.setdefault(cid, {}).update(hrs)
    return {cid: {h: statistics.median(v) for h, v in hrs.items()} for cid, hrs in per.items()}


def record_index_hours(db, now: float) -> int:
    """Append the hourly return of every segment and behaviour type for each finished hour not
    recorded yet (the first call back-fills what the price history holds). Permanent, tiny."""
    cur_hour = int(now // 3600)
    last = db.execute("select max(hour_ts) from index_ret").fetchone()[0]
    first = int(last // 3600) + 1 if last else cur_hour - 118
    if first >= cur_hour:
        return 0
    players, holo = _load_players(), _load_holo(_load_players())
    seg_of = {str(eid): _index_segment(row["rarityName"] + (" 🃏 Holo" if eid in holo else ""))
              for eid, row in players.items()}
    beh = card_behaviour(db, now)
    px = {c: h for c, h in _hourly_px(db, (first - 1) * 3600).items() if c in seg_of}
    rows = []
    for h in range(first, cur_hour):
        prev = h - 1
        rets = {seg: [] for seg in INDEX_SEGMENTS + BEHAVIOURS}
        for cid, hrs in px.items():
            a, b = hrs.get(prev), hrs.get(h)
            if a and b and a >= INDEX_MIN_PRICE and b >= INDEX_MIN_PRICE:
                r = max(-0.4, min(0.4, b / a - 1))
                rets["All specials"].append(r)
                rets[seg_of[cid]].append(r)
                if cid in beh:
                    rets[beh[cid]].append(r)
        for seg, rs in rets.items():
            if len(rs) >= INDEX_MIN_CARDS:
                rs.sort()
                cut = len(rs) // 10
                rs = rs[cut:len(rs) - cut] or rs
                rows.append((seg, h * 3600, statistics.mean(rs), len(rs)))
    db.executemany("insert or ignore into index_ret values (?,?,?,?)", rows)
    db.execute("delete from index_ret where hour_ts < ?", (now - INDEX_RET_KEEP_DAYS * 86400,))
    db.commit()
    return len(rows)


def rhythm(db, seg: str, now: float):
    """Typical detrended % move per hour of the day (or of the week once there are 3 weeks),
    in Austin time. Returns None with too little history."""
    from zoneinfo import ZoneInfo
    import datetime as _dt
    tz = ZoneInfo(TIMEZONE)
    rows = db.execute("select hour_ts, ret from index_ret where seg=? order by hour_ts", (seg,)).fetchall()
    if len(rows) < 48:
        return None
    span_days = (rows[-1][0] - rows[0][0]) / 86400
    overall = statistics.mean(r for _, r in rows)
    weekly = span_days >= RHYTHM_WEEKLY_MIN_DAYS
    bins: dict = {}
    for t, r in rows:
        d = _dt.datetime.fromtimestamp(t, tz)
        key = (d.weekday(), d.hour) if weekly else (0, d.hour)
        bins.setdefault(key, []).append((r - overall) * 100)
    if weekly and any(len(v) < RHYTHM_MIN_OBS for v in bins.values()):
        weekly = False                                    # fall back to the daily pattern
        bins = {}
        for t, r in rows:
            d = _dt.datetime.fromtimestamp(t, tz)
            bins.setdefault((0, d.hour), []).append((r - overall) * 100)
    mean = {k_: statistics.mean(v) for k_, v in bins.items()}
    se = {k_: (statistics.stdev(v) / len(v) ** 0.5 if len(v) > 1 else 9.9) for k_, v in bins.items()}
    n = {k_: len(v) for k_, v in bins.items()}
    return {"weekly": weekly, "mean": mean, "se": se, "n": n, "days": span_days}


def buy_windows(db, seg: str, now: float):
    """For the next 24 local hours: cheapest hour (lowest point of the typical cycle) and the
    best entry hour (largest typical gain over the following 3 h), with how sure the data is."""
    prof = rhythm(db, seg, now)
    if not prof:
        return None
    from zoneinfo import ZoneInfo
    import datetime as _dt
    tz = ZoneInfo(TIMEZONE)
    start = _dt.datetime.fromtimestamp(now, tz).replace(minute=0, second=0, microsecond=0)
    hours = [start + _dt.timedelta(hours=i) for i in range(1, 49)]      # 48 h so we can look ahead

    def key(d):
        return (d.weekday(), d.hour) if prof["weekly"] else (0, d.hour)
    m = [prof["mean"].get(key(d), 0.0) for d in hours]
    e = [prof["se"].get(key(d), 9.9) for d in hours]
    level, acc = [], 0.0
    for x in m[:24]:
        acc += x
        level.append(acc)
    low_i = min(range(24), key=lambda i: level[i])
    gains = [(sum(m[i + 1:i + 4]), (sum(x * x for x in e[i + 1:i + 4])) ** 0.5, i) for i in range(24)]
    g, se_g, gi = max(gains)
    return {"low": hours[low_i], "entry": hours[gi], "gain": g, "gain_se": se_g,
            "weekly": prof["weekly"], "days": prof["days"], "swing": max(level) - min(level)}


def _hr(d) -> str:
    return d.strftime("%a ") + d.strftime("%I %p").lstrip("0").lower()


def build_buy_windows(db, now: float) -> list[dict]:
    rows, conf = [], None
    for seg in RHYTHM_SEGMENTS:
        w = buy_windows(db, seg, now)
        if not w:
            continue
        conf = conf or w
        sure = "" if w["gain_se"] and abs(w["gain"]) >= 2.5 * w["gain_se"] else " (weak)"
        rows.append(f"{seg:13}{_hr(w['low']):>10}   {_hr(w['entry']):>10}  {w['gain']:+.2f}%{sure}")
    if not rows:
        return []
    beh = card_behaviour(db, now)
    counts = {b: sum(1 for v in beh.values() if v == b) for b in BEHAVIOURS}
    kind = (f"weekly pattern, {conf['days'] / 7:.1f} weeks of data" if conf["weekly"]
            else f"daily pattern only, {conf['days']:.1f} days of data - preliminary, the weekly pattern needs 3+ weeks")
    lines = [f"⏱ Next 24 h in **Austin time** · based on the {kind}", "```",
             f"{'':13}{'cheapest':>10}   {'best entry':>10}  gain over next 3 h", *rows, "```",
             "Active = floor moves almost every update (busy) · Quiet = floor holds (deep pile or little trading) · "
             "Mixed in between",
             "Cards: " + " · ".join(f"{b} {counts[b]}" for b in BEHAVIOURS)]
    return [{"title": f"🕒 Buy Windows · next 24 h · {PLATFORM_LABEL}", "description": "\n".join(lines),
             "color": 0x1ABC9C,
             "footer": {"text": "Typical hourly drift per card type, trend removed · a guide to timing, not a signal; "
                                "(weak) = within the noise"}}]


def maybe_post_buy_windows(db, now: float, dry_run: bool) -> None:
    if WINDOWS_POST_HOURS <= 0:
        return
    last = get_meta(db, "windows_post_ts")
    if last and now - float(last) < WINDOWS_POST_HOURS * 3600 - 120:
        return
    embeds = build_buy_windows(db, now)
    if embeds:
        post(embeds, dry_run)
        set_meta(db, "windows_post_ts", now)


# ---- dip-event ledger: every candidate dip + what happened next (the long record) ----------
EVENT_DIP_PCT = 8.0              # price this far below the card's 24 h median opens an event
EVENT_COOLDOWN_H = 6             # one event per card per episode
EVENT_MIN_PRICE = 10_000
# outcome columns: (column, seconds after the event, snapshot tolerance in seconds)
EVENT_HORIZONS = (("xm15", 900, 420), ("xm60", 3600, 600), ("x3", 3 * 3600, 1200),
                  ("x6", 6 * 3600, 1200), ("x12", 12 * 3600, 1200))
BEST_WINDOW_H = 3                # best3 = best exit price (15-minute medians) within this many hours
EVENT_KEEP_DAYS = HISTORY_DAYS


def _behaviour_cached(db, now: float) -> dict:
    hour = int(now // 3600)
    c = _cache.get("beh")
    if not c or c[0] != hour:
        _cache["beh"] = (hour, card_behaviour(db, now))
    return _cache["beh"][1]


def prune_active_sales(db, cards, now: float) -> int:
    """Active cards that are not Icons/Heroes keep inferred sales only as long as the raw floor
    snapshots (RAW_HOURS); their floor path already tells the story. Premium cards and Mixed/Quiet
    cards keep the full SALES_RAW_DAYS. Runs at most once an hour."""
    last = get_meta(db, "active_prune_ts")
    if last and now - float(last) < 3600:
        return 0
    beh = _behaviour_cached(db, now)
    ids = [c.card_id for c in cards if beh.get(c.card_id) == "Active" and not _is_premium(c)]
    n = 0
    cut = now - RAW_HOURS * 3600
    for i in range(0, len(ids), 500):
        part = ids[i:i + 500]
        marks = ",".join("?" * len(part))
        n += db.execute(f"delete from sales_inferred where ts < ? and card_id in ({marks})",
                        (cut, *part)).rowcount
    db.commit()
    set_meta(db, "active_prune_ts", now)
    return n


def record_dip_events(db, cards, stats: dict, adj24: dict, skip: set, now: float) -> int:
    """Log each card that sits EVENT_DIP_PCT+ below its 24 h median, once per episode, with the
    situation at that moment (type, depth, market move, whether the dip persisted for two
    updates, sold fair value, a nearby inferred sale). Outcomes are filled in later."""
    from zoneinfo import ZoneInfo
    import datetime as _dt
    beh = _behaviour_cached(db, now)
    prev_ts = db.execute("select max(ts) from prices").fetchone()[0]
    prev = dict(db.execute("select card_id, price from prices where ts=?", (prev_ts,))) if prev_ts else {}
    loc = _dt.datetime.fromtimestamp(now, ZoneInfo(TIMEZONE))
    n = 0
    for c in cards:
        if c.card_id in skip or c.price < EVENT_MIN_PRICE:
            continue
        s_ = stats.get(c.card_id)
        if not s_ or s_["usual"] <= 0:
            continue
        dip = (c.price / s_["usual"] - 1) * 100
        if dip > -EVENT_DIP_PCT:
            continue
        persist = 1 if prev.get(c.card_id, 10 ** 12) <= s_["usual"] * (1 - EVENT_DIP_PCT / 100) else 0
        last = db.execute("select ts, persist from dip_events where card_id=? order by ts desc limit 1",
                          (c.card_id,)).fetchone()
        if last and now - last[0] < EVENT_COOLDOWN_H * 3600 and not (persist and not last[1]):
            continue                                   # same episode (unless it now persisted)
        st = sm.sale_stats(db, c.card_id, now, 96, 24)
        fair = int(st["fair"]) if st and st["n"] >= 4 else None
        near = db.execute("select count(*) from sales_inferred where card_id=? and kind='sale' "
                          "and ts>=? and price<=?", (c.card_id, now - 1800, c.price * 1.01)).fetchone()[0]
        mkt = adj24.get(rgroup(c), 0.0)
        typ = beh.get(c.card_id, "?")
        cur = db.execute("insert into dip_events(card_id, ts, price, usual, dip, mkt, typ, seg, band, persist, "
                         "fair, sale_near, wd, hr, d6) values (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                         (c.card_id, now, c.price, int(s_["usual"]), dip, mkt,
                          typ, _index_segment(c.kind), price_band(c.price), persist,
                          fair, near, loc.weekday(), loc.hour,
                          (c.price / s_["ref"] - 1) * 100 if s_.get("ref") else None))
        try:
            v = judge_dip(db, typ, dip, mkt, persist)       # shadow verdict, logged and never posted
            db.execute("update dip_events set verdict=?, v_h=?, v_n=?, v_mean=?, v_lb=?, v_win=?, v_lvl=? "
                       "where id=?", (v["verdict"], v["h"], v["n"], v["mean"], v["lb"], v["win"], v["lvl"],
                                      cur.lastrowid))
        except Exception as e:
            print(f"[warn] dip scorer failed: {e}")
        n += 1
    db.execute("delete from dip_events where ts < ?", (now - EVENT_KEEP_DAYS * 86400,))
    db.commit()
    return n


def _net_pct(sell: float, buy: float) -> float:
    """Net result in % of buying at `buy` and selling at `sell`, after 5% tax and the exit haircut."""
    return (sell * (1 - EA_TAX) / buy - 1) * 100 - EXIT_HAIRCUT_PCT


def resolve_dip_events(db, now: float) -> int:
    """Fill in each event's net result (after 5% tax and the exit haircut, in %) once the horizon
    has passed: 15 min, 1 h, 3 h, 6 h, 12 h, plus best3 = the best 15-minute median in the first
    3 hours (what a patient seller could have got). 999 marks a horizon whose price is missing."""
    done = 0
    for col, secs, tol in EVENT_HORIZONS:
        rows = db.execute(f"select id, card_id, ts, price from dip_events where {col} is null "
                          f"and ts + ? <= ?", (secs + tol, now)).fetchall()
        for eid, cid, ts, price in rows:
            t = ts + secs
            px = [r[0] for r in db.execute("select price from prices where card_id=? and ts between ? and ?",
                                           (cid, t - tol, t + tol))]
            if px:
                val = _net_pct(statistics.median(px), price)
            elif now - t > 2 * 3600:
                val = 999.0                                # no snapshot near that time, give up
            else:
                continue
            db.execute(f"update dip_events set {col}=? where id=?", (val, eid))
            done += 1
    span = BEST_WINDOW_H * 3600
    rows = db.execute("select id, card_id, ts, price from dip_events where best3 is null and ts + ? <= ?",
                      (span + 1200, now)).fetchall()
    for eid, cid, ts, price in rows:
        bins: dict = {}
        for t, p in db.execute("select ts, price from prices where card_id=? and ts > ? and ts <= ?",
                               (cid, ts, ts + span)):
            bins.setdefault(int((t - ts) // 900), []).append(p)
        if bins:
            val = _net_pct(max(statistics.median(v) for v in bins.values()), price)
        elif now - ts > span + 2 * 3600:
            val = 999.0
        else:
            continue
        db.execute("update dip_events set best3=? where id=?", (val, eid))
        done += 1
    db.commit()
    return done


# ---- dip scorer: judge a dip by what similar past dips actually returned ------------------
SCORER_MIN_N = int(os.environ.get("FC_SCORER_MIN_N", "30"))   # similar past events needed at a horizon
SCORER_MIN_WIN = 0.55            # share of similar events that ended in profit, for a BUY
SCORER_Z = 2.5                   # strict lower bound: the best of 4 horizons is picked, so a plain 95% would pass too much noise
SCORE_HORIZONS = (("xm15", "15 min"), ("xm60", "1 h"), ("x3", "3 h"), ("x6", "6 h"))
FALLING_MKT_PCT = -2.0           # the card's group is "falling" when it is down this much over 24 h


def _depth_bin(dip: float) -> str:
    a = abs(dip)
    return "8-12" if a < 12 else "12-20" if a < 20 else "20+"


def _depth_sql(b: str) -> tuple[float, float]:
    return {"8-12": (0.0, 12.0), "12-20": (12.0, 20.0), "20+": (20.0, 1e9)}[b]


def _winsor(v: list, lo_q: float = 0.05, hi_q: float = 0.95) -> list:
    if len(v) < 10:
        return v
    s = sorted(v)
    lo, hi = s[int(lo_q * (len(s) - 1))], s[int(hi_q * (len(s) - 1))]
    return [min(max(x, lo), hi) for x in v]


def _bound(vals: list) -> dict | None:
    """Mean of the winsorized net results, its one-sided 95% lower bound and the win rate."""
    vals = [x for x in vals if x is not None and x < 900]
    if len(vals) < 2:
        return None
    w = _winsor(vals)
    sd = statistics.pstdev(vals) or 1e-9               # spread of the raw results, outliers included
    m = statistics.mean(w)
    return {"n": len(vals), "mean": m, "lb": m - SCORER_Z * sd / math.sqrt(len(vals)),
            "win": sum(1 for x in vals if x > 0) / len(vals), "median": statistics.median(vals)}


def judge_dip(db, typ: str, dip: float, mkt: float, persist: int) -> dict:
    """Verdict for a dip from the past events most like it (same behaviour type, depth band,
    persistence, market direction). Looks for the most specific group that has SCORER_MIN_N resolved
    events at some horizon, then says:
      BUY      a horizon whose lower confidence bound is above zero net, with a win rate >= SCORER_MIN_WIN
      WATCH    similar dips were profitable on average but not reliably
      SKIP     similar dips lost on average
      LEARNING not enough similar past events yet."""
    lo, hi = _depth_sql(_depth_bin(dip))
    falling = 1 if mkt <= FALLING_MKT_PCT else 0
    levels = [
        ("typ=? and abs(dip)>=? and abs(dip)<? and persist=? and (mkt<=?)=?", (typ, lo, hi, persist, FALLING_MKT_PCT, falling)),
        ("typ=? and abs(dip)>=? and abs(dip)<? and persist=?", (typ, lo, hi, persist)),
        ("typ=? and abs(dip)>=? and abs(dip)<?", (typ, lo, hi)),
    ]                            # never mixes behaviour types: Active dips say nothing about Quiet ones
    for lvl, (where, args) in enumerate(levels):
        found = []
        for col, label in SCORE_HORIZONS:
            vals = [r[0] for r in db.execute(f"select {col} from dip_events where {where} and {col} is not null "
                                             f"and {col}<900", args)]
            st_ = _bound(vals)
            if st_ and st_["n"] >= SCORER_MIN_N:
                found.append((label, st_))
        if not found:
            continue
        top = max(found, key=lambda x: x[1]["lb"])
        verdict = ("BUY" if top[1]["lb"] > 0 and top[1]["win"] >= SCORER_MIN_WIN
                   else "WATCH" if max(f_[1]["mean"] for f_ in found) > 0 else "SKIP")
        return {"verdict": verdict, "h": top[0], "n": top[1]["n"], "mean": top[1]["mean"],
                "lb": top[1]["lb"], "win": top[1]["win"], "lvl": lvl}
    return {"verdict": "LEARNING", "h": None, "n": 0, "mean": None, "lb": None, "win": None, "lvl": None}


def scorer_report(db, now: float) -> list[dict]:
    """Scoreboard of the shadow verdicts: what each verdict group actually returned (net, after tax)."""
    rows = db.execute("select verdict, xm15, xm60, x3, best3 from dip_events where verdict is not null "
                      "and xm60 is not null and xm60 < 900").fetchall()
    if not rows:
        return []
    groups = {}
    for verdict, a, b, c, d in rows:
        for key in (verdict, "ALL dips"):
            groups.setdefault(key, []).append((a, b, c, d))

    def fmt(v):
        v = [x for x in v if x is not None and x < 900]
        if len(v) < 3:
            return "   –    "
        return f"{statistics.median(v):+5.1f}% {100 * sum(1 for x in v if x > 0) / len(v):3.0f}%"
    lines = ["```", f"{'verdict':9s}{'n':>5s}  {'15 min':>10s}  {'1 h':>10s}  {'3 h':>10s}  {'best 3h':>10s}",
             "median net after tax · share in profit"]
    for key in ("BUY", "WATCH", "SKIP", "LEARNING", "ALL dips"):
        g = groups.get(key)
        if not g:
            continue
        lines.append(f"{key:9s}{len(g):5d}  " + "  ".join(f"{fmt([r[i] for r in g]):>10s}" for i in range(4)))
    lines.append("```")
    total = db.execute("select count(*) from dip_events").fetchone()[0]
    done = db.execute("select count(*) from dip_events where xm60 is not null and xm60<900").fetchone()[0]
    lines.append(f"Events logged **{total}** · with a 1 h result **{done}** · a BUY needs "
                 f"≥{SCORER_MIN_N} similar past events, a lower bound above 0 and ≥{SCORER_MIN_WIN * 100:.0f}% wins")
    return [{"title": f"🧪 Dip Scorer · shadow scoreboard · {PLATFORM_LABEL}",
             "description": "\n".join(lines), "color": 0x1ABC9C,
             "footer": {"text": "Shadow mode: verdicts are logged, never posted as buy alerts"}}]


SCORER_POST_HOURS = float(os.environ.get("FC_SCORER_POST_HOURS", "0"))   # 0 = never post the scoreboard


def maybe_post_scorer(db, now: float, dry_run: bool) -> None:
    if SCORER_POST_HOURS <= 0:
        return
    last = get_meta(db, "scorer_post_ts")
    if last and now - float(last) < SCORER_POST_HOURS * 3600 - 120:
        return
    embeds = scorer_report(db, now)
    if embeds:
        post(embeds, dry_run)
        set_meta(db, "scorer_post_ts", now)


# ------------------------------------------------------------------- scan --
def _is_premium(card: Card) -> bool:
    """True for Icons and Heroes (matched on words in the rarity name)."""
    kind = card.kind.lower()
    return any(word in kind for word in PREMIUM_WORDS)


# Premium list: Icons/Heroes (and their holos) above PREMIUM_ICON_HERO_MIN, plus any other
# special card (promo, TOTW ... and their holos) above PREMIUM_PROMO_MIN. These cards get the
# sale-based premium dip detector only and are left out of the other dip posts.
PREMIUM_ICON_HERO_MIN = parse_price(os.environ.get("FC_PREMIUM_ICON_HERO_MIN", 100_000))
PREMIUM_PROMO_MIN = parse_price(os.environ.get("FC_PREMIUM_PROMO_MIN", 300_000))


PREMIUM_LIQUID_MIN_SALES = int(os.environ.get("FC_PREMIUM_LIQUID_MIN_SALES", "20"))   # sales in 4 days
_LIQUID_CARDS: set = set()       # cards with at least that many inferred sales; refreshed every scan


# ---- thin cards: erratic floors with few real sales are left out of the drop alerts ----------
THIN_MIN_SALES = int(os.environ.get("FC_THIN_MIN_SALES", "15"))     # inferred sales in 4 days
THIN_MAX_SPREAD_PCT = float(os.environ.get("FC_THIN_MAX_SPREAD", "60"))   # 24 h floor p10-p90 over median
THIN_FLOOR_OVER_SOLD = 2.0         # floor above this multiple of its 4-day sold median is not a real price


def thin_cards(db, now: float) -> set:
    """Cards that should not raise drop alerts: fewer than THIN_MIN_SALES inferred sales in 4 days, or
    a floor so erratic (p10-p90 of the last 24 h wider than THIN_MAX_SPREAD_PCT of its median) that a
    'dip' is just a stray listing. Cached for 10 minutes."""
    c = _cache.get("thin")
    if c and now - c[0] < 600:
        return c[1]
    prices_sold: dict = {}
    for cid, price in db.execute("select card_id, price from sales_inferred where kind='sale' and ts>=?",
                                 (now - PREMIUM_SALE_WINDOW_H * 3600,)):
        prices_sold.setdefault(cid, []).append(price)
    sales = {cid: len(v) for cid, v in prices_sold.items()}
    thin: set = set()
    # floor far above anything the card sells for: the cheap listings are gone and what is left is not the market
    for cid, price in db.execute("select card_id, price from prices where ts=(select max(ts) from prices)"):
        v = prices_sold.get(cid)
        if v and len(v) >= 10 and price > THIN_FLOOR_OVER_SOLD * statistics.median(v):
            thin.add(cid)
    seen: set = set()
    cur, buf = None, []

    def close():
        if cur is None or len(buf) < 50:
            return
        seen.add(cur)
        med = statistics.median(buf)
        spread = (buf[9 * len(buf) // 10] - buf[len(buf) // 10]) / med * 100 if med else 0
        if sales.get(cur, 0) < THIN_MIN_SALES or spread > THIN_MAX_SPREAD_PCT:
            thin.add(cur)
    for cid, price in db.execute("select card_id, price from prices where ts>=? order by card_id, price",
                                 (now - 86400,)):
        if cid != cur:
            close()
            cur, buf = cid, []
        buf.append(price)
    close()
    _cache["thin"] = (now, thin)
    return thin


def refresh_liquid_cards(db, now: float) -> None:
    global _LIQUID_CARDS
    rows = db.execute("select card_id from sales_inferred where kind='sale' and ts>=? group by card_id "
                      "having count(*)>=?", (now - PREMIUM_SALE_WINDOW_H * 3600, PREMIUM_LIQUID_MIN_SALES))
    _LIQUID_CARDS = {r[0] for r in rows}


def _in_premium_list(card: Card, usual: float | None = None) -> bool:
    """Judged on the higher of the current price and its 24 h median, so a card that
    dips below the threshold stays in the premium list instead of dropping out of it."""
    floor = PREMIUM_ICON_HERO_MIN if _is_premium(card) else PREMIUM_PROMO_MIN
    value = max(card.price, usual or 0)
    if value >= floor:
        return True
    # a well-traded card of 100k+ has plenty of sold prices to judge by, whatever its promo
    return value >= PREMIUM_ICON_HERO_MIN and card.card_id in _LIQUID_CARDS


def _is_totw(card: Card) -> bool:
    kind = card.kind.lower()
    return "team of the week" in kind or kind.startswith("totw")


def _is_totw_fodder(card: Card) -> bool:
    """True for TOTW cards below the minimum price threshold.

    These cards tend to sit at EA's minimum price and generate spurious
    min-price fluctuation alerts that add noise without actionable signal.
    """
    return _is_totw(card) and card.price < TOTW_MIN_PRICE


def _sell_text(d: dict) -> str:
    p = d.get("sellp")
    return f" · {p * 100:.0f}% sell ≤{SCORE_HORIZON}h" if p is not None else ""


# ---- market-wide move (peer group) -----------------------------------------
MARKET_MIN_GROUP = 8             # peers needed before a group move is subtracted


def rgroup(c: Card) -> str:
    base = "premium" if _is_premium(c) else "totw" if _is_totw(c) else "promo"
    return base + (" holo" if "holo" in c.kind.lower() else "")


def _group_median(vals: dict) -> dict:
    return {g: (statistics.median(v) if len(v) >= MARKET_MIN_GROUP else 0.0)
            for g, v in vals.items()}


def market_moves(db, cards, stats: dict, skip: set):
    """Median % move per peer group: vs 6 h ref, vs 24 h median, vs last scan."""
    v6, v24, vf = {}, {}, {}
    last = dict(db.execute("select card_id, price from prices "
                           "where ts=(select max(ts) from prices)").fetchall())
    for c in cards:
        if c.card_id in skip:
            continue
        g = rgroup(c)
        s = stats.get(c.card_id)
        if s and s["ref"] > 0:
            v6.setdefault(g, []).append((c.price - s["ref"]) / s["ref"] * 100)
        if s and s["usual"] > 0:
            v24.setdefault(g, []).append((c.price - s["usual"]) / s["usual"] * 100)
        lp = last.get(c.card_id)
        if lp:
            vf.setdefault(g, []).append((c.price - lp) / lp * 100)
    raw_f = {g: statistics.median(v) for g, v in vf.items() if len(v) >= MARKET_MIN_GROUP}
    return _group_median(v6), _group_median(v24), _group_median(vf), raw_f



TIMEZONE = os.environ.get("FC_TIMEZONE", "America/Chicago")   # Austin; shown in notices and logs


def local_stamp(ts: float | None = None) -> str:
    """Clock time like '01:47:02 CDT' in TIMEZONE (UTC if the zone data is missing)."""
    try:
        from zoneinfo import ZoneInfo
        import datetime as _dt
        return _dt.datetime.fromtimestamp(time.time() if ts is None else ts,
                                          ZoneInfo(TIMEZONE)).strftime("%H:%M:%S %Z")
    except Exception:
        return time.strftime("%H:%M:%S", time.gmtime(ts)) + " UTC"


def time_slot(ts: float) -> str:
    t = time.gmtime(ts)
    return ("wkend " if t.tm_wday >= 5 else "wkday ") + ("00-06", "06-12", "12-18", "18-24")[t.tm_hour // 6] + "Z"


# ---- dip outcomes + similar-dip score -------------------------------------
SCORE_HORIZON = 3                # hours: the return the score is based on
OUTCOME_COOLDOWN_H = 6           # don't log the same card's dip again inside this
EXIT_HAIRCUT_PCT = 1.0           # exit below the floor (undercut) on top of the tax


def price_band(p: float) -> str:
    return ("<100k" if p < 100_000 else "100-500k" if p < 500_000
            else "500k-1.5M" if p < 1_500_000 else ">1.5M")


def depth_bin(d: float) -> str:
    d = abs(d)
    return "<10%" if d < 10 else "10-15%" if d < 15 else "15-25%" if d < 25 else "25%+"


def log_outcome(db, c: Card, dtype: str, rel: float, mkt: float, now: float) -> None:
    if db.execute("select 1 from outcomes where card_id=? and ts>=?",
                  (c.card_id, now - OUTCOME_COOLDOWN_H * 3600)).fetchone():
        return
    db.execute("insert into outcomes(card_id,kind,ts,price,depth,mkt,g,band,dbin,dtype,slot) "
               "values (?,?,?,?,?,?,?,?,?,?,?)",
               (c.card_id, c.kind, now, c.price, rel, mkt, rgroup(c),
                price_band(c.price), depth_bin(rel), dtype, time_slot(now)))


def resolve_outcomes(db, now: float) -> None:
    """Fill in the floor price 1/3/6 h after each logged dip (net of tax + haircut)."""
    rows = db.execute("select id, card_id, ts, price, r1, r3, r6 from outcomes where done=0").fetchall()
    for oid, cid, ts, price, *got in rows:
        vals = list(got)
        for i, h in enumerate((1, 3, 6)):
            target = ts + h * 3600
            if vals[i] is not None or now < target + 600:
                continue
            row = db.execute(
                "select price from prices where card_id=? and ts between ? and ? "
                "order by abs(ts-?) limit 1", (cid, target - 900, target + 1800, target)).fetchone()
            if row and price > 0:
                vals[i] = (row[0] * (1 - EA_TAX) - price) / price * 100 - EXIT_HAIRCUT_PCT
        done = 1 if (vals[2] is not None or now > ts + 8 * 3600) else 0
        db.execute("update outcomes set r1=?, r3=?, r6=?, done=? where id=?", (*vals, done, oid))
    db.commit()


def scan(db, cards: list[Card], now: float, watchlist: set[str] | None = None,
         spikes_on: bool = True, purchased: dict | None = None) -> list[dict]:
    dips, spikes, flash_spikes, flash_dips = [], [], [], []
    spikes_on = spikes_on and SPIKE_ALERTS
    premium_dips: list[tuple[Card, dict]] = []   # (card, stats) – own embed
    cards_map = {c.card_id: c for c in cards}
    muted_new = new_card_ids(db, now)
    watch = watchlist or set()
    try:
        refresh_liquid_cards(db, now)
    except Exception as e:
        print(f"[warn] liquid-card refresh failed: {e}")
    auto = auto_watch_ids(db, now)
    watch_hits: list = []
    watch_sells: list = []
    db.execute("delete from watch_positions where buy_ts < ?", (now - WATCH_POSITION_EXPIRE_HOURS * 3600,))
    if not WATCH_SELL:
        db.execute("delete from watch_positions")
    open_watch_positions = {r[0] for r in db.execute("select card_id from watch_positions")}
    stats = {c.card_id: card_stats(db, c, now) for c in cards
             if c.card_id not in muted_new and c.card_id not in watch}
    adj6, adj24, adjf, _ = market_moves(db, cards, stats, muted_new | watch)
    try:
        record_dip_events(db, cards, stats, adj24, muted_new | watch, now)   # long-term dip ledger
    except Exception as e:                                                    # never break a scan
        print(f"[warn] dip ledger failed: {e}")
    try:
        prune_active_sales(db, cards, now)
    except Exception as e:
        print(f"[warn] active sales prune failed: {e}")

    try:
        thin = thin_cards(db, now)
    except Exception as e:
        thin = set()
        print(f"[warn] thin-card filter failed: {e}")
    try:
        beh_types = _behaviour_cached(db, now)
    except Exception:
        beh_types = {}
    try:
        refresh_volume_cards(db, cards, now)
    except Exception as e:
        print(f"[warn] volume list refresh failed: {e}")
    vol_list = load_volume_list()
    for c in cards:
        if c.card_id in thin:
            continue                              # erratic floor / almost no sales: no drop alerts
        if c.card_id in watch or c.card_id in open_watch_positions:
            # watched cards skip the price/new-card filters and the normal lists;
            # they fire buy signals and sell signals to complete the trading cycle.
            s = watch_sell(db, c, now)
            if s:
                watch_sells.append((c, s))
            elif c.card_id in watch:
                d = watch_dip(db, c, now)
                if d:
                    watch_hits.append((c, d))
            continue
        if c.card_id in muted_new:
            continue                                  # released in the last few days
        # ── filter cards outside price range of interest ────────────────────
        if MIN_PRICE is not None and c.price < MIN_PRICE:
            continue
        if MAX_PRICE is not None and c.price > MAX_PRICE:
            continue

        # ── skip TOTW fodder at min price (noisy, no signal) ────────────────
        if _is_totw_fodder(c):
            continue

        in_premium = _in_premium_list(c, (stats.get(c.card_id) or {}).get("usual"))
        if in_premium:
            # ── premium path: dedicated dip detector (24 h, liquidity-gated) ─
            ps = card_premium_dip_stats(db, c, now, adj24.get(rgroup(c), 0.0))
            if ps is not None:
                premium_dips.append((c, ps))

            # Premium cards still participate in spike alerts (flash alerts skip them).
            # They are intentionally excluded from the general dip list to
            # avoid duplicate / lower-quality alerts for the same card.
            s = stats.get(c.card_id)
            if s and s["ref"] > 0:
                pct = (c.price - s["ref"]) / s["ref"] * 100
                if pct >= SPIKE_MIN_PCT:
                    spikes.append((c, s, pct))
        else:
            # ── standard path: 6h dip / spike ───────────────────────────────
            s = stats.get(c.card_id)
            if s and s["ref"] > 0:
                pct = (c.price - s["ref"]) / s["ref"] * 100
                m6 = adj6.get(rgroup(c), 0.0)
                rel = pct - m6                          # dip beyond the market's own move
                if rel <= -DIP_MIN_PCT and c.price < s["usual"] and c.price <= s["sales_avg"]:
                    dips.append((c, dict(s, mkt=m6, raw=pct), rel))
                if pct >= SPIKE_MIN_PCT:
                    spikes.append((c, s, pct))

        # ── micro-spike / dip / crash (last two snapshots) ───────────────────
        in_vol = c.card_id in vol_list
        if c.price >= FLASH_MIN_PRICE and (not in_premium or in_vol):
            f = card_flash_stats(db, c)
            if f and f["prev_price"] > 0:
                pct = (c.price - f["prev_price"]) / f["prev_price"] * 100
                mf = 0.0 if in_vol else adjf.get(rgroup(c), 0.0)   # volume list: raw drop, quick flips need no market adjustment
                rel = pct - mf
                f = dict(f, mkt=mf, raw=pct)
                if pct >= FLASH_SPIKE_PCT:
                    flash_spikes.append((c, f, pct))
                elif rel <= -(FAST_VOLUME_DIP_PCT if in_vol else FLASH_DIP_PCT):
                    sold = sm.sale_stats(db, c.card_id, now, PREMIUM_SALE_WINDOW_H, PREMIUM_HALFLIFE_H)
                    liquid = bool(sold) and (in_vol or sold["n24"] >= FAST_LIQUID_N24) and sold["fair"] > 0
                    if sold and (liquid or sold["n"] >= FAST_MIN_SALES) and sold["fair"] > 0:
                        under = (sold["fair"] - c.price) / sold["fair"] * 100
                        net_sold = (sold["fair"] * (1 - EA_TAX) / c.price - 1) * 100     # profit after tax if it sells at the sold price
                        if net_sold >= (FAST_LIQUID_MIN_NET if liquid else FAST_MIN_NET):
                            flash_dips.append((c, dict(f, vol=in_vol, under=under, liquid=liquid, tier=drop_tier(c, beh_types.get(c.card_id), under, sold["fair"])), rel))

    dips = fresh_dips(db, dips, now, "dip") if DIP6H_ALERTS else dips   # off: still scored and logged below
    flash_dips = fresh_dips(db, flash_dips, now, "flashdip")
    low_dips: list = []
    mkt_embeds: list = []
    try:
        if ADAPT_SHADOW:
            verdict = record_shadow(db, flash_dips, compute_regime(db, cards, now), now)
            if LOWCONF:                                   # what the adaptive rules would suppress is posted quietly
                keep = []
                for it in flash_dips:
                    ok, why = verdict.get(it[0].card_id, (True, ""))
                    (keep if ok else low_dips).append(it if ok else (*it, why))
                flash_dips = keep
    except Exception as e:
        print(f"[warn] shadow mode failed: {e}")
    premium_dips = fresh_dips(db, premium_dips, now, "prem")
    try:                                              # cards already in a slide: low-confidence list instead
        keep = []
        for it in flash_dips:
            why = falling_knife(db, it[0].card_id, now)
            (low_dips.append((*it, why)) if why else keep.append(it))
        flash_dips = keep
        keep = []
        for c, ps in premium_dips:
            why = falling_knife(db, c.card_id, now)
            if why:
                low_dips.append((c, {"vol": False}, ps.get("dip_pct", 0.0), "💎 premium · " + why))
            else:
                keep.append((c, ps))
        premium_dips = keep
    except Exception as e:
        print(f"[warn] knife guard failed: {e}")

    # chance of a sale within the horizon, and log each dip for later review (outcomes table)
    for items, dtype in ((dips, "6h"), (flash_dips, "micro")):
        for c, d, rel in items:
            d["sellp"] = sm.sell_prob(db, rgroup(c), price_band(c.price), SCORE_HORIZON, now)
            log_outcome(db, c, dtype, rel, d.get("mkt", 0.0), now)
    if not DIP6H_ALERTS:
        dips = []                                  # 6 h dips are logged to `outcomes` for research, not posted
    for c, d in premium_dips:
        if d.get("sellp") is None:
            d["sellp"] = sm.sell_prob(db, rgroup(c), price_band(c.price), SCORE_HORIZON, now)
        log_outcome(db, c, "prem", d["dip_pct"], d.get("mkt", 0.0), now)
    db.commit()

    if spikes_on:
        spikes = fresh_spikes(db, spikes, now, "spike")
        flash_spikes = fresh_spikes(db, flash_spikes, now, "flash")
    auto_watch_update(db, cards, now, muted_new | (watch - auto))   # auto picks are re-screened each time
    try:
        fill_facts(db, [c for c, *_ in dips] + [c for c, *_ in flash_dips] + [x[0] for x in low_dips] + [c for c, *_ in premium_dips]
                   + [c for c, *_ in watch_hits], beh_types, vol_list, watch | auto, now)
    except Exception as e:
        print(f"[warn] card facts failed: {e}")
    try:                                              # market state, predictor, and the market-aware drop requirement
        ms = market_state(db, cards, now)
        predict_market(db, ms, now)
        resolve_market(db, now)
        paused, pwhy, pemb = crash_breaker(db, ms, now)
        if pemb:
            mkt_embeds.append(pemb)
        ch6 = ms.get("ch6")
        keep = []
        for it in flash_dips:
            under = it[1].get("under")
            if paused:
                low_dips.append((*it, pwhy))
            elif DYN_K and ch6 is not None and ch6 <= DYN_START and under is not None and under < DYN_K * abs(ch6):
                low_dips.append((*it, f"market {ch6:+.1f}% in 6 h: needs {DYN_K:g}x that under 4-day sold "
                                      f"({under:.0f}% < {DYN_K * abs(ch6):.0f}%)"))
            else:
                keep.append(it)
        flash_dips = keep
    except Exception as e:
        print(f"[warn] market state failed: {e}")
    try:
        attach_calls(db, flash_dips, stats, now)
    except Exception as e:
        print(f"[warn] calls failed: {e}")
    embeds = (
        build_dips(dips)
        + (build_spikes(spikes) if spikes_on else [])
        + build_flashes(flash_spikes if spikes_on else [], flash_dips)
        + build_low_confidence(db, low_dips, now)
        + mkt_embeds
        + build_premium_dips(premium_dips)    # 💎 premium dips on the 24 h median fallback
    )

    # ── watchlist: buy signals and sell alerts for watched cards ─────────────
    embeds += build_watch_dips(watch_hits, auto)
    embeds += build_watch_sells(watch_sells, auto)

    # ── purchased list: spikes only for cards you hold ───────────────────────
    if purchased:
        embeds += build_owned_sells(owned_sells(db, cards_map, purchased, now))
        embeds += build_owned_spikes(owned_spikes(db, cards_map, purchased, now))

    # 🚨 premium below its 4-day sold price goes out LAST, so it sits at the bottom of the channel,
    # right where you look first
    embeds += build_premium_dips(premium_dips, hot=True)

    return embeds


DISCORD_DESC_MAX = 3900          # Discord rejects embed descriptions over 4096 chars


def split_embed(e: dict) -> list[dict]:
    """Split an embed whose description is too long into several, on line breaks."""
    desc = e.get("description", "")
    if len(desc) <= DISCORD_DESC_MAX:
        return [e]
    chunks, cur = [], ""
    for line in desc.split("\n"):
        if cur and len(cur) + len(line) + 1 > DISCORD_DESC_MAX:
            chunks.append(cur)
            cur = ""
        cur += ("\n" if cur else "") + line[:DISCORD_DESC_MAX]
    if cur:
        chunks.append(cur)
    out = []
    for i, ch in enumerate(chunks):
        part = dict(e, description=ch)
        if i:
            part["title"] = f"{e.get('title', '')} (cont. {i + 1}/{len(chunks)})"[:256]
            part.pop("thumbnail", None)
        out.append(part)
    return out


def send_discord(payload: dict) -> "requests.Response":
    """Post through the bot when it is configured (one identity for everything), else the webhook.
    If the bot call fails the message still goes out through the webhook."""
    if bot_on():
        try:
            r = _bot("POST", f"/channels/{BOT_CHANNEL}/messages", json=payload)
            if r is not None and r.ok:
                return r
            print(f"[warn] bot post failed ({getattr(r, 'status_code', '?')}): "
                  f"{getattr(r, 'text', '')[:200]} - using the webhook")
        except Exception as e:
            print(f"[warn] bot post failed ({e}) - using the webhook")
    return requests.post(WEBHOOK_URL, json=payload, timeout=10)


TRACK_FILLS = os.environ.get("FC_TRACK_FILLS", "1") != "0"      # drop alerts as one message per card, with reaction buttons
REACT_EMOJI = {"bought": "✅", "missed": "❌", "offline": "💤"}
_REACT_BY_EMOJI = {v: k_ for k_, v in REACT_EMOJI.items()}
for _em in ("✔️", "✔", "☑️", "☑", "🟢", "👍", "💰"):
    _REACT_BY_EMOJI[_em] = "bought"                       # other ticks and thumbs count as bought
for _em in ("✖️", "✖", "👎", "🚫", "🔴"):
    _REACT_BY_EMOJI[_em] = "missed"
_REACT_BY_EMOJI["😴"] = "offline"


def add_reactions(mid: str) -> bool:
    """Pre-add the three buttons so one tap is enough. False when the bot may not add reactions."""
    from urllib.parse import quote
    for em in (REACT_EMOJI["bought"], REACT_EMOJI["missed"]):            # no reaction at all = offline
        r = _bot("PUT", f"/channels/{BOT_CHANNEL}/messages/{mid}/reactions/{quote(em, safe='')}/@me")
        if r is None or r.status_code == 403:
            return False
        time.sleep(0.3)
    return True


def post(embeds: list[dict], dry_run: bool, db=None) -> None:
    tracked = 0
    for e0 in embeds:
        track = e0.pop("_track", None)
        for e in split_embed(e0):
            if dry_run:
                print(json.dumps(e, ensure_ascii=False, indent=2))
                continue
            r = send_discord({"embeds": [e]})
            if r.status_code == 400:                      # show what Discord objected to
                print(f"[error] Discord 400 for '{e.get('title')}': {r.text[:300]} "
                      f"(description {len(e.get('description', ''))} chars)")
            r.raise_for_status()
            if track and db is not None and bot_on():
                try:
                    mid = r.json().get("id")
                    if mid:
                        db.execute("insert or ignore into posts(msg_id, card_id, price, ts, kind, drop_pct, under) "
                                   "values (?,?,?,?,?,?,?)", (mid, track["card"], track["price"], time.time(),
                                                              track["kind"], track["drop"], track["under"]))
                        db.commit()
                        if tracked < 10 and get_meta(db, "react_perm") != "no":
                            tracked += 1
                            if not add_reactions(mid):
                                set_meta(db, "react_perm", "no")
                                _webhook_note(db, "react_note", "ℹ️ The bot cannot add reactions here (it needs the "
                                              "**Add Reactions** permission). Alerts can still be reacted to by hand: "
                                              "✅ bought · ❌ tried but missed (no reaction = offline).")
                except Exception as ex:
                    print(f"[warn] could not track post: {ex}")
            time.sleep(1)


def _send_long(text: str, ref_id: str | None = None, limit: int = 1900) -> None:
    """Bot reply of any length: Discord rejects a message over 2000 characters (and then nothing shows), so it is
    split on line breaks into parts that each fit; only the first part is a reply to the typed message."""
    parts, cur = [], ""
    for line in (text or "").split("\n"):
        while len(line) > limit:                       # a single very long line
            if cur:
                parts.append(cur)
                cur = ""
            parts.append(line[:limit])
            line = line[limit:]
        if cur and len(cur) + len(line) + 1 > limit:
            parts.append(cur)
            cur = ""
        cur += ("\n" if cur else "") + line
    if cur:
        parts.append(cur)
    for i, p in enumerate(parts or ["(nothing to show)"]):
        body = {"content": p, "allowed_mentions": {"parse": []}}
        if i == 0 and ref_id:
            body["message_reference"] = {"message_id": ref_id}
        r = _bot("POST", f"/channels/{BOT_CHANNEL}/messages", json=body)
        if r is not None and not r.ok:
            print(f"[warn] bot reply part {i + 1} failed ({r.status_code}): {r.text[:150]}")
        if i:
            time.sleep(0.5)


def read_reactions(db, now: float) -> None:
    """Your ✅ / ❌ / 💤 on recent drop alerts. ✅ logs the buy at the alert price (type the real price to correct it)
    and the bot confirms in the channel. The last 100 messages are read every scan, up to 500 (back to your oldest
    open alert) every 10 minutes, so a reaction on an alert from hours ago is still found."""
    if not bot_on():
        return
    rows = {r[0]: r for r in db.execute("select msg_id, card_id, price, ts, outcome, seen_ts from posts where ts >= ?",
                                         (now - 24 * 3600,))}
    db.execute("delete from posts where ts < ?", (now - 45 * 86400,))
    if not rows:
        return
    deep = now - float(get_meta(db, "react_deep") or 0) >= 600
    if deep:
        set_meta(db, "react_deep", now)
    oldest = min(int(i) for i in rows)
    msgs, before = [], None
    for _ in range(5 if deep else 1):
        r = _bot("GET", f"/channels/{BOT_CHANNEL}/messages", params={"limit": 100, **({"before": before} if before else {})})
        if r is None or not r.ok:
            break
        page = r.json()
        msgs += page
        if len(page) < 100 or int(page[-1]["id"]) <= oldest:
            break
        before = page[-1]["id"]
    held = held_cards(db)
    for m in msgs:
        row = rows.get(m.get("id"))
        if not row:
            continue
        mine = set()
        for rx in m.get("reactions") or []:
            name = (rx.get("emoji") or {}).get("name")
            if name in _REACT_BY_EMOJI and rx.get("count", 0) - (1 if rx.get("me") else 0) > 0:
                mine.add(_REACT_BY_EMOJI[name])
        cid = row[1]
        if not mine:                                  # reaction taken away: undo what it did
            if row[4]:
                db.execute("update posts set outcome=null, seen_ts=null where msg_id=?", (row[0],))
                if row[4] == "bought":
                    _unhold_reaction(db, cid, held)
        else:
            _apply_reaction(db, m, row, mine, held, now)
    db.commit()


def _unhold_reaction(db, cid: str, held: dict) -> None:
    """Drop a holding that a ✅ reaction created (not one you typed with `bought`)."""
    r = db.execute("select note from held where card_id=?", (cid,)).fetchone()
    if r and r[0] == "reaction":
        db.execute("delete from held where card_id=?", (cid,))
        held.pop(cid, None)
        print(f"[info] reaction removed: {cid} no longer held")
        try:
            _bot("POST", f"/channels/{BOT_CHANNEL}/messages",
                 json={"content": f"↩️ Reaction removed: **{_card_label(cid)}** is no longer tracked as held.",
                       "allowed_mentions": {"parse": []}})
        except Exception:
            pass


def _apply_reaction(db, m, row, mine, held, now) -> None:
    if True:
        out = "bought" if "bought" in mine else "missed" if "missed" in mine else "offline"
        if out == row[4]:
            return
        if row[4] == "bought" and out != "bought":    # changed ✅ to ❌ / 💤
            _unhold_reaction(db, row[1], held)
        db.execute("update posts set outcome=?, seen_ts=coalesce(seen_ts, ?) where msg_id=?", (out, now, row[0]))
        cid, price = row[1], row[2]
        if out == "bought" and cid not in held:
            ctx = buy_context(db, cid, price, now)
            db.execute("insert or replace into held(card_id, price, target, ts, ctx, note) values (?,?,?,?,?,?)",
                       (cid, price, None, now, json.dumps(ctx), "reaction"))
            held[cid] = price
            set_meta(db, "last_action", json.dumps({"t": "buy", "card": cid, "prev": None}))   # so `undo` works on it
            print(f"[info] reaction: bought {cid} at {price}")
            try:
                st = sm.sale_stats(db, cid, now, PREMIUM_SALE_WINDOW_H, PREMIUM_HALFLIFE_H)
                floor_t = price / (1 - EA_TAX) * (1 + OWNED_MIN_NET / 100)
                tgt = max(st["fair"], floor_t) if st and st["n"] >= 4 else floor_t
                _bot("POST", f"/channels/{BOT_CHANNEL}/messages",
                     json={"content": f"✅ Tracking **{_card_label(cid)}** · bought {k(price)} (the alert price) · sell alert at "
                                      f"**{k(int(tgt))}**. Paid something else? Type `bought {_card_label(cid).split(' · ')[0]}, <price>`. "
                                      f"`holding` lists everything you hold.",
                           "message_reference": {"message_id": row[0]}, "allowed_mentions": {"parse": []}})
            except Exception as e:
                print(f"[warn] reaction confirmation failed: {e}")


def fills_text(db, days: int = 14) -> str:
    now = time.time()
    rows = db.execute("select p.msg_id, p.card_id, p.ts, p.drop_pct, p.outcome, p.seen_ts, p.kind, "
                      "(select alive from shadow_alerts s where s.card_id=p.card_id and abs(s.ts-p.ts)<240 limit 1) "
                      "from posts p where p.ts>=?", (now - days * 86400,)).fetchall()
    if not rows:
        return "🎯 No tracked drop alerts yet. Each ⚡/📦 drop is now one message: react ✅ bought · ❌ tried but missed; no reaction counts as offline."
    rows = [(*r[:4], r[4] or ("offline" if r[2] < now - 12 * 3600 else None), *r[5:]) for r in rows]   # no reaction after 12 h = offline
    reacted = [r for r in rows if r[4]]
    act = [r for r in reacted if r[4] in ("bought", "missed")]
    cnt = collections.Counter(r[4] for r in reacted)
    lines = [f"🎯 **Fills · last {days} d** · {len(reacted)} drop alerts closed "
             f"(✅ {cnt['bought']} bought · ❌ {cnt['missed']} tried but missed · 💤 {cnt['offline']} offline / no reaction)"]
    if len(act) >= 5:
        lines.append(f"You got it **{cnt['bought'] / len(act) * 100:.0f}%** of the times you tried ({len(act)} tries)")
        for lo, hi, nm in ((0, 15, "under 15%"), (15, 25, "15–25%"), (25, 100, "25%+")):
            sel = [r for r in act if lo <= abs(r[3]) < hi]
            if len(sel) >= 3:
                lines.append(f"• drop {nm}: {sum(r[4] == 'bought' for r in sel)}/{len(sel)} bought")
        gone = [r for r in act if r[7] == 0]
        there = [r for r in act if r[7] == 1]
        if len(gone) >= 3:
            lines.append(f"• listing gone by the next update: you still got {sum(r[4] == 'bought' for r in gone)}/{len(gone)} "
                         f"({sum(r[4] == 'bought' for r in gone) / len(gone) * 100:.0f}%; the calls assume {CALL_GONE_W * 100:.0f}%)")
        if len(there) >= 3:
            lines.append(f"• still there at the next update: {sum(r[4] == 'bought' for r in there)}/{len(there)} bought")
        lat = sorted(r[5] - r[2] for r in act if r[4] == "bought" and r[5])
        if lat:
            lines.append(f"• median time from alert to your ✅: {statistics.median(lat) / 60:.1f} min (seen at the next scan)")
    else:
        lines.append("Not enough reactions yet for rates (need 5 or more ✅/❌).")
    return "\n".join(lines)[:1900]



# ------------------------------------------------------------------- demo --
def demo_seed(db, now: float):
    """Fake history for 40 cards; a few dip, a few spike at the end."""
    rnd = random.Random(7)
    kinds = ["Hero", "Icon", "TOTW", "Rare Gold"]
    cards = []
    for i in range(40):
        base = rnd.choice([30_000, 55_000, 70_000, 250_000, 450_000])
        cards.append(Card(str(i), f"Demo Player {i}", rnd.randint(84, 91),
                          rnd.choice(kinds), base, url="https://example.com"))
    steps = HISTORY_HOURS * 2
    for step in range(steps, -1, -1):
        ts = now - step * 1800
        for c in cards:
            p = c.price * (1 + rnd.uniform(-0.015, 0.015))
            if step <= 4:                              # last ~2h: moves
                if int(c.card_id) % 8 == 0:
                    p = c.price * 0.88                 # dip (>=10%)
                if int(c.card_id) % 13 == 0:
                    p = c.price * 1.45                 # spike
            db.execute("insert into prices values (?,?,?)",
                       (c.card_id, ts, int(p)))
    db.commit()
    now_cards = []
    for c in cards:
        p = c.price
        if int(c.card_id) % 8 == 0:
            p = int(c.price * 0.88)
        if int(c.card_id) % 13 == 0:
            p = int(c.price * 1.45)
        now_cards.append(Card(c.card_id, c.name, c.rating, c.kind, p, c.url))
    return now_cards


def notice(text: str, dry_run: bool) -> None:
    """Short status line in Discord so you can see each run happen."""
    if not NOTIFY_EACH_RUN:
        return
    try:
        if dry_run:
            print(f"[notice] {text}")
        else:
            send_discord({"content": text}).raise_for_status()
    except Exception as e:                # a failed notice must never fail the scan
        print(f"[warn] could not post notice: {e}")


def fmt_gap(seconds: float) -> str:
    m = int(seconds // 60)
    return f"{m}m" if m < 120 else f"{m // 60}h{m % 60:02d}m"



# ---- adaptive criteria, SHADOW MODE ---------------------------------------------------------------------------
# Layer 1 reads the market (how many established cards are falling) and says how deep a drop must be.
# Layer 2 pauses a kind of alert (kind x promo group x depth) while its own recent 3 h results are poor.
# Nothing here changes what is posted: every alert is recorded with what the adaptive rules would have done,
# and the result 1 h / 3 h later, so passed and suppressed alerts can be compared (bot command `shadow`).
ADAPT_SHADOW = os.environ.get("FC_ADAPT_SHADOW", "1") != "0"
REGIME_REQ = {            # mode: (fast drop %, volume drop %, min % under 4-day sold for a fast drop)
    "calm": (10.0, 8.0, 5.0), "soft": (12.0, 10.0, 6.0), "falling": (15.0, 12.0, 8.0)}
GATE_MIN_N = 12           # resolved alerts needed before a bucket can be paused
GATE_STAY_MED = 1.0       # a bucket stays on while its median 3 h net is at least this %
GATE_RESUME_MED = 2.0     # ...and a paused one needs this to come back (hysteresis)
ADAPT_OVERRIDE_UNDER = float(os.environ.get("FC_ADAPT_OVERRIDE_UNDER", "999"))   # this far under 4-day sold: never low-confidence (999 = off, the default)
GATE_WINDOW_H = 48


def compute_regime(db, cards, now: float) -> dict:
    """Hourly market reading from established cards (>= 10k, not muted-new): median / mean move over 6 h and
    24 h and the share of changed cards that fell. Mode: calm / soft / falling."""
    last = get_meta(db, "regime_ts")
    if last and now - float(last) < 3600 and get_meta(db, "regime"):
        return json.loads(get_meta(db, "regime"))
    new = new_card_ids(db, now)
    cur = {c.card_id: c.price for c in cards if c.price >= 10_000 and c.card_id not in new}

    def window(t):
        return dict(db.execute("select card_id, avg(price) from prices where ts between ? and ? group by card_id",
                               (t - 1800, t + 1800)))
    p6, p24 = window(now - 6 * 3600), window(now - 24 * 3600)
    ch6 = [(cur[c] / p6[c] - 1) * 100 for c in cur if p6.get(c, 0) >= 10_000]
    ch24 = [(cur[c] / p24[c] - 1) * 100 for c in cur if p24.get(c, 0) >= 10_000]
    moved = [x for x in ch24 if abs(x) >= 0.5]
    mean24 = statistics.mean(max(-30, min(30, x)) for x in ch24) if ch24 else 0.0
    share = sum(x < 0 for x in moved) / len(moved) if moved else 0.5
    mode = "falling" if (mean24 <= -1.5 or share >= 0.65) else "soft" if (mean24 <= -0.5 or share >= 0.55) else "calm"
    out = {"mode": mode, "med6": round(statistics.median(ch6), 2) if ch6 else 0.0, "mean24": round(mean24, 2),
           "med24": round(statistics.median(ch24), 2) if ch24 else 0.0, "share_down": round(share, 2), "n": len(ch24)}
    db.execute("insert or replace into regime values (?,?,?,?,?,?)",
               (int(now // 3600 * 3600), mode, out["med6"], out["mean24"], out["share_down"], out["n"]))
    db.execute("delete from regime where hour_ts < ?", (now - 60 * 86400,))
    set_meta(db, "regime", json.dumps(out))
    set_meta(db, "regime_ts", now)
    return out


def _shadow_depth(d: float) -> str:
    d = abs(d)
    return "8-10" if d < 10 else "10-15" if d < 15 else "15+"


def record_shadow(db, items, regime: dict, now: float) -> dict:
    """Log every fast / volume alert with the decision the adaptive rules would have made.
    -> {card_id: (would_pass, reason)} so the scan can mark the suppressed ones low-confidence."""
    out: dict = {}
    if not ADAPT_SHADOW:
        return out
    fast_req, vol_req, under_req = REGIME_REQ[regime["mode"]]
    gates = {k_: (on, med, n) for k_, on, med, n in db.execute("select key, on_, med, n from gate")}
    for c, f, rel in items:
        kind = "volume" if f.get("vol") else "fast"
        grp = _index_segment(c.kind)
        need = vol_req if kind == "volume" else fast_req
        under = f.get("under")
        l1 = (-rel >= need) and (kind == "volume" or f.get("liquid") or under is None or under >= under_req)
        key = f"{kind}|{grp}|{_shadow_depth(rel)}"
        g = gates.get(key)
        l2 = 1 if (not g or g[0]) else 0
        strong = under is not None and under >= ADAPT_OVERRIDE_UNDER      # clearly under the sold price: always confident
        ok = (bool(l1) and bool(l2)) or strong
        why = []
        if -rel < need:
            why.append(f"drop {-rel:.0f}% < {need:.0f}% needed ({regime['mode']} market)")
        elif not l1:
            why.append(f"only {under:.0f}% under sold, {under_req:.0f}% needed ({regime['mode']} market)")
        if not l2:
            kd, gp, dp = key.split("|")
            why.append(f"{kd} {gp} {dp.replace('-', '–')}% bucket paused (last {GATE_WINDOW_H} h: median {g[1]:+.1f}% over {g[2]} alerts)")
        db.execute("insert into shadow_alerts(ts, card_id, kind, grp, price, drop_pct, under, mode, l1, l2, would_pass, reason) "
                   "values (?,?,?,?,?,?,?,?,?,?,?,?)",
                   (now, c.card_id, kind, grp, c.price, rel, under, regime["mode"], int(bool(l1)), l2,
                    int(ok), ("; ".join(why) or None) if not strong else None))
        out[c.card_id] = (ok, "; ".join(why))
    db.execute("delete from shadow_alerts where ts < ?", (now - 30 * 86400,))
    db.commit()
    return out


def resolve_shadow(db, now: float) -> None:
    for col, secs in (("x1", 3600), ("x3", 3 * 3600)):
        rows = db.execute(f"select id, card_id, ts, price from shadow_alerts where {col} is null and ts + ? <= ?",
                          (secs + 700, now)).fetchall()
        for sid, cid, ts, price in rows:
            px = [r[0] for r in db.execute("select price from prices where card_id=? and ts between ? and ?",
                                           (cid, ts + secs - 600, ts + secs + 600))]
            if px:
                val = _net_pct(statistics.median(px), price)
            elif now - ts - secs > 2 * 3600:
                val = 999.0
            else:
                continue
            db.execute(f"update shadow_alerts set {col}=? where id=?", (val, sid))
    db.commit()


def update_gates(db, now: float) -> None:
    """Hourly: pause / resume each bucket from the last 48 h of resolved 3 h results (all alerts, passed or not)."""
    last = get_meta(db, "gate_ts")
    if last and now - float(last) < 3600:
        return
    old = {k_: on for k_, on in db.execute("select key, on_ from gate")}
    buckets = collections.defaultdict(list)
    for kind, grp, drop, x3 in db.execute("select kind, grp, drop_pct, x3 from shadow_alerts where x3 is not null and x3 != 999 "
                                          "and ts >= ?", (now - GATE_WINDOW_H * 3600,)):
        buckets[f"{kind}|{grp}|{_shadow_depth(drop)}"].append(x3)
    for key, v in buckets.items():
        med = statistics.median(v)
        if len(v) < GATE_MIN_N:
            on = 1
        else:
            on = int(med >= (GATE_STAY_MED if old.get(key, 1) else GATE_RESUME_MED))
        db.execute("insert or replace into gate values (?,?,?,?,?)", (key, on, med, len(v), now))
    db.execute("delete from gate where ts < ?", (now - 2 * 86400,))
    set_meta(db, "gate_ts", now)
    db.commit()


LOWCONF = os.environ.get("FC_LOWCONF", "1") != "0"      # shadow-suppressed alerts: posted quietly instead of hidden
CALLS_ON = os.environ.get("FC_CALLS", "1") != "0"
CALL_MIN_N = 12                  # fewer similar past drops than this: no call
CALL_GONE_W = 0.6                # weight of an event whose listing was gone by the next update (a 1-minute buyer catches ~60 % of them)
CALL_FILL_FACTOR = 0.8           # scale on buckets without measured fills yet (one-day check: fills cost about 20 % of the edge)
CALL_SEG_N = 60                  # segment-specific numbers need this many similar past drops
CALL_FIRM_N = 30                 # below this the call is labelled thin
CALL_MIN_NET = 3.0               # a call needs at least this expected net % at its hold time
CALL_BINS = ((8, 12), (12, 15), (15, 20), (20, 30), (30, 100))
CALL_HORIZONS = (("xm60", 1.0), ("x3", 3.0), ("x6", 6.0), ("x12", 12.0))


def _call_bin(dip: float) -> str | None:
    for lo, hi in CALL_BINS:
        if lo <= -dip < hi:
            return f"{lo}-{hi}"
    return None


def _wquant(pairs, q: float) -> float:
    """Weighted quantile of (value, weight) pairs."""
    pairs = sorted(pairs)
    tot = sum(w for _, w in pairs)
    acc = 0.0
    for x, w in pairs:
        acc += w
        if acc >= tot * q:
            return x
    return pairs[-1][0]


def resolve_alive(db, now: float) -> None:
    """Was the cheap listing still at the floor at the next update (4-15 min after the alert)? Gone = the floor is
    then more than 2 % above the alert price: someone else bought it. Stored on dip events and shadow alerts."""
    for tbl in ("dip_events", "shadow_alerts"):
        rows = db.execute(f"select id, card_id, ts, price from {tbl} where alive is null and ts + 900 <= ? "
                          f"and ts >= ?", (now, now - 3 * 86400)).fetchall()
        for rid, cid, ts, price in rows:
            r = db.execute("select price from prices where card_id=? and ts between ? and ? order by ts limit 1",
                           (cid, ts + 240, ts + 900)).fetchone()
            if r:
                val = 1 if r[0] <= price * 1.02 else 0
            elif now - ts > 2 * 3600:
                val = -1                                       # no snapshot to judge by
            else:
                continue
            db.execute(f"update {tbl} set alive=? where id=?", (val, rid))
    db.commit()


def calibrate_calls(db, now: float) -> None:
    """Hourly: from the resolved dip-ledger events, per (depth bin, sudden / persistent, segment) find the hold time
    with the best median net, plus win rate, bad case (20th percentile) and the patient best price (best3).
    Fills: events whose listing was gone by the next update count CALL_GONE_W (a fast buyer still catches part of them);
    buckets with too few events that have the alive flag are scaled by CALL_FILL_FACTOR until it is measured."""
    last = get_meta(db, "call_cal_ts")
    if last and now - float(last) < 3600:
        return
    groups: dict = collections.defaultdict(list)
    gone_n = flag_n = 0
    for dip, seg, persist, xm60, x3, x6, x12, best3, alive in db.execute(
            "select dip, seg, persist, xm60, x3, x6, x12, best3, alive from dip_events where x3 is not null"):
        b = _call_bin(dip)
        if not b:
            continue
        row = {"xm60": xm60, "x3": x3, "x6": x6, "x12": x12, "best3": best3,
               "w": CALL_GONE_W if alive == 0 else 1.0, "f": alive in (0, 1)}
        if row["f"] and dip <= -12 and persist == 0:
            flag_n += 1
            gone_n += alive == 0
        for sg in (seg, "*"):
            groups[f"{b}|{persist}|{sg}"].append(row)
    cal = {}
    for key, rows in groups.items():
        best = None
        nflag = sum(r["f"] for r in rows)
        adj = 1.0 if nflag >= CALL_MIN_N else CALL_FILL_FACTOR
        for col, hrs in CALL_HORIZONS:
            v = [(r[col], r["w"]) for r in rows if r[col] is not None and r[col] != 999]
            if len(v) < CALL_MIN_N:
                continue
            med = _wquant(v, 0.5) * adj
            if best is None or med > best["med"] + 0.5:          # prefer the shorter hold unless clearly better
                tw = sum(w for _, w in v)
                best = {"col": col, "h": hrs, "med": med, "win": sum(w for x, w in v if x > 0) / tw,
                        "p20": _wquant(v, 0.2), "n": len(v), "adj": adj}
        if best:
            b3 = [(r["best3"], r["w"]) for r in rows if r["best3"] is not None and r["best3"] != 999]
            best["best3"] = _wquant(b3, 0.5) * adj if b3 else None
            cal[key] = best
    if flag_n >= 30:
        cal["_gone"] = gone_n / flag_n
    set_meta(db, "call_cal", json.dumps(cal))
    set_meta(db, "call_cal_ts", now)
    db.commit()


def _price_for_net(buy: float, net: float) -> int:
    """Sell price that nets `net` % when bought at `buy` (inverse of _net_pct)."""
    return int(buy * (1 + (net + EXIT_HAIRCUT_PCT) / 100) / (1 - EA_TAX))


def make_call(db, c: Card, f: dict, usual: float | None, now: float):
    """A call for one confident drop: buy cap, list price, expected hold, bad case. None when too little data
    or the expected net is below CALL_MIN_NET. -> (text, row dict)"""
    if not usual or usual <= 0:
        return None
    dip = (c.price / usual - 1) * 100
    b = _call_bin(dip)
    if not b:
        return None
    persist = 1 if f.get("prev_price", 10 ** 12) <= usual * (1 - EVENT_DIP_PCT / 100) else 0
    cal = json.loads(get_meta(db, "call_cal") or "{}")
    seg = _index_segment(c.kind)
    ent = cal.get(f"{b}|{persist}|{seg}")
    key = f"{b}|{persist}|{seg}"
    if not ent or ent["n"] < CALL_SEG_N:                        # a segment needs enough cases of its own, else pooled
        alt = cal.get(f"{b}|{persist}|*")
        if alt:
            ent, key = alt, f"{b}|{persist}|*"
    if not ent or ent["n"] < CALL_MIN_N or ent["med"] < CALL_MIN_NET:
        return None
    target = _price_for_net(c.price, ent["med"])
    under = f.get("under")
    if under is not None and under > -50:
        fair = c.price / (1 - under / 100) if under < 99 else None
        if fair:
            target = min(target, int(fair * 1.05))              # never ask for much more than the 4-day sold price
    exp_net = _net_pct(target, c.price)
    if exp_net < CALL_MIN_NET:
        return None
    stretch = _price_for_net(c.price, ent["best3"]) if ent.get("best3") and ent["best3"] > ent["med"] else None
    cap = min(int(c.price * 1.02), max_bid(target, CALL_MIN_NET))
    thin = ent["n"] < CALL_FIRM_N
    give = max(2 * ent["h"], 3.0)
    hold = f"{ent['h']:.0f} h"
    gone = cal.get("_gone")
    txt = (f"📞 **Call:** buy ≤ **{k(cap)}** · list **{k(target)}**" + (f" (stretch {k(stretch)})" if stretch else "")
           + f" · hold ~**{hold}** · expect **{exp_net:+.0f}% net** (win {ent['win'] * 100:.0f}%, "
           + (f"⚠️ thin n={ent['n']}" if thin else f"n={ent['n']}") + f") · bad case {ent['p20']:+.0f}% · "
           f"not sold after {give:.0f} h: list at the floor"
           + (f"\n↳ ⏱ about {gone * 100:.0f}% of such listings are gone by the next update: buy within a minute or skip" if gone else "")
           + ("" if ent.get("adj", 1.0) == 1.0 else " · estimate scaled ×%.1f until fills are measured" % ent["adj"]))
    return txt, {"cap": cap, "target": target, "stretch": stretch, "hold_h": ent["h"], "exp_net": exp_net,
                 "win": ent["win"], "n": ent["n"], "key": key}


def attach_calls(db, items, stats: dict, now: float) -> None:
    if not CALLS_ON:
        return
    for c, f, rel in items:
        got = make_call(db, c, f, (stats.get(c.card_id) or {}).get("usual"), now)
        if not got:
            continue
        f["call"] = got[0]
        r = got[1]
        db.execute("insert into calls(ts, card_id, price, buy_cap, target, stretch, hold_h, exp_net, win, n, key) "
                   "values (?,?,?,?,?,?,?,?,?,?,?)",
                   (now, c.card_id, c.price, r["cap"], r["target"], r["stretch"], r["hold_h"], r["exp_net"],
                    r["win"], r["n"], r["key"]))
    db.execute("delete from calls where ts < ?", (now - 60 * 86400,))
    db.commit()


def resolve_calls(db, now: float) -> None:
    """Score each call once its hold time has passed: net if sold at the floor then, and whether the floor
    reached the list price at any point in the hold window (needs the raw prices, kept about a day)."""
    rows = db.execute("select id, card_id, ts, price, target, hold_h from calls where done=0 and ts + hold_h*3600 + 900 <= ?",
                      (now,)).fetchall()
    for cid, card, ts, price, target, hold in [(r[0], r[1], r[2], r[3], r[4], r[5]) for r in rows]:
        end = ts + hold * 3600
        px = [r[0] for r in db.execute("select price from prices where card_id=? and ts between ? and ?",
                                       (card, end - 600, end + 600))]
        win = [r[0] for r in db.execute("select price from prices where card_id=? and ts between ? and ?", (card, ts, end))]
        if px and win:
            db.execute("update calls set r_net=?, hit=?, done=1 where id=?",
                       (_net_pct(statistics.median(px), price), int(max(win) >= target), cid))
        elif now - end > 3 * 3600:
            db.execute("update calls set done=2 where id=?", (cid,))
    db.commit()


WEEKLY_ON = os.environ.get("FC_WEEKLY", "1") != "0"      # paper-traded weekly cycle calls (buy Mon night / Tue, sell Thu night)
WEEKLY_POST = os.environ.get("FC_WEEKLY_POST", "0") == "1"   # 1 = also post the buy / sell / result embeds; default: track silently
WEEKLY_N = int(os.environ.get("FC_WEEKLY_N", "12"))      # cards per week
WEEKLY_MIN_BELOW = float(os.environ.get("FC_WEEKLY_MIN_BELOW", "5"))   # % under the card's own 7-day norm
WEEKLY_MAX_BELOW = float(os.environ.get("FC_WEEKLY_MAX_BELOW", "20"))   # deeper than this is a collapse, not a weekly dip
WEEKLY_PRICE = (15_000, 500_000)


def _local(now: float):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    return datetime.fromtimestamp(now, ZoneInfo(TIMEZONE))


def weekly_calls(db, cards: list, now: float, dry_run: bool) -> None:
    """The weekly cycle as paper-traded calls. Mon 20:00 to Tue 22:00 (once a week): the established, liquid cards
    sitting well under their own 7-day norm become weekly BUY calls. Thu 20:00: a SELL call reminder with the net now
    (the paper exit is the floor at Thu 21:00, because Friday morning is usually weak). Fri 07:00: the floor then is
    recorded too and the week is scored: so the data also shows what holding through Friday morning costs."""
    if not WEEKLY_ON:
        return
    loc = _local(now)
    wd, hr = loc.weekday(), loc.hour
    week = (loc - __import__("datetime").timedelta(days=wd)).strftime("%Y-%m-%d")
    price_of = {c.card_id: c for c in cards}
    # ---- buy calls
    if ((wd == 0 and hr >= 20) or (wd == 1 and hr < 22)) and not get_meta(db, f"weekly_buy_{week}"):
        picks = []
        day0 = int(now // 86400)
        for c in cards:
            if not (WEEKLY_PRICE[0] <= c.price <= WEEKLY_PRICE[1]):
                continue
            meds = [r[0] for r in db.execute("select med from prices_daily where card_id=? and day between ? and ? and hours>=12",
                                              (c.card_id, day0 - 8, day0 - 1))]
            if len(meds) < 5:
                continue                                   # no real history: new promo
            norm = statistics.mean(meds)
            below = (c.price / norm - 1) * 100
            if below > -WEEKLY_MIN_BELOW or below < -WEEKLY_MAX_BELOW:
                continue
            st = sm.sale_stats(db, c.card_id, now, 96, 24)
            if not st or st["n24"] < 6 or st["n"] < 20:
                continue                                   # liquid cards only: they sell on Thursday night
            picks.append((below, c, int(norm)))
        picks.sort(key=lambda x: x[0])
        picks = picks[:WEEKLY_N]
        set_meta(db, f"weekly_buy_{week}", len(picks))
        for below, c, norm in picks:
            db.execute("insert or ignore into weekly_calls(week, card_id, buy_ts, buy_price, norm_pct, norm) values (?,?,?,?,?,?)",
                       (week, c.card_id, now, c.price, below, norm))
        db.commit()
        if picks and WEEKLY_POST:
            lines = ["Experimental, paper-tracked: established cards well under their own 7-day norm. Plan: sell **Thursday night**, "
                     "before the Friday-morning weakness.", ""]
            lines += [f"{k(c.price)} · {c.name} · {c.kind} · `{below:+.0f}%` vs norm {k(norm)}{open_link(c)}" for below, c, norm in picks]
            post([{"title": f"🗓 Weekly Buy Calls · {PLATFORM_LABEL}", "description": "\n".join(lines)[:3900],
                   "color": 0x7F8C8D, "footer": {"text": "Scored automatically (Thu 21:00 and Fri 07:00); `weekly` shows the results"}}],
                 dry_run, db)
    # ---- Thursday night sell call and paper exit
    rows = db.execute("select card_id, buy_price, thu_price, fri_price from weekly_calls where week=?", (week,)).fetchall()
    if rows and wd == 3 and hr >= 20 and not get_meta(db, f"weekly_sell_{week}"):
        set_meta(db, f"weekly_sell_{week}", 1)
        lines = ["**Sell tonight** if you took these: Friday morning is usually the weak point.", ""]
        res = []
        for cid, buy, _, _ in rows:
            c = price_of.get(cid)
            if c:
                res.append((_net_pct(c.price, buy), c, buy))
        for net, c, buy in sorted(res, key=lambda r: -r[0]):
            lines.append(f"{'✅' if net > 0 else '🔴'} {c.name} · {c.kind} · bought {k(buy)} → floor **{k(c.price)}** · `{net:+.1f}%` net{open_link(c)}")
        if res and WEEKLY_POST:
            post([{"title": f"🗓 Weekly Sell Call · {PLATFORM_LABEL}", "description": "\n".join(lines)[:3900],
                   "color": 0xE67E22}], dry_run, db)
    if rows and wd == 3 and hr >= 21:
        for cid, buy, thu, _ in rows:
            c = price_of.get(cid)
            if c and thu is None:
                db.execute("update weekly_calls set thu_ts=?, thu_price=? where week=? and card_id=?", (now, c.price, week, cid))
        db.commit()
    if rows and ((wd == 4 and 7 <= hr < 20)):
        for cid, buy, thu, fri in rows:
            c = price_of.get(cid)
            if c and fri is None:
                db.execute("update weekly_calls set fri_ts=?, fri_price=? where week=? and card_id=?", (now, c.price, week, cid))
        db.commit()
        if WEEKLY_POST and not get_meta(db, f"weekly_done_{week}"):
            set_meta(db, f"weekly_done_{week}", 1)
            txt = weekly_text(db, 1)
            post([{"title": f"🗓 Weekly Calls · result of this week · {PLATFORM_LABEL}", "description": txt[:3900],
                   "color": 0x7F8C8D}], dry_run, db)


def weekly_text(db, weeks: int = 6) -> str:
    rows = db.execute("select week, buy_price, thu_price, fri_price, norm_pct from weekly_calls order by week desc, card_id").fetchall()
    if not rows:
        return "🗓 No weekly calls yet. They are made Monday after 20:00 (Central) and scored Thursday 21:00 and Friday 07:00."
    by = collections.OrderedDict()
    for r in rows:
        by.setdefault(r[0], []).append(r)
    lines = ["🗓 **Weekly calls (paper-traded)**: buy Mon night / Tue, sell Thu 21:00; also shows holding to Fri 07:00"]
    allthu, allfri = [], []
    for wk, rs in list(by.items())[:weeks]:
        thu = [_net_pct(r[2], r[1]) for r in rs if r[2]]
        fri = [_net_pct(r[3], r[1]) for r in rs if r[3]]
        allthu += thu
        allfri += fri
        t = (f"Thu exit median {statistics.median(thu):+.1f}% (win {sum(x > 0 for x in thu) / len(thu) * 100:.0f}%)" if thu else "Thu exit pending")
        f = (f" · Fri 07:00 median {statistics.median(fri):+.1f}%" if fri else "")
        lines.append(f"• week of {wk}: {len(rs)} cards · {t}{f}")
    if len(allthu) >= 20:
        lines.append(f"**All weeks:** Thu exit median {statistics.median(allthu):+.1f}% (win {sum(x > 0 for x in allthu) / len(allthu) * 100:.0f}%, n={len(allthu)})"
                     + (f" · Fri 07:00 median {statistics.median(allfri):+.1f}%" if len(allfri) >= 20 else ""))
    return "\n".join(lines)[:1900]


# ------------------------------------------------ market state, predictor, crash breaker --
MS_HORIZONS = (6, 12, 24)
CRASH_PAUSE = float(os.environ.get("FC_CRASH_PAUSE", "-8"))       # 6 h market change at or below this pauses the drop alerts (0 = off)
DYN_K = float(os.environ.get("FC_DYN_K", "2"))                    # market down: a drop must be this many times the market 6 h fall under 4-day sold (0 = off)
DYN_START = float(os.environ.get("FC_DYN_START", "-3"))          # ...from this 6 h market change down
CRASH_RESUME = float(os.environ.get("FC_CRASH_RESUME", "-3"))     # ...and they resume above this, once the last 3 h are flat
EXTRA_FEATURES: list = []       # future variables: (name, fn(db, cards, now) -> float); stored in market_state.extra


def _px_window(db, t: float) -> dict:
    d = dict(db.execute("select card_id, avg(price) from prices where ts between ? and ? group by card_id", (t - 1800, t + 1800)))
    if len(d) < 200:                                   # older than the raw prices: the stored hourly prices
        d.update(dict(db.execute("select card_id, avg(price) from prices_hourly where hour_ts between ? and ? group by card_id",
                                 (t - 3600, t + 3600))))
    return d


def market_state(db, cards, now: float) -> dict:
    """The market now, from established cards (>= 10k, not new): median card change over 1 / 3 / 6 / 12 / 24 h, the share
    falling and rising, new-card and sales counts. One row per hour in `market_state` (the last reading of the hour);
    `lvl` is a running index (sum of hourly median changes) so any forward change can be read off later."""
    last = get_meta(db, "mstate_ts")
    if last and now - float(last) < 300 and get_meta(db, "mstate"):
        return json.loads(get_meta(db, "mstate"))
    new = new_card_ids(db, now)
    cur = {c.card_id: c.price for c in cards if c.price >= 10_000 and c.card_id not in new}
    out: dict = {"ts": now}
    ch_by = {}
    for h in (1, 3, 6, 12, 24):
        old = _px_window(db, now - h * 3600)
        ch = [(cur[c] / old[c] - 1) * 100 for c in cur if old.get(c, 0) >= 10_000]
        ch_by[h] = ch
        out[f"ch{h}"] = round(statistics.median(ch), 2) if len(ch) >= 50 else None
    moved6 = [x for x in ch_by[6] if abs(x) >= 0.5]
    moved24 = [x for x in ch_by[24] if abs(x) >= 0.5]
    out["down6"] = round(sum(x < 0 for x in moved6) / len(moved6), 2) if moved6 else None
    out["down24"] = round(sum(x < 0 for x in moved24) / len(moved24), 2) if moved24 else None
    out["up24"] = round(sum(x > 1 for x in ch_by[24]) / len(ch_by[24]), 2) if ch_by[24] else None
    out["n"] = len(ch_by[1])
    out["new_cards"] = len(new)
    out["sales24"] = db.execute("select count(*) from sales_inferred where kind='sale' and ts>=?", (now - 86400,)).fetchone()[0]
    extra = {}
    for name, fn_ in EXTRA_FEATURES:
        try:
            extra[name] = fn_(db, cards, now)
        except Exception as e:
            print(f"[warn] feature {name} failed: {e}")
    out["extra"] = extra
    hour = int(now // 3600 * 3600)
    prev = db.execute("select lvl from market_state where hour_ts < ? order by hour_ts desc limit 1", (hour,)).fetchone()
    lvl = (prev[0] if prev else 0.0) + (math.log(1 + out["ch1"] / 100) if out["ch1"] is not None else 0.0)
    out["lvl"] = lvl
    db.execute("insert or replace into market_state values (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
               (hour, now, out["ch1"], out["ch3"], out["ch6"], out["ch12"], out["ch24"], out["down6"], out["down24"],
                out["up24"], out["n"], out["new_cards"], out["sales24"], lvl, json.dumps(extra)))
    db.execute("delete from market_state where hour_ts < ?", (now - 120 * 86400,))
    set_meta(db, "mstate", json.dumps(out))
    set_meta(db, "mstate_ts", now)
    db.commit()
    return out


def _ms_key(st_: dict, hour_local: int) -> tuple:
    c6, c3 = st_.get("ch6"), st_.get("ch3")
    b6 = "?" if c6 is None else "<=-8" if c6 <= -8 else "-8..-4" if c6 <= -4 else "-4..-1" if c6 <= -1 else "flat" if c6 < 1 else "up"
    f3 = "?" if c3 is None else ("flat3" if c3 >= -0.7 else "fall3")
    return b6, f3, hour_local // 6


def predict_market(db, st_: dict, now: float) -> None:
    """Once an hour: from the history of market_state rows with a known outcome, the typical market change over the next
    6 / 12 / 24 h in the same situation (6 h change band x last 3 h flat or falling x six-hour block of the day). Falls back
    to fewer conditions when there are too few cases. Logged to market_pred and scored when the outcome is known."""
    hour = int(now // 3600 * 3600)
    if db.execute("select 1 from market_pred where hour_ts=?", (hour,)).fetchone() or st_.get("ch6") is None:
        return
    rows = db.execute("select hour_ts, ch3, ch6, lvl from market_state where hour_ts < ? order by hour_ts", (hour,)).fetchall()
    lv = {r[0] // 3600: r[3] for r in rows}
    key = _ms_key(st_, _local(now).hour)
    for h in MS_HORIZONS:
        samples = {"full": [], "b6f3": [], "b6": [], "all": []}
        for ht, c3, c6, l0 in rows:
            hh = ht // 3600
            l1 = lv.get(hh + h)
            if l1 is None or c6 is None:
                continue
            fwd = (math.exp(l1 - l0) - 1) * 100
            k2 = _ms_key({"ch6": c6, "ch3": c3}, _local(ht).hour)
            samples["all"].append(fwd)
            if k2[0] == key[0]:
                samples["b6"].append(fwd)
                if k2[1] == key[1]:
                    samples["b6f3"].append(fwd)
                    if k2[2] == key[2]:
                        samples["full"].append(fwd)
        for lab in ("full", "b6f3", "b6", "all"):
            v = samples[lab]
            if len(v) >= 6 or lab == "all":
                if v:
                    db.execute("insert or ignore into market_pred(hour_ts, h, med, p_up, n, key) values (?,?,?,?,?,?)",
                               (hour, h, statistics.median(v), sum(x > 0 for x in v) / len(v), len(v),
                                f"{lab}:{key[0]}|{key[1]}|{key[2]}"))
                break
    db.commit()


def resolve_market(db, now: float) -> None:
    lv = {r[0] // 3600: r[1] for r in db.execute("select hour_ts, lvl from market_state")}
    for hour, h in db.execute("select hour_ts, h from market_pred where actual is null and hour_ts + h*3600 + 3600 <= ?",
                              (now,)).fetchall():
        a, b = lv.get(hour // 3600), lv.get(hour // 3600 + h)
        if a is not None and b is not None:
            db.execute("update market_pred set actual=? where hour_ts=? and h=?", ((math.exp(b - a) - 1) * 100, hour, h))
    db.commit()


def crash_breaker(db, st_: dict, now: float):
    """-> (paused, text, transition embed or None). Pauses the drop alerts when the market falls CRASH_PAUSE % or more in
    6 h (alerts then lost: below -8 % the median was -30 %); resumes above CRASH_RESUME once the last 3 h are flat."""
    if not CRASH_PAUSE or st_.get("ch6") is None:
        return False, "", None
    on = get_meta(db, "crash_on") == "1"
    c6, c3 = st_["ch6"], st_.get("ch3") if st_.get("ch3") is not None else 0.0
    if not on and c6 <= CRASH_PAUSE:
        set_meta(db, "crash_on", "1")
        emb = {"title": f"⏸ Drop alerts paused · market {c6:+.1f}% in 6 h · {PLATFORM_LABEL}",
               "description": (f"The market fell **{c6:.1f}%** (median card) in 6 h and {st_.get('ch24') or 0:+.1f}% in 24 h. "
                               f"In past falls like this the drop alerts lost money, so they go to the 🔹 low-confidence list "
                               f"without calls until it stabilises (6 h change above {CRASH_RESUME:.0f}% and the last 3 h flat)."),
               "color": 0xE74C3C}
        return True, f"market {c6:+.1f}% in 6 h: auto-paused", emb
    if on and c6 > CRASH_RESUME and c3 >= -0.7:
        set_meta(db, "crash_on", "0")
        emb = {"title": f"▶️ Drop alerts resumed · market {c6:+.1f}% in 6 h · {PLATFORM_LABEL}",
               "description": f"The market has stabilised (6 h {c6:+.1f}%, last 3 h {c3:+.1f}%): normal drop alerts are back.",
               "color": 0x2ECC71}
        return False, "", emb
    return on, (f"market {c6:+.1f}% in 6 h: auto-paused" if on else ""), None


def market_text(db) -> str:
    row = db.execute("select ts, ch1, ch3, ch6, ch12, ch24, down24, n, new_cards, sales24 from market_state order by hour_ts desc limit 1").fetchone()
    if not row:
        return "📈 No market readings yet."
    ts, c1, c3, c6, c12, c24, d24, n, nw, s24 = row
    f = lambda v: "?" if v is None else f"{v:+.1f}%"
    lines = [f"📈 **Market now** ({(time.time() - ts) / 60:.0f} min old, {n} cards): 1 h {f(c1)} · 3 h {f(c3)} · 6 h {f(c6)} · 12 h {f(c12)} · 24 h {f(c24)}"
             + (f" · {d24 * 100:.0f}% of moved cards falling" if d24 is not None else ""),
             "Drop alerts: " + ("⏸ **paused** (crash breaker)" if get_meta(db, "crash_on") == "1" else "▶️ on")]
    pr = db.execute("select h, med, p_up, n, key from market_pred where hour_ts=(select max(hour_ts) from market_pred) order by h").fetchall()
    if pr:
        lines.append("**Prediction** (typical move of the median card from now): " + " · ".join(
            f"{h} h {m:+.1f}% ({p * 100:.0f}% up, n={n_})" for h, m, p, n_, _ in pr) + f"  [{pr[0][4]}]")
    sc = db.execute("select h, count(*), avg(abs(med-actual)), avg(abs(actual)), avg((med>0)=(actual>0)) from market_pred "
                    "where actual is not null group by h order by h").fetchall()
    if sc:
        lines.append("**Scorecard** (error of the prediction vs guessing 'no change', direction right): " + " · ".join(
            f"{h} h: {a:.1f} vs {b:.1f} pts, {d * 100:.0f}% (n={c})" for h, c, a, b, d in sc))
    else:
        lines.append("Scorecard: no prediction has a known outcome yet.")
    return "\n".join(lines)[:1900]


def holding_text(db, cards_map: dict, now: float) -> str:
    """The cards you reported buying and have not sold: floor now, net after tax, target, time held."""
    held = held_cards(db)
    if not held:
        return "📦 You are not holding anything. Log a buy with `Name, promo, price`."
    meta = {r[0]: r for r in db.execute("select card_id, ts, note from held")}
    rows = []
    for cid, buy in held.items():
        c = cards_map.get(cid)
        label = _card_label(cid)[:60]
        age = f" · held {(now - meta[cid][1]) / 3600:.0f} h" if cid in meta and meta[cid][1] else ""
        if not c or c.price <= 0 or not buy:
            rows.append((0, f"• {label} · bought {k(buy) if buy else '?'} · not listed right now{age}", 0, 0))
            continue
        net = (c.price * (1 - EA_TAX) - buy) / buy * 100
        target = PURCHASED_TARGETS.get(cid)
        ref = "your target"
        if not target:
            ws = card_stats(db, c, now)
            fair = sell_target(db, c, now, ws["usual"] if ws else None)
            floor_t = buy / (1 - EA_TAX) * (1 + OWNED_MIN_NET / 100)
            target, ref = (fair[0], fair[1]) if fair and fair[0] >= floor_t else (floor_t, f"+{OWNED_MIN_NET:.0f}% net")
        icon = "✅" if c.price >= target else "🟢" if net > 0 else "🔴"
        to_t = (target / c.price - 1) * 100
        rows.append((net, f"{icon} **{label}** · bought {k(buy)} → floor **{k(c.price)}** · `{net:+.1f}%` net · "
                          f"target {k(target)} ({ref}, {to_t:+.0f}% away){age}", (c.price * (1 - EA_TAX) - buy), buy))
    rows.sort(key=lambda r: -r[0])
    tot_p = sum(r[2] for r in rows)
    tot_b = sum(r[3] for r in rows)
    head = f"📦 **Holding {len(rows)} card(s)**" + (f" · unrealized {tot_p:+,.0f} coins ({tot_p / tot_b * 100:+.1f}% net) on {k(tot_b)} invested"
                                                  if tot_b else "")
    return "\n".join([head] + [r[1] for r in rows])[:1900]


def calls_text(db, days: int = 7) -> str:
    now = time.time()
    rows = db.execute("select ts, card_id, buy_cap, target, hold_h, exp_net, r_net, hit from calls where ts >= ? "
                      "order by ts desc", (now - days * 86400,)).fetchall()
    if not rows:
        return f"📞 No calls issued in the last {days} days yet."
    done = [r for r in rows if r[6] is not None]
    lines = [f"📞 **Calls, last {days} days**: {len(rows)} issued, {len(done)} scored"]
    if done:
        res = [r[6] for r in done]
        lines.append(f"At the hold time: median net {statistics.median(res):+.1f}% (promised {statistics.median(r[5] for r in done):+.1f}%) · "
                     f"win {sum(x > 0 for x in res) / len(res) * 100:.0f}% · list price reached {sum(r[7] for r in done) / len(done) * 100:.0f}% of the time")
    for r in rows[:6]:
        res = f"{r[6]:+.0f}%" + (" ✅ hit" if r[7] else "") if r[6] is not None else "pending"
        lines.append(f"• {_card_label(r[1])[:40]} · buy ≤ {k(r[2])} → {k(r[3])} in ~{r[4]:.0f} h · {res}")
    return "\n".join(lines)[:1900]


def build_low_confidence(db, items, now: float) -> list[dict]:
    """Drops the adaptive rules would suppress: one grey line each, no call."""
    if not items:
        return []
    past = [r[0] for r in db.execute("select x3 from shadow_alerts where would_pass=0 and x3 is not null and x3 != 999 "
                                     "and ts >= ?", (now - 14 * 86400,))]
    hist = (f"Past low-confidence drops: median {statistics.median(past):+.1f}% net at 3 h, "
            f"win {sum(x > 0 for x in past) / len(past) * 100:.0f}% (n={len(past)})") if len(past) >= 30 else ""
    lines = ["Shadow filter says: weak setup (market state or a losing bucket). Posted for completeness, no call."]
    for c, f, rel, why in sorted(items, key=lambda i: i[2])[:12]:
        vol = "📦" if f.get("vol") else "⚡"
        lines.append(f"{vol} {k(c.price)} · {c.name} · {c.kind} · `{rel:.0f}%`{open_link(c)}\n↳ {why}")
    if hist:
        lines += ["", hist]
    return [{"title": f"🔹 Low-confidence drops · {PLATFORM_LABEL}", "description": "\n".join(lines)[:3900],
             "color": 0x95A5A6, "footer": {"text": "Switch off with FC_LOWCONF=0 (then they are posted as normal drops)"}}]


def shadow_text(db, hours: int = 48) -> str:
    """What the adaptive rules would have done: the market reading, paused buckets, passed vs suppressed alerts."""
    now = time.time()
    rg = json.loads(get_meta(db, "regime") or "{}")
    lines = ["🧪 **Adaptive criteria** (alerts it would suppress are posted as 🔹 low-confidence, without a call)"]
    if rg:
        fr, vr, ur = REGIME_REQ[rg["mode"]]
        lines.append(f"Market now: **{rg['mode']}** · 24 h mean {rg['mean24']:+.1f}% · {rg['share_down'] * 100:.0f}% of moving cards falling "
                     f"→ would require fast ≥{fr:.0f}%, volume ≥{vr:.0f}%, ≥{ur:.0f}% under sold")
    paused = db.execute("select key, med, n from gate where on_=0").fetchall()
    lines.append("Paused buckets: " + (", ".join(f"{k_} ({m:+.1f}%, n={n})" for k_, m, n in paused) if paused else "none"))
    rows = db.execute("select would_pass, x3 from shadow_alerts where ts >= ?", (now - hours * 3600,)).fetchall()
    tot = len(rows)
    if not tot:
        lines.append(f"No fast / volume alerts recorded in the last {hours} h yet.")
    else:
        for flag, lab in ((1, "would stay"), (0, "would be suppressed")):
            sel = [r for r in rows if r[0] == flag]
            res = [r[1] for r in sel if r[1] is not None and r[1] != 999]
            lines.append(f"{lab}: {len(sel)} of {tot} alerts" + (f" · 3 h net median {statistics.median(res):+.1f}% · win "
                         f"{sum(x > 0 for x in res) / len(res) * 100:.0f}% (n={len(res)})" if len(res) >= 5 else " · (results not in yet)"))
    return "\n".join(lines)[:1900]


# ---- tell the bot what you bought, by typing in the alert channel ---------------------------------------------
# "Bischof, future stars, 81k"  or  "Carpenter, holo totw, 43k, 47k" (second number = your sell target)
# "sold Carpenter, holo totw" removes it.  Needs a Discord bot (DISCORD_BOT_TOKEN, DISCORD_CHANNEL_ID) with the
# Message Content intent switched on.  The cards land in the same sell-alert flow as purchased.json.
BOT_TOKEN = os.environ.get("DISCORD_BOT_TOKEN", "")
BOT_CHANNEL = os.environ.get("DISCORD_CHANNEL_ID", "")
BOT_API = "https://discord.com/api/v10"
HELD_KEEP_DAYS = 14


def bot_on() -> bool:
    return bool(BOT_TOKEN and BOT_CHANNEL)


def _bot(method: str, path: str, **kw):
    r = None
    for _ in range(3):
        r = requests.request(method, BOT_API + path, headers={"Authorization": f"Bot {BOT_TOKEN}"}, timeout=10, **kw)
        if r.status_code == 429:
            time.sleep(min(float(r.json().get("retry_after", 1)), 5) + 0.1)
            continue
        break
    return r


def _num(s: str) -> int | None:
    m = re.fullmatch(r"\s*(\d+(?:[.,]\d+)?)\s*([kKmM]?)\s*", s)
    if not m:
        return None
    v = float(m.group(1).replace(",", "."))
    return int(v * {"": 1, "k": 1e3, "m": 1e6}[m.group(2).lower()])


NOTE_WORDS = {"snipe", "sniped", "bid", "bin", "alert", "own", "flip"}   # how you got it: stored as a note


def parse_held_message(text: str):
    """-> (action, query, price, target[, note]) or None when the message is not about a card.
    sold: ('sold', query, sell price or None, None, note)."""
    t = text.strip()
    sold = re.match(r"(?i)^sold\b[\s:,-]*", t)
    if sold:
        t = t[sold.end():]
    else:
        t = re.sub(r"(?i)^(bought|got|bid)\b[\s:,-]*", "", t)
    note = [w.lower() for w in re.findall(r"[A-Za-z]+", t) if w.lower() in NOTE_WORDS]
    if note:
        t = re.sub(r"(?i)\b(" + "|".join(NOTE_WORDS) + r")\b", " ", t)
    words_l, nums = [], []
    for x in re.split(r"[,;\n]", t):
        toks = x.split()
        tail = []
        while len(toks) > 1 and re.fullmatch(r"\d+(?:[.,]\d+)?[kKmM]|\d{4,}", toks[-1]):
            tail.insert(0, toks.pop())                       # "icon holo 1.2m": peel the price off the name
        n = _num(" ".join(toks)) if len(toks) == 1 else None
        if n:
            nums.append(n)
        elif toks:
            words_l.append(" ".join(toks))
        nums += [v for v in (_num(z) for z in tail) if v]
    words = " ".join(words_l)
    if not words or (not sold and not nums):
        return None
    note_s = " ".join(note) or None
    if sold:
        return "sold", words, (nums[0] if nums else None), None, note_s
    return "bought", words, nums[0], (nums[1] if len(nums) > 1 else None), note_s


def parse_quote(text: str):
    """A card typed without a price -> (query, forced). `forced` (prefix ?, price, bid, value) means a
    miss gets an answer too; otherwise the bot stays quiet when the text matches no card."""
    t = text.strip()
    if not t or len(t) > 80 or "http" in t or "\n" in t:
        return None
    m = re.match(r"(?i)^(?:\?|(?:price|bid|value)\b)[\s:?-]*", t)
    forced = bool(m)
    if m:
        t = t[m.end():]
    t = t.strip(" ?!.")
    return (t, forced) if t else None


def quote_reply(db, cid: str, now: float) -> str:
    """What to bid on a card: sold median, floor, and the max bid for +3 / +5 / +8 % net."""
    row = db.execute("select price from prices where card_id=? order by ts desc limit 1", (cid,)).fetchone()
    floor = row[0] if row else None
    st = sm.sale_stats(db, cid, now, 96, 24)
    head = f"💬 **{_card_label(cid)}**" + (f" · floor {k(floor)}" if floor else "")
    if not st or st["n"] < BID_MIN_SALES:
        return head + f"\nOnly {st['n'] if st else 0} sale(s) seen in 4 days: no reliable sold price, so no bid number."
    fair = st["fair"]
    bids = " · ".join(f"+{x}% net ≤ **{k(max_bid(fair, x))}**" for x in BID_NETS)
    under = f" · floor {(floor / fair - 1) * 100:+.1f}% vs sold" if floor else ""
    return (head + f"\nSold median **{k(fair)}** ({st['n24']} sales in 24 h, {st['n']} in 4 days, ±{st['sigma_pct']:.1f}%){under}"
            f"\nMax bid: {bids}" + ("\n⚠️ thin: fewer than 4 sales in 24 h" if st["n24"] < 4 else ""))


CHART_RE = re.compile(r"(?i)^(?:graph|chart|plot)\s+(.+?)(?:\s+(\d{1,2})\s*d(?:ays?)?)?\s*$")


def make_chart(db, cid: str, now: float, days: int = 3):
    """Hourly floor price of one card (min / median per hour) with the 4-day sold median and inferred
    sales marked. -> (png bytes, caption) or (None, reason)."""
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        import matplotlib.dates as mdates
        from datetime import datetime
        from zoneinfo import ZoneInfo
    except Exception as e:
        return None, f"chart library is not installed on the scanner ({e.__class__.__name__})"
    t0 = now - days * 86400
    rows = db.execute("select ts, price from prices where card_id=? and ts>=? order by ts", (cid, t0)).fetchall()
    hours: dict[int, list[int]] = {}
    for ht, pr in db.execute("select hour_ts, price from prices_hourly where card_id=? and hour_ts>=?", (cid, t0)):
        hours[int(ht // 3600)] = [pr]                      # older hours keep one stored price per hour
    for ts, pr in rows:
        hours.setdefault(int(ts // 3600), [])
    for h in {int(ts // 3600) for ts, _ in rows}:
        hours[h] = []
    for ts, pr in rows:
        hours[int(ts // 3600)].append(pr)
    if len(hours) < 6:
        return None, f"only {len(hours)} hourly price points for **{_card_label(cid)}** in {days} days"
    rows = rows or [(max(hours) * 3600, hours[max(hours)][-1])]
    hx = sorted(hours)
    tz = ZoneInfo("America/Chicago")
    xs = [datetime.fromtimestamp(h * 3600, tz) for h in hx]
    lo = [min(hours[h]) for h in hx]
    md = [sorted(hours[h])[len(hours[h]) // 2] for h in hx]
    hi = [max(hours[h]) for h in hx]
    sales = db.execute("select ts, price from sales_inferred where card_id=? and kind='sale' and ts>=?", (cid, t0)).fetchall()
    st = sm.sale_stats(db, cid, now, 96, 24)
    fig, ax = plt.subplots(figsize=(9, 4.2), dpi=110)
    ax.fill_between(xs, lo, hi, color="#5865F2", alpha=0.15, lw=0)
    ax.plot(xs, md, color="#5865F2", lw=1.8, label="floor (hourly median)")
    ax.plot(xs, lo, color="#5865F2", lw=0.8, alpha=0.6, label="hourly low")
    if sales:
        ax.scatter([datetime.fromtimestamp(t, tz) for t, _ in sales], [p for _, p in sales], s=14, color="#E67E22",
                   zorder=3, label=f"inferred sales ({len(sales)})")
    if st and st["n"] >= BID_MIN_SALES:
        ax.axhline(st["fair"], color="#2ECC71", ls="--", lw=1.2, label=f"sold median {k(st['fair'])}")
    ax.yaxis.set_major_formatter(lambda v, _: k(v))
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%a %H:%M", tz=tz))
    ax.xaxis.set_major_locator(mdates.HourLocator(byhour=range(0, 24, 6 if days <= 3 else 12), tz=tz))
    ax.grid(alpha=0.25)
    ax.legend(loc="best", fontsize=8)
    fig.autofmt_xdate()
    ax.set_title(f"{_card_label(cid)} · last {days} days (Central time)", fontsize=11)
    fig.tight_layout()
    import io
    buf = io.BytesIO()
    fig.savefig(buf, format="png")
    plt.close(fig)
    cur = rows[-1][1]
    cap = (f"📈 **{_card_label(cid)}** · now {k(cur)} · {days}d range {k(min(lo))} – {k(max(hi))}"
           f" ({(cur / md[0] - 1) * 100:+.1f}% vs start)")
    return buf.getvalue(), cap


_UNIT_S = {"m": 60, "min": 60, "mins": 60, "h": 3600, "hr": 3600, "hrs": 3600, "hour": 3600, "hours": 3600,
           "d": 86400, "day": 86400, "days": 86400}
_DUR = r"(\d+(?:[.,]\d+)?)\s*(min|mins|m|hours|hour|hrs|hr|h|days|day|d)\b"


def _dur_s(num: str, unit: str) -> float:
    return float(num.replace(",", ".")) * _UNIT_S[unit.lower()]


def extract_times(text: str):
    """Pull manual times out of a trade message: '2h ago' (when it happened) and 'held 3h' (hold time).
    -> (text without them, seconds ago | None, hold seconds | None)."""
    ago = held = None
    m = re.search(r"(?i)\b" + _DUR + r"\s+ago\b", text)
    if m:
        ago = _dur_s(m.group(1), m.group(2))
        text = text[:m.start()] + " " + text[m.end():]
    m = re.search(r"(?i)\b(?:held|hold|for)\s+" + _DUR, text)
    if m:
        held = _dur_s(m.group(1), m.group(2))
        text = text[:m.start()] + " " + text[m.end():]
    return text, ago, held


def buy_context(db, cid: str, price: int, now: float, at: float | None = None) -> dict:
    """The market around a buy: used to tune the scanner from the trades you log."""
    pl = _load_players().get(int(cid)) if cid.isdigit() else None
    row = db.execute("select price from prices where card_id=? order by ts desc limit 1", (cid,)).fetchone()
    floor = row[0] if row else None
    st = sm.sale_stats(db, cid, now, 96, 24)
    fair = int(st["fair"]) if st and st["n"] >= 4 else None
    rar = pl["rarityName"] if pl else "?"
    val = max(price, fair or 0)
    premium = val >= (100_000 if ("Icon" in rar or "Hero" in rar) else 300_000)
    lst = "volume" if cid in _VOL_AUTO else "premium" if premium else "general"
    a = db.execute("select kind, ts, price from alerts where card_id=? and ts>=? and ts<=? and kind not in ('owned') "
                   "order by ts desc limit 1", (cid, (at or now) - 6 * 3600, (at or now) + 60)).fetchone()
    return {"floor": floor, "fair": fair, "n24": st["n24"] if st else 0, "n96": st["n"] if st else 0,
            "under_sold": round((fair - price) / fair * 100, 1) if fair else None,
            "list": lst, "band": price_band(price), "rarity": rar,
            "holo": bool(pl and int(cid) in _load_holo(_load_players())), "ovr": pl["overall"] if pl else None,
            "alert": a[0] if a else None, "alert_age_min": round(((at or now) - a[1]) / 60) if a else None,
            "alert_price": a[2] if a else None}


def journal_text(db, days: int = 7) -> str:
    """Realized results of the trades you logged: by how you found them, list, price band and rarity."""
    since = time.time() - days * 86400
    rows = db.execute("select net, profit, hold_h, ctx, note, card_id from trades where sell_ts>=?", (since,)).fetchall()
    open_n = db.execute("select count(*) from held").fetchone()[0]
    if not rows:
        return f"📒 No closed trades in the last {days} days ({open_n} open). Log a sale with `sold Name, promo, price`."
    nets = [r[0] for r in rows]
    tot = sum(r[1] for r in rows)
    lines = [f"📒 **Your trades · last {days} d** · {len(rows)} closed ({open_n} open)",
             f"Profit **{tot:+,}** coins after tax · median net {(_med(nets) or 0):+.1f}% · win {sum(x > 0 for x in nets) / len(nets) * 100:.0f}% "
             f"· median hold {(_med([r[2] for r in rows]) or 0):.1f} h"]
    ctxs = [(json.loads(r[3] or "{}"), r) for r in rows]

    def split(title, keyf):
        g = collections.defaultdict(list)
        for c, r in ctxs:
            g[keyf(c, r)].append(r[0])
        parts = [f"{k_}: {len(v)} · {(_med(v) or 0):+.1f}%" for k_, v in sorted(g.items(), key=lambda kv: -len(kv[1]))]
        lines.append(f"{title}: " + " | ".join(parts))
    split("By source", lambda c, r: ("alert: " + c["alert"]) if c.get("alert") else (r[4] or "own find"))
    split("By list", lambda c, r: c.get("list", "?"))
    split("By price", lambda c, r: c.get("band", "?"))
    split("By promo", lambda c, r: str(c.get("rarity", "?")).replace("Team of the week", "TOTW") + (" holo" if c.get("holo") else ""))
    under = [c["under_sold"] for c, r in ctxs if c.get("under_sold") is not None]
    if under:
        lines.append(f"You bought a median **{_med(under):+.1f}%** under the 4-day sold price")
    return "\n".join(lines)[:1900]


def undo_last(db) -> str:
    """Revert the last buy/sell you logged."""
    la = get_meta(db, "last_action")
    if not la:
        return "Nothing to undo."
    a = json.loads(la)
    set_meta(db, "last_action", "")
    if a["t"] == "buy":
        db.execute("delete from held where card_id=?", (a["card"],))
        if a.get("prev"):
            db.execute("insert or replace into held values (?,?,?,?,?,?)", a["prev"])
        return f"↩️ Removed your last buy of **{_card_label(a['card'])}**" + (" (the earlier entry is back)." if a.get("prev") else ".")
    db.execute("delete from trades where id=?", (a["trade"],))
    db.execute("insert or replace into held(card_id, price, target, ts, ctx, note) values (?,?,?,?,?,?)", a["held"])
    return f"↩️ Reopened **{_card_label(a['card'])}**: the sale was removed from the journal."


def held_cards(db) -> dict[str, int | None]:
    """purchased.json plus the cards you reported in the channel (the file wins on a clash)."""
    out = load_purchased()
    for cid, price, target in db.execute("select card_id, price, target from held"):
        if cid not in out:
            out[cid] = price
            if target:
                PURCHASED_TARGETS[cid] = target
    return out


def _card_label(cid: str) -> str:
    pl = _load_players()
    row = pl.get(int(cid)) if cid.isdigit() else None
    return (f"{row['cardName']} · {row['rarityName']}" + (" 🃏 Holo" if int(cid) in _load_holo(pl) else "")) if row else cid


def _webhook_note(db, key: str, text: str) -> None:
    """One-time notice through the webhook (the bot may be exactly what is broken)."""
    if get_meta(db, key) == text:
        return
    set_meta(db, key, text)
    try:
        requests.post(WEBHOOK_URL, json={"content": text}, timeout=10)
    except Exception as e:
        print(f"[warn] notice failed: {e}")


def poll_channel(db, cards_map: dict, now: float) -> None:
    """Read new messages you typed in the alert channel and turn them into held cards."""
    if not bot_on():
        _webhook_note(db, "bot_state", "🤖 Bot is off: DISCORD_BOT_TOKEN / DISCORD_CHANNEL_ID are empty in the scanner "
                                       "(check the GitHub secret names). Alerts still use the webhook.")
        return
    db.execute("delete from held where ts < ?", (now - HELD_KEEP_DAYS * 86400,))
    last = get_meta(db, "bot_last_msg")
    path = f"/channels/{BOT_CHANNEL}/messages?limit=50" + (f"&after={last}" if last else "")
    r = _bot("GET", path)
    if r is None or not r.ok:
        code, body = getattr(r, "status_code", "?"), getattr(r, "text", "")[:160]
        print(f"[warn] bot poll failed: {code} {body}")
        hint = {401: "token is wrong or was reset", 403: "the bot cannot see or read this channel (permissions)",
                404: "channel id is wrong or the bot is not in that server"}.get(code, "")
        _webhook_note(db, "bot_state", f"🤖 Bot cannot read the channel: HTTP {code} {hint} · {body}")
        return
    msgs = sorted(r.json(), key=lambda m: int(m["id"]))
    if msgs:
        set_meta(db, "bot_last_msg", msgs[-1]["id"])
    elif not last:
        set_meta(db, "bot_last_msg", "0")
    if not last:
        try:
            _bot("POST", f"/channels/{BOT_CHANNEL}/messages", json={"content":
                 "🤖 Bot online. Type a card name for a bid price (`Carpenter holo totw`), or `Name, promo, price` after you buy "
                 "(`sold Name, promo` to stop)."})
            set_meta(db, "bot_state", "online")
        except Exception as e:
            print(f"[warn] bot hello failed: {e}")
        return                                             # first run: only remember where we are
    if not msgs:
        return
    for m in msgs:
        if m.get("author", {}).get("bot"):
            continue
        text = m.get("content", "")
        if not text:
            print("[warn] bot sees empty message text: switch on the Message Content intent in the Developer Portal")
            _webhook_note(db, "bot_intent_note", "🤖 The bot sees your message but not its text: switch on **Message Content Intent** "
                          "(Developer Portal → your app → Bot → Privileged Gateway Intents), save, and type again.")
            continue
        low = text.strip(" !?.").lower()
        if low == "undo":
            reply = undo_last(db)
            db.commit()
            try:
                _bot("POST", f"/channels/{BOT_CHANNEL}/messages",
                     json={"content": reply[:1900], "message_reference": {"message_id": m["id"]},
                           "allowed_mentions": {"parse": []}})
            except Exception as e:
                print(f"[warn] bot reply failed: {e}")
            continue
        if low in ("holding", "holdings", "held", "portfolio", "inventory", "active cards", "open", "opened", "open cards", "opened cards", "bought list", "bought cards", "my cards", "open positions"):
            try:
                _send_long(holding_text(db, cards_map, now), m["id"])
            except Exception as e:
                print(f"[warn] bot reply failed: {e}")
            continue
        if low in ("market", "market now", "state"):
            try:
                _send_long(market_text(db), m["id"])
            except Exception as e:
                print(f"[warn] bot reply failed: {e}")
            continue
        if low in ("weekly", "weekly calls"):
            try:
                _send_long(weekly_text(db), m["id"])
            except Exception as e:
                print(f"[warn] bot reply failed: {e}")
            continue
        if low in ("fills", "fill"):
            try:
                _send_long(fills_text(db), m["id"])
            except Exception as e:
                print(f"[warn] bot reply failed: {e}")
            continue
        if low in ("calls", "call"):
            try:
                _send_long(calls_text(db), m["id"])
            except Exception as e:
                print(f"[warn] bot reply failed: {e}")
            continue
        if low in ("shadow", "adaptive"):
            try:
                _send_long(shadow_text(db), m["id"])
            except Exception as e:
                print(f"[warn] bot reply failed: {e}")
            continue
        jm = re.fullmatch(r"(?:trades|journal)(?:\s+(\d{1,3}))?", low)
        if jm:
            try:
                _send_long(journal_text(db, int(jm.group(1) or 7)), m["id"])
            except Exception as e:
                print(f"[warn] bot reply failed: {e}")
            continue
        hm = re.fullmatch(r"(?i)(?:hold|held)\s+(.+?)[,\s]+" + _DUR, text.strip())
        if hm:                                             # fix the hold time of your last trade in that card
            cid_h, why_h = resolve_card(hm.group(1))
            if not cid_h:
                reply = f"❓ {why_h}"
            else:
                tr = db.execute("select id, sell_ts, buy_price, sell_price from trades where card_id=? order by id desc limit 1",
                                (cid_h,)).fetchone()
                if not tr:
                    reply = f"❓ No closed trade for **{_card_label(cid_h)}** yet."
                else:
                    hs = _dur_s(hm.group(2), hm.group(3))
                    db.execute("update trades set hold_h=?, buy_ts=? where id=?", (hs / 3600, tr[1] - hs, tr[0]))
                    reply = f"🕒 **{_card_label(cid_h)}**: hold time set to **{hs / 3600:.1f} h** on your last trade."
            db.commit()
            try:
                _bot("POST", f"/channels/{BOT_CHANNEL}/messages",
                     json={"content": reply[:1900], "message_reference": {"message_id": m["id"]},
                           "allowed_mentions": {"parse": []}})
            except Exception as e:
                print(f"[warn] bot reply failed: {e}")
            continue
        cm = CHART_RE.match(text.strip())
        if cm:
            cid_c, why_c = resolve_card(cm.group(1))
            png, cap = (None, why_c) if not cid_c else make_chart(db, cid_c, now, int(cm.group(2) or 3))
            try:
                ref = {"message_id": m["id"]}
                if png:
                    cap += f"\n🔎 [Interactive chart]({chart_url(cid_c)})"
                    _bot("POST", f"/channels/{BOT_CHANNEL}/messages",
                         data={"payload_json": json.dumps({"content": cap[:1900], "message_reference": ref,
                                                           "allowed_mentions": {"parse": []}})},
                         files={"files[0]": ("chart.png", png, "image/png")})
                else:
                    _bot("POST", f"/channels/{BOT_CHANNEL}/messages",
                         json={"content": f"❓ {cap}"[:1900], "message_reference": ref, "allowed_mentions": {"parse": []}})
            except Exception as e:
                print(f"[warn] bot chart failed: {e}")
            continue
        text, ago_s, held_s = extract_times(text)
        parsed = parse_held_message(text)
        forced = True
        if not parsed:
            q = parse_quote(text)
            if not q:
                continue
            parsed, forced = ("quote", q[0], None, None, None), q[1]
        action, query, price, target, note = parsed
        cid, why = resolve_card(query)
        if not cid:
            if action == "quote" and not forced and (why.startswith(("no card found", "empty")) or len(query) < 4):
                continue                                   # ordinary chat, not a card
            reply = f"❓ {why}"
        elif action == "quote":
            reply = quote_reply(db, cid, now)
        elif action == "sold":
            row = db.execute("select price, target, ts, ctx, note from held where card_id=?", (cid,)).fetchone()
            if price is None:
                db.execute("delete from held where card_id=?", (cid,))
                reply = f"👋 Stopped tracking **{_card_label(cid)}** (no sell price given, so no trade was recorded)."
            elif not row or not row[0]:
                reply = (f"❓ No open buy for **{_card_label(cid)}**. Log it first: `bought {query}, <price>` "
                         f"(then `sold {query}, {k(price)}`).")
            else:
                buy, tgt0, bts, ctx, bnote = row
                sell_ts = now - (ago_s or 0)
                if held_s is not None:
                    bts = sell_ts - held_s                    # hold time typed by you wins over the clock
                net = (price * (1 - EA_TAX) / buy - 1) * 100
                profit = int(price * (1 - EA_TAX) - buy)
                hold = max(0.0, (sell_ts - bts) / 3600)
                cur = db.execute("insert into trades(card_id, buy_price, buy_ts, sell_price, sell_ts, net, profit, hold_h, ctx, note) "
                                 "values (?,?,?,?,?,?,?,?,?,?)",
                                 (cid, buy, bts, price, sell_ts, net, profit, hold, ctx, " ".join(x for x in (bnote, note) if x) or None))
                db.execute("delete from held where card_id=?", (cid,))
                set_meta(db, "last_action", json.dumps({"t": "sell", "trade": cur.lastrowid, "card": cid,
                                                        "held": [cid, buy, tgt0, bts, ctx, bnote]}))
                hs = f"{hold:.1f} h" if hold < 48 else f"{hold / 24:.1f} d"
                reply = (f"💰 **{_card_label(cid)}** · bought {k(buy)} → sold {k(price)} · **{net:+.1f}%** net after tax "
                         f"({profit:+,} coins) · held {hs}\nSaved to your trade journal (`trades` shows the summary, `undo` reverts this).")
        else:
            prev = db.execute("select * from held where card_id=?", (cid,)).fetchone()
            buy_ts = now - (ago_s or 0)                       # "2h ago": you bought it earlier than you typed it
            ctx = buy_context(db, cid, price, now, at=buy_ts)
            db.execute("insert or replace into held(card_id, price, target, ts, ctx, note) values (?,?,?,?,?,?)",
                       (cid, price, target, buy_ts, json.dumps(ctx), note))
            set_meta(db, "last_action", json.dumps({"t": "buy", "card": cid, "prev": list(prev) if prev else None}))
            st = sm.sale_stats(db, cid, now, PREMIUM_SALE_WINDOW_H, PREMIUM_HALFLIFE_H)
            floor_t = price / (1 - EA_TAX) * (1 + OWNED_MIN_NET / 100)
            tgt = target or (max(st["fair"], floor_t) if st and st["n"] >= 4 else floor_t)
            reply = (f"✅ Tracking **{_card_label(cid)}** · bought {k(price)} · sell alert at **{k(tgt)}**"
                     + (" (your target)" if target else " (4-day sold, at least +3% net)" if st and st["n"] >= 4 else " (+3% net)")
                     + (f" · floor now {k(ctx['floor'])}" if ctx.get("floor") else "")
                     + (f"\nContext saved: {ctx['list']} list" + (f", {ctx['under_sold']:+.1f}% under 4-day sold" if ctx.get("under_sold") is not None else "")
                        + (f", after a {ctx['alert']} alert {ctx['alert_age_min']} min ago" if ctx.get("alert") else ", no alert for it")))
        db.commit()
        try:
            _bot("POST", f"/channels/{BOT_CHANNEL}/messages",
                 json={"content": reply[:1900], "message_reference": {"message_id": m["id"]},
                       "allowed_mentions": {"parse": []}})
        except Exception as e:
            print(f"[warn] bot reply failed: {e}")
    db.commit()


def run_cycle(db, dry_run: bool, watchlist: set[str] | None = None,
              spikes_on: bool = True, notify: bool = True) -> bool:
    """One scan. Returns False (and does nothing) if fut.gg has no new prices."""
    now = time.time()
    prev = db.execute("select max(ts) from prices").fetchone()[0]   # last saved scan
    try:
        watchlist = (watchlist or set()) | auto_watch_ids(db, now)   # manual + auto
        try:
            poll_channel(db, {}, now)                 # things you typed in the channel: bought / sold
        except Exception as e:
            print(f"[warn] channel poll failed: {e}")
        try:
            read_reactions(db, now)                   # ✅ / ❌ / 💤 on drop alerts
        except Exception as e:
            print(f"[warn] reaction read failed: {e}")
        purchased = held_cards(db)                    # purchased.json + cards you typed in the channel; re-read each scan
        cards = fetch_market(watchlist | set(purchased), last_hash=get_meta(db, "dyn_hash"))
        if cards is None:
            print(f"[info] {local_stamp()} feed unchanged, skipped")
            return False
        register_cards(db, _load_players().keys(), now)
        embeds = scan(db, cards, now, watchlist, spikes_on, purchased=purchased)   # judge against history first
        sig = "\n".join(PURCHASED_PROBLEMS)                 # tell you once about unusable entries
        if sig != (get_meta(db, "purchased_warn") or ""):
            if sig:
                embeds.append({"title": "⚠️ purchased.json: fix these entries",
                               "description": "\n".join("• " + x for x in PURCHASED_PROBLEMS),
                               "color": 0xE67E22})
            set_meta(db, "purchased_warn", sig)
        post(embeds, dry_run, db)
        try:
            weekly_calls(db, cards, now, dry_run)
        except Exception as e:
            print(f"[warn] weekly calls failed: {e}")
        save_snapshot(db, cards, now)
        try:
            write_bid_sheet(db, cards, now)
        except Exception as e:
            print(f"[warn] bid sheet failed: {e}")
        try:
            record_index_hours(db, now)                        # permanent hourly index record
            maybe_post_index(db, now, dry_run)                 # market index, every few hours
            maybe_post_summary(db, now, dry_run)               # 12-hour summary, at 7 and 19 Austin time
            maybe_post_buy_windows(db, now, dry_run)           # buy windows, once a day
            maybe_post_scorer(db, now, dry_run)                # shadow dip-scorer scoreboard
        except Exception as e:                                 # never let the index break a scan
            print(f"[warn] market index failed: {e}")
        found = sm.update(db, [(c.card_id, c.price, rgroup(c), price_band(c.price)) for c in cards]
                          + [(c.card_id, 0, rgroup(c), None) for c in EMPTY_MARKET],
                          now, band_fn=price_band)
        if found:
            print(f"[info] inferred {found} listing(s) gone (sold or expired)")
        resolve_outcomes(db, now)
        try:
            resolve_dip_events(db, now)
        except Exception as e:
            print(f"[warn] dip ledger resolve failed: {e}")
        try:
            resolve_shadow(db, now)
            update_gates(db, now)
            resolve_alive(db, now)
            calibrate_calls(db, now)
            resolve_calls(db, now)
        except Exception as e:
            print(f"[warn] shadow resolve failed: {e}")
        last_ts = get_meta(db, "dyn_ts")
        if last_ts:
            print(f"[info] feed updated {now - float(last_ts):.0f}s after the previous update")
        set_meta(db, "dyn_hash", _cache.get("dyn_hash"))
        set_meta(db, "dyn_ts", now)
    except Exception as e:
        notice(f"⚠️ {PLATFORM_LABEL} scan failed: {str(e)[:300]}", dry_run)
        raise
    stamp = local_stamp()
    print(f"[info] {stamp} scanned {len(cards)} cards, posted {len(embeds)} embed(s)")
    gap = f" · {fmt_gap(now - prev)} since last scan" if prev else " · first scan"
    via = os.environ.get("GITHUB_EVENT_NAME", "")      # set by GitHub Actions
    via = f" · via {via}" if via else ""
    if notify:
        notice(f"🔄 {PLATFORM_LABEL} scan ran at {stamp} · {len(cards)} cards · "
               f"{len(embeds)} alert embed(s){gap}{via}", dry_run)
    return True


def main() -> None:
    global MAX_LINES, MIN_PRICE, MAX_PRICE
    ap = argparse.ArgumentParser()
    ap.add_argument("--demo", action="store_true")
    ap.add_argument("--dry-run", action="store_true", help="print, don't send")
    ap.add_argument("--once", action="store_true",
                    help="one scan then exit (for GitHub Actions / cron)")
    ap.add_argument("--runs", type=int, default=int(os.environ.get("FC_RUNS", "1")),
                    help="with --once: scan this many times in one launch (default 1)")
    ap.add_argument("--run-gap", type=float, default=float(os.environ.get("FC_RUN_GAP", "60")),
                    help="seconds between the scans of one launch (default 60, min 30)")
    ap.add_argument("--interval", type=float, default=POLL_SECONDS,
                    help="seconds between scans in loop mode (minimum 30)")
    ap.add_argument("--max-scans", type=int, default=0,
                    help="stop after this many scans (0 = run forever)")
    ap.add_argument("--db", default=DB_PATH, help="price history database file")
    ap.add_argument("--watchlist", default=None, metavar="FILE",
                    help="JSON file with a list of card IDs to always post prices for")
    ap.add_argument("--max-lines", type=int, default=MAX_LINES,
                    help="maximum number of cards to display per section/embed (default: 16, 0 = unlimited)")
    ap.add_argument("--min-price", default=None,
                    help="minimum card price of interest (e.g. 20000 or '20k')")
    ap.add_argument("--max-price", default=None,
                    help="maximum card price of interest (e.g. 1000000 or '1M')")
    args = ap.parse_args()
    if args.max_lines is not None:
        MAX_LINES = args.max_lines
    if args.min_price is not None:
        MIN_PRICE = parse_price(args.min_price)
    if args.max_price is not None:
        MAX_PRICE = parse_price(args.max_price)
    watchlist = load_watchlist(
        args.watchlist or (WATCHLIST_FILE if os.path.exists(WATCHLIST_FILE) else None))
    if args.interval < 30:
        raise SystemExit("--interval must be at least 30 seconds (be kind to fut.gg)")

    if not args.dry_run and not WEBHOOK_URL:
        raise SystemExit("Set DISCORD_WEBHOOK_URL (or use --dry-run)")

    if args.demo:
        db = open_db(":memory:")
        now = time.time()
        cards = demo_seed(db, now)
        embeds = scan(db, cards, now)
        print(f"[demo] {len(embeds)} embed(s)")
        post(embeds, args.dry_run)
        return

    db = open_db(args.db)
    if args.once:
        if args.runs <= 1:
            run_cycle(db, args.dry_run, watchlist)   # errors fail the run, visible in Actions
            _write_history_safe(db)
            return
        if args.run_gap < 30:
            raise SystemExit("--run-gap must be at least 30 seconds")
        failed = 0
        first = True          # spike alerts and the status line: first executed scan only
        for i in range(args.runs):
            if i:
                time.sleep(args.run_gap)
            print(f"[info] run {i + 1}/{args.runs}")
            try:
                if run_cycle(db, args.dry_run, watchlist, spikes_on=first, notify=first):
                    first = False
            except Exception as e:
                failed += 1
                print(f"[warn] run {i + 1} failed: {e}")
        _write_history_safe(db)
        if failed == args.runs:
            raise SystemExit("every scan failed")
        return
    done = failed = 0
    while True:
        try:
            run_cycle(db, args.dry_run, watchlist)
        except Exception as e:
            failed += 1
            print(f"[warn] {e}")
        done += 1
        if args.max_scans and done >= args.max_scans:
            break
        time.sleep(args.interval)
    if failed == done:
        raise SystemExit("every scan failed")


if __name__ == "__main__":
    main()
