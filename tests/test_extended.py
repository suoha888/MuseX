"""Tests for the parts added or repaired in the open-source release.

Everything here is a pure function or an injected stub: no test touches the
network, so the suite stays runnable in CI without credentials.
"""
import json
import os
import tempfile
import unittest

from xread import article, diag, grok, media, mcp, parsers, transport
from xread.model import Post
from xread.store import Store


# --------------------------------------------------------------------- helpers


class _Env:
    """Set env vars for one test and restore them afterwards."""

    KEYS = ("XREAD_XAI_API_KEY", "XAI_API_KEY", "XREAD_GROK_COOKIES",
            "XREAD_GROK_COOKIE_FILE", "XREAD_GROK_BACKEND", "XREAD_GROK_MODEL")

    def __init__(self, **values):
        self.values = values
        self.saved = {}

    def __enter__(self):
        for key in self.KEYS:
            self.saved[key] = os.environ.pop(key, None)
        for key, value in self.values.items():
            os.environ[key] = value
        return self

    def __exit__(self, *exc):
        for key in self.KEYS:
            os.environ.pop(key, None)
            if self.saved.get(key) is not None:
                os.environ[key] = self.saved[key]
        return False


def _store():
    return Store(path=":memory:")


# ---------------------------------------------------------------- vxtwitter


VX_FLAT = {
    "tweetID": "20",
    "user_screen_name": "jack",
    "user_name": "jack",
    "text": "just setting up my twttr",
    "date": "Tue Mar 21 20:50:14 +0000 2006",
    "date_epoch": 1142974214,
    "likes": 325161,
    "retweets": 125167,
    "replies": 19255,
    "tweetURL": "https://x.com/jack/status/20",
    "replyingToID": None,
    "qrtURL": None,
    "media_extended": [],
}


class TestVxFlatParser(unittest.TestCase):
    def test_parses_the_real_flat_shape(self):
        post = parsers.from_vx_flat(VX_FLAT)
        self.assertIsNotNone(post)
        self.assertEqual(post.id, "20")
        self.assertEqual(post.author, "jack")
        self.assertEqual(post.likes, 325161)
        self.assertEqual(post.reposts, 125167)
        self.assertEqual(post.timestamp, 1142974214)
        self.assertEqual(post.sources.get("text"), "vxtwitter")

    def test_this_shape_has_no_tweet_wrapper(self):
        # The fxtwitter parser is the wrong one for this payload; that mismatch
        # is exactly why the source used to report "no tweet object".
        # unwrap_fx looks for "tweet"/"id"; the flat payload has neither.
        self.assertIsNone(parsers.unwrap_fx(VX_FLAT))
        self.assertIsNone(parsers.from_fx_tweet({"no": "id"}))

    def test_rejects_junk(self):
        self.assertIsNone(parsers.from_vx_flat({}))
        self.assertIsNone(parsers.from_vx_flat("nope"))


# ------------------------------------------------------------------ profile


class TestProfileParser(unittest.TestCase):
    def test_fx2_field_names(self):
        payload = {"code": 200, "user": {
            "screen_name": "jack", "name": "jack",
            "followers": 12425310, "following": 3,
            "statuses": 31318, "joined": "2006-03-21T20:50:14Z",
            "verification": {"verified": True},
            "website": "https://example.com",
        }}
        user = parsers.from_fx_profile(payload)
        self.assertEqual(user["posts"], 31318)   # "statuses", not "tweets"
        self.assertTrue(user["verified"])        # nested under verification
        self.assertEqual(user["created_at"], "2006-03-21T20:50:14Z")

    def test_v1_field_names_still_work(self):
        payload = {"screen_name": "jack", "tweets": 5, "verified": False}
        user = parsers.from_fx_profile(payload)
        self.assertEqual(user["posts"], 5)
        self.assertFalse(user["verified"])


# ----------------------------------------------------------------- transport


class TestRedirectDoesNotConsumeRetries(unittest.TestCase):
    def _transport(self, responses):
        t = transport.Transport(store=_store())
        calls = {"n": 0}

        def fake_round(method, url, headers, body, timeout, proxy_kind, circuit_id):
            index = min(calls["n"], len(responses) - 1)
            calls["n"] += 1
            status, location = responses[index]
            head = [("Location", location)] if location else []
            return transport.Response(status, head, b"{}", url)

        t._round = fake_round
        return t, calls

    def test_a_redirect_is_followed_at_zero_retries(self):
        t, calls = self._transport([(301, "https://publish.x.com/oembed?x=1"), (200, None)])
        resp = t.get("https://publish.twitter.com/oembed?x=1", retries=0,
                     extra_redirect_hosts=("publish.x.com",))
        self.assertEqual(resp.status, 200)
        self.assertEqual(calls["n"], 2)

    def test_a_redirect_to_an_unlisted_host_is_refused(self):
        t, _ = self._transport([(301, "https://evil.example/x")])
        with self.assertRaises(transport.TransportError) as ctx:
            t.get("https://publish.twitter.com/oembed", retries=0,
                  extra_redirect_hosts=("publish.x.com",))
        self.assertEqual(ctx.exception.kind, diag.BLOCKED)

    def test_endless_redirects_stop(self):
        t, calls = self._transport([(301, "https://publish.x.com/oembed?n=1")])
        with self.assertRaises(transport.TransportError):
            t.get("https://publish.twitter.com/oembed", retries=0, cache_ttl=None,
                  extra_redirect_hosts=("publish.x.com",), same_host_only=False)
        self.assertLessEqual(calls["n"], transport.MAX_REDIRECTS + 2)


# ------------------------------------------------------------ long-form text


class TestJavaScriptUnescape(unittest.TestCase):
    def test_unescapes_the_double_escaped_page_json(self):
        raw = r'{\"note_tweet\":{\"text\":\"line one\\nline two\"}}'
        plain = article.js_unescape(raw)
        self.assertIn('"note_tweet"', plain)
        self.assertIn(r"line one\nline two", plain)

    def test_leaves_plain_text_alone(self):
        self.assertEqual(article.js_unescape("no escapes here"), "no escapes here")


NOTE_PAGE = (
    r'<script>window.__DATA__ = "{\"props\":{\"id\":\"1111222233334444555\",'
    r'\"note_tweet\":{\"note_tweet_results\":{\"result\":{\"text\":\"'
    r'The short version. ' + "x" * 400 + r' And the rest.\"}}}}}"</script>'
)


class TestNoteExtraction(unittest.TestCase):
    def test_recovers_the_note_from_a_double_escaped_page(self):
        out = article.extract_note_text(NOTE_PAGE, "1111222233334444555",
                                        "The short version.")
        self.assertTrue(out["ok"])
        self.assertEqual(out["method"], "scoped")
        self.assertGreater(len(out["text"]), 400)

    def test_reports_failure_instead_of_inventing_text(self):
        out = article.extract_note_text("<html>nothing here</html>", "1", "hello")
        self.assertFalse(out["ok"])
        self.assertTrue(out["warnings"])


