from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from functools import cached_property
from pathlib import Path
import re
import subprocess
import sys

from tqdm import tqdm

from .beancount_format import (
    BasePosting,
    BaseTransactionDraft,
    format_decimal,
    format_tags_links,
)
from .config import FundConfig
from .discounts import DiscountAmount
from .export_base import BaseTransactionExporter
from .ledger import ReviewRow


PRICE_DIRECTIVE_RE = re.compile(
    r"^\s*(\d{4}-\d{2}-\d{2})\s+price\s+(\S+)\s+([+-]?[0-9.]+)\s+([A-Z][A-Z0-9_]*)"
)
MONEY_QUANTUM = Decimal("0.01")


@dataclass(frozen=True)
class InvestmentCommodity:
    symbol: str
    name: str
    asset_class: str
    price_source: str = ""
    settlement_days: int | None = None
    buy_commission_percent: Decimal | None = None

    def settlement_text(self) -> str:
        return " ".join([self.name, self.symbol, self.asset_class, self.price_source])

    @property
    def has_buy_commission_rule(self) -> bool:
        return (
            self.buy_commission_percent is not None
            and self.buy_commission_percent != 0
        )


@dataclass(frozen=True)
class FundTrade:
    row: ReviewRow
    commodity: InvestmentCommodity
    side: str

    @classmethod
    def from_row(
        cls,
        row: ReviewRow,
        commodities: list[InvestmentCommodity],
        fund_config: FundConfig,
    ) -> "FundTrade | None":
        text = " ".join([row.payee, row.narration])
        matches: dict[str, FundTrade] = {}
        for commodity in commodities:
            names = [commodity.name] + [
                alias.name
                for alias in fund_config.name_aliases
                if alias.commodity == commodity.symbol
                and (not alias.source or alias.source == row.source)
            ]
            for name in names:
                if not name or name not in text:
                    continue
                for side, marker in (("buy", "买入"), ("sell", "卖出")):
                    if f"{name}-{marker}" in row.narration:
                        matches[commodity.symbol] = cls(row, commodity, side)
        if len(matches) > 1:
            raise ValueError(
                f"ambiguous investment commodity{row.context()}: {', '.join(matches)}"
            )
        return next(iter(matches.values()), None)

    @property
    def narration(self) -> str:
        marker = "买入" if self.side == "buy" else "卖出"
        return f"{self.commodity.name}-{marker}"

    def price_date(self, fund_config: FundConfig) -> date:
        if self.row.investment_price_date:
            return date.fromisoformat(self.row.investment_price_date)
        row_time = datetime.fromisoformat(self.row.time)
        if self.side == "buy":
            trade_date = row_time.date()
            if row_time.time() >= time(15, 0):
                return next_business_day(trade_date)
            return business_day_on_or_after(trade_date)
        settlement_anchor = previous_business_day_on_or_before(row_time.date())
        if row_time.time() < time(15, 0):
            settlement_anchor = previous_business_day(settlement_anchor)
        settlement_days = self.commodity.settlement_days
        if settlement_days is None:
            settlement_days = fund_config.settlement_days_for_text(
                self.commodity.settlement_text()
            )
        return subtract_business_days(settlement_anchor, settlement_days)

    @property
    def has_manual_commission_amount(self) -> bool:
        return bool(self.row.commission_amount.strip())

    @property
    def manual_commission_overrides_rule(self) -> bool:
        return (
            self.side == "buy"
            and self.commodity.has_buy_commission_rule
            and self.has_manual_commission_amount
        )

    @property
    def requires_commission_account(self) -> bool:
        return (
            self.has_manual_commission_amount
            or (
                self.side == "buy"
                and self.commodity.has_buy_commission_rule
            )
        )


@dataclass(frozen=True)
class Price:
    amount: Decimal
    currency: str

    @classmethod
    def from_text(cls, amount: str, currency: str) -> "Price":
        return cls(Decimal(amount), currency)

    def format(self) -> str:
        return f"{format_decimal(self.amount)} {self.currency}"

    def __str__(self) -> str:
        return self.format()


