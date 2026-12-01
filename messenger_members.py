"""Общий шаг добавления пользователей в чат/канал; только стандартная библиотека."""
from __future__ import annotations

import csv
import getpass
import json
from pathlib import Path
import re
import sys
import urllib.error
import urllib.request

API = 'https://botapi.messenger.yandex.net/bot/v1/chats/updateMembers/'
BATCH_SIZE = 500


class MessengerError(Exception):
    """Ошибка шага Мессенджера; ранее созданный CSV остаётся на диске."""


def read_logins(path: Path, delimiter: str) -> tuple[list[dict[str, str]], int]:
    """Читаем именно созданную выгрузку; UID и короткий nickname не подходят Bot API."""
    users = []
    seen = set()
    duplicates = 0
    try:
        with path.open(encoding='utf-8-sig', newline='') as stream:
            reader = csv.DictReader(stream, delimiter=delimiter)
            if not reader.fieldnames or not {'email', 'default_email'}.intersection(reader.fieldnames):
                raise MessengerError('В CSV нет столбца email или default_email.')
            for number, row in enumerate(reader, 2):
                login = (row.get('email') or row.get('default_email') or '').strip()
                if not re.fullmatch(r'[^\s@]+@[^\s@]+', login):
                    raise MessengerError(
                        f'Запись CSV №{number}: требуется полный email пользователя. '
                        'Проверьте столбцы email/default_email. Отправка не начата.'
                    )
                key = login.casefold()
                if key in seen:
                    duplicates += 1
                    continue
                seen.add(key)
                users.append({'login': login})
    except (OSError, UnicodeError, csv.Error):
        raise MessengerError('Не удалось прочитать CSV для добавления пользователей.') from None
    return users, duplicates


def api_description(payload, token: str) -> str:
    if not isinstance(payload, dict) or not isinstance(payload.get('description'), str):
        return ''
    # Не выводим токен, даже если сервер включил его в описание ошибки.
    return ' '.join(payload['description'].replace(token, '[скрыто]').split())[:500]


def update_members(token: str, chat_id: str, role: str, users: list[dict[str, str]], timeout: float) -> None:
    if role not in ('members', 'subscribers') or not 1 <= len(users) <= BATCH_SIZE:
        raise MessengerError('Некорректная роль или размер пакета Мессенджера.')
    payload = {'chat_id': chat_id, role: users, 'send_members_updated_notifications': False}
    request = urllib.request.Request(
        API, method='POST',
        data=json.dumps(payload, ensure_ascii=False).encode('utf-8'),
        headers={'Authorization': f'OAuth {token}', 'Content-Type': 'application/json',
                 'Accept': 'application/json'},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            result = json.load(response)
    except urllib.error.HTTPError as exc:
        code = exc.code
        try:
            details = api_description(json.loads(exc.read(65536)), token)
        except (ValueError, UnicodeError, OSError):
            details = ''
        finally:
            exc.close()
        hint = {
            401: 'Проверьте отдельный OAuth-токен бота MESSENGER_BOT_TOKEN.',
            403: 'Проверьте участие бота в чате/канале и его права.',
            429: 'Превышен лимит запросов; повторите операцию позже.',
        }.get(code, 'Проверьте chat_id, тип чата и доступность пользователей для бота.')
        raise MessengerError(f'Bot API: HTTP {code}. {details or hint}') from None
    except (urllib.error.URLError, TimeoutError, OSError):
        raise MessengerError(
            'Ошибка соединения с Bot API. Результат текущего пакета неизвестен; '
            'проверьте состав чата/канала перед повторным запуском.'
        ) from None
    except (ValueError, UnicodeError):
        raise MessengerError(
            'Bot API вернул некорректный JSON. Результат текущего пакета неизвестен; '
            'проверьте состав чата/канала.'
        ) from None
    if not isinstance(result, dict) or result.get('ok') is not True:
        details = api_description(result, token)
        raise MessengerError(f'Bot API не подтвердил операцию. {details}'.rstrip())


def add_in_batches(token: str, chat_id: str, role: str, users: list[dict[str, str]], timeout: float) -> None:
    confirmed = 0
    batches = (len(users) + BATCH_SIZE - 1) // BATCH_SIZE
    try:
        for start in range(0, len(users), BATCH_SIZE):
            batch = users[start:start + BATCH_SIZE]
            update_members(token, chat_id, role, batch, timeout)
            confirmed += len(batch)
            print(f'  Пакет {start // BATCH_SIZE + 1}/{batches}: подтверждено {confirmed}/{len(users)}.')
    except MessengerError as exc:
        raise MessengerError(
            f'{exc}\nПодтверждено пользователей в предыдущих пакетах: {confirmed}/{len(users)}. '
            'Отправка остановлена. Успешные пакеты не отменяются; CSV сохранён.'
        ) from None
    except KeyboardInterrupt:
        print(
            f'\nПодтверждено пользователей: {confirmed}/{len(users)}. '
            'Результат текущего пакета может быть неизвестен; проверьте состав чата/канала.'
        )
        raise


def prompt_membership(csv_path: Path, delimiter: str, bot_token: str, timeout: float = 30) -> None:
    if not sys.stdin.isatty():
        print('Нет интерактивного терминала: выполнена только выгрузка CSV.')
        return
    try:
        print('\nДобавление пользователей из созданного CSV в чат или канал.')
        chat_id = input('Задайте chat_id (Enter — завершить без добавления): ').strip()
        if not chat_id:
            return
        if any(c.isspace() for c in chat_id) or '://' in chat_id or '%' in chat_id:
            raise MessengerError('Укажите сам chat_id без URL, пробелов и URL-кодирования.')
        print('members — участники чата; subscribers — подписчики канала.')
        while True:
            role = input('Выберите members или subscribers (Enter — отмена): ').strip().lower()
            if not role:
                return
            if role in ('members', 'subscribers'):
                break
            print('Допустимые значения: members или subscribers.')
        users, duplicates = read_logins(csv_path, delimiter)
        if not users:
            print('CSV не содержит пользователей. Добавлять некого.')
            return
        token = bot_token.strip()
        if not token:
            token = getpass.getpass('OAuth-токен бота (ввод скрыт; Enter — отмена): ').strip()
        if not token:
            print('Добавление отменено. CSV сохранён.')
            return
        if not token.isascii() or any(c.isspace() for c in token) or ',' in token:
            raise MessengerError('MESSENGER_BOT_TOKEN должен содержать один токен без OAuth/Bearer и пробелов.')
        batches = (len(users) + BATCH_SIZE - 1) // BATCH_SIZE
        print(f'CSV: {csv_path.resolve()}')
        print(f'chat_id: {chat_id}; роль: {role}; пользователей: {len(users)}; пакетов: {batches}.')
        if duplicates:
            print(f'Повторных логинов исключено: {duplicates}.')
        print('Бот должен состоять в целевом чате/канале. Метод задаёт выбранную роль пользователям.')
        if input('Для отправки введите ДА: ').strip().casefold() not in ('да', 'yes'):
            print('Добавление отменено. CSV сохранён.')
            return
    except EOFError:
        print('\nВвод завершён. Добавление отменено. CSV сохранён.')
        return
    add_in_batches(token, chat_id, role, users, timeout)
    print(f'Готово. Bot API подтвердил роль {role} для пользователей: {len(users)}.')
