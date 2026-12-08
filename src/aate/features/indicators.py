"""Pure indicator maths over sequences of Decimal (M2a).

Rules shared by every function here
- Inputs are CLOSED candles in ascending order; nothing here knows about wall-clock time.
- Output element ``i`` is computed from inputs ``0..i`` only (causal), so a value never changes
  when later candles are appended. ``None`` marks "not computable yet". Nothing is padded,
  back-filled or interpolated.
- No floats. Arithmetic runs in whatever Decimal context the caller sets (the engine pins it).
- Recursive indicators (EMA, Wilder ATR/RSI/ADX) are seeded with a simple average of the first
  ``period`` observations, the textbook definition. How many extra candles to wait before
  trusting them is a caller decision (``FeaturesConfig.warmup_multiple``).
"""

from collections.abc import Sequence
from decimal import Decimal

_ZERO = Decimal(0)
_HUNDRED = Decimal(100)


def _check_period(period: int) -> None:
    if period < 1:
        raise ValueError("period must be >= 1")


def ema_series(values: Sequence[Decimal], period: int) -> list[Decimal | None]:
    """EMA with alpha = 2 / (period + 1), seeded with the SMA of the first ``period`` values.

    First value is at index ``period - 1``.
    """
    _check_period(period)
    n = len(values)
    out: list[Decimal | None] = [None] * n
    if n < period:
        return out
    prev = sum(values[:period], _ZERO) / period
    out[period - 1] = prev
    alpha = Decimal(2) / (period + 1)
    for i in range(period, n):
        prev = prev + alpha * (values[i] - prev)
        out[i] = prev
    return out


def true_range_series(
    highs: Sequence[Decimal], lows: Sequence[Decimal], closes: Sequence[Decimal]
) -> list[Decimal | None]:
    """True range. Index 0 is ``None`` because it has no previous close."""
    n = len(closes)
    if not (len(highs) == len(lows) == n):
        raise ValueError("highs, lows and closes must have the same length")
    out: list[Decimal | None] = [None] * n
    for i in range(1, n):
        prev_close = closes[i - 1]
        out[i] = max(highs[i] - lows[i], abs(highs[i] - prev_close), abs(lows[i] - prev_close))
    return out


def atr_series(
    highs: Sequence[Decimal], lows: Sequence[Decimal], closes: Sequence[Decimal], period: int
) -> list[Decimal | None]:
    """Wilder ATR. First value (mean of true ranges 1..period) is at index ``period``."""
    _check_period(period)
    tr = true_range_series(highs, lows, closes)
    n = len(closes)
    out: list[Decimal | None] = [None] * n
    if n < period + 1:
        return out
    prev = sum((t for t in tr[1 : period + 1] if t is not None), _ZERO) / period
    out[period] = prev
    for i in range(period + 1, n):
        t = tr[i]
        assert t is not None
        prev = (prev * (period - 1) + t) / period
        out[i] = prev
    return out


def rsi_series(closes: Sequence[Decimal], period: int) -> list[Decimal | None]:
    """Wilder RSI in [0, 100]. First value is at index ``period``.

    No losses and no gains (flat) gives 50; no losses with some gains gives 100.
    """
    _check_period(period)
    n = len(closes)
    out: list[Decimal | None] = [None] * n
    if n < period + 1:
        return out
    gains = [_ZERO] * n
    losses = [_ZERO] * n
    for i in range(1, n):
        change = closes[i] - closes[i - 1]
        if change > 0:
            gains[i] = change
        elif change < 0:
            losses[i] = -change
    avg_gain = sum(gains[1 : period + 1], _ZERO) / period
    avg_loss = sum(losses[1 : period + 1], _ZERO) / period
    out[period] = _rsi_value(avg_gain, avg_loss)
    for i in range(period + 1, n):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period
        out[i] = _rsi_value(avg_gain, avg_loss)
    return out


def _rsi_value(avg_gain: Decimal, avg_loss: Decimal) -> Decimal:
    if avg_loss == 0:
        return Decimal(50) if avg_gain == 0 else _HUNDRED
    return _HUNDRED - _HUNDRED / (1 + avg_gain / avg_loss)


class AdxSeries:
    """ADX with its directional indicators, aligned with the input candles."""

    __slots__ = ("adx", "minus_di", "plus_di")

    def __init__(
        self,
        adx: list[Decimal | None],
        plus_di: list[Decimal | None],
        minus_di: list[Decimal | None],
    ) -> None:
        self.adx = adx
        self.plus_di = plus_di
        self.minus_di = minus_di


