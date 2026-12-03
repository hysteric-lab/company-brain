import math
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


def test_short_cjk_fallback_ranks_substance_over_repetition(con, tmp_path):
    root = tmp_path / "zh"
    root.mkdir()
    (root / "policy.md").write_text("員工薪資政策：薪資每月五日發放，年終獎金依據績效。\n", encoding="utf-8")
    (root / "stuffed.md").write_text("薪資薪資薪資薪資薪資薪資。\n", encoding="utf-8")
    (root / "mention.md").write_text("福利條款提及薪資一次。\n", encoding="utf-8")
    (root / "heading.md").write_text("## 薪資調整\n", encoding="utf-8")
    ingest(con, root, None)
    paths = [h.path for h in search(con, "薪資", None, top=10, max_distance=MAXD)]
    # Counting occurrences would put stuffed.md first; it only repeats the query.
    assert paths[0] == "policy.md"
    assert paths[-1] == "stuffed.md"
    # One mention in a short heading is not stuffing.
    assert paths.index("heading.md") < paths.index("stuffed.md")


def test_padded_repetition_does_not_bury_the_answer(con, tmp_path):
    """Two mentions padded with filler keep the needle under the stuffing
    share, so only the rule that repetition earns nothing protects the
    answer. Sixty such chunks would otherwise fill the whole cap."""
    root = tmp_path / "zh"
    root.mkdir()
    for i in range(60):
        (root / f"noise{i:02d}.md").write_text(f"薪資薪資甲乙丙丁戊己庚辛壬癸子丑寅卯辰巳午未申酉{i}\n", encoding="utf-8")
    (root / "zz_answer.md").write_text("員工薪資政策：每月五日發放，年終獎金依績效核算並依法申報。\n", encoding="utf-8")
    ingest(con, root, None)
    assert search(con, "薪資", None, top=5, max_distance=MAXD)[0].path == "zz_answer.md"


def test_copied_boilerplate_does_not_bury_the_answer(con, tmp_path):
    """A footer copied into many documents is one passage, not sixty."""
    root = tmp_path / "zh"
    root.mkdir()
    footer = "本文件所載員工薪資與福利資訊均屬公司機密，未經人資部書面同意不得轉載或外流。"
    for i in range(60):
        (root / f"doc{i:02d}.md").write_text(footer + "\n", encoding="utf-8")
    (root / "zz_answer.md").write_text("員工薪資政策：每月五日發放，年終獎金依績效核算。\n", encoding="utf-8")
    ingest(con, root, None)
    paths = [h.path for h in search(con, "薪資", None, top=5, max_distance=MAXD)]
    assert paths[:2] == ["doc00.md", "zz_answer.md"]


def test_stuffing_boundary_two_mentions_at_half_coverage(con, tmp_path):
    """Exactly two mentions covering exactly half the letters is stuffing:
    it takes no reserved slot."""
    root = tmp_path / "zh"
    root.mkdir()
    (root / "best.md").write_text("本公司的薪酬政策如下所述。\n", encoding="utf-8")
    angles = {"薪酬": 0.0, "甲乙": 2.0}
    for i in range(6):
        (root / f"benefit{i}.md").write_text(f"福利說明第{i}條。\n", encoding="utf-8")
        angles[f"第{i}條"] = 0.05 * (i + 1)
    (root / "edge.md").write_text("薪資甲乙薪資丙丁\n", encoding="utf-8")
    emb = AngleEmbedder(angles)
    ingest(con, root, emb)
    paths = [h.path for h in search(con, "薪資", emb, top=5, max_distance=MAXD)]
    assert "edge.md" not in paths and len(paths) == 5

def test_short_cjk_fallback_is_capped(con, tmp_path):
    from company_brain.config import CANDIDATES

    root = tmp_path / "zh"
    root.mkdir()
    for i in range(CANDIDATES + 10):
        (root / f"noise{i:03d}.md").write_text(f"薪資條款第{i}項。\n", encoding="utf-8")
    ingest(con, root, None)
    # top is larger than the cap, so only the cap can hold the list to CANDIDATES.
    hits = search(con, "薪資", None, top=CANDIDATES + 30, max_distance=MAXD)
    assert len(hits) == CANDIDATES


def test_short_cjk_cap_applies_after_relevance(con, tmp_path):
    from company_brain.config import CANDIDATES

    root = tmp_path / "zh"
    root.mkdir()
    for i in range(CANDIDATES + 10):
        (root / f"stuffed{i:03d}.md").write_text("薪資" * 6 + f"{i}。\n", encoding="utf-8")
    # Ingested last, so a cap applied before ranking (by id or by occurrence
    # count) drops it before it is ever compared.
    (root / "zz_policy.md").write_text("員工薪資政策：薪資每月五日發放，年終獎金依據績效。\n", encoding="utf-8")
    ingest(con, root, None)
    hits = search(con, "薪資", None, top=5, max_distance=MAXD)
    assert hits[0].path == "zz_policy.md"


