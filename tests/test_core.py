"""
Test nhanh cho logic cốt lõi của bot (không cần Discord/MongoDB thật).

Chạy:  python -m unittest discover -s tests -v

discord / flask / pymongo được thay bằng module giả (MagicMock) để test chạy
được ở mọi nơi (kể cả CI) mà không cần token hay kết nối mạng. Chỉ kiểm tra
LOGIC (điều kiện, thứ tự gọi, giá trị trả về) — không thay thế việc chạy thử bot
thật trên Discord.
"""
import asyncio
import os
import re
import sys
import time
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

for _name in ["discord", "discord.ext", "discord.ext.commands", "discord.ext.tasks",
              "discord.app_commands", "discord.ui", "keep_alive", "flask",
              "pymongo", "pymongo.errors"]:
    sys.modules[_name] = MagicMock()
sys.modules["pymongo.errors"].DuplicateKeyError = type("DuplicateKeyError", (Exception,), {})
try:
    import requests  # noqa: F401
except Exception:  # pragma: no cover
    sys.modules["requests"] = MagicMock()

os.environ.setdefault("ALLOWED_CHANNEL_IDS", "1")
os.environ.setdefault("ALLOWED_ROLE_IDS", "")

import core  # noqa: E402
import viewer  # noqa: E402
import bot as entry  # noqa: E402  (import toàn bộ cmd_* để đăng ký lệnh)
import crawl_job  # noqa: E402
import db  # noqa: E402


class FakeLoop:
    async def run_in_executor(self, _executor, fn, *args):
        return fn(*args)


ORIGINAL_BOT = core.bot  # đối tượng bot THẬT dùng chung, lưu lại trước khi thay bản giả
for _m in (core, viewer):
    _m.bot = SimpleNamespace(loop=FakeLoop())


def run(coro):
    return asyncio.run(coro)


class StructureTests(unittest.TestCase):
    def test_all_command_modules_register_commands_on_shared_bot(self):
        # bot.py import đủ module lệnh, và mọi module dùng CHUNG 1 đối tượng bot.
        import cmd_admin, cmd_basic, cmd_categories, cmd_images, cmd_showcase  # noqa: E401
        for m in (cmd_admin, cmd_basic, cmd_categories, cmd_images, cmd_showcase, entry):
            self.assertIs(m.bot, ORIGINAL_BOT, m.__name__)

    def test_dispatch_table_has_all_buttons(self):
        for cid in ("paginator:prev", "paginator:next", "paginator:report", "epaginator:prev",
                    "epaginator:next", "epaginator:save", "epaginator:report", "showcase:start",
                    "paginator:like", "paginator:dislike", "epaginator:like", "epaginator:dislike",
                    "album:like", "album:dislike", "album:save", "album:report"):
            self.assertIn(cid, entry._COMPONENT_DISPATCH_TABLE)


class CheckAccessTests(unittest.TestCase):
    def setUp(self):
        core.ALLOWED_CHANNEL_IDS = {1}
        core.ALLOWED_ROLE_IDS = set()
        self.cfgs = {
            10: {"allowed_channel_ids": [], "allowed_role_ids": [], "configured": False},
            20: {"allowed_channel_ids": [], "allowed_role_ids": [], "configured": True},
            30: {"allowed_channel_ids": [5], "allowed_role_ids": [], "configured": True},
        }
        core.db = SimpleNamespace(get_guild_config=lambda gid: self.cfgs[gid])
        core._guild_config_cache.clear()

    def test_unconfigured_guild_uses_env_default(self):
        self.assertNotEqual(run(core.check_access(111, 10, 2, [])), "")
        self.assertEqual(run(core.check_access(111, 10, 1, [])), "")

    def test_cleared_guild_does_not_fall_back_to_env(self):
        self.assertEqual(run(core.check_access(111, 20, 2, [])), "")

    def test_configured_guild_replaces_env(self):
        self.assertEqual(run(core.check_access(111, 30, 5, [])), "")
        self.assertNotEqual(run(core.check_access(111, 30, 1, [])), "")


