# IBKR Activity Flex Query Setup

`ibkr-flex-accounting` expects a single **Activity Flex Query** (`type="AF"`) configured in IBKR Client Portal under **Performance & Reports → Flex Queries**.

## Required XML Sections

| Section | Purpose | Required |
|---|---|---|
| `OpenPositions` (`SUMMARY`) | Closing positions, mark prices, cost basis, accrued bond interest | Yes |
| `CashReport` (currency detail) | Native-currency starting/ending/settled cash | Yes |
| `EquitySummaryInBase` | Daily NAV components (`cash`, `stock`, `bonds`, `interestAccruals`, `dividendAccruals`, `total`) | Yes |
| `ConversionRates` | Closing FX rates to the account base currency | Yes |
| `StmtFunds` (`Currency` detail) | Native running cash ledger control | Recommended |
| `FxPositions` (`SUMMARY`) | Forex balances control | Recommended |
| `FxTransactions` (`TRANSACTION`) | Realized Forex P/L control | Optional |
| `ChangeInNAV` | Period NAV bridge, funding flows, broker TWR | Recommended |
| `InterestAccruals` | Native-currency interest accrual roll-forward | Recommended |
| `OpenDividendAccruals` | Open dividend accrual inventory | Recommended |
| `MTMPerformanceSummaryInBase` | Broker mark-to-market performance attribution | Recommended |
| `FIFOPerformanceSummaryInBase` | Realized and unrealized FIFO P/L | Optional |
| `SecuritiesInfo` | Contract metadata (ISIN, description, listing exchange) | Optional |
| `Trades`, `CashTransactions`, `CorporateActions`, `Transfers`, `ChangeInDividendAccruals` | Activity resolution and dividend/coupon receipt matching | Optional |

## Query Format Settings

- **Format**: XML
- **Date Format**: `yyyyMMdd`
- **Time Format**: `HHmmss`
- **Date/Time Separator**: `;` (semi-colon)
- **Include Canceled Trades**: Yes (required for accurate trade/cancellation resolution)

## Configuration (`ibkr-flex.yaml`)

```yaml
account: U1234567
query_id: "123456"
query_name: Portfolio Accounting
anchor: "2025-12-31"
# Optional:
# history_start: "2025-01-01"
# timezone: "America/New_York"
# base_currency: "USD"   # Omit to infer from EquitySummaryInBase
```

Environment variables `IBKR_FLEX_ACCOUNT`, `IBKR_FLEX_QUERY_ID`, `IBKR_FLEX_QUERY_NAME`, `IBKR_FLEX_BASE_CURRENCY`, and `IBKR_FLEX_TOKEN` override the YAML values at runtime.
