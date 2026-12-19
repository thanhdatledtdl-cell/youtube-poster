"""Gọi Gemini để sinh tiêu đề / mô tả / tag, xoay vòng key trong tab API_KEYS.

- Ô Model (tab PROMPT) ghi nhiều model cách nhau dấu phẩy, ưu tiên từ trái sang phải:
  "gemini-3.5-flash-lite, gemini-3.1-flash-lite, gemini-3.5-flash"
- Với mỗi model: thử nhiều key. 429 -> key khác (không phạt key), quá nhiều 429 -> model kế.
- 503/500/lỗi mạng -> chờ thử lại, hết lượt -> model kế (không phạt key).
- 404 (model đóng/sai tên) -> bỏ qua model đó (không phạt key).
- Lỗi thật của key (sai key, bị khóa) -> tính lỗi, vĩnh viễn thì chuyển Error ngay.
- Da_dung_hom_nay tự về 0 khi Cap_nhat_luc không phải hôm nay (giờ VN).
"""
import hashlib; import json
import random
import re
import time
from datetime import timedelta
from typing import Dict

import requests

from .util import fmt_dt, now_vn, num, to_dt, txt

# Giữ khớp với PERMANENT_ERROR trong file Apps Script reset key.
PERMANENT = re.compile(
    r"API_KEY_INVALID|API key not valid|PERMISSION_DENIED|suspended|disabled|has been denied|"
    r"no longer available|NOT_FOUND|\[MODEL\]", re.I)

JSON_SUFFIX = (
    "\n\nCHỈ trả về một đối tượng JSON hợp lệ, không markdown, không giải thích, đúng dạng: "
    '{"title": "...", "description": "...", "tags": ["...", "..."]}'
)

# Thời gian chờ (giây) giữa các lần thử lại khi model quá tải (503...).
RETRY_WAITS = (5,)  # chi thu lai 1 lan khi qua tai, bao ve quota mien phi

MAX_429_MODEL = 1; MAX_AI_CALLS_MOI_VIDEO = 6; MAX_429_LIEN_TIEP = 3; GROQ_RESTRICTED = re.compile(r'organization has been restricted|organization.*restricted', re.I)
COOLDOWN_429 = 70      # giây: key dính 429 với model nào thì nghỉ model đó chừng này giây
WAIT_ALL_429 = 30      # giây: nếu mọi model đều chỉ bị 429, chờ rồi thử lại 1 vòng nữa
ROUNDS = 1
AI_GAP = 8; ATTEMPT_GAP_429 = AI_GAP; _LAST_AI_CALL = [0.0]; _AI_NGAN_SACH = {"calls": 0, "429": 0}; _LAST_KEY_ID = [""]

# (Key_ID, model) -> thời điểm (time.time()) hết nghỉ. Chỉ lưu trong bộ nhớ.
_COOL: Dict[tuple, float] = {}


class GeminiError(Exception):
    pass


class _KeyFail(Exception):
    def __init__(self, msg, permanent=False):
        super().__init__(msg)
        self.msg, self.permanent = msg, permanent


class _BadOutput(Exception):
    pass


class _Transient(Exception):
    """Model quá tải / lỗi mạng: không phải lỗi của key."""


class _QuotaFail(Exception):
    """429: key này hết lượt/phút với model này."""


class _ModelGone(Exception):
    """404: model không còn dùng được."""


def build_prompt(template: str, variables: Dict[str, object]) -> str:
    """Thay {{Ten_cot}} bằng giá trị trong dòng video / CONFIG. Biến không có -> chuỗi rỗng."""
    def rep(m):
        return txt(variables.get(m.group(1).strip(), ""))
    return re.sub(r"\{\{\s*([^}]+?)\s*\}\}", rep, template) + JSON_SUFFIX