@dataclass(frozen=True)
class InvestmentCommoditySource:
    path: str | Path

    @cached_property
    def items(self) -> list[InvestmentCommodity]:
        return self.parse_text(Path(self.path).read_text(encoding="utf-8"))

    @staticmethod
    def parse_text(text: str) -> list[InvestmentCommodity]:
        commodities: list[InvestmentCommodity] = []
        current_symbol = ""
        metadata: dict[str, str] = {}
        commodity_re = re.compile(r"^\d{4}-\d{2}-\d{2}\s+commodity\s+(\S+)")
        meta_re = re.compile(r'^\s+([A-Za-z0-9_-]+):\s+"(.*)"\s*$')

        def metadata_int(key: str) -> int | None:
            value = metadata.get(key)
            if value is None or not value.strip():
                return None
            return int(value.strip())

        def metadata_decimal(key: str) -> Decimal | None:
            value = metadata.get(key)
            if value is None or not value.strip():
                return None
            try:
                parsed = Decimal(value.strip())
            except InvalidOperation as exc:
                raise ValueError(
                    f"invalid decimal commodity metadata {key}: {value}"
                ) from exc
            if parsed < 0:
                raise ValueError(
                    f"{key} commodity metadata must be non-negative: {value}"
                )
            return parsed

        def flush() -> None:
            nonlocal current_symbol, metadata
            if current_symbol and metadata.get("name"):
                commodities.append(
                    InvestmentCommodity(
                        symbol=current_symbol,
                        name=metadata.get("name", ""),
                        asset_class=metadata.get("asset-class", "").strip(),
                        price_source=metadata.get("price", ""),
                        settlement_days=metadata_int("settlement-days"),
                        buy_commission_percent=metadata_decimal(
                            "buy-commission-percent"
                        ),
                    )
                )
            current_symbol = ""
            metadata = {}

        for line in text.splitlines():
            commodity_match = commodity_re.match(line)
            if commodity_match:
                flush()
                current_symbol = commodity_match.group(1)
                continue
            meta_match = meta_re.match(line)
            if meta_match and current_symbol:
                metadata[meta_match.group(1)] = meta_match.group(2)
        flush()
        return commodities


@dataclass(frozen=True)
class InvestmentPriceSource:
    path: str | Path = ""
    inline_text: str | None = None

    @classmethod
    def from_path(cls, path: str | Path) -> "InvestmentPriceSource":
        return cls(path=path)

    @classmethod
    def from_text(cls, text: str) -> "InvestmentPriceSource":
        return cls(inline_text=text)

    @cached_property
    def text(self) -> str:
        if self.inline_text is not None:
            return self.inline_text
        target = Path(self.path)
        if not target.exists():
            return ""
        return target.read_text(encoding="utf-8")

    @cached_property
    def existing_directives(self) -> str:
        return self.extract_directives(self.text)

    @cached_property
    def existing_prices(self) -> dict[tuple[str, str], Price]:
        return self.parse_text(self.text)

    def merged_with(self, fetched_prices: str) -> str:
        return self.merge_directives(self.existing_directives, fetched_prices)

    @staticmethod
    def parse_text(text: str) -> dict[tuple[str, str], Price]:
        prices: dict[tuple[str, str], Price] = {}
        for line in text.splitlines():
            match = PRICE_DIRECTIVE_RE.match(line)
            if not match:
                continue
            date_text, symbol, amount, currency = match.groups()
            prices[(date_text, symbol)] = Price.from_text(amount, currency)
        return prices

    @staticmethod
    def extract_directives(text: str) -> str:
        lines = [line for line in text.splitlines() if PRICE_DIRECTIVE_RE.match(line)]
        return "\n".join(lines).rstrip() + "\n" if lines else ""

    @staticmethod
    def merge_directives(*texts: str) -> str:
        keyed_lines: dict[tuple[str, str, str], str] = {}
        for text in texts:
            for line in text.splitlines():
                match = PRICE_DIRECTIVE_RE.match(line)
                if not match:
                    continue
                date_text, symbol, _amount, currency = match.groups()
                keyed_lines[(date_text, symbol, currency)] = line
        lines = [keyed_lines[key] for key in sorted(keyed_lines)]
        return "\n".join(lines).rstrip() + "\n" if lines else ""


@dataclass(frozen=True)
class InvestmentPosting(BasePosting):
    cost: str = ""

    @classmethod
    def amount_posting(
        cls,
        account: str,
        amount: Decimal,
        currency: str,
        flagged: bool = False,
    ) -> "InvestmentPosting":
        return cls(account, format_decimal(amount), currency, flagged=flagged)

    @classmethod
    def units_with_cost(
        cls,
        account: str,
        units: str,
        commodity: str,
        price: Price,
    ) -> "InvestmentPosting":
        return cls(
            account,
            units,
            commodity,
            cost=f"{{{price}}}",
        )

    @classmethod
    def units_empty_cost(
        cls,
        account: str,
        units: str,
        commodity: str,
    ) -> "InvestmentPosting":
        return cls(account, units, commodity, cost="{}")

    @classmethod
    def balancing(cls, account: str) -> "InvestmentPosting":
        return cls(account)

    def format_suffix(self, line: str) -> str:
        if self.cost:
            line += f" {self.cost}"
        return line


