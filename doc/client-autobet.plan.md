# Plan: Server Tips For The Client Auto-Bet

## Purpose

The client places a bet on the **Goldbet leg only**. The Pinnacle leg is the
reference price that makes the bet a surebet, and the client never checks it.
This plan makes the server responsible for everything the client cannot verify:

1. A tip must be gone from `/api/tips` as soon as the Pinnacle price it was built
   on is no longer current.
2. A tip already queued by the client must be cancellable, so a surebet that
   closed while the client was busy placing the previous one is not bet.
3. A tip whose Goldbet selection is incomplete must never be sent, because the
   client drops it silently.
4. The markets are the ones on the approved screenshots and nothing else, so the
   drop log stops reporting markets that are simply out of scope.

Verification criteria:

- `drop.log` shows `tips pinnacle_stale` when a tip is held back for a stale
  reference price, and no tip in `/api/tips` carries a reference leg older than
  `SUREBET_PINNACLE_LEG_MAX_AGE`.
- `GET /api/tip?id=...` answers `valid: false` for a tip the engine has closed.
- A market outside the contract is not counted as a defect anywhere in `drop.log`.
- `python -m unittest discover -s tests` passes.

---

## Confirmed client facts

Read from the client `Poll`/`ToTip`/`PlaceBet` (C#) the user provided.

| Fact | Consequence for the server |
|---|---|
| Only tips whose Goldbet leg is `bookmaker == "goldbetshop"` are bet | The Goldbet leg must always be present and complete |
| `kind` is always `Type_9`; the client cancels when `Round(newOdd, 2) != Round(info.odds, 2)` | The odds sent must be the Goldbet screen price, 2 decimals, banker's rounding (`Math.Round` default rounds to even) |
| The client re-reads only the Goldbet odds before betting | A stale Pinnacle price is never detected by the client |
| `percent` is `profit * 100` and is compared to the filter's percentage | `profit` must be built from current prices only |
| `selId`, `disId`, `evtId`, `arbId` empty makes `ToTip` return `null`, and the tip is dropped without a trace | The server must not send such a tip, and must log why it held it back |
| `direct_link` must contain `aamsId=` to reach `BetFromTip` | `GoldbetPick.as_dict()` already carries `aamsId` |
| `_sent` is keyed by `arbId` and a tip is re-sent only when `odds` or `percent` changes | `Surebet.id` must stay stable while the price moves, so a moved price is a new tip and an unchanged one is not |
| The queue is drained one bet at a time, each bet taking seconds | A tip can be seconds or minutes old when it is bet, so the server must be able to cancel it |
| `outcome` is `side` plus `item.line` when the line is not inside the side | Middles are bet like plain tips; their `outcome` reads `Over 2.5-20.5` |

The client's field map for a tip:

```text
arbId        <- item.id
bookmaker    <- "goldbetshop"
kind         <- PickKind.Type_9
odds         <- goldbet leg odds      (screen price, 2 decimals)
percent      <- item.profit * 100
siteUrl      <- "did=" + disId + "&eid=" + evtId
direct_link  <- Link(goldbet)         (contains aamsId=)
isLive       <- true
sport/league/home/away/period/outcome/started/opbookmaker <- item fields
```

---

## Why the server carries the freshness burden

The client verifies the Goldbet price at the last moment, so a stale Goldbet
price cannot cost money: the bet is cancelled instead. Nothing on the client
verifies the Pinnacle price, and `checkPercent` only reads the number the server
computed. A tip built on a Pinnacle price that has since moved therefore looks
perfect to the client and is bet.

Only three things remove that risk:

1. Do not emit a tip whose reference leg is older than a few seconds.
2. Do not keep a reference quote that the feed no longer stands behind.
3. Let the client ask, immediately before betting, whether the tip is still open.

All three are implemented on the server; the third needs one small client change.


---

## Server changes

### Stage 0 - contract and quiet logs (surebet results unchanged)

| Item | Change |
|---|---|
| 0-1 Market contract | One table in `engine.py` (`market_supported`) decides which markets are scanned. A market outside it is skipped silently instead of being counted as `market_not_supported`, and the out-of-contract markets seen on the board are written once as a `drop note`. |
| 0-2 Unmatched causes | `EventMatcher` records every unmatched event with its nearest opposite-book candidate, the name score and a reason (`no_candidate`, `name_below_review`, `pending_alias`, `score_disagree`, `already_matched`). The scanner writes one `drop detail` line per case. |
| 0-3 Tests | Market contract test, soccer and basketball end-to-end tests (parser -> matcher -> engine -> filter), and the misleadingly named basketball spread test renamed. |

Quotes are **not** filtered at parser level: the page keeps listing every market
it listed before, only the drop log stops treating out-of-scope markets as defects.

### Stage 1 - the server guarantees the reference price

| Item | Change |
|---|---|
| 1-1 Protection window | `QuoteBoard.merge_quotes` keeps a price the WebSocket pushed within `SUREBET_PINNACLE_PROTECT` (default 3s) when the REST snapshot disagrees with it. Equal prices are still restamped, so freshness is not lost. |
| 1-2 Absent quotes | A quote the REST snapshot did not list is never restamped and expires after `MERGE_KEEP`; `merge_quotes` returns how many quotes it protected, so the rule is testable. |
| 1-3 Reference age cut | `/api/tips` holds back a tip whose Pinnacle leg is older than `SUREBET_PINNACLE_LEG_MAX_AGE` (default 4s) and counts `tips pinnacle_stale`. |
| 1-4 Silent feed cut | `/api/tips` holds back every tip while the Pinnacle socket has been silent for longer than `SUREBET_PINNACLE_WS_SILENCE` (default 20s), counted as `tips pinnacle_silent`. |
| 1-5 Switch | `SUREBET_PINNACLE_CONFIRM=0` turns 1-3 and 1-4 off. The Goldbet completeness check stays on. |

### Stage 2 - client-facing contract

| Item | Change |
|---|---|
| 2-1 Tip check | `GET /api/tip?id=<arbId>&odds=<goldbet odds>` answers `{"valid": true, "reason": "open"}` only while the surebet is still open, its reference leg is current and the Goldbet odds still round to the sent value. Otherwise `valid` is false with `not_open`, `pinnacle_stale`, `pinnacle_silent`, `goldbet_moved`, or `goldbet_pick_incomplete`. |
| 2-2 Incomplete Goldbet pick | A tip whose Goldbet selection lacks `selId`, `disId` or `evtId` is counted `tips goldbet_pick_incomplete` and held back, instead of being dropped silently by the client. |
| 2-3 Odds contract | The Goldbet leg keeps the exact price the site showed, at 2 decimals, so the client's `Round(.., 2)` comparison cannot fail on formatting. |

### Stage 3 - speed, measured first

| Item | Change |
|---|---|
| 3-1 Stage gauges | `scanner.run_once` writes `drop gauge` values for collect, match, compute and publish, so the next speed change is chosen from data. |
| 3-2 Later | Only re-scan the events a WebSocket frame changed, or cache the event pairs, when 3-1 shows matching or computing dominating the cycle. |

Changing `max_leg_age` (8s) without measurement is not part of this plan.

---

## Client guide

Three edits in the client. Nothing else changes.

### 1. `Poll` - keep it, but forget a tip the server withdrew

`Poll` already reads `/api/tips` and skips a tip whose `odds` and `percent` did
not change. Add the removal of tips the server stopped sending, so a tip that
closed and later reopens at the same price is sent again:

```csharp
static void Poll()
{
    string body = Http.GetStringAsync(FeedUrl).GetAwaiter().GetResult();
    JObject root = JObject.Parse(body);
    JArray surebets = root["surebets"] as JArray;
    if (surebets == null)
        return;

    HashSet<string> live = new HashSet<string>();
    List<BetburgerInfo> fresh = new List<BetburgerInfo>();
    foreach (JToken item in surebets)
    {
        string arbId = Text(item["id"]);
        if (arbId.Length > 0)
            live.Add(arbId);
        BetburgerInfo info = ToTip(item);          // unchanged
        if (info == null)
            continue;
        SentTip previous;
        if (_sent.TryGetValue(info.arbId, out previous)
            && previous.Odds == info.odds
            && previous.Percent == info.percent)
            continue;
        fresh.Add(info);
    }

    // A tip the server withdrew is forgotten, so the same surebet is sent again
    // when it reopens.
    foreach (string gone in _sent.Keys.Where(id => !live.Contains(id)).ToList())
        _sent.Remove(gone);

    if (fresh.Count == 0)
        return;
    GameServer.GetInstance().processValuesInfo(fresh);
    foreach (BetburgerInfo info in fresh)
        _sent[info.arbId] = new SentTip { Odds = info.odds, Percent = info.percent };
}
```

### 2. `PlaceBet` - ask the server right before betting

The queue can lag the feed by several bets. Check the tip again when it is taken
out of the queue, immediately before `BetFromTip`:

```csharp
static bool StillOpen(BetburgerInfo info)
{
    string url = ConfirmUrl                       // http://127.0.0.1:8765/api/tip
        + "?id=" + Uri.EscapeDataString(info.arbId)
        + "&odds=" + info.odds.ToString("0.##", CultureInfo.InvariantCulture);
    try
    {
        string body = Http.GetStringAsync(url).GetAwaiter().GetResult();
        JObject root = JObject.Parse(body);
        if ((bool?)root["valid"] == true)
            return true;
        Log("tip cancelled by server " + info.arbId + " reason=" + (string)root["reason"]);
        _sent.Remove(info.arbId);                 // allow a later retry
        return false;
    }
    catch (Exception ex)
    {
        // The server is unreachable: do not bet on an unverified tip.
        Log("tip check failed " + info.arbId + " " + ex.Message);
        return false;
    }
}
```

Call it where the queue is drained, before the bet is built:

```csharp
while (_queue.TryDequeue(out BetburgerInfo info))
{
    if (!StillOpen(info))
        continue;
    PlaceBet(info);                               // unchanged
}
```

If a failed check should instead keep betting (for example while the scanner is
being restarted), return `true` in the `catch` branch. The strict default is
`false`: no bet on an unverified tip.

### 3. Settings - one new URL

```csharp
static readonly string FeedUrl = "http://127.0.0.1:8765/api/tips";
static readonly string ConfirmUrl = "http://127.0.0.1:8765/api/tip";
```

Nothing else in `ToTip`, `Link`, or `BetFromTip` changes: `kind`, `odds`,
`percent`, `direct_link` (with `aamsId=` inside), `siteUrl` and `isLive` are
already what the server sends.

### What the client must not rely on

- `item.kind` (`surebet` / `middle`) and `item.structure` are informational; a
  middle is bet like a plain tip.
- `item.line` of a middle is a range (`2.5-20.5`); the Goldbet selection is still
  one `selId`, so `BetFromTip` is unaffected.
- `percent` is `profit * 100`, not a percentage of the stake.



---

## Server side checks

```powershell
# Tips right now, with every leg's received_at
curl "http://127.0.0.1:8765/api/tips"

# One tip, the way the client asks before betting
curl "http://127.0.0.1:8765/api/tip?id=<arbId>&odds=1.95"
```

`logs/drop.log` lines to watch:

| Line | Meaning |
|---|---|
| `drop count scope=tips stage=tips reason=pinnacle_stale` | Tips held back because the reference price is too old. A steady number means the feed is slower than the cut. |
| `drop count scope=tips stage=tips reason=pinnacle_silent` | Tips held back because the socket is quiet. |
| `drop count scope=tips stage=tips reason=goldbet_pick_incomplete` | Tips the client would have dropped silently. |
| `drop detail scope=match ...` | Why an event found no partner, with the closest name pair and its score. |
| `drop gauge name=stage_compute_s` | Time spent matching, computing and publishing. |

---

## Risks

| Risk | Mitigation |
|---|---|
| A 4s reference cut removes too many tips | The cut is an environment variable; the `pinnacle_stale` count and the `quote_age_pinnacle` gauge decide the value |
| The protection window freezes a price that really moved | Only a disagreeing snapshot inside the window is refused; the next snapshot after it is applied |
| The socket stays silent for a long while and no tips are sent | The silence cut is an environment variable and its count is logged; `SUREBET_PINNACLE_CONFIRM=0` restores the old behaviour at once |
| The client keeps betting because the check call fails | The strict default refuses the bet |
| An absent REST quote hides a market that is still open | Such a quote is never restamped and expires after `MERGE_KEEP`; the age cut then holds its tips back |

---

## Not doing

- Filtering quotes out at parser level: the page keeps listing every market it
  listed before.
- Making the server decide the bet: the client keeps deciding with the Goldbet
  screen price.
- Shrinking `MERGE_KEEP` on its own: `board.active()` already cuts at
  `max_leg_age`, so the retention value alone changes nothing.
- Widening the market list beyond the approved screenshots.

---

## Delivered

| Commit | What landed |
|---|---|
| `f7d220c` | This plan |
| `67d4552` | The market contract table and the silent skip of out-of-scope markets (`engine.market_supported`) |
| `58d8862` | `EventMatcher.unmatched` with the nearest name pair and the reason, written as `drop detail` |
| `ecca749` | Soccer and basketball end to end from the wire to a tip, and the renamed basketball spread test |
| `0dd1370` | The protection window, the tip gate (reference age, socket silence, complete goldbet pick) and the settings |
| `1263c19` | `GET /api/tip` and the two-decimal odds comparison the client uses |
| `6080e6f` | Stage gauges for collect, match, compute and publish |

Verification without a browser:

```powershell
python -m unittest discover -s tests          # 285 tests
python -m surebet_scanner --once --goldbet samples/goldbet_live.json
```

The second command runs one real cycle with a recorded goldbet list and no
Pinnacle key, so it proves the scanner still starts, parses and reports.

## Client guide checklist (for the C# side)

1. Add `ConfirmUrl` next to `FeedUrl`.
2. Add `StillOpen(info)` and call it where the queue is drained, before
   `PlaceBet`. Keep the strict default: no bet when the check fails.
3. Drop a tip from `_sent` when the server stops sending it, and when the check
   refuses it, so a reopened surebet is sent again.
4. Nothing else changes: `ToTip`, `Link`, `BetFromTip`, `kind = Type_9`,
   `percent = profit * 100`, `direct_link` with `aamsId=` are already what the
   server sends.

Order to roll out: server first (it keeps every tip safer on its own), then the
client check, then measure `drop count scope=tips stage=tips reason=*` for a day
before touching `SUREBET_PINNACLE_LEG_MAX_AGE`.
