"""
db.py
Kết nối MongoDB dùng chung cho crawl_job.py (crawler) và bot.py (bot).
Dùng chung Atlas cluster với Rudeus Bot, nhưng tách riêng database
"pinterest_bot" để không đụng vào dữ liệu của bot kia.
"""

import functools
import logging
import os
import random
import time
from datetime import datetime, timedelta, timezone

from pymongo import MongoClient, ASCENDING, ReturnDocument
from pymongo.errors import DuplicateKeyError

logger = logging.getLogger("db")

# Ngưỡng (ms) để coi 1 lệnh Mongo là "chậm" và log cảnh báo — giúp chẩn đoán
# khi nghi ngờ MongoDB Atlas (hoặc độ trễ mạng Railway<->Atlas) là nguyên nhân
# timeout/lag ở bot, thay vì đoán mò. Chỉnh số này nếu thấy log ồn quá hoặc
# muốn bắt cả những lệnh chỉ hơi chậm.
SLOW_QUERY_THRESHOLD_MS = 500


def _timed(func):
    """Đo thời gian chạy 1 hàm DB, log WARNING nếu vượt ngưỡng SLOW_QUERY_THRESHOLD_MS."""
    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        start = time.monotonic()
        try:
            return func(*args, **kwargs)
        finally:
            elapsed_ms = (time.monotonic() - start) * 1000
            if elapsed_ms >= SLOW_QUERY_THRESHOLD_MS:
                logger.warning(f"[Mongo chậm] {func.__name__} mất {elapsed_ms:.0f}ms")
    return wrapper

DB_NAME = "pinterest_bot"
COLLECTION_NAME = "images"
CUSTOM_CATEGORIES_COLLECTION = "custom_categories"
META_COLLECTION = "meta"
PAGINATOR_SESSIONS_COLLECTION = "paginator_sessions"
SHOWCASE_BOARDS_COLLECTION = "showcase_boards"
GUILD_CONFIGS_COLLECTION = "guild_configs"
BLOCKED_IMAGES_COLLECTION = "blocked_images"  # _id = image_url, không bao giờ crawl lại

# Phiên xem ảnh (paginator_sessions) tự xoá sau chừng này ngày KỂ TỪ LẦN TƯƠNG
# TÁC CUỐI (updated_at, được làm mới mỗi lần bấm Trước/Sau) — trước đây không
# bao giờ được dọn nên collection phình mãi (Atlas free chỉ 512MB). Nút trên
# tin nhắn cũ hơn mức này sẽ báo "không tìm thấy dữ liệu phiên", dùng lại
# /img là được. KHÔNG áp dụng cho showcase_boards (bảng giới thiệu phải sống mãi).
SESSION_TTL_DAYS = 90

_client = None
_db = None


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


@_timed
def get_db():
    """Lazy-connect, chỉ tạo connection 1 lần rồi tái sử dụng."""
    global _client, _db
    if _db is None:
        uri = os.getenv("MONGO_URI")
        if not uri:
            raise RuntimeError("Chưa thiết lập biến môi trường MONGO_URI")
        _client = MongoClient(uri, tz_aware=True, tzinfo=timezone.utc)
        _db = _client[DB_NAME]
        collection = _db[COLLECTION_NAME]
        # unique index: tránh crawler lưu trùng cùng 1 ảnh nhiều lần
        collection.create_index([("image_url", ASCENDING)], unique=True)
        # index hỗ trợ query theo category + trạng thái đã gửi
        collection.create_index([("category", ASCENDING), ("last_sent_at", ASCENDING)])
        # TTL dọn phiên xem ảnh cũ — lỗi ở đây không được làm hỏng khởi động bot.
        try:
            _db[PAGINATOR_SESSIONS_COLLECTION].create_index(
                [("updated_at", ASCENDING)],
                expireAfterSeconds=SESSION_TTL_DAYS * 24 * 3600,
                name="paginator_sessions_ttl",
            )
        except Exception as e:
            logger.warning(f"Không tạo được TTL index cho paginator_sessions: {e}")
    return _db


COOLDOWN_HOURS = 1


def _available_query(category: str = None, exclude_urls: list = None) -> dict:
    cooldown_before = now_utc() - timedelta(hours=COOLDOWN_HOURS)
    query = {
        "$or": [
            {"last_sent_at": None},
            {"last_sent_at": {"$lt": cooldown_before}},
        ],
        "hidden": {"$ne": True},  # bị nhiều người 👎 -> ngừng gửi
    }
    if category is not None:
        query["category"] = category
    if exclude_urls:
        query["image_url"] = {"$nin": exclude_urls}
    return query


CLAIM_MAX_ATTEMPTS = 5

