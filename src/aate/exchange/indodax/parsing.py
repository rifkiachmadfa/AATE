"""Pure parsers: decoded Indodax public JSON -> domain models. No network, no clock.

Error policy (fail-closed):
- Wrong top-level shape (not an object/array, required container key missing) raises
  ``ExchangeProtocolError``: the response violates the documented contract.
- A missing field or invalid value inside a record raises ``DataValidationError``.
- For bulk responses (pairs, all tickers, summaries, price increments) a bad *record* is
  dropped into ``rejected`` with a reason instead of discarding the whole response. Absence from
  the result means the pair must be treated as NOT tradable.

JSON must be decoded with ``parse_float=Decimal`` (see ``public.py``) so no float reaches here.

Documentation notes (official Public-RestAPI.md, verified 2026-12-08):
- Time units differ per endpoint: server_time is in ms; ticker/summaries ``server_time``,
  trades ``date`` and candle ``Time`` are in seconds. Each parser checks the magnitude and
  rejects a value in the wrong unit.
- In /api/pairs, ``price_precision`` is the price TICK (e.g. 1000), not a digit count, and
  ``volume_precision`` is not reliable (BTC shows 0 although quantity_increment is 1e-8). Tick is
  cross-checked against /api/price_increments; digits are derived from the tick/increment.
- ``trade_min_base_currency`` is the minimum order value in IDR; ``trade_min_traded_currency``
  is the minimum coin amount.
"""

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, TypeVar

from pydantic import ValidationError

from aate.domain.base import DomainModel
from aate.domain.enums import Side
from aate.domain.errors import DataValidationError, ExchangeProtocolError
from aate.domain.market import Pair, PairRules
from aate.domain.marketdata import (
    Candle,
    OrderBook,
    OrderBookLevel,
    PairInfo,
    PairsSnapshot,
    PublicTrade,
    Rejection,
    Summaries,
    Ticker,
    TickersSnapshot,
    Timeframe,
)
from aate.domain.types import to_decimal
from aate.exchange.validation import (
    validate_candles,
    validate_order_book,
    validate_ticker,
    validate_trades,
)

TIMEFRAME_PARAM: dict[Timeframe, str] = {
    Timeframe.M1: "1",
    Timeframe.M15: "15",
    Timeframe.M30: "30",
    Timeframe.H1: "60",
    Timeframe.H4: "240",
    Timeframe.D1: "1D",
    Timeframe.D3: "3D",
    Timeframe.W1: "1W",
}

_SECONDS_RANGE = (10**9, 10**10)  # 2001-09 .. 2286
_MILLIS_RANGE = (10**12, 10**13)
_MAINTENANCE_FLAGS = ("is_maintenance", "is_market_suspended")

M = TypeVar("M", bound=DomainModel)


# ---------------------------------------------------------------- helpers


def _summarize(exc: ValidationError) -> str:
    return "; ".join(
        f"{'.'.join(str(p) for p in e['loc']) or '<root>'}: {e['msg']}"
        for e in exc.errors(include_url=False, include_context=False, include_input=False)
    )


def _build(model: type[M], ctx: str, **kwargs: Any) -> M:
    try:
        return model(**kwargs)
    except ValidationError as exc:
        raise DataValidationError(f"{ctx}: {_summarize(exc)}") from exc


def _mapping(value: Any, ctx: str) -> Mapping[str, Any]:
    if not isinstance(value, dict):
        raise ExchangeProtocolError(f"{ctx}: expected a JSON object, got {type(value).__name__}")
    return value


def _list(value: Any, ctx: str) -> list[Any]:
    if not isinstance(value, list):
        raise ExchangeProtocolError(f"{ctx}: expected a JSON array, got {type(value).__name__}")
    return value


def _field(record: Mapping[str, Any], key: str, ctx: str) -> Any:
    if key not in record or record[key] is None:
        raise DataValidationError(f"{ctx}: missing field {key!r}")
    return record[key]


def _record(value: Any, ctx: str) -> Mapping[str, Any]:
    if not isinstance(value, dict):
        raise DataValidationError(f"{ctx}: record is not an object")
    return value


def _dec(value: Any, ctx: str) -> Decimal:
    try:
        return to_decimal(value)
    except ValueError as exc:
        raise DataValidationError(f"{ctx}: {exc}") from exc


def _positive(value: Any, ctx: str) -> Decimal:
    result = _dec(value, ctx)
    if result <= 0:
        raise DataValidationError(f"{ctx}: must be positive, got {result}")
    return result


