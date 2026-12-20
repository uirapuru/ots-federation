from ots_federation_daemon.backoff import Backoff


def test_delays_grow_to_sixty_seconds_and_reset():
    backoff = Backoff()
    assert [backoff.next() for _ in range(9)] == [1, 2, 4, 8, 16, 32, 60, 60, 60]
    backoff.reset()
    assert backoff.next() == 1


def test_hub_delays_cap_at_fifteen_seconds():
    from ots_federation_daemon.backoff import HUB_DELAYS
    backoff = Backoff(HUB_DELAYS)
    assert [backoff.next() for _ in range(8)] == [1, 2, 4, 8, 15, 15, 15, 15]
