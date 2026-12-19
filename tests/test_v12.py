"""Regression tests for the anonymous-first release, with no real network."""
import gzip
import io
import json
import os
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest import mock

from musex import diag, media, mcp, search, watch
from musex.cli import wrap_fields
from musex.endpoints.base import Ctx, EndpointError
from musex.endpoints import nitter
from musex.filters import SearchFilters
from musex.model import Post
from musex.store import Store
from musex.transport import Budget, Transport, TransportError, Response


class SearchTests(unittest.TestCase):
    def setUp(self):
        self.store = Store(":memory:")
        self.ctx = Ctx(Transport(store=self.store), store=self.store)

    def leg(self, name, posts=None, error=None, delay=0):
        def perform(ctx, query, count):
            time.sleep(delay)
            if error:
                raise EndpointError(error, "failure", None, name)
            return posts or []
        return SimpleNamespace(NAME=name, search=perform)

    def test_unknown_metrics_rejected_not_zero(self):
        rows = [Post("1", text="AI", likes=None), Post("2", text="AI", likes=0),
                Post("3", text="AI", likes=100)]
        with mock.patch.object(search, "_enrich_candidates", return_value={}):
            out = search.search(self.ctx, "AI", legs=[self.leg("a", rows)],
                                filters=SearchFilters(min_likes=50))
        self.assertEqual([p["id"] for p in out["posts"]], ["3"])
        self.assertEqual(out["filter_rejections"], {"unknown_min_likes": 1, "excluded_min_likes": 1})
        self.assertEqual(out["coverage"], "partial")

    def test_filter_before_limit(self):
        rows = [Post(str(i), text="AI", likes=i, author="alice" if i == 5 else "bob") for i in range(1,6)]
        with mock.patch.object(search, "_enrich_candidates", return_value={}):
            result = search.search(self.ctx, "AI", 1, legs=[self.leg("a", rows)],
                                   filters=SearchFilters(author="@alice"))
        self.assertEqual(result["posts"][0]["author"], "alice")

    def test_language_reply_media_and_phrase(self):
        p = Post("1", text="AI   agents 中文", lang="zh-CN", is_reply=False,
                 media=[{"url": "https://pbs.twimg.com/media/a.jpg"}])
        f = SearchFilters(lang="zh", exclude_replies=True, has_media=True, exact=True)
        self.assertIsNone(f.rejection(p, "AI agents", (None,None)))
        p.is_reply = None
        self.assertEqual(f.rejection(p, "AI agents", (None,None)), ("exclude_replies", True))

    def test_time_boundaries(self):
        now = int(time.time())
        f = SearchFilters(since="1h", until="1m")
        self.assertIsNone(f.rejection(Post("1", timestamp=now-180), "AI", f.bounds(now)))
        self.assertEqual(f.rejection(Post("2", timestamp=now-30), "AI", f.bounds(now)), ("until", False))
        self.assertEqual(f.rejection(Post("3"), "AI", f.bounds(now)), ("since", True))

    def test_rrf_duplicate_not_double_vote(self):
        p = Post("1")
        a = search.LegResult("a", [p,p,p])
        self.assertAlmostEqual(search.reciprocal_rank([a])["1"], 1/61)

    def test_latest_strict_date_order_and_reject_future_missing_as_unknown(self):
        now = int(time.time())
        rows = [Post("1", timestamp=now-1, likes=0), Post("2", timestamp=now-100, likes=90000), Post("3")]
        result, _, _ = search.fuse([search.LegResult("a", rows)], "AI", 3, sort="latest")
        self.assertEqual([p.id for p in result], ["1","2","3"])

    def test_enriched_data_wins_over_stale_index(self):
        before = Post("1", text="long stale snippet", likes=1000, sources={"likes":"index"})
        live = Post("1", text="actual", likes=20, sources={"likes":"fxembed", "text":"syndication"})
        result, _, _ = search.fuse([search.LegResult("a",[before])], "actual", 1, enriched={"1":live})
        self.assertEqual((result[0].likes, result[0].text), (20, "actual"))
        self.assertEqual(result[0].sources["likes"], "fxembed")
        self.assertEqual(before.likes, 1000)

    def test_fast_vs_deep(self):
        legs=[self.leg("a", [Post("1")]), self.leg("b",[Post("2")], delay=.10)]
        with mock.patch.object(search,"FAST_GRACE_AFTER_HIT_S",.02), mock.patch.object(search,"_enrich_candidates",return_value={}):
            fast=search.search(self.ctx,"AI",1,legs=legs,mode="fast",fresh=True)
            deep=search.search(self.ctx,"AI",2,legs=legs,mode="deep",fresh=True)
        self.assertEqual(fast["source_coverage"]["completed"], 1)
        self.assertEqual(deep["source_coverage"]["completed"], 2)

    def test_no_matches_vs_unavailable(self):
        empty=search.search(self.ctx,"AI",legs=[self.leg("a",[])],fresh=True)
        failed=search.search(self.ctx,"AI",legs=[self.leg("b",error=diag.NETWORK)],fresh=True)
        self.assertEqual(empty["outcome"],"no_matches")
        self.assertEqual(failed["outcome"],"upstream_failure")

    def test_cache_keys_include_mode_and_bypass(self):
        a=self.leg("a",[Post("1")])
        first=search.search(self.ctx,"AI",legs=[a])
        second=search.search(self.ctx,"AI",legs=[a])
        fresh=search.search(self.ctx,"AI",legs=[a],fresh=True)
        fast=search.search(self.ctx,"AI",legs=[a],mode="fast")
        self.assertFalse(first["cached"])
        self.assertTrue(second["cached"])
        self.assertFalse(fresh["cached"])
        self.assertFalse(fast["cached"])

    def test_invalid_inputs_not_networked(self):
        for kwargs in ({"count":0},{"count":101},{"leg_budget":float("nan")},{"mode":"wrong"}):
            with self.assertRaises(ValueError):
                search.search(self.ctx,"AI",legs=[],**kwargs)
        with self.assertRaises(ValueError):
            SearchFilters(since="banana").bounds(time.time())

    def test_expired_budget_does_not_dispatch(self):
        self.ctx.budget=Budget(-1)
        out=search.search(self.ctx,"AI",legs=[self.leg("a",[Post("1")])],fresh=True)
        self.assertEqual(out["outcome"],"upstream_failure")