def _text(value: Any, ctx: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise DataValidationError(f"{ctx}: expected a non-empty string")
    return value.strip()


def _unix(value: Any, ctx: str, *, unit_range: tuple[int, int], divisor: int) -> datetime:
    number = _dec(value, ctx)
    if number != number.to_integral_value():
        raise DataValidationError(f"{ctx}: timestamp must be an integer, got {number}")
    whole = int(number)
    low, high = unit_range
    if not (low <= whole < high):
        raise DataValidationError(f"{ctx}: timestamp {whole} is outside the expected unit range")
    seconds, remainder = divmod(whole, divisor)
    base = datetime.fromtimestamp(seconds, UTC)
    return base + timedelta(milliseconds=remainder) if divisor == 1000 else base


def unix_seconds(value: Any, ctx: str) -> datetime:
    return _unix(value, ctx, unit_range=_SECONDS_RANGE, divisor=1)


def unix_millis(value: Any, ctx: str) -> datetime:
    return _unix(value, ctx, unit_range=_MILLIS_RANGE, divisor=1000)


def _pair_from_ticker_id(value: str, ctx: str) -> Pair:
    try:
        return Pair.parse(value)
    except DataValidationError as exc:
        raise DataValidationError(f"{ctx}: {exc}") from exc


def _pair_from_compact(value: str) -> Pair | None:
    """'btcidr' -> Pair(btc, idr). Non-IDR or malformed keys return None (out of scope)."""
    key = value.strip().lower()
    if not key.endswith("idr") or len(key) <= 3:
        return None
    try:
        return Pair(base=key[:-3], quote="idr")
    except ValueError:
        return None


def _digits(step: Decimal) -> int:
    exponent = step.normalize().as_tuple().exponent
    return max(0, -exponent) if isinstance(exponent, int) else 0


def _is_power_of_ten_at_most_one(step: Decimal) -> bool:
    tup = step.normalize().as_tuple()
    return tup.digits == (1,) and isinstance(tup.exponent, int) and tup.exponent <= 0


# ---------------------------------------------------------------- endpoints


def parse_server_time(data: Any) -> datetime:
    record = _mapping(data, "server_time")
    zone = _field(record, "timezone", "server_time")
    if not isinstance(zone, str) or zone.strip().upper() != "UTC":
        raise DataValidationError(f"server_time: unexpected timezone {zone!r}")
    return unix_millis(_field(record, "server_time", "server_time"), "server_time.server_time")


def parse_price_increments(data: Any) -> tuple[dict[Pair, Decimal], tuple[Rejection, ...]]:
    root = _mapping(data, "price_increments")
    increments = _mapping(root.get("increments"), "price_increments.increments")
    result: dict[Pair, Decimal] = {}
    rejected: list[Rejection] = []
    for key, raw in increments.items():
        try:
            pair = _pair_from_ticker_id(str(key), "price_increments")
            if not pair.is_idr:
                continue
            result[pair] = _positive(raw, f"price_increments[{key}]")
        except DataValidationError as exc:
            rejected.append(Rejection(key=str(key), reason=str(exc)))
    return result, tuple(rejected)


def _optional_fee(raw: Mapping[str, Any], key: str) -> Decimal | None:
    if raw.get(key) is None:
        return None
    try:
        value = to_decimal(raw[key])
    except ValueError:
        return None
    return value if value >= 0 else None


def _trading_enabled(raw: Mapping[str, Any], ctx: str) -> bool:
    enabled = True
    for flag in _MAINTENANCE_FLAGS:
        if flag not in raw:
            continue
        value = raw[flag]
        if isinstance(value, bool):
            flagged = value
        elif isinstance(value, int) and value in (0, 1):
            flagged = bool(value)
        else:
            raise DataValidationError(f"{ctx}: unexpected value for {flag}: {value!r}")
        if flagged:
            enabled = False
    return enabled


def _parse_pair_info(raw: Mapping[str, Any], increments: Mapping[Pair, Decimal]) -> PairInfo | None:
    quote = _text(_field(raw, "base_currency", "pair"), "pair.base_currency").lower()
    if quote != "idr":
        return None
    traded = _text(_field(raw, "traded_currency", "pair"), "pair.traded_currency").lower()
    pair = _pair_from_ticker_id(f"{traded}_{quote}", "pair")
    ctx = f"pair {pair}"

    exchange_id = _text(_field(raw, "id", ctx), f"{ctx}.id")
    symbol = _text(_field(raw, "symbol", ctx), f"{ctx}.symbol")
    ticker_id = _text(_field(raw, "ticker_id", ctx), f"{ctx}.ticker_id")
    if ticker_id.lower() != pair.id:
        raise DataValidationError(f"{ctx}: ticker_id {ticker_id!r} does not match currencies")
    if exchange_id.lower() != f"{pair.base}{pair.quote}":
        raise DataValidationError(f"{ctx}: id {exchange_id!r} does not match currencies")
    if symbol.upper() != exchange_id.upper():
        raise DataValidationError(f"{ctx}: symbol {symbol!r} does not match id")

    tick = _positive(_field(raw, "price_precision", ctx), f"{ctx}.price_precision")
    if "pricescale" in raw and _positive(raw["pricescale"], f"{ctx}.pricescale") != tick:
        raise DataValidationError(f"{ctx}: price_precision and pricescale disagree")
    published = increments.get(pair)
    if published is None:
        raise DataValidationError(f"{ctx}: no entry in price_increments")
    if published != tick:
        raise DataValidationError(
            f"{ctx}: tick {tick} from /api/pairs != {published} from /api/price_increments"
        )

    qty_step = _positive(_field(raw, "quantity_increment", ctx), f"{ctx}.quantity_increment")
    if not _is_power_of_ten_at_most_one(qty_step):
        raise DataValidationError(f"{ctx}: unsupported quantity_increment {qty_step}")

    rules = _build(
        PairRules,
        ctx,
        pair=pair,
        price_precision=_digits(tick),
        volume_precision=_digits(qty_step),
        price_increment=tick,
        min_order_base=_positive(
            _field(raw, "trade_min_traded_currency", ctx), f"{ctx}.trade_min_traded_currency"
        ),
        min_order_quote=_positive(
            _field(raw, "trade_min_base_currency", ctx), f"{ctx}.trade_min_base_currency"
        ),
    )
    return _build(
        PairInfo,
        ctx,
        rules=rules,
        exchange_id=exchange_id,
        symbol=symbol,
        ticker_id=ticker_id,
        trading_enabled=_trading_enabled(raw, ctx),
        reported_maker_fee_percent=_optional_fee(raw, "trade_fee_percent_maker"),
        reported_taker_fee_percent=_optional_fee(raw, "trade_fee_percent_taker"),
    )


def parse_pairs(data: Any, increments: Mapping[Pair, Decimal]) -> PairsSnapshot:
    entries = _list(data, "pairs")
    pairs: list[PairInfo] = []
    rejected: list[Rejection] = []
    seen: set[Pair] = set()
    for index, entry in enumerate(entries):
        raw = _mapping(entry, f"pairs[{index}]")
        key = str(raw.get("id", index))
        try:
            info = _parse_pair_info(raw, increments)
            if info is None:
                continue
            if info.pair in seen:
                raise DataValidationError(f"pair {info.pair}: duplicate entry")
            seen.add(info.pair)
            pairs.append(info)
        except DataValidationError as exc:
            rejected.append(Rejection(key=key, reason=str(exc)))
    return PairsSnapshot(pairs=tuple(pairs), rejected=tuple(rejected))


def parse_ticker_entry(raw: Any, pair: Pair) -> Ticker:
    ctx = f"ticker {pair}"
    record = _record(raw, ctx)
    ticker = _build(
        Ticker,
        ctx,
        pair=pair,
        high=_field(record, "high", ctx),
        low=_field(record, "low", ctx),
        last=_field(record, "last", ctx),
        bid=_field(record, "buy", ctx),
        ask=_field(record, "sell", ctx),
        volume_base=_field(record, f"vol_{pair.base}", ctx),
        volume_quote=_field(record, f"vol_{pair.quote}", ctx),
        server_time=unix_seconds(_field(record, "server_time", ctx), f"{ctx}.server_time"),
    )
    validate_ticker(ticker)
    return ticker


def parse_ticker(data: Any, pair: Pair) -> Ticker:
    root = _mapping(data, f"ticker {pair}")
    return parse_ticker_entry(_mapping(root.get("ticker"), f"ticker {pair}.ticker"), pair)


def _parse_ticker_map(tickers: Mapping[str, Any]) -> TickersSnapshot:
    parsed: list[Ticker] = []
    rejected: list[Rejection] = []
    for key, raw in tickers.items():
        try:
            pair = _pair_from_ticker_id(str(key), "ticker key")
            if not pair.is_idr:
                continue
            parsed.append(parse_ticker_entry(raw, pair))
        except DataValidationError as exc:
            rejected.append(Rejection(key=str(key), reason=str(exc)))
    return TickersSnapshot(tickers=tuple(parsed), rejected=tuple(rejected))


def parse_all_tickers(data: Any) -> TickersSnapshot:
    root = _mapping(data, "ticker_all")
    return _parse_ticker_map(_mapping(root.get("tickers"), "ticker_all.tickers"))


def _parse_price_map(
    data: Mapping[str, Any], name: str, rejected: list[Rejection]
) -> dict[str, Decimal]:
    result: dict[str, Decimal] = {}
    for key, raw in data.items():
        pair = _pair_from_compact(str(key))
        if pair is None:
            continue
        try:
            result[pair.id] = _positive(raw, f"{name}[{key}]")
        except DataValidationError as exc:
            rejected.append(Rejection(key=f"{name}:{key}", reason=str(exc)))
    return result


def parse_summaries(data: Any) -> Summaries:
    root = _mapping(data, "summaries")
    snapshot = _parse_ticker_map(_mapping(root.get("tickers"), "summaries.tickers"))
    extra: list[Rejection] = []
    prices_24h = _parse_price_map(
        _mapping(root.get("prices_24h"), "summaries.prices_24h"), "prices_24h", extra
    )
    prices_7d = _parse_price_map(
        _mapping(root.get("prices_7d"), "summaries.prices_7d"), "prices_7d", extra
    )
    merged = TickersSnapshot(tickers=snapshot.tickers, rejected=snapshot.rejected + tuple(extra))
    return Summaries(tickers=merged, prices_24h=prices_24h, prices_7d=prices_7d)


def parse_trades(data: Any, pair: Pair) -> tuple[PublicTrade, ...]:
    ctx = f"trades {pair}"
    trades: list[PublicTrade] = []
    for index, entry in enumerate(_list(data, ctx)):
        record = _record(entry, f"{ctx}[{index}]")
        side_raw = _text(_field(record, "type", ctx), f"{ctx}.type").lower()
        try:
            side = Side(side_raw)
        except ValueError as exc:
            raise DataValidationError(f"{ctx}: unknown trade type {side_raw!r}") from exc
        trade_id = str(_field(record, "tid", ctx)).strip()
        if not trade_id:
            raise DataValidationError(f"{ctx}: empty trade id")
        trades.append(
            _build(
                PublicTrade,
                ctx,
                pair=pair,
                trade_id=trade_id,
                time=unix_seconds(_field(record, "date", ctx), f"{ctx}.date"),
                price=_field(record, "price", ctx),
                amount=_field(record, "amount", ctx),
                side=side,
            )
        )
    validate_trades(trades)
    # Normalise to ascending chronological order (same-second ties broken by numeric id).
    trades.sort(key=lambda t: (t.time, int(t.trade_id) if t.trade_id.isdigit() else 0))
    return tuple(trades)


def _levels(value: Any, ctx: str) -> tuple[OrderBookLevel, ...]:
    levels: list[OrderBookLevel] = []
    for index, entry in enumerate(_list(value, ctx)):
        if not isinstance(entry, list) or len(entry) != 2:
            raise DataValidationError(f"{ctx}[{index}]: level must be [price, volume]")
        levels.append(_build(OrderBookLevel, f"{ctx}[{index}]", price=entry[0], volume=entry[1]))
    return tuple(levels)


def parse_order_book(data: Any, pair: Pair, fetched_at: datetime) -> OrderBook:
    ctx = f"depth {pair}"
    root = _mapping(data, ctx)
    for key in ("buy", "sell"):
        if key not in root:
            raise ExchangeProtocolError(f"{ctx}: missing {key!r} side")
    book = _build(
        OrderBook,
        ctx,
        pair=pair,
        bids=_levels(root["buy"], f"{ctx}.buy"),
        asks=_levels(root["sell"], f"{ctx}.sell"),
        fetched_at=fetched_at,
    )
    validate_order_book(book)
    return book


def parse_candles(data: Any, pair: Pair, timeframe: Timeframe) -> tuple[Candle, ...]:
    ctx = f"candles {pair} {timeframe}"
    candles: list[Candle] = []
    for index, entry in enumerate(_list(data, ctx)):
        record = _record(entry, f"{ctx}[{index}]")
        candles.append(
            _build(
                Candle,
                f"{ctx}[{index}]",
                pair=pair,
                timeframe=timeframe,
                open_time=unix_seconds(_field(record, "Time", ctx), f"{ctx}[{index}].Time"),
                open=_field(record, "Open", ctx),
                high=_field(record, "High", ctx),
                low=_field(record, "Low", ctx),
                close=_field(record, "Close", ctx),
                volume=_field(record, "Volume", ctx),
            )
        )
    validate_candles(candles, timeframe)
    return tuple(candles)
