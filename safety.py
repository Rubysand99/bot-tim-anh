"""
safety.py
Chặn chủ đề / từ khoá / pin nhắm vào trẻ vị thành niên. Áp dụng khi thêm-sửa
chủ đề, khi hiển thị chủ đề và khi crawl.

Chỉ đọc được CHỮ, không nhìn được nội dung ảnh — không thay thế việc admin tự
kiểm tra kho. Cố ý chặn rộng: thà loại nhầm còn hơn để lọt.
"""

import re
import unicodedata

_BLOCKED = re.compile(
    r"(?<![a-z0-9])("
    r"loli(con|ta)?|shota(con)?|(pre)?teen(s|ager|agers|age)?|under[ -]?age[d]?|minors?|"
    r"child(ren|like)?|kids?|(little|young|small) (girl|boy)s?|school[ -]?(girl|boy|kid)s?|"
    r"(elementary|middle|high|primary|junior) school|"
    r"hoc sinh|nu sinh|nam sinh|tre em|tre con|be gai|be trai|em be|thieu nhi|thieu nien|"
    r"vi thanh nien|tieu hoc|mau giao"
    r")(?![a-z0-9])"
)


def _normalize(text: str) -> str:
    """Chữ thường, bỏ dấu tiếng Việt, gạch/gạch dưới coi như khoảng trắng."""
    text = unicodedata.normalize("NFD", str(text).lower().replace("đ", "d"))
    text = "".join(c for c in text if unicodedata.category(c) != "Mn")
    return re.sub(r"[\s_-]+", " ", text)


def is_unsafe_text(*texts) -> bool:
    return any(_BLOCKED.search(_normalize(t)) for t in texts if t)


def is_unsafe_category(slug: str, info: dict) -> bool:
    keywords = info.get("keywords") or [info.get("keyword")]
    return is_unsafe_text(slug, info.get("label"), *keywords)


UNSAFE_CATEGORY_TEXT = "⛔ Không thêm được: bot không nhận chủ đề hoặc từ khoá liên quan đến trẻ vị thành niên."