ARTICLE_BLOCKS = [
    {"type": "header-two", "text": "A heading"},
    {"type": "unstyled", "text": "First paragraph."},
    {"type": "atomic", "text": "", "url": "https://pbs.twimg.com/media/a.jpg"},
    {"type": "list-item", "text": "a list point"},
]


class TestArticleRendering(unittest.TestCase):
    def test_blocks_render_with_media_and_provenance(self):
        blocks = [article.normalise_block(b, i) for i, b in enumerate(ARTICLE_BLOCKS)]
        rendered = article.render_blocks([b for b in blocks if b], [])
        text = rendered["text"]
        self.assertIn("## A heading", text)
        self.assertIn("a list point", text)
        self.assertIn("[media #2]", text)
        self.assertIn("pbs.twimg.com", text)

    def test_json_escaped_content_state_is_found(self):
        raw_state = json.dumps([{"type": "unstyled", "text": "hello article"}])
        escaped = raw_state.replace('"', r'\"')
        page = 'x = "{\\"content_state\\":{\\"blocks\\":' + escaped + '}" '
        states = article.find_content_states(page)
        self.assertTrue(states)
        rows = article._parse_json_list(states[0][0])
        self.assertEqual(rows[0]["text"], "hello article")

    def test_paywall_is_reported_not_parsed_as_failure(self):
        self.assertTrue(article.is_paywalled('{"is_paywalled":true}'))
        self.assertFalse(article.is_paywalled('{"is_paywalled":false}'))


# --------------------------------------------------------------------- grok


XAI_PAYLOAD = {
    "choices": [{"message": {"content":
        "People are arguing about it. See https://x.com/alice/status/1234567890123456789 "
        "and https://twitter.com/bob/status/9876543210987654321 ."}}],
    "citations": ["https://x.com/carol/status/1111222233334444555"],
}


GROK_STREAM = "\n".join([
    json.dumps({"result": {"response": {"token": "Hel"}}}),
    json.dumps({"result": {"response": {"token": "lo "}}}),
    json.dumps({"result": {"response": {"modelResponse": {
        "message": "Hello https://x.com/dave/status/2222333344445555666"}}}}),
])


class TestGrokParsing(unittest.TestCase):
    def test_xai_answer_and_citations(self):
        out = grok.parse_xai(XAI_PAYLOAD)
        ids = [c["id"] for c in out["citations"]]
        self.assertIn("1234567890123456789", ids)
        self.assertIn("9876543210987654321", ids)
        self.assertIn("1111222233334444555", ids)   # from the citations array
        self.assertEqual(len(ids), len(set(ids)))

    def test_xai_empty_payload_is_not_an_answer(self):
        self.assertEqual(grok.parse_xai({})["answer"], "")

    def test_session_stream_prefers_the_complete_message(self):
        out = grok.parse_grok_stream(GROK_STREAM)
        self.assertTrue(out["answer"].startswith("Hello"))
        self.assertEqual(out["citations"][0]["id"], "2222333344445555666")

    def test_session_stream_survives_a_truncated_body(self):
        truncated = "\n".join(GROK_STREAM.splitlines()[:2])
        out = grok.parse_grok_stream(truncated)
        self.assertEqual(out["answer"], "Hello ")

    def test_bare_ids_are_only_used_when_no_link_is_present(self):
        with_links = grok.extract_status_links("see https://x.com/a/status/1234567890123456789")
        self.assertEqual(len(with_links), 1)
        bare = grok.extract_status_links("that post got 1234567890123456789 views")
        self.assertEqual(bare[0]["id"], "1234567890123456789")


class TestGrokCredentials(unittest.TestCase):
    def test_unconfigured_by_default(self):
        with _Env():
            self.assertIsNone(grok.backend())
            self.assertIsNone(grok.xai_key())
            self.assertFalse(grok.probe(None)["ok"])

    def test_xai_key_selects_the_api_backend(self):
        with _Env(XREAD_XAI_API_KEY="test-key-not-real"):
            self.assertEqual(grok.backend(), "xai")
            self.assertEqual(grok.model_name(), grok.XAI_DEFAULT_MODEL)

    def test_an_explicit_backend_is_honoured(self):
        with _Env(XREAD_XAI_API_KEY="k", XREAD_GROK_BACKEND="session"):
            self.assertIsNone(grok.backend())          # no cookie yet
        with _Env(XREAD_GROK_COOKIES="a=1; b=2", XREAD_GROK_BACKEND="session"):
            self.assertEqual(grok.backend(), "session")

    def test_cookie_file_formats(self):
        with tempfile.TemporaryDirectory() as tmp:
            inline = os.path.join(tmp, "inline.txt")
            with open(inline, "w") as fh:
                fh.write("sso=abc; sso-rw=def\n")
            netscape = os.path.join(tmp, "cookies.txt")
            with open(netscape, "w") as fh:
                fh.write("# Netscape HTTP Cookie File\n")
                fh.write(".grok.com\tTRUE\t/\tTRUE\t0\tsso\tabc\n")
            with _Env(XREAD_GROK_COOKIE_FILE=inline):
                self.assertEqual(grok.grok_cookie(), "sso=abc; sso-rw=def")
            with _Env(XREAD_GROK_COOKIE_FILE=netscape):
                self.assertEqual(grok.grok_cookie(), "sso=abc")

    def test_the_hint_names_variables_but_never_a_value(self):
        with _Env(XREAD_XAI_API_KEY="super-secret-value"):
            hint = grok.setup_hint()
        self.assertIn("XREAD_XAI_API_KEY", hint)
        self.assertNotIn("super-secret-value", hint)

    def test_no_credentials_is_a_typed_failure(self):
        with _Env():
            from xread.endpoints.base import EndpointError
            with self.assertRaises(EndpointError) as ctx:
                grok.ask(None, "anything")
        self.assertEqual(ctx.exception.kind, diag.NO_CREDENTIALS)

    def test_xai_request_never_puts_the_key_in_a_url(self):
        # The key travels in the Authorization header only.
        self.assertNotIn("key", grok.XAI_URL.lower())


# -------------------------------------------------------------------- media


