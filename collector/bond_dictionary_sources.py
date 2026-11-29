"""公开债券标识校验，以及只读 JSON 和 MySQL 字典适配器。"""
from __future__ import annotations

import json
from pathlib import Path
import re
import stat

_FIELDS = ('bond_uni_code', 'bond_code', 'bond_short_name', 'com_short_name')
_CAMEL = ('bondUniCode', 'bondCode', 'bondShortName', 'comShortName')


class DictionaryError(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def valid_uni(value):
    return type(value) is int and 0 < value <= 9223372036854775807


def identifiers(values, *, maximum=None):
    if not isinstance(values, (list, tuple, set)):
        raise DictionaryError('DICTIONARY_IDS_INVALID')
    if any(not valid_uni(value) for value in values):
        raise DictionaryError('DICTIONARY_ID_INVALID')
    result = list(dict.fromkeys(values))
    if maximum is not None and len(result) > maximum:
        raise DictionaryError('DICTIONARY_BATCH_TOO_LARGE')
    return result


def normalized_row(raw, requested):
    if not isinstance(raw, dict):
        raise DictionaryError('DICTIONARY_ROW_INVALID')
    value = {}
    for key, camel in zip(_FIELDS, _CAMEL):
        if key in raw and camel in raw and raw[key] != raw[camel]:
            raise DictionaryError('DICTIONARY_IDENTITY_CONFLICT')
        value[key] = raw[key] if key in raw else raw.get(camel)
    uni = value['bond_uni_code']
    if type(uni) is not int or uni not in requested:
        raise DictionaryError('DICTIONARY_UNREQUESTED_ID')
    for key, size in (('bond_code', 32), ('bond_short_name', 64)):
        text = value[key]
        if not isinstance(text, str) or not text.strip() or len(text.strip()) > size or any(ord(c) < 32 for c in text):
            raise DictionaryError('DICTIONARY_IDENTITY_MISSING')
        value[key] = text.strip()
    if value['bond_code'] in ('—', '-') or value['bond_code'].startswith('UNI') or value['bond_short_name'].startswith('未入字典'):
        raise DictionaryError('DICTIONARY_PLACEHOLDER_FORBIDDEN')
    company = value['com_short_name']
    if company is not None:
        if not isinstance(company, str) or len(company.strip()) > 64 or any(ord(c) < 32 for c in company):
            raise DictionaryError('DICTIONARY_COMPANY_INVALID')
        value['com_short_name'] = company.strip() or None
    return value


def normalize_rows(rows, requested):
    requested = set(identifiers(requested))
    if not isinstance(rows, list):
        raise DictionaryError('DICTIONARY_ROWS_INVALID')
    result = {}
    for raw in rows:
        value = normalized_row(raw, requested)
        uni = value['bond_uni_code']
        if uni in result and result[uni] != value:
            raise DictionaryError('DICTIONARY_IDENTITY_CONFLICT')
        result[uni] = value
    return list(result.values())


def private_file(path, *, maximum):
    path = Path(path)
    try:
        info = path.stat()
        if path.is_symlink() or not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) not in (0o400, 0o600) or not 0 < info.st_size <= maximum:
            raise ValueError()
        return path.read_text(encoding='utf-8-sig')
    except (OSError, ValueError):
        raise DictionaryError('DICTIONARY_PRIVATE_FILE_INVALID') from None


def identifier(value, *, qualified=False):
    pattern = r'[A-Za-z_][A-Za-z0-9_]{0,63}'
    if not isinstance(value, str) or not re.fullmatch(pattern + (r'(?:\.' + pattern + ')?' if qualified else ''), value):
        raise DictionaryError('DICTIONARY_SQL_IDENTIFIER_INVALID')
    return '.'.join('`' + part + '`' for part in value.split('.'))


class JsonDictionary:
    def __init__(self, path):
        try:
            rows = json.loads(private_file(path, maximum=32 * 1024 * 1024))
            if not isinstance(rows, list) or len(rows) > 200000:
                raise ValueError()
            ids = [row['bond_uni_code'] for row in rows]
            self.rows = {row['bond_uni_code']: row for row in normalize_rows(rows, ids)}
        except DictionaryError:
            raise
        except (ValueError, TypeError, KeyError):
            raise DictionaryError('DICTIONARY_JSON_INVALID') from None

    def lookup(self, ids):
        return [dict(self.rows[uni]) for uni in identifiers(ids, maximum=100) if uni in self.rows]


class MySQLDictionary:
    def __init__(self, value, directory, *, connect=None):
        connection = value.get('connection')
        if not isinstance(connection, dict) or set(connection) - {'host', 'port', 'user', 'database', 'password_file'}:
            raise DictionaryError('DICTIONARY_MYSQL_CONFIG_INVALID')
        for key in ('host', 'user', 'database', 'password_file'):
            if not isinstance(connection.get(key), str) or not connection[key].strip():
                raise DictionaryError('DICTIONARY_MYSQL_CONFIG_INVALID')
        port = connection.get('port', 3306)
        if type(port) is not int or not 1 <= port <= 65535:
            raise DictionaryError('DICTIONARY_MYSQL_CONFIG_INVALID')
        password_path = Path(connection['password_file'])
        if not password_path.is_absolute():
            password_path = directory / password_path
        password = private_file(password_path, maximum=16384).rstrip('\r\n')
        if not password or '\n' in password or '\r' in password:
            raise DictionaryError('DICTIONARY_MYSQL_PASSWORD_INVALID')
        self.options = {key: connection[key] for key in ('host', 'user', 'database')}
        self.options.update(port=port, password=password, charset='utf8mb4', autocommit=False,
                            connect_timeout=5, read_timeout=8, write_timeout=8)
        self.table = identifier(value.get('table'), qualified=True)
        columns = value.get('columns')
        if not isinstance(columns, dict) or set(columns) - set(_FIELDS) or not set(_FIELDS[:3]).issubset(columns):
            raise DictionaryError('DICTIONARY_MYSQL_COLUMNS_INVALID')
        self.columns = {key: identifier(column) for key, column in columns.items()}
        self.connect = connect

    def lookup(self, ids):
        ids = identifiers(ids, maximum=100)
        if not ids:
            return []
        import pymysql
        connect = self.connect or (lambda **kwargs: pymysql.connect(**kwargs, cursorclass=pymysql.cursors.DictCursor))
        connection = connect(**self.options)
        try:
            with connection.cursor() as cursor:
                cursor.execute('SET TRANSACTION READ ONLY')
                selection = ','.join(self.columns.get(key, 'NULL') + ' AS `' + key + '`' for key in _FIELDS)
                cursor.execute('SELECT ' + selection + ' FROM ' + self.table + ' WHERE ' + self.columns['bond_uni_code']
                               + ' IN (' + ','.join(['%s'] * len(ids)) + ')', tuple(ids))
                rows = cursor.fetchall()
            return normalize_rows(list(rows), ids)
        finally:
            try:
                connection.rollback()
            finally:
                connection.close()
