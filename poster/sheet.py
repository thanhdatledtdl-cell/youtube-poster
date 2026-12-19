"""Đọc/ghi Google Sheet — tiết kiệm quota đọc (429) và tự thử lại khi quá tải.

Nguyên tắc (sửa lỗi 429 quota đọc ngày 19/12/2026):
- Cache mỗi tab trong 1 lần chạy: đọc lại cùng tab không tốn request nữa
  (trước đây _locate/_prewrite/API_KEYS đọc lại nhiều lần trong 1 run).
- preload() đọc nhiều tab bằng 1 request values:batchGet.
- Không tra worksheet metadata (mỗi lần tra là 1 request đọc): dùng thẳng
  values API theo tên tab.
- Ghi API_KEYS được gộp (Da_dung/Nghi_den...) và flush() bằng 1 request
  values:batchUpdate cuối mỗi đường ống; khóa/Done/trạng thái video ghi ngay.
- Mọi request bọc retry backoff + jitter khi 429/500/502/503, tôn trọng
  Retry-After/retryDelay, có ngân sách chờ tối đa cho cả run để không
  kéo dài run chen khung đăng sau.
"""
import atexit
import json
import os
import random
import re
import time

import gspread
from google.oauth2.service_account import Credentials

from .util import txt

SCOPES = ["https://www.googleapis.com/auth/spreadsheets",
          "https://www.googleapis.com/auth/drive.readonly"]
RETRY_CODES = (429, 500, 502, 503)
# Tab ghi gộp cuối đường ống (flush): cập nhật key không cần ghi từng lần,
# cache trong run vẫn phản ánh ngay để xoay key đúng.
DEFER_TABS = {"API_KEYS"}


class SheetError(Exception):
    pass


def _status(e):
    resp = getattr(e, "response", None)
    code = getattr(resp, "status_code", None)
    if code:
        return int(code)
    code = getattr(e, "code", None)
    return int(code) if isinstance(code, int) else None


def is_sheets_429(e):
    """True nếu lỗi là 429 quota của Sheets (không lẫn 429 của Gemini/Groq)."""
    if _status(e) != 429:
        return False
    s = str(e).lower()
    return ("sheets" in s or "quota" in s or "read requests" in s
            or "write requests" in s)


def _retry_after(e):
    resp = getattr(e, "response", None)
    headers = getattr(resp, "headers", None) or {}
    try:
        return float(headers.get("Retry-After"))
    except (TypeError, ValueError):
        pass
    m = re.search(r'"retryDelay"\s*:\s*"([0-9.]+)s"', str(e))
    return float(m.group(1)) if m else None


def rows_from_values(vals):
    if not vals:
        return [], []
    headers = [txt(h) for h in vals[0]]
    while headers and not headers[-1]:
        headers.pop()
    rows = []
    for i, r in enumerate(vals[1:], start=2):
        if not any(txt(c) for c in r):
            continue
        d = {h: (r[j] if j < len(r) else "")
             for j, h in enumerate(headers) if h}
        d["_row"] = i
        rows.append(d)
    return headers, rows


def _q(name):
    return "'" + str(name).replace("'", "''") + "'"


def _col(i):
    s = ""
    i += 1
    while i:
        i, r = divmod(i - 1, 26)
        s = chr(65 + r) + s
    return s


class BookBase:
    email = ""

    def read(self, name):
        raise NotImplementedError

    def update(self, name, row, fields):
        raise NotImplementedError

    def append(self, name, fields):
        raise NotImplementedError

    def preload(self, names):
        """Đọc trước nhiều tab bằng 1 request (fake trong test: không làm gì)."""

    def flush(self):
        """Ghi gộp các cập nhật đã hoãn (API_KEYS)."""

    def stats_line(self):
        return ""


