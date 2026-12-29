import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import collector

NOW = datetime(2026, 12, 21, tzinfo=timezone.utc)
SOURCE = {"id": "groq-limits", "url": "https://example.com/limits",
          "type": "page", "every": "1d", "provider": "groq",
          "family": "official", "priority": "high", "added_by": "manual"}

PAGE_V1 = (b"<html><head><style>x</style></head><body><nav>menu free</nav>"
           b"<main><p>Free tier: 100 requests per day for every account.</p>"
           b"<p>Some other long paragraph about the product and its models.</p>"
           b"</main><script>var free=1</script></body></html>")
PAGE_V2 = PAGE_V1.replace(b"100 requests", b"50 requests")


def fetcher_returning(body, status=200, content_type="text/html"):
    def fetch(url, etag, last_modified, timeout):
        if status != 200:
            return {"status": status, "error": f"http_{status}"}
        return {"status": 200, "final_url": url, "content_type": content_type,
                "etag": '"v1"', "last_modified": None, "body": body}
    return fetch


class ParseTest(unittest.TestCase):
    def test_flat_yaml_and_duplicates(self):
        sources = collector.parse_sources(
            "- id: a\n  url: https://x.example\n  type: page\n  provider: null\n")
        self.assertEqual(sources[0]["provider"], None)
        with self.assertRaises(ValueError):
            collector.parse_sources(
                "- id: a\n  url: https://x.example\n- id: a\n  url: https://y.example\n")

    def test_invalid_source_type_interval_and_scheme_rejected(self):
        for config in (
            "- id: a\n  url: https://x.example\n  type: mystery\n",
            "- id: a\n  url: https://x.example\n  type: page\n  every: 2d\n",
            "- id: a\n  url: file:///etc/passwd\n  type: page\n",
        ):
            with self.subTest(config=config), self.assertRaises(ValueError):
                collector.parse_sources(config)


class ExtractTest(unittest.TestCase):
    def test_nav_and_script_stripped(self):
        text, _ = collector.extract(PAGE_V1, "text/html", SOURCE["url"])
        self.assertIn("Free tier: 100", text)
        self.assertNotIn("menu", text)
        self.assertNotIn("var free", text)

    def test_html_table_keeps_numeric_limit_with_its_label(self):
        html = (b"<html><body><main><table>"
                b"<tr><th>Metric</th><th>Free tier</th></tr>"
                b"<tr><td>Rate limit</td><td>30</td></tr>"
                b"</table><p>Additional descriptive content to pass minimum text length.</p>"
                b"</main></body></html>")
        text, _ = collector.extract(html, "text/html", SOURCE["url"])
        self.assertIn("Rate limit | 30", text)
        removed, added = collector.relevant_changes(
            "Rate limit | 30", "Rate limit | 10")
        self.assertEqual(removed, ["Rate limit | 30"])
        self.assertEqual(added, ["Rate limit | 10"])

    def test_json_canonicalised(self):
        text, _ = collector.extract(b'{"b": 1, "a": "free"}', "application/json",
                                    "https://x.example/data.json")
        self.assertLess(text.index('"a"'), text.index('"b"'))

    def test_volatile_search_fields_stripped(self):
        text, _ = collector.extract(
            b'{"params": "query=free", "hits": [{"title": "free llm"}]}',
            "application/json", "https://x.example/search")
        self.assertNotIn("params", text)
        self.assertIn("free llm", text)


class LifecycleTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.snapshots = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def check(self, fetcher, state=None, now=NOW):
        return collector.check_source(SOURCE, state, self.snapshots, now, 5, fetcher)

    def test_baseline_then_relevant_change(self):
        first = self.check(fetcher_returning(PAGE_V1))
        self.assertEqual(first["outcome"], "baseline")
        self.assertEqual(first["state"]["status"], "active")
        second = self.check(fetcher_returning(PAGE_V2), first["state"],
                            NOW + timedelta(days=1))
        self.assertEqual(second["outcome"], "relevant_change")
        self.assertTrue(any("100 requests" in l for l in second["removed"]))
        self.assertTrue(any("50 requests" in l for l in second["added"]))
        self.assertEqual(second["state"]["hits"], 1)

    def test_unchanged_and_empty_is_error(self):
        first = self.check(fetcher_returning(PAGE_V1))
        again = self.check(fetcher_returning(PAGE_V1), first["state"])
        self.assertEqual(again["outcome"], "unchanged")
        empty = self.check(fetcher_returning(b"<html><body><div id=app></div></body></html>"),
                           first["state"])
        self.assertEqual(empty["outcome"], "error")
        self.assertIn("empty_content", empty["error"])

    def test_blocked_becomes_slow_without_retry(self):
        calls = []

        def fetch(url, etag, last_modified, timeout):
            calls.append(url)
            return {"status": 403, "error": "http_403"}

        result = self.check(fetch)
        self.assertEqual(result["state"]["status"], "slow")
        self.assertEqual(len(calls), 1)

    def test_slow_recovers_after_successful_200_without_content_change(self):
        first = self.check(fetcher_returning(PAGE_V1))
        slow_state = dict(first["state"], status="slow")
        recovered = self.check(fetcher_returning(PAGE_V1), slow_state,
                               NOW + timedelta(days=1))
        self.assertEqual(recovered["outcome"], "unchanged")
        self.assertEqual(recovered["state"]["status"], "active")

    def test_slow_recovers_after_successful_304(self):
        slow_state = {"status": "slow", "etag": '"v1"', "fails": 2}
        def not_modified(url, etag, last_modified, timeout):
            return {"status": 304}
        recovered = self.check(not_modified, slow_state)
        self.assertEqual(recovered["outcome"], "unchanged")
        self.assertEqual(recovered["state"]["status"], "active")
        self.assertEqual(recovered["state"]["fails"], 0)

    def test_missing_snapshot_is_reseeded_when_hash_is_unchanged(self):
        digest = collector.hashlib.sha256(
            collector.extract(PAGE_V1, "text/html", SOURCE["url"])[0].encode("utf-8")
        ).hexdigest()
        state = {"status": "active", "hash": digest, "fails": 0}
        result = self.check(fetcher_returning(PAGE_V1), state)
        self.assertEqual(result["outcome"], "unchanged")
        self.assertTrue(collector.snapshot_path(self.snapshots, SOURCE["id"]).exists())

    def test_three_failures_become_broken(self):
        state = None
        for _ in range(3):
            result = self.check(fetcher_returning(b"", status=500), state)
            state = result["state"]
        self.assertEqual(state["status"], "broken")
        self.assertEqual(state["fails"], 3)

    def test_due_intervals(self):
        state = {"last_checked": collector.iso(NOW), "status": "active"}
        self.assertFalse(collector.is_due(SOURCE, state, NOW, force=False))
        self.assertTrue(collector.is_due(SOURCE, state, NOW + timedelta(days=1), False))
        slow = {"last_checked": collector.iso(NOW), "status": "slow"}
        self.assertFalse(collector.is_due(SOURCE, slow, NOW + timedelta(days=3), False))



class MorningNoiseTest(unittest.TestCase):
    """Regressions from the 2026-12-22 second run on the 8 registry/API
    sources: discovery-search boilerplate, probe bookkeeping, and
    context-free status lines."""

    def test_github_search_pruned_to_triage_fields(self):
        body = (b'{"total_count": 1, "items": [{"full_name": "a/free-llm",'
                b' "html_url": "https://github.com/a/free-llm",'
                b' "archive_url": "https://api.github.com/x",'
                b' "description": "free models", "stargazers_count": 3}]}')
        text, _ = collector.extract(
            body, "application/json",
            "https://api.github.com/search/repositories?q=free-llm-api")
        self.assertIn("a/free-llm", text)
        self.assertNotIn("archive_url", text)

    def test_hn_search_pruned_and_story_text_dropped(self):
        body = (b'{"hits": [{"objectID": "1", "title": "Free LLM API",'
                b' "story_text": "long free text", "points": 5}],'
                b' "params": "query=free"}')
        text, _ = collector.extract(
            body, "application/json",
            "https://hn.algolia.com/api/v1/search_by_date?query=free")
        self.assertIn("Free LLM API", text)
        self.assertNotIn("story_text", text)
        self.assertNotIn("params", text)

    def test_probe_bookkeeping_stripped_but_limit_kept(self):
        body = (b'{"generated_at": "2026-12-22T00:00:00Z", "quota":'
                b' {"checked_at": "x", "x-ratelimit-limit-requests": "100",'
                b' "x-ratelimit-remaining-requests": "99"}}')
        text, _ = collector.extract(body, "application/json",
                                    "https://x.example/models.json")
        self.assertNotIn("generated_at", text)
        self.assertNotIn("remaining", text)
        self.assertIn("x-ratelimit-limit-requests", text)

    def test_status_change_carries_model_context(self):
        old = '"id": "google/gemma:free"\n"status": "active"'
        new = '"id": "google/gemma:free"\n"status": "rate-limited"'
        removed, added = collector.relevant_changes(old, new)
        self.assertEqual(added, ['google/gemma:free → "status": "rate-limited"'])


if __name__ == "__main__":
    unittest.main()
