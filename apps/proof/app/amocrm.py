from __future__ import annotations

import json
import math
import re
from datetime import datetime
from typing import Any, BinaryIO, Literal
from urllib.parse import urlencode, urlsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .yandex_disk import YANDEX_DEALS_ROOT

MappingTarget = Literal[
    "source_path",
    "layout_number",
    "layout_numbers",
    "order_number",
    "public_id",
    "trigger_flag",
    "designer_name",
    "proof_variant",
    "brightness_direction",
    "brightness_percent",
]
DeliveryMode = Literal["amocrm_attachment", "yandex_disk_note", "webhook"]
AMOCRM_HOST_SUFFIXES = (".amocrm.ru", ".amocrm.com", ".kommo.com")


class AmoFieldMapping(BaseModel):
    model_config = ConfigDict(extra="forbid")
    target: MappingTarget
    field_id: int = Field(gt=0)


class AmoPipelineStatuses(BaseModel):
    model_config = ConfigDict(extra="forbid")
    pipeline_id: int = Field(gt=0)
    queued_status_id: int = Field(gt=0)
    completed_status_id: int = Field(gt=0)
    failed_status_id: int | None = Field(default=None, gt=0)


class AmoIntegrationConfiguration(BaseModel):
    model_config = ConfigDict(extra="ignore")
    api_base_url: str = ""
    api_timeout_seconds: float | None = Field(default=None, gt=0, le=120)
    queued_status_id: int | None = Field(default=None, gt=0)
    completed_status_id: int | None = Field(default=None, gt=0)
    failed_status_id: int | None = Field(default=None, gt=0)
    pipeline_statuses: list[AmoPipelineStatuses] = Field(default_factory=list)
    delivery_mode: DeliveryMode = "yandex_disk_note"
    mappings: list[AmoFieldMapping] = Field(default_factory=list, max_length=8)
    clear_field_ids: list[int] = Field(default_factory=list, max_length=7)
    fields_cache: list[dict[str, Any]] = Field(default_factory=list)
    statuses_cache: list[dict[str, Any]] = Field(default_factory=list)
    account_id: int | None = Field(default=None, gt=0)
    account_name: str = Field(default="", max_length=255)
    connected_at: str = Field(default="", max_length=64)
    yandex_disk_root: str = Field(default=YANDEX_DEALS_ROOT, max_length=1000)
    proof_data_field_code: str = Field(default="BELLENNE_PROOF_DATA", min_length=1, max_length=255)

    @field_validator("api_base_url")
    @classmethod
    def safe_base_url(cls, value: str) -> str:
        value = value.strip().rstrip("/")
        if not value:
            return ""
        parsed = urlsplit(value)
        hostname = (parsed.hostname or "").casefold()
        if (
            parsed.scheme != "https"
            or not hostname.endswith(AMOCRM_HOST_SUFFIXES)
            or parsed.username
            or parsed.password
            or parsed.path not in {"", "/"}
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("Укажите HTTPS-адрес аккаунта amoCRM или Kommo без пути.")
        return value

    @field_validator("yandex_disk_root")
    @classmethod
    def fixed_yandex_disk_root(cls, _value: str) -> str:
        return YANDEX_DEALS_ROOT

    @field_validator("proof_data_field_code")
    @classmethod
    def valid_proof_data_field_code(cls, value: str) -> str:
        normalized = value.strip()
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,254}", normalized):
            raise ValueError("Код поля BellenneProof содержит недопустимые символы.")
        return normalized

    @model_validator(mode="after")
    def unique_targets(self):
        # Normalize configurations produced by intermediate builds without
        # forcing the production integration to be configured again.
        if not any(mapping.target == "trigger_flag" for mapping in self.mappings):
            legacy = [
                mapping
                for mapping in self.mappings
                if mapping.target in {"order_number", "public_id"}
            ]
            if len(legacy) == 1:
                legacy[0].target = "trigger_flag"
        for mapping in self.mappings:
            if mapping.target == "layout_number":
                mapping.target = "layout_numbers"
        targets = [mapping.target for mapping in self.mappings]
        if len(targets) != len(set(targets)):
            raise ValueError("Каждое назначение данных можно настроить только один раз.")
        field_ids = [mapping.field_id for mapping in self.mappings]
        if len(field_ids) != len(set(field_ids)):
            raise ValueError("Одно поле amoCRM нельзя использовать в нескольких назначениях.")
        if len(self.clear_field_ids) != len(set(self.clear_field_ids)):
            raise ValueError("Поля для очистки не должны повторяться.")
        if any(field_id not in field_ids for field_id in self.clear_field_ids):
            raise ValueError("Очищать можно только выбранные поля amoCRM.")
        return self

    def mapping_for(self, target: MappingTarget) -> int | None:
        return next(
            (mapping.field_id for mapping in self.mappings if mapping.target == target),
            None,
        )

    def has_required_mappings(self) -> bool:
        return {
            "source_path",
            "trigger_flag",
        }.issubset({mapping.target for mapping in self.mappings})

    def statuses_for_pipeline(self, pipeline_id: int | None) -> AmoPipelineStatuses | None:
        if pipeline_id is not None:
            configured = next(
                (item for item in self.pipeline_statuses if item.pipeline_id == pipeline_id),
                None,
            )
            if configured is not None:
                return configured
        if self.queued_status_id and self.completed_status_id:
            legacy_pipeline_id = next(
                (
                    item.get("pipeline_id")
                    for item in self.statuses_cache
                    if item.get("id") == self.queued_status_id
                    and isinstance(item.get("pipeline_id"), int)
                ),
                pipeline_id,
            )
            if legacy_pipeline_id is not None and (pipeline_id is None or legacy_pipeline_id == pipeline_id):
                return AmoPipelineStatuses(
                    pipeline_id=legacy_pipeline_id,
                    queued_status_id=self.queued_status_id,
                    completed_status_id=self.completed_status_id,
                    failed_status_id=self.failed_status_id,
                )
        return None