# Ảnh được tải trước (prefetch) cho nút "Sau" chỉ được GIỮ CHỖ tạm thời chừng
# này phút, KHÔNG bị coi là đã gửi: chưa ai xem thì tự trả về kho sau khoảng
# thời gian này, và sent_count chỉ tăng khi người dùng thật sự bấm "Sau" tới
# ảnh đó (confirm_image_sent). Trước đây mỗi phiên khoá 1 ảnh chưa ai xem trong
# cả COOLDOWN_HOURS và tăng sent_count ngay — làm chủ đề ít ảnh cạn nhanh gấp
# đôi và đẩy ảnh tới ngưỡng bị /cleanup xoá oan.
RESERVE_MINUTES = 10


# --- Bình chọn ảnh ---
FAVORITE_PICK_RATIO = 0.7   # tỉ lệ lượt bốc ưu tiên nhóm ảnh được thích
FAVORITE_MIN_SCORE = 1      # score từ mức này trở lên là "được thích"
SAVE_WEIGHT = 2             # 1 người lưu ảnh = ngần này điểm (👍 = +1, 👎 = -1)
HIDE_DISLIKES = 3           # đủ ngần này 👎 VÀ nhiều hơn 👍 -> ngừng gửi


def _claim_random_image(query: dict, reserve: bool = False):
    """
    Bốc 1 ảnh khớp `query`: FAVORITE_PICK_RATIO số lượt thử nhóm được thích
    trước, hết ảnh nhóm đó (hoặc các lượt còn lại) thì bốc ngẫu nhiên trong
    toàn bộ — để ảnh mới vẫn có cơ hội được xem và nhận phiếu.
    """
    if random.random() < FAVORITE_PICK_RATIO:
        doc = _claim_matching({**query, "score": {"$gte": FAVORITE_MIN_SCORE}}, reserve)
        if doc:
            return doc
    return _claim_matching(query, reserve)


def _claim_matching(query: dict, reserve: bool = False):
    """
    Bốc NGẪU NHIÊN 1 ảnh khớp `query` và "chiếm" nó một cách NGUYÊN TỬ.

    Trước đây: $sample rồi mới update_one(_id) ở bước sau — giữa 2 bước đó,
    người khác (hoặc tác vụ prefetch của chính phiên đang xem) có thể bốc
    trúng đúng ảnh này, dẫn tới 2 người cùng nhận 1 ảnh dù docstring hứa là
    tránh trùng. Giờ: bước chiếm là find_one_and_update với CHÍNH điều kiện
    khả dụng của query (cộng thêm _id) — chỉ 1 bên thắng, bên thua nhận None
    và bốc lại ảnh khác (tối đa CLAIM_MAX_ATTEMPTS lần).

    reserve=True: chỉ GIỮ CHỖ (dùng cho prefetch) — đặt last_sent_at lùi sao cho
    ảnh tự khả dụng lại sau RESERVE_MINUTES phút, đánh dấu reserved=True và
    KHÔNG tăng sent_count; xem confirm_image_sent() để xác nhận khi thật sự xem.

    Trả về document SAU khi cập nhật (đã có last_sent_at/sent_count mới), hoặc
    None nếu không còn ảnh khả dụng.
    """
    collection = get_db()[COLLECTION_NAME]
    for _ in range(CLAIM_MAX_ATTEMPTS):
        results = list(collection.aggregate([
            {"$match": query},
            {"$sample": {"size": 1}},
        ]))
        if not results:
            return None

        claim_filter = dict(query)
        claim_filter["_id"] = results[0]["_id"]
        if reserve:
            hold_until = now_utc() - timedelta(hours=COOLDOWN_HOURS) + timedelta(minutes=RESERVE_MINUTES)
            update = {"$set": {"last_sent_at": hold_until, "reserved": True}}
        else:
            update = {
                "$set": {"last_sent_at": now_utc()},
                "$inc": {"sent_count": 1},
                "$unset": {"reserved": ""},
            }
        doc = collection.find_one_and_update(
            claim_filter, update, return_document=ReturnDocument.AFTER,
        )
        if doc:
            return doc
        # Ảnh vừa bị bên khác chiếm mất giữa 2 bước -> bốc lại.
    return None


# Discord giới hạn URL trong embeds.image.url tối đa 2048 ký tự — từng gặp
# thực tế 1 URL từ Pinterest vượt giới hạn này, khiến Discord từ chối cả
# embed với lỗi 400 "Invalid Form Body" (phát hiện qua self-test soak trong
# bot.py). Dùng chung ở crawl_job.py (chặn từ gốc, không cho lưu vào DB) và
# bot.py (tự chữa lành nếu lỡ có URL xấu nào đã nằm sẵn trong DB từ trước).
MAX_IMAGE_URL_LENGTH = 2048


def is_valid_image_url(url: str) -> bool:
    if not url or not isinstance(url, str):
        return False
    if len(url) > MAX_IMAGE_URL_LENGTH:
        return False
    if not (url.startswith("http://") or url.startswith("https://")):
        return False
    if any(c.isspace() for c in url):
        return False
    return True


