"""Search statistics come from running counters, not from walking every document per query."""
import random
import time

from geofed.index import LocalIndex, Stats


def recount(ix: LocalIndex, terms, owners) -> Stats:
    """The slow way: what stats() used to compute."""
    docs = [d for d in ix.docs.values() if owners is None or d.owner in owners]
    df = {t: sum(1 for d in docs if t in d.tf) for t in set(terms)}
    return Stats(len(docs), sum(d.length for d in docs), df)


def test_counters_stay_right_through_puts_overwrites_and_deletes(tmp_path):
    ix = LocalIndex(str(tmp_path))
    rnd = random.Random(1)
    words = ["kermis", "markt", "kerst", "vught", "boxtel", "koor", "fiets"]
    for i in range(300):
        owner = rnd.choice(["vught", "boxtel"])
        ix.put({"id": f"d{rnd.randrange(150)}", "title": rnd.choice(words),
                "body": " ".join(rnd.choices(words, k=rnd.randrange(1, 12)))}, owner)
        if i % 7 == 0:
            ix.delete(f"d{rnd.randrange(150)}")
    for owners in ({"vught"}, {"boxtel"}, {"vught", "boxtel"}, {"vught", "elders"}, None, set()):
        assert ix.stats(words + ["nergens"], owners) == recount(ix, words + ["nergens"], owners), owners
        assert ix.count(owners) == recount(ix, [], owners).n_docs
    again = LocalIndex(str(tmp_path))  # read back from disk: the same counters
    assert again.stats(words, None) == ix.stats(words, None)
    assert again.n_docs == ix.n_docs and again.total_len == ix.total_len
    for i in list(ix.docs):
        ix.delete(i)
    assert not ix.n_docs and not ix.total_len and ix.stats(words, {"vught"}) == Stats(0, 0, dict.fromkeys(words, 0))


def test_stats_do_not_depend_on_the_number_of_documents():
    ix = LocalIndex()
    for i in range(50_000):
        ix.put({"id": str(i), "title": f"woord{i % 5000}", "body": "kermis in vught"}, "vught")
    t0 = time.perf_counter()
    for _ in range(100):
        st = ix.stats(["kermis", "woord7", "vught"], {"vught"})
    per_query = (time.perf_counter() - t0) / 100
    assert st.n_docs == 50_000 and st.df == {"kermis": 50_000, "woord7": 10, "vught": 50_000}
    assert per_query < 0.001  # walking 50k documents took ~15 ms