class CategoryCacheTests(unittest.TestCase):
    def test_failure_is_not_cached_and_stale_cache_is_used(self):
        state = {"fail": True}

        def fake_get_custom():
            if state["fail"]:
                raise RuntimeError("mongo down")
            return {"meo": {"label": "Mèo", "keywords": ["cats"], "nsfw": False}}

        core.db = SimpleNamespace(get_custom_categories=fake_get_custom)
        core._categories_cache.update({"data": None, "at": 0.0})
        self.assertEqual(run(core.get_all_categories_async()), {})
        self.assertIsNone(core._categories_cache["data"])

        state["fail"] = False
        self.assertIn("meo", run(core.get_all_categories_async()))

        core._categories_cache["at"] = time.monotonic() - 999
        state["fail"] = True
        self.assertIn("meo", run(core.get_all_categories_async()))


class CleanupTests(unittest.TestCase):
    def _check(self, **kw):
        def head(url, **_):
            if "exc" in kw:
                raise kw["exc"]
            return SimpleNamespace(status_code=kw["code"])
        with patch.object(viewer.requests, "head", head):
            return viewer._check_broken("u")

    def test_only_404_410_are_broken(self):
        self.assertEqual(self._check(code=404), "u")
        self.assertEqual(self._check(code=410), "u")
        for code in (200, 403, 405, 429, 500):
            self.assertIsNone(self._check(code=code), code)
        self.assertIsNone(self._check(exc=TimeoutError("x")))


class ClaimTests(unittest.TestCase):
    class Coll:
        def __init__(self, samples, lose_ids=()):
            self.samples, self.lose_ids, self.claims = list(samples), set(lose_ids), []

        def aggregate(self, _pipeline):
            return iter(self.samples.pop(0) if self.samples else [])

        def find_one_and_update(self, flt, upd, return_document=None):
            self.claims.append((flt, upd))
            return None if flt["_id"] in self.lose_ids else {"_id": flt["_id"], "image_url": "b"}

    def setUp(self):
        # Test việc "chiếm" ảnh, tắt phần ưu tiên ngẫu nhiên (test riêng bên dưới).
        p = patch.object(db, "FAVORITE_PICK_RATIO", 0)
        p.start()
        self.addCleanup(p.stop)

    def _with(self, coll):
        return patch.object(db, "get_db", lambda: {db.COLLECTION_NAME: coll})

    def test_lost_race_retries_with_another_image(self):
        c = self.Coll([[{"_id": "A"}], [{"_id": "B"}]], lose_ids={"A"})
        with self._with(c):
            doc = db.get_next_image("meo", [])
        self.assertEqual(doc["_id"], "B")
        self.assertEqual(len(c.claims), 2)
        self.assertTrue(all("$or" in f and "_id" in f for f, _ in c.claims))

    def test_gives_up_after_max_attempts(self):
        class Always(self.Coll):
            n = 0

            def aggregate(self, _p):
                Always.n += 1
                return iter([{"_id": f"X{Always.n}"}])
        c = Always([], lose_ids=set(f"X{i}" for i in range(1, 50)))
        with self._with(c):
            self.assertIsNone(db.get_random_image([], ["meo"]))
        self.assertEqual(len(c.claims), db.CLAIM_MAX_ATTEMPTS)

    def test_empty_stock_returns_none_without_claiming(self):
        c = self.Coll([])
        with self._with(c):
            self.assertIsNone(db.get_random_image([], ["meo"]))
        self.assertFalse(c.claims)

    def test_reserve_does_not_count_as_sent_but_normal_claim_does(self):
        c = self.Coll([[{"_id": "A"}], [{"_id": "B"}]])
        with self._with(c):
            db.get_next_image("meo", [], reserve=True)
            db.get_next_image("meo", [], reserve=False)
        reserve_update, normal_update = c.claims[0][1], c.claims[1][1]
        self.assertNotIn("$inc", reserve_update)
        self.assertTrue(reserve_update["$set"]["reserved"])
        self.assertEqual(normal_update["$inc"], {"sent_count": 1})
        # giữ chỗ phải tự khả dụng lại sau RESERVE_MINUTES (không phải COOLDOWN_HOURS)
        hold = reserve_update["$set"]["last_sent_at"]
        expires_in = hold + db.timedelta(hours=db.COOLDOWN_HOURS) - db.now_utc()
        self.assertAlmostEqual(expires_in.total_seconds(), db.RESERVE_MINUTES * 60, delta=5)

    def test_confirm_image_sent_only_touches_reserved(self):
        calls = []

        class Coll:
            def update_one(self, flt, upd):
                calls.append((flt, upd))
                return SimpleNamespace(modified_count=1)
        with patch.object(db, "get_db", lambda: {db.COLLECTION_NAME: Coll()}):
            self.assertTrue(db.confirm_image_sent("u"))
        self.assertEqual(calls[0][0], {"image_url": "u", "reserved": True})
        self.assertEqual(calls[0][1]["$inc"], {"sent_count": 1})


