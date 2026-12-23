"""Backward-compatible shim; implementation lives in smart.infrastructure.excel.cash_parser."""
from smart.infrastructure.excel.cash_parser import COLS, date_value, num, parse_details, parse_month, read_sheet

__all__ = ["COLS", "date_value", "num", "parse_details", "parse_month", "read_sheet"]
