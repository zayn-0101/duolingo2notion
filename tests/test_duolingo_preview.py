"""Offline-only tests for the manual Duolingo preview."""
import contextlib
import io
import os
import sys
import unittest
from datetime import date, datetime
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

from scripts import duolingo_preview as app

ROOT = "23456789-abcd-4abc-abcd-23456789abcd"
LATEST = date(2024, 1, 5)
TODAY = date(2024, 5, 2)
CONTROL = "PRIVATE_RAW_DO_NOT_LOG"


class Notion:
    def __init__(self):
        self.blocks = SimpleNamespace(children=SimpleNamespace(list=self.children))
        self.databases = SimpleNamespace(retrieve=self.retrieve, query=self.query)

    def children(self, *, block_id, page_size, start_cursor=None):
        if block_id == ROOT and not start_cursor:
            return {"results": [], "has_more": True, "next_cursor": "test-cursor"}
        if block_id == ROOT and start_cursor == "test-cursor":
            return {"results": [{"id": "column", "type": "column", "has_children": True}]}
        if block_id == "column":
            return {"results": [{"id": "daily", "type": "child_database", "child_database": {"title": "日"}}]}
        raise AssertionError("Unexpected read")

    def retrieve(self, *, database_id):
        assert database_id == "daily"
        return {"id": "daily", "properties": {k: {"type": t} for k, t in app.SCHEMA.items()}}

    def query(self, *, database_id, **kwargs):
        assert database_id == "daily"
        return {"results": [{"properties": {"日期": {"date": {"start": LATEST.isoformat()}}}}]}


class Session:
    def __init__(self, status=200):
        self.headers, self.calls, self.status = {}, [], status

    def get(self, url, *, params, timeout, allow_redirects):
        assert timeout == app.TIMEOUT and not allow_redirects
        self.calls.append((url, params))
        if self.status != 200:
            return SimpleNamespace(status_code=self.status, json=lambda: self.fail_parse())
        if url == app.USER_ORIGIN + "/users/test_user" and not params:
            return SimpleNamespace(status_code=200, json=lambda: {"id": 42})
        assert url == app.XP_ORIGIN + "/2017-06-30/users/42/xp_summaries"
        assert params["timezone"] == "Asia/Shanghai"
        day = datetime.fromisoformat(params["startDate"]).replace(tzinfo=app.TZ)
        return SimpleNamespace(status_code=200, json=lambda: {"summaries": [
            {"date": int(day.timestamp()), "gainedXp": 5, "totalSessionTime": 2, "numSessions": 1},
        ]})

    @staticmethod
    def fail_parse():
        raise AssertionError(CONTROL)


class PreviewTests(unittest.TestCase):
    def test_entry_pipeline_reads_only_and_bounds_windows(self):
        session = Session()
        app.check(Notion(), session, ROOT, "test_user", TODAY)
        self.assertEqual(len(session.calls), 5)
        windows = [p for _, p in session.calls[1:]]
        self.assertEqual(windows[0]["startDate"], LATEST.isoformat())
        self.assertEqual(windows[-1]["endDate"], TODAY.isoformat())

    def test_denial_or_redirect_stops_without_retry_or_body(self):
        for status in (302, 401, 403, 429, 500):
            with self.subTest(status=status):
                session = Session(status)
                with self.assertRaises(app.PreviewError) as error:
                    app.check(Notion(), session, ROOT, "test_user", TODAY)
                self.assertNotIn(CONTROL, str(error.exception))
                self.assertEqual(len(session.calls), 1)

    def test_duplicate_and_out_of_window_summaries_rejected(self):
        when = datetime.fromisoformat("2024-01-05").replace(tzinfo=app.TZ)
        item = {"date": int(when.timestamp()), "gainedXp": 1, "totalSessionTime": 10, "numSessions": 1}
        with self.assertRaises(app.PreviewError):
            app.validate_summaries({"summaries": [item, item]}, LATEST, TODAY)
        with self.assertRaises(app.PreviewError):
            app.validate_summaries({"summaries": [item]}, TODAY, TODAY)

    def test_bad_target_fails_before_duolingo(self):
        notion = Notion()
        notion.databases.retrieve = lambda **kwargs: {"id": "different", "properties": {}}
        session = Session()
        with self.assertRaisesRegex(app.PreviewError, "schema"):
            app.check(notion, session, ROOT, "test_user", TODAY)
        self.assertEqual(session.calls, [])

    def test_main_does_not_echo_configuration_or_response_body(self):
        requests = ModuleType("requests")
        requests.RequestException = type("RequestException", (Exception,), {})
        requests.Session = lambda: contextlib.nullcontext(Session(403))
        notion = ModuleType("notion_client")
        notion.Client = lambda **kwargs: contextlib.nullcontext(Notion())
        errors = ModuleType("notion_client.errors")
        errors.APIResponseError = type("APIResponseError", (Exception,), {})
        modules = {"requests": requests, "notion_client": notion, "notion_client.errors": errors}
        fake = {"NOTION_TOKEN": CONTROL, "NOTION_PAGE": ROOT, "JWT": CONTROL, "USER_NAME": "test_user"}
        out = io.StringIO()
        class FrozenClock(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls.combine(TODAY, datetime.min.time(), tzinfo=tz)
        with patch.object(app, "datetime", FrozenClock), patch.dict(sys.modules, modules), patch.dict(os.environ, fake, clear=True), contextlib.redirect_stderr(out):
            self.assertEqual(app.main(), 1)
        self.assertEqual(out.getvalue().strip(), "Duolingo refused access (HTTP 401/403); stopped without retry.")


if __name__ == "__main__":
    unittest.main()
