"""The cache of parsed boards keeps the entries used last."""

import os

from socc import cache


def test_the_entries_used_longest_ago_are_deleted(tmp_path, monkeypatch):
    monkeypatch.setattr(cache, "_CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(cache, "_MAX_ENTRIES", 3)
    boards = [tmp_path / f"{i}.dts" for i in range(4)]
    for age, board in enumerate(boards[:3]):
        board.write_text(str(age))
        cache.set_cached_model(str(board), "rk3588", {"board": age})
        path = cache._CACHE_DIR / f"{cache._entry_key(str(board), 'rk3588')}.pkl"
        os.utime(path, (1000 + age, 1000 + age))
    assert cache.get_cached_model(str(boards[0]), "rk3588") == {"board": 0}  # now used last
    boards[3].write_text("3")
    cache.set_cached_violations(str(boards[3]), "rk3588", "rules", ["finding"])
    assert [cache.get_cached_model(str(b), "rk3588") for b in boards[:3]] == [
        {"board": 0}, None, {"board": 2}]
    assert cache.get_cached_violations(str(boards[3]), "rk3588", "rules") == ["finding"]
