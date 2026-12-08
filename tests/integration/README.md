# Integration tests

Tests here may touch real network endpoints and are opt-in (deselected by default via
`-m 'not integration'` in `pyproject.toml`). Mark them with `@pytest.mark.integration`.
Unit tests under `tests/unit/` must never use the network.

Run the Indodax public checks locally (public GET only, no credentials needed):

    AATE_CONFIG=config/aate.toml pytest -m integration -v