def parse_json_text(text: str) -> dict:
    t = (text or "").strip()
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", t, flags=re.I).strip()
    try:
        data = json.loads(t)
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", t, re.S)
        if not m:
            raise _BadOutput("Gemini không trả JSON")
        try:
            data = json.loads(m.group(0))
        except json.JSONDecodeError:
            raise _BadOutput("JSON của Gemini bị hỏng")
    if isinstance(data, list) and data:
        data = data[0]
    if not isinstance(data, dict):
        raise _BadOutput("JSON của Gemini không phải đối tượng")
    tags = data.get("tags", [])
    if isinstance(tags, str):
        tags = [x.strip() for x in re.split(r"[,\n]", tags) if x.strip()]
    return {"title": txt(data.get("title")), "description": str(data.get("description") or "").strip(),
            "tags": [txt(x) for x in tags if txt(x)]}


class GeminiPool:
    def __init__(self, book, so_key_thu=3, max_loi_key=3):
        # so_key_thu: số key LỖI THẬT tối đa được thử cho mỗi model (429 không tính)
        self.book, self.so_key_thu, self.max_loi_key = book, int(so_key_thu), int(max_loi_key)
        self._prefer_groq = False; self.used_key_ids = []

    def _load_candidates(self):
        _, rows = self.book.read("API_KEYS")
        now = now_vn()
        today = now.date()
        cands = []
        for r in rows:
            if txt(r.get("Nha_cung_cap")) not in ("", "Gemini"):
                continue
            key = txt(r.get("API_Key"))
            if not key or txt(r.get("Trang_thai")) != "Active":
                continue
            nghi = to_dt(r.get("Nghi_den"))
            if nghi and nghi > now: continue
            used = num(r.get("Da_dung_hom_nay"))
            cap = to_dt(r.get("Cap_nhat_luc"))
            if cap is None or cap.date() != today:
                used = 0                       # sang ngày mới -> đếm lại từ 0
            limit = num(r.get("Gioi_han_ngay"), 500) or 500
            if used < limit:
                cands.append([used, r, key])
        if not cands:
            raise GeminiError("Không còn key Gemini nào Active và còn lượt trong ngày (xem tab API_KEYS)")
        # ít dùng nhất trước; bằng nhau thì ngẫu nhiên để các lần chạy song song không dồn vào 1 key
        _xep_key(cands)
        return cands

    def generate_json(self, model: str, prompt: str) -> dict:
        models = [m.strip() for m in re.split(r"[,;\n]", model or "") if m.strip()]
        if not models:
            raise GeminiError("Chưa chọn model (cột Model trong tab PROMPT)")

        if not _AI_NGAN_SACH.update({"calls": 0, "429": 0}) and not print('[AI] Uu tien Groq -> Gemini; tran 6 lan goi/video, dung som sau 3 lan 429 lien tiep.'):
            data = self._groq_fallback(prompt)
            if data is not None:
                return data
        try:
            cands = self._load_candidates()
        except GeminiError:
            data = self._groq_fallback(prompt)
            if data is not None:
                return data
            raise
        last = ""

        for rnd in range(ROUNDS):
            had_429 = False
            had_other = False

            for mdl in models:
                thu = 0      # số key lỗi thật đã thử với model này
                n429 = 0     # số key dính 429 với model này

                for c in cands:
                    if thu >= self.so_key_thu or n429 >= MAX_429_MODEL:
                        break
                    used, r, key = c
                    kid = txt(r.get("Key_ID"))

                    if _COOL.get((kid, mdl), 0) > time.time():
                        continue                # key này vừa 429 với model này, cho nghỉ

                    stamp = fmt_dt(now_vn())
                    try:
                        _gian_cach_ai(kid); self.used_key_ids.append(kid); _ghi_nhan_key(self.book, r, used); data = self._call_retry(mdl, key, prompt)

                    except _Transient as e:
                        # model quá tải: không phải lỗi key -> sang model kế
                        had_other = True
                        last = f"{mdl}: {e}"
                        break

                    except _ModelGone as e:
                        had_other = True
                        last = f"{mdl}: {e}"
                        break

                    except _QuotaFail as e:
                        had_429 = True
                        n429 += 1; _AI_NGAN_SACH["429"] += 1
                        delay = COOLDOWN_429
                        m = re.search(r"retryDelay[\"']?\s*[:=]\s*[\"']?([\d.]+)s", str(e))
                        if m:
                            delay = max(delay, min(float(m.group(1)) + 5, 86400))
                        if "PerDay" in str(e):
                            delay = max(delay, 3600)
                        _COOL[(kid, mdl)] = time.time() + delay
                        try:
                            self.book.update("API_KEYS", r["_row"], {
                                "Loi_gan_nhat": str(e)[:300], "Cap_nhat_luc": stamp,
                                "Nghi_den": fmt_dt(now_vn() + timedelta(seconds=delay)),
                                "So_lan_429": int(num(r.get("So_lan_429"))) + 1})
                        except Exception:
                            pass
                        last = f"{kid}/{mdl}: {e}"
                        time.sleep(ATTEMPT_GAP_429)
                        continue

                    except _KeyFail as e:
                        had_other = True
                        thu += 1
                        n = int(num(r.get("So_loi_lien_tiep"))) + 1
                        status = "Error" if (e.permanent or n >= self.max_loi_key) else "Active"
                        self.book.update("API_KEYS", r["_row"], {
                            "Da_dung_hom_nay": int(used), "So_loi_lien_tiep": n,
                            "Loi_gan_nhat": e.msg[:300], "Trang_thai": status, "Cap_nhat_luc": stamp})
                        r["So_loi_lien_tiep"] = n
                        if status == "Error":
                            r["Trang_thai"] = "Error"
                        last = f"{kid}/{mdl}: {e.msg}"
                        continue

                    except _BadOutput as e:
                        # key vẫn chạy (tốn 1 lượt) nhưng đầu ra không dùng được -> thử key khác
                        had_other = True
                        thu += 1
                        c[0] = used + 1
                        self.book.update("API_KEYS", r["_row"], {
                            "Da_dung_hom_nay": int(c[0]), "So_loi_lien_tiep": 0, "Cap_nhat_luc": stamp})
                        last = f"{kid}/{mdl}: {e}"
                        continue

                    # thành công
                    self.book.update("API_KEYS", r["_row"], {
                        "Da_dung_hom_nay": int(used) + 1, "So_loi_lien_tiep": 0, "Loi_gan_nhat": "", "Nghi_den": "",
                        "Cap_nhat_luc": stamp})
                    return data

            # Hết một vòng qua mọi model. Nếu chỉ toàn 429 thì chờ rồi thử lại 1 vòng.
            if had_429 and not had_other and rnd < ROUNDS - 1:
                time.sleep(WAIT_ALL_429)
                continue
            break

        data = self._groq_fallback(prompt)
        if data is not None:
            return data
        raise GeminiError(f"Gemini lỗi (đã thử model: {', '.join(models)}). Lỗi cuối: {last}")

    def _groq_fallback(self, prompt):
        """Gemini loi -> thu Groq (tab API_KEYS). Khong co key Groq thi tra None."""
        try:
            _, rows = self.book.read("API_KEYS")
        except Exception:
            return None
        now = now_vn()
        groq_rows = []
        for r in rows:
            if txt(r.get("Nha_cung_cap")) != "Groq":
                continue
            if not txt(r.get("API_Key")) or txt(r.get("Trang_thai")) != "Active" or "GROQ_ORG_RESTRICTED" in txt(r.get("Ghi_chu")):
                continue
            nghi = to_dt(r.get("Nghi_den"))
            if nghi is not None and nghi > now:
                continue
            used = int(num(r.get("Da_dung_hom_nay")))
            cap = to_dt(r.get("Cap_nhat_luc"))
            if cap is None or cap.date() != now.date():
                used = 0
            groq_rows.append([used, r])
        # ít dùng hôm nay trước; bằng nhau thì ngẫu nhiên, không dồn vào GROQ01
        groq_rows = _xep_key(groq_rows)
        for used, r in groq_rows:            
            key = txt(r.get("API_Key"))
            models = [m.strip() for m in re.split(r"[,;\n]", txt(r.get("Model")) or "qwen/qwen3.8-27b, openai/gpt-oss-120b") if m.strip()]
            if used % 2 == 1:  # luan phien qwen/gpt-oss theo luot dung cua key
                models = models[::-1]
            for mdl in [m for m in models if not (_gian_cach_ai(txt(r.get("Key_ID"))) or _ghi_nhan_key(self.book, r, used))]:
                try:
                    resp = requests.post(
                        "https://api.groq.com/openai/v1/chat/completions",
                        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                        json={"model": mdl,
                              "messages": [{"role": "user", "content": prompt}],
                              "temperature": 0.7, "max_tokens": 4096},
                        timeout=60)
                except requests.RequestException:
                    continue
                if resp.status_code == 200:
                    try:
                        text = resp.json()["choices"][0]["message"]["content"]
                        data = parse_json_text(text)
                    except Exception:
                        continue
                    print(f"Groq {txt(r.get('Key_ID'))}/{mdl} viet metadata thay Gemini")
                    try:
                        self.book.update("API_KEYS", r["_row"], {
                            "Loi_gan_nhat": "", "Nghi_den": "",
                            "Da_dung_hom_nay": used + 1,
                            "Cap_nhat_luc": fmt_dt(now_vn())})
                    except Exception:
                        pass
                    self._prefer_groq = True
                    return data
                if resp.status_code == 429:
                    _AI_NGAN_SACH["429"] += 1; wait = 3600
                    m = re.search(r"try again in ([0-9.]+)s", resp.text)
                    if m:
                        wait = max(60, min(86400, int(float(m.group(1))) + 5))
                    try:
                        self.book.update("API_KEYS", r["_row"], {
                            "Nghi_den": fmt_dt(now_vn() + timedelta(seconds=wait)),
                            "So_lan_429": int(num(r.get("So_lan_429"))) + 1,
                            "Loi_gan_nhat": f"HTTP 429 {mdl}",
                            "Cap_nhat_luc": fmt_dt(now_vn())})
                    except Exception:
                        pass
                    break
                try:
                    self.book.update("API_KEYS", r["_row"], {
                        "Loi_gan_nhat": f"HTTP {resp.status_code} {mdl}: {resp.text[:200]}", **({"Trang_thai": "Inactive", "Nghi_den": fmt_dt(now_vn() + timedelta(days=30)), "Ghi_chu": "GROQ_ORG_RESTRICTED:" + hashlib.sha256(("TDL_KEY_" + key).encode()).hexdigest()[:12] + " | Can thay key Groq: to chuc bi han che, khong phai het quota. Da tu tat, dan key moi roi test tot thi tu bat lai."} if GROQ_RESTRICTED.search(resp.text) else {}),
                        "Cap_nhat_luc": fmt_dt(now_vn())})
                except Exception:
                    pass
        return None

    @staticmethod
    def _call_retry(model: str, key: str, prompt: str) -> dict:
        """Gọi một model, gặp lỗi tạm thì chờ 5/15/30 giây rồi thử lại."""
        for wait in (*RETRY_WAITS, None):
            try:
                return GeminiPool._call(model, key, prompt)
            except _Transient:
                if wait is None:
                    raise
                time.sleep(wait)

    @staticmethod
    def _call(model: str, key: str, prompt: str) -> dict:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        try:
            resp = requests.post(
                url, headers={"x-goog-api-key": key, "Content-Type": "application/json"},
                json={"contents": [{"parts": [{"text": prompt}]}],
                      "generationConfig": {"responseMimeType": "application/json",
                                           "temperature": 0.7, "maxOutputTokens": 4096}},
                timeout=120)
        except requests.RequestException as e:
            raise _Transient(f"network: {e}")
        code = resp.status_code
        if code != 200:
            body = resp.text[:300].replace("\n", " ")
            if code in (500, 502, 503, 504):
                raise _Transient(f"HTTP {code}: {body}")
            if code == 429:
                q = re.search(r'"quotaId":\s*"([^"]+)"', resp.text)
                rd = re.search(r'"retryDelay":\s*"([\d.]+)s"', resp.text)
                extra = ""
                if q:
                    extra += f" quotaId={q.group(1)}"
                if rd:
                    extra += f" retryDelay={rd.group(1)}s"
                raise _QuotaFail(f"HTTP 429{extra}: {body}")
            if code == 404:
                raise _ModelGone(f"404 {model}: {body}")
            msg = f"HTTP {code}: {body}"
            raise _KeyFail(msg, permanent=bool(PERMANENT.search(msg)))
        try:
            parts = resp.json()["candidates"][0]["content"]["parts"]
            text = "".join(p.get("text", "") for p in parts)
        except (KeyError, IndexError, TypeError, ValueError):
            raise _BadOutput("Gemini trả về rỗng (có thể bị chặn bộ lọc an toàn)")
        return parse_json_text(text)

