# Plan: BetBurger Surebet Filters

Read from the logged-in Surebet screen on 2026-10-22. The filters were not saved and no bets were placed. When the manual and the screen differ, the screen prevails.

The live subscription is open until 2026-10-26. The prematch subscription ended on 2020-11-19, and only the old filters remain on the edit screen.

Sources checked:

- Scanner `https://www.betburger.com/arbs/live` left-hand filter list, sorting, display options
- Account → Filters: Surebets Live and Surebets Prematch edit screens
- Official documentation [Filters Adjustment](https://www.betburger.com/manual/filter-adjustment), [Live Period Filtering](https://www.betburger.com/manual/live-period-filtering), [Outcome filtering](https://www.betburger.com/manual/filtering-the-outcomes)

---

## Rules for remaining in the list

Checked filters form a union. Within a single filter all of the conditions below must be met for an item to stay. Right now the scanner has `superbet`, `Betplay`, and `betano` enabled, and `Matches On Break` and `demo` are disabled.

Example that passed the enabled filters: Tennis Banerjee vs Sahita, profit 3.70%, Pinnacle handicap −5.5 (1.73) with Superbet handicap +5.5 (2.60). The `superbet` filter requires Superbet, allows Pinnacle as the opposing book, and includes profit 1–20%, odds 1.6–5, and Tennis.

Sorting, page size, odds notation, grouping by event, and the Hidden list do not change which surebets enter the calculation.

| List option | Screen value | What it does |
|---|---|---|
| Sorting | Percentage, Age (newest), Age (oldest), Event start, Middle | Only changes the order. Currently Percentage |
| Settings | Auto update on, Sound alerts off, Push alerts off, Group by event on | Refresh and alerts, grouping the same match |
| Surebets to show | 10, 20 | Items per page. Currently 10 |
| Odds type | Decimal, Hong Kong, American, Fractional, Indonesian | Display format. Currently Decimal |
| Hidden | Arbs 0, Events 0, Outcomes 0, Book Events 0 | Items hidden by the user |

---

## Live filters

The edit screen labels are shown below. Only put field names in parentheses when they differ from the label.

### Profit and middles

| Screen | What is kept | What is dropped |
|---|---|---|
| Surebet % min·max | That range. The help calls this value the surebet's ROI | Below the minimum, above the maximum |
| Show Surebets | Regular surebets | Regular surebets when off |
| Show Middles | Middles | Middles when off |
| Middle size min·max | That gap. Over 3.5 and Under 4.5 has size 1 | Outside the range. Empty means no size filter |

This account's live filters have Show Surebets and Show Middles both on, and Middle size is empty.

### Time

| Screen | Unit | What is kept | What is dropped |
|---|---|---|---|
| Age min·max | seconds | At least the minimum, at most the maximum | Younger, older. When one side is empty that direction has no limit |
| Periods | All, Current, Next, Without Current | The period rules below | Periods not selected |
| Matches On Break (`paused`) |  | Matches paused between sets/halves/quarters. Odds move slowly during breaks | Live play |
| Match minute min·max | minutes | That minute range in soccer | Outside the range. Applies to soccer only. Empty means no limit |

Periods are all set to All in this account.

- Current: Only the currently-in-progress period. In tennis, if it's the first set, 8th game, only that game and that set remain.
- Next: Drops that game, that set, and the whole match; keeps the following period.
- Without Current: Drops the currently-in-progress game and set.
- The manual states that Soccer and Hockey keep in-progress surebets even under Without Current. The screen has four choices; the old manual's Only quarters is absent. Quarter means Quarter in the basketball period tree.

### Odds and lines

| Screen | Field | What is dropped |
|---|---|---|
| Odds min·max | `min_koef`, `max_koef` | Surebets where at least one leg falls outside the range. Empty means no limit |
| Hide Integer Values | `hide_decimal_values` | Integer handicaps and totals that can push. Examples: total 3, handicap 2. The wording differs from the old manual's Hide Decimals; the screen says integer lines |
| Hide Quarter Values | `hide_quarter_values` | 0.25-unit lines where the stake is split in two and a half-win occurs |
| Hide Lay Bets | `hide_lay_bets` | Exchange Lay side |
| Same Rules | `only_rules_group` | Combinations of books that have different settlement rules for the same outcome. Example: whether two yellow cards count as a red card |
| Different Bookmakers | `only_diff_book` | Surebets formed from different outcomes at the same book |

This account's live filters have Same Rules and Different Bookmakers enabled, and hide integer/quarter/Lay is disabled.

### Bookmakers

The live list has 164 entries. Only checked books can appear in a leg. After checking, a book in required status must be one of the legs of that surebet. On save that row is sent as `bookmakers2`. The screen has two headings: All Bookmakers and Required Bookmakers.

Pinnacle is present. There is no book named Goldbet; there is Goldbetshop.

### Sports and periods

When you expand a sport you can disable periods individually. Disabling a period only drops surebets in that period. The three filters enabled in this account keep only Soccer, Basketball, and Tennis, with all periods enabled.

Soccer:

- Match (with Overtime and Penalties)
- Regular Time
- Overtime
- Penalties
- Half
- To Qualify
- To Win Outright

Basketball:

- Match (with Overtime)
- Regular Time
- Overtime
- Half
- Quarter
- 2nd Half with Overtime
- To Qualify
- To Win Outright

Tennis:

- Match
- Match (Superset)
- Set
- Game
- To Win Outright

The other live sports are 39 regular events plus the E-Sports folder. `demo` and Matches On Break have all 67 sports enabled.

### Markets

Turning off a group drops the whole group. Expanding lets you turn off individual markets. This account's filters have all groups enabled. Counts from the live screen:

| Group | Count | What's inside |
|---|---|---|
| 1X2 & ML | 4 | 1X2, Double Chance, Moneyline, Kills |
| Handicaps | 9 | Asian Handicap, European Handicap, Draw no bet, set/map/kill handicaps |
| Totals | 17 | Total, 3Way Total, set/map/kill totals |
| Ind. totals | 6 | Team totals, 3Way team totals |
| Statistics | 156 | Match stats: fouls, shots, offsides, kills etc. |
| Additionals | 176 | Away No Bet, Home No Bet, Odd/Even, Correct Score, Team to win to Nil, Both teams score N points |
| Corners | 23 | Corner 1X2, handicap, total, exact number |
| Bookings | 62 | Card 1X2, handicap, total, exact number |
| Players | 176 | Player records: goals, assists, cards etc. |

There is no Game winner group from the old manual. A tennis game is Game in the period tree.

### Countries and leagues

All 233 countries are enabled in this account. Turning one off drops its events.

Only leagues put in Included Leagues are kept; those in Excluded Leagues are dropped. Up to 40 each. This account's filters have both empty.

---

## Prematch filters

The `stoiximan` filter has no Periods, Matches On Break, or Match minute. Items that differ from live:

| Screen | Field | This filter's value | What it does |
|---|---|---|---|
| Age | `min_age`, `max_age` | empty | Unit is minutes |
| APR | `min_roi`, `max_roi` | empty | Min and max are separate. Empty means no limit |
| Outcomes | `outcomes[]` 2, 3 | both on | 2 is home/away or over/under, 3 is 1X2. Disabled outcome counts are dropped |
| Events Start After | day·hour·minute min | 0 days 0h 0m | Drops events starting earlier than this |
| Events Start Within | day·hour·minute max | 7 days 0h 0m | Drops events starting later than this |
| Same Rules | `only_rules_group` | off | Keeps even if settlement rules differ |
| Different Bookmakers | `only_diff_book` | off | Keeps surebets within the same book |

Surebet % is 0–20. The input does not have −1 as a min attribute. The manual lists the prematch lower bound as −1% and the live lower bound as 0%.

Allowed books are Betfair and Stoiximan, with Stoiximan required. The prematch book list additionally includes Bodog, Boylesports, Kladise, and StanleybetInfo, which are absent from live.

---

## Live filters saved on this account

| Name | Scanner | Profit | Age | Odds | Book | Sport | Other |
|---|---|---|---|---|---|---|---|
| superbet | on | 1–20% | min 10s | 1.6–5.0 | Betfair, Pinnacle allowed. Superbet required | Soccer, Basketball, Tennis | All periods·market groups on |
| Betplay | on | 1–20% | min 10s | 1.6–5.0 | Pinnacle allowed. Betplay required | Soccer, Basketball, Tennis | Same |
| betano | on | 0–20% | min 10s | 1.6–5.0 | Pinnacle allowed. Stoiximan required | Soccer, Basketball, Tennis | Despite the name, the Betano book is not selected |
| demo | off | 0–20% | min 10s | no limit | 138 of 164 allowed. Required marks appear on both checked and unchecked books | All 67 | All 233 countries, all market groups |
| Matches On Break | off | 0–20% | no limit | no limit | 138 allowed. 163 required marks | All 67 | Matches On Break only |

All five filters have Middle size, Match minute, and league include/exclude empty. Same Rules and Different Bookmakers are enabled, and hide integer/quarter/Lay is disabled. Periods is All.
