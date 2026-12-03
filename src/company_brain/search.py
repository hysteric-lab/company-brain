from __future__ import annotations

import math
import re
import sqlite3
import sys
from dataclasses import dataclass
from typing import TYPE_CHECKING

import sqlite_vec

from .config import CANDIDATES, MAX_VEC_DISTANCE, RRF_K

if TYPE_CHECKING:
    from .embed import Embedder


@dataclass
class Hit:
    path: str
    line_start: int
    line_end: int
    text: str
    score: float
    sources: list[str]


STOPWORDS = frozenset("""
about all also and any are been being but can could did does doing each for from get
has have how into its many may might much must not our per shall should some such than
that the their then there this too very was were what when where which who whom whose
why will with would you your
""".split())

# FTS errors that mean "this query shape matched nothing", not "the database is broken".
_FTS_QUERY_ERRORS = ("fts5", "syntax error", "unterminated", "no such column")


# CJK ideograph ranges, plus kana so Japanese text is not treated as Latin.
_CJK_RANGES = (
    (0x3040, 0x30FF),  # hiragana and katakana
    (0x3400, 0x4DBF),  # CJK unified ideographs extension A
    (0x4E00, 0x9FFF),  # CJK unified ideographs
    (0xF900, 0xFAFF),  # CJK compatibility ideographs
)


def _is_cjk(ch: str) -> bool:
    """True when the character is a CJK ideograph or kana."""
    code = ord(ch)
    return any(lo <= code <= hi for lo, hi in _CJK_RANGES)


def _has_cjk(text: str) -> bool:
    """True when the text contains a CJK ideograph or kana."""
    return any(_is_cjk(ch) for ch in text)


def _cjk_shingles(query: str) -> list[str]:
    """Overlapping 3-grams of a no-space query (CJK), punctuation removed."""
    q = re.sub(r"\W", "", query)
    return [q[i:i + 3] for i in range(len(q) - 2)] if " " not in query.strip() and len(q) > 4 else []


def fts_match_variants(query: str) -> list[str]:
    """Trigram FTS needs >=3-char contiguous units. Escalate: exact phrase ->
    AND of content words (punctuation and stopwords dropped) -> OR of CJK 3-grams.
    Embedded double quotes are doubled so user input stays a string literal."""
    variants = ['"' + query.replace('"', '""') + '"']
    terms = [t for t in re.findall(r"\w{3,}", query.lower()) if t not in STOPWORDS]
    if terms and " ".join(terms) != query.lower():
        variants.append(" AND ".join(f'"{t}"' for t in terms))
    shingles = _cjk_shingles(query)
    if shingles:
        variants.append(" OR ".join(f'"{s}"' for s in shingles))
    return variants


def _short_cjk_needle(query: str) -> str:
    """The two CJK characters of a short query, or "" when the query is not one.

    Punctuation and spacing are dropped, so 薪資? and 薪 資 ask the same
    question. Any other letter or digit makes the query longer than a literal
    match can serve, and then the FTS path has to answer it on its own.
    """
    core = "".join(ch for ch in query if ch.isalnum())
    if len(core) == 2 and all(_is_cjk(ch) for ch in core):
        return core
    return ""


# A chunk that repeats the needle and in which the needle makes up at least
# this share of its letters and digits only repeats the query; it ranks after
# every chunk that is about something and never gets a reserved slot. A single
# mention never counts, so a short heading such as 薪資調整 is not stuffing.
_STUFFED_COVERAGE = 0.5


def _vector_distances(con: sqlite3.Connection, ids: list[int],
                      query_vector: list[float] | None) -> dict[int, float]:
    """L2 distance from the query vector to each listed chunk that has an embedding.

    A KNN query restricted to the listed ids, with k as large as the batch,
    returns exactly those distances. Reading the embedding column row by row
    with vec_distance_L2 gives the same numbers but is far slower on vec0
    (about 30x on 6000 chunks).
    """
    if query_vector is None or not ids:
        return {}
    blob = sqlite_vec.serialize_float32(query_vector)
    out: dict[int, float] = {}
    for i in range(0, len(ids), 500):
        batch = ids[i:i + 500]
        out.update(con.execute(
            "SELECT chunk_id, distance FROM vec_chunks WHERE embedding MATCH ? AND k = ? "
            f"AND chunk_id IN ({','.join('?' * len(batch))})",
            [blob, len(batch), *batch],
        ).fetchall())
    return out


