# Changelog

## [0.2.6] - 2026-12-26

### Changed

- Parse large Flex statements faster by classifying contract rows and adjustments in a single pass. Rows keep their original order within each group.

### Upgrade

- Action required: none.
- Rollback: compatible with 0.2.5. The input and output formats are unchanged.

## [0.2.5] - 2026-12-26

### Changed

- Link the Flex XML quick start to Portfolio Overview for readers who want an Excel workbook and JSON report alongside their other holdings.

### Fixed

- Align the Python package’s `__version__` with the published version.

### Upgrade

- Action required: none.
- Rollback: compatible with 0.2.4. The parser and stored data formats are unchanged.

## [0.2.4] - 2026-12-23

### Fixed

- Check journal writability before issuing `SendRequest` so an unwritable state directory fails retryably without sending repeated requests with a refused token.

### Upgrade

- Action required: None.
- Rollback: Compatible with 0.2.3.

## [0.2.3] - 2026-12-22

### Changed

- `store.save()` writes JSON without indentation, which makes a year's store about 35% smaller. The content is unchanged.

### Fixed

- A token IBKR refuses (`1012`/`1015`) is probed once a day instead of hourly, and the refusal applies to every lane at once. Repeating a refused token led to IBKR's `1025` lockout, which then hid the real cause; the original cause is now kept. A replaced token is used immediately.
- A `1025` lockout pauses all lanes for two hours and keeps pending report references instead of losing them.
- Reports already in the archive are still read while the token is refused or locked out.

### Upgrade

- Action required: None.
- Rollback: Compatible with 0.2.2.

## [0.2.2] - 2026-12-22

### Fixed

- Bound `state["rejected"]` cooldowns to a SHA-256 prefix of the Flex token so rotating `IBKR_FLEX_TOKEN` immediately bypasses the 1-hour cooldown instead of replaying stale rejections.
- Kept non-retryable token errors (`1012`/`1015`) free of the misleading "Rejected Flex window awaits a fresh scheduled request" cooldown prefix, cleared `rejected` when `SendRequest` succeeds, and rejected `1012`/`1015` immediately during `GetStatement` instead of retrying for 24 hours.

### Upgrade

- Action required: None.
- Rollback: Compatible with 0.2.1.

## [0.2.1] - 2026-12-06

### Added

- Documented the `--archive` folder contract for integrating `ibkr-flex-accounting` with `accounts-library` (`accounts-library-oss`).

### Upgrade

- Action required: None.
- Rollback: Compatible with 0.2.0.

## [0.2.0] - 2026-12-03

### Added

- Expose validated gross base-currency `equity_summary_base` (`cash_long`, `cash_short`, `interest_accruals_long`, `interest_accruals_short`, `dividend_accruals`) from `EquitySummaryInBase` in `account.parse()` and `account.value()`, reconciled against `nav["cash"]` and `nav["interestAccruals"]` with strict sign checks.

### Upgrade

- Action required: None (`equity_summary_base` is optional and omitted from `revision()` when absent).
- Rollback: Compatible with 0.1.0 stores and consumers.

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