class TestMediaPlan(unittest.TestCase):
    def test_original_resolution_is_preferred_and_names_are_safe(self):
        post = Post(id="123", author="jack", media=[
            {"url": "https://pbs.twimg.com/media/a.jpg?name=small", "type": "photo"},
            {"url": "https://pbs.twimg.com/media/a.jpg?name=small", "type": "photo"},
            {"url": "https://pbs.twimg.com/ext_tw_video_thumb/1/pu/img/x.jpg?name=small", "type": "video"},
            {"url": "https://video.twimg.com/x/y.mp4", "type": "video"},
        ])
        jobs = media.plan(post)
        self.assertEqual(len(jobs), 3)                     # de-duplicated
        self.assertIn("name=orig", jobs[0]["url"])
        self.assertIn("poster frame", jobs[1]["note"])
        self.assertEqual(jobs[2]["filename"], "123_03.mp4")
        self.assertEqual(jobs[2]["note"], "")

    def test_extensionless_pbs_format_is_preserved(self):
        url = media.original_url("https://pbs.twimg.com/media/ABC123?format=png&name=small")
        self.assertIn("format=png", url)
        self.assertIn("name=orig", url)
        self.assertEqual(media._extension(url, "photo"), "png")

    def test_extension_falls_back_when_the_url_has_none(self):
        self.assertEqual(media._extension("https://pbs.twimg.com/media/abc", "photo"), "jpg")
        self.assertEqual(media._extension("https://video.twimg.com/x/y.mp4", "video"), "mp4")

    def test_no_media_returns_clean_manifest(self):
        post = Post(id="99", author="jack", media=[])
        with tempfile.TemporaryDirectory() as tmp:
            out = media.download(None, post, tmp)
        self.assertEqual(out["requested"], 0)
        self.assertEqual(out["coverage"], "complete")
        self.assertIn("no media", out["note"])


# ---------------------------------------------------------------------- mcp


class TestMcpProtocol(unittest.TestCase):
    def test_initialize_and_tools_list(self):
        init = mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        self.assertEqual(init["result"]["serverInfo"]["name"], "MuseX")
        listed = mcp.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        names = {t["name"] for t in listed["result"]["tools"]}
        self.assertIn("xread_read", names)
        self.assertIn("xread_grok", names)
        for tool in listed["result"]["tools"]:
            self.assertTrue(tool["description"])
            self.assertEqual(tool["inputSchema"]["type"], "object")

    def test_notifications_get_no_response(self):
        self.assertIsNone(mcp.handle(
            {"jsonrpc": "2.0", "method": "notifications/initialized"}))

    def test_unknown_tool_is_an_error(self):
        out = mcp.handle({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                          "params": {"name": "nope"}})
        self.assertEqual(out["error"]["code"], -32602)

    def test_unknown_method_is_an_error(self):
        out = mcp.handle({"jsonrpc": "2.0", "id": 4, "method": "no/such"})
        self.assertEqual(out["error"]["code"], -32601)

    def test_bad_arguments_do_not_traceback(self):
        out = mcp.handle({"jsonrpc": "2.0", "id": 5, "method": "tools/call",
                          "params": {"name": "xread_read", "arguments": {"ref": "not a link"}}})
        self.assertTrue(out["result"]["isError"])
        self.assertIn("invalid arguments", out["result"]["content"][0]["text"])


# --------------------------------------------------------------------- misc


class TestDiagnostics(unittest.TestCase):
    def test_no_credentials_has_guidance(self):
        table = diag.explain(diag.NO_CREDENTIALS, "grok")
        self.assertTrue(table["causes"])
        self.assertTrue(table["actions"])


if __name__ == "__main__":
    unittest.main()


# ---------------------------------------------------- profile fallback (mock)


class TestProfileFallback(unittest.TestCase):
    def test_profile_is_derived_from_the_timeline_when_the_route_404s(self):
        from unittest import mock
        from xread.endpoints import profile as profile_mod
        from xread.endpoints.base import EndpointError

        timeline_payload = {"code": 200, "results": [
            {"id": "1", "author": {"screen_name": "jack", "name": "jack",
                                   "followers": 10, "following": 2, "statuses": 7,
                                   "verification": {"verified": True},
                                   "description": "bio", "joined": "2006-03-21T20:50:14Z"}},
        ]}
        calls = []

        def fake_get(ctx, url, cache_ttl=600, retries=2):
            calls.append(url)

            class R:
                status = 200

                @staticmethod
                def json():
                    return timeline_payload

            if url.endswith("/statuses?count=10&with_replies=1"):
                return R()
            raise EndpointError(diag.NOT_FOUND, "no profile", 404, profile_mod.NAME)

        ctx = mock.Mock()
        ctx.expired.return_value = False
        with mock.patch.object(profile_mod, "_get", fake_get), \
                mock.patch.object(profile_mod.time, "sleep", lambda *_: None):
            out = profile_mod.profile(ctx, "jack")

        self.assertEqual(out["source"], "fxembed:statuses")
        self.assertEqual(out["user"]["posts"], 7)
        self.assertTrue(out["user"]["verified"])
        self.assertTrue(any("/statuses" in c for c in calls))


# ---------------------------------------------- search-users & nitter fallback


NITTER_USERS_HTML = """
<div class="timeline">
  <div class="timeline-item" data-username="karpathy">
    <a class="tweet-link" href="/karpathy"></a>
    <div class="tweet-body profile-result">
      <div class="tweet-header">
        <a class="fullname" href="/karpathy" title="Andrej Karpathy">Andrej Karpathy</a>
        <div class="verified-icon blue"></div>
        <a class="username" href="/karpathy">@karpathy</a>
      </div>
      <div class="tweet-content media-body" dir="auto">Building AI tools.</div>
    </div>
  </div>
  <div class="timeline-item" data-username="i">
    <a class="fullname" href="/i">Reserved</a>
  </div>
  <div class="timeline-item" data-username="karpathy">
    <a class="fullname" href="/karpathy">Duplicate</a>
  </div>
</div>
"""