class GSheetBook(BookBase):
    def __init__(self, sheet_id, sa_info=None, ss=None, creds=None):
      
        self._cache = {}    # tên tab -> (headers, rows)
        self._index = {}    # tên tab -> {_row: dict dòng}
        self._pending = {}  # (tab, row) -> fields chờ flush()
        self.sheet_id = sheet_id; self.creds = creds; self.stats = {"read": 0, "write": 0, "retry": 0}
        self._budget = float(os.environ.get("SHEETS_RETRY_BUDGET_S", "200"))
        self._last_call = 0.0
        atexit.register(self._flush_quiet)
        if ss is not None:  # test tiêm spreadsheet giả
            self.ss = ss
            self.email = ""
            return
        if isinstance(sa_info, str):
            sa_info = json.loads(sa_info)
        self.email = sa_info.get("client_email", "")
        self.creds = Credentials.from_service_account_info(sa_info, scopes=SCOPES)
        gc = gspread.authorize(self.creds)
        try:
            self.ss = self._call(lambda: gc.open_by_key(sheet_id), "read")
        except gspread.SpreadsheetNotFound:
            raise SheetError(f"Không mở được Sheet {sheet_id} "
                             f"(đã chia sẻ cho {self.email} chưa?)")
        except gspread.exceptions.APIError as e:
            if _status(e) == 429:
                raise  # giữ nguyên để nhận diện lỗi quota 429
            raise SheetError(f"Lỗi mở Sheet: {e}")

    # --- gọi API có giãn nhịp + retry -------------------------------------
    def _call(self, fn, kind):
        attempt = 0
        while True:
            gap = 0.25 - (time.monotonic() - self._last_call)
            if gap > 0:
                time.sleep(gap)
            self._last_call = time.monotonic()
            self.stats[kind] += 1
            try:
                return fn()
            except Exception as e:
                code = _status(e)
                if code not in RETRY_CODES or attempt >= 5:
                    raise
                wait = max(_retry_after(e) or 0.0, min(60.0, 6.0 * (2 ** attempt)))
                wait += random.uniform(0, 3)  # jitter: 2 hệ không dồn cùng nhịp
                if wait > self._budget:
                    raise
                self._budget -= wait
                self.stats["retry"] += 1
                print(f"  Sheets {code}: chờ {wait:.0f}s rồi thử lại "
                      f"(ngân sách chờ còn {self._budget:.0f}s)...", flush=True)
                time.sleep(wait)
                attempt += 1

    def _store(self, name, vals):
        headers, rows = rows_from_values(vals)
        self._cache[name] = (headers, rows)
        self._index[name] = {r["_row"]: r for r in rows}
        for (tab, row), fields in self._pending.items():
            if tab == name and row in self._index[name]:
                self._index[name][row].update(fields)
        return headers, rows

    # --- đọc ---------------------------------------------------------------
    def read(self, name, fresh=False):
        if not fresh and name in self._cache:
            return self._cache[name]
        try:
            res = self._call(lambda: self.ss.values_get(
                _q(name), params={"valueRenderOption": "UNFORMATTED_VALUE"}), "read")
        except Exception as e:
            if _status(e) == 400 and "parse range" in str(e).lower():
                raise SheetError(f"Không thấy tab '{name}' trong Sheet")
            raise
        return self._store(name, res.get("values") or [])

    def preload(self, names):
        todo = []
        for n in names:
            if n and n not in self._cache and n not in todo:
                todo.append(n)
        if not todo:
            return
        if len(todo) == 1:
            self.read(todo[0])
            return
        try:
            res = self._call(lambda: self.ss.values_batch_get(
                [_q(n) for n in todo],
                params={"valueRenderOption": "UNFORMATTED_VALUE"}), "read")
        except Exception as e:
            if _status(e) in RETRY_CODES:
                raise
            # 1 tab lỗi (vd chưa tạo) không được kéo sập cả lô: đọc riêng từng tab,
            # tab thật sự cần mà thiếu sẽ báo lỗi rõ khi read() tới nó.
            print(f"  Sheets batchGet lỗi ({e}); đọc từng tab dự phòng.", flush=True)
            for n in todo:
                try:
                    self.read(n)
                except Exception as e2:
                    if _status(e2) in RETRY_CODES or is_sheets_429(e2):
                        raise
                    print(f"  Sheets: chưa đọc được tab {n} ({e2}).", flush=True)
            return
        for n, vr in zip(todo, res.get("valueRanges") or []):
            self._store(n, vr.get("values") or [])
        for n in todo:
            if n not in self._cache:
                self.read(n)

    # --- ghi ---------------------------------------------------------------
    def _write(self, data):
        if data:
            self._call(lambda: self.ss.values_batch_update(
                {"valueInputOption": "RAW", "data": data}), "write")

    def _data(self, name, row, fields):
        headers, _ = self.read(name)
        data = []
        for k, v in fields.items():
            if k not in headers:
                raise SheetError(f"Tab '{name}' thiếu cột '{k}'")
            data.append({"range": f"{_q(name)}!{_col(headers.index(k))}{row}",
                         "values": [[v]]})
        return data

    def update(self, name, row, fields):
        if not fields:
            return
        data = self._data(name, row, fields)
        cached = self._index.get(name, {}).get(row)
        if cached is not None:  # cache phản ánh ngay, lần đọc sau không cần API
            cached.update(fields)
        if name in DEFER_TABS:
            self._pending.setdefault((name, row), {}).update(fields)
            return
        self._write(data)

    def flush(self):
        if not self._pending:
            return
        data = []
        for (name, row), fields in self._pending.items():
            data += self._data(name, row, fields)
        self._write(data)
        self._pending.clear()

    def append(self, name, fields):
        headers, rows = self.read(name)
        values = [fields.get(h, "") for h in headers]
        # values:append để server tự tìm cuối bảng: không tốn request đọc cột A
        # và không ghi đè nếu bảng vừa dài thêm bởi tiến trình khác.
        res = self._call(lambda: self.ss.values_append(
            _q(name),
            params={"valueInputOption": "RAW", "insertDataOption": "INSERT_ROWS"},
            body={"values": [values]}), "write")
        row_no = max([r["_row"] for r in rows], default=1) + 1
        m = re.search(r"![A-Z]+(\d+)",
                      str((res.get("updates") or {}).get("updatedRange", "")))
        if m:
            row_no = int(m.group(1))
        d = dict(zip(headers, values))
        d["_row"] = row_no
        rows.append(d)
        self._index.setdefault(name, {})[row_no] = d

    def _flush_quiet(self):
        try:
            self.flush()
        except Exception as e:
            print(f"::error::Không ghi gộp được API_KEYS cuối run: {e}", flush=True)

    def stats_line(self):
        s = self.stats
        return (f"Sheets: {s['read']} request đọc, {s['write']} request ghi, "
                f"{s['retry']} lần thử lại 429/5xx")