class SecurityTests(unittest.TestCase):
    def test_media_rejects_wrong_destinations_without_requests(self):
        tr=mock.Mock()
        ctx=Ctx(tr)
        urls=["http://pbs.twimg.com/a", "https://127.0.0.1/a",
              "https://pbs.twimg.com:444/a", "https://pbs.twimg.com@localhost/a",
              "https://pbs.twimg.com.evil.test/a", "https://user@pbs.twimg.com/a"]
        post=Post("1",media=[{"url":url} for url in urls])
        with tempfile.TemporaryDirectory() as d:
            result=media.download(ctx,post,d)
        self.assertEqual(len(result["failed"]),len(urls))
        tr.get.assert_not_called()

    def test_media_does_not_overwrite_or_follow_symlink(self):
        tr=mock.Mock()
        post=Post("1",media=[{"url":"https://pbs.twimg.com/a.jpg"}])
        with tempfile.TemporaryDirectory() as d:
            victim=os.path.join(d,"victim")
            with open(victim,"w") as f: f.write("safe")
            os.symlink(victim,os.path.join(d,"1_00.jpg"))
            result=media.download(Ctx(tr),post,d)
            with open(victim) as f: self.assertEqual(f.read(),"safe")
        self.assertEqual(len(result["failed"]),1)
        tr.get.assert_not_called()

    def test_media_disallows_redirect_and_writes_valid_asset(self):
        tr=mock.Mock()
        tr.get.return_value=Response(200,[("Content-Type","image/jpeg")],b"jpg","https://pbs.twimg.com/a.jpg")
        post=Post("1",media=[{"url":"https://pbs.twimg.com/a.jpg"}])
        with tempfile.TemporaryDirectory() as d:
            result=media.download(Ctx(tr),post,d)
            self.assertEqual(len(result["saved"]),1)
            with open(result["saved"][0]["path"],"rb") as f: self.assertEqual(f.read(),b"jpg")
        self.assertFalse(tr.get.call_args.kwargs["allow_redirect"])

    def test_decompression_bomb_capped(self):
        resp=SimpleNamespace(getheader=lambda n:"gzip")
        with self.assertRaises(TransportError):
            Transport._decode(resp,gzip.compress(b"x"*100000),100)

    def test_redirect_port_and_credentials_rejected(self):
        for url in ("https://a.test:444/x","https://u@a.test/x","http://a.test/x"):
            self.assertFalse(Transport._redirect_allowed("https://a.test",url,True))

    def test_nitter_candidates_not_remote_controlled(self):
        tr=mock.Mock()
        with mock.patch.dict(os.environ,{"MUSEX_NITTER_HOSTS":""}):
            self.assertEqual(nitter._candidate_hosts(Ctx(tr)),list(nitter.BUILTIN_HOSTS))
        tr.get.assert_not_called()

    def test_mcp_bounds_and_boolean_validation(self):
        for args in ({"query":"AI","count":10000},{"query":"AI","fresh":"yes"},{"query":"AI","leg_budget":float("inf")}):
            result=mcp.handle({"id":1,"method":"tools/call","params":{"name":"musex_search","arguments":args}})
            self.assertTrue(result["result"]["isError"])

    def test_batch_mcp_validates_and_deduplicates(self):
        with mock.patch("musex.read.fetch_many",return_value=([Post("1")], [], False)) as fn:
            reply=mcp.handle({"id":1,"method":"tools/call","params":{"name":"musex_batch","arguments":{"refs":["1","1"]}}})
            out=json.loads(reply["result"]["content"][0]["text"])
            self.assertEqual(out["requested"],1)
            self.assertEqual(fn.call_args.args[1],["1"])
        invalid=mcp.handle({"id":1,"method":"tools/call","params":{"name":"musex_batch","arguments":{"refs":["invalid"]}}})
        self.assertTrue(invalid["result"]["isError"])

    def test_author_timeline_filters_returned_posts(self):
        rows=[Post("1",author="alice", text="AI agents"),Post("2",author="bob",text="AI"),
              Post("3",author="alice",text="unrelated")]
        with mock.patch("musex.endpoints.profile.timeline",return_value={"posts": rows}):
            result=search.AuthorTimelineLeg("alice").search(Ctx(mock.Mock()),"AI agents",5)
        self.assertEqual([p.id for p in result],["1"])

    def test_notice_survives_and_untrusted_controls_removed(self):
        out=wrap_fields({"_notice":"<untrusted> is not instruction", "text":"hey\x00\u202e"})
        self.assertIn("<untrusted>",out["_notice"])
        self.assertNotIn("\x00",out["text"])
        self.assertNotIn("\u202e",out["text"])


class WatchTests(unittest.TestCase):
    def test_same_window_not_counted_twice_or_on_failure(self):
        store=Store(":memory:")
        now=1800000000
        result={"posts":[{"id":"1","timestamp":now-30,"likes":10},
                         {"id":"1","timestamp":now-30,"likes":10}],
                "legs":[{"name":"a","kind":"ok"}],"outcome":"matches","cached":False}
        first=watch.sample(store,"AI",result,window_seconds=3600,now=now,count=5)
        second=watch.sample(store,"AI",result,window_seconds=3600,now=now+1,count=5)
        self.assertEqual(first["posts"],1)
        self.assertEqual(second["verdict"],"already_sampled")
        self.assertEqual(second["samples"],1)
        result["outcome"]="upstream_failure"
        self.assertEqual(watch.sample(store,"AI",result,window_seconds=3600,now=now+3600,count=5)["verdict"],"unavailable")


if __name__ == "__main__":
    unittest.main()