class TestNitterUserSearch(unittest.TestCase):
    def test_parses_users_and_filters_reserved_and_dupes(self):
        from xread import parsers_search

        users = parsers_search.parse_nitter_users(NITTER_USERS_HTML)
        self.assertEqual(len(users), 1)
        self.assertEqual(users[0]["screen_name"], "karpathy")
        self.assertEqual(users[0]["name"], "Andrej Karpathy")
        self.assertTrue(users[0]["verified"])
        self.assertEqual(users[0]["description"], "Building AI tools.")
        self.assertEqual(users[0]["url"], "https://x.com/karpathy")

    def test_search_users_falls_back_to_nitter_on_503(self):
        from unittest import mock
        from xread.endpoints import nitter as nitter_ep, profile as profile_mod
        from xread.endpoints.base import EndpointError

        ctx = mock.Mock()
        ctx.enabled.return_value = True
        ctx.expired.return_value = False
        ctx.store = _store()

        def fail_fx(*_a, **_kw):
            raise EndpointError(diag.FAILED, "HTTP 503", 503, profile_mod.NAME)

        fake_users = [{"screen_name": "karpathy", "name": "Andrej Karpathy",
                       "description": "AI", "followers": None, "following": None,
                       "verified": True, "url": "https://x.com/karpathy"}]
        with mock.patch.object(profile_mod, "_get", fail_fx), \
                mock.patch.object(nitter_ep, "search_users", return_value=(fake_users, "cur1")):
            out = profile_mod.search_users(ctx, "karpathy", count=5)

        self.assertEqual(out["source"], "nitter")
        self.assertEqual(len(out["users"]), 1)
        self.assertEqual(out["users"][0]["screen_name"], "karpathy")
        self.assertEqual(out["cursor"], "cur1")
        self.assertTrue(any("503" in n for n in out["notes"]))

    def test_search_users_raises_when_both_sources_fail(self):
        from unittest import mock
        from xread.endpoints import nitter as nitter_ep, profile as profile_mod
        from xread.endpoints.base import EndpointError

        ctx = mock.Mock()
        ctx.enabled.return_value = True
        ctx.expired.return_value = False
        ctx.store = _store()

        with mock.patch.object(profile_mod, "_get",
                               side_effect=EndpointError(diag.FAILED, "HTTP 503", 503, "profile")), \
                mock.patch.object(nitter_ep, "search_users",
                                  side_effect=EndpointError(diag.BLOCKED, "no host", None, "nitter")):
            with self.assertRaises(EndpointError) as err:
                profile_mod.search_users(ctx, "karpathy", count=5)
        self.assertIn("503", err.exception.detail)
        self.assertIn("nitter", err.exception.detail)


# --------------------------------------------------- grok Responses API + probe


XAI_RESPONSES_PAYLOAD = {
    "id": "resp-123",
    "object": "response",
    "model": "grok-4",
    "output": [
        {
            "type": "message",
            "role": "assistant",
            "content": [
                {
                    "type": "output_text",
                    "text": "Discussion centers on X updates [[1]](https://x.com/i/status/1975607901571199086).",
                    "annotations": [
                        {"type": "url_citation", "url": "https://x.com/alice/status/1975607901571199099"},
                    ],
                }
            ],
        }
    ],
    "citations": [
        "https://x.com/i/web/status/1975607901571199088",
        "https://x.com/i/status/1975607901571199086",
    ],
}


class TestGrokResponsesApi(unittest.TestCase):
    def test_parses_responses_api_and_normalizes_i_status(self):
        out = grok.parse_xai(XAI_RESPONSES_PAYLOAD)
        self.assertIn("Discussion centers", out["answer"])
        by_id = {c["id"]: c for c in out["citations"]}
        self.assertIn("1975607901571199086", by_id)
        self.assertIn("1975607901571199099", by_id)
        self.assertIn("1975607901571199088", by_id)
        # Reserved route segment "i" must not be reported as an author handle
        self.assertEqual(by_id["1975607901571199086"]["author"], "")
        self.assertEqual(by_id["1975607901571199088"]["author"], "")
        self.assertEqual(by_id["1975607901571199099"]["author"], "alice")

    def test_xai_request_uses_responses_endpoint_and_x_search_tool(self):
        from unittest import mock

        captured = {}

        def fake_request(method, url, **kw):
            captured["method"] = method
            captured["url"] = url
            captured["headers"] = kw.get("headers") or {}
            captured["body"] = json.loads(kw["body"].decode("utf-8"))
            return transport.Response(200, [], json.dumps(XAI_RESPONSES_PAYLOAD).encode(), url)

        ctx = mock.Mock()
        ctx.slice.return_value = 30.0
        ctx.store = _store()
        ctx.transport.request.side_effect = fake_request

        with _Env(XREAD_XAI_API_KEY="test-key"):
            out = grok.ask(ctx, "what is X saying?", limit_posts=0)

        self.assertEqual(captured["url"], "https://api.x.ai/v1/responses")
        self.assertEqual(captured["body"]["tools"], [{"type": "x_search"}])
        self.assertNotIn("search_parameters", captured["body"])
        self.assertEqual(captured["headers"]["Authorization"], "Bearer test-key")
        self.assertEqual(out["backend"], "xai")

    def test_xai_probe_checks_models_endpoint_without_spending_search(self):
        from unittest import mock

        urls = []

        def fake_get(url, **kw):
            urls.append(url)
            return transport.Response(200, [], b'{"data":[]}', url)

        ctx = mock.Mock()
        ctx.slice.return_value = 10.0
        ctx.transport.get.side_effect = fake_get

        with _Env(XREAD_XAI_API_KEY="test-key"):
            res = grok.probe(ctx)

        self.assertTrue(res["ok"])
        self.assertEqual(urls, [grok.XAI_MODELS_URL])


# ------------------------------------------- search compliance & no-tor fast-fail


class TestSearchLegsCompliance(unittest.TestCase):
    def test_startpage_skips_fast_without_tor_and_blocks_without_solving_when_forced(self):
        from unittest import mock
        from xread.endpoints import startpage
        from xread.endpoints.base import EndpointError

        calls = []

        def fake_get(url, **kw):
            calls.append(url)
            return transport.Response(200, [], b'<script id="anubis_challenge">{}</script>', url)

        ctx = mock.Mock()
        ctx.enabled.return_value = True
        ctx.expired.return_value = False
        ctx.slice.return_value = 10.0
        ctx.store = _store()
        ctx.transport.get.side_effect = fake_get

        with mock.patch.object(startpage, "egress", return_value=None):
            # Default without Tor: 0 network calls, immediate skip
            with self.assertRaises(EndpointError) as err_skip:
                startpage.search(ctx, "openai", 5)
            self.assertEqual(err_skip.exception.kind, diag.BLOCKED)
            self.assertEqual(len(calls), 0)

            # With XREAD_TRY_DIRECT_CHALLENGED=1: 1 direct call, no PoW solve
            with mock.patch.dict(os.environ, {"XREAD_TRY_DIRECT_CHALLENGED": "1"}):
                with self.assertRaises(EndpointError) as err:
                    startpage.search(ctx, "openai", 5)
            probe_res = startpage.probe(ctx)

        self.assertEqual(err.exception.kind, diag.BLOCKED)
        self.assertEqual(len(calls), 2)  # 1 for forced search + 1 for probe
        self.assertFalse(probe_res["ok"])
        self.assertIn("challenge", probe_res["detail"])

    def test_ddg_skips_fast_without_tor_and_fails_fast_when_forced(self):
        from unittest import mock
        from xread.endpoints import ddg
        from xread.endpoints.base import EndpointError

        calls = []

        def fake_get(url, **kw):
            calls.append(url)
            return transport.Response(202, [], b"bots use DuckDuckGo", url)

        ctx = mock.Mock()
        ctx.enabled.return_value = True
        ctx.expired.return_value = False
        ctx.slice.return_value = 10.0
        ctx.store = _store()
        ctx.transport.get.side_effect = fake_get

        with mock.patch.object(ddg, "egress", return_value=None):
            with self.assertRaises(EndpointError) as err_skip:
                ddg.search(ctx, "openai", 5)
            self.assertEqual(err_skip.exception.kind, diag.BLOCKED)
            self.assertEqual(len(calls), 0)

            with mock.patch.dict(os.environ, {"XREAD_TRY_DIRECT_CHALLENGED": "1"}):
                with self.assertRaises(EndpointError) as err:
                    ddg.search(ctx, "openai", 5)

        self.assertEqual(err.exception.kind, diag.BLOCKED)
        self.assertEqual(len(calls), 1)  # single direct attempt, not 4