def adx_series(
    highs: Sequence[Decimal], lows: Sequence[Decimal], closes: Sequence[Decimal], period: int
) -> AdxSeries:
    """Wilder ADX / +DI / -DI.

    +DI and -DI start at index ``period``; ADX starts at index ``2 * period - 1`` (mean of the
    first ``period`` DX values) and is Wilder-smoothed afterwards. A zero DI sum gives DX = 0.
    """
    _check_period(period)
    n = len(closes)
    tr = true_range_series(highs, lows, closes)
    adx: list[Decimal | None] = [None] * n
    plus_di: list[Decimal | None] = [None] * n
    minus_di: list[Decimal | None] = [None] * n
    if n < period + 1:
        return AdxSeries(adx, plus_di, minus_di)

    plus_dm = [_ZERO] * n
    minus_dm = [_ZERO] * n
    for i in range(1, n):
        up = highs[i] - highs[i - 1]
        down = lows[i - 1] - lows[i]
        if up > down and up > 0:
            plus_dm[i] = up
        if down > up and down > 0:
            minus_dm[i] = down

    sm_tr = sum((t for t in tr[1 : period + 1] if t is not None), _ZERO)
    sm_plus = sum(plus_dm[1 : period + 1], _ZERO)
    sm_minus = sum(minus_dm[1 : period + 1], _ZERO)
    dx: list[Decimal | None] = [None] * n
    for i in range(period, n):
        if i > period:
            t = tr[i]
            assert t is not None
            sm_tr = sm_tr - sm_tr / period + t
            sm_plus = sm_plus - sm_plus / period + plus_dm[i]
            sm_minus = sm_minus - sm_minus / period + minus_dm[i]
        if sm_tr == 0:
            pdi = mdi = _ZERO
        else:
            pdi = _HUNDRED * sm_plus / sm_tr
            mdi = _HUNDRED * sm_minus / sm_tr
        plus_di[i] = pdi
        minus_di[i] = mdi
        di_sum = pdi + mdi
        dx[i] = _ZERO if di_sum == 0 else _HUNDRED * abs(pdi - mdi) / di_sum

    first = 2 * period - 1
    if n > first:
        prev = sum((d for d in dx[period : first + 1] if d is not None), _ZERO) / period
        adx[first] = prev
        for i in range(first + 1, n):
            d = dx[i]
            assert d is not None
            prev = (prev * (period - 1) + d) / period
            adx[i] = prev
    return AdxSeries(adx, plus_di, minus_di)


def rolling_vwap(
    highs: Sequence[Decimal],
    lows: Sequence[Decimal],
    closes: Sequence[Decimal],
    volumes: Sequence[Decimal],
    window: int,
) -> Decimal | None:
    """VWAP of the LAST ``window`` candles using the typical price (H + L + C) / 3.

    ``None`` if fewer than ``window`` candles exist or the window has no volume.
    """
    _check_period(window)
    n = len(closes)
    if n < window:
        return None
    total_volume = sum(volumes[n - window :], _ZERO)
    if total_volume == 0:
        return None
    weighted = _ZERO
    for i in range(n - window, n):
        weighted += (highs[i] + lows[i] + closes[i]) / 3 * volumes[i]
    return weighted / total_volume


def volume_ratio(volumes: Sequence[Decimal], period: int) -> Decimal | None:
    """Newest volume divided by the mean of the ``period`` candles BEFORE it.

    The newest candle is excluded from the baseline so a spike cannot dilute its own reference.
    """
    _check_period(period)
    if len(volumes) < period + 1:
        return None
    baseline = sum(volumes[-period - 1 : -1], _ZERO) / period
    if baseline == 0:
        return None
    return volumes[-1] / baseline


def obv_flow_ratio(
    closes: Sequence[Decimal], volumes: Sequence[Decimal], period: int
) -> Decimal | None:
    """OBV change over the last ``period`` candles divided by the volume traded in them.

    Result is in [-1, 1] and, unlike raw OBV, does not depend on where the series started.
    A candle adds its volume if it closed above the previous close, subtracts it if below and
    adds nothing if unchanged.
    """
    _check_period(period)
    n = len(closes)
    if n < period + 1:
        return None
    net = _ZERO
    total = _ZERO
    for i in range(n - period, n):
        total += volumes[i]
        if closes[i] > closes[i - 1]:
            net += volumes[i]
        elif closes[i] < closes[i - 1]:
            net -= volumes[i]
    if total == 0:
        return None
    return net / total


def swing_pivot_indices(
    highs: Sequence[Decimal], lows: Sequence[Decimal], left: int, right: int
) -> tuple[list[int], list[int]]:
    """Indices of confirmed swing highs and swing lows.

    A pivot at index ``i`` needs ``left`` candles before it and ``right`` candles after it, so
    it is only returned once candle ``i + right`` exists: the pivot is KNOWN ``right`` candles
    after it formed, never earlier. Using it at ``i`` itself would be look-ahead.

    - swing high: ``high[i]`` is strictly above the ``left`` highs before it and at least as
      high as the ``right`` highs after it (so a flat top yields one pivot: its first candle).
    - swing low: mirror image with lows.
    """
    if left < 1 or right < 1:
        raise ValueError("left and right must be >= 1")
    n = len(highs)
    if len(lows) != n:
        raise ValueError("highs and lows must have the same length")
    pivot_highs: list[int] = []
    pivot_lows: list[int] = []
    for i in range(left, n - right):
        if highs[i] > max(highs[i - left : i]) and highs[i] >= max(highs[i + 1 : i + right + 1]):
            pivot_highs.append(i)
        if lows[i] < min(lows[i - left : i]) and lows[i] <= min(lows[i + 1 : i + right + 1]):
            pivot_lows.append(i)
    return pivot_highs, pivot_lows


def percentile_rank(window: Sequence[Decimal], value: Decimal) -> Decimal:
    """Percent (0, 100] of ``window`` values that are <= ``value``. ``window`` must contain it."""
    if not window:
        raise ValueError("window must not be empty")
    at_or_below = sum(1 for v in window if v <= value)
    return Decimal(at_or_below) * _HUNDRED / len(window)