class AmoOAuthTokenSet(BaseModel):
    model_config = ConfigDict(extra="ignore")
    token_type: str
    expires_in: int = Field(gt=0)
    server_time: int = Field(gt=0)
    access_token: str = Field(min_length=1)
    refresh_token: str = Field(min_length=1)

    @property
    def expires_at(self) -> int:
        return self.server_time + self.expires_in


def amocrm_authorization_url(client_id: str, api_base_url: str, state: str) -> str:
    host = urlsplit(api_base_url).hostname or ""
    oauth_host = "www.amocrm.ru" if host.endswith(".amocrm.ru") else "www.amocrm.com"
    return f"https://{oauth_host}/oauth?{urlencode({
        'client_id': client_id,
        'state': state,
        'mode': 'popup',
    })}"


def normalize_amocrm_referer(value: str) -> str:
    normalized = value.strip().rstrip("/")
    if "://" not in normalized:
        normalized = f"https://{normalized}"
    return AmoIntegrationConfiguration(api_base_url=normalized).api_base_url


def exchange_amocrm_oauth_token(
    api_base_url: str,
    *,
    client_id: str,
    client_secret: str,
    redirect_uri: str,
    grant_type: Literal["authorization_code", "refresh_token"],
    code: str = "",
    refresh_token: str = "",
    timeout_seconds: float,
    client: httpx.Client | None = None,
) -> AmoOAuthTokenSet:
    payload = {
        "client_id": client_id,
        "client_secret": client_secret,
        "grant_type": grant_type,
        "redirect_uri": redirect_uri,
    }
    if grant_type == "authorization_code":
        payload["code"] = code
    else:
        payload["refresh_token"] = refresh_token
    owns_client = client is None
    http_client = client or httpx.Client(timeout=timeout_seconds, follow_redirects=False)
    try:
        response = http_client.post(f"{api_base_url}/oauth2/access_token", json=payload)
    finally:
        if owns_client:
            http_client.close()
    if response.status_code != 200:
        raise RuntimeError(f"amoCRM OAuth returned HTTP {response.status_code}.")
    try:
        return AmoOAuthTokenSet.model_validate(response.json())
    except (ValueError, TypeError) as exc:
        raise RuntimeError("amoCRM OAuth returned an invalid token response.") from exc


def parse_optional_id(value: str) -> int | None:
    normalized = value.strip()
    if not normalized:
        return None
    if not normalized.isdecimal() or int(normalized) < 1:
        raise ValueError("ID amoCRM должен быть положительным целым числом.")
    return int(normalized)