class AngleEmbedder:
    """Puts each text on the unit circle by the first marker it contains, so a
    test fixes every vector rank exactly. The query sits at angle 0."""

    def __init__(self, angles):
        self.angles = angles

    def embed(self, texts, input_type):
        from company_brain.config import DIM

        out = []
        for t in texts:
            a = 0.0 if input_type == "query" else next(v for k, v in self.angles.items() if k in t)
            v = [0.0] * DIM
            v[0], v[1] = math.cos(a), math.sin(a)
            out.append(v)
        return out


def _ranked_lanes_fill_top(con, tmp_path):
    """Seven vector hits that do not contain 薪資, and one document that does
    but sits outside the vector lane's distance limit."""
    root = tmp_path / "zh"
    root.mkdir()
    (root / "best.md").write_text("本公司的薪酬政策如下所述。\n", encoding="utf-8")
    angles = {"薪酬": 0.0, "發放日": 2.0}  # 2 rad is an L2 distance of 1.68 > MAXD
    for i in range(6):
        (root / f"benefit{i}.md").write_text(f"福利說明第{i}條。\n", encoding="utf-8")
        angles[f"第{i}條"] = 0.05 * (i + 1)
    (root / "payday.md").write_text("員工薪資發放日為每月五日。\n", encoding="utf-8")
    emb = AngleEmbedder(angles)
    ingest(con, root, emb)
    return emb


def test_literal_lane_runs_when_ranked_lanes_fill_top(con, tmp_path, monkeypatch):
    from company_brain import search as S

    emb = _ranked_lanes_fill_top(con, tmp_path)
    ranked = S.rrf_merge(S.fts_search(con, "薪資"), S.vec_search(con, "薪資", emb, MAXD))
    assert len(ranked) >= 5, "precondition: the ranked lanes fill top"
    assert "payday.md" not in [
        r[0] for r in con.execute(
            "SELECT d.path FROM chunks c JOIN documents d ON d.id = c.doc_id "
            f"WHERE c.id IN ({','.join(str(cid) for cid, _, _ in ranked)})")
    ], "precondition: the verbatim document is not in a ranked lane"

    calls = []
    real = S._literal_matches
    monkeypatch.setattr(S, "_literal_matches", lambda *a, **k: calls.append(a[1]) or real(*a, **k))
    hits = S.search(con, "薪資", emb, top=5, max_distance=MAXD)
    assert calls == ["薪資"], "the literal lane must run on the embedder path"
    assert "payday.md" in [h.path for h in hits]


def test_literal_lane_never_takes_rank_one(con, tmp_path):
    emb = _ranked_lanes_fill_top(con, tmp_path)
    hits = search(con, "薪資", emb, top=5, max_distance=MAXD)
    assert hits[0].path == "best.md" and "vec" in hits[0].sources
    assert hits[-1].path == "payday.md" and hits[-1].sources == ["literal"]
    # With a single slot the ranked answer keeps it.
    assert [h.path for h in search(con, "薪資", emb, top=1, max_distance=MAXD)] == ["best.md"]


def test_reserved_slot_goes_to_the_closest_substantive_literal_hit(con, tmp_path):
    """With an embedder, vector distance orders the literal lane, and a chunk
    that only repeats the query never takes the reserved slot."""
    root = tmp_path / "zh"
    root.mkdir()
    (root / "best.md").write_text("本公司的薪酬政策如下所述。\n", encoding="utf-8")
    angles = {"薪酬": 0.0, "發放日": 1.4, "檢討": 1.8, "薪資薪資": 1.35}
    for i in range(6):
        (root / f"benefit{i}.md").write_text(f"福利說明第{i}條。\n", encoding="utf-8")
        angles[f"第{i}條"] = 0.05 * (i + 1)
    # All three sit beyond MAXD, so only the literal lane can find them.
    # near.md is closer than far.md but loses on text alone (the needle is a
    # larger share of it), and stuffed.md is the closest of all but only
    # repeats the query.
    (root / "near.md").write_text("員工薪資發放日為每月五日。\n", encoding="utf-8")
    (root / "far.md").write_text("公司年度員工薪資調整作業將於每年三月統一檢討並公告。\n", encoding="utf-8")
    (root / "stuffed.md").write_text("薪資薪資薪資。\n", encoding="utf-8")
    emb = AngleEmbedder(angles)
    ingest(con, root, emb)
    hits = search(con, "薪資", emb, top=5, max_distance=MAXD)
    assert hits[0].path == "best.md"
    assert hits[-1].path == "near.md" and hits[-1].sources == ["literal"]