def _literal_matches(con: sqlite3.Connection, query: str,
                     query_vector: list[float] | None = None,
                     ) -> tuple[list[int], set[int], set[int]]:
    """Literal-lane hits for a bare two-character CJK query.

    The FTS5 trigram tokenizer needs three contiguous characters, so a query
    such as 薪資 has no variant that can ever match. Fall back to SQLite's
    `instr`, a literal substring test, for exactly that gap.

    Only a bare two-character CJK query qualifies: a short Latin word must
    not match by substring, and a single CJK character is not enough, because
    a character such as 的 occurs in nearly every document and would match
    everything.

    Every matching chunk is ranked before the list is cut to CANDIDATES, so a
    pile of keyword-stuffed chunks cannot push a substantive one out before it
    is even compared. The ranking, in order:

    1. Chunks that are about something come before chunks that only repeat
       the needle (it occurs at least twice and covers half or more of their
       letters).
    2. A chunk whose text repeats an earlier match word for word (a footer
       or header copied into many documents) comes after every distinct one.
    3. With a query vector, the chunk closer to the query in embedding space.
    4. Then the chunk in which the needle is the smaller share of the text.
       Repeating the needle never earns anything: only presence counts, so
       padding a chunk with more mentions cannot lift it over a passage that
       names the query once and goes on to say something about it.
    5. The shorter chunk, then the lower id, so the order is deterministic.

    Returns the ranked ids, capped at CANDIDATES, the set of every matching
    id, and the set of qualifying ids (the matches that are not stuffing).
    """
    needle = _short_cjk_needle(query)
    if not needle:
        return [], set(), set()
    rows = con.execute(
        "SELECT id, text FROM chunks WHERE instr(text, ?) > 0 ORDER BY id", (needle,)
    ).fetchall()
    if not rows:
        return [], set(), set()
    distance = _vector_distances(con, [cid for cid, _ in rows], query_vector)

    keys = {}
    texts_seen: set[str] = set()
    for cid, text in rows:
        count = text.count(needle)
        coverage = count * len(needle) / sum(ch.isalnum() for ch in text)
        stuffed = count >= 2 and coverage >= _STUFFED_COVERAGE
        duplicate = text in texts_seen
        texts_seen.add(text)
        keys[cid] = (stuffed, duplicate, distance.get(cid, math.inf), coverage, len(text), cid)

    ranked = sorted(keys, key=keys.__getitem__)
    return ranked[:CANDIDATES], set(keys), {cid for cid, key in keys.items() if not key[0]}


def fts_search(con: sqlite3.Connection, query: str) -> list[int]:
    """Chunk ids, bm25-ranked, from the first variant that matches. For the CJK
    3-gram variant a chunk must contain at least two thirds of the query's 3-grams:
    questions share boilerplate ("的規定是什麼" is half of "火星移民的規定是什麼"),
    so a keyword hit has to cover most of the question to count as an answer."""
    shingles = _cjk_shingles(query)
    for match in fts_match_variants(query):
        try:
            rows = con.execute(
                "SELECT f.rowid, c.text FROM chunks_fts f JOIN chunks c ON c.id = f.rowid "
                "WHERE chunks_fts MATCH ? ORDER BY bm25(chunks_fts) LIMIT ?",
                (match, CANDIDATES),
            ).fetchall()
        except sqlite3.OperationalError as e:
            if any(k in str(e) for k in _FTS_QUERY_ERRORS):
                continue
            raise
        if shingles and " OR " in match:
            rows = [r for r in rows if sum(s in r[1] for s in shingles) * 3 >= len(shingles) * 2]
        if rows:
            return [r[0] for r in rows]
    return []


