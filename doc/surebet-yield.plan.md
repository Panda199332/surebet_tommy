# Surebet yield: every cause and its fix

The board shows a surebet only when one event is matched on both books, every market
the screenshots allow is present, both sides of that market are fresh and on the same
line, and the profit passes the filter. Each step below is one of those conditions,
with the measurement that shows it and the change that closes it. Everything is
implemented except the resolver key, which stays idle until it is set.

## Phase 0 — make every cause countable

| Item | Where | What it answers |
|---|---|---|
| funnel lines in `logs/funnel.log` | `diag.attach_funnel_log` | did goldbet/pinnacle offer a sport at all |
| `goldbet funnel ... wanted= need_detail= lacking={FT:Total: 12, ...}` | `goldbet_live._funnel_board` | how many wanted events still lack which market, and whether the detail loop is keeping up |
| `detail` timing with `detail_s`, `detail_jobs`, `detail_pause_s`, `detail_batch`, `detail_pending`, `detail_blocked` | `goldbet_live.run_session` | whether a slow round shrank the batch or a block paused it |
| `drop count ... period= market=` | `diag.DropStats` | which market of which period is dropped, not only the reason |
| `line_split` with the exact lines | `scanner._log_line_ladder` | both sides present but on different lines |
| `goldbet event N is in two families` | `scanner._warn_duplicate_matches` | a wrong name link before it becomes a wrong surebet |
| `alias_learned` / `alias_queued` gauges | `scanner._drain_aliases` | what the resolver decided and asked |

## Phase 1 — detail coverage (the largest loss)

The old rule asked for details only when a spread was missing, so a soccer event that
carried a spread never received its Double chance, European handicap, Draw no bet and
Total markets. Measured: 16 detail requests per round, 0.665 s per round, about 35% of
the available capacity, while `missing_side_*` ran at ~470k per hour.

- `_needs_detail` reads `markets.ALLOWED` (the same table the board filters with), so a
  market that may reach the board is always asked for.
- `_present_keys` parses the merged payload once per payload, so the check is free.
- Per-event pacing: 1 s while a wanted market is missing; once complete, basketball
  refreshes every 1 s, tennis and soccer every 1.5 s (odds would otherwise freeze).
  A market the book never sends doubles the wait (capped at 30 s).
- Bare soccer `Under/Over` takes its period from selection labels (else FT); named
  half markets stay explicit. Unchanged Goldbet prices keep their real `received_at`
  across overview republishes, and `/api/tips` holds `goldbet_stale` past
  `SUREBET_GOLDBET_LEG_MAX_AGE` (default 3 s).
- `set_wanted_ids` widens the target from "matched" to "matched and nearly matched",
  because the detail payload carries the live score.
- Capacity: `DETAIL_BATCH` 64 (16 minimum), `DETAIL_WORKERS` 16, TLS pool 16, and the
  pause is `max(0.25, 2 - round)`, so a round plus its pause stays near 2 s. A round
  slower than 1.5 s shrinks the batch; a fast one grows it back by 8.
- A `GoldbetBlocked` answer pauses details for 10 minutes at the smallest batch.

## Phase 2 — name matching

- Score: the average alone let one perfect side carry a different club, so a side below
  0.4 now caps the fixture.
- Spelling: names that end on the same word and differ by a few letters are read with
  `SequenceMatcher` and capped at 0.78, below the auto threshold, so they wait for a
  resolver instead of linking on their own. A different mascot is never read this way.
- Markers: a women's fixture never links the senior one and two age groups never link
  each other (`names.clash`), reported as `marker_mismatch`.
- League names can be aliased in `aliases.json` under `leagues`.
- `GET /api/aliases` shows `pending`, `manual`, `llm` and `leagues`;
  `POST /api/aliases` with `[{"book","raw","canonical"}]` stores an operator alias,
  which always wins.
- `alias_ai.AliasResolver` learns the rest in the background: one job per team, a
  `llm` tier below `manual`, rejections kept for seven days, at most
  `SUREBET_LLM_MAX_PER_HOUR` questions an hour, and a dry run that only logs.

### Turning the resolver on

```
# .env (git-ignored). Copy from env.example if needed.
OPENAI_API_KEY=sk-...
SUREBET_LLM_RESOLVE=1              # 0 = kill switch
SUREBET_LLM_DRYRUN=0               # 1 logs only; 0 writes data/aliases.json "llm"
SUREBET_LLM_MODEL=gpt-4o-mini
SUREBET_LLM_MAX_PER_HOUR=120
SUREBET_LLM_MIN_CONFIDENCE=0.85    # below this, same is treated as unsure
```

