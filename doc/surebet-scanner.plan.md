# Plan: Goldbet × Pinnacle Live Surebet Scanner

## Purpose

Find surebets for in-progress events between the [goldbet.it](https://www.goldbet.it/) live board and Pinnacle odds. The initial sports are Soccer, Basketball, and Tennis.

The scanner compares odds and alerts. Betting slips, login, and ordering are out of scope.

Goldbet collection is handled by [goldbet-live-odds.plan.md](goldbet-live-odds.plan.md). This plan consumes its result, and Pinnacle is read via [pinnapi](https://pinnapi.com/docs) `GET /kit/v1/markets`. The Pinnacle public API closed on 2025-07-23; pinnapi is an independent feed with the same response shape.

Verification criteria:

- For all three sports, a candidate emerges only when both sides have odds simultaneously on the same line of the same event
- It is a surebet only when the sum of implied probabilities is below 1 and the legs come from different books
- A market is dropped when scores disagree or one quote is stale
- Adding another book does not change the calculation and matching code

---

## Position

```
BookSource ──► Quote Board ──► Event Matching ──► Surebet Calc ──► Surebet Output
   goldbet         common quote     per sport         N-book best
   pinnacle
   (next book)
```

The calculation does not know the book name. It only knows `Quote` and the matched event id.

| Piece | What it does |
|---|---|
| `BookSource` | Maintains one book's live odds as a `Quote` snapshot |
| `QuoteBoard` | Latest snapshot per book. When a book quietly dies, only that book is dropped from the calculation |
| `EventMatcher` | Groups events of the same sport and records home/away flips |
| `SurebetEngine` | Sums implied probability using the best odds per side for each market of a matched event |
| `SurebetSink` | Records candidates in the log and an in-memory list |

The process is the same as Goldbet collection. It runs via `scrap_thread()` alongside `GoldbetLiveScraper`. The Goldbet arbitrage branch (`opbookmaker = "Betburger"`) and the live raw (`opbookmaker = "goldbet-live"`) are left as-is, and surebets exit only via the new type.

---

---

## Common quote

One selection is one `Quote` row. Book raw text ends inside the adapter; only this row lives on the board.

| Field | Value |
|---|---|
| `book` | `goldbet`, `pinnacle`, future book id |
| `sport` | `Soccer`, `Basketball`, `Tennis` |
| `sourceEventId` | That book's event id. Goldbet: `eid`, Pinnacle: match `event_id` |
| `league`, `home`, `away` | The raw text that book gave |
| `period` | `FT`, `1H`, `2H`, `Q1`–`Q4`, `Set1`–`Set5` |
| `market` | `Moneyline`, `Spread`, `Total` |
| `line` | Reference point. None for moneyline. Spread is home-signed. Total is positive |
| `side` | `Home`, `Draw`, `Away`, `Over`, `Under` |
| `odds` | European decimal. The adapter discards ≤ `1.00` |
| `score` | The score for that segment. Empty if absent |
| `receivedAt` | Time our process received this row |

The market key is `period + market + line`. Side is outside the key. Home `-1.5` and Away `+1.5` are two sides of the same spread market.

Locked, suspended, or odds `1.00` are not placed on the board. A key that was present before but is missing from this snapshot is a removal.

---

## Initial markets

Only lines that both sides can present under the same key are calculated. A market present on only one side has a missing counterpart and does not become a candidate.

| Sport | Market | Period |
|---|---|---|
| Soccer | 1X2 (`Moneyline` + `Draw`), Asian Handicap, standard Total | `FT`, and `1H` when present on the board |
| Basketball | Moneyline, Spread, Total | `FT`, and the same quarter/half when both responses include it |
| Tennis | Match winner, Set winner, Game handicap, Game total | Match, current set, game lines |

Goldbet initial-scope Double Chance and Both Teams to Score can be turned into `Quote` by the adapter. They are absent from the standard Pinnacle tree and are `include_specials` child events. The initial Pinnacle adapter does not request specials, so these two do not become candidates. Opening specials is a next step.

No adapter includes virtual events or prematch.

---

## Goldbet adapter

The input is a `BetburgerInfo` snapshot where `opbookmaker == "goldbet-live"`. It does not re-read the site.

| Goldbet | Quote |
|---|---|
| `bookmaker` | `book = goldbet` |
| `sport` | As-is |
| `raw_id` | `sourceEventId` |
| `league`, `homeTeam`, `awayTeam` | Raw text |
| `period` | As-is. Drop periods not in the table |
| `outcome` | `market`, `line`, `side` via the grammar below |
| `odds` | As-is |
| `extra.score` | `score` |
| Receive time | `receivedAt` |

`outcome` grammar:

| String | Interpretation |
|---|---|
| `1`, `X`, `2` | Moneyline `Home`, `Draw`, `Away`. No line |
| `Over 2.5`, `Under 2.5` | Total, line `2.5` |
| `Home -1.5`, `Away +1.5` | Spread. The line is flipped and stored home-signed. `Away +1.5` becomes line `-1.5`, side `Away` |

Labels outside the grammar are dropped and only the label is logged. The Goldbet collection plan already discards unknown labels, so no guessing is done here.

The adapter uses the same contract that Goldbet will not overwrite a previous snapshot with an empty list. When the last success is older than the configured age, that book's board is excluded from calculation.

---

---

## Pinnacle adapter

Base is `https://pinnapi.com`. Auth is the `x-portal-apikey` header. The key is read from the environment and not stored in the repository.

One full snapshot per sport per cycle.

```
GET /kit/v1/markets?sport_id={id}&event_type=live&when_stale=hide
```

| Sport | `sport_id` |
|---|---|
| Soccer | `1` |
| Tennis | `2` |
| Basketball | `3` |

The response is `events[]`; prices are `money_line`, `spreads`, `totals` inside `periods.num_N`. Decimal odds.

| Field | Quote |
|---|---|
| `money_line.home` / `draw` / `away` | `Moneyline`. Two-way when there is no `draw` |
| `spreads[hdp].home` / `away` | `Spread`. `hdp` is the home-signed line |
| `totals[points].over` / `under` | `Total` |
| `event_id` | Match family id. Tennis rule below |
| `league_name`, `home`, `away` | Raw text |
| Score in `state` | `score` |
| Receive time | `receivedAt` |

`team_total` is not part of the initial key. There is no pairing with Goldbet's initial lines.

Period numbers are locked into a table by looking at both `number` and `description`. The documented mapping is Soccer `0` pregame, `1` first half, `2` second half; tennis parent `0` match, `1` first set. Basketball quarter numbers are not hard-coded until confirmed by the first live sample's `description`. Drop any `description` not in the table.

Tennis is one match as two events.

| Row | Contents |
|---|---|
| Match without `parent_id` | Match winner, set handicap, set total. `num_0` match, `num_1` first set |
| `(Games)` whose `parent_id` points to the match | Game handicap, game total |

Game handicap uses only the child row's spread. Do not mix with the parent spread (set handicap). An event without a child has no game line; only the match winner is calculated.

Score is read from `state`. Soccer: home/away `score`, Basketball: `score`, Tennis: `setsWon`. When the field is absent, leave the score empty. Do not guess 0-0.

Operational rules:

- `when_stale=hide` returning `events: []` with `hidden: stale` does not mean the event finished. Remove that sport's Pinnacle board from the calculation and do not keep surebets on the previous quotes
- A `stale == true` in the response is the same
- The `last` inside an event is not the time the price moved. All events in one response share the same value, which is the time the request was serialized. Freshness uses only `receivedAt`
- The top-level `last` is a repository counter. The initial version does not use `since` increments and fetches the full snapshot every time. Increments are added only after confirming that removals appear in the response. If a vanished line stays on the board, it becomes a false surebet
- Skip an event when `is_have_odds` is absent or `periods` is empty
- On `429`, grow the interval and log the last healthy time. The trial key is 100 requests/day, so it is not used in the operational loop. Operations use a paid key within the REST limit (10 requests/sec)
- Read all three sports once every 2–5 seconds. Do not pull Goldbet at a shorter interval than the collection period. Request count is below one per second, within the 10 requests/sec limit

---

## Event matching

Only in-progress events of the same sport become candidates. It does not decide by name alone.

Normalization:

- Lowercase, strip accents, strip punctuation
- Strip soccer/basketball prefixes and suffixes `fc`, `ac`, `as`, `bc`, `bk`, `calcio`
- Tennis keeps the surname token separately

Order of pairing:

1. Same sport, both present on this cycle's board
2. Degree of token overlap. Tennis gets a bonus when both surnames match
3. When home/away are swapped, record a flip and compare with the side flipped. Tennis with a different name order is this case
4. Discard the pair when both scores are present and differ
5. One Goldbet event connects to only one Pinnacle match family

Above the threshold is auto-linked, the middle band waits for an alias, and below is unlinked. Unlinked events are not calculated.

An alias is a `(book, raw name) → canonical name` file. Automatically matched pairs accumulate here, and human-edited rows take precedence over automatic ones. Goldbet is Italian and Pinnacle is English, so this file is the store of name differences.

The league string only gives a bonus. Do not cut a tennis match whose surnames agree just because the leagues differ; cut only when the scores differ.

---

---

## Calculation

The unit is one market key of one matched event.

Choose each side's best odds and the book that offered them. Skip a market when any side is empty. Two-way is home/away or over/under; soccer 1X2 is home/draw/away, three boxes.

```
S = Σ (1 / odds_i)
profit ratio = 1/S - 1
side i stake = (1 / odds_i) / S
```

A candidate only when `S < 1` and the profit ratio is at or above the configured floor. The floor defaults to `0.005` (0.5%).

Emit only when the legs come from two or more books. If one book is best on every side, that is margin inside one book and not a candidate.

Stakes are the proportions that equalize each side's profit. No amounts are calculated. Stake limits and rounding are outside the initial scope.

Only the same line is compared. `2.5` and `2.25`, `2.75` are different markets. Split stakes for quarter lines are a next step.

---

## Freshness

Every leg of a candidate passes the following:

| Condition | Action |
|---|---|
| A leg's `receivedAt` is older than the configured age | Drop that market. Default 8 seconds |
| Both scores present and differ | Drop that event |
| One score empty and the other side has a score | Attach `scoreUnknown` to the candidate, and drop it when the setting requires. Default is drop |
| Pinnacle `stale` or `hidden: stale` | Drop all Pinnacle legs for that sport |
| Goldbet last success is old | Drop all Goldbet legs |
| Book request failure | Keep that book's previous snapshot, but drop it beyond the above age. Do not overwrite with an empty snapshot |

In live, matching scores are the confirmation that it is the same event. A clock difference of 1–2 minutes does not cut a candidate.

---

## Output

One `Surebet` is one market. It is not inserted into `BetburgerInfo`. That type is one selection row.

| Field | Value |
|---|---|
| `sport`, `league`, `home`, `away` | Canonical names from the match result. Raw pairs stay in the legs |
| `period`, `market`, `line` | Market key |
| `legs` | Book, side, odds, stake, `receivedAt`, that book's raw event id |
| `profit` | `1/S - 1` |
| `detectedAt` | Time this combination first met the conditions |
| `flags` | Marks that passed a gate, like `scoreUnknown` |

While the same market key keeps meeting the conditions, keep it as one item and update only the odds. Close it when `S` becomes ≥ 1 or a leg drops out.

The initial sink is the log and the in-process list. It also records linked events per sport, compared markets, open surebets, and the last success time per book.

---

---

## How to add a book

A new site is one `BookSource`.

1. Turn that site's live snapshot into `Quote`
2. Put the `book` id in the registry
3. Add a line to the alias file if a name alias is needed

Matching, implied probability, the freshness gate, and output are shared. With three books, each side uses the best odds among the three, and a candidate remains when the legs come from two or more books. No Goldbet-vs-Pinnacle-only branch is created.

The adapter has three contracts to honor: delete keys that disappeared from the full snapshot, do not post locked selections, and do not wipe healthy quotes with an empty list on failure.

---

## Steps

### 1. Quote and market key

A pure function that builds `Quote` from the table's `outcome` and a pinnapi sample object, with no browser or API.

Done: Home `-1.5` / Away `+1.5` become one key. Tennis parent spread and child spread become different keys. No odds `1.00`.

### 2. Pinnacle parser

Save the three sports' live response samples to files and feed the parser. Confirm the basketball period table from these samples' `description`.

Done: The sample moneyline, spread, and total match the response decimals. The `(Games)` row enters only as game handicap.

### 3. Pinnacle loop

Read the three sports with `when_stale=hide` and update the board.

Done: A healthy response replaces the board. If `stale`, that sport leaves the calculation, and the previous healthy quotes are not used for surebets via an empty array. `429` grows the interval.

### 4. Goldbet adapter

Turn the `goldbet-live` snapshot into the same `Quote`.

Done: The collection plan's 1X2, over/under, and handicap appear as the table's keys.

### 5. Matching

Confirm the alias file with Italian/English name samples and one tennis pair with a different order.

Done: Sample pairs link, and pairs with different scores do not. One Goldbet event does not attach to two Pinnacle families.

### 6. Calculation

Verify two-way and 1X2 with two fixed `Quote` sets.

Done: Pairs with `S < 1`, like `1.95` vs `2.15`, produce correct profit ratio and stakes; there is no candidate when one book wins both sides. No candidate when lines differ.

### 7. Loop and log

Run the two adapters in one cycle and write to the sink.

Done: A surebet closes when odds re-couple or the event disappears from the board. The log has linked counts per sport and last success time per book.

### 8. Screen comparison

During live hours, compare one link per sport: teams, scores, and main odds between the two site screens and the board.

Done: The three sports' main odds match the screens, and there are zero virtual events.

---

## Settings

| Key | Default |
|---|---|
| Active books | `goldbet`, `pinnacle` |
| Sports | Soccer, Basketball, Tennis |
| Minimum profit ratio | `0.005` |
| Maximum leg age | 8 seconds |
| Score unknown | Exclude |
| Pinnacle cycle | 3 seconds |
| API key | Environment variable `PINNAPI_KEY` |

---

## Left for next steps

- Bet execution and stake rounding
- Prematch
- Double Chance, Both Teams to Score, team totals, player props (`include_specials`)
- Split stakes for quarter lines (`2.25`, `2.75`)
- Middles with different lines
- `since` incremental polling
- A third and later books. The slot is open as `BookSource`