# ------------------------------------------------------ store, timeline, mcp


class TestStorePruneAndTimeline(unittest.TestCase):
    def test_cache_prune_keeps_newest_rows(self):
        st = _store()
        st.cache_put("k1", {"v": 1}, 3600)
        st._execute("UPDATE cache SET fetched_at = 100 WHERE key = 'k1'")
        st.cache_put("k2", {"v": 2}, 3600)
        st._execute("UPDATE cache SET fetched_at = 200 WHERE key = 'k2'")
        st.cache_put("k3", {"v": 3}, 3600)
        st._execute("UPDATE cache SET fetched_at = 300 WHERE key = 'k3'")
        st.cache_prune(limit=2)
        self.assertIsNone(st.cache_get("k1"))
        self.assertEqual(st.cache_get("k2"), {"v": 2})
        self.assertEqual(st.cache_get("k3"), {"v": 3})

    def test_timeline_pages_past_replies_when_include_replies_false(self):
        from unittest import mock
        from xread.endpoints import profile as profile_mod

        pages = [
            ([{"id": "10", "text": "r1", "replying_to_status_id": "1"},
              {"id": "11", "text": "orig1"}], "cur2", False, False),
            ([{"id": "12", "text": "orig2"}], None, False, True),
        ]
        idx = {"n": 0}

        def fake_page(ctx, handle, size, cursor, notes):
            res = pages[idx["n"]]
            idx["n"] += 1
            return res

        ctx = mock.Mock()
        with mock.patch.object(profile_mod, "_statuses_page", fake_page):
            out = profile_mod.timeline(ctx, "jack", count=2, include_replies=False, pages=2)

        self.assertEqual(idx["n"], 2)
        self.assertEqual([p.id for p in out["posts"]], ["11", "12"])


class TestMcpExtended(unittest.TestCase):
    def test_new_tools_registered_and_read_error_handled(self):
        from unittest import mock
        from xread.read import ReadError

        listed = mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        names = {t["name"] for t in listed["result"]["tools"]}
        for required in ("xread_search_users", "xread_followers", "xread_following", "xread_status"):
            self.assertIn(required, names)

        env = diag.failure("read", diag.NOT_FOUND, "missing")
        with mock.patch("xread.read.fetch_post", side_effect=ReadError(env)):
            out = mcp.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                              "params": {"name": "xread_read", "arguments": {"ref": "20"}}})
        self.assertTrue(out["result"]["isError"])
        body = json.loads(out["result"]["content"][0]["text"])
        self.assertEqual(body["error"]["kind"], diag.NOT_FOUND)

    def test_successful_mcp_tool_includes_agent_notice(self):
        from unittest import mock

        fake_post = Post(id="20", author="jack", text="hello")
        with mock.patch("xread.read.fetch_post", return_value=fake_post), \
                mock.patch("xread.read.complete_post", return_value=fake_post):
            out = mcp.handle({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                              "params": {"name": "xread_read", "arguments": {"ref": "20"}}})
        self.assertFalse(out["result"].get("isError", False))
        body = json.loads(out["result"]["content"][0]["text"])
        self.assertIn("_notice", body)
        self.assertIn("<untrusted", body["post"]["text"])


class TestLauncherAndTorOff(unittest.TestCase):
    def test_launchers_work_from_outside_repo(self):
        import subprocess
        import sys

        repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        for cmd in ([os.path.join(repo, "bin", "musex"), "--version"],
                    [os.path.join(repo, "bin", "xread"), "--version"],
                    [sys.executable, os.path.join(repo, "xread", "__main__.py"), "--version"]):
            proc = subprocess.run(cmd, cwd="/", capture_output=True, text=True, timeout=15)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("MuseX", proc.stdout)

    def test_tor_off_reports_not_configured(self):
        from xread.transport import tor_address

        saved = os.environ.get("XREAD_TOR")
        try:
            os.environ["XREAD_TOR"] = "0"
            self.assertIsNone(tor_address())
        finally:
            if saved is None:
                os.environ.pop("XREAD_TOR", None)
            else:
                os.environ["XREAD_TOR"] = saved


