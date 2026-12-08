# Integration tests

Tests here may touch real network endpoints and are opt-in (deselected by default via
`-m 'not integration'` in `pyproject.toml`). Mark them with `@pytest.mark.integration`.
Unit tests under `tests/unit/` must never use the network.

Run the Indodax public checks locally (public GET only, no credentials needed):

    AATE_CONFIG=config/aate.toml pytest -m integration -v

Run the Indodax read-only private checks (Trade API v2; GET only, nothing is placed or moved).
Needs a dedicated TAPI v2 key with View (+ Spot Trading); never enable withdrawal:

    AATE_CONFIG=config/aate.toml AATE_INDODAX_API_KEY=... AATE_INDODAX_API_SECRET=... \
        pytest -m integration tests/integration/test_exchange_indodax_private_live.py -v

The config file must contain a `[private_exchange]` section (see `config/aate.example.toml`).

Run the M1 market-data checks (candle sync into a temporary SQLite file, universe scan; public GET
only). The config needs `[market_data]` and `[universe]` sections and real fee values:

    AATE_CONFIG=config/aate.toml pytest -m integration tests/integration/test_marketdata_live.py -v
