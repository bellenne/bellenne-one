import ntpath
from pathlib import PureWindowsPath
from typing import Annotated, Literal
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PositiveInt,
    StringConstraints,
    field_validator,
    model_validator,
)


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


Positive = Annotated[float, Field(gt=0, strict=True)]
Code = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9_.-]{1,80}$")]
Order = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
Hash = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
Mode = Literal["production", "test"]
FileReason = Literal[
    "source_missing",
    "source_ambiguous",
    "source_corrupt",
    "source_conflict",
    "dimensions",
    "crop",
    "quality",
    "color_profile",
    "unsupported_file",
]


def component(value):
    reserved = (
        ntpath.isreserved(value) if hasattr(ntpath, "isreserved") else PureWindowsPath(value).is_reserved()
    )
    if (
        not value
        or value in {".", ".."}
        or value.endswith((".", " "))
        or any(ord(c) < 32 or c in '/\\:*?"<>|' for c in value)
        or reserved
    ):
        raise ValueError("Unsafe filename")
    return value


class Layout(Contract):
    query: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
    width: Positive
    height: Positive
    fit_all: bool = Field(False, strict=True)
    crop_position: Literal["auto", "center", "left", "right", "top", "bottom"] | None = None
    mirror: bool = Field(False, strict=True)
    panel_markup: bool = Field(False, strict=True)
    panel_width: Positive | None = None

    @model_validator(mode="after")
    def options(self):
        if not self.fit_all and self.crop_position is None:
            self.crop_position = "auto"
        if self.fit_all and self.crop_position is not None:
            raise ValueError("fit_all requires null crop_position")
        if self.panel_markup and "panel_width" not in self.model_fields_set:
            self.panel_width = 100.0
        if self.panel_markup != (self.panel_width is not None):
            raise ValueError("panel_width is required only with panel_markup")
        return self


class Spec(Contract):
    version: int = Field(strict=True, ge=1, le=1)
    request_id: UUID
    layouts: list[Layout] = Field(min_length=1)


class Route(Contract):
    enabled: bool = False
    input_status: PositiveInt
    in_progress: PositiveInt | None = None
    success: PositiveInt
    designer: PositiveInt
    manager: PositiveInt
    error: PositiveInt
    spec_field: PositiveInt
    trigger_field: PositiveInt | None = None

    @model_validator(mode="before")
    @classmethod
    def ignore_legacy_order_field(cls, data):
        # Older clients may still send the former selector when saving a route.
        if isinstance(data, dict) and "order_field" in data:
            data = data.copy()
            del data["order_field"]
        return data

    @model_validator(mode="after")
    def distinct(self):
        if self.trigger_field == self.spec_field:
            raise ValueError("Для флажка и ТЗ нужны разные поля")
        statuses = [self.input_status, self.success, self.designer, self.manager, self.error]
        if self.in_progress:
            statuses.append(self.in_progress)
        if len(set(statuses)) != len(statuses):
            raise ValueError("Для каждого этапа воронки нужен отдельный статус")
        return self


def roots_overlap(first: str, second: str) -> bool:
    left, right = PureWindowsPath(first), PureWindowsPath(second)
    return left.is_relative_to(right) or right.is_relative_to(left)


class Roots(Contract):
    source_root: str
    output_root: str

    @field_validator("source_root", "output_root")
    @classmethod
    def validate_unc(cls, value):
        path = PureWindowsPath(value)
        if (
            not path.drive.startswith("\\\\")
            or path.drive.startswith(("\\\\?", "\\\\."))
            or ".." in path.parts
        ):
            raise ValueError("UNC share required")
        for part in path.parts[1:]:
            component(part)
        return value