class TestQualityFixes(unittest.TestCase):
    def test_fx2_extracts_nested_replying_to_and_reposted_by(self):
        payload = {
            "id": "200",
            "author": {"screen_name": "alice"},
            "text": "replying",
            "replying_to": {"screen_name": "bob", "status": "100"},
            "reposted_by": {"screen_name": "carol"},
        }
        post = parsers.from_fx2_status(payload)
        self.assertEqual(post.parent_id, "100")
        self.assertEqual(post.reposted_by, "carol")

    def test_media_list_deduplicates_photos_and_all(self):
        post = parsers.from_fx2_status({
            "id": "201",
            "author": {"screen_name": "alice"},
            "text": "pics",
            "media": {
                "photos": [{"url": "https://pbs.twimg.com/media/a.jpg"}],
                "all": [{"url": "https://pbs.twimg.com/media/a.jpg"},
                        {"url": "https://pbs.twimg.com/media/b.jpg"}],
            },
        })
        self.assertEqual([m["url"] for m in post.media],
                         ["https://pbs.twimg.com/media/a.jpg",
                          "https://pbs.twimg.com/media/b.jpg"])

    def test_candidate_ids_skips_loose_junk_and_user_rest_ids(self):
        html = (
            '{"user_results":{"result":{"__typename":"User","rest_id":"1123808797556920325"}}}'
            ' /elonmusk/status/2132003390985249212 '
            ' conversationthread-2132004169938792775 '
            ' random_id=2132139734909059032'
        )
        ids = parsers.candidate_ids(html)
        self.assertEqual(ids, ["2132003390985249212", "2132004169938792775"])

    def test_timeline_drops_other_users_context_but_keeps_reposts(self):
        from unittest import mock
        from xread.endpoints import profile as profile_mod

        rows = [
            {"id": "10", "author": {"screen_name": "levelsio"}, "text": "own post"},
            {"id": "11", "author": {"screen_name": "nsdonati"}, "text": "context reply",
             "replying_to": {"screen_name": "levelsio", "status": "10"}},
            {"id": "12", "author": {"screen_name": "stranger"}, "text": "parent context"},
            {"id": "13", "author": {"screen_name": "friend"}, "text": "rt post",
             "reposted_by": {"screen_name": "levelsio"}},
        ]
        ctx = mock.Mock()
        with mock.patch.object(profile_mod, "_statuses_page",
                               return_value=(rows, None, False, True)):
            out = profile_mod.timeline(ctx, "levelsio", count=10, include_replies=False, pages=1)
        self.assertEqual([p.id for p in out["posts"]], ["10", "13"])

    def test_search_sort_profiles_and_low_signal_dampening(self):
        from xread import search as search_mod

        now = 1_800_000_000.0
        spam = Post(id="1", author="spammer", text="DeepSeek launch",
                    timestamp=int(now - 300), likes=0, reposts=0, replies=0, views=2)
        viral = Post(id="2", author="expert", text="DeepSeek launch analysis",
                     timestamp=int(now - 3600 * 12), likes=5000, reposts=800, replies=200, views=200000)
        leg = search_mod.LegResult(name="nitter", posts=[spam, viral])

        top_posts, _, _ = search_mod.fuse([leg], "DeepSeek launch", 5, now=now, sort="top")
        self.assertEqual(top_posts[0].id, "2")

        bal_posts, _, _ = search_mod.fuse([leg], "DeepSeek launch", 5, now=now, sort="balanced")
        self.assertEqual(bal_posts[0].id, "2")

        lat_posts, _, _ = search_mod.fuse([leg], "DeepSeek launch", 5, now=now, sort="latest")
        self.assertEqual(lat_posts[0].id, "1")


class TestSpeedAndReliability(unittest.TestCase):
    def test_parse_ref_accepts_article_urls_and_normalizes_i_status(self):
        from xread import util

        self.assertEqual(
            util.parse_ref("https://x.com/HeyZaraKhan/article/2068252091861074139"),
            ("HeyZaraKhan", "2068252091861074139"),
        )
        self.assertEqual(
            util.parse_ref("https://x.com/i/status/20"),
            (None, "20"),
        )

    def test_search_users_failures_do_not_trip_profile_or_timeline_circuits(self):
        from xread.endpoints import profile as profile_mod

        st = _store()
        for _ in range(6):
            st.record(profile_mod.EP_SEARCH_USERS, False, diag.FAILED, 10)
        self.assertTrue(st.circuit_open(profile_mod.EP_SEARCH_USERS))
        self.assertFalse(st.circuit_open(profile_mod.NAME))
        self.assertFalse(st.circuit_open(profile_mod.EP_TIMELINE))
        self.assertFalse(st.circuit_open(profile_mod.EP_PEOPLE))

    def test_search_caches_non_empty_results_and_skips_straggler(self):
        import time as _time
        from unittest import mock
        from xread import search as search_mod
        from xread.endpoints.base import Ctx

        st = _store()
        ctx = Ctx(transport=transport.Transport(store=st), store=st)
        calls = {"fast": 0}

        class FastLeg:
            NAME = "fast"

            @staticmethod
            def search(_ctx, query, count):
                calls["fast"] += 1
                return [Post(id=str(100 + i), author="a", text=f"{query} {i}") for i in range(count)]

        class SlowLeg:
            NAME = "slow"

            @staticmethod
            def search(_ctx, query, count):
                _time.sleep(2.0)
                return []

        with mock.patch.object(search_mod, "FAST_GRACE_AFTER_HIT_S", 0.15), \
                mock.patch.object(search_mod, "MAX_WAIT_WITH_HITS_S", 0.3):
            t0 = _time.time()
            r1 = search_mod.search(ctx, "hello", 3, legs=(FastLeg, SlowLeg), leg_budget=5.0)
            dt1 = _time.time() - t0
            r2 = search_mod.search(ctx, "hello", 3, legs=(FastLeg, SlowLeg), leg_budget=5.0)

        self.assertLess(dt1, 1.0)
        self.assertEqual(len(r1["posts"]), 3)
        self.assertEqual(calls["fast"], 1)  # second search hit the 60s cache
        self.assertTrue(r2.get("cached"))

    def test_nitter_uses_short_ttl_for_failed_probes(self):
        from unittest import mock
        from xread.endpoints import nitter
        from xread.endpoints.base import Ctx

        st = _store()
        ctx = Ctx(transport=transport.Transport(store=st), store=st)
        ttls = []
        orig_put = st.cache_put

        def spy_put(key, val, ttl):
            ttls.append((val, ttl))
            return orig_put(key, val, ttl)

        with mock.patch.object(st, "cache_put", side_effect=spy_put), \
                mock.patch.object(nitter, "_probe_uncached", side_effect=["transport", "ok"]):
            nitter._probe_host(ctx, "bad.example")
            nitter._probe_host(ctx, "good.example")

        self.assertEqual(ttls[0], ("transport", nitter.FAIL_TTL))
        self.assertEqual(ttls[1], ("ok", nitter.POOL_TTL))

    def test_store_l1_cache_avoids_repeated_sqlite_reads(self):
        st = _store()
        st.cache_put("fast_key", {"hello": "world"}, 600)
        self.assertEqual(st.cache_get("fast_key"), {"hello": "world"})
        # Even if SQLite query were bypassed, L1 serves it directly
        orig_exec = st._execute
        calls = []

        def spy_exec(*a, **kw):
            calls.append(a[0])
            return orig_exec(*a, **kw)

        st._execute = spy_exec
        self.assertEqual(st.cache_get("fast_key"), {"hello": "world"})
        self.assertEqual(calls, [])

    def test_read_fast_returns_on_first_responder_without_waiting_for_slow_source(self):
        import time as _time
        from unittest import mock
        from xread import read as read_mod
        from xread.endpoints.base import Ctx

        st = _store()
        ctx = Ctx(transport=transport.Transport(store=st), store=st)

        class FastSrc:
            NAME = "fast_src"

            @staticmethod
            def fetch(_ctx, pid, handle=None):
                return Post(id=pid, author="jack", text="fast body", likes=10)

        class SlowSrc:
            NAME = "slow_src"

            @staticmethod
            def fetch(_ctx, pid, handle=None):
                _time.sleep(2.0)
                return Post(id=pid, author="jack", text="slow body", likes=10, views=99)

        with mock.patch.object(read_mod, "PRIMARY", (FastSrc, SlowSrc)):
            t0 = _time.time()
            post = read_mod.fetch_post(ctx, "20", "jack", merge=False, fast=True)
            dt = _time.time() - t0
        self.assertLess(dt, 0.5)
        self.assertEqual(post.text, "fast body")

    def test_replies_skips_page_fetch_when_conversation_met_count(self):
        from unittest import mock
        from xread import graph
        from xread.endpoints import fxembed, page
        from xread.endpoints.base import Ctx

        st = _store()
        ctx = Ctx(transport=transport.Transport(store=st), store=st)
        fake_conv = {
            "root": Post(id="20", author="jack", text="root"),
            "thread": [],
            "replies": [Post(id=str(100 + i), author="u", text=f"r{i}") for i in range(5)],
            "cursor": None,
            "has_more": False,
        }
        with mock.patch.object(fxembed, "conversation", return_value=fake_conv), \
                mock.patch.object(page, "fetch_html") as m_page:
            out = graph.build_replies(ctx, "20", "jack", count=5, pages=1)
        self.assertEqual(out["count"], 5)
        m_page.assert_not_called()

    def test_mcp_reuses_shared_transport_across_calls(self):
        c1 = mcp._ctx(30.0)
        c2 = mcp._ctx(60.0)
        self.assertIs(c1.transport, c2.transport)
        self.assertIsNot(c1.budget, c2.budget)