class ReportAndStreakTests(unittest.TestCase):
    def test_report_counts_distinct_reporters(self):
        class Coll:
            def find_one_and_update(self, flt, upd, return_document=None):
                assert "$addToSet" in upd
                return {"reporters": [1, 2]}
        with patch.object(db, "get_db", lambda: {db.COLLECTION_NAME: Coll()}):
            self.assertEqual(db.report_image("u", 2), 2)

    def test_report_missing_image_returns_zero(self):
        class Coll:
            def find_one_and_update(self, *a, **k):
                return None
        with patch.object(db, "get_db", lambda: {db.COLLECTION_NAME: Coll()}):
            self.assertEqual(db.report_image("u", 2), 0)

    def test_failure_streak(self):
        deleted, inc = [], {"n": 0}

        class Meta:
            def delete_one(self, flt):
                deleted.append(flt)

            def find_one_and_update(self, *a, **k):
                inc["n"] += 1
                return {"count": inc["n"]}
        with patch.object(db, "get_db", lambda: {db.META_COLLECTION: Meta()}):
            self.assertEqual(db.update_failure_streak("meo", True), 1)
            self.assertEqual(db.update_failure_streak("meo", True), 2)
            self.assertEqual(db.update_failure_streak("meo", False), 0)
        self.assertEqual(deleted, [{"_id": "fail_streak_meo"}])


class ReportButtonTests(unittest.TestCase):
    def _run(self, session, broken, reports=0, next_url="http://x/new.jpg", seen=None, action="report"):
        calls = {"deleted": [], "removed": [], "index": [], "edits": [], "followups": [], "confirmed": [], "voted": []}

        async def defer(*a, **k):
            return True

        async def edit(embed=None, view=None):
            calls["edits"].append(embed)

        async def followup(msg, ephemeral=False):
            calls["followups"].append(msg)

        async def fetch_next(cat, exclude, reserve=False):
            return next_url

        interaction = SimpleNamespace(
            message=SimpleNamespace(
                id=42, embeds=[SimpleNamespace(image=SimpleNamespace(url=seen))] if seen else []), user=SimpleNamespace(id=7),
            data={"custom_id": "paginator:report"}, channel=None,
            edit_original_response=edit, followup=SimpleNamespace(send=followup),
        )
        viewer.db = SimpleNamespace(
            get_paginator_session=lambda mid: session,
            block_images=lambda urls, reason: calls["deleted"].extend(urls),
            report_image=lambda url, uid: reports,
            vote_image=lambda url, uid, up: calls["voted"].append(url) or (0, 1),
            remove_url_from_session=lambda mid, url: calls["removed"].append(url),
            update_paginator_index=lambda mid, i: calls["index"].append(i),
            confirm_image_sent=lambda url: calls["confirmed"].append(url),
            append_image_and_set_index=lambda mid, url, i: calls["index"].append(("append", url, i)),
        )
        async def no_cats():
            return {}

        with patch.object(viewer, "_timed_defer", defer), \
                patch.object(viewer, "get_all_categories_async", no_cats), \
                patch.object(viewer, "_check_broken", lambda u: u if broken else None), \
                patch.object(viewer, "_fetch_next_image_url", fetch_next), \
                patch.object(viewer, "_build_image_embed", lambda label, url: url):
            if action == "dislike":
                run(viewer._do_vote(interaction, False))
            else:
                run(viewer._do_report_image(interaction))
        return calls

    def _session(self, images, index):
        return {"author_id": 7, "images": images, "index": index, "label": "Mèo", "category_key": "meo"}

    def test_dead_image_is_deleted_immediately_and_next_shown(self):
        c = self._run(self._session(["a", "b", "c"], 1), broken=True)
        self.assertEqual(c["deleted"], ["b"])
        self.assertEqual(c["removed"], ["b"])
        self.assertEqual(c["edits"], ["c"])
        self.assertEqual(c["confirmed"], ["c"])
        self.assertIn("Đã xoá", c["followups"][0])

    def test_live_image_only_deleted_at_threshold(self):
        c = self._run(self._session(["a", "b"], 0), broken=False, reports=1)
        self.assertEqual(c["deleted"], [])
        self.assertEqual(c["removed"], ["a"])
        c = self._run(self._session(["a", "b"], 0), broken=False, reports=viewer.REPORT_DELETE_THRESHOLD)
        self.assertEqual(c["deleted"], ["a"])

    def test_last_image_in_session_fetches_a_new_one(self):
        c = self._run(self._session(["a"], 0), broken=True)
        self.assertEqual(c["edits"], ["http://x/new.jpg"])
        self.assertIn(("append", "http://x/new.jpg", 0), c["index"])

    def test_admin_deletes_on_first_report_even_in_others_session(self):
        s = self._session(["a", "b"], 0)
        s["author_id"] = 999
        with patch.object(viewer, "is_admin", lambda uid: True):
            c = self._run(s, broken=False)
        self.assertEqual(c["deleted"], ["a"])
        self.assertIn("chặn", c["followups"][0])

    def test_admin_dislike_deletes_the_image_on_screen(self):
        # Chủ phiên đã chuyển sang "b" nhưng admin đang nhìn "a" -> xoá "a".
        with patch.object(viewer, "is_admin", lambda uid: True):
            c = self._run(self._session(["a", "b"], 1), broken=False, seen="a", action="dislike")
        self.assertEqual(set(c["deleted"]), {"a"})
        self.assertEqual(c["removed"], ["a"])

    def test_normal_user_dislike_only_votes(self):
        with patch.object(viewer, "is_admin", lambda uid: False):
            c = self._run(self._session(["a"], 0), broken=False, seen="a", action="dislike")
        self.assertEqual((c["deleted"], c["voted"]), ([], ["a"]))

    def test_other_users_cannot_report(self):
        s = self._session(["a"], 0)
        s["author_id"] = 999
        c = self._run(s, broken=True)
        self.assertEqual(c["deleted"], [])
        self.assertIn("không thể", c["followups"][0])