@_timed
def get_next_image(category: str, exclude_urls: list, reserve: bool = False):
    """
    Lấy NGẪU NHIÊN 1 ảnh khả dụng trong category (chưa từng gửi hoặc đã gửi
    > 1 tiếng trước) — không theo thứ tự cố định. Đánh dấu last_sent_at = now
    NGUYÊN TỬ ngay khi lấy (xem _claim_random_image) để 2 user không bao giờ
    cùng nhận trùng 1 ảnh trong cùng cooldown.

    Trả về document (dict) hoặc None nếu không còn ảnh khả dụng.
    """
    query = _available_query(category=category, exclude_urls=exclude_urls)
    return _claim_random_image(query, reserve=reserve)


@_timed
def confirm_image_sent(url: str) -> bool:
    """Xác nhận 1 ảnh đã được giữ chỗ (prefetch) giờ ĐÃ thật sự được người dùng
    xem: đặt last_sent_at = bây giờ, tăng sent_count, bỏ cờ reserved. Idempotent
    — chỉ tác động lên ảnh còn cờ reserved=True, nên bấm Trước/Sau qua lại nhiều
    lần cũng không tăng sent_count thêm. Trả về True nếu có cập nhật."""
    result = get_db()[COLLECTION_NAME].update_one(
        {"image_url": url, "reserved": True},
        {"$set": {"last_sent_at": now_utc()}, "$inc": {"sent_count": 1}, "$unset": {"reserved": ""}},
    )
    return result.modified_count > 0


@_timed
def peek_random_image(category: str):
    """
    Giống get_next_image() nhưng KHÔNG đánh dấu last_sent_at/sent_count —
    dùng riêng cho self-test/soak-test (bot tự đọc DB định kỳ mỗi 10s để đo
    hiệu năng MongoDB, xem self_test_loop trong bot.py). Nếu dùng get_next_image
    cho việc này, tự động gọi liên tục sẽ "dùng hết" ảnh thật của user
    (đánh dấu last_sent_at khiến ảnh bị coi là vừa gửi, user thật dễ bị báo
    "hết ảnh" oan). Vẫn cùng 1 kiểu truy vấn $sample -> đo đúng chi phí đọc
    thật sự của MongoDB, chỉ khác không có phần ghi (update) đi kèm.

    Trả về document (dict) hoặc None nếu category không có ảnh nào (kể cả
    ảnh đang trong cooldown cũng không tính, vì mục đích chỉ để đo tốc độ
    đọc, không cần đúng logic "khả dụng" như get_next_image).
    """
    db = get_db()
    collection = db[COLLECTION_NAME]
    results = list(collection.aggregate([
        {"$match": {"category": category}},
        {"$sample": {"size": 1}},
    ]))
    return results[0] if results else None


@_timed
def get_random_image(exclude_urls: list = None, category_keys: list = None, reserve: bool = False):
    """
    Lấy NGẪU NHIÊN 1 ảnh khả dụng bất kỳ CATEGORY NÀO (dùng cho /random —
    random thẳng trên toàn bộ ảnh, không phải random category rồi mới chọn
    ảnh trong đó, tránh thiên vị category ít ảnh).

    category_keys: nếu truyền vào, chỉ random trong các category này (dùng
    để loại category NSFW khi kênh gọi lệnh không được đánh dấu Age-Restricted).

    Trả về document (dict, có field "category") hoặc None nếu không có ảnh khả dụng.
    """
    query = _available_query(exclude_urls=exclude_urls)
    if category_keys is not None:
        if not category_keys:
            return None
        query["category"] = {"$in": category_keys}

    return _claim_random_image(query, reserve=reserve)


@_timed
def count_images(category: str) -> int:
    db = get_db()
    return db[COLLECTION_NAME].count_documents({"category": category})


@_timed
def count_available_images(category: str) -> int:
    """Đếm ảnh KHẢ DỤNG ngay bây giờ (chưa gửi hoặc đã qua cooldown 1 tiếng)."""
    db = get_db()
    return db[COLLECTION_NAME].count_documents(_available_query(category=category))


@_timed
def get_category_stats(category: str) -> dict:
    """Thống kê chi tiết 1 category: tổng, khả dụng, TB số lần gửi, ảnh cũ/mới nhất."""
    db = get_db()
    collection = db[COLLECTION_NAME]

    total = collection.count_documents({"category": category})
    available = count_available_images(category)

    agg = list(collection.aggregate([
        {"$match": {"category": category}},
        {"$group": {
            "_id": None,
            "avg_sent_count": {"$avg": "$sent_count"},
            "max_sent_count": {"$max": "$sent_count"},
            "oldest_created_at": {"$min": "$created_at"},
            "newest_created_at": {"$max": "$created_at"},
        }},
    ]))

    if agg:
        a = agg[0]
        avg_sent_count = round(a.get("avg_sent_count") or 0, 1)
        max_sent_count = a.get("max_sent_count") or 0
        oldest_created_at = a.get("oldest_created_at")
        newest_created_at = a.get("newest_created_at")
    else:
        avg_sent_count = 0
        max_sent_count = 0
        oldest_created_at = None
        newest_created_at = None

    return {
        "total": total,
        "available": available,
        "avg_sent_count": avg_sent_count,
        "max_sent_count": max_sent_count,
        "oldest_created_at": oldest_created_at,
        "newest_created_at": newest_created_at,
    }


