# Plan: Goldbet Live Odds Collection

## Purpose

Read the public odds for Soccer, Basketball, and Tennis events from the [goldbet.it](https://www.goldbet.it/) live board, turn them into `BetburgerInfo`, and send them to the existing `FeedServer`.

The target is the live odds the site already displays on screen. Login, betting slips, and account actions are out of scope.

Verification criteria:

- The live hub `https://www.goldbet.it/scommesse/live/tutti-gli-eventi/` actually opens
- At least one in-progress event each for Soccer, Basketball, and Tennis is captured
- The screen odds and the transmitted JSON decimal odds match for the same event
- Locked selections and finished events disappear on the next cycle

Related existing code:

- `BetburgerServer/Controller/GameServer.cs` — in Betburger arbitrage, when the bookmaker name contains goldbet, it collects them under `_goldbetInfo` and broadcasts to `FeedServer`. This is not site scraping.
- `BetburgerServer/Controller/CDPController.cs` — Chrome session
- `Protocol/BetburgerInfo.cs` — one feed row
- `GameServer`'s `OddsFlowScanner`, `TipstrrScraper` — the scraper slots that attach via `scrap_thread()`

This plan does not change that arbitrage filter. It is a separate scraper reading the site board.

---

## Confirmed facts

Goldbet does not document a public odds API. The live screen is an SPA, and event URLs point to sports and events via query parameters.

| Observation | Value |
|---|---|
| Live hub | `/scommesse/live/tutti-gli-eventi/` |
| Prematch example | `/scommesse/sport/calcio/...?did=1&eid=1659487&nid=3040` |
| Tennis example | `/scommesse/sport/tennis/...?did=5&eid=1101101&nid=420395` |
| `did` | Sport. Soccer `1`, Tennis `5`. The Basketball number is not entered until read from the menu |
| `eid` | Event |
| `nid` | Navigation node |

In this environment, `https://www.goldbet.it/` is blocked by Akamai `Access Denied` (edgesuite). Pulling HTML with `HttpClient` from a data center cannot be the first step. The initial scraper action is to record the JSON or WebSocket that the page is already receiving, from a Chrome where the site opens.

Virtual events (Goldbet League, racing, `/scommesse/live/scanbet`) are not included.

---

## One scraped row

Only in-progress events from the three sports are considered.

1. **Board.** The per-sport event list from the live hub. Team, league, score, clock, event id.
2. **Markets.** The main lines opened for that event. One odds value per selection.
3. **Feed.** The changed snapshot is sent to `FeedServer` as a list of `BetburgerInfo`.

Prematch, player props, corners, and cards will be expanded later with the same parser. The initial scope is the following main lines:

| Sport | `sport` | Initial markets |
|---|---|---|
| Soccer | `Soccer` | 1X2, Double Chance, standard Over/Under, Both Teams to Score, and the Asian Handicap line when available |
| Basketball | `Basketball` | Moneyline, Spread, Total. Quarter lines included when in the same response |
| Tennis | `Tennis` | Match winner, current set winner, game handicap, game total |

Selections with a lock, odds `1.00`, or a suspended flag are discarded.

---

## Connection

The scraping process opens one Chrome profile, the same one used by the existing `CDPController`.

- The start URL is the live hub
- The language is kept as the Italian page. Display names may be Italian; we assign the market codes
- The profile is reused. If the site requires session cookies, those cookies stay only inside this browser
- If the hub does not open from the server IP, Chrome is launched from where the site opens. The parser only looks at responses received by that session

Until discovery completes, endpoint strings are not hard-coded. The initial deliverable is network logs.

What to record:

- The XHR, fetch, and WebSocket URLs from the live hub's first load
- Additional requests triggered when clicking the Soccer, Basketball, or Tennis tabs
- Whether opening one event fetches all markets in one request, or the main lines are already included in the sport tab response
- The refresh method. If polling, the interval the page uses; if a socket, whether one message is a snapshot or a delta

Two requests are selected from those logs:

1. The per-sport list of in-progress events
2. The main markets for those events. If the sport response already contains the main lines, event details are not opened

If the page re-fetches the same JSON every 2–5 seconds, the scraper follows the same interval. It does not pull at a shorter interval than the page.

---

## Domain

One selection is one `BetburgerInfo` row.

| Field | Value |
|---|---|
| `bookmaker` | `goldbet` |
| `opbookmaker` | `goldbet-live` |
| `kind` | New value. Not mixed with `Type_1` arbitrage |
| `sport` | `Soccer`, `Basketball`, `Tennis` |
| `league` | Competition name |
| `homeTeam`, `awayTeam` | The two names from the board. Tennis: players |
| `eventTitle` | `home vs away` |
| `outcome` | Selection name. E.g. `1`, `X`, `2`, `Over 2.5`, `Home -1.5` |
| `odds` | European decimal odds |
| `period` | The segment the market belongs to, e.g. `FT`, `1H`, `Q1`, `Set 2` |
| `started` | Event start |
| `updated` | Time this odds was received |
| `league` + score | `extra` JSON |
| `raw_id` | `eid` |
| `eventUrl` | The site URL for that event. Preserves `did`, `eid`, `nid` |
| `direct_link` | `did`, `eid`, market id, selection id |
| `isLive` | Not used. This field is already used as a bet-failure flag |

`extra` example:

```json
{
  "did": 1,
  "eid": 1659487,
  "nid": 3040,
  "market": "1X2",
  "line": null,
  "score": "1-0",
  "clock": "23:10",
  "suspended": false
}
```

The key is the same `eid + market + line + outcome`. When the odds are the same it is not resent. When an event disappears from the list or a selection is locked, send a snapshot with that key removed.

Italian market labels are folded by code. The initial lookup table is populated from screen labels during the discovery phase. Unknown labels are dropped and only the label is logged. Do not guess and insert as `1X2`.

---

## How it attaches to the server

A new class `GoldbetLiveScraper`.

- Put it in the `GameServer` task list via `scrap_thread()`. Same slot as `OddsFlowScanner`.
- Only start when the settings switch is on.
- Serialize one cycle's result as `List<BetburgerInfo>` and call `FeedServer.Instance.Broadcast`.
- Do not put it in `GameServer`'s goldbet arbitrage branch (`opbookmaker = "Betburger"`). That list is the arbitrage provided by Betburger; this list is the raw board.
- If the client only looks at `bookmaker == "goldbet"` the two feeds will mix. The distinction is `opbookmaker == "goldbet-live"` and the new `kind`.
- Log: events per sport, selection count, last success time, consecutive failure count.

On failure, keep the last successful snapshot and do not overwrite the broadcast with an empty list. If the session dies, reopen Chrome and start recording again from the hub. Increase the interval as consecutive failures grow.

---

## Steps

### 1. Network log

Open the live hub in Chrome. Open the Soccer, Basketball, and Tennis tabs plus one event. Record the URL, method, and response sample for the sport list request and the market request in `docs`. Confirm the Basketball `did` here.

Done: Response samples for all three sports containing in-progress event ids and main odds.

### 2. Parser

A pure function that turns the sample JSON into `BetburgerInfo`. Validate with sample files, no browser.

Done: The sample event's 1X2 or moneyline and over/under appear as the same decimals as on screen. No locked rows.

### 3. Session loop

Have Chrome fetch that request again and run the parser. Collect only changes into one cycle snapshot.

Done: When an event's odds change, `odds` changes in the next cycle, and when an event ends its `eid` disappears.

### 4. Feed

Add a switch in `GameServer` and send to `FeedServer`.

Done: Arrives as a separate list from the existing goldbet arbitrage broadcast, and `opbookmaker` is `goldbet-live`.

### 5. Screen comparison

During live event hours, compare one event per sport: teams, scores, and main odds between the site screen and the feed.

Done: All three sports match, and there are zero virtual events.

---

## What is not done

- Guessing and hard-coding endpoints
- Completing the first step using only data-center `HttpClient`
- Putting the in-play flag into `isLive`
- Merging with the arbitrage goldbet list
- Sending betting, login, or account cookies in the feed