class GuildConfigTests(unittest.TestCase):
    def _cfg(self, doc):
        coll = SimpleNamespace(find_one=lambda q: doc)
        with patch.object(db, "get_db", lambda: {db.GUILD_CONFIGS_COLLECTION: coll}):
            return db.get_guild_config(1)

    def test_configured_flag(self):
        self.assertFalse(self._cfg(None)["configured"])
        self.assertFalse(self._cfg({"_id": 1, "setup_category_id": 9})["configured"])
        self.assertTrue(self._cfg({"_id": 1, "allowed_channel_ids": []})["configured"])


class CrawlJobTests(unittest.TestCase):
    def test_db_error_raises(self):
        crawl_job.get_custom_categories = lambda: (_ for _ in ()).throw(RuntimeError("mongo down"))
        with self.assertRaises(RuntimeError):
            crawl_job.main()

    def test_no_categories_alerts_and_skips_last_crawl(self):
        calls = {"set_last": 0, "alert": 0}
        crawl_job.get_custom_categories = lambda: {}
        crawl_job.set_last_crawl_time = lambda: calls.__setitem__("set_last", calls["set_last"] + 1)
        crawl_job.send_discord_alert = lambda m: calls.__setitem__("alert", calls["alert"] + 1)
        crawl_job.CATEGORIES = {}
        crawl_job.main()
        self.assertEqual(calls, {"set_last": 0, "alert": 1})

    def test_polite_pause(self):
        sleeps = []
        crawl_job._last_request_done_at = None
        with patch.object(crawl_job.time, "sleep", lambda s: sleeps.append(s)):
            crawl_job._polite_pause()
            self.assertEqual(sleeps, [])
            crawl_job._mark_request_done()
            crawl_job._polite_pause()
            self.assertEqual(len(sleeps), 1)
            self.assertLessEqual(sleeps[0], crawl_job.REQUEST_DELAY_MAX_SECONDS)
            crawl_job._last_request_done_at = time.monotonic() - 10
            crawl_job._polite_pause()
            self.assertEqual(len(sleeps), 1)

    def test_workflow_has_no_push_trigger(self):
        with open(os.path.join(REPO, ".github", "workflows", "main.yml"), encoding="utf-8") as f:
            wf = f.read()
        self.assertIsNone(re.search(r"^\s*push:", wf, re.M))
        self.assertIn("schedule:", wf)
        self.assertIn("workflow_dispatch:", wf)