@_timed
def get_all_category_stats() -> dict:
    """Thống kê của TẤT CẢ category trong 1 lượt aggregation duy nhất (thay vì
    3 truy vấn cho mỗi category như get_category_stats khi lặp) — dùng cho /stats.

    Trả về {category: {total, available, avg_sent_count, max_sent_count,
    oldest_created_at, newest_created_at}} — cùng cấu trúc get_category_stats.
    Category chưa có ảnh nào thì không có mặt trong dict (bên gọi tự coi là 0)."""
    cooldown_before = now_utc() - timedelta(hours=COOLDOWN_HOURS)
    never_or_expired = {"$or": [
        {"$eq": [{"$ifNull": ["$last_sent_at", None]}, None]},
        {"$lt": ["$last_sent_at", cooldown_before]},
    ]}
    rows = get_db()[COLLECTION_NAME].aggregate([
        {"$group": {
            "_id": "$category",
            "total": {"$sum": 1},
            "available": {"$sum": {"$cond": [
                {"$and": [never_or_expired, {"$ne": ["$hidden", True]}]}, 1, 0,
            ]}},
            "avg_sent_count": {"$avg": "$sent_count"},
            "max_sent_count": {"$max": "$sent_count"},
            "oldest_created_at": {"$min": "$created_at"},
            "newest_created_at": {"$max": "$created_at"},
        }},
    ])
    return {
        r["_id"]: {
            "total": r["total"],
            "available": r["available"],
            "avg_sent_count": round(r.get("avg_sent_count") or 0, 1),
            "max_sent_count": r.get("max_sent_count") or 0,
            "oldest_created_at": r.get("oldest_created_at"),
            "newest_created_at": r.get("newest_created_at"),
        }
        for r in rows
    }


@_timed
def merge_category_images(from_slug: str, to_slug: str) -> int:
    """Chuyển toàn bộ ảnh đang gắn category=from_slug sang category=to_slug —
    dùng khi gộp 2 chủ đề làm 1. An toàn tuyệt đối với việc trùng lặp: index
    unique nằm trên "image_url" cho CẢ collection (không tính theo từng
    category), nên 1 URL không bao giờ tồn tại đồng thời ở 2 category khác
    nhau ngay từ đầu (crawl_job.py đã tự bỏ qua URL trùng khi insert) — đổi
    category cho ảnh đã có sẵn không bao giờ gây xung đột unique index.
    Trả về số ảnh đã chuyển thành công."""
    db = get_db()
    result = db[COLLECTION_NAME].update_many(
        {"category": from_slug},
        {"$set": {"category": to_slug}},
    )
    return result.modified_count


# ============================================================
# Category tuỳ chỉnh — cho phép admin thêm/sửa/xoá chủ đề qua lệnh Discord
# mà không cần sửa categories.py + deploy lại. Lưu riêng 1 collection,
# merge với CATEGORIES tĩnh ở tầng bot.py.
# ============================================================

@_timed
def get_custom_categories() -> dict:
    db = get_db()
    docs = db[CUSTOM_CATEGORIES_COLLECTION].find({})
    result = {}
    for d in docs:
        # Tương thích ngược: category thêm TRƯỚC khi có tính năng nhiều từ
        # khóa chỉ có field "keyword" (chuỗi đơn) trong Mongo, chưa có
        # "keywords" (danh sách). Chuẩn hoá về "keywords" ngay tại đây để
        # phần còn lại của code (bot.py, crawl_job.py) chỉ cần biết 1 format
        # duy nhất — không cần migrate dữ liệu cũ thủ công trong Mongo.
        keywords = d.get("keywords") or ([d["keyword"]] if d.get("keyword") else [])
        result[d["_id"]] = {"label": d["label"], "keywords": keywords, "nsfw": d.get("nsfw", False)}
    return result


@_timed
def custom_category_exists(slug: str) -> bool:
    db = get_db()
    return db[CUSTOM_CATEGORIES_COLLECTION].count_documents({"_id": slug}) > 0


@_timed
def add_custom_category(slug: str, label: str, keywords: list, nsfw: bool = False) -> None:
    db = get_db()
    db[CUSTOM_CATEGORIES_COLLECTION].update_one(
        {"_id": slug},
        {"$set": {"label": label, "keywords": list(keywords), "nsfw": nsfw}, "$unset": {"keyword": ""}},
        upsert=True,
    )


