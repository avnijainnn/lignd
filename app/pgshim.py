"""Minimal PostgreSQL driver over the system libpq (ctypes), exposing the small part of psycopg 3 Lignd uses.

Production installs psycopg 3 (requirements.txt) and never touches this. It exists so the full test suite and the
load test can run against a real PostgreSQL server where psycopg cannot be installed. Parameters are always sent
separately from the SQL (PQexecParams), never interpolated.
"""
from __future__ import annotations

import ctypes
import ctypes.util
import re
import threading

_lib = None
_lock = threading.Lock()


def _libpq():
    global _lib
    with _lock:
        if _lib is None:
            path = ctypes.util.find_library('pq') or 'libpq.so.5'
            L = ctypes.CDLL(path)
            L.PQconnectdb.restype = ctypes.c_void_p; L.PQconnectdb.argtypes = [ctypes.c_char_p]
            L.PQstatus.argtypes = [ctypes.c_void_p]
            L.PQerrorMessage.restype = ctypes.c_char_p; L.PQerrorMessage.argtypes = [ctypes.c_void_p]
            L.PQfinish.argtypes = [ctypes.c_void_p]
            L.PQexecParams.restype = ctypes.c_void_p
            L.PQexecParams.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int, ctypes.c_void_p,
                                       ctypes.POINTER(ctypes.c_char_p), ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int]
            L.PQresultStatus.argtypes = [ctypes.c_void_p]
            L.PQresultErrorMessage.restype = ctypes.c_char_p; L.PQresultErrorMessage.argtypes = [ctypes.c_void_p]
            L.PQresultErrorField.restype = ctypes.c_char_p; L.PQresultErrorField.argtypes = [ctypes.c_void_p, ctypes.c_int]
            L.PQntuples.argtypes = [ctypes.c_void_p]; L.PQnfields.argtypes = [ctypes.c_void_p]
            L.PQfname.restype = ctypes.c_char_p; L.PQfname.argtypes = [ctypes.c_void_p, ctypes.c_int]
            L.PQftype.restype = ctypes.c_uint; L.PQftype.argtypes = [ctypes.c_void_p, ctypes.c_int]
            L.PQgetisnull.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int]
            L.PQgetvalue.restype = ctypes.c_char_p; L.PQgetvalue.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int]
            L.PQclear.argtypes = [ctypes.c_void_p]
            L.PQcmdTuples.restype = ctypes.c_char_p; L.PQcmdTuples.argtypes = [ctypes.c_void_p]
            _lib = L
    return _lib


class Error(Exception):
    def __init__(self, msg, sqlstate=None):
        super().__init__(msg)
        self.sqlstate = sqlstate


class IntegrityError(Error):
    pass


OperationalError = Error
_INT = {20, 21, 23, 26}
_FLOAT = {700, 701, 1700}
_BOOL = 16
PG_DIAG_SQLSTATE = ord('C')


def _conninfo(url: str) -> str:
    """postgresql://user:pw@host:port/db?host=/socket → libpq accepts URIs directly."""
    return url.replace('postgres://', 'postgresql://', 1)


def _params(sql: str, n: int) -> str:
    out, i = [], 0
    for part in re.split(r'(%[s%])', sql):
        if part == '%s':
            i += 1
            out.append(f'${i}')
        elif part == '%%':
            out.append('%')
        else:
            out.append(part)
    if i != n:
        raise Error(f'expected {i} parameters, got {n}')
    return ''.join(out)


def _enc(v):
    if v is None:
        return None
    if isinstance(v, bool):
        return b't' if v else b'f'
    if isinstance(v, bytes):
        return v
    return str(v).encode()


class Cursor:
    def __init__(self, rows, rowcount=-1):
        self._rows, self._i = rows, 0
        self.lastrowid = None
        self.rowcount = rowcount

    def fetchone(self):
        if self._i < len(self._rows):
            self._i += 1
            return self._rows[self._i - 1]
        return None

    def fetchall(self):
        out, self._i = self._rows[self._i:], len(self._rows)
        return out


class Connection:
    def __init__(self, url: str):
        L = _libpq()
        self._c = L.PQconnectdb(_conninfo(url).encode())
        if L.PQstatus(self._c) != 0:
            msg = L.PQerrorMessage(self._c).decode(errors='replace')
            L.PQfinish(self._c)
            raise OperationalError(msg.strip())

    def execute(self, sql: str, params=()):
        L = _libpq()
        params = list(params or ())
        q = _params(sql, len(params)).encode()
        arr = (ctypes.c_char_p * max(1, len(params)))(*[_enc(p) for p in params]) if params else None
        res = L.PQexecParams(self._c, q, len(params), None, arr, None, None, 0)
        try:
            st = L.PQresultStatus(res)
            if st not in (1, 2):        # PGRES_COMMAND_OK, PGRES_TUPLES_OK
                state = L.PQresultErrorField(res, PG_DIAG_SQLSTATE)
                state = state.decode() if state else None
                msg = (L.PQresultErrorMessage(res) or L.PQerrorMessage(self._c) or b'').decode(errors='replace').strip()
                raise (IntegrityError if state and state.startswith('23') else Error)(msg, state)
            rows = []
            if st == 2:
                nf, nt = L.PQnfields(res), L.PQntuples(res)
                names = [L.PQfname(res, j).decode() for j in range(nf)]
                types = [L.PQftype(res, j) for j in range(nf)]
                for r in range(nt):
                    row = {}
                    for j in range(nf):
                        if L.PQgetisnull(res, r, j):
                            v = None
                        else:
                            raw = L.PQgetvalue(res, r, j).decode()
                            t = types[j]
                            v = int(raw) if t in _INT else float(raw) if t in _FLOAT else (raw == 't') if t == _BOOL else raw
                        row[names[j]] = v
                    rows.append(row)
            n = L.PQcmdTuples(res)
            return Cursor(rows, int(n) if n else (len(rows) if st == 2 else -1))
        finally:
            L.PQclear(res)

    def close(self):
        if self._c:
            _libpq().PQfinish(self._c)
            self._c = None


def connect(url: str, autocommit=True, row_factory=None):
    return Connection(url)
