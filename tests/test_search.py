import sqlite3

import pytest

from company_brain.ingest import ingest
from company_brain.search import search
from company_brain.store import connect

MAXD = 1.2


def test_fts_only_hit(con, kb):
    ingest(con, kb, None)
    hits = search(con, "sick leave", None, max_distance=MAXD)
    assert hits[0].path == "leave.md"
    assert "fts" in hits[0].sources


def test_citation_lines_match_file(con, kb, fake_embedder):
    ingest(con, kb, fake_embedder)
    hits = search(con, "travel costs", fake_embedder, max_distance=MAXD)
    assert hits
    for hit in hits:
        lines = (kb / hit.path).read_text(encoding="utf-8").splitlines()
        cited = "\n".join(lines[hit.line_start - 1 : hit.line_end])
        assert hit.text.strip()[:40] in cited


def test_hybrid_merges_sources(con, kb, fake_embedder):
    ingest(con, kb, fake_embedder)
    hits = search(con, "sick leave policy", fake_embedder, max_distance=MAXD)
    assert hits[0].path == "leave.md"
    assert hits[0].sources == ["fts", "vec"]


def test_no_match_returns_empty(con, kb, fake_embedder):
    ingest(con, kb, fake_embedder)
    assert search(con, "quantum sushi rice", fake_embedder, max_distance=MAXD) == []


@pytest.mark.parametrize("query", ['say "hi', "a*", "AND", "(x"])
def test_fts_syntax_chars_safe(con, kb, query):
    ingest(con, kb, None)
    assert isinstance(search(con, query, None, max_distance=MAXD), list)


def test_cjk_query_no_crash(con, kb):
    ingest(con, kb, None)
    assert isinstance(search(con, "差旅報銷", None, max_distance=MAXD), list)


def test_natural_question_without_key(con, kb):
    ingest(con, kb, None)
    hits = search(con, "What is the sick leave policy?", None, max_distance=MAXD)
    assert hits and hits[0].path == "leave.md"


def test_cjk_unrelated_query_no_keyword_noise(con, tmp_path):
    root = tmp_path / "zh"
    root.mkdir()
    (root / "leave.md").write_text("病假的規定是什麼？請先通知你的主管。\n", encoding="utf-8")
    ingest(con, root, None)
    assert search(con, "病假的規定", None, max_distance=MAXD)[0].path == "leave.md"
    assert search(con, "火星移民的規定是什麼", None, max_distance=MAXD) == []


def test_short_cjk_query_matches_verbatim(con, tmp_path):
    root = tmp_path / "zh"
    root.mkdir()
    (root / "hr.md").write_text("員工薪資政策：年終獎金依據績效。\n", encoding="utf-8")
    ingest(con, root, None)
    hits = search(con, "薪資", None, max_distance=MAXD)
    assert hits and hits[0].path == "hr.md"


def test_single_character_cjk_query_does_not_match(con, tmp_path):
    root = tmp_path / "zh"
    root.mkdir()
    (root / "hr.md").write_text("員工薪資政策：年終獎金依據績效。\n", encoding="utf-8")
    ingest(con, root, None)
    assert search(con, "薪", None, max_distance=MAXD) == []


def test_short_latin_query_does_not_match_by_substring(con, kb):
    ingest(con, kb, None)
    # "ve" occurs in the fixture ("Travel", "receipts"), so this test only
    # passes because the fallback is restricted to CJK, not because nothing
    # matches. A plain "ki" would pass vacuously.
    assert search(con, "ve", None, max_distance=MAXD) == []
    assert search(con, "ki", None, max_distance=MAXD) == []


@pytest.mark.parametrize("query", ["薪資?", "薪資。", "薪資！", "薪 資", " 薪資 "])
def test_short_cjk_query_ignores_punctuation_and_spacing(con, tmp_path, query):
    root = tmp_path / "zh"
    root.mkdir()
    (root / "hr.md").write_text("員工薪資政策：年終獎金依據績效。\n", encoding="utf-8")
    ingest(con, root, None)
    hits = search(con, query, None, max_distance=MAXD)
    assert hits and hits[0].path == "hr.md"


