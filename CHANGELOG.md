# Changelog

## [0.1.0] - 2026-11-29

### Added

- Initial standalone release of `ibkr-flex-accounting`:
  - Flex Web Service v3 HTTP client with SSRF-safe `GetStatement` URL validation, redirect blocking, XXE rejection, and durable per-lane request journals (`reporting`).
  - Strict `Decimal` NAV, Cash Report, Open Positions, Accruals, Conversion Rates, Statement of Funds, Forex Balances, `ChangeInNAV`, and MTM/FIFO performance reconciliation (`account`, `controls`, `performance`).
  - Automatic or explicit multi-base-currency support (`base_currency=None` infers from `EquitySummaryInBase`; explicit codes enforce strict currency matching).
  - Multi-lane resumable collector (`daily`, `period`, `performance_history`, `history`), window compaction, safe superseded-period pruning, and cross-account dividend/coupon `income_facts` (`store`).
  - `ibkr-flex` CLI (`bootstrap`, `collect`, `inspect`, `prune`).

### Upgrade

- Action required: None (initial release).
- Rollback: Not applicable.
