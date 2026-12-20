"""
Statements, realised-gains (tax) reports and data exports.

- ``statements.build_statement``  monthly / tax-year account statement that reconciles
- ``lots.fifo_gains``              generic FIFO realised gains (US short/long term view)
- ``lots.uk_gains``                HMRC share matching: same day, 30 days, Section 104
- ``exports.iter_export``          streamed CSV / JSON Lines of raw tables
- ``render``                       CSV and HTML for the above

Retention (pruning old snapshots and events) lives in ``storage/retention.py``.
Everything here is for information, not tax advice.
"""

from trading_ai.reporting.exports import KINDS as EXPORT_KINDS
from trading_ai.reporting.exports import iter_export
from trading_ai.reporting.fx import ConstantRate, FxError, IdentityRates, TableRates
from trading_ai.reporting.lots import GainLine, GainsReport, TaxFill, fifo_gains, uk_gains
from trading_ai.reporting.periods import Period, calendar_year, date_range, month, uk_tax_year
from trading_ai.reporting.statements import Statement, available_months, build_statement

__all__ = [
    "EXPORT_KINDS", "ConstantRate", "FxError", "GainLine", "GainsReport", "IdentityRates",
    "Period", "Statement", "TableRates", "TaxFill", "available_months", "build_statement",
    "calendar_year", "date_range", "fifo_gains", "iter_export", "month", "uk_gains", "uk_tax_year",
]