def test_literal_distances_cover_more_than_one_batch(con, tmp_path):
    """Vector distances for the literal lane are read in batches of 500 ids.
    The closest match is ingested after the first 500, and on term frequency
    alone it would lose, so only a distance from a later batch can pick it."""
    root = tmp_path / "zh"
    root.mkdir()
    (root / "best.md").write_text("本公司的薪酬政策如下所述。\n", encoding="utf-8")
    angles = {"薪酬": 0.0, "發放日": 1.5, "條款": 1.9}
    for i in range(6):
        (root / f"benefit{i}.md").write_text(f"福利說明第{i}條。\n", encoding="utf-8")
        angles[f"第{i}條"] = 0.05 * (i + 1)
    for i in range(520):
        (root / f"clause{i:03d}.md").write_text(f"薪資條款{i}。\n", encoding="utf-8")
    (root / "zz_near.md").write_text("薪資發放日\n", encoding="utf-8")
    emb = AngleEmbedder(angles)
    ingest(con, root, emb)
    hits = search(con, "薪資", emb, top=5, max_distance=MAXD)
    assert hits[0].path == "best.md"
    assert hits[-1].path == "zz_near.md"

def test_stuffed_literal_hit_gets_no_reserved_slot(con, tmp_path):
    root = tmp_path / "zh"
    root.mkdir()
    (root / "best.md").write_text("本公司的薪酬政策如下所述。\n", encoding="utf-8")
    angles = {"薪酬": 0.0, "薪資薪資": 2.0}
    for i in range(6):
        (root / f"benefit{i}.md").write_text(f"福利說明第{i}條。\n", encoding="utf-8")
        angles[f"第{i}條"] = 0.05 * (i + 1)
    (root / "stuffed.md").write_text("薪資薪資薪資。\n", encoding="utf-8")
    emb = AngleEmbedder(angles)
    ingest(con, root, emb)
    paths = [h.path for h in search(con, "薪資", emb, top=5, max_distance=MAXD)]
    assert "stuffed.md" not in paths
    assert len(paths) == 5


def test_short_heading_with_one_mention_takes_the_reserved_slot(con, tmp_path):
    """A heading such as 薪資調整 mentions the query once; the needle covers
    half its letters, but one mention is not stuffing, so it qualifies."""
    root = tmp_path / "zh"
    root.mkdir()
    (root / "best.md").write_text("本公司的薪酬政策如下所述。\n", encoding="utf-8")
    angles = {"薪酬": 0.0, "調整": 2.0}
    for i in range(6):
        (root / f"benefit{i}.md").write_text(f"福利說明第{i}條。\n", encoding="utf-8")
        angles[f"第{i}條"] = 0.05 * (i + 1)
    (root / "heading.md").write_text("## 薪資調整\n", encoding="utf-8")
    emb = AngleEmbedder(angles)
    ingest(con, root, emb)
    hits = search(con, "薪資", emb, top=5, max_distance=MAXD)
    assert hits[0].path == "best.md"
    assert hits[-1].path == "heading.md"

def test_no_reserved_slot_when_a_ranked_hit_already_contains_the_query(con, tmp_path):
    root = tmp_path / "zh"
    root.mkdir()
    (root / "best.md").write_text("本公司的薪酬政策如下所述。\n", encoding="utf-8")
    angles = {"薪酬": 0.0, "發放日": 2.0}
    for i in range(6):
        extra = "，含薪資補貼" if i == 2 else ""
        (root / f"benefit{i}.md").write_text(f"福利說明第{i}條{extra}。\n", encoding="utf-8")
        angles[f"第{i}條"] = 0.05 * (i + 1)
    (root / "payday.md").write_text("員工薪資發放日為每月五日。\n", encoding="utf-8")
    emb = AngleEmbedder(angles)
    ingest(con, root, emb)
    paths = [h.path for h in search(con, "薪資", emb, top=5, max_distance=MAXD)]
    # benefit2 is ranked third and already shows the query verbatim, so the
    # ranked order stands and payday.md takes no slot.
    assert paths == ["best.md", "benefit0.md", "benefit1.md", "benefit2.md", "benefit3.md"]


def test_short_cjk_fallback_does_not_evict_vector_ranked_answer(con, tmp_path, monkeypatch):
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
                    angle = 0.045         # between noise3 and noise4, no tie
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

    ran = []
    real = S._literal_matches
    monkeypatch.setattr(S, "_literal_matches",
                        lambda *a, **k: ran.append(real(*a, **k)) or ran[-1])
    hits = S.search(con2, "薪資", emb, top=5, max_distance=1.2)
    assert ran and len(ran[0][1]) == 20, "the literal lane must actually run and match the noise"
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
