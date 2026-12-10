import pytest
from pydantic import ValidationError
from scanner_helpers import scanner_cfg


def test_example_scanner_section_is_valid() -> None:
    cfg = scanner_cfg()
    assert cfg.watchlist_size <= cfg.full_score_candidates
    assert cfg.estimated_requests() <= cfg.max_requests_per_scan


@pytest.mark.parametrize(
    "override",
    [
        {"retain_score_threshold": 70},  # retain above entry
        {"full_score_candidates": 3},  # M < K
        {"max_requests_per_scan": 20},  # budget below estimate
        {"overext_full_atr": 2},  # full not above start
        {"watchlist_max_age_seconds": 100},  # staler than scan interval
        {"volume_ratio_full": 1},
    ],
)
def test_inconsistent_scanner_config_fails_closed(override: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        scanner_cfg(**override)


def test_missing_value_and_unknown_key_rejected() -> None:
    from scanner_helpers import scanner_values

    from aate.config import ScannerConfig

    values = scanner_values()
    del values["weight_momentum"]
    with pytest.raises(ValidationError):
        ScannerConfig.model_validate(values)
    with pytest.raises(ValidationError):
        scanner_cfg(api_key="x")
