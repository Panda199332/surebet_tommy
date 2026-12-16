"""Current events per book and the pairs the matcher linked.

The page shows each book's raw event list and, in a third column, only the
events both books share. Side lists keep the names each book sent; the matched
row carries the canonical names and the score each book reports.
"""

from __future__ import annotations

from .models import Quote


def build_event_board(quotes, matches) -> dict:
    grouped: dict[tuple[str, str, str], list[Quote]] = {}
    for quote in quotes:
        key = (quote.book, quote.sport, str(quote.source_event_id))
        grouped.setdefault(key, []).append(quote)

    matched_keys: set[str] = set()
    matched_rows: list[dict] = []
    for match in matches:
        keys: dict[str, str] = {}
        for quote in match.quotes:
            key = _event_key(quote.book, quote.source_event_id)
            keys[quote.book] = key
            matched_keys.add(key)
        matched_rows.append(
            {
                "id": match.id,
                "sport": match.sport,
                "league": match.league,
                "home": match.home,
                "away": match.away,
                "scores": {book: match.scores[book] for book in sorted(match.scores)},
                "goldbet_key": keys.get("goldbet", ""),
                "pinnacle_key": keys.get("pinnacle", ""),
            }
        )

    books: dict[str, list[dict]] = {"goldbet": [], "pinnacle": []}
    for (book, sport, source_id), rows in grouped.items():
        head = rows[0]
        key = _event_key(book, source_id)
        latest = max(row.received_at for row in rows)
        books.setdefault(book, []).append(
            {
                "key": key,
                "book": book,
                "sport": sport,
                "league": head.league,
                "home": head.home,
                "away": head.away,
                "score": next((row.score for row in rows if row.score.strip()), ""),
                "matched": key in matched_keys,
                "received_at": latest.isoformat(),
            }
        )

    for rows in books.values():
        rows.sort(key=_event_sort)
    matched_rows.sort(key=_match_sort)
    return {**books, "matched": matched_rows}


def _event_key(book: str, source_id: object) -> str:
    return f"{book}:{source_id}"


def _event_sort(row: dict) -> tuple:
    return (row["sport"], row["league"], row["home"], row["away"], row["key"])


def _match_sort(row: dict) -> tuple:
    return (row["sport"], row["league"], row["home"], row["away"], row["id"])
