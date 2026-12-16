"""Independent donor geometry replay witness, not a service/DB integration test."""
from grid.scientific_geometry import ScientificGeometryEngine

NAMES = ('a', 'b', 'c', 'd')
SYMBOL = 'BTCUSDT'


def event(i):
    return dict(zip(NAMES, (i / 100, ((i * 7) % 31) / 10,
                            ((i * 13) % 47) / 20, ((i * 19) % 53) / 30)))


def replay(start, end):
    e = ScientificGeometryEngine(NAMES)
    for i in range(start, end):
        e.ingest(SYMBOL, i * 60000, event(i))
    return e


def next_point(e, i):
    return e.ingest(SYMBOL, i * 60000, event(i))


def test_full_replay_matches_uninterrupted():
    live, restored = replay(0, 400), replay(0, 400)
    assert next_point(live, 400) == next_point(restored, 400)
    assert live.diagnostics(SYMBOL) == restored.diagnostics(SYMBOL)


def test_128_tail_retains_frozen_readiness():
    live, restored = replay(0, 400), replay(272, 400)
    assert live.diagnostics(SYMBOL)['projection_ready'] is True
    assert restored.diagnostics(SYMBOL)['projection_ready'] is True


def test_128_tail_matches_next_point():
    live, restored = replay(0, 400), replay(272, 400)
    p, q = next_point(live, 400), next_point(restored, 400)
    assert p.vector == q.vector and p.projection3d == q.projection3d


def test_128_tail_matches_surface_readiness():
    live, restored = replay(0, 400), replay(272, 400)
    next_point(live, 400); next_point(restored, 400)
    assert live.diagnostics(SYMBOL)['surface_cubic']['ready'] is True
    assert restored.diagnostics(SYMBOL)['surface_cubic']['ready'] is True


def test_later_warmup_does_not_restore_original_frozen_epoch():
    live, restored = replay(0, 528), replay(272, 528)
    assert live.diagnostics(SYMBOL)['projection_ready'] is True
    assert restored.diagnostics(SYMBOL)['projection_ready'] is True
    assert next_point(live, 528) == next_point(restored, 528)
