# Integration tests

Tests here may touch real network endpoints and are opt-in. Mark them with
`@pytest.mark.integration`. Unit tests under `tests/unit/` must never use the network.
