"""The error that every tool raises when something did not work."""

import json
from typing import Any, Optional


class MA3Error(Exception):
    """
    Says what went wrong and what the caller has to know before trying again.

    code: short name for programs, for example "no_answer", "locked" or "changed"
    ran: whether something was changed on the console: "no", "yes" or "unknown"
    retry_safe: the same call can be repeated as it is
    result: what was done before it went wrong, for example the cues that were stored
    """

    def __init__(
        self,
        message: str,
        code: str = "error",
        ran: str = "no",
        retry_safe: bool = False,
        request_id: Optional[str] = None,
        change_id: Optional[str] = None,
        result: Any = None,
        warnings: Optional[list[str]] = None,
    ):
        super().__init__(message)
        self.message = message
        self.code = code
        self.ran = ran
        self.retry_safe = retry_safe
        self.request_id = request_id
        self.change_id = change_id
        self.result = result
        self.warnings = warnings or []

    def __str__(self) -> str:
        facts = [f"code: {self.code}", f"ran: {self.ran}"]
        if self.retry_safe:
            facts.append("retry_safe: yes")
        if self.request_id and self.ran != "no":
            facts.append(f"request_id: {self.request_id}")
        if self.change_id:
            facts.append(f"change_id: {self.change_id}")
        lines = [f"{self.message} [{', '.join(facts)}]", *(f"Warning: {warning}" for warning in self.warnings)]
        if self.result:
            lines.append("Done so far: " + json.dumps(self.result, ensure_ascii=False, separators=(",", ":")))
        return "\n".join(lines)
