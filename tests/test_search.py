import numpy as np

from fakes import FakeEmbedder, color_vector
from models import normalize
from search import query_terms, search, tokenize
from storage import ImageRecord
from text_index import TextIndex


def text_score(terms, document):
    """Score of one document for `terms`, through the full-text index."""
    matches = TextIndex([ImageRecord(path="/shots/x.png", size=1, mtime_ns=1, ocr_text=document)]).search(terms)
    return matches[0].score if matches else 0.0

EMB = FakeEmbedder()


def rec(name, text="", color=None, status="ok"):
    r = ImageRecord(path=f"/shots/{name}", size=1, mtime_ns=1, ocr_text=text, status=status)
    if color is not None:
        r.embedding = color_vector(color)
        r.embed_model = EMB.name
    return r


RECORDS = [
    rec("IMG_001.png", "psql: connection to server failed: Connection refused", (20, 20, 20)),
    rec("IMG_002.png", "Spaghetti al pomodoro. 6 ripe tomatoes, basil", (250, 240, 230)),
    rec("IMG_003.png", "", (15, 15, 20)),  # dark screen, no text
    rec("IMG_004.png", "", (220, 30, 30)),  # red, no text
    rec("IMG_005.png", "Running shoes - ocean blue - add to cart", (30, 60, 220)),
]


def top(response, n=1):
    return [r.record.name for r in response.results[:n]]


def test_empty_and_punctuation_queries_return_nothing():
    for q in ["", "   ", "!!!"]:
        resp = search(q, RECORDS, EMB)
        assert resp.results == [] and not resp.weak


def test_exact_text_ranks_first():
    assert top(search("connection refused", RECORDS, EMB, mode="text")) == ["IMG_001.png"]
    assert top(search("database connection refused", RECORDS, EMB)) == ["IMG_001.png"]


def test_approximate_wording_matches_partial_words():
    assert text_score(["connect"], "Connection refused") > 0
    assert text_score(["tomatoes"], "ripe tomato") > 0
    assert top(search("the pasta recipe with tomatoes", RECORDS, EMB)) == ["IMG_002.png"]


def test_filename_is_searchable():
    records = [rec("pasta_recipe.png"), rec("error_log.png")]
    assert top(search("pasta recipe", records)) == ["pasta_recipe.png"]


def test_visual_search_finds_images_without_text():
    resp = search("red", RECORDS, EMB, mode="visual")
    assert top(resp) == ["IMG_004.png"]
    assert resp.results[0].text_score == 0


def test_related_ocr_words_can_match_without_exact_text():
    class MeaningEmbedder:
        name = "meaning-test"

        def embed_text(self, text):
            if text.lower() in ("glad", "happy"):  # not in the synonym list
                return np.array([1.0, 0.0])
            return np.array([0.0, 1.0])

    records = [rec("one.png", "happy"), rec("two.png", "water")]
    result = search("glad", records, MeaningEmbedder())
    assert top(result) == ["one.png"]
    assert result.weak  # semantic matches are suggestions, not confirmed matches
    assert search("glad", records).results == []


def test_synonyms_supplement_but_are_not_strong_matches():
    records = [rec("one.png", "fire"), rec("two.png", "water")]
    result = search("flame", records)
    assert top(result) == ["one.png"] and result.weak
    exact = search("fire", records)
    assert top(exact) == ["one.png"] and not exact.weak


def test_labels_are_searchable_but_never_strong_alone():
    discord = rec("one.png", "yo peanut brain")
    discord.source_app, discord.source_confidence = "Discord", 0.9
    sunset = rec("two.png", "")
    sunset.tags = [("sunset", 0.6)]
    records = [discord, sunset, rec("three.png", "pasta")]

    by_app = search("discord", records)
    assert top(by_app) == ["one.png"] and by_app.weak
    assert top(search("sunset", records)) == ["two.png"]
    # Text found in the screenshot plus its likely app: a strong match.
    both = search("discord peanut", records)
    assert top(both) == ["one.png"] and not both.weak
    # Aliases find the app too.
    tweet = rec("four.png", "")
    tweet.source_app, tweet.source_confidence = "X (Twitter)", 0.8
    assert top(search("twitter", [tweet, *records])) == ["four.png"]


def test_combined_uses_both_signals():
    resp = search("blue shoes", RECORDS, EMB)
    assert top(resp) == ["IMG_005.png"]
    first = resp.results[0]
    assert first.text_score > 0 and first.visual_score is not None


