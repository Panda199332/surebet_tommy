# Cross-market remaining work (E3 follow-up)

## 0. Principles (fixed)
- Only a strict surebet gets `kind="surebet"`: the minimum net over all outcomes (refunds included, at actual stakes) must be > 0 and >= `min_profit`.
- An outcome where both legs are refunded is not a strict surebet.
- Pairs whose settlement is unverified are excluded.
- Quarter lines (.25/.75) are excluded everywhere.
- Original market, selection, line and selection ids are never changed. Normalisation is for comparison only.
- `Quote`, `GoldbetPick` and `MarketKey.line` are not touched. Extensions live in `expand.py`; no `settle.py`.
- `config.py` and the API key are never committed.

## 1. Current state (HEAD `9d9a368`, 147 tests OK)
- Soccer 1X2, Double Chance and European Handicap (whole lines) cross pairs exist.
- Moneyline + DoubleChance is skipped (handled by DC-01..06).
- `Surebet.structure` is `win+win` or `win+lose`.

## 2. Work items

### 2-1. Half-line European Handicap
- Relax the `_is_whole_line` limit in `_cross_wins` to a single (whole or half) line. Quarter lines stay excluded. Half lines have no refund.
- Guide example: `1X / Away AH(-0.5)`.
- Test with hand-calculated fixed values.

### 2-2. DNB cross pairs (strict mode)
- Settlement defined in code: Home DNB wins on margin > 0, refunds on 0, loses on < 0. Away DNB is the mirror.
- Pairs: DNB with DC, 1X2 and EH.
- Refund counts as stake returned. An outcome with two refunds excludes the pair.
- If the draw outcome is not profitable, keep it in `compares` but not in `opened`.
- `structure="win+push"` when a refund exists; `kind` is still decided by the strict rule.
- Safety gate: `expand.DNB_VERIFIED` (now True, confirmed by the user) can stop DNB pairs from opening.

### 2-3. Tests and fixtures
- `samples/cross_market.json` plus a parser-based test.
- `samples/total_middle.json`.
- `tests/test_expand_total.py` (move or copy the Total middle tests).
- Replace `1/implied - 1` expectations with fixed hand-calculated values.

### 2-4. Location (optional)
- Total middle lives in `engine.py` (`_collect_middles`); the guide says `expand.py`. Move only on request.

### 2-5. `sink.py`
- Log `kind` and `structure` instead of always "surebet".

### 2-6. UI
- Check `live_page.html` shows `kind`, `middle`, `middle_size`, `structure`.

## 3. Order
2-1, 2-2, 2-3, 2-5, 2-6. Run tests after each step. 2-4 only on request.

## 4. Done when
- `python -B -m unittest discover -s tests -p "test_*.py"` ends with OK.
- `Away Win / Home AH(+1)` and `1X / Away AH(-0.5)` both work.
- No pair with a refund becomes `kind="surebet"` unless every outcome nets > 0.
- English imperative commits; `config.py` excluded.

## 5. Open questions
- Resolved: the user confirmed both books refund DNB on a draw, so `DNB_VERIFIED = True`.
- Where Total middle should live.