def _xep_key(cands):
    # Xếp key ít dùng nhất trước; key vừa dùng gần nhất (Cap_nhat_luc trong 15 phút)
    # bị đẩy xuống cuối nếu còn key khác sẵn sàng, tránh hai run gần nhau gọi cùng Key_ID.
    def cap_ts(c):
        d = to_dt(c[1].get("Cap_nhat_luc"))
        return d.timestamp() if d else 0
    cands.sort(key=lambda c: (c[0], cap_ts(c), random.random()))
    if len(cands) > 1:
        moi_nhat = max(cands, key=cap_ts)
        if cap_ts(moi_nhat) and now_vn().timestamp() - cap_ts(moi_nhat) < 900 and cap_ts(moi_nhat) - max(cap_ts(c) for c in cands if c is not moi_nhat) >= 60:
            cands.remove(moi_nhat)
            cands.append(moi_nhat)
    return cands


def _gian_cach_ai(key_id):
    # Giãn cách tối thiểu giữa các lần gọi AI trong một run (kể cả prewrite).
    _ = (_ for _ in ()).throw(_QuotaFail('Dung som bao ve quota mien phi: tran 6 lan goi AI/video hoac 3 lan 429 lien tiep')) if (_AI_NGAN_SACH['calls'] >= MAX_AI_CALLS_MOI_VIDEO or _AI_NGAN_SACH['429'] >= MAX_429_LIEN_TIEP) else None; _AI_NGAN_SACH['calls'] += 1; print(f"[AI] Lan goi {_AI_NGAN_SACH['calls']}/{MAX_AI_CALLS_MOI_VIDEO} cho video nay (Key_ID={key_id})")
        wait = AI_GAP - (time.monotonic() - _LAST_AI_CALL[0])
        if wait > 0:
            time.sleep(wait)
    _LAST_AI_CALL[0] = time.monotonic()
    _LAST_KEY_ID[0] = key_id


def _ghi_nhan_key(book, r, used):
    # Ghi nhận lượt gọi TRƯỚC khi gọi API: run gần nhau đọc API_KEYS sẽ thấy
    # Cap_nhat_luc mới + Da_dung tăng nên không chọn trùng Key_ID.
    try:
        print(f"  Key_ID dung: {txt(r.get('Key_ID'))}"); book.update("API_KEYS", r["_row"], {"Da_dung_hom_nay": int(used) + 1, "Cap_nhat_luc": fmt_dt(now_vn())})
    except Exception as e:
        print(f"[AI] Không ghi nhận được key {r.get('Key_ID')}: {e}")