def test_short_cjk_fallback_is_capped_and_ranked(con, tmp_path):
    from company_brain.config import CANDIDATES

    root = tmp_path / "zh"
    root.mkdir()
    # One dense chunk (two occurrences) must outrank the sparser ones.
    (root / "dense.md").write_text("薪資薪資：薪資政策說明。\n", encoding="utf-8")
    for i in range(CANDIDATES + 10):
        (root / f"noise{i:03d}.md").write_text(f"薪資條款第{i}項。\n", encoding="utf-8")
    ingest(con, root, None)
    hits = search(con, "薪資", None, top=50, max_distance=MAXD)
    assert hits[0].path == "dense.md"
    # The fallback must not exceed the candidate cap, otherwise thousands of
    # arbitrary-order ids crowd the vector-ranked answers out of the top.
    assert len(hits) <= CANDIDATES


def test_short_cjk_fallback_does_not_evict_vector_ranked_answer(con, tmp_path):
    """A literal-substring match must not push a semantically better answer out.

    The literal lane is coarse: it only knows the characters appear somewhere
    in the chunk. A vector hit that is semantically correct has to survive it.
    """
    from company_brain import search as S

    root = tmp_path / "zh"
    root.mkdir()
    for i in range(20):
        (root / f"noise{i:02d}.md").write_text(f"薪資條款第{i}項。\n", encoding="utf-8")
    # The correct answer does not contain the query string, so it can only be
    # found through the vector lane.
    (root / "answer.md").write_text("本公司的薪酬政策如下所述。\n", encoding="utf-8")

    class Embedder:
        def embed(self, texts, input_type):
            import math

            from company_brain.config import DIM

            out = []
            for t in texts:
                v = [0.0] * DIM
                if input_type == "query":
                    angle = 0.0
                elif "薪酬" in t:
                    angle = 0.04          # vector rank 4
                else:
                    digits = "".join(c for c in t if c.isdigit())
                    angle = 0.01 * (int(digits) + 1)
                v[0] = math.cos(angle)
                v[1] = math.sin(angle)
                out.append(v)
            return out

    emb = Embedder()
    con2 = connect(tmp_path / "vec.db")
    ingest(con2, root, emb)
    path_of = {r[0]: r[1] for r in con2.execute(
        "SELECT c.id, d.path FROM chunks c JOIN documents d ON d.id = c.doc_id")}
    answer_cid = next(cid for cid, p in path_of.items() if p == "answer.md")

    vec = S.vec_search(con2, "薪資", emb, 1.2)
    assert answer_cid in vec, "precondition: the answer must be in the vector lane"

    hits = S.search(con2, "薪資", emb, top=5, max_distance=1.2)
    paths = [h.path for h in hits]
    assert "answer.md" in paths, f"literal noise evicted the answer: {paths}"
    con2.close()


def test_short_cjk_fallback_lane_is_labeled(con, tmp_path):
    root = tmp_path / "zh"
    root.mkdir()
    (root / "hr.md").write_text("員工薪資政策：年終獎金依據績效。\n", encoding="utf-8")
    ingest(con, root, None)
    hits = search(con, "薪資", None, max_distance=MAXD)
    assert hits and hits[0].sources == ["literal"]


def test_chunk_deleted_mid_query_is_skipped(con, kb, monkeypatch):
    from company_brain import search as search_mod
    ingest(con, kb, None)
    real = search_mod.fts_search
    monkeypatch.setattr(search_mod, "fts_search", lambda c, q: real(c, q) + [999999])
    hits = search(con, "sick leave", None, max_distance=MAXD)
    assert [h.path for h in hits] == ["leave.md"]


class LockedConnection:
    def execute(self, *args):
        raise sqlite3.OperationalError("database is locked")


def test_locked_database_is_not_reported_as_no_answer():
    from company_brain.search import fts_search
    with pytest.raises(sqlite3.OperationalError, match="locked"):
        fts_search(LockedConnection(), "sick leave")


def test_nonpositive_top_returns_one_hit(con, kb):
    ingest(con, kb, None)
    assert len(search(con, "sick leave", None, top=-1, max_distance=MAXD)) == 1
