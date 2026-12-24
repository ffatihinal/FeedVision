"""feed_totalizer: toplam yalnızca besleme sırasındaki adım sayacı farkından gelir."""

import json

from feed_totalizer import FeedTotalizer, _load_state

MM = 0.0015625


def _update(t, pos, counting=True, t_ms=None):
    return t.update({"pos": pos, "t": t_ms if t_ms is not None else 1000}, MM, counting)


def test_forward_and_backward_are_split_and_netted(isolated_feed_total_state):
    totalizer = FeedTotalizer(isolated_feed_total_state)
    _update(totalizer, 0)
    _update(totalizer, 64000)
    summary = _update(totalizer, 51200)
    assert summary["total_forward_mm"] == 100.0
    assert summary["total_backward_mm"] == 20.0
    assert summary["total_mm"] == 80.0


def test_first_sample_is_only_a_reference(isolated_feed_total_state):
    assert _update(FeedTotalizer(isolated_feed_total_state), 64000)["total_mm"] == 0.0


def test_non_feed_moves_are_not_counted(isolated_feed_total_state):
    totalizer = FeedTotalizer(isolated_feed_total_state)
    _update(totalizer, 64000)
    _update(totalizer, 0, counting=False)  # başa sarma
    assert _update(totalizer, 640)["total_mm"] == 1.0


def test_board_reset_jump_is_ignored(isolated_feed_total_state):
    totalizer = FeedTotalizer(isolated_feed_total_state)
    _update(totalizer, 64000, t_ms=5000)
    assert _update(totalizer, 0, t_ms=50)["total_mm"] == 0.0


def test_old_firmware_without_pos_is_ignored(isolated_feed_total_state):
    totalizer = FeedTotalizer(isolated_feed_total_state)
    assert totalizer.update({"um1": 5}, MM, True)["total_mm"] == 0.0


def test_total_survives_restart(isolated_feed_total_state):
    totalizer = FeedTotalizer(isolated_feed_total_state)
    _update(totalizer, 0)
    _update(totalizer, 6400)
    assert FeedTotalizer(isolated_feed_total_state).get_summary()["total_mm"] == 10.0


def test_old_date_or_schema_resets(isolated_feed_total_state):
    for stale in ({"date": "2020-01-01", "total_forward_mm": 5, "total_backward_mm": 0}, {"total_forward_mm_e1": 5}):
        isolated_feed_total_state.write_text(json.dumps(stale), encoding="utf-8")
        assert _load_state(isolated_feed_total_state)["total_forward_mm"] == 0.0


def test_corrupt_file_resets(isolated_feed_total_state):
    isolated_feed_total_state.write_text("{bozuk", encoding="utf-8")
    assert _load_state(isolated_feed_total_state)["total_forward_mm"] == 0.0