@dataclass(frozen=True)
class InvestmentTransactionDraft(BaseTransactionDraft[InvestmentPosting]):
    pass


@dataclass(frozen=True)
class InvestmentExporter(
    BaseTransactionExporter[FundTrade, InvestmentTransactionDraft]
):
    rows: tuple[ReviewRow, ...]
    commodity_source: InvestmentCommoditySource
    price_source: InvestmentPriceSource
    fund_config: FundConfig
    fetch_prices: bool = False
    bean_price_command: str = "bean-price"

    @cached_property
    def trades(self) -> list[FundTrade]:
        trades: list[FundTrade] = []
        unmatched_rows: list[ReviewRow] = []
        symbols = {item.symbol for item in self.commodity_source.items}
        aliases: dict[tuple[str, str], str] = {}
        for alias in self.fund_config.name_aliases:
            if alias.commodity not in symbols:
                raise ValueError(f"unknown commodity {alias.commodity!r} in funds.name_aliases")
            if not alias.name.strip():
                raise ValueError("empty name in funds.name_aliases")
            if any(
                item.name == alias.name and item.symbol != alias.commodity
                for item in self.commodity_source.items
            ):
                raise ValueError(
                    f"fund alias {alias.name!r} conflicts with a commodity name"
                )
            key = (alias.source, alias.name)
            if any(
                name == alias.name
                and (not source or not alias.source or source == alias.source)
                and symbol != alias.commodity
                for (source, name), symbol in aliases.items()
            ):
                raise ValueError(f"conflicting funds.name_aliases for {key!r}")
            aliases[key] = alias.commodity
        for row in self.rows:
            if row.action != "invest":
                continue
            trade = FundTrade.from_row(row, self.commodity_source.items, self.fund_config)
            if trade is None:
                unmatched_rows.append(row)
                continue
            trades.append(trade)
        if unmatched_rows:
            raise ValueError(self.unmatched_commodity_error(unmatched_rows))
        return trades

    def unmatched_commodity_error(self, rows: list[ReviewRow]) -> str:
        details = "\n".join(
            f"- {row.uid or row.source_id or row.time}: "
            f"{row.time} {row.payee} {row.narration}"
            for row in rows
        )
        return (
            "investment row does not match any commodity in "
            f"{self.commodity_source.path}. Add a commodity with matching name "
            "metadata, or change action to skip in review.csv:\n"
            f"{details}"
        )

    @property
    def transaction_items(self) -> list[FundTrade]:
        return self.trades

    @cached_property
    def missing_dates(self) -> list[date]:
        required_symbols_by_date: dict[date, set[str]] = {}
        for trade in self.trades:
            if trade.row.investment_price:
                continue
            price_date = self.price_date_for(trade)
            required_symbols_by_date.setdefault(price_date, set()).add(
                trade.commodity.symbol
            )
        return sorted(
            price_date
            for price_date, symbols in required_symbols_by_date.items()
            if any(
                (price_date.isoformat(), symbol) not in self.price_source.existing_prices
                for symbol in symbols
            )
        )

    @cached_property
    def price_dates_by_uid(self) -> dict[str, date]:
        return {
            trade.row.uid: trade.price_date(self.fund_config)
            for trade in self.trades
            if trade.row.uid
        }

    def price_date_for(self, trade: FundTrade) -> date:
        if trade.row.uid:
            return self.price_dates_by_uid[trade.row.uid]
        return trade.price_date(self.fund_config)

    @cached_property
    def fetched_prices(self) -> str:
        if not self.fetch_prices or not self.missing_dates:
            return ""
        return fetch_price_directives(
            self.commodity_source.path,
            self.missing_dates,
            bean_price_command=self.bean_price_command,
        )

    @cached_property
    def price_table(self) -> dict[tuple[str, str], Price]:
        return InvestmentPriceSource.parse_text(
            "\n".join(
                part for part in [self.price_source.text, self.fetched_prices] if part
            )
        )

    def build_transaction_draft(self, trade: FundTrade) -> InvestmentTransactionDraft:
        row = trade.row
        price_date = self.price_date_for(trade).isoformat()
        metadata = [
            ("source", row.source),
            ("import_id", row.uid),
            ("price_date", price_date),
        ]
        if row.get("notes"):
            metadata.append(("note", row["notes"]))
        if trade.manual_commission_overrides_rule:
            print(
                "warning: manual commission_amount overrides "
                f"buy-commission-percent for row {row.uid or row.source_id}",
                file=sys.stderr,
            )
        postings = FundTradePostings(
            trade,
            self.fund_config,
            self.price_table,
            price_date,
        ).build()
        return InvestmentTransactionDraft(
            date=row.posting_date,
            payee=row.payee,
            narration=trade.narration,
            metadata=metadata,
            postings=postings,
            tags_links=format_tags_links(row.get("tags", ""), row.get("links", "")),
        )

    def render_prices(self) -> str:
        return self.fetched_prices.rstrip() + "\n" if self.fetched_prices.strip() else ""

    def required_accounts(self) -> set[str]:
        accounts: set[str] = set()
        for trade in self.trades:
            row = trade.row
            account = self.fund_config.account_for_asset_class(
                row.source, trade.commodity.asset_class
            )
            accounts.add(account)
            accounts.add(row.source_account)
            if trade.side == "sell":
                accounts.add(
                    self.fund_config.income_account_for_asset_class(
                        row.source,
                        trade.commodity.asset_class
                    )
                )
            if trade.requires_commission_account:
                accounts.add(row.commission_account or self.fund_config.commission_account)
            if DiscountAmount.parse(row.discount_amount).amount:
                accounts.add(
                    row.discount_account or self.fund_config.discount_income_account
                )
        return {account for account in accounts if account}


