"""Server-ledger trial counts for DSR / BH. Callers cannot understate ``m``."""

from __future__ import annotations


class InsufficientEvidenceError(Exception):
    """Raised when a caller asks to deflate Sharpe with fewer trials than the ledger."""

    code = "INSUFFICIENT_EVIDENCE"

    def __init__(self, message: str = "INSUFFICIENT_EVIDENCE") -> None:
        if "INSUFFICIENT_EVIDENCE" not in message:
            message = f"INSUFFICIENT_EVIDENCE: {message}"
        super().__init__(message)
        self.message = message


def enforce_ledger_m(requested: int | None, ledger_m: int | None) -> int:
    """Return the trial count used for DSR / BH.

    The ledger value is authoritative. An explicit request below the ledger is
    refused instead of being silently raised or used to inflate DSR. A request
    above the ledger is kept, because a larger ``m`` is the stricter penalty.
    """
    if ledger_m is None:
        if requested is None or isinstance(requested, bool) or int(requested) < 1:
            raise ValueError("trial_count_m must be positive")
        return int(requested)
    if isinstance(ledger_m, bool) or int(ledger_m) < 1:
        raise ValueError("ledger trial count must be positive")
    ledger = int(ledger_m)
    if requested is not None and int(requested) < ledger:
        raise InsufficientEvidenceError(
            f"INSUFFICIENT_EVIDENCE: trial_count_m={int(requested)} < ledger m={ledger}; refusing DSR"
        )
    if requested is None:
        return ledger
    return max(int(requested), ledger)