def test_no_match_is_flagged_weak():
    resp = search("giraffe passport", RECORDS, EMB, visual_threshold=0.9)
    assert resp.weak
    assert all(not r.strong for r in resp.results)


def test_text_only_without_embedder():
    resp = search("zebra", RECORDS)
    assert resp.results == []


def test_failed_images_are_excluded():
    records = [rec("broken_pasta.png", status="error")]
    assert search("pasta", records).results == []


def test_embeddings_from_other_model_are_ignored():
    other = FakeEmbedder(name="other")
    assert search("red", RECORDS, other, mode="visual").results == []


def test_unicode_tokenization():
    assert tokenize("Größe: GROSS café_menu") == ["grösse", "gross", "café", "menu"]
    assert text_score(query_terms("Größe"), "DIE GRÖSSE") == 1.0
    assert text_score(["東京"], "東京タワーの写真") > 0
    assert text_score(["café"], "Café Central") == 1.0  # NFKC normalization
    assert text_score(["kasespatzle"], "Käsespätzle 12,50 €") == 1.0  # accents ignored
    assert text_score(["käsespätzle"], "Kasespatzle") == 1.0
    assert text_score(["写真"], "東京タワーの写真") > 0  # inside a run of text without spaces


def test_stopwords_dropped_unless_query_is_only_stopwords():
    assert query_terms("the pasta with tomatoes") == ["pasta", "tomatoes"]
    assert query_terms("the") == ["the"]


# ---- filters, similar, excerpts -------------------------------------------

from datetime import date, datetime

from search import excerpt, filter_by_date, similar


def dated(name, day):
    ns = int(datetime(day.year, day.month, day.day, 12).timestamp() * 1e9)
    return ImageRecord(path=f"/shots/{name}", size=1, mtime_ns=ns)


def test_filter_by_date_is_inclusive():
    recs = [dated("jan.png", date(2026, 1, 15)), dated("mar.png", date(2026, 3, 1)),
            dated("jun.png", date(2026, 6, 30))]
    names = lambda rs: [r.name for r in rs]
    assert names(filter_by_date(recs)) == ["jan.png", "mar.png", "jun.png"]
    assert names(filter_by_date(recs, date(2026, 3, 1), date(2026, 6, 30))) == ["mar.png", "jun.png"]
    assert names(filter_by_date(recs, end=date(2026, 1, 15))) == ["jan.png"]
    assert filter_by_date(recs, date(2027, 1, 1)) == []


def test_similar_ranks_by_look_and_excludes_itself():
    target = rec("dark.png", color=(15, 15, 20))
    others = [target, rec("dark2.png", color=(25, 20, 20)), rec("red.png", color=(220, 30, 30)),
              rec("blue.png", color=(30, 60, 220)), rec("notext.png")]
    results = similar(target, others, EMB.name, min_similarity=-1)
    assert results[0].record.name == "dark2.png"
    assert "dark.png" not in [r.record.name for r in results]
    assert "notext.png" not in [r.record.name for r in results]  # no embedding


def test_similar_needs_matching_model_and_threshold():
    target = rec("a.png", color=(220, 30, 30))
    others = [rec("b.png", color=(30, 200, 60))]
    assert similar(target, others, "other-model") == []
    assert similar(target, others, EMB.name, min_similarity=0.99) == []
    assert similar(rec("plain.png"), others, EMB.name) == []


def test_excerpt_highlights_query_words():
    text = "psql: error\nconnection to server at localhost failed:\nConnection refused"
    segs = excerpt(text, query_terms("connection refused"))
    marked = [s for s, hit in segs if hit]
    assert marked == ["connection", "Connection", "refused"]
    assert "".join(s for s, _ in segs).replace("…", "") in " ".join(text.split())


def test_excerpt_partial_and_none():
    assert [s for s, hit in excerpt("Connected, secured", ["connect"]) if hit] == ["Connected"]
    assert excerpt("nothing relevant here", ["zebra"]) is None
    assert excerpt("", ["zebra"]) is None


def test_excerpt_trims_long_text_with_ellipses():
    text = " ".join(["filler"] * 40 + ["invoice", "total"] + ["filler"] * 40)
    segs = excerpt(text, ["invoice"], width=60)
    joined = "".join(s for s, _ in segs)
    assert joined.startswith("…") and joined.endswith("…") and len(joined) < 80
    assert ("invoice", True) in segs