def custom_field_value(lead: dict[str, Any], field_id: int) -> Any:
    for field in lead.get("custom_fields_values") or []:
        if not isinstance(field, dict) or field.get("field_id") != field_id:
            continue
        values = field.get("values") or []
        if not values or not isinstance(values[0], dict):
            return None
        return values[0].get("value")
    return None


def custom_field_by_code(lead: dict[str, Any], field_code: str) -> dict[str, Any] | None:
    return next((
        field for field in lead.get("custom_fields_values") or []
        if isinstance(field, dict) and field.get("field_code") == field_code
    ), None)


PROOF_VARIANTS = {
    "fragment_90x30", "fragment_60x30", "two_fragments_30x30",
    "fragment_30x30_color", "fragment_30x30", "thumbnail",
}


def _validate_brightness(item: dict[str, Any], *, context: str) -> None:
    is_color = item.get("proof_variant") == "fragment_30x30_color"
    direction = item.get("brightness_direction")
    percent = item.get("brightness_percent")
    if is_color:
        if direction not in {"add", "subtract"}:
            raise ValueError(f"{context}: неверное направление изменения яркости.")
        if isinstance(percent, bool) or not isinstance(percent, (int, float)) or not math.isfinite(percent) or not 0 < percent <= 100:
            raise ValueError(f"{context}: неверный процент изменения яркости.")
    elif direction is not None or percent is not None:
        raise ValueError(f"{context}: яркость допустима только для цветокоррекции.")