class Settings(Contract):
    test: Roots
    production: Roots
    lease_seconds: int = Field(90, ge=5, le=86400)
    retry_seconds: list[PositiveInt] = Field(default_factory=lambda: [60, 300, 900, 1800], max_length=20)
    polling_seconds: PositiveInt = 5
    heartbeat_seconds: PositiveInt = 15
    max_height_increase_cm: Positive = 150
    index_weekday: int = Field(6, ge=0, le=6)
    index_hour: int = Field(3, ge=0, le=23)
    timezone: str = "Europe/Moscow"
    disk_root: str = "amoCRM/Сделки"
    offline_seconds: PositiveInt = 300
    reminder_minutes: PositiveInt = 60
    stall_seconds: PositiveInt = 3600
    diagnostics: bool = False
    update_channel: Literal["stable", "preview"] = "stable"
    check_updates: bool = False

    @model_validator(mode="before")
    @classmethod
    def ignore_legacy_percent(cls, data):
        # A settings tab opened before the upgrade may submit both old defaults.
        if isinstance(data, dict) and "max_height_increase_percent" in data:
            data = data.copy()
            del data["max_height_increase_percent"]
            if data.get("max_height_increase_cm") == 110:
                del data["max_height_increase_cm"]
        return data

    @field_validator("disk_root")
    @classmethod
    def valid_root(cls, value):
        from apps.proof.app.yandex_disk import normalize_disk_root

        return normalize_disk_root(value)

    @model_validator(mode="after")
    def validate_settings(self):
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

        try:
            ZoneInfo(self.timezone)
        except ZoneInfoNotFoundError as exc:
            raise ValueError("Unknown timezone") from exc
        if self.index_hour not in (0, 1, 2, 3, 4, 5, 22, 23):
            raise ValueError("Indexing starts on a weekend night")
        if self.heartbeat_seconds >= self.lease_seconds:
            raise ValueError("heartbeat must be shorter than lease")
        for source in (self.test.source_root, self.production.source_root):
            for output in (self.test.output_root, self.production.output_root):
                if roots_overlap(source, output):
                    raise ValueError("Папки исходников и готовых заказов должны быть раздельными.")
        return self


class TestJob(Contract):
    order_number: Order
    spec: Spec
    search_only: bool = Field(False, strict=True)

    @model_validator(mode="after")
    def safe_order(self):
        component(self.order_number)
        return self


class Lease(Contract):
    generation: PositiveInt
    lease_token: str = Field(min_length=1, max_length=128)


class Progress(Lease):
    seq: int = Field(ge=0)
    stage: Code
    position: PositiveInt | None = None
    metrics: dict[Code, float] = Field(default_factory=dict)


class SearchHit(Contract):
    path: str = Field(min_length=1, max_length=32767)
    width: int = Field(ge=0)
    height: int = Field(ge=0)
    score: float = Field(ge=0, le=100)


class SearchRow(Contract):
    position: PositiveInt
    reason: FileReason | None = None
    method: Code
    candidates: list[SearchHit] = Field(max_length=10)

    @model_validator(mode="after")
    def selected(self):
        if self.reason is None and not self.candidates:
            raise ValueError("Selected candidate required")
        return self


class SearchReport(Lease):
    items: list[SearchRow] = Field(min_length=1)


class DiagnosticRow(SearchRow):
    metrics: dict[Code, float] = Field(default_factory=dict)


class Diagnostics(Lease):
    items: list[DiagnosticRow] = Field(min_length=1)


class Decision(Contract):
    position: PositiveInt
    reason: FileReason | None = None


class Plan(Lease):
    items: list[Decision] = Field(min_length=1)


class Result(Decision):
    number: PositiveInt | None = None
    files: dict[str, Hash] = Field(default_factory=dict)
    metrics: dict[Code, float] = Field(default_factory=dict)


class Complete(Lease):
    publication_id: UUID | None = None
    folder: PositiveInt | None = None
    items: list[Result] = Field(min_length=1)


class Failure(Lease):
    code: Code
    stage: Code
    retryable: bool = True
    write_state: Literal["unknown", "not_started", "published"] = "unknown"


class Reconcile(Contract):
    publication_id: UUID
    journal_state: Literal["verified_staging", "verified_published", "verified_absent", "uncertain"]


class Heartbeat(Contract):
    version: str = Field(max_length=80)
    fault: Literal["nas_unavailable", "storage", "index"] | None = None
    capabilities: list[Code] = Field(default_factory=list, max_length=64)
    job_id: PositiveInt | None = None
    lease: Lease | None = None
    acknowledged: list[PositiveInt] = Field(default_factory=list, max_length=100)

    @model_validator(mode="after")
    def paired(self):
        if (self.job_id is None) != (self.lease is None):
            raise ValueError("job_id and lease must be sent together")
        return self