A name is asked at most once: an answer goes to `llm`, `lookup` returns it before the
score is computed, and a rejected pair is not asked again inside the TTL. Nothing is
asked about a name already in the book.

## Phase 2.5 — the market name allowlist (a corner was a full time Total)

The parser guessed a market from its name and then vetoed the derivatives it remembered.
`Under/Over Angoli` was missing from that veto list, so a corner total arrived at the board
as a full time `Total`; `1X2 + U/O`, `DC + Under/Over` and `1X2 + GG/NG` arrived as a
`Total` or a `Moneyline`. A default-allow parser is one new label away from a false
surebet, so the guess is gone.

- `markets.GOLDBET_LABELS` writes down, per sport, every name the book may send and what it
  is: `(kind, period, scope)`. Periods the name does not carry are read from the selection
  labels (`sNL: "1st Quarter"`), and a set winner takes its number from the group key.
- `markets.goldbet_label()` is an exact lookup on a folded key: case, accents, `°`/`º` and
  the spaces around `/` are folded, so `Under/Over`, `UNDER/OVER` and `under / over` are one
  row, while `Under/Over Angoli` matches no row and is refused.
- Two gates read the same table: `goldbet_live.markets_to_items` on the live payloads and
  `goldbet.parse_goldbet` on the quote step, so an item cannot be built and then re-read as
  another market. `pinnacle` refuses an event whose league names a derivative.
- A refused name is reported once per name (`goldbet label dropped <name>` in `drop.log`),
  which is how the next market the book adds becomes visible instead of misread.
- Adding a market is one line in `markets.py`: no parser, filter or scanner changes.

Measured by replaying 7064 logged Goldbet payloads through the new table:

| | before | after |
|---|---|---|
| `Under/Over Angoli` items | 322, all `Total` `FT` | 0 (refused) |
| combined names (`+`, `DC +`, `GG/NG`) | `Total` / `Moneyline` | 0 (refused) |
| `U/O Set Totali`, team totals of a player | `Total` keys | 0 (refused) |
| `Under/Over`, `1X2`, `Doppia Chance`, `1X2 Handicap`, `Draw No Bet` | kept | kept, same periods |
| `1X2 Hand` (the full time three way handicap, sent cut short) | refused, no quote | kept as `EuropeanHandicap` `FT`, 3291 quotes |
| tennis `Numero Totale Giochi`, `U/O Giochi Set N` | kept | kept, same sets |
| names refused | — | 353 distinct, all of them off the screenshots |

What the book does not publish at all, so nobody can miss it: the half and the team forms
of `Draw No Bet` (`Vincente A 0 ...`) carry `Si`/`No` selections, not the two way home and
away of the contract, so they stay out. The contract keeps asking for them: if the book
ever adds the market under a real name it arrives with one line in the table.

## Phase 3 — lines and market structure

`line_split` counts a Total whose Over and Under sit on different lines and writes both
line sets into `drop.log`, so the next change is chosen from data. The quarter-line
rule and the middle calculation are unchanged.

## Phase 4 — pinnacle freshness

`parse_pinnacle` already refuses an event whose `event_type` is not `live`, and its
funnel reports `events`, `not_live`, `no_odds`, `no_periods`. The REST refresh runs for
every sport in `SPORT_IDS`, basketball included, and `merge_quotes` keeps an unchanged
quote alive. When basketball is missing on pinnacle it is the feed, not the parser.

## Phase 5 — secrets and housekeeping

`config.py` no longer carries a key of its own: `PINNAPI_KEY` and `OPENAI_API_KEY` come
from the environment, and `load_env_file()` reads `.env` without overriding a value the
shell already has. `.env` and `.env.*` are ignored by git.

## How to read the next run

```
logs/funnel.log      goldbet/pinnacle funnel, wanted, need_detail, lacking
logs/drop.log        drop count per sport/period/market, line_split, alias gauges
logs/goldbet-timing.log  detail_s, detail_jobs, detail_batch, detail_pause_s
```

- `need_detail` stays above `detail_batch` for minutes → raise `DETAIL_BATCH` or the
  workers, the round is the limit.
- `lacking` keeps naming one market the book never sends → that market is a book gap,
  not a scanner gap.
- `detail_pending = 0` while `missing_side` is still high → the loss is on the other
  book, read `pinnacle funnel`.
