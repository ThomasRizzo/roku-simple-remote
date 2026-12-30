import json
import os
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

import server

os.environ["ROKU_REMOTE_QUIET"] = "1"


class TestRokuSimpleRemote(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        base_dir = Path(__file__).resolve().parent.parent
        cls.client = server.DemoRokuClient()
        cls.httpd = server.create_server(
            "127.0.0.1",
            0,
            cls.client,
            base_dir / "channels.json",
            base_dir / "static",
        )
        cls.port = cls.httpd.server_address[1]
        cls.base_url = f"http://127.0.0.1:{cls.port}"
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def _request(self, method: str, path: str) -> tuple[int, str, bytes]:
        req = urllib.request.Request(
            f"{self.base_url}{path}",
            data=b"" if method == "POST" else None,
            method=method,
        )
        try:
            with urllib.request.urlopen(req, timeout=3) as resp:
                return resp.status, resp.headers.get("Content-Type", ""), resp.read()
        except urllib.error.HTTPError as err:
            return err.code, err.headers.get("Content-Type", ""), err.read()

    def test_static_files_served(self) -> None:
        status, ctype, body = self._request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("text/html", ctype)
        self.assertIn(b"Simple TV Remote", body)

        status, ctype, body = self._request("GET", "/manifest.webmanifest")
        self.assertEqual(status, 200)
        self.assertIn("application/manifest+json", ctype)
        manifest = json.loads(body.decode("utf-8"))
        self.assertEqual(manifest["short_name"], "TV Remote")

        status, ctype, body = self._request("GET", "/icon.svg")
        self.assertEqual(status, 200)
        self.assertIn("image/svg+xml", ctype)
        self.assertIn(b"<svg", body)

    def test_get_channels(self) -> None:
        status, _, body = self._request("GET", "/api/channels")
        self.assertEqual(status, 200)
        data = json.loads(body.decode("utf-8"))
        numbers = [c["number"] for c in data["channels"]]
        self.assertIn("1", numbers)
        self.assertIn("10", numbers)

    def test_get_status_demo(self) -> None:
        status, _, body = self._request("GET", "/api/status")
        self.assertEqual(status, 200)
        data = json.loads(body.decode("utf-8"))
        self.assertTrue(data["demo"])
        self.assertTrue(data["reachable"])
        self.assertIn("nowPlaying", data)
        self.assertIsInstance(data["volume"], int)

    def test_tune_dtv_mapped_channel(self) -> None:
        status, _, body = self._request("POST", "/api/tune/1")
        self.assertEqual(status, 200)
        data = json.loads(body.decode("utf-8"))
        self.assertTrue(data["ok"])
        self.assertTrue(data["matched"])
        self.assertEqual(data["entry"]["name"], "ABC News")
        self.assertEqual(data["entry"]["type"], "app")
        self.assertEqual(data["result"]["action"], "launch_app")

    def test_tune_app_mapped_channel(self) -> None:
        status, _, body = self._request("POST", "/api/tune/10")
        self.assertEqual(status, 200)
        data = json.loads(body.decode("utf-8"))
        self.assertTrue(data["ok"])
        self.assertTrue(data["matched"])
        self.assertEqual(data["entry"]["type"], "app")
        self.assertEqual(data["entry"]["name"], "PBS")

    def test_tune_fallback_unmapped_channel(self) -> None:
        status, _, body = self._request("POST", "/api/tune/12.1")
        self.assertEqual(status, 200)
        data = json.loads(body.decode("utf-8"))
        self.assertTrue(data["ok"])
        self.assertFalse(data["matched"])
        self.assertEqual(data["channel"], "12.1")
        self.assertEqual(data["status"]["channelNumber"], "12.1")

    def test_key_allowlist_and_volume(self) -> None:
        _, _, before_body = self._request("GET", "/api/status")
        before_vol = json.loads(before_body.decode("utf-8"))["volume"]

        status, _, body = self._request("POST", "/api/key/VolumeUp")
        self.assertEqual(status, 200)
        data = json.loads(body.decode("utf-8"))
        self.assertTrue(data["ok"])
        self.assertEqual(data["key"], "VolumeUp")
        self.assertEqual(data["status"]["volume"], min(100, before_vol + 2))

        status, _, body = self._request("POST", "/api/key/InvalidKey")
        self.assertEqual(status, 400)
        data = json.loads(body.decode("utf-8"))
        self.assertFalse(data["ok"])

    def test_discover_lineup_demo(self) -> None:
        status, _, body = self._request("GET", "/api/discover-lineup")
        self.assertEqual(status, 200)
        data = json.loads(body.decode("utf-8"))
        self.assertTrue(data["demo"])
        self.assertGreater(len(data["tvChannels"]), 0)
        self.assertGreater(len(data["apps"]), 0)

    def test_index_live_page_picks_program_on_now(self) -> None:
        page = {
            "collections": [
                {
                    "view": [
                        {
                            "features": {
                                "linearSchedule": [
                                    {
                                        "start": 1000,
                                        "end": 2000,
                                        "content": {"title": "Earlier Show"},
                                    },
                                    {
                                        "start": 2000,
                                        "end": 3000,
                                        "content": {"title": "City News at Noon"},
                                    },
                                ]
                            },
                            "content": {"meta": {"id": "abc"}, "title": "ABC News"},
                        }
                    ]
                }
            ]
        }
        indexed = server.index_live_page(page, now=2500)
        self.assertEqual(indexed["abc"]["title"], "City News at Noon")
        self.assertIn("until", indexed["abc"]["line"])

    def test_programs_endpoint(self) -> None:
        with patch.object(
            server,
            "fetch_live_program_index",
            return_value={
                "483af83e821059b8b3f0825ae2d43e31": {
                    "contentId": "483af83e821059b8b3f0825ae2d43e31",
                    "title": "ABC News Live First",
                    "until": "2:30 pm",
                    "line": "ABC News Live First  ·  until 2:30 pm",
                }
            },
        ):
            status, _, body = self._request("GET", "/api/programs")
        self.assertEqual(status, 200)
        data = json.loads(body.decode("utf-8"))
        self.assertTrue(data["ok"])
        match = [item for item in data["programs"] if item["number"] == "1"]
        self.assertEqual(match[0]["title"], "ABC News Live First")

    def test_roku_client_ecp_urls(self) -> None:
        client = server.RokuClient("192.168.1.50")
        calls: list[tuple[str, str]] = []

        def fake_request(method: str, path: str) -> bytes:
            calls.append((method, path))
            return b""

        with patch.object(client, "_request", side_effect=fake_request):
            client.tune_dtv("2.1")
            client.launch_app("23353", content_id="abc", media_type="live")
            client.keypress("VolumeUp")

        self.assertEqual(
            calls,
            [
                ("POST", "/launch/tvinput.dtv?ch=2.1&chan=2.1&lcn=2.1"),
                ("POST", "/launch/23353?contentId=abc&mediaType=live"),
                ("POST", "/keypress/VolumeUp"),
            ],
        )


if __name__ == "__main__":
    unittest.main()
