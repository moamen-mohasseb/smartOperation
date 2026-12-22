"""Service layer for SMART: money, custody, settlements, cancellation and audit rules.

Rules for this package (so each piece can be unit-tested without a web server):
  * no Flask imports (no request / session / abort / flash);
  * every function takes an open sqlite3 connection (``conn``) and explicit arguments;
  * failures are raised as the exceptions below; the route decides how to show them.
"""


class ServiceError(Exception):
    """Base class for business-rule failures."""


class ValidationError(ServiceError, ValueError):
    """Bad input or a rule violation the user can fix (shown as a message)."""


class NotFound(ServiceError):
    """The record the operation refers to does not exist."""


class Conflict(ServiceError):
    """The record is not in a state that allows the operation (e.g. already decided)."""