class FakeInteraction:
    def __init__(self):
        self.log = []
        self.user = SimpleNamespace(id=7, roles=[])
        self.guild_id, self.channel_id = 10, 1

        async def send_message(msg, ephemeral=False):
            self.log.append(("response", msg, ephemeral))

        async def followup(msg, ephemeral=False):
            self.log.append(("followup", msg))

        self.response = SimpleNamespace(send_message=send_message)
        self.followup = SimpleNamespace(send=followup)


class GateTests(unittest.TestCase):
    def _run(self, delay, error):
        it = FakeInteraction()

        async def access(*a):
            await asyncio.sleep(delay)
            return error

        async def defer(interaction, ephemeral=False):
            it.log.append(("defer",))
            return True

        core._last_used_at.clear()
        with patch.object(viewer, "check_access", access), patch.object(viewer, "_timed_defer", defer), \
                patch.object(viewer, "ACCESS_CHECK_BUDGET_SECONDS", 0.05):
            return run(viewer._gate_image_command(it)), it.log

    def test_fast_rejection_stays_private(self):
        ok, log = self._run(0, "no")
        self.assertFalse(ok)
        self.assertEqual(log, [("response", "no", True)])

    def test_slow_check_defers_first(self):
        ok, log = self._run(0.2, "")
        self.assertTrue(ok)
        self.assertEqual(log, [("defer",)])
        ok, log = self._run(0.2, "no")
        self.assertFalse(ok)
        self.assertEqual(log, [("defer",), ("followup", "no")])

    def test_fast_success_defers_once(self):
        self.assertEqual(self._run(0, ""), (True, [("defer",)]))


class SessionOrderTests(unittest.TestCase):
    def test_new_image_is_inserted_at_viewed_position(self):
        calls = []
        coll = SimpleNamespace(update_one=lambda f, u: calls.append(u))
        with patch.object(db, "get_db", lambda: {db.PAGINATOR_SESSIONS_COLLECTION: coll}):
            db.append_image_and_set_index("m", "u", 2)
            db.append_random_item_and_set_index("m", {"url": "u"}, 3)
        self.assertEqual(calls[0]["$push"]["images"], {"$each": ["u"], "$position": 2})
        self.assertEqual(calls[1]["$push"]["items"], {"$each": [{"url": "u"}], "$position": 3})

    def test_clicks_on_same_message_are_serialized(self):
        order = []

        async def work(name):
            async with viewer._session_lock("m"):
                order.append(name + " vào")
                await asyncio.sleep(0.01)
                order.append(name + " ra")

        async def main():
            await asyncio.gather(work("a"), work("b"))
        run(main())
        self.assertEqual(order, ["a vào", "a ra", "b vào", "b ra"])


class RandomSessionTests(unittest.TestCase):
    def _refresh(self, cats, index):
        removed, indexes = [], []
        viewer.db = SimpleNamespace(
            remove_url_from_session=lambda m, u: removed.append(u),
            update_paginator_index=lambda m, i: indexes.append(i),
        )
        session = {
            "items": [{"url": k + ".jpg", "category_key": k, "label": k} for k in ("a", "gone", "x", "b")],
            "index": index, "allowed_keys": ["a", "gone", "x", "b"],
        }

        async def get_cats():
            return cats

        channel = SimpleNamespace(is_nsfw=lambda: False)
        with patch.object(viewer, "get_all_categories_async", get_cats):
            return run(viewer._refresh_random_session(channel, session, "m")), removed

    CATS = {"a": {"nsfw": False}, "x": {"nsfw": True}, "b": {"nsfw": False}}

    def test_deleted_and_nsfw_categories_are_dropped(self):
        s, removed = self._refresh(self.CATS, 2)
        self.assertEqual(s["allowed_keys"], ["a", "b"])
        self.assertEqual(removed, ["gone.jpg", "x.jpg"])
        self.assertEqual((s["index"], s["current_removed"]), (0, True))
        s, _ = self._refresh(self.CATS, 3)
        self.assertEqual((s["index"], s["current_removed"]), (1, False))

    def test_db_failure_does_not_wipe_session(self):
        s, removed = self._refresh({}, 1)
        self.assertEqual((len(s["items"]), removed), (4, []))

    def test_pick_random_ignores_deleted_category(self):
        viewer.db = SimpleNamespace(get_random_image=lambda *a: None)
        self.assertIsNone(run(viewer._pick_random_image({}, ["gone"], [])))