def test_sort_records_orders_like_a_file_explorer():
    from search import sort_records

    a = ImageRecord(path="/s/img10.png", size=5, mtime_ns=3)
    b = ImageRecord(path="/s/IMG2.jpg", size=9, mtime_ns=1)
    c = ImageRecord(path="/s/img1.png", size=1, mtime_ns=2)
    names = lambda rs: [r.name for r in rs]
    assert names(sort_records([a, b, c], "Name (A–Z)")) == ["img1.png", "IMG2.jpg", "img10.png"]
    assert names(sort_records([a, b, c], "Name (Z–A)")) == ["img10.png", "IMG2.jpg", "img1.png"]
    assert names(sort_records([a, b, c], "Date modified (newest)")) == ["img10.png", "img1.png", "IMG2.jpg"]
    assert names(sort_records([a, b, c], "Size (smallest)")) == ["img1.png", "img10.png", "IMG2.jpg"]
    assert names(sort_records([a, b, c], "Type")) == ["IMG2.jpg", "img1.png", "img10.png"]
    assert sort_records([a, b, c], "Best match") == [a, b, c]


def test_clear_visual_winner_beats_a_one_word_text_hit():
    # "red" appears in neither screenshot's text; "screen" appears in the distractor's.
    red = rec("winner.png", "", (220, 30, 30))
    distractor = rec("distractor.png", "loading screen", (200, 140, 140))
    filler = [rec(f"filler_{i}.png", "", (200, 150 + i, 150)) for i in range(20)]
    results = search("red screen", [distractor, red, *filler], EMB).results
    assert results[0].record.name == "winner.png"


# ---- identical copies --------------------------------------------------------

from search import group_duplicates, identical_copies


def hashed(name, sha, mtime=1):
    r = rec(name)
    r.sha256, r.mtime_ns = sha, mtime
    return r


def test_identical_copies_are_shown_once_with_the_oldest_standing_for_them():
    newer, older = hashed("b/shot.png", "aa", mtime=20), hashed("a/shot.png", "aa", mtime=10)
    other = hashed("c.png", "bb")
    shown, copies = group_duplicates([newer, other, older])
    assert [r.path for r in shown] == [older.path, other.path]  # order of first appearance
    assert copies == {older.path: [newer]} and other.path not in copies


def test_records_without_a_hash_are_never_grouped():
    a, b = hashed("a.png", None), hashed("b.png", None)
    shown, copies = group_duplicates([a, b])
    assert shown == [a, b] and copies == {}


def test_three_copies_and_no_duplicates():
    trio = [hashed(f"{d}/s.png", "cc", mtime=i) for i, d in enumerate("xyz")]
    shown, copies = group_duplicates(trio)
    assert shown == [trio[0]] and copies[trio[0].path] == trio[1:]
    assert group_duplicates([]) == ([], {})


def test_identical_copies_excludes_itself_and_unhashed_records():
    a, b, c = hashed("a.png", "aa"), hashed("b.png", "aa"), hashed("c.png", "zz")
    assert identical_copies(a, [a, b, c]) == [b]
    assert identical_copies(hashed("n.png", None), [hashed("m.png", None)]) == []


def test_query_vectors_are_remembered_per_model():
    import search as search_module
    from fakes import FakeEmbedder

    class Counting(FakeEmbedder):
        def __init__(self, name):
            super().__init__(name)
            self.text_calls = 0

        def embed_text(self, text):
            self.text_calls += 1
            return super().embed_text(text)

    search_module._query_cache.clear()
    a = Counting("model-a")
    first = search_module.query_vectors(a, "red button")
    again = search_module.query_vectors(a, "red button")
    assert a.text_calls == 2 and all((x == y).all() for x, y in zip(first, again))  # one pass, 2 texts
    b = Counting("model-b")
    search_module.query_vectors(b, "red button")
    assert b.text_calls == 2  # another model doesn't reuse a's vectors


def test_strong_matches_come_first_in_every_order():
    from search import SearchResult, strong_first
    results = [SearchResult(ImageRecord(path=f"/s/{name}.png", size=1, mtime_ns=1), score, strong=strong)
               for name, score, strong in (("c", 4, False), ("d", 3, True), ("a", 2, False), ("b", 1, True))]

    def order(*args):
        return [r.record.name[0] for r in strong_first(results, *args)]
    assert order() == ["d", "b", "c", "a"]  # relevance order within each group
    assert order("Name (A–Z)") == ["b", "d", "a", "c"]
