# Contrapunctus XII · FUT Trader

An automated **EA FC 27 Ultimate Team PC-market scanner**. Every 15 minutes it reads fut.gg's public
price files, keeps a history in SQLite, infers real sales from floor-price moves, and posts dip,
buy-signal and sell alerts to a Discord webhook.

- Data source: **fut.gg only** (static price files on `r2.fut.gg`). No EA login, no real sales log.
- Platform: PC (`FC_PLATFORM=pc`; `ps` is supported in code).
- Timezone shown in notices and reports: Austin (`America/Chicago`, `FC_TIMEZONE`).
- This README describes `main`. Branch-only extras are in [Branch `buy-windows`](#branch-buy-windows).

> **Keep this file in sync.** Whenever an alert rule, threshold, table or retention period changes,
> update the matching section here in the same commit and bump the "Last updated" line at the bottom.

---

## 1. How it runs

| Piece | What it does |
|---|---|
| `.github/workflows/scan.yml` | Launched every 15 min (a backup `cron` plus an outside timer via `workflow_dispatch`). One launch = **30 checks, 30 s apart** (~15 min, so the next queued launch starts right after and the gap between launches is about a minute) (`FC_RUNS`, `FC_RUN_GAP`). A scan is skipped when fut.gg has not published new prices (it publishes about every 5–6 min, so most of the 30 checks per launch are skipped; this feed cadence, not the scanner, is the limit on alert speed). The workflow installs `requests` and `curl_cffi`: fut.gg's CDN sometimes answers bots with 403, so requests use browser headers with Chrome impersonation and retry 3 times. Never two at once (`concurrency: fc-scan`). |
| `fc_market_scanner.py` | The scanner: fetch → judge → post → save. |
| `sales_model.py` | Infers completed sales from floor moves (section 3). |
| `data` branch | Holds the SQLite database as one **gzip-compressed** file `market_pc.db.gz`, force-pushed as a single commit after every launch so the repo never grows. Non-`main` branches use `data-<branch>`. The workflow restores it at the start and saves it at the end (even if the scan failed). |
| `refresh-cards.yml` | When you commit `bundle.json`, rebuilds `players.json` / `holo_ids.json`, commits them, deletes the bundle and posts the new cards to Discord. |
| `userscript/fut_card_refresh.user.js` | Tampermonkey helper on fut.gg (see section 7). |

Order inside one scan (`run_cycle`): fetch prices → register new cards → **judge against history**
(`scan`) → post embeds → **then** save the snapshot → update the market index / reports → feed the sales
model → resolve old dip outcomes. Judging first means every alert compares the new price with
history that does not yet contain it.

Which cards are tracked: every special card in `players.json` priced ≥ `MIN_TRACK_PRICE` (5k), plus any
watched or purchased card. Alerts only consider cards ≥ `FC_MIN_PRICE` (15k) and ≤ `FC_MAX_PRICE` (2M).

## 2. Repository files

| File | Purpose |
|---|---|
| `players.json` | All special cards (id, name, rating, rarity, URL, image). Built by `setup.py`/`build_players.py` from saved fut.gg list pages (`pages/`). |
| `holo_ids.json` | Ids of holographic cards. fut.gg's data has no holo flag, so holos are labelled from here (`🃏 Holo`). |
| `watchlist.json` | Manual watchlist. **Empty on purpose**: the whole watchlist is dynamic. |
| `watch_seed.json` | 13 cards that seed the auto-watchlist once (with a 3-day grace period). |
| `purchased.json` | Cards you hold: `{"<card id or "name promo">": {"price": 399000, "target": 445000, "name": "…"}}`. `target` is optional. Re-read every scan. You commit it yourself. |
| `bundle.json` | Transient: produced by the userscript, consumed by `refresh-cards.yml`. |
| `setup.py`, `build_players.py`, `apply_bundle.py`, `report_refresh.py`, `holo_lookup_console.js` | Card-list refresh tooling. |
| `test_scan.py` | Quick manual test runner (`--demo` previews alert formatting with fake data). |

CLI: `python fc_market_scanner.py --once --runs 13 --run-gap 60` (Actions), `--dry-run` (print, don't post),
`--demo --dry-run` (fake data).

---

## 3. Data stored (the SQLite database)

Everything lives in `market_pc.db` (gzip-compressed on the `data` branch). One retention length
governs every long-term table: **8 weeks** (`HISTORY_DAYS = 56`). The size is a few tens of MB
uncompressed (≈ one third of that compressed); GitHub's 100 MB file limit is not a concern.

### 3.1 Price history, in three tiers

| Table | Grain | Kept | Notes |
|---|---|---|---|
| `prices` | every scan (one per fut.gg price update, about every 5–6 min), every tracked card | **26 h** (`RAW_HOURS`) | The raw floor ("cheapest BIN") snapshots. Source of the 24 h stats, the fast-drop reference, the card behaviour type and thin-card filter. |
| `prices_hourly` | median floor per card per hour | **28 days** (Active & Mixed cards) · **current day only** for Quiet cards | Written when raw rows age out. |
| `prices_daily` | per card per UTC day: open, high, low, median, close, hours present, hour-to-hour changes | **56 days** | Built when hourly rows age out (Quiet cards roll up almost immediately). |

Quiet cards barely move, so they do not need hourly history; the type rarely changes.

### 3.2 Inferred sales (see "Sales inference" below)

| Table | Grain | Kept |
|---|---|---|
| `floor_state` | one row per card: the small stack of listings currently being tracked | live state |
| `sales_inferred` | one row per inferred sale/ambiguous disappearance: time, price, group, price band, kind, listing-age window | **4 days** (`SALES_RAW_DAYS`). Active non-premium cards keep them only ~26 h (their floor path already tells the story); Icons/Heroes, Mixed and Quiet cards keep the full 4 days. |
| `sales_hourly` | per card per hour: sales count, ambiguous count, median, lowest sale | **42 days**, all cards |
| `sales_daily` | per card per day: counts, median, low, high | **56 days** |

### 3.3 Market-wide and research tables

| Table | What | Kept |
|---|---|---|
| `index_ret` | hourly return of the equal-weighted price basket for each segment (All specials, Icons, Heroes, TOTW, Other promos, Holos) **and** each behaviour type (Active/Mixed/Quiet) | 56 days |
| `dip_events` | the **dip ledger** (includes `d6`, the % vs the 6 h-ago reference, and the Austin weekday/hour for buy-window research): every card ≥ 8% under its 24 h median, once per 6 h episode, with its situation (behaviour type, depth, market move, persisted?, fair value, nearby sale, weekday/hour) and later outcomes (net result at +15 min, +1 h, +3 h, +6 h, +12 h, and best exit within 3 h; `999` = unresolvable) | 56 days |
| `outcomes` | dips that were actually **alerted**, with the floor 1/3/6 h later (net of tax + haircut). Kept for review of alerted and 6 h dips (no longer shown in alerts) | 30 days |

### 3.4 State tables

| Table | What |
|---|---|
| `alerts` | what was posted, per card, kind, time and price (drives cooldowns / repeat filters) |
| `seen` | when each card id first appeared in `players.json` (new-card mute) |
| `watch_auto` | the auto-watchlist and when each card was last confirmed |
| `watch_positions` | open watchlist buys: card, buy price, target, buy time, estimated hours, "reassess" warning sent? |
| `meta` | key/value: feed hash, last post times, last roll-up, etc. |

### 3.5 Sales inference (how "sales" are obtained)

fut.gg publishes only each card's **floor** (cheapest listing). EA listings last a fixed 1, 3, 6 or 12
hours. `sales_model.py` keeps a stack of known listings per card; when the floor listing disappears:

- it vanished at an age that matches **no** listing duration → **`sale`** (sold at exactly its listed price);
- its age matches a duration within ±90 s → **`ambiguous`** (probably expired; never counted as a sale);
- listings that were already there when first seen have no known age and are not classified.

Limits to keep in mind: roughly **40 % recall** (it misses same-price stack sales), a gap of > 20 min between
scans resets a card's state, and the figures are *inferred*, not an official sales log.

`sale_stats` turns the last 4 days of `sale` rows into **fair value** (recency-weighted median, 24 h
half-life), **σ%** (robust spread), **n / n24**, the median of the last 3 sales, and `p3`, the chance of a
sale within 3 h (`1 − e^(−3·rate)` from the 24 h sale rate).

### 3.6 Card behaviour types

From the last 26 h of raw floor snapshots (≥ 40 snapshots, median ≥ 10k), the share of updates where the floor did not change:

| Type | Floor unchanged in | Meaning |
|---|---|---|
| **Active** | ≤ 30 % of updates | busy, thin pile; the floor moves with real trading |
| **Quiet** | ≥ 60 % | deep pile or little trading; floor barely moves |
| **Mixed** | in between | |

Used for: dip cooldowns, retention (Quiet), the dip ledger, buy-window rhythm, sales pruning. Cached hourly.

---

## 4. Which cards get which rule

1. **Muted**: cards new to `players.json` stay silent for **4 days** (`FC_NEW_CARD_DAYS`); a bulk add of > 120 ids at once is treated as a list update, not a promo drop.
2. **Thin-card filter** (applies to everything, including the watchlist): no alerts for a card that has
   **< 15 inferred sales in 4 days**, or whose 24 h floor p10–p90 spread is **> 60 %** of its median, or whose
   floor is **> 2×** its 4-day sold median (the cheap listings are gone; what is left is not the market).
3. **TOTW fodder**: TOTW cards under 15k are skipped.
4. **Watched or held** cards skip the price-range / new-card filters and the normal lists; they use the
   watchlist rules (section 5.4–5.5).
5. **Three lists decide which dip alert a card can get** (a card belongs to the first that applies):
   **📦 Volume list** (8 % Volume Drop, section 5.2b) · **💎 Premium list** (premium detector, section 5.3) · **⚡ general** (everything else: 10 % Fast Drop, section 5.2).
   A volume-list card is *also* scanned for premium alerts if it is on the premium list (a Hero at 100k can get both).
6. **Premium list**: Icons/Heroes (and their holos) worth ≥ **100k**, any other special (promo, TOTW … and holos) worth ≥ **300k**,
   or any card ≥ 100k with ≥ 20 inferred sales in 4 days. Value is judged on the higher of the current price and
   its 24 h median, so a card that dips stays on the list. Premium-list cards get **only** the premium detector
   (they are left out of the 6 h and fast-drop alerts).
7. Everything else: **standard** rules (6 h dip, fast drop).

**Market adjustment:** dips are measured *beyond the card's peer group* (Icon, Hero, TOTW, other promo, holo …). The group's
median move is subtracted, so a market-wide slide does not look like 200 separate dips.

## 5. Alerts and their logic

`EA_TAX = 5 %`. "Net" always means profit after the 5 % tax. Alert order in Discord: dips, fast drops, volume drops, premium
dips, watchlist buy, watchlist sell, owned-card alerts, then the red premium alert **last** (so it sits at the bottom, where you look first).

### 5.0 One common shape for buy alerts
Fast Drop, Volume Drop, Premium Dip, Premium below 4-day sold and Watchlist Buy (and the off-by-default 6 h dip) all show a card in the same four lines:
1. `### price · name · promo` (watch alerts add ⭐ / 🔁)
2. **Trigger**: what moved, e.g. `📉 -8.5% · was 38.2k at the previous update (5 min ago)` or `🟠 -12% · vs 24 h median / 4-day sold …` with `[open]`.
3. **Target**: `↳` where to sell: the sold (or 24 h median) price, net after tax and break-even. Fast / Volume drops show it with 🟢 / 🟡 / ⚪ for how far under the 4-day sold price the floor is.
4. **Card facts**: `↳ 🏷 Active|Mixed|Quiet · volume|premium|general|watchlist list · size · sales/24 h · holo`. Active = the floor moves often, Quiet = it rarely moves, `type n/a` = not classified yet (too few snapshots). Filled at scan time for every alerted card (`fill_facts`).
Then the player name in a code block (copy button). Watchlist Buy adds its estimated-sell-time line between the facts and the name.

### 5.1 📉 Dip Alert · vs 6 h ago (regular cards) — **OFF by default** (`FC_DIP6H_ALERTS=1` turns it back on)
Turned off because 6 h dips did not pay after tax in practice, **but the rule still runs silently**: every 6 h dip is scored and logged to `outcomes` (floor 1/3/6 h later), and each dip-ledger event stores its `d6` (% vs the 6 h-ago reference) so longer-hold / buy-window research keeps its data. When on:
- Reference = median of the hour before "6 h ago" (needs ≥ 12 snapshots in 24 h).
- Fires when the price is **≥ 8 % below the reference after the market adjustment**, **and** below its 24 h median ("usual") **and** at or under its recent-sales average.
- Grouped by card version; a tier emoji shows depth (🔴 15 %+ · 🟠 12–15 % · 🟢 8–12 %).
- Each line can carry: **% chance to sell within 3 h**. (The old "similar dips x/y profitable" score line and the seasonal-drift estimate were removed: not useful.)
- **Cooldown by behaviour type**: Active 5 min · Mixed 10 min · Quiet 15 min (`FC_DIP_COOLDOWN_*`); inside the cooldown it only re-posts if the price fell another 3 %.

### 5.2 ⚡ Fast Drop · vs the previous price update
- Reference = the price at the previous fut.gg update (median of the snapshots in the last `FC_FLASH_WINDOW_MIN` minutes, default 1, else the newest earlier snapshot). **fut.gg publishes new prices only about every 5–6 minutes** (measured: median spacing 6 min, 90 % under 7 min), so in practice this is "the drop since the last update" and each line shows how many minutes ago that was. Cards ≥ 10k, not on the premium list.
- Fires at **≥ 10 %** below it after market adjustment (`FC_FLASH_DIP_PCT`; was 8 %, but 8–10 % drops returned ≈ +1 % net on cards under 100k). There is no separate crash tier. Same per-type cooldowns as dips (Active 5 / Mixed 10 / Quiet 15 min).
- **Net-profit filter:** the alert is posted **only if selling at the 4-day sold median (recency-weighted, needs ≥ 8 sales) would net at least +5 % after the 5 % EA tax** (`FC_FAST_MIN_NET`), the same "net at sold" figure the post shows. That means the floor must sit about 9.5 % or more under sold. **Liquid cards** (≥ 10 inferred sales in 24 h, `FC_FAST_LIQUID_N24`, and every volume-list card) need only **+3 % net** (`FC_FAST_LIQUID_MIN_NET`, about 7.6 % under sold) because they can be flipped right away. On past alerts this rule keeps about 320 of 490 alerts a day and lifts the median 3 h result from +4.8 % to +6.7 % (win rate 72 % to 77 %); the dropped ones averaged +1.9 %. A drop still over the sold price never alerts (past ones lost −2 % to −16 %). Cards without enough sales data are not alerted.
- **Hint lines** (see 5.0): 🟢 net 8 %+ at sold · 🟡 net 5–8 % · ⚪ liquid / volume card, net 3–5 %, then the card-facts line (behaviour type, list, size, sales/24 h, holo).
- Reading it: the profit comes from being first. When the cheap listing is still there on the next scan the 3 h result was negative (price reset lower); when it was gone (sniped) the floor bounced back.

### 5.2b 📦 Volume Drop · vs the previous price update (volume list)
Its own blue embed, separate from ⚡ Fast Drop. Same reference (previous fut.gg update), same market adjustment, same cooldowns and thin-card filter, but:
- Fires at **≥ 8 %** (`FC_FAST_VOLUME_DIP_PCT`) instead of 10 %, measured as the **raw** drop vs the previous update (no peer-group market adjustment: they are meant to be flipped within the hour, and the group's median move per update is ~0 anyway); **no sold-median filter** (these cards flip right away; the card still needs some recorded sales for the hint line).
- **The list is fully dynamic** (no manual file), rebuilt hourly from the sales model; a card is on it when: floor 12k–160k, ≥ 60 inferred sales in 24 h (`FC_VOLUME_MIN_N24`) and ≥ 40 in 96 h (`FC_VOLUME_MIN_N96`), sale-price noise σ ≤ 10 % (`FC_VOLUME_MAX_SIGMA`), floor ≤ `FC_VOLUME_MAX_PRICE`; a card stays on 48 h after it last qualified.
- Scanned even if the card is on the premium list.
- Evidence: cards with ≥ 40 sales/24 h, drops 5–7 %: median −1.6 % net at 3 h (38 % winners) · 7–10 %: +0.1 % (52 %) · ≥ 10 %: +5.1 % (73 %). Backtest of the automatic filter (~80 cards, 26 h): 8 %+ drops +3.2 % median, 69 % winners, about 16 raw drops per hour before cooldowns. Small margin, so the value is speed and volume.

### 5.3 💎 Premium Dip and 🚨 Premium below 4-day sold
Premium-list cards are judged on real (inferred) sales:
- **Enough sales** (≥ 4 in 4 days): fair value = recency-weighted median sold price. It fires only if **all** hold:
  the price is **≥ 10 % below fair value and ≥ 2 sale-spreads deep**; recent sales have not already fallen
  (last-3 median not ≥ half the dip below fair, when ≥ 6 sales); **net ≥ 5 %** if resold at fair value; and
  **P(sale within 3 h) ≥ 25 %**. Ranked by `net × p3`.
  These go to the **red 🚨💎 "PREMIUM BELOW 4-DAY SOLD"** embed, posted last (🔴 net 20 %+ · 🟠 10–20 % · 🟢 5–10 %).
- **Thin sales** (< 4): fallback on the floor: needs ≥ 8 snapshots and ≥ 4 price changes in 24 h (liquidity), and
  the price **≥ 8 % below the 24 h median of sales points** after market adjustment. Posted in the purple
  "💎 Premium Dip · vs 24 h median" embed.
- **No cooldown**: a premium card re-posts when its price moved ≥ 1 % since the last post, or after 30 min.
- A watched premium card that passes the 4-day-sold rule is also routed to the red alert.

### 5.4 🎯 Watchlist Buy Signal
Applies to the **dynamic watchlist** (section 6) only. It has its **own** rule and does not reuse the 6 h /
premium / flash rules. It fires when **both** hold:
1. the price is **≥ 6 % below its 24 h median**; and
2. selling at **fair value** (4-day sold median, else the 24 h median) would net **≥ 4 %** after tax.

Each alert shows: the dip vs the 24 h median, the **target** (fair value, net, and break-even price), and an
**estimated sell time** (how long this card's own dips took to recover over the last 7 days, else from its sale
rate, else 6 h; clamped 1–24 h), shown as a Discord timestamp with a countdown.
No cooldown: it re-posts when the price moves ≥ 1 % since the last post or after 30 min. A buy alert opens a
**position** in `watch_positions` (buy price, target, time).

### 5.5 💰 Watchlist Sell (closes the cycle)
For each open position, every scan:
- **Target reached** (price ≥ target): "🎯 Watchlist Sell" embed with net after tax, buy price, hold time vs the estimate. Position closed.
- **Not reached after 36 h** (`FC_WATCH_REASSESS_HOURS`): one **⏰ "target not reached, reassess"** note with the net if sold now. The position stays open.
- Positions expire after **72 h** (`FC_WATCH_EXPIRE_HOURS`).

### 5.6 💰 Your Card · Sell Now / 🚀 Your Card Spiked (purchased list)
For cards in `purchased.json` with a buy price:
- **Sell Now**: floor ≥ your `target`; if you gave none, the target is fair value (4-day sold, else 24 h median) but never below **+3 % net** over your buy price. Re-posts on a ≥ 1 % move.
- **Spiked**: floor ≥ **15 %** above your buy price (`FC_OWNED_SPIKE_PCT`).
- Entries that cannot be resolved to a single card are reported once in a "⚠️ purchased.json: fix these entries" embed.

### 5.6b Telling the bot what you bought (type in the alert channel)
With a Discord bot in the alert channel (`DISCORD_BOT_TOKEN`, `DISCORD_CHANNEL_ID`; the bot needs View Channel, Send Messages, Read Message History, and the **Message Content intent** switched on in the Developer Portal), type a message and the scanner reads it on its next scan (every ~30 s):
- `Bischof, future stars, 81k` or `Carpenter, holo totw, 43000, 47k` (second number = your sell target) or `Ellie Carpenter holo totw 43k`. Optional prefix `bought`.
- `sold Carpenter, holo totw` stops tracking it.
- The text before the numbers is matched like `purchased.json` keys (name + promo + holo; all words must match). The bot replies to your message: ✅ with the card and the sell price it will alert at, or ❓ with why it couldn't pick one card.
- **Chart:** `graph Carpenter holo totw` (also `chart` / `plot`; optional `5d` at the end, default 3 days) replies with a PNG of the card's hourly floor price (line = hourly median, band = hourly low to high, Central time), the 4-day sold median as a dashed line and the inferred sales as dots. Needs `matplotlib` (installed by the workflow).
  Older hours (before the raw prices kept for about a day) use the one stored hourly price. Under the PNG the reply carries an **Interactive chart** link: `docs/chart.html`, served by GitHub Pages (Settings → Pages → Deploy from branch → `main` → `/docs`), reads `history.json` (5 days of hourly low / high / average floor, inferred sales and sold median for every card, written at the end of each run and published on the `data` branch next to `bid_sheet.json`). Hover for exact prices, zoom, pan, 1d/2d/3d/5d buttons and a card search box; the link is `https://art-of-fugue.github.io/Contrapunctus_XII_FUT_Trader/chart.html?card=<id>`.
- **Price check:** type just a card (`Carpenter holo totw`, `puyol`, or `? name` / `price name` / `bid name`) and the bot replies with its floor, sold median (sales in 24 h / 4 days, noise) and the max bid for +3 / +5 / +8 % net (5 % tax + 1 % exit haircut). Fewer than 4 sales in 4 days: it says there is no reliable price. Text that matches no card is ignored (chat is safe), unless you start with `?`, `price` or `bid`; a name matching several cards gets the candidate list.
- Stored in table `held` (14 days) and merged with `purchased.json` (the file wins on a clash), so the cards use the same sell alerts as 5.6: 💰 Sell Now at your target (else fair value, at least +3 % net) and 🚀 Spiked.
- **With the bot configured, every post (alerts, reports, status line) goes out through the bot**, so there is one sender; if a bot post fails it is sent through the webhook instead (`DISCORD_WEBHOOK_URL` stays required as the fallback). Without the bot variables everything uses the webhook and the typing feature is off. The bot's name and picture are set in the Developer Portal.

### 5.6c Trade journal (log what you bought and sold)
Type in the alert channel (the bot replies to each message):
- **Buy:** `Carpenter, holo totw, 43k` (optional 2nd number = your sell target; optional words `snipe`, `bid`, `bin`, `alert`, `own`, `flip` are stored as a note on how you got it). Opens the tracked position of 5.6b and also saves the **market context** at that moment: floor, 4-day sold median, how far under it you bought, sales in 24 h / 4 days, which list the card is on (volume / premium / general), price band, promo, holo, and the last scanner alert for that card in the previous 6 h (kind, age, price).
- **Sell:** `sold Carpenter, holo totw, 47k` closes it and stores a row in table `trades` (buy/sell price and time, net after the 5 % tax with no extra haircut, profit in coins, hold time, context, note). The bot replies with the result. `sold Name` without a price only stops tracking (nothing recorded). A sale without an open buy is refused with a hint.
- **Manual times** (units `m`/`min`, `h`/`hr`, `d`; always with `ago` or `held`, because a bare `30m` means 30 million coins):
  - `Carpenter, holo totw, 43k 2h ago`: you bought it 2 hours before typing (buy time and the alert lookup use that moment).
  - `sold Carpenter, holo totw, 47k held 3h`: sets the hold time yourself (otherwise it is the time since the buy message). `sold … 30 min ago` backdates the sale.
  - `hold Carpenter, holo totw, 3h` (or `held`): fixes the hold time of your last closed trade in that card.
- **`shadow`**: report of the adaptive-criteria shadow mode (5.10).
- **`market`**: market state, prediction and its scorecard (5.15).
- **`weekly`**: results of the paper-traded weekly calls (5.14).
- **`fills`**: how often you got the cards you reacted on (5.13).
- **`holding`** (also `holdings`, `held`, `portfolio`, `inventory`): the cards you logged as bought and have not sold, with the floor now, net after tax, target, distance to it and time held, plus the unrealized total.
- **`calls`**: how the 📞 calls of the last 7 days did (5.11).
- **`trades`** (or `trades 30` for 30 days; default 7): summary of closed trades: profit, median net, win %, median hold; split by source (alert kind / note / own find), list, price band, promo; and how far under the sold price you bought.
- **`undo`** reverts your last logged buy or sale.
- Purpose: realized results (not hypothetical floor prices) to tune the scanner later: per-alert-type value, slippage between the alert price and your fill, which groups you actually profit on, and what your own finds have in common. Needs a few dozen trades before the numbers mean much. Trades are kept in the database indefinitely.

### 5.7 🗞 12-hour summary (7am and 7pm Austin)
Posted automatically twice a day (`FC_SUMMARY_HOURS`, default `7,19`; empty = off). Everything compares each card with **its own price 12 h ago** (unchained, so no index drift) over *liquid* cards (≥ 30 inferred sales in 4 days, ≥ 15k, not muted-new):
- **Market**: median move, share of cards rising and card count per segment (All specials, Icons, Heroes, TOTW, Other promos, Holos), plus the median of the muted new cards.
- **Rose most / Fell most**: top 5 each.
- **Watchlist**: every watched card's 12 h move; open buys show buy price, target and the net if sold now.
- **Alert scorecard**: for each alert type in the last 12 h (first alert per card, older than 1 h), the net after tax + haircut if sold now at today's floor: average, median and share in profit. This is a hindsight check on the rules, not what you could actually list at.
- **Cards you hold** (`purchased.json`): floor now and net if sold now.

### 5.8 📊 Market Index · 24 h trend (off by default since the 12 h summary carries the same segment table; `FC_INDEX_POST_HOURS=3` brings it back)
Equal-weighted, chain-linked price basket (cards ≥ 10k, ≥ 5 cards per step) per segment, shown over 1 h / 6 h / 12 h / 24 h with a sparkline and the mood of the last 6 h.

### 5.9 Off or limited
- 🚀 Rise Alert and ⚡ Quick Spike exist but are **off** (`FC_SPIKE_ALERTS=1` enables them; regular-card spike alerts are off by design).
- Buy alerts (fast drop, premium, watchlist buy) show a one-line `[open]` link to the fut.gg card and the player name in a code block below the card: Discord puts a copy button on it (press and hold on mobile) so the name can be pasted into the Web App Transfer Market search, which has no search link.
- 🕒 Buy Windows report: code is on `main` but **never posts there** (`FC_WINDOWS_POST_HOURS=0`); the data behind it (`index_ret`) is always collected.
- Per-scan "🔄 scan ran" status line in Discord (`FC_NOTIFY_EACH_RUN`).

---

### 5.10 Adaptive criteria (shadow mode: records, and since 5.11 marks suppressed drops as low-confidence)
Every fast / volume alert is logged in `shadow_alerts` with what two adaptive layers would have done, plus its result 1 h and 3 h later (net after tax and haircut). Switch off with `FC_ADAPT_SHADOW=0`.
- **Layer 1, market regime** (`regime` table, hourly): from established cards (≥ 10k, not muted-new) the mean 24 h move (clipped ±30 %), median 6 h / 24 h move and the share of changed cards that fell. `falling` = mean ≤ −1.5 % or ≥ 65 % falling; `soft` = mean ≤ −0.5 % or ≥ 55 %; else `calm`. Required drop for a fast drop / volume drop / minimum % under 4-day sold: calm 10 / 8 / 5, soft 12 / 10 / 6, falling 15 / 12 / 8.
- **Layer 2, learned pausing** (`gate` table, hourly): alerts are bucketed by kind (fast / volume) × segment (Icons, Heroes, TOTW, Other promos, Holos) × depth (8–10, 10–15, 15+ %). A bucket is paused while the median 3 h net of its last 48 h of resolved alerts (all of them, passed or not, so there is no selection bias) is below +1 %, needs ≥ 12 resolved alerts to be judged, and resumes only at ≥ +2 % (hysteresis).
- **Override** (`FC_ADAPT_OVERRIDE_UNDER`, **off by default** = 999; set 5 to use it): a drop that lands at least 5 % under the 4-day sold median always counts as confident, whatever the market state or its bucket. Check on 8,647 suppressed alerts: those 5–8 % under returned +1.5 % median net at 3 h (59 % won), 8–15 % under +2.9 % (65 %), 15 %+ under +5.1 % (72 %); the suppressed group only looked flat because 3,381 of them sat over the sold price (−3 %), and those no longer alert at all. So how far under the sold price a card is predicts the result better than the market state or the bucket.
- `would_pass` = both layers pass; `reason` says why not. The bot command `shadow` shows the market now, paused buckets, and the median 3 h net / win rate of the alerts that would stay vs be suppressed over the last 48 h. Plan: compare after 1–2 weeks and switch it on only if the suppressed alerts were clearly the worse ones.

### 5.13 Reaction buttons and the fill tracker
- With the bot on (`FC_TRACK_FILLS`, default on) every ⚡ Fast Drop / 📦 Volume Drop is **its own message** (one card each), and the bot pre-adds two reactions: **✅ bought** and **❌ tried but missed** (listing gone, someone else got it). **No reaction means offline**: after 12 h an alert without a reaction counts as 💤 offline in `fills` (you can still add 💤 by hand). Tap one; no typing needed.
- Each scan the bot reads the last 100 channel messages, and every 10 minutes up to 500 (back to your oldest open alert), and picks up your reactions on drop alerts of the last 24 h (with ~20 drops an hour, 100 messages are only about 5 h). Ticks like ✔️ ☑️ 👍 count as bought, ✖️ 👎 as missed. When it sees a ✅ the bot **replies under the alert** ("Tracking X, bought at P, sell alert at T") so you know the card is now in `holding`. **✅ logs the buy at the alert price** (note "reaction", it then appears in `holding` and gets sell alerts; type `bought Name, promo, price` to correct the price). ❌ and 💤 only feed the statistics. If you add several, ✅ wins over ❌ over 💤. Offline alerts are left out of the catch rate.
- Bot permissions needed in the channel: Read Message History (already) and **Add Reactions** (to pre-add the buttons; without it the bot says so once and you add the emoji by hand).
- Table `posts` stores message id, card, alert price, drop and under-sold %, outcome and when the reaction was first seen. The bot command `fills` shows tries vs ✅, by drop size, by whether the listing was already gone at the next update (compare with `FC_CALL`'s 60 % catch assumption `CALL_GONE_W`) and the median time from alert to your ✅. Nothing feeds the calls automatically yet; the numbers are there to set `CALL_GONE_W` by hand once there are 30+ tries.
- Messages per day go up because drops are no longer grouped; `FC_TRACK_FILLS=0` restores the grouped embeds.

### 5.14 Weekly calls (paper-traded)
Tests the weekly cycle (prices lowest Monday evening / Tuesday, highest Wednesday to Friday morning, weak again from Friday morning). `FC_WEEKLY` (default on).
- **Buy calls**: once a week, the first scan after **Monday 20:00 Central** (until Tuesday 22:00): up to `FC_WEEKLY_N` (12) established cards (15k-500k, at least 5 days of daily history so no new promos, ≥ 6 inferred sales/24 h and ≥ 20 in 96 h) whose floor is **5-20 % under their own 7-day norm** (mean of the last 7 daily medians; deeper than 20 % is a collapse, not a dip). **Silent by default** (`FC_WEEKLY_POST=0`): the picks are only stored; `FC_WEEKLY_POST=1` also posts them once as 🗓 **Weekly Buy Calls**.
- **Sell call** (only posted with `FC_WEEKLY_POST=1`): **Thursday 20:00** a 🗓 **Weekly Sell Call** lists each card with the floor now and the net after tax: sell tonight, because Friday morning is usually weak. Paper exit price = floor at Thursday 21:00.
- **Score**: Friday 07:00 the floor is recorded as well (with `FC_WEEKLY_POST=1` a 🗓 result post compares the Thursday exit with holding to Friday morning). Table `weekly_calls`; the bot command `weekly` shows every week and the totals.
- Why paper-traded: a back-test of buying Monday and selling Thursday over the last 4 weeks was not profitable in any single week (the market drifted down about 5 % a week); judge after 4-5 weeks, then keep it as a real call or drop it.

**Undoing a mis-click (5.13b):** take the reaction off the message (or switch it to ❌ / 💤): within a scan or two the bot drops the holding that the ✅ created (not one you typed with `bought`) and posts "↩️ Reaction removed". A ✅ also sets `undo`, so typing `undo` removes it at once.

### 5.15 Market state, predictor and market-aware drop alerts
- **Market state** (`market_state`, one row per hour, the last reading of the hour; also cached 5 min): median card change over 1, 3, 6, 12 and 24 h of established cards (>= 10k, not new), share of moved cards falling and rising, new-card and sales counts, a running index level `lvl` (sum of hourly median changes, so any forward change can be read off later) and an `extra` JSON column. **Add a variable** by appending `(name, fn(db, cards, now))` to `EXTRA_FEATURES`; it is stored per hour and can be used by the predictor later.
- **Predictor** (`predict_market`, hourly, logged to `market_pred`, no alerts): the typical move of the market over the next 6 / 12 / 24 h and the share of cases that went up, from past hours in the same situation (6 h change band x last 3 h flat or still falling x six-hour block of the day), falling back to fewer conditions when there are fewer than 6 cases. Scored when the outcome is known (`resolve_market`): the bot command `market` shows the state, the latest prediction and the scorecard (error vs guessing "no change", direction hit rate). It only becomes useful once the history contains rebounds; a first look over 4 weeks found none (after a 6 h fall of 4 %+ the median 24 h move was -9.7 %).
- **Market-aware drop alerts** (replaces a flat pause): when the market is down `FC_DYN_START` (-3) % or more over 6 h, a fast / volume drop must sit at least `FC_DYN_K` (2) times that fall **under the 4-day sold price** (market -7 % -> at least 14 % under sold); the rest go to the 🔹 low-confidence list with the reason. Past alerts in market falls of 3 %+: kept 2x +5.1 % median (68 % won), dropped -1.8 %; 3x +6.9 %.
- **Crash breaker** `FC_CRASH_PAUSE` (-8, 0 = off): below -8 % in 6 h every drop alert lost in the data (212 alerts, median -30 %, 7 % won, even the deep ones), so all drop alerts go to the low-confidence list and a ⏸ post says why; they resume (▶️ post) when the 6 h change is above `FC_CRASH_RESUME` (-3) % and the last 3 h are flat. That was a single episode, so the threshold is to be re-checked as data grows.

### 5.16 Falling-knife guard (per card)
A card already in a slide (e.g. a promo card losing 70 % in a day) used to fire an alert at every step, because each step is "under the 4-day sold price". Now, for **every** drop / volume / premium alert, the scanner looks at that card's own raw prices: if half an hour ago it was already `FC_KNIFE_DROP` (25) % or more below its 6 h high **and** the previous hour was not flat (range over `FC_KNIFE_FLAT` (3) %), the alert goes to the 🔹 low-confidence list ("falling knife: already X % from its 6 h high and still moving"). Once the card holds flat for an hour it can alert again. A sudden drop on a card that had been steady is unaffected. `FC_KNIFE_DROP=0` turns it off.
Evidence is thin: raw prices are kept about a day, so the check could only be run on ~14 h of past alerts (a falling market); held-back alerts did not do worse than the rest (median x3 -3.6 % vs -4.4 %), so this is aimed at extreme slides like Pernille Harder (88 Destined for Glory Holo, 247k -> 70k in a day, ~12 premium alerts), not shown to be a general win. Re-check as data grows.

### 5.17 Long bot replies
Discord drops any message over 2,000 characters, so a long `holding`, `market`, `weekly`, `fills`, `calls`, `shadow` or `trades` reply used to show nothing. These replies are now split on line breaks into parts under 1,900 characters (the first part replies to your message).

### 5.12 Fewer repeats
- **Cooldown for held / watchlist posts**: 💰 Your Card (spike and sell-now) and 🎯 Watchlist Buy post once per card, then stay quiet for `FC_QUIET_HOURS` (6) unless the price moved `FC_QUIET_MOVE_PCT` (5 %) since the last post. Before this, a held card re-posted every few minutes (141 posts a day for one card).
- Shorter embeds: the Active / Mixed / Quiet legend is gone (the tag on each card stays), the Fast Drop footer is one line, "was X at the previous update" is "was X", and a drop that carries a 📞 call drops the net / break-even half of its tier line.

### 5.11 Low-confidence drops and calls
- **🔹 Low-confidence drops** (`FC_LOWCONF`, default on): fast / volume drops that the adaptive rules of 5.10 would suppress are no longer hidden. They go into one grey embed, one line each with the reason, no call, and a footer with how past low-confidence drops did (median 3 h net, win rate over 14 days). `FC_LOWCONF=0` posts them as normal drops again.
- **📞 Calls** (`FC_CALLS`, default on): every fast / volume drop that stays confident may carry a call line: **buy ≤ cap**, **list price** (stretch = the patient best price), **hold ~N h**, expected net %, win rate and sample size, bad case (20th percentile) and when to give up (list at the floor after twice the hold).
  - Calibration (`calibrate_calls`, hourly, `call_cal` in meta) from the resolved dip ledger (`dip_events`): events are bucketed by depth under the 24 h median (8-12, 12-15, 15-20, 20-30, 30+ %), **sudden vs persistent** (persistent = the previous update was already 8 %+ under the median: those do not pay) and segment. For each bucket the hold (1, 3, 6 or 12 h) with the best median net is used (a shorter hold unless the longer one is clearly better, +0.5 %).
  - The list price is the one that nets the bucket's median at that hold, capped at 105 % of the 4-day sold price. The buy cap is the lower of 102 % of the alert price and the bid that still nets ≥ +3 % at the list price. No call when the bucket has < 12 cases, its median net is < +3 %, or the capped target nets < +3 %. A segment's own numbers are used only with ≥ 60 cases (else the pooled bucket); < 30 cases is labelled ⚠️ thin.
  - **Fills** (the cheap listing may be bought by someone else first): `resolve_alive` stores on every ledger event and shadow alert whether the floor was still within 2 % of the alert price at the next update (4-15 min later; `alive` 1 / 0, -1 = no snapshot). Events whose listing was gone count **0.6** in the calibration (a buyer who reacts within a minute catches about 60 % of them; assumes listings disappear steadily between updates, to be checked against your own logged buys). Buckets with fewer than 12 flagged events are scaled by **×0.8** until fills are measured, and the call says so. The call also shows the share of such drops whose listing was gone by the next update. A one-day check (373 alerts) showed that alerts still available 12 min later did worse than the ones that were taken, so the unadjusted ledger figures overstate what a manual buyer gets.
  - Out-of-sample check (calibrated on the first 60 % of the ledger, scored on the last 40 %): 609 calls, realised median net +5.5 % vs promised +5.9 %, 68 % winners.
  - Every call is stored in `calls` and scored when its hold has passed (net at the hold time, whether the floor reached the list price). The bot command `calls` shows the summary and the latest calls.

## 6. The dynamic watchlist

The manual `watchlist.json` is empty; the list is built automatically.
- **Seed**: 13 hand-screened cards (`watch_seed.json`) enter once with a 3-day grace period.
- **Auto-pick** (every 6 h): for each liquid card (≥ 30k, ≥ 30 inferred sales in 4 days, not new/muted) replay the last 7 days of
  hourly prices: *buy whenever the hourly price is ≥ 6 % under its trailing 24 h median (at most one buy per card per 6 h) and sell 3, 6, 12 or 24 h later*, net of tax and a 1 % exit haircut.
  A card qualifies when at **least 2 of the 4 holds** have ≥ 3 events, an average net **> 2 %** and a win rate **≥ 55 %**.
  Up to 20 best cards (ranked by mean × win rate × number of paying holds) are watched; a card stays watched for 3 days after it last qualified.
- Marks: ⭐ on your list / seed, 🔁 auto-picked.

## 7. Userscript (`userscript/fut_card_refresh.user.js`, v1.3.1)

**Bid badge (v1.3, live):** every scan writes `bid_sheet.json` (per card with ≥ 4 sales in 96 h: sold median, floor, sales/24 h, noise, max bid for +3/+5/+8 % net after 5 % tax and 1 % exit haircut). The workflow publishes it on the `data` branch next to the database. On any `fut.gg/players/<id>` page the script fetches it from raw.githubusercontent.com (public repo, no token) and shows a corner badge. Numbers refresh by themselves; only the script install is manual. The card id is read from the `27-<card id>` part of the URL (v1.3.1; the first number in the URL is the player id, shared by the normal and holo versions).
- **Refresh cards**: reads fut.gg's price index and downloads `bundle.json` (new cards + holo lookup). Commit it and `refresh-cards.yml` does the rest.
- **➕ Bought** (on a card page): asks for your buy price and an optional sell target, stores them in Tampermonkey. **📋 Purchased** shows the list, exports `purchased.json` (copy/download), imports an existing file. It never holds a GitHub token; you commit the file yourself.

## 8. Configuration (environment variables)

| Variable | Default | Meaning |
|---|---|---|
| `DISCORD_WEBHOOK_URL` | — | where alerts go (repo secret) |
| `FC_PLATFORM` | `pc` | `pc` or `ps` |
| `FC_RUNS` / `FC_RUN_GAP` | 30 / 30 s | scans per launch / spacing |
| `FC_MIN_PRICE` / `FC_MAX_PRICE` | 15k / 2M (workflow) | alert price range |
| `FC_MAX_LINES` | 16 | cards per section |
| `FC_NEW_CARD_DAYS` | 4 | new-card mute |
| `FC_DIP_COOLDOWN_ACTIVE/MIXED/QUIET` | 5 / 10 / 15 min | dip cooldown by type |
| `FC_FLASH_WINDOW_MIN` | 1 | reference window of the fast drop (falls back to the previous snapshot) |
| `FC_FLASH_DIP_PCT` | 10 | fast-drop minimum % below the previous update |
| `FC_FAST_MIN_NET` | 5 | a fast drop must net at least this % after tax if sold at the 4-day sold median (liquid cards: `FC_FAST_LIQUID_MIN_NET`) |
| `FC_VOLUME_MIN_N24` / `FC_VOLUME_MIN_N96` / `FC_VOLUME_MAX_PRICE` / `FC_VOLUME_MAX_SIGMA` | 60 / 40 / 160000 / 10 | automatic volume-list filter |
| `FC_LOWCONF` / `FC_CALLS` | `1` / `1` | post shadow-suppressed drops as 🔹 low-confidence; add 📞 calls to confident drops (5.11) |
| `DISCORD_BOT_TOKEN` / `DISCORD_CHANNEL_ID` | (secrets) | bot used to read what you type in the channel (5.6b) |
| `FC_FAST_VOLUME_DIP_PCT` | 8 | drop % that is enough for a card on the volume list (instead of 10) |
| `FC_FAST_LIQUID_N24` | 10 | sales/24 h that make a card liquid (looser sold filter) |
| `FC_FAST_LIQUID_MIN_NET` | 3 | liquid / volume cards: minimum net % after tax at the sold median |
| `FC_BID_SHEET` | bid_sheet.json | output file of the bid sheet |
| `FC_DIP6H_ALERTS` | 0 | turn the 6 h dip alert back on (1) |
| `FC_PREMIUM_ICON_HERO_MIN` / `FC_PREMIUM_PROMO_MIN` | 100k / 300k | premium list thresholds |
| `FC_PREMIUM_LIQUID_MIN_SALES` | 20 | sales in 4 days to count a 100k+ card as premium |
| `FC_THIN_MIN_SALES` / `FC_THIN_MAX_SPREAD` | 15 / 60 | thin-card filter |
| `FC_AUTO_MIN_EVENTS` / `FC_AUTO_MAX` | 3 / 20 | auto-watch qualification / size |
| `FC_WATCH_REASSESS_HOURS` / `FC_WATCH_EXPIRE_HOURS` | 36 / 72 | watch position timing |
| `FC_OWNED_SPIKE_PCT` | 15 | owned-card spike threshold |
| `FC_SUMMARY_HOURS` | `7,19` | Austin hours for the 12-hour summary |
| `FC_INDEX_POST_HOURS` | 0 | market index cadence in hours (0 = off; the 12 h summary has the segment table, the index is still recorded) |
| `FC_WATCH_SELL` | 0 | `1` brings back 🎯 Watchlist Sell (a make-believe position opened by each Watchlist Buy that later posts a sell alert). Off because your logged buys now drive 💰 Your Card · Sell Now |
| `FC_QUIET_HOURS` / `FC_QUIET_MOVE_PCT` | 6 / 5 | a held or watchlist card posts once, then waits this many hours unless its price moved this many % since the last post |
| `FC_WINDOWS_POST_HOURS` | 0 | buy-window report cadence (0 = off) |
| `FC_SPIKE_ALERTS` | 0 | enable spike alerts |
| `FC_TIMEZONE` | `America/Chicago` | displayed time zone |
| `FC_SALES_RAW_DAYS`, `FC_LISTING_HOURS`, `FC_SALE_TOL_SECONDS` | 4, `1,3,6,12`, 90 | sales inference |

## 9. Findings that shaped the design (for context)
- **Fast drops (26 h, liquid non-thin cards 15k–250k):** 10 %+ drops on cards under 100k returned about +13 % net at 3 h (79 % won, n = 28); 8–10 % only ≈ +1 %. The deciding factor was the gap to the 4-day sold median (see 5.2). Small sample, re-check as data grows.
- **Sustained dips do not pay:** when the cheap price is still the floor an hour later (406 hourly dips ≥ 6 % under the prior 24 h median, 680 hourly floors under the sold median) results were −2 % to −6 % net — the market had repriced (often new promo cards). The edge exists only in the first minutes of a sudden drop.
- Blind dip-buying is **net-negative after tax**; the market median is roughly flat over a week. Dips are only worth taking on liquid cards whose own history says they recover, which is why the watchlist and the premium rules are selective.
- Sales surges are only weakly predictive. Holo Future Stars / DfG cards in the 100–300k range showed a steady rise through a week in one sample, which a dip rule alone does not capture (planned: rebound / weekly-cycle detector, needs ~3 weeks of hourly index data).
- Cards that almost never sell at their listed floor (e.g. a 93k floor with real sales under 20k) are misleading; the thin-card filter removes them.

---

## Branch `buy-windows` (experimental, not on `main`)
Merges `main` regularly and adds, for research:
- **Buy-window report** posted daily (`FC_WINDOWS_POST_HOURS=24`): for each segment and behaviour type, the cheapest hour and best entry hour in the next 24 h (Austin time), from the hour-of-day pattern (weekly pattern after 3 weeks of data), with "(weak)" when within the noise.
- **Shadow dip scorer** (`judge_dip`, `scorer_report`, daily scoreboard via `FC_SCORER_POST_HOURS`): every ledger dip gets a verdict from *similar past events of the same behaviour type* (depth band, persistence, market direction):
  **BUY** when the lower confidence bound (z = 2.5, winsorized mean) at some horizon (15 min / 1 h / 3 h / 6 h / 12 h) is above zero net with a win rate ≥ 55 % over ≥ 30 similar events; **WATCH** when profitable on average but not reliably; **SKIP** when it lost; **LEARNING** when too few events. Nothing is posted per dip: it only logs verdicts and, once a day, the scoreboard comparing each verdict group's real results against all dips. (The old "x/y profitable @3h" line was removed from `main`; the scorer is now research only.)
- Its own database branch (`data-buy-windows`).

---
*Last updated: 2026-10-27 — bid sheet + userscript 1.3 badge, liquid cards exempt from the fast-drop sold-median filter. Earlier: 2026-10-26 — removed the 'similar dips' score line and seasonal drift, fast drop minimum 10 % with tier hint, 6 h dip alert off by default; covers watchlist buy/sell with estimated sell time and 36 h reassess note, purchased-list sell alerts with optional targets, userscript v1.2, 8-week storage tiers, thin-card filter, dynamic watchlist.*
