#!/usr/bin/env python3
"""
Выгрузка всех сотрудников одной или нескольких организаций Яндекс 360 в CSV.
После выгрузки можно добавить пользователей в чат или подписчиками канала.

Скрипт использует только стандартную библиотеку Python.
Настройки OAUTH_TOKEN и ORG_ID читаются из файла .env рядом со скриптом.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from messenger_members import MessengerError, prompt_membership


API_URL = (
    "https://cloud-api.yandex.net/v1/directory/organizations/{org_id}/users"
)
PAGE_SIZE = 100
REQUEST_TIMEOUT_SECONDS = 60
MAX_RETRIES = 4
RETRYABLE_HTTP_CODES = {429, 500, 502, 503, 504}

CSV_COLUMNS = [
    "org_id",
    "id",
    "nickname",
    "email",
    "default_email",
    "first_name",
    "middle_name",
    "last_name",
    "display_name",
    "department_id",
    "position",
    "gender",
    "birthday",
    "about",
    "avatar_id",
    "external_id",
    "is_admin",
    "is_robot",
    "is_dismissed",
    "is_2fa_enabled",
    "is_enabled",
    "is_enabled_updated_at",
    "timezone",
    "language",
    "aliases",
    "groups",
    "contacts",
    "created_at",
    "updated_at",
]


class ExportError(Exception):
    """Понятная пользователю ошибка выгрузки."""


def script_directory() -> Path:
    return Path(__file__).resolve().parent


def strip_optional_quotes(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
        return value[1:-1]
    return value


def load_env_file(path: Path) -> dict[str, str]:
    if not path.is_file():
        raise ExportError(f"Файл настроек не найден: {path}")

    result: dict[str, str] = {}
    try:
        with path.open("r", encoding="utf-8-sig") as env_file:
            for line_number, raw_line in enumerate(env_file, start=1):
                line = raw_line.strip()
                if not line or line.startswith("#"):
                    continue

                if line.startswith("export "):
                    line = line[7:].lstrip()

                if "=" not in line:
                    raise ExportError(
                        f"Некорректная строка {line_number} в {path.name}: "
                        "ожидается формат ИМЯ=ЗНАЧЕНИЕ."
                    )

                key, value = line.split("=", 1)
                key = key.strip()
                if not key:
                    raise ExportError(
                        f"Пустое имя параметра в строке {line_number} "
                        f"файла {path.name}."
                    )
                result[key] = strip_optional_quotes(value)
    except OSError as error:
        raise ExportError(f"Не удалось прочитать {path}: {error}") from error

    return result


def split_comma_separated(value: str, variable_name: str) -> list[str]:
    items = [item.strip() for item in value.split(",")]
    if not items or any(not item for item in items):
        raise ExportError(
            f"Параметр {variable_name} содержит пустое значение. "
            "Проверьте запятые в файле .env."
        )
    return items


def read_configuration(env_path: Path) -> list[tuple[str, str]]:
    file_values = load_env_file(env_path)

    token_value = os.environ.get("OAUTH_TOKEN") or file_values.get("OAUTH_TOKEN")
    org_value = os.environ.get("ORG_ID") or file_values.get("ORG_ID")

    if not token_value:
        raise ExportError("В файле .env не задан параметр OAUTH_TOKEN.")
    if not org_value:
        raise ExportError("В файле .env не задан параметр ORG_ID.")

    tokens = split_comma_separated(token_value, "OAUTH_TOKEN")
    org_ids = split_comma_separated(org_value, "ORG_ID")

    for org_id in org_ids:
        if not org_id.isdigit():
            raise ExportError(
                f"ORG_ID должен содержать только цифры. "
                f"Некорректное значение: {org_id!r}."
            )

    if len(tokens) == 1:
        return [(org_id, tokens[0]) for org_id in org_ids]

    if len(tokens) != len(org_ids):
        raise ExportError(
            "Количество OAuth-токенов должно быть равно количеству ORG_ID "
            "либо должен быть указан один общий токен. "
            f"Сейчас токенов: {len(tokens)}, ORG_ID: {len(org_ids)}."
        )

    return list(zip(org_ids, tokens))


def decode_error_body(error: HTTPError) -> str:
    try:
        body = error.read().decode("utf-8", errors="replace").strip()
    except OSError:
        return ""

    if not body:
        return ""

    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        return body[:500]

    if isinstance(payload, dict):
        parts = [
            str(payload[key])
            for key in ("message", "description", "error", "code")
            if payload.get(key) not in (None, "")
        ]
        if parts:
            return "; ".join(parts)

    return body[:500]


def request_json(url: str, token: str) -> dict[str, Any]:
    request = Request(
        url,
        method="GET",
        headers={
            "Authorization": f"OAuth {token}",
            "Accept": "application/json",
            "User-Agent": "yandex360-users-csv-export/1.0",
        },
    )

    for attempt in range(1, MAX_RETRIES + 1):
        try:
            with urlopen(
                request, timeout=REQUEST_TIMEOUT_SECONDS
            ) as response:
                raw_body = response.read()
            payload = json.loads(raw_body.decode("utf-8"))
            if not isinstance(payload, dict):
                raise ExportError("API вернул JSON неожиданного формата.")
            return payload

        except HTTPError as error:
            details = decode_error_body(error)
            if error.code in RETRYABLE_HTTP_CODES and attempt < MAX_RETRIES:
                retry_after = error.headers.get("Retry-After")
                try:
                    delay = max(1, int(retry_after)) if retry_after else 2 ** attempt
                except ValueError:
                    delay = 2 ** attempt
                print(
                    f"  HTTP {error.code}. Повтор через {delay} сек. "
                    f"({attempt}/{MAX_RETRIES})",
                    file=sys.stderr,
                )
                time.sleep(delay)
                continue

            suffix = f" Ответ API: {details}" if details else ""
            raise ExportError(
                f"API вернул HTTP {error.code} для {url}.{suffix}"
            ) from error

        except (URLError, TimeoutError) as error:
            if attempt < MAX_RETRIES:
                delay = 2 ** attempt
                print(
                    f"  Ошибка соединения. Повтор через {delay} сек. "
                    f"({attempt}/{MAX_RETRIES})",
                    file=sys.stderr,
                )
                time.sleep(delay)
                continue
            raise ExportError(
                f"Не удалось обратиться к API после {MAX_RETRIES} попыток: "
                f"{error}"
            ) from error

        except UnicodeDecodeError as error:
            raise ExportError("Ответ API не удалось декодировать как UTF-8.") from error
        except json.JSONDecodeError as error:
            raise ExportError("API вернул некорректный JSON.") from error

    raise ExportError("Не удалось получить ответ API.")


def fetch_all_users(org_id: str, token: str) -> list[dict[str, Any]]:
    users: list[dict[str, Any]] = []
    offset = 0
    total: int | None = None

    while total is None or offset < total:
        query = urlencode({"limit": PAGE_SIZE, "offset": offset})
        url = f"{API_URL.format(org_id=org_id)}?{query}"
        payload = request_json(url, token)

        items = payload.get("items")
        api_total = payload.get("total")
        if not isinstance(items, list) or not isinstance(api_total, int):
            raise ExportError(
                f"API вернул неожиданный формат данных для ORG_ID={org_id}: "
                "нет корректных полей items или total."
            )

        total = api_total
        for item in items:
            if not isinstance(item, dict):
                raise ExportError(
                    f"API вернул некорректный элемент users для ORG_ID={org_id}."
                )
            users.append(item)

        print(
            f"  Получено: {len(users)} из {total}",
            flush=True,
        )

        if not items:
            if len(users) < total:
                raise ExportError(
                    f"API вернул пустую страницу до завершения выгрузки "
                    f"ORG_ID={org_id}: получено {len(users)} из {total}."
                )
            break

        response_offset = payload.get("offset", offset)
        response_limit = payload.get("limit", PAGE_SIZE)
        if not isinstance(response_offset, int) or not isinstance(response_limit, int):
            raise ExportError(
                f"API вернул некорректные параметры пагинации для "
                f"ORG_ID={org_id}."
            )
        if response_limit <= 0:
            raise ExportError(
                f"API вернул limit={response_limit} для ORG_ID={org_id}."
            )

        next_offset = response_offset + response_limit
        if next_offset <= offset:
            raise ExportError(
                f"API не изменил offset при пагинации ORG_ID={org_id}."
            )
        offset = next_offset

    return users


def csv_scalar(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return str(value)


def user_to_row(org_id: str, user: dict[str, Any]) -> dict[str, str]:
    name = user.get("name")
    if not isinstance(name, dict):
        name = {}

    values = {
        "org_id": org_id,
        "id": user.get("id"),
        "nickname": user.get("nickname"),
        "email": user.get("email"),
        "default_email": user.get("default_email"),
        "first_name": name.get("first"),
        "middle_name": name.get("middle"),
        "last_name": name.get("last"),
        "display_name": user.get("display_name"),
        "department_id": user.get("department_id"),
        "position": user.get("position"),
        "gender": user.get("gender"),
        "birthday": user.get("birthday"),
        "about": user.get("about"),
        "avatar_id": user.get("avatar_id"),
        "external_id": user.get("external_id"),
        "is_admin": user.get("is_admin"),
        "is_robot": user.get("is_robot"),
        "is_dismissed": user.get("is_dismissed"),
        "is_2fa_enabled": user.get("is_2fa_enabled"),
        "is_enabled": user.get("is_enabled"),
        "is_enabled_updated_at": user.get("is_enabled_updated_at"),
        "timezone": user.get("timezone"),
        "language": user.get("language"),
        "aliases": user.get("aliases", []),
        "groups": user.get("groups", []),
        "contacts": user.get("contacts", []),
        "created_at": user.get("created_at"),
        "updated_at": user.get("updated_at"),
    }
    return {column: csv_scalar(values.get(column)) for column in CSV_COLUMNS}


def write_csv(
    output_path: Path, rows: list[dict[str, str]]
) -> None:
    try:
        with output_path.open("w", encoding="utf-8-sig", newline="") as csv_file:
            writer = csv.DictWriter(
                csv_file,
                fieldnames=CSV_COLUMNS,
                delimiter=";",
                quoting=csv.QUOTE_MINIMAL,
            )
            writer.writeheader()
            writer.writerows(rows)
    except OSError as error:
        raise ExportError(f"Не удалось записать CSV {output_path}: {error}") from error


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--export-only', action='store_true', help='Только CSV, без вопросов о чате/канале.')
    args = parser.parse_args()
    base_dir = script_directory()
    env_path = base_dir / ".env"
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    output_path = base_dir / f"yandex360_users_{timestamp}.csv"

    try:
        organization_tokens = read_configuration(env_path)
        all_rows: list[dict[str, str]] = []

        print(f"Организаций для выгрузки: {len(organization_tokens)}")
        for index, (org_id, token) in enumerate(organization_tokens, start=1):
            print(
                f"[{index}/{len(organization_tokens)}] "
                f"Выгрузка ORG_ID={org_id}"
            )
            users = fetch_all_users(org_id, token)
            all_rows.extend(user_to_row(org_id, user) for user in users)

        write_csv(output_path, all_rows)
        print(f"Готово. Выгружено пользователей: {len(all_rows)}")
        print(f"CSV-файл: {output_path}")
        if not args.export_only:
            bot_token = os.environ.get('MESSENGER_BOT_TOKEN') or load_env_file(env_path).get('MESSENGER_BOT_TOKEN', '')
            prompt_membership(output_path, ';', bot_token, REQUEST_TIMEOUT_SECONDS)
        return 0

    except MessengerError as error:
        print(f"Ошибка добавления в чат/канал: {error}", file=sys.stderr)
        return 1
    except ExportError as error:
        print(f"Ошибка: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nВыполнение прервано пользователем.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
