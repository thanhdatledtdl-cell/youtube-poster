"""Test lớp Sheets: cache, batchGet/batchUpdate, gộp ghi API_KEYS, retry 429."""
import unittest
from unittest import mock
from poster.sheet import GSheetBook, SheetError, is_sheets_429

class _Resp:
    def __init__(self, code):
        self.status_code = code
        self.headers = {}

class FakeAPIError(Exception):
    def __init__(self, code, msg):
        super().__init__(msg)
        self.response = _Resp(code)

class FakeSS:
    def __init__(self, tabs):
        self.tabs = tabs
        self.calls = []
        self.fail_reads = 0
    def _name(self, rng):
        return rng.strip("'")
    def values_get(self, rng, params=None):
        self.calls.append(("get", rng))
        if self.fail_reads:
            self.fail_reads -= 1
            raise FakeAPIError(429, "Quota exceeded for quota metric 'Read requests' "
                               "for consumer, sheets.googleapis.com")
        name = self._name(rng)
        if name not in self.tabs:
            raise FakeAPIError(400, f"Unable to parse range: {rng}")
        return {"values": self.tabs[name]}
    def values_batch_get(self, ranges, params=None):
        self.calls.append(("batch_get", tuple(ranges)))
        out = []
        for rng in ranges:
            name = self._name(rng)
            if name not in self.tabs:
                raise FakeAPIError(400, f"Unable to parse range: {rng}")
            out.append({"range": rng, "values": self.tabs[name]})
        return {"valueRanges": out}
    def values_batch_update(self, body):
        self.calls.append(("batch_update", body))
        return {}
    def values_append(self, rng, params=None, body=None):
        self.calls.append(("append", rng, body))
        return {"updates": {"updatedRange": f"{rng}!A9:B9"}}

def make_book():
    ss = FakeSS({
        "CONFIG": [["ID", "Active"], ["P_DAI", "TRUE"]],
        "API_KEYS": [["Key", "Da_dung", "Nghi_den"], ["k1", 1, ""], ["k2", 0, ""]],
        "THEO_DOI": [["Thoi_gian", "Ket_qua"], ["t", "Done"]],
    })
    return GSheetBook("sheet-id", ss=ss), ss

class TestSheet(unittest.TestCase):
    def test_preload_cache_va_gop_ghi(self):
        book, ss = make_book()
        book.preload(["CONFIG", "API_KEYS", "THEO_DOI"])
        self.assertEqual([c[0] for c in ss.calls], ["batch_get"])  # 1 request đọc
        book.read("CONFIG")
        book.read("API_KEYS")
        self.assertEqual(len(ss.calls), 1)  # đọc lại lấy cache, không tốn quota
        # Ghi API_KEYS được gộp, chưa gửi ngay nhưng cache đã cập nhật.
        book.update("API_KEYS", 2, {"Da_dung": 2})
        book.update("API_KEYS", 3, {"Nghi_den": "2026-12-19 12:00:00"})
        self.assertEqual(len(ss.calls), 1)
        _, rows = book.read("API_KEYS")
        self.assertEqual(rows[0]["Da_dung"], 2)
        book.flush()
        self.assertEqual(ss.calls[-1][0], "batch_update")  # 1 request ghi cho cả lô
        self.assertEqual(len(ss.calls[-1][1]["data"]), 2)
        # Append không tốn request đọc cột A.
        book.append("THEO_DOI", {"Thoi_gian": "t2", "Ket_qua": "Done"})
        self.assertEqual([c[0] for c in ss.calls].count("get"), 0)
        _, rows = book.read("THEO_DOI")
        self.assertEqual(rows[-1]["Ket_qua"], "Done")
    def test_retry_429_roi_thanh_cong(self):
        book, ss = make_book()
        ss.fail_reads = 1
        with mock.patch("poster.sheet.time.sleep"), mock.patch("poster.sheet.random.uniform", return_value=0):
            _, rows = book.read("CONFIG")
        self.assertEqual(rows[0]["ID"], "P_DAI")
        self.assertEqual(book.stats["retry"], 1)
    def test_is_sheets_429(self):
        self.assertTrue(is_sheets_429(FakeAPIError(429, "Quota exceeded Read requests sheets.googleapis.com")))
        self.assertFalse(is_sheets_429(FakeAPIError(429, "Gemini rate limit")))
        self.assertFalse(is_sheets_429(FakeAPIError(500, "Quota exceeded sheets")))
    def test_preload_tab_thieu_khong_sap_ca_lo(self):
        book, ss = make_book()
        book.preload(["CONFIG", "TAB_CHUA_CO"])  # batchGet lỗi -> đọc riêng, bỏ qua tab thiếu
        _, rows = book.read("CONFIG")
        self.assertEqual(rows[0]["ID"], "P_DAI")
        with self.assertRaises(SheetError):
            book.read("TAB_CHUA_CO")

    def test_book_co_creds_va_thuoc_tinh_ket_noi(self):
        # Chống tái phát 19/12/2026: bản sửa runner thiếu book.creds làm fail 5 khung.
        creds = object()
        book = GSheetBook("sheet-id", creds=creds, ss=FakeSS({"CONFIG": [["ID"], ["P_DAI"]]}))
        self.assertIs(book.creds, creds)
        for attr in ("creds", "ss", "sheet_id", "stats"):
            self.assertTrue(hasattr(book, attr), attr)
if __name__ == "__main__":    unittest.main()