def _query_vector(query: str, embedder: Embedder | None) -> list[float] | None:
    """The query's embedding, or None when there is no embedder or it fails."""
    if embedder is None:
        return None
    try:
        return embedder.embed([query], "query")[0]
    except Exception as e:
        print(f"(vector search unavailable: {e})", file=sys.stderr)
        return None


def _knn(con: sqlite3.Connection, query_vector: list[float] | None,
         max_distance: float) -> list[int]:
    """Chunk ids by KNN distance to the query vector, dropping anything farther than max_distance."""
    if query_vector is None:
        return []
    rows = con.execute(
        "SELECT chunk_id, distance FROM vec_chunks WHERE embedding MATCH ? AND k = ? "
        "ORDER BY distance",
        (sqlite_vec.serialize_float32(query_vector), CANDIDATES),
    ).fetchall()
    return [cid for cid, dist in rows if dist <= max_distance]


def vec_search(con: sqlite3.Connection, query: str, embedder: Embedder | None,
               max_distance: float) -> list[int]:
    """Chunk ids by KNN distance, dropping anything farther than max_distance."""
    return _knn(con, _query_vector(query, embedder), max_distance)


def rrf_merge(fts: list[int], vec: list[int]) -> list[tuple[int, float, list[str]]]:
    scores: dict[int, list] = {}
    for source, ranked in (("fts", fts), ("vec", vec)):
        for rank, cid in enumerate(ranked):
            entry = scores.setdefault(cid, [0.0, []])
            entry[0] += 1.0 / (RRF_K + rank + 1)
            entry[1].append(source)
    return sorted(((cid, s, src) for cid, (s, src) in scores.items()), key=lambda e: -e[1])


def _place_literal(ranked: list[tuple[int, float, list[str]]], literal: list[int],
                   matching: set[int], qualifying: set[int],
                   top: int) -> list[tuple[int, float, list[str]]]:
    """Fit the literal lane into the top results without letting it outrank them.

    The literal lane is a lower tier: it only knows the characters appear
    somewhere in the chunk, so it never takes part in the fusion and never
    goes ahead of a ranked hit. It fills the slots the ranked lanes leave
    empty. When the ranked lanes fill every slot, none of those hits contains
    the query, and the best literal hit qualifies (it is not stuffing), the
    last slot is handed to that hit, so a document that contains the query
    verbatim stays reachable. Rank 1 is never given up, so with top == 1 the
    ranked answer keeps it.
    """
    head = ranked[:top]
    seen = {cid for cid, _, _ in head}
    extra = [(cid, 0.0, ["literal"]) for cid in literal if cid not in seen]
    if not extra:
        return head
    if len(head) == top and top > 1 and not seen & matching and extra[0][0] in qualifying:
        head = head[:top - 1]
    return (head + extra)[:top]


def search(con: sqlite3.Connection, query: str, embedder: Embedder | None, top: int = 5,
           max_distance: float = MAX_VEC_DISTANCE) -> list[Hit]:
    top = max(1, top)
    query_vector = _query_vector(query, embedder)
    ranked = rrf_merge(fts_search(con, query), _knn(con, query_vector, max_distance))
    # A bare two-character CJK query has no FTS variant that can match, so it
    # needs the literal substring lane, and the lane runs whether or not the
    # ranked lanes already fill `top`: with an embedder they nearly always do.
    literal, matching, qualifying = _literal_matches(con, query, query_vector)
    merged = _place_literal(ranked, literal, matching, qualifying, top)
    if not merged:
        return []
    # One read for all hits: a chunk deleted by a concurrent ingest is simply absent.
    ids = [cid for cid, _, _ in merged]
    rows = {r[0]: r[1:] for r in con.execute(
        "SELECT c.id, d.path, c.line_start, c.line_end, c.text FROM chunks c "
        f"JOIN documents d ON d.id = c.doc_id WHERE c.id IN ({','.join('?' * len(ids))})",
        ids,
    )}
    return [Hit(*rows[cid], score, sources) for cid, score, sources in merged if cid in rows]
