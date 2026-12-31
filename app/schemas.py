from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, Field, field_validator


def _replace_lone_surrogates(value: str) -> str:
    # JSON text can carry a lone surrogate ("\ud800" with no matching
    # low half) — json.loads accepts it, and a hand-edited history
    # file or a misbehaving speedtest server can produce one. It is
    # not encodable as UTF-8, so it used to 500 the status endpoint
    # (and the whole history list, for one bad record) when the
    # response body was encoded. Replace it like any other
    # unrepresentable character instead of failing the request.
    return re.sub(r"[\ud800-\udfff]", "�", value)


class SpeedTestResult(BaseModel):
    # Metrics are physical quantities: the service clamps its own
    # outputs, but a hand-edited history file can carry a negative
    # value, which used to load fine and display as "-5.00 Mbps".
    # Reject it here like the progress range above, so the bad record
    # is dropped on load instead of reaching the API. Infinity needs
    # its own guard: it satisfies ge=0, but it is not valid JSON, so
    # it would reach the browser as a bare Infinity token that
    # response.json() rejects. (NaN already fails ge=0.)
    download_mbps: float = Field(ge=0, allow_inf_nan=False)
    upload_mbps: float = Field(ge=0, allow_inf_nan=False)
    ping_ms: float = Field(ge=0, allow_inf_nan=False)
    server_name: str
    server_location: str

    @field_validator("server_name", "server_location", mode="after")
    @classmethod
    def _normalise_server_text(cls, value: str) -> str:
        # The service strips these and falls back to "Unknown", but a
        # hand-edited history file can carry a blank or padded value:
        # "   " is truthy, so the frontend's `|| "Unknown"` fallback
        # never fired and the result rendered as "   (   )". Trim it
        # here, where the API contract lives, like the metrics above.
        # Bound the length as the service does: a hand-edited history
        # file can carry a megabyte-long server name, which loaded
        # fine and was then served whole in every status/history
        # response (and re-saved, pushing the history file past its
        # load-time size cap). 200 characters is ample for a
        # sponsor/city/country.
        return _replace_lone_surrogates(value).strip()[:200].strip() or "Unknown"

    @field_validator("download_mbps", "upload_mbps", "ping_ms", mode="before")
    @classmethod
    def _reject_bool_metric(cls, value: object) -> object:
        # A bool is an int subclass, so pydantic happily coerced a
        # hand-edited history file's "download_mbps": true into
        # 1.0 Mbps (false into 0.0) — a fabricated measurement, the
        # same class of bad value as the negative/infinite ones
        # above. History loading already treats a bool progress as
        # unusable; metrics get the same treatment here so the bad
        # result is dropped on load instead of displayed.
        if isinstance(value, bool):
            raise ValueError("metric must be a number, not a bool")
        return value


class SpeedTestStartResponse(BaseModel):
    test_id: str
    status: Literal["started"]


class SpeedTestStatus(BaseModel):
    test_id: str
    status: Literal["pending", "running", "completed", "failed", "cancelled"]
    # Progress is a percentage: the producers clamp it, but the schema
    # is the API's contract — an out-of-range value must fail
    # validation here instead of reaching a client as "150%".
    progress: int = Field(ge=0, le=100)
    result: SpeedTestResult | None = None
    error: str | None = None
    # UTC ISO 8601 timestamps: when the test was started, and when it
    # reached a terminal state (completed, failed, or cancelled). The
    # history endpoint used to return records with no time on them at
    # all, so a past result could not be told apart from another run
    # of the same test.
    started_at: str | None = None
    finished_at: str | None = None

    @field_validator("error", mode="after")
    @classmethod
    def _normalise_error(cls, value: str | None) -> str | None:
        # Same blank-text trap as the server fields above: a hand-edited
        # history file can carry error="   ", which is truthy, so the
        # frontend's `data.error || "Speed test failed."` fallback never
        # fired and a failed test showed an empty error box. Trim it
        # here, where the API contract lives; blank means no error text.
        if value is None:
            return None
        # Bound the length like the server fields above: a
        # hand-edited history file (or a library exception carrying a
        # whole HTML error page) can make the error text arbitrarily
        # long, and it is served whole in every status/history
        # response. 500 characters keeps any real message intact.
        return _replace_lone_surrogates(value).strip()[:500].strip() or None

    @field_validator("test_id", "started_at", "finished_at", mode="after")
    @classmethod
    def _clean_id_and_timestamps(cls, value: str | None) -> str | None:
        # Same lone-surrogate trap as the error text above: a
        # hand-edited history file can carry one in the id or a
        # timestamp, and either 500d the whole history response.
        if value is None:
            return None
        return _replace_lone_surrogates(value)

    @field_validator("progress", mode="before")
    @classmethod
    def _reject_bool_progress(cls, value: object) -> object:
        # Same bool-is-an-int trap as the metrics above: progress=true
        # coerced to 1% instead of failing validation. History loading
        # already sanitises it to 0 before it reaches the schema; the
        # schema itself must not bless it either.
        if isinstance(value, bool):
            raise ValueError("progress must be a percentage, not a bool")
        return value