@_timed
def edit_custom_category(slug: str, label: str = None, keywords: list = None, nsfw: bool = None) -> bool:
    """Sửa label/keywords/nsfw của 1 category CUSTOM đã tồn tại. Trả về False nếu chưa từng thêm qua lệnh."""
    db = get_db()
    if not custom_category_exists(slug):
        return False
    update = {}
    if label:
        update["label"] = label
    if keywords:
        update["keywords"] = list(keywords)
    if nsfw is not None:
        update["nsfw"] = nsfw
    if not update:
        return True
    # $unset "keyword" (field cũ, chuỗi đơn) mỗi lần sửa keywords, để dữ liệu
    # dần chuyển hẳn sang format mới thay vì để field cũ nằm thừa mãi.
    op = {"$set": update}
    if keywords:
        op["$unset"] = {"keyword": ""}
    db[CUSTOM_CATEGORIES_COLLECTION].update_one({"_id": slug}, op)
    return True


@_timed
def remove_custom_category(slug: str) -> bool:
    """Trả về True nếu xoá được (category tồn tại và là custom)."""
    db = get_db()
    result = db[CUSTOM_CATEGORIES_COLLECTION].delete_one({"_id": slug})
    return result.deleted_count > 0


# ============================================================
# Metadata job crawl (dùng để biết lần crawl gần nhất là khi nào — phục vụ
# việc tự crawl ngay category mới thêm nếu đã lâu chưa có lần crawl nào).
# ============================================================

@_timed
def get_last_crawl_time():
    db = get_db()
    doc = db[META_COLLECTION].find_one({"_id": "last_crawl"})
    return doc["at"] if doc else None


@_timed
def set_last_crawl_time() -> None:
    db = get_db()
    db[META_COLLECTION].update_one(
        {"_id": "last_crawl"},
        {"$set": {"at": now_utc()}},
        upsert=True,
    )


@_timed
def get_category_bookmark(category_key: str):
    """
    Lấy bookmark Pinterest đã lưu cho category này (từ lần crawl trước) —
    dùng để lấy TRANG TIẾP THEO thay vì luôn lặp lại trang đầu, giảm tỉ lệ
    ảnh trùng (skip) tăng dần theo thời gian khi crawl nhiều lần cho cùng
    1 category/keyword. Trả None nếu chưa từng crawl category này, hoặc
    Pinterest đã báo hết trang (bookmark reset về đầu).
    """
    db = get_db()
    doc = db[META_COLLECTION].find_one({"_id": f"bookmark_{category_key}"})
    return doc["bookmark"] if doc else None


@_timed
def set_category_bookmark(category_key: str, bookmark) -> None:
    """bookmark=None nghĩa là Pinterest đã hết trang -> lần crawl sau bắt đầu lại từ đầu."""
    db = get_db()
    db[META_COLLECTION].update_one(
        {"_id": f"bookmark_{category_key}"},
        {"$set": {"bookmark": bookmark, "updated_at": now_utc()}},
        upsert=True,
    )


@_timed
def update_failure_streak(slug: str, failed: bool) -> int:
    """Ghi nhận kết quả crawl của 1 category và trả về số lần lỗi LIÊN TIẾP hiện
    tại (0 nếu lần này thành công). Dùng để crawl_job cảnh báo khi 1 category lỗi
    nhiều lần liên tiếp — trước đây chỉ cảnh báo khi TOÀN BỘ category cùng lỗi,
    nên 1 chủ đề âm thầm hỏng (vd từ khóa bị Pinterest chặn) không ai biết."""
    meta = get_db()[META_COLLECTION]
    key = f"fail_streak_{slug}"
    if not failed:
        meta.delete_one({"_id": key})
        return 0
    doc = meta.find_one_and_update(
        {"_id": key},
        {"$inc": {"count": 1}, "$set": {"updated_at": now_utc()}},
        upsert=True,
        return_document=ReturnDocument.AFTER,
    )
    return doc["count"]


# ============================================================
# Phiên xem ảnh (paginator session) — lưu trạng thái nút Trước/Sau theo
# message_id để nút bấm hoạt động vĩnh viễn, kể cả sau khi bot restart
# (không phụ thuộc bộ nhớ RAM của tiến trình bot).
# ============================================================

@_timed
def save_paginator_session(message_id: str, category_key: str, label: str, keyword: str,
                            images: list, index: int, author_id: int) -> None:
    db = get_db()
    db[PAGINATOR_SESSIONS_COLLECTION].update_one(
        {"_id": message_id},
        {"$set": {
            "category_key": category_key,
            "label": label,
            "keyword": keyword,
            "images": images,
            "index": index,
            "author_id": author_id,
            "updated_at": now_utc(),
        }},
        upsert=True,
    )


@_timed
def get_paginator_session(message_id: str):
    db = get_db()
    return db[PAGINATOR_SESSIONS_COLLECTION].find_one({"_id": message_id})


