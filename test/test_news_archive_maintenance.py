import contextlib
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
import news_archive_maintenance as m

NOW = 1798593829000


def response(source, *, old=False, persistent=False, failed=False):
    return {"heads": [{"key": key, "initialized": True, "failures": 3 if failed else 0,
                       "stale": old, "lastSuccessAt": NOW - (4 * 3600000 if old else 0)}
                      for key in sorted(m.EXPECTED_HEADS[source])],
            "refreshOk": not (old or failed), "persistent": persistent}


class MaintenanceTests(unittest.TestCase):
    def test_healthy_sources_get_two_rounds(self):
        calls = []
        def fetch(src):
            calls.append(src)
            return response(src)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            r = m.run(fetch, now_ms=NOW)
        self.assertEqual(r, 0)
        self.assertEqual(sorted(calls), sorted(m.SOURCES * 2))
        self.assertIn("official|已確認|2/2|2|否", out.getvalue())

    def test_stale_sibling_recovers_after_history_and_article_claims(self):
        calls = {source: 0 for source in m.SOURCES}
        def fetch(source):
            calls[source] += 1
            data = response(source)
            if source in ("official", "mainland") and calls[source] < 5:
                data["heads"][1].update(stale=True, lastSuccessAt=NOW - 4 * 3600000)
                data.update(refreshOk=False, persistent=True)
            return data
        with contextlib.redirect_stdout(io.StringIO()) as out:
            r = m.run(fetch, now_ms=NOW)
        self.assertEqual(r, 0)
        self.assertEqual(calls, {"official": 5, "mainland": 5, "youtube": 2, "bahamut": 2})
        self.assertIn("official|已確認|2/2|5|否", out.getvalue())

    def test_catch_up_bounded_and_respects_failed_head_backoff(self):
        calls = {source: 0 for source in m.SOURCES}
        def fetch(source):
            calls[source] += 1
            return response(source, old=True, persistent=True, failed=source == "mainland")
        with contextlib.redirect_stdout(io.StringIO()) as out:
            r = m.run(fetch, now_ms=NOW)
        self.assertEqual(r, 1)
        self.assertEqual(calls, {"official": 6, "mainland": 2, "youtube": 2, "bahamut": 2})
        self.assertIn("official|保留資料／待補查|0/2|6|是", out.getvalue())

    def test_overdue_but_not_stale_head_still_gets_additional_work(self):
        calls = []
        def fetch(source):
            calls.append(source)
            data = response(source)
            if calls.count(source) < 3:
                data["heads"][0]["lastSuccessAt"] -= 60 * 60000
            return data
        data, attempts = m.catch_up("official", fetch, NOW)
        self.assertEqual(attempts, 3)
        self.assertTrue(data["refreshOk"])

    def test_transport_failure_not_false_success(self):
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(m.run(lambda s: None, now_ms=NOW), 1)

    def test_transient_not_failed_run_but_reported_degraded(self):
        def fetch(s):
            data = response(s)
            data["heads"][0]["failures"] = 1
            data["refreshOk"] = False
            return data
        with contextlib.redirect_stdout(io.StringIO()) as out:
            r = m.run(fetch, now_ms=NOW)
        self.assertEqual(r, 0)
        self.assertIn("保留資料／待補查", out.getvalue())


class IncidentTests(unittest.TestCase):
    def test_persistent_recovery_and_relapse_keep_cooldown(self):
        with TemporaryDirectory() as folder, contextlib.redirect_stdout(io.StringIO()):
            p = Path(folder) / "state.json"
            fetch = lambda s: response(s, persistent=s == "official", failed=s == "official")
            self.assertEqual(m.run(fetch, p, NOW), 1)
            self.assertEqual(m.run(fetch, p, NOW + 1000), 0)
            self.assertEqual(m.run(response, p, NOW + 2000), 0)
            self.assertEqual(m.run(fetch, p, NOW + 3000), 0)
            self.assertEqual(m.run(fetch, p, NOW + 6 * 3600000), 1)

    def test_legacy_checkpoint_does_not_repeat_existing_alert(self):
        with TemporaryDirectory() as folder:
            p = Path(folder) / "state.json"
            p.write_text(json.dumps({"official": {"transport": 0, "reported": True}}))
            result = {s: response(s, persistent=s == "official", failed=s == "official") for s in m.SOURCES}
            self.assertEqual(m.incident_checkpoint(result, p, NOW // 1000), [])
            self.assertEqual(m.incident_checkpoint(result, p, NOW // 1000 + 21600), ["official"])

    def test_transport_requires_three_natural_runs(self):
        with TemporaryDirectory() as folder, contextlib.redirect_stdout(io.StringIO()):
            p = Path(folder) / "state.json"
            self.assertEqual([m.run(lambda s: None, p, NOW + i * 60000) for i in range(4)], [0,0,1,0])