class JunkFilterTests(unittest.TestCase):
    OK = {"width": 736, "height": 1104}

    def _reason(self, pin=None, image=None):
        import pinterest_crawler
        return pinterest_crawler._reject_reason(pin or {}, self.OK if image is None else image)

    def test_ads_and_keywords(self):
        self.assertEqual(self._reason({"is_promoted": True}), "quảng cáo")
        for text in ("AI generated girl", "Made with Midjourney", "cat #AI", "ai-art", "Stable Diffusion"):
            self.assertEqual(self._reason({"title": text}), "từ khoá", text)
        for text in ("ai cũng thích mèo", "Thái Lan", "#aiko", "hair artist", "bonsai art"):
            self.assertIsNone(self._reason({"description": text}), text)

    def test_size_and_ratio(self):
        self.assertIsNone(self._reason())
        self.assertIsNone(self._reason(image={}))
        for w, h in ((300, 900), (2000, 500), (500, 2000)):
            self.assertEqual(self._reason(image={"width": w, "height": h}), "kích thước", (w, h))

    def test_fully_filtered_page_keeps_bookmark(self):
        import pinterest_crawler as pc
        with patch.object(pc, "search_pinterest_images", lambda *a, **k: ([], "next")), \
                patch.object(pc.time, "sleep", lambda s: None):
            self.assertEqual(pc.search_pinterest_images_with_retry("q"), ([], "next"))


class BlockedImageTests(unittest.TestCase):
    def test_crawl_skips_blocked_urls(self):
        inserted = []
        coll = SimpleNamespace(insert_one=lambda d: inserted.append(d["image_url"]))
        with patch.object(crawl_job, "get_category_bookmark", lambda k: None), \
                patch.object(crawl_job, "set_category_bookmark", lambda k, b: None), \
                patch.object(crawl_job, "_polite_pause", lambda: None), \
                patch.object(crawl_job, "get_blocked_urls", lambda urls: {"http://x/bad"}), \
                patch.object(crawl_job, "search_pinterest_images_with_retry",
                             lambda *a, **k: (["http://x/bad", "http://x/good"], None)):
            self.assertEqual(crawl_job._crawl_one_keyword("meo", "cat", coll), (1, 0, False))
        self.assertEqual(inserted, ["http://x/good"])


class FavoriteTests(unittest.TestCase):
    def _pick(self, roll, results):
        queries = []

        def claim(query, reserve=False):
            queries.append(query)
            return results.pop(0)

        with patch.object(db.random, "random", lambda: roll), patch.object(db, "_claim_matching", claim):
            return db._claim_random_image({"category": "meo"}), queries

    def test_favored_roll_tries_liked_images_first(self):
        doc, q = self._pick(0.1, ["liked"])
        self.assertEqual((doc, len(q)), ("liked", 1))
        self.assertIn("score", q[0])

    def test_falls_back_when_no_liked_image(self):
        doc, q = self._pick(0.1, [None, "any"])
        self.assertEqual(doc, "any")
        self.assertNotIn("score", q[1])

    def test_other_rolls_pick_from_everything(self):
        doc, q = self._pick(0.9, ["any"])
        self.assertNotIn("score", q[0])

    def test_hidden_images_are_unavailable(self):
        self.assertEqual(db._available_query("meo")["hidden"], {"$ne": True})

    def _vote(self, up):
        interaction = FakeInteraction()
        interaction.message = SimpleNamespace(embeds=[SimpleNamespace(image=SimpleNamespace(url="u"))])
        calls = []

        async def defer(*a, **k):
            return True

        async def send(msg, ephemeral=False):
            interaction.log.append((msg, ephemeral))

        interaction.followup = SimpleNamespace(send=send)
        viewer.db = SimpleNamespace(vote_image=lambda *a: calls.append(a) or (2, 1))
        with patch.object(viewer, "_timed_defer", defer):
            run(viewer._do_vote(interaction, up))
        return calls, interaction.log

    def test_vote_uses_image_on_screen_and_replies_privately(self):
        calls, log = self._vote(False)
        self.assertEqual(calls, [("u", 7, False)])
        self.assertTrue(log[0][1])
        self.assertIn("👎 1", log[0][0])