@_timed
def update_paginator_index(message_id: str, index: int) -> None:
    """Chỉ cập nhật vị trí đang xem (đi Trước, hoặc đi Sau vào ảnh đã có sẵn
    trong bộ đệm) — KHÔNG đụng tới mảng images, để không bao giờ đè mất ảnh
    mà tác vụ tải trước (prefetch) nền vừa $push thêm vào cùng lúc."""
    db = get_db()
    db[PAGINATOR_SESSIONS_COLLECTION].update_one(
        {"_id": message_id},
        {"$set": {"index": index, "updated_at": now_utc()}},
    )


@_timed
def append_image_and_set_index(message_id: str, url: str, index: int) -> None:
    """Chèn 1 ảnh MỚI vào đúng vị trí `index` của mảng images + di chuyển tới đó,
    trong 1 lệnh $push nguyên tử. Phải chèn theo vị trí chứ không nối vào cuối:
    nếu tác vụ prefetch nền vừa $push thêm ảnh khác, nối vào cuối sẽ làm `index`
    trỏ sang ảnh đó thay vì ảnh người dùng đang thấy ("Báo lỗi" nhắm nhầm ảnh)."""
    db = get_db()
    db[PAGINATOR_SESSIONS_COLLECTION].update_one(
        {"_id": message_id},
        {"$push": {"images": {"$each": [url], "$position": index}},
         "$set": {"index": index, "updated_at": now_utc()}},
    )


@_timed
def append_image_to_session(message_id: str, url: str) -> bool:
    """Tải trước (prefetch): thêm 1 ảnh vào cuối mảng images mà KHÔNG đổi
    index đang xem (ảnh này chỉ để sẵn đó, chờ user thật sự bấm Sau tới nó).
    Trả về False nếu session không còn tồn tại nữa (tin nhắn đã quá cũ/bị
    dọn) — khi đó bên gọi chỉ cần bỏ qua, không phải lỗi cần xử lý gì thêm."""
    db = get_db()
    result = db[PAGINATOR_SESSIONS_COLLECTION].update_one(
        {"_id": message_id},
        {"$push": {"images": url}, "$set": {"updated_at": now_utc()}},
    )
    return result.matched_count > 0


@_timed
def report_image(url: str, user_id: int) -> int:
    """Ghi nhận 1 người dùng báo ảnh này bị lỗi. Mỗi người chỉ được tính 1 lần
    cho mỗi ảnh ($addToSet) nên không thể tự báo nhiều lần để xoá ảnh của kho.
    Trả về SỐ NGƯỜI KHÁC NHAU đã báo ảnh này (0 nếu ảnh không còn trong kho)."""
    doc = get_db()[COLLECTION_NAME].find_one_and_update(
        {"image_url": url},
        {"$addToSet": {"reporters": user_id}},
        return_document=ReturnDocument.AFTER,
    )
    return len(doc.get("reporters", [])) if doc else 0


@_timed
def remove_url_from_session(message_id: str, url: str) -> None:
    """Gỡ 1 URL khỏi phiên xem (cả phiên /img — mảng "images" — lẫn phiên /random
    — mảng "items"), dùng khi người dùng báo ảnh lỗi. $pull trên field không tồn
    tại là no-op nên 1 lệnh dùng được cho cả 2 loại phiên."""
    db = get_db()
    db[PAGINATOR_SESSIONS_COLLECTION].update_one(
        {"_id": message_id},
        {"$pull": {"images": url, "items": {"url": url}}, "$set": {"updated_at": now_utc()}},
    )


# --- Phiên /random: khác phiên /img ở chỗ MỖI ẢNH có thể thuộc 1 category
# khác nhau (random thật trên toàn kho, không cố định 1 category), nên mỗi
# phần tử trong "items" phải tự mang theo label/category riêng của nó thay
# vì dùng chung 1 "label" cho cả session như phiên /img. "allowed_keys" lưu
# lại danh sách category được phép ở kênh đó (đã lọc NSFW) NGAY LÚC TẠO
# session, để lúc tải trước (prefetch) trong nền — không có sẵn interaction/
# channel để tự tính lại — vẫn biết chính xác phạm vi được random.

@_timed
def save_random_paginator_session(message_id: str, items: list, allowed_keys: list, index: int, author_id: int) -> None:
    db = get_db()
    db[PAGINATOR_SESSIONS_COLLECTION].update_one(
        {"_id": message_id},
        {"$set": {
            "mode": "random",
            "items": items,
            "allowed_keys": allowed_keys,
            "index": index,
            "author_id": author_id,
            "created_at": now_utc(),
            "updated_at": now_utc(),
        }},
        upsert=True,
    )


@_timed
def append_random_item_and_set_index(message_id: str, item: dict, index: int) -> None:
    db = get_db()
    db[PAGINATOR_SESSIONS_COLLECTION].update_one(
        {"_id": message_id},
        {"$push": {"items": {"$each": [item], "$position": index}},
         "$set": {"index": index, "updated_at": now_utc()}},
    )