def fetch_price_directives(
    commodities_path: str | Path,
    price_dates: list[date],
    bean_price_command: str = "bean-price",
) -> str:
    chunks: list[str] = []
    with tqdm(
        price_dates,
        desc="fetching fund prices",
        unit="date",
        file=sys.stderr,
        dynamic_ncols=True,
    ) as progress:
        for price_date in progress:
            progress.set_postfix_str(price_date.isoformat())
            result = subprocess.run(
                [
                    bean_price_command,
                    "-i",
                    "-c",
                    "-d",
                    price_date.isoformat(),
                    str(commodities_path),
                ],
                check=False,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            if result.returncode != 0:
                if result.stdout.strip():
                    chunks.append(result.stdout.strip())
                    tqdm.write(
                        f"warning: bean-price returned {result.returncode} for {price_date}; "
                        f"using partial output: {_summarize_stderr(result.stderr)}",
                        file=sys.stderr,
                    )
                    continue
                tqdm.write(
                    f"warning: bean-price failed for {price_date}: "
                    f"{_summarize_stderr(result.stderr)}",
                    file=sys.stderr,
                )
                continue
            chunks.append(result.stdout.strip())
    return "\n".join(chunk for chunk in chunks if chunk)


def _summarize_stderr(stderr: str) -> str:
    lines = [line.strip() for line in stderr.splitlines() if line.strip()]
    if not lines:
        return "no error output"
    preferred_patterns = (
        "Invalid reference",
        "requests.exceptions.",
        "PermissionError",
        "ProxyError",
        "SSLError",
    )
    for pattern in preferred_patterns:
        for line in lines:
            if pattern in line:
                return _truncate(line)
    return _truncate(lines[-1])


def _truncate(text: str, limit: int = 240) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 3] + "..."


def price_date_for_trade(trade: FundTrade, fund_config: FundConfig) -> date:
    return trade.price_date(fund_config)