def parse_proof_widget_payload(lead: dict[str, Any], field_code: str) -> tuple[dict[str, Any], int]:
    field = custom_field_by_code(lead, field_code)
    values = field.get("values") or [] if field else []
    raw = values[0].get("value") if values and isinstance(values[0], dict) else None
    if raw in (None, ""):
        raise ValueError("В сделке отсутствуют данные BellenneProof для запуска.")
    if not isinstance(raw, str):
        raise ValueError("Поле BellenneProof должно содержать JSON-строку.")
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError("Поле BellenneProof содержит повреждённый JSON.") from exc
    if not isinstance(payload, dict) or payload.get("schema") != "bellenne-proof/v2":
        raise ValueError("Поле BellenneProof содержит неподдерживаемую схему данных.")
    if not {"schema", "revision", "updated_at", "items"}.issubset(payload):
        raise ValueError("Поле BellenneProof не содержит обязательные корневые поля.")
    revision = payload.get("revision")
    updated_at = payload.get("updated_at")
    items = payload.get("items")
    if isinstance(revision, bool) or not isinstance(revision, int) or revision < 0:
        raise ValueError("Поле BellenneProof содержит неверную ревизию.")
    if updated_at is not None:
        if not isinstance(updated_at, str):
            raise ValueError("Поле BellenneProof содержит неверное время обновления.")
        try:
            parsed_updated_at = datetime.fromisoformat(updated_at.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError("Поле BellenneProof содержит неверное время обновления.") from exc
        if parsed_updated_at.tzinfo is None or parsed_updated_at.utcoffset().total_seconds() != 0:
            raise ValueError("Время обновления BellenneProof должно быть указано в UTC.")
    if not isinstance(items, list) or not items:
        raise ValueError("В сделке нет позиций для подготовки цветопробы.")
    seen_ids: set[str] = set()
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            raise ValueError(f"Позиция {index + 1}: ожидался объект.")
        required = {"id", "position", "layout_number", "proof_variant", "brightness_direction", "brightness_percent"}
        if not required.issubset(item):
            raise ValueError(f"Позиция {index + 1}: отсутствуют обязательные поля.")
        item_id = item.get("id")
        if not isinstance(item_id, str) or not item_id.strip() or item_id in seen_ids:
            raise ValueError(f"Позиция {index + 1}: неверный или повторяющийся ID.")
        seen_ids.add(item_id)
        if isinstance(item.get("position"), bool) or not isinstance(item.get("position"), int) or item.get("position") != index:
            raise ValueError(f"Позиция {index + 1}: неверный порядковый номер.")
        layout_number = item.get("layout_number")
        if not isinstance(layout_number, str) or not layout_number.isdecimal() or not 1 <= int(layout_number) <= 999999:
            raise ValueError(f"Позиция {index + 1}: неверный номер макета.")
        variant = item.get("proof_variant")
        if variant not in PROOF_VARIANTS:
            raise ValueError(f"Позиция {index + 1}: неизвестный вариант цветопробы.")
        _validate_brightness(item, context=f"Позиция {index + 1}")
        fragments = item.get("fragments")
        if variant == "fragment_90x30":
            if not isinstance(fragments, list) or len(fragments) != 3:
                raise ValueError(f"Позиция {index + 1}: для 90×30 нужны ровно три фрагмента.")
            for fragment_index, fragment in enumerate(fragments):
                if not isinstance(fragment, dict) or set(fragment) != {"id", "position", "proof_variant", "brightness_direction", "brightness_percent"}:
                    raise ValueError(f"Позиция {index + 1}, фрагмент {fragment_index + 1}: неверный состав полей.")
                fragment_id = fragment.get("id")
                if not isinstance(fragment_id, str) or not fragment_id.strip() or fragment_id in seen_ids:
                    raise ValueError(f"Позиция {index + 1}, фрагмент {fragment_index + 1}: неверный или повторяющийся ID.")
                seen_ids.add(fragment_id)
                if isinstance(fragment.get("position"), bool) or not isinstance(fragment.get("position"), int) or fragment.get("position") != fragment_index or fragment.get("proof_variant") not in {"fragment_30x30", "fragment_30x30_color"}:
                    raise ValueError(f"Позиция {index + 1}, фрагмент {fragment_index + 1}: неверные данные.")
                _validate_brightness(fragment, context=f"Позиция {index + 1}, фрагмент {fragment_index + 1}")
        elif "fragments" in item:
            raise ValueError(f"Позиция {index + 1}: fragments допустимы только для 90×30.")
    field_id = field.get("field_id") if field else None
    if not isinstance(field_id, int):
        raise ValueError("Служебное поле BellenneProof не имеет корректного ID.")
    return payload, field_id


def parse_layout_numbers(value: Any) -> list[int]:
    if isinstance(value, bool):
        raise ValueError("Поле номеров макетов должно содержать числа через запятую.")
    raw_values = value if isinstance(value, list) else re.split(r"[,;]", str(value or ""))
    result: list[int] = []
    for raw in raw_values:
        normalized = str(raw).strip()
        if not normalized:
            continue
        if not normalized.isdecimal() or not 1 <= int(normalized) <= 999999:
            raise ValueError("Поле номеров макетов должно содержать числа через запятую.")
        number = int(normalized)
        if number not in result:
            result.append(number)
    if not result:
        raise ValueError("В сделке отсутствуют корректные номера макетов.")
    if len(result) > 100:
        raise ValueError("За одно задание можно обработать не более 100 макетов.")
    return result


def parse_trigger_flag(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    normalized = str(value or "").strip().casefold()
    if normalized in {"1", "true", "yes", "on", "да", "нужна", "нужно"}:
        return True
    if normalized in {"", "0", "false", "no", "off", "нет"}:
        return False
    raise ValueError("Поле «Нужна цветопроба» содержит неизвестное значение.")


def parse_proof_variant(value: Any) -> str:
    normalized = str(value or "").strip().casefold().replace("ё", "е").replace("х", "x")
    if "цветокор" in normalized and "30x30" in normalized:
        return "fragment_30x30_color"
    if normalized.startswith("2 ") and "30x30" in normalized:
        return "two_fragments_30x30"
    if "60x30" in normalized:
        return "fragment_60x30"
    raise ValueError("В сделке не выбран поддерживаемый вариант ЦП.")


def parse_brightness_direction(value: Any) -> str | None:
    normalized = str(value or "").strip().casefold()
    if not normalized:
        return None
    if normalized == "добавить":
        return "add"
    if normalized == "убавить":
        return "subtract"
    raise ValueError("Поле изменения яркости должно содержать «Добавить» или «Убавить».")


def parse_brightness_percent(value: Any) -> float | None:
    normalized = str(value or "").strip().removesuffix("%").strip().replace(",", ".")
    if not normalized:
        return None
    try:
        percent = float(normalized)
    except ValueError as exc:
        raise ValueError("Количество изменения яркости должно быть числом процентов.") from exc
    if not 0 < percent <= 100:
        raise ValueError("Количество изменения яркости должно быть больше 0 и не больше 100%.")
    return percent


def build_job_input(lead: dict[str, Any], configuration: AmoIntegrationConfiguration) -> dict[str, Any]:
    proof_payload, proof_field_id = parse_proof_widget_payload(
        lead, configuration.proof_data_field_code
    )
    result: dict[str, Any] = {"metadata": {
        "amo_lead_id": lead.get("id"),
        "amo_pipeline_id": lead.get("pipeline_id"),
        "amo_proof_data_field_id": proof_field_id,
    }}
    for mapping in configuration.mappings:
        if mapping.target not in {"source_path", "trigger_flag", "designer_name"}:
            continue
        value = custom_field_value(lead, mapping.field_id)
        if mapping.target == "trigger_flag":
            value = parse_trigger_flag(value)
        elif value is not None:
            value = str(value).strip()
        result[mapping.target] = value
    if not isinstance(result.get("source_path"), str) or not result["source_path"]:
        raise ValueError("В сделке не заполнено настроенное поле пути заказа.")
    if not result.get("proof_required") and "trigger_flag" in result:
        result["proof_required"] = bool(result.pop("trigger_flag"))
    if not result.get("proof_required"):
        raise ValueError("В сделке не отмечено поле «Нужна цветопроба».")
    result.update(proof_payload)
    return result


class AmoClient:
    def __init__(
        self,
        base_url: str,
        access_token: str,
        *,
        timeout_seconds: float | None,
        client: httpx.Client | None = None,
    ) -> None:
        if not base_url or not access_token:
            raise ValueError("Для чтения сделки нужны URL аккаунта и Access token amoCRM.")
        if timeout_seconds is None or timeout_seconds <= 0:
            raise ValueError("Укажите HTTP timeout amoCRM в настройках интеграции.")
        self.base_url = base_url.rstrip("/")
        self._owns_client = client is None
        self.client = client or httpx.Client(
            timeout=timeout_seconds,
            follow_redirects=False,
        )
        self.headers = {"Authorization": f"Bearer {access_token}", "Accept": "application/json"}

    def close(self) -> None:
        if self._owns_client:
            self.client.close()

    def __enter__(self):
        return self

    def __exit__(self, *_args) -> None:
        self.close()

    def _request(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        response = self.client.request(
            method, f"{self.base_url}{path}", headers=self.headers, **kwargs
        )
        if not 200 <= response.status_code < 300:
            detail = self._error_detail(response)
            suffix = f": {detail}" if detail else ""
            raise RuntimeError(f"amoCRM API returned HTTP {response.status_code}{suffix}.")
        payload = response.json()
        if not isinstance(payload, dict):
            raise RuntimeError("amoCRM API returned an invalid response.")
        return payload

    @staticmethod
    def _error_detail(response: httpx.Response) -> str:
        try:
            payload = response.json()
        except ValueError:
            return ""
        if not isinstance(payload, dict):
            return ""
        values = [
            str(payload[key]).strip()
            for key in ("title", "detail", "error", "error_description", "hint")
            if payload.get(key) not in (None, "")
        ]
        return " — ".join(dict.fromkeys(values))[:1000]

    @staticmethod
    def _safe_drive_url(value: Any) -> str:
        if not isinstance(value, str):
            raise RuntimeError("amoCRM account response has no file service URL.")
        normalized = value.strip().rstrip("/")
        parsed = urlsplit(normalized)
        hostname = (parsed.hostname or "").casefold()
        if (
            parsed.scheme != "https"
            or not hostname
            or not hostname.endswith(AMOCRM_HOST_SUFFIXES)
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
        ):
            raise RuntimeError("amoCRM returned an unsafe file service URL.")
        return normalized

    @staticmethod
    def _validate_upload_url(value: Any, drive_url: str) -> str:
        if not isinstance(value, str):
            raise RuntimeError("amoCRM file upload response has no upload URL.")
        upload = urlsplit(value)
        drive = urlsplit(drive_url)
        if (
            upload.scheme != drive.scheme
            or upload.hostname != drive.hostname
            or upload.port != drive.port
            or upload.username
            or upload.password
            or upload.fragment
        ):
            raise RuntimeError("amoCRM returned an unsafe file upload URL.")
        return value

    def _absolute_request(self, method: str, url: str, **kwargs: Any) -> dict[str, Any]:
        headers = dict(self.headers)
        headers.update(kwargs.pop("headers", {}))
        response = self.client.request(method, url, headers=headers, **kwargs)
        if not 200 <= response.status_code < 300:
            raise RuntimeError(f"amoCRM file service returned HTTP {response.status_code}.")
        payload = response.json()
        if not isinstance(payload, dict):
            raise RuntimeError("amoCRM file service returned an invalid response.")
        return payload

    def get_lead(self, lead_id: str) -> dict[str, Any]:
        if not lead_id.isdecimal():
            raise ValueError("Webhook amoCRM не содержит корректный ID сделки.")
        return self._request("GET", f"/api/v4/leads/{lead_id}")

    def get_account(self) -> dict[str, Any]:
        return self._request("GET", "/api/v4/account")

    def get_drive_url(self) -> str:
        account = self._request("GET", "/api/v4/account?with=drive_url")
        return self._safe_drive_url(account.get("drive_url"))

    def upload_file(
        self,
        file_obj: BinaryIO,
        *,
        file_name: str,
        file_size: int,
        content_type: str,
    ) -> dict[str, Any]:
        drive_url = self.get_drive_url()
        session_payload = self._absolute_request(
            "POST",
            f"{drive_url}/v1.0/sessions",
            json={
                "file_name": file_name,
                "file_size": file_size,
                "content_type": content_type,
            },
        )
        upload_url = self._validate_upload_url(session_payload.get("upload_url"), drive_url)
        try:
            max_part_size = int(session_payload.get("max_part_size"))
        except (TypeError, ValueError) as exc:
            raise RuntimeError("amoCRM returned an invalid upload chunk size.") from exc
        if max_part_size < 1:
            raise RuntimeError("amoCRM returned an invalid upload chunk size.")

        uploaded = 0
        final_payload: dict[str, Any] | None = None
        while uploaded < file_size:
            chunk = file_obj.read(min(max_part_size, file_size - uploaded))
            if not chunk:
                raise RuntimeError("Result file ended before the declared file size.")
            final_payload = self._absolute_request(
                "POST",
                upload_url,
                content=chunk,
                headers={"Content-Type": content_type},
            )
            uploaded += len(chunk)
            next_url = final_payload.get("next_url")
            if next_url:
                upload_url = self._validate_upload_url(next_url, drive_url)
            elif uploaded != file_size:
                raise RuntimeError("amoCRM ended the upload before receiving the whole file.")

        if final_payload is None:
            raise RuntimeError("An empty file cannot be uploaded to amoCRM.")
        file_uuid = final_payload.get("uuid")
        version_uuid = final_payload.get("version_uuid")
        if not isinstance(file_uuid, str) or not file_uuid:
            raise RuntimeError("amoCRM did not return the uploaded file UUID.")
        if not isinstance(version_uuid, str) or not version_uuid:
            raise RuntimeError("amoCRM did not return the uploaded file version UUID.")
        return final_payload

    def is_file_linked(self, lead_id: str, file_uuid: str) -> bool:
        if not lead_id.isdecimal():
            raise ValueError("Job does not contain a valid amoCRM lead ID.")
        before_id: int | None = None
        for _page in range(100):
            path = f"/api/v4/leads/{lead_id}/files?limit=250"
            if before_id is not None:
                path += f"&before_id={before_id}"
            response = self.client.request(
                "GET", f"{self.base_url}{path}", headers=self.headers
            )
            if response.status_code == 204:
                return False
            if not 200 <= response.status_code < 300:
                raise RuntimeError(
                    f"amoCRM API returned HTTP {response.status_code}."
                )
            payload = response.json()
            if not isinstance(payload, dict):
                raise RuntimeError("amoCRM API returned an invalid response.")
            files = payload.get("_embedded", {}).get("files", [])
            if not isinstance(files, list):
                raise RuntimeError("amoCRM returned an invalid linked files response.")
            if any(
                isinstance(item, dict) and item.get("file_uuid") == file_uuid
                for item in files
            ):
                return True
            if len(files) < 250:
                return False
            relation_ids = [
                item.get("id")
                for item in files
                if isinstance(item, dict) and isinstance(item.get("id"), int)
            ]
            if not relation_ids:
                raise RuntimeError("amoCRM linked files page has no relation IDs.")
            before_id = min(relation_ids)
        raise RuntimeError("amoCRM linked files lookup exceeded the safe page limit.")

    def link_file(self, lead_id: str, file_uuid: str) -> None:
        if not lead_id.isdecimal():
            raise ValueError("Job does not contain a valid amoCRM lead ID.")
        response = self.client.request(
            "PUT",
            f"{self.base_url}/api/v4/leads/{lead_id}/files",
            headers=self.headers,
            json=[{"file_uuid": file_uuid}],
        )
        if response.status_code != 202:
            raise RuntimeError(f"amoCRM API returned HTTP {response.status_code}.")

    def find_common_note(self, lead_id: str, text: str) -> dict[str, Any] | None:
        if not lead_id.isdecimal():
            raise ValueError("Job does not contain a valid amoCRM lead ID.")
        for page in range(1, 101):
            response = self.client.request(
                "GET",
                f"{self.base_url}/api/v4/leads/{lead_id}/notes"
                f"?filter[note_type]=common&limit=100&page={page}",
                headers=self.headers,
            )
            if response.status_code == 204:
                return None
            if not 200 <= response.status_code < 300:
                detail = self._error_detail(response)
                suffix = f": {detail}" if detail else ""
                raise RuntimeError(
                    f"amoCRM notes API returned HTTP {response.status_code}{suffix}."
                )
            payload = response.json()
            if not isinstance(payload, dict):
                raise RuntimeError("amoCRM returned an invalid notes response.")
            notes = payload.get("_embedded", {}).get("notes", [])
            if not isinstance(notes, list):
                raise RuntimeError("amoCRM returned an invalid notes response.")
            for note in notes:
                if (
                    isinstance(note, dict)
                    and isinstance(note.get("params"), dict)
                    and note["params"].get("text") == text
                ):
                    return note
            if len(notes) < 100:
                return None
        raise RuntimeError("amoCRM note lookup exceeded the safe page limit.")

    def create_common_note(self, lead_id: str, text: str) -> dict[str, Any]:
        if not lead_id.isdecimal():
            raise ValueError("Job does not contain a valid amoCRM lead ID.")
        payload = self._request(
            "POST",
            f"/api/v4/leads/{lead_id}/notes",
            json=[{"note_type": "common", "params": {"text": text}}],
        )
        notes = payload.get("_embedded", {}).get("notes", [])
        if not isinstance(notes, list) or not notes or not isinstance(notes[0], dict):
            raise RuntimeError("amoCRM did not return the created note.")
        return notes[0]

    def load_catalog(self, *, presentation: bool = False) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        def load_pages(path: str, collection_name: str) -> list[dict[str, Any]]:
            collected: list[dict[str, Any]] = []
            for page in range(1, 101):
                separator = "&" if "?" in path else "?"
                payload = self._request("GET", f"{path}{separator}limit=250&page={page}")
                items = payload.get("_embedded", {}).get(collection_name, [])
                if not isinstance(items, list):
                    raise RuntimeError("amoCRM returned an invalid catalog response.")
                collected.extend(item for item in items if isinstance(item, dict))
                if not payload.get("_links", {}).get("next"):
                    return collected
            raise RuntimeError("amoCRM catalog exceeded the safe page limit.")

        field_items = load_pages("/api/v4/leads/custom_fields", "custom_fields")
        pipeline_items = load_pages("/api/v4/leads/pipelines", "pipelines")
        fields = [
            {
                "id": item.get("id"),
                "name": item.get("name", ""),
                "type": item.get("type", ""),
                **({"code": item.get("code")} if presentation else {}),
            }
            for item in field_items
            if isinstance(item, dict) and isinstance(item.get("id"), int)
        ]
        statuses = []
        for pipeline in pipeline_items:
            if not isinstance(pipeline, dict):
                continue
            for status in pipeline.get("_embedded", {}).get("statuses", []):
                if isinstance(status, dict) and isinstance(status.get("id"), int):
                    statuses.append({
                        "id": status["id"],
                        "name": status.get("name", ""),
                        "pipeline_id": pipeline.get("id"),
                        "pipeline_name": pipeline.get("name", ""),
                        **({"color": status.get("color"), "sort": status.get("sort"),
                            "pipeline_sort": pipeline.get("sort")} if presentation else {}),
                    })
        return fields, statuses

    def update_lead(self, lead_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request("PATCH", f"/api/v4/leads/{lead_id}", json=payload)