@_timed
def append_random_item_to_session(message_id: str, item: dict) -> bool:
    """Tải trước (prefetch) cho phiên /random — cùng nguyên tắc $push nguyên
    tử như append_image_to_session, chỉ khác là mỗi phần tử là 1 dict
    {url, category_key, label} thay vì 1 URL đơn."""
    db = get_db()
    result = db[PAGINATOR_SESSIONS_COLLECTION].update_one(
        {"_id": message_id},
        {"$push": {"items": item}, "$set": {"updated_at": now_utc()}},
    )
    return result.matched_count > 0


# ============================================================
# Dọn dẹp kho ảnh
# ============================================================

def _update_feedback(url: str, changes: dict):
    """Sửa danh sách likes/dislikes/savers của 1 ảnh rồi tính lại score + hidden,
    tất cả trong 1 lệnh nguyên tử (update pipeline). Trả về document sau khi sửa,
    hoặc None nếu ảnh không còn trong kho."""
    lists = {name: {"$ifNull": [f"${name}", []]} for name in ("likes", "dislikes", "savers")}
    for name, (operator, user_id) in changes.items():
        lists[name] = {operator: [lists[name], [user_id]]}
    likes, dislikes, savers = ({"$size": f"${n}"} for n in ("likes", "dislikes", "savers"))
    return get_db()[COLLECTION_NAME].find_one_and_update(
        {"image_url": url},
        [
            {"$set": lists},
            {"$set": {
                "score": {"$subtract": [{"$add": [likes, {"$multiply": [SAVE_WEIGHT, savers]}]}, dislikes]},
                "hidden": {"$and": [{"$gte": [dislikes, HIDE_DISLIKES]}, {"$gt": [dislikes, likes]}]},
            }},
        ],
        return_document=ReturnDocument.AFTER,
    )


@_timed
def vote_image(url: str, user_id: int, up: bool):
    """Mỗi người 1 phiếu/ảnh, bấm nút kia là đổi phiếu. Trả về (số 👍, số 👎),
    hoặc None nếu ảnh không còn trong kho."""
    add, remove = ("likes", "dislikes") if up else ("dislikes", "likes")
    doc = _update_feedback(url, {add: ("$setUnion", user_id), remove: ("$setDifference", user_id)})
    return (len(doc["likes"]), len(doc["dislikes"])) if doc else None


@_timed
def add_image_saver(url: str, user_id: int) -> None:
    """Ghi nhận 1 người đã lưu ảnh (mỗi người chỉ tính 1 lần)."""
    _update_feedback(url, {"savers": ("$setUnion", user_id)})


@_timed
def delete_overused_images(category: str, min_sent_count: int) -> int:
    """Xoá ảnh đã bị gửi >= min_sent_count lần trong category, TRỪ ảnh được thích
    (ảnh được ưu tiên nên gửi nhiều, không phải vì cũ). Trả về số đã xoá."""
    db = get_db()
    result = db[COLLECTION_NAME].delete_many({
        "category": category,
        "sent_count": {"$gte": min_sent_count},
        "score": {"$not": {"$gte": FAVORITE_MIN_SCORE}},
    })
    return result.deleted_count


@_timed
def get_all_image_urls(category: str) -> list:
    db = get_db()
    return [d["image_url"] for d in db[COLLECTION_NAME].find({"category": category}, {"image_url": 1})]


@_timed
def delete_images_by_url(urls: list) -> int:
    if not urls:
        return 0
    db = get_db()
    result = db[COLLECTION_NAME].delete_many({"image_url": {"$in": urls}})
    return result.deleted_count


@_timed
def block_images(urls: list, reason: str) -> int:
    """Chặn VĨNH VIỄN rồi xoá khỏi kho — chỉ xoá thôi thì lần crawl sau lại lấy
    về. Ghi vào danh sách chặn TRƯỚC khi xoá. Trả về số ảnh đã xoá khỏi kho."""
    for url in urls:
        get_db()[BLOCKED_IMAGES_COLLECTION].update_one(
            {"_id": url},
            {"$setOnInsert": {"reason": reason, "blocked_at": now_utc()}},
            upsert=True,
        )
    return delete_images_by_url(urls)


@_timed
def get_blocked_urls(urls: list) -> set:
    """Trả về các URL trong `urls` đang nằm trong danh sách chặn."""
    if not urls:
        return set()
    docs = get_db()[BLOCKED_IMAGES_COLLECTION].find({"_id": {"$in": list(urls)}}, {"_id": 1})
    return {d["_id"] for d in docs}


@_timed
def reset_library() -> dict:
    """Xoá TOÀN BỘ ảnh, chủ đề, phiên xem, bảng showcase và trạng thái crawl.
    Giữ cấu hình server và danh sách ảnh đã chặn. Dùng delete_many (không drop)
    để không mất index chống trùng. Trả về {collection: số document đã xoá}."""
    database = get_db()
    names = (COLLECTION_NAME, CUSTOM_CATEGORIES_COLLECTION, PAGINATOR_SESSIONS_COLLECTION,
             SHOWCASE_BOARDS_COLLECTION, META_COLLECTION)
    return {name: database[name].delete_many({}).deleted_count for name in names}