@dataclass(frozen=True)
class FundTradePostings:
    trade: FundTrade
    fund_config: FundConfig
    prices: dict[tuple[str, str], Price]
    price_date: str

    def build(self) -> list[InvestmentPosting]:
        postings: list[InvestmentPosting] = []
        if self.trade.side == "buy":
            postings.extend(self.buy_postings())
        else:
            postings.extend(self.sell_postings())
        return postings

    def buy_postings(self) -> list[InvestmentPosting]:
        postings: list[InvestmentPosting] = []
        if self.price:
            postings.append(
                InvestmentPosting.units_with_cost(
                    self.account,
                    self.units(self.price),
                    self.trade.commodity.symbol,
                    self.price,
                )
            )
        else:
            postings.append(
                InvestmentPosting.amount_posting(
                    self.account,
                    self.trade_amount,
                    self.currency,
                    flagged=True,
                )
            )
        postings.extend(self.fee_postings)
        postings.append(
            InvestmentPosting.amount_posting(
                self.row.source_account,
                -self.amount,
                self.currency,
            )
        )
        return postings

    def sell_postings(self) -> list[InvestmentPosting]:
        postings: list[InvestmentPosting] = []
        if self.price:
            postings.append(
                InvestmentPosting.units_empty_cost(
                    self.account,
                    f"-{self.units(self.price)}",
                    self.trade.commodity.symbol,
                )
            )
        else:
            postings.append(
                InvestmentPosting.amount_posting(
                    self.account,
                    -self.trade_amount,
                    self.currency,
                    flagged=True,
                )
            )
        postings.append(
            InvestmentPosting.amount_posting(
                self.row.source_account,
                self.amount,
                self.currency,
            )
        )
        postings.extend(self.fee_postings)
        postings.append(
            InvestmentPosting.balancing(
                self.fund_config.income_account_for_asset_class(
                    self.row.source,
                    self.trade.commodity.asset_class
                )
            )
        )
        return postings

    @cached_property
    def fee_postings(self) -> tuple[InvestmentPosting, ...]:
        postings: list[InvestmentPosting] = []
        if self.commission_amount:
            postings.append(
                InvestmentPosting.amount_posting(
                    self.commission_account,
                    self.commission_amount,
                    self.currency,
                )
            )
        discount_amount = self.discount.amount
        if discount_amount:
            if self.discount.is_cashback:
                postings.append(
                    InvestmentPosting.amount_posting(
                        self.row.source_account,
                        discount_amount,
                        self.currency,
                    )
                )
            postings.append(
                InvestmentPosting.amount_posting(
                    self.discount_account,
                    -discount_amount,
                    self.currency,
                )
            )
        return tuple(postings)

    @property
    def row(self) -> ReviewRow:
        return self.trade.row

    @cached_property
    def amount(self) -> Decimal:
        return self.row.decimal_field("amount")

    @cached_property
    def price(self) -> Price | None:
        if self.row.investment_price:
            return Price(self.row.decimal_field("investment_price"), "CNY")
        return self.prices.get((self.price_date, self.trade.commodity.symbol))

    @cached_property
    def account(self) -> str:
        return self.fund_config.account_for_asset_class(
            self.row.source, self.trade.commodity.asset_class
        )

    @property
    def currency(self) -> str:
        return self.row.currency or "CNY"

    @cached_property
    def discount(self) -> DiscountAmount:
        return DiscountAmount.parse(self.row.discount_amount)

    @cached_property
    def discount_account(self) -> str:
        return self.row.discount_account or self.fund_config.discount_income_account

    @cached_property
    def commission_amount(self) -> Decimal:
        if self.trade.has_manual_commission_amount:
            return self.row.nonnegative_decimal_field("commission_amount", "0")
        if self.trade.side != "buy" or not self.trade.commodity.has_buy_commission_rule:
            return Decimal("0")
        percent = self.trade.commodity.buy_commission_percent
        if percent is None:
            return Decimal("0")
        return (
            self.buy_commission_base * percent / (Decimal("100") + percent)
        ).quantize(MONEY_QUANTUM, rounding=ROUND_HALF_UP)

    @cached_property
    def buy_commission_base(self) -> Decimal:
        return self.amount + self.discount.fee_deduction

    @cached_property
    def commission_account(self) -> str:
        return self.row.commission_account or self.fund_config.commission_account

    @cached_property
    def net_fee(self) -> Decimal:
        return self.commission_amount - self.discount.fee_deduction

    @cached_property
    def trade_amount(self) -> Decimal:
        if self.trade.side == "buy":
            return self.amount - self.net_fee
        return self.amount + self.net_fee

    def units(self, price: Price) -> str:
        if self.row.investment_units:
            return self.row.investment_units
        quantum = Decimal(1).scaleb(-self.fund_config.share_precision)
        return str(
            (self.trade_amount / price.amount).quantize(
                quantum,
                rounding=ROUND_HALF_UP,
            )
        )


def business_day_on_or_after(value: date) -> date:
    current = value
    while current.weekday() >= 5:
        current += timedelta(days=1)
    return current


def next_business_day(value: date) -> date:
    return business_day_on_or_after(value + timedelta(days=1))


def previous_business_day_on_or_before(value: date) -> date:
    current = value
    while current.weekday() >= 5:
        current -= timedelta(days=1)
    return current


def previous_business_day(value: date) -> date:
    current = value - timedelta(days=1)
    while current.weekday() >= 5:
        current -= timedelta(days=1)
    return current


def subtract_business_days(value: date, days: int) -> date:
    current = value
    for _ in range(days):
        current = previous_business_day(current)
    return current
