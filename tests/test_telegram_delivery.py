import importlib.util
import json
import os
from pathlib import Path
import re
import tempfile
import textwrap
import unittest
from unittest.mock import patch

import requests


ROOT = Path(__file__).resolve().parents[1]


def load_radar(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.TELEGRAM_TOKEN = "test-token"
    module.CHAT_ID = "test-chat"
    return module


class Response:
    def __init__(self, status_code, body):
        self.status_code = status_code
        self.body = body

    def json(self):
        if isinstance(self.body, Exception):
            raise self.body
        return self.body


class TelegramDeliveryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.radars = [load_radar(name) for name in ("holding_radar", "wash_radar", "radar")]

    def test_send_only_succeeds_when_telegram_accepts(self):
        for radar in self.radars:
            with self.subTest(radar=radar.__name__):
                with patch.object(radar.requests, "post", return_value=Response(200, {"ok": True})):
                    self.assertTrue(radar.send_telegram("test"))
                for response in (Response(401, {"ok": False}), Response(200, {"ok": False}),
                                 Response(200, ValueError("bad JSON"))):
                    with patch.object(radar.requests, "post", return_value=response):
                        with self.assertRaises(RuntimeError):
                            radar.send_telegram("test")
                with patch.object(radar.requests, "post", side_effect=requests.Timeout("timeout")):
                    with self.assertRaises(RuntimeError):
                        radar.send_telegram("test")

    def test_missing_holding_data_fails_run(self):
        radar = self.radars[0]
        with patch.object(radar, "get_trading_date", return_value="20261204"), \
             patch.object(radar, "load_history", return_value={}), \
             patch.object(radar, "HOLDINGS", [{"code": "2330", "name": "test", "is_etf": False}]), \
             patch.object(radar, "analyze_holding", return_value=None):
            with self.assertRaises(RuntimeError):
                radar.main()

    def test_current_data_without_delivery_marker_is_not_skipped(self):
        workflow = (ROOT / ".github/workflows/daily_radar.yml").read_text(encoding="utf-8")
        match = re.search(r'          python3 -c "\n(.*?)\n          "', workflow, re.S)
        self.assertIsNotNone(match)
        check = textwrap.dedent(match.group(1))
        self.assertLess(workflow.index("- name: Run Revenue Radar"),
                        workflow.index("- name: Record successful Telegram delivery"))
        self.assertLess(workflow.index("- name: Record successful Telegram delivery"),
                        workflow.index("- name: Commit updated JSON files"))
        record = re.search(r'- name: Record successful Telegram delivery.*?python3 -c "(.*?)"',
                           workflow, re.S)
        self.assertIsNotNone(record)

        from datetime import datetime, timedelta, timezone
        today = datetime.now(timezone(timedelta(hours=8)))
        if today.hour < 16:
            today -= timedelta(days=1)
        while today.weekday() >= 5:
            today -= timedelta(days=1)
        date = today.strftime("%Y%m%d")

        with tempfile.TemporaryDirectory(dir=ROOT) as directory:
            original_cwd = os.getcwd()
            original_env = os.environ.get("GITHUB_ENV")
            try:
                os.chdir(directory)
                os.environ["GITHUB_ENV"] = str(Path(directory) / "github_env")
                data = Path("data")
                data.mkdir()
                (data / "holding_radar.json").write_text(json.dumps({
                    "date": date,
                    "holdings": [{"date": date, "history_5d": [{"date": date}]}],
                }), encoding="utf-8")

                exec(check, {})
                self.assertFalse(Path(os.environ["GITHUB_ENV"]).exists())

                (data / "telegram_delivery.txt").write_text("20000101\n", encoding="utf-8")
                exec(check, {})
                self.assertFalse(Path(os.environ["GITHUB_ENV"]).exists())

                exec(record.group(1), {})
                self.assertEqual(date, (data / "telegram_delivery.txt").read_text().strip())
                exec(check, {})
                self.assertIn("SKIP=true", Path(os.environ["GITHUB_ENV"]).read_text())

                Path(os.environ["GITHUB_ENV"]).unlink()
                (data / "holding_radar.json").write_text(json.dumps({
                    "date": date, "holdings": [{"date": date, "history_5d": []}],
                }), encoding="utf-8")
                exec(check, {})
                self.assertFalse(Path(os.environ["GITHUB_ENV"]).exists())
            finally:
                os.chdir(original_cwd)
                if original_env is None:
                    os.environ.pop("GITHUB_ENV", None)
                else:
                    os.environ["GITHUB_ENV"] = original_env


if __name__ == "__main__":
    unittest.main()