# ============================================================
# Bảng giới thiệu chủ đề (showcase board) — admin đăng 1 embed cố định vào
# kênh, ai bấm nút "Bắt đầu" cũng nhận 1 phiên xem ảnh riêng (ephemeral).
# Lưu category_key theo message_id để nút hoạt động vĩnh viễn (giống
# paginator_sessions), không cần nhúng dữ liệu vào custom_id.
# ============================================================

@_timed
def save_showcase_board(message_id: str, category_key: str) -> None:
    db = get_db()
    db[SHOWCASE_BOARDS_COLLECTION].update_one(
        {"_id": message_id},
        {"$set": {"category_key": category_key, "created_at": now_utc()}},
        upsert=True,
    )


@_timed
def get_showcase_board(message_id: str):
    db = get_db()
    return db[SHOWCASE_BOARDS_COLLECTION].find_one({"_id": message_id})


# ============================================================
# Cấu hình riêng theo từng server (guild) — cho phép mỗi server tự đặt
# giới hạn kênh/role dùng lệnh ảnh qua /config, thay vì dùng chung 1 cấu
# hình toàn cục (ALLOWED_CHANNEL_IDS/ALLOWED_ROLE_IDS trên Railway) cho mọi
# server bot có mặt.
# ============================================================

@_timed
def get_guild_config(guild_id: int) -> dict:
    """Trả về {"allowed_channel_ids": [...], "allowed_role_ids": [...], "configured": bool}.

    "configured" = server này đã từng dùng /config để đặt kênh/role (kể cả khi
    sau đó đã xoá hết, nên 2 danh sách đang rỗng). Cần phân biệt với "chưa bao
    giờ cấu hình" để check_access biết khi nào mới được dùng mặc định toàn cục
    (ALLOWED_*_IDS): doc của guild có thể tồn tại chỉ vì lưu setup_category_id
    mà không có field allowed_* nào, nên không thể chỉ dựa vào "doc tồn tại"."""
    db = get_db()
    doc = db[GUILD_CONFIGS_COLLECTION].find_one({"_id": guild_id})
    if not doc:
        return {"allowed_channel_ids": [], "allowed_role_ids": [], "configured": False}
    return {
        "allowed_channel_ids": doc.get("allowed_channel_ids", []),
        "allowed_role_ids": doc.get("allowed_role_ids", []),
        "configured": "allowed_channel_ids" in doc or "allowed_role_ids" in doc,
    }


@_timed
def add_guild_allowed_channel(guild_id: int, channel_id: int) -> None:
    db = get_db()
    db[GUILD_CONFIGS_COLLECTION].update_one(
        {"_id": guild_id}, {"$addToSet": {"allowed_channel_ids": channel_id}}, upsert=True
    )


@_timed
def remove_guild_allowed_channel(guild_id: int, channel_id: int) -> None:
    db = get_db()
    db[GUILD_CONFIGS_COLLECTION].update_one({"_id": guild_id}, {"$pull": {"allowed_channel_ids": channel_id}})


@_timed
def clear_guild_allowed_channels(guild_id: int) -> None:
    db = get_db()
    db[GUILD_CONFIGS_COLLECTION].update_one(
        {"_id": guild_id}, {"$set": {"allowed_channel_ids": []}}, upsert=True
    )


@_timed
def add_guild_allowed_role(guild_id: int, role_id: int) -> None:
    db = get_db()
    db[GUILD_CONFIGS_COLLECTION].update_one(
        {"_id": guild_id}, {"$addToSet": {"allowed_role_ids": role_id}}, upsert=True
    )


@_timed
def remove_guild_allowed_role(guild_id: int, role_id: int) -> None:
    db = get_db()
    db[GUILD_CONFIGS_COLLECTION].update_one({"_id": guild_id}, {"$pull": {"allowed_role_ids": role_id}})


@_timed
def clear_guild_allowed_roles(guild_id: int) -> None:
    db = get_db()
    db[GUILD_CONFIGS_COLLECTION].update_one(
        {"_id": guild_id}, {"$set": {"allowed_role_ids": []}}, upsert=True
    )


# ============================================================
# Category kênh (Discord Channel Category / "nhóm kênh") dùng để chứa các
# kênh text được /setup tạo mới — lưu ID lại theo guild để lần sau tái sử
# dụng, không tạo trùng nhiều category kênh mỗi lần chạy /setup.
# ============================================================

@_timed
def get_guild_setup_category_id(guild_id: int):
    db = get_db()
    doc = db[GUILD_CONFIGS_COLLECTION].find_one({"_id": guild_id})
    return doc.get("setup_category_id") if doc else None


@_timed
def set_guild_setup_category_id(guild_id: int, category_id: int) -> None:
    db = get_db()
    db[GUILD_CONFIGS_COLLECTION].update_one(
        {"_id": guild_id}, {"$set": {"setup_category_id": category_id}}, upsert=True
    )