class DaemonTests(unittest.TestCase):
    """Tests for the zero-config auto-daemon (`xread.daemon`) and `bin/xread`."""

    def setUp(self):
        # Some sandboxes expose AF_UNIX constants but forbid binding a socket.
        # Skip only when the OS itself rejects an independent socket probe.
        import errno
        import socket
        if not hasattr(socket, "AF_UNIX"):
            self.skipTest("AF_UNIX not supported")
        with tempfile.TemporaryDirectory() as tmp:
            try:
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                    sock.bind(os.path.join(tmp, "probe.sock"))
            except OSError as exc:
                if exc.errno in (errno.EPERM, errno.EACCES, errno.EAFNOSUPPORT):
                    self.skipTest(f"AF_UNIX socket bind unavailable: {exc}")
                raise

    @staticmethod
    def _rpc(sock_path: str, payload: dict) -> dict:
        import json as _json
        import socket as _socket

        s = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
        try:
            s.settimeout(5.0)
            s.connect(sock_path)
            s.sendall((_json.dumps(payload) + "\n").encode("utf-8"))
            chunks = []
            while True:
                c = s.recv(65536)
                if not c:
                    break
                chunks.append(c)
            return _json.loads(b"".join(chunks).decode("utf-8"))
        finally:
            s.close()

    def test_daemon_concurrent_isolation_and_shutdown(self):
        import socket as _socket
        import sys as _sys
        import tempfile
        import threading
        import time as _time
        from xread import daemon

        if not hasattr(_socket, "AF_UNIX"):
            self.skipTest("AF_UNIX not supported")

        def fake_dispatch(argv):
            tag = argv[0]
            _sys.stdout.write(f"OUT:{tag}\n")
            _time.sleep(0.02)
            _sys.stderr.write(f"ERR:{tag}\n")
            return int(argv[1])

        with tempfile.TemporaryDirectory() as tmp:
            sock_path = os.path.join(tmp, "d.sock")
            srv = daemon.DaemonServer(
                sock_path=sock_path, idle_timeout=5.0, fingerprint="fp1", dispatch=fake_dispatch
            )
            self.assertTrue(srv.bind())
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                ping = self._rpc(sock_path, {"action": "ping"})
                self.assertTrue(ping["ok"])
                self.assertEqual(ping["fingerprint"], "fp1")

                results = {}

                def worker(i):
                    results[i] = self._rpc(
                        sock_path, {"argv": [f"req-{i}", str(i % 3)], "fingerprint": "fp1"}
                    )

                threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
                for th in threads:
                    th.start()
                for th in threads:
                    th.join(timeout=5.0)

                for i in range(6):
                    self.assertEqual(results[i]["stdout"], f"OUT:req-{i}\n")
                    self.assertEqual(results[i]["stderr"], f"ERR:req-{i}\n")
                    self.assertEqual(results[i]["rc"], i % 3)

                stop = self._rpc(sock_path, {"action": "shutdown"})
                self.assertTrue(stop["stopping"])
                t.join(timeout=3.0)
                self.assertFalse(t.is_alive())
                self.assertFalse(os.path.exists(sock_path))
            finally:
                srv.stop()
                t.join(timeout=2.0)

    def test_daemon_stale_fingerprint_retires_server(self):
        import socket as _socket
        import tempfile
        import threading
        from xread import daemon

        if not hasattr(_socket, "AF_UNIX"):
            self.skipTest("AF_UNIX not supported")

        with tempfile.TemporaryDirectory() as tmp:
            sock_path = os.path.join(tmp, "d.sock")
            srv = daemon.DaemonServer(
                sock_path=sock_path, idle_timeout=5.0, fingerprint="old-fp", dispatch=lambda a: 0
            )
            self.assertTrue(srv.bind())
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                resp = self._rpc(sock_path, {"argv": ["status"], "fingerprint": "new-fp"})
                self.assertTrue(resp.get("stale"))
                t.join(timeout=3.0)
                self.assertFalse(t.is_alive())
                self.assertFalse(os.path.exists(sock_path))
            finally:
                srv.stop()
                t.join(timeout=2.0)

    def test_daemon_idle_auto_exit(self):
        import socket as _socket
        import tempfile
        import threading
        from xread import daemon

        if not hasattr(_socket, "AF_UNIX"):
            self.skipTest("AF_UNIX not supported")

        with tempfile.TemporaryDirectory() as tmp:
            sock_path = os.path.join(tmp, "d.sock")
            srv = daemon.DaemonServer(
                sock_path=sock_path, idle_timeout=0.15, fingerprint="fp", dispatch=lambda a: 0
            )
            self.assertTrue(srv.bind())
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            t.join(timeout=3.0)
            self.assertFalse(t.is_alive())
            self.assertFalse(os.path.exists(sock_path))

    def test_bin_xread_auto_spawns_and_normalizes_paths(self):
        import importlib.machinery
        import importlib.util
        import json as _json
        import socket as _socket
        import subprocess
        import sys as _sys
        import tempfile

        if not hasattr(_socket, "AF_UNIX"):
            self.skipTest("AF_UNIX not supported")

        root = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
        launcher = os.path.join(root, "bin", "xread")
        loader = importlib.machinery.SourceFileLoader("xread_launcher_test", launcher)
        spec = importlib.util.spec_from_loader(loader.name, loader)
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)

        # Path normalization & subcommand detection
        cmd, idx = mod._find_subcommand(["--json", "--budget", "5", "batch", "urls.txt"])
        self.assertEqual((cmd, idx), ("batch", 3))
        norm = mod._normalize_argv(["--json", "batch", "urls.txt"], "batch", 1)
        self.assertEqual(norm[2], os.path.abspath("urls.txt"))

        norm_media = mod._normalize_argv(["media", "20"], "media", 0)
        self.assertEqual(norm_media[-2:], ["--out", os.path.abspath("xread-media")])

        self.assertTrue(mod._should_bypass(["mcp"], "mcp"))
        self.assertTrue(mod._should_bypass(["grok", "hi"], "grok"))
        self.assertTrue(mod._should_bypass(["read", "--help"], "read"))

        # End-to-end auto-spawn via bin/xread without hitting the network
        with tempfile.TemporaryDirectory() as tmp:
            sock_path = os.path.join(tmp, "x.sock")
            env = {
                "PATH": os.environ.get("PATH", ""),
                "HOME": os.environ.get("HOME", tmp),
                "XREAD_DAEMON_SOCK": sock_path,
                "XREAD_DAEMON_IDLE": "5",
            }
            try:
                p1 = subprocess.run(
                    [_sys.executable, launcher, "--json", "read", "not-a-valid-ref"],
                    env=env, capture_output=True, text=True, timeout=10,
                )
                self.assertEqual(p1.returncode, 1)
                self.assertEqual(_json.loads(p1.stdout)["error"]["kind"], "not_found")
                self.assertTrue(os.path.exists(sock_path))
                pid1 = self._rpc(sock_path, {"action": "ping"})["pid"]

                p2 = subprocess.run(
                    [_sys.executable, launcher, "--json", "read", "not-a-valid-ref"],
                    env=env, capture_output=True, text=True, timeout=10,
                )
                self.assertEqual(p2.returncode, 1)
                self.assertEqual(_json.loads(p2.stdout)["error"]["kind"], "not_found")
                pid2 = self._rpc(sock_path, {"action": "ping"})["pid"]
                self.assertEqual(pid1, pid2)

                # Bypass flag still works identically
                env_no = dict(env, XREAD_NO_DAEMON="1")
                p3 = subprocess.run(
                    [_sys.executable, launcher, "--json", "read", "not-a-valid-ref"],
                    env=env_no, capture_output=True, text=True, timeout=10,
                )
                self.assertEqual(p3.returncode, 1)
                self.assertEqual(_json.loads(p3.stdout)["error"]["kind"], "not_found")
            finally:
                if os.path.exists(sock_path):
                    try:
                        self._rpc(sock_path, {"action": "shutdown"})
                    except OSError:
                        pass