class AlbumTests(unittest.TestCase):
    CATS = {"meo": {"label": "Mèo", "nsfw": False}, "x": {"label": "X", "nsfw": True}}

    def _build(self, chu_de, count, stock):
        import cmd_images
        stock = list(stock)

        async def cats():
            return self.CATS

        async def fetch(cat, exclude, reserve=False):
            return stock.pop(0) if stock else None

        async def eta():
            return "sắp có"

        with patch.object(cmd_images, "get_all_categories_async", cats), \
                patch.object(cmd_images, "_fetch_next_image_url", fetch), \
                patch.object(cmd_images, "_next_crawl_eta_text", eta):
            return run(cmd_images._build_album(chu_de, count, SimpleNamespace(is_nsfw=lambda: False)))

    def test_count_is_capped_and_short_stock_is_ok(self):
        embeds, error = self._build("meo", 99, [f"u{i}" for i in range(20)])
        self.assertEqual((len(embeds), error), (10, None))
        embeds, _ = self._build("meo", 5, ["a", "b"])
        self.assertEqual(len(embeds), 2)

    def test_errors(self):
        self.assertIn("Hết ảnh".lower(), self._build("meo", 3, [])[1].lower())
        self.assertIn("NSFW", self._build("x", 3, ["a"])[1])
        self.assertIn("không hợp lệ", self._build("zzz", 3, ["a"])[1])

    def test_each_image_gets_own_message_and_session(self):
        import cmd_images
        sent, saved = [], []

        async def send(embed=None, view=None):
            sent.append(view)
            return SimpleNamespace(id=len(sent))

        fake_db = SimpleNamespace(save_paginator_session=lambda *a: saved.append(a))
        with patch.object(cmd_images, "db", fake_db), \
                patch.object(cmd_images, "bot", SimpleNamespace(loop=FakeLoop())), \
                patch.object(cmd_images, "_build_image_embed", lambda *a: MagicMock()):
            run(cmd_images._send_album(send, [("meo", "Mèo", "a"), ("cho", "Chó", "b")], 7))
        self.assertEqual(sent, [cmd_images.ALBUM_VIEW] * 2)
        self.assertEqual([(s[0], s[1], s[4]) for s in saved], [("1", "meo", ["a"]), ("2", "cho", ["b"])])

    def test_prefix_args(self):
        import cmd_images
        self.assertEqual(cmd_images._parse_album_args(()), (None, 5))
        self.assertEqual(cmd_images._parse_album_args(("10",)), (None, 10))
        self.assertEqual(cmd_images._parse_album_args(("Meo", "3")), ("meo", 3))


class SafetyTests(unittest.TestCase):
    def test_minor_related_categories_are_rejected(self):
        import safety
        for text in ("học sinh nữ", "hoc_sinh", "girl teen", "loli"):
            self.assertTrue(safety.is_unsafe_text(text), text)
        for text in ("cute cats", "cute dogs", "natural scenery", "Mèo méo meo", "canhdep"):
            self.assertFalse(safety.is_unsafe_text(text), text)

    def test_unsafe_category_is_hidden_and_not_crawled(self):
        core.db = SimpleNamespace(get_custom_categories=lambda: {
            "meo": {"label": "Mèo", "keywords": ["cats"]},
            "a": {"label": "A", "keywords": ["học sinh"]},
        })
        core._categories_cache.update({"data": None, "at": 0.0})
        self.assertEqual(list(run(core.get_all_categories_async())), ["meo"])
        with patch.object(crawl_job, "get_db", lambda: {crawl_job.COLLECTION_NAME: None}), \
                patch.object(crawl_job, "_crawl_one_keyword", side_effect=AssertionError):
            self.assertEqual(crawl_job.crawl_category("a", ["học sinh"]), (0, 0, False))

    def test_reset_needs_confirmation(self):
        import cmd_admin
        called = []
        fake = SimpleNamespace(reset_library=lambda: called.append(1) or {
            "images": 1, "custom_categories": 1, "paginator_sessions": 0, "showcase_boards": 0})
        with patch.object(cmd_admin, "db", fake), patch.object(cmd_admin, "bot", SimpleNamespace(loop=FakeLoop())):
            run(cmd_admin._do_reset("co"))
            self.assertEqual(called, [])
            run(cmd_admin._do_reset("xoa het"))
        self.assertEqual(called, [1])


if __name__ == "__main__":
    unittest.main()
