# Category ảnh giờ KHÔNG còn cấu hình sẵn trong code nữa — toàn bộ chủ đề
# sống trong MongoDB, thêm/sửa/xoá/gộp hoàn toàn qua lệnh Discord
# (/addcategory, /editcategory, /removecategory, /mergecategory). Để trống
# dict này — không thêm category trực tiếp vào đây nữa.
#
# "keywords" = DANH SÁCH từ khóa search Pinterest khi crawl (1 category có
#              thể gộp nhiều từ khóa, vd category "cá" có thể crawl bằng
#              cả "cá heo" lẫn "cá mập" — ảnh crawl được từ mọi từ khóa đều
#              lưu chung dưới 1 category, không phân biệt từ khóa nào tìm ra).
# "nsfw" = True nếu chủ đề chỉ nên hiển thị ở kênh Discord đã đánh dấu
#          Age-Restricted (nsfw).
CATEGORIES = {}

# Danh sách chủ đề cũ đã được gỡ (v1.19.0); giữ biến rỗng cho /migratecategories.
_LEGACY_STATIC_CATEGORIES = {}


def get_keywords(info: dict) -> list:
    """
    Chuẩn hoá danh sách từ khóa của 1 category — dùng CHUNG cho bot.py và
    crawl_job.py để 2 nơi không bị lệch cách đọc. Ưu tiên "keywords" (danh
    sách, format mới), fallback về "keyword" (chuỗi đơn, format cũ) để
    tương thích ngược với category custom đã lưu trong MongoDB TỪ TRƯỚC khi
    có tính năng nhiều từ khóa — không cần migrate dữ liệu cũ thủ công.
    Luôn trả về list không rỗng (trừ khi category thật sự thiếu cả 2 field).
    """
    keywords = info.get("keywords")
    if keywords:
        return list(keywords)
    single = info.get("keyword")
    if single:
        return [single]
    return []


def keywords_display(info: dict) -> str:
    """Chuỗi hiển thị các từ khóa, dùng cho /stats, xác nhận /addcategory..."""
    return ", ".join(get_keywords(info)) or "(chưa có từ khóa)"