class TimelineResilienceTests(unittest.TestCase):
    """Tests for keep-alive expiry, gzipped partial salvage, and Nitter timeline fallback."""

    def test_transport_decodes_truncated_gzip_partial_for_salvage(self):
        import gzip
        from xread.endpoints import profile as profile_ep

        raw_json = (
            b'{"results":[{"id":"100","text":"first post","author":{"screen_name":"jack"}},'
            b'{"id":"101","text":"second post","author":{"screen_name":"jack"}},'
            b'{"id":"102","text":"truncated here'
        )
        gz = gzip.compress(raw_json)
        # Cut off the gzip trailer (simulating mid-stream TCP/TLS disconnect)
        truncated_gz = gz[:-12]

        class _FakeResp:
            def getheader(self, name):
                return "gzip" if name.lower() == "content-encoding" else None

        decoded = transport.Transport._decode_partial(_FakeResp(), truncated_gz)
        rows, _cur = profile_ep._salvage_results(decoded)
        self.assertGreaterEqual(len(rows), 2)
        self.assertEqual(rows[0]["id"], "100")
        self.assertEqual(rows[1]["id"], "101")

    def test_transport_evicts_expired_idle_pool_connections(self):
        import time as _time
        from unittest import mock

        tr = transport.Transport(store=_store())
        closed = []

        class _FakeConn:
            sock = object()

            def close(self):
                closed.append(True)

        key = tr._key("https", "api.fxtwitter.com", 443, None, None)
        tr._pool[key] = [(_FakeConn(), _time.monotonic() - (transport.MAX_IDLE_AGE + 10.0))]

        fresh = _FakeConn()
        with mock.patch.object(tr, "_new_conn", return_value=fresh) as m_new:
            conn, reused = tr._checkout("https", "api.fxtwitter.com", 443, None, None, 5.0)
        self.assertFalse(reused)
        self.assertIs(conn, fresh)
        self.assertTrue(closed)
        m_new.assert_called_once()

    def test_timeline_falls_back_to_nitter_on_fxembed_disconnect(self):
        from unittest import mock
        from xread.endpoints import nitter as nitter_ep, profile as profile_ep
        from xread.endpoints.base import Ctx, EndpointError

        st = _store()
        ctx = Ctx(transport=transport.Transport(store=st), store=st)
        fallback_result = {
            "handle": "OpenAI",
            "posts": [Post(id="999", author="OpenAI", text="hello from nitter", likes=42)],
            "cursor": None,
            "partial": False,
            "coverage": "complete",
            "notes": [],
            "include_replies": False,
            "source": "nitter",
        }
        with mock.patch.object(profile_ep, "_statuses_page",
                               side_effect=EndpointError(diag.NETWORK, "incomplete body", None, "profile:timeline")), \
                mock.patch.object(nitter_ep, "timeline", return_value=fallback_result) as m_nit:
            out = profile_ep.timeline(ctx, "OpenAI", count=10)
        self.assertEqual(out["source"], "nitter")
        self.assertEqual(len(out["posts"]), 1)
        self.assertEqual(out["posts"][0].id, "999")
        self.assertTrue(any("fell back to nitter" in n for n in out["notes"]))
        m_nit.assert_called_once()

    def test_timeline_preserves_page1_posts_when_page2_fails(self):
        from unittest import mock
        from xread.endpoints import profile as profile_ep
        from xread.endpoints.base import Ctx, EndpointError

        st = _store()
        ctx = Ctx(transport=transport.Transport(store=st), store=st)
        page1 = (
            [{"id": "10", "text": "post 1", "author": {"screen_name": "jack"}}],
            "cursor-2",
            False,
            False,
        )
        with mock.patch.object(profile_ep, "_statuses_page",
                               side_effect=[page1, EndpointError(diag.NETWORK, "reset", None, "profile:timeline")]):
            out = profile_ep.timeline(ctx, "jack", count=10, pages=2)
        self.assertEqual(len(out["posts"]), 1)
        self.assertEqual(out["posts"][0].id, "10")
        self.assertTrue(out["partial"])
        self.assertTrue(any("returning earlier pages" in n for n in out["notes"]))
