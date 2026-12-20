import base64
from concurrent.futures import ThreadPoolExecutor
from http import HTTPStatus
from io import BytesIO
import json
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import app


class JsonRequestBodyTests(unittest.TestCase):
    def make_handler(self, body):
        return SimpleNamespace(headers={"Content-Length": str(len(body))},
                               rfile=BytesIO(body), send_json=Mock())

    def test_invalid_utf8_returns_json_bad_request(self):
        for body in [b'\xff', b'{"name":"\xff"}', b'{"name":"\xe4\xb8"}']:
            with self.subTest(body=body):
                handler = self.make_handler(body)
                self.assertIsNone(app.AppHandler.read_json_body(handler))
                handler.send_json.assert_called_once_with(
                    {"error": "JSON body must use valid UTF-8."}, status=HTTPStatus.BAD_REQUEST)

    def test_valid_unicode_body_is_preserved(self):
        payload = {"name": "机场", "use_for_dns": True}
        handler = self.make_handler(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
        self.assertEqual(app.AppHandler.read_json_body(handler), payload)
        handler.send_json.assert_not_called()

    def test_invalid_json_still_returns_json_bad_request(self):
        handler = self.make_handler(b'{"name":')
        self.assertIsNone(app.AppHandler.read_json_body(handler))
        handler.send_json.assert_called_once_with(
            {"error": "Invalid JSON body"}, status=HTTPStatus.BAD_REQUEST)


class WebAuthAndApiRoutingTests(unittest.TestCase):
    def test_ports_api_validates_and_saves_only_the_port_settings(self):
        def request(payload=None):
            handler = SimpleNamespace(path="/api/ports", check_auth=lambda: True,
                                      read_json_body=lambda: payload, send_json=Mock())
            method = app.AppHandler.do_GET if payload is None else app.AppHandler.do_POST
            method(handler)
            return handler.send_json.call_args

        with tempfile.TemporaryDirectory() as temp, \
             patch.object(app, "PORTS_PATH", Path(temp) / "ports.json"):
            self.assertEqual(request().args[0], {"direct_ports": [], "source_ports": []})
            self.assertFalse(app.PORTS_PATH.exists())
            app.PORTS_PATH.write_text('{"direct_ports":[123], "other":1}', encoding="utf-8")
            response = request({"direct_ports": ["41644", 41644, "6881-6889", "80/443"],
                                "source_ports": ["30000-30999", "30000-30999", "65535"]})
            self.assertTrue(response.args[0]["ok"])
            expected = {"direct_ports": [41644, "6881-6889", "80/443"], "source_ports": ["30000-30999", 65535]}
            self.assertEqual(request().args[0], expected)
            self.assertEqual(json.loads(app.PORTS_PATH.read_text()), {**expected, "other": 1})
            saved = app.PORTS_PATH.read_bytes()
            for payload in ({}, {"direct_ports": "123"}, {"direct_ports": [False]},
                            {"direct_ports": [0]}, {"direct_ports": ["65536"]},
                            {"direct_ports": ["3-1"]}, {"direct_ports": ["10/"]},
                            {"source_ports": None}, {"source_ports": [True]},
                            {"direct_ports": [22], "source_ports": ["30000-29999"]},
                            {"direct_ports": [], "openclash_match_source": "false"}):
                with self.subTest(payload=payload):
                    self.assertEqual(request(payload).kwargs["status"], HTTPStatus.BAD_REQUEST)
                    self.assertEqual(app.PORTS_PATH.read_bytes(), saved)
            request({"direct_ports": []})
            self.assertEqual(request().args[0], {"direct_ports": [], "source_ports": expected["source_ports"]})
            request({"source_ports": []})
            self.assertEqual(request().args[0], {"direct_ports": [], "source_ports": []})
            app.PORTS_PATH.write_text("{bad json")
            self.assertEqual(request().kwargs["status"], HTTPStatus.INTERNAL_SERVER_ERROR)
            self.assertEqual(request({"direct_ports": []}).kwargs["status"], HTTPStatus.BAD_REQUEST)
            self.assertEqual(app.PORTS_PATH.read_text(), "{bad json")

    def test_legacy_port_switch_migrates_on_save_without_linking_future_edits(self):
        with tempfile.TemporaryDirectory() as temp, \
             patch.object(app, "PORTS_PATH", Path(temp) / "ports.json"):
            for enabled in (False, True):
                old = {"direct_ports": [41644], "openclash_match_source": enabled}
                app.PORTS_PATH.write_text(json.dumps(old))
                source = [41644] if enabled else []
                self.assertEqual(app.load_ports_config(), {"direct_ports": [41644], "source_ports": source})
                self.assertEqual(json.loads(app.PORTS_PATH.read_text()), old)
                app.save_ports_config({"direct_ports": [51413]})
                self.assertEqual(json.loads(app.PORTS_PATH.read_text()),
                                 {"direct_ports": [51413], "source_ports": source})
            app.save_ports_config({"direct_ports": [123], "openclash_match_source": True})
            self.assertEqual(app.load_ports_config(), {"direct_ports": [123], "source_ports": [123]})
            self.assertEqual(app.normalize_ports_config({**old, "source_ports": []})["source_ports"], [])

    def test_empty_subscription_requires_an_explicit_clear(self):
        def submit(body):
            handler = SimpleNamespace(path="/api/subscribe", check_auth=lambda: True,
                                      read_json_body=lambda: body, send_json=Mock())
            app.AppHandler.do_POST(handler)
            return handler.send_json.call_args

        with tempfile.TemporaryDirectory() as temp, \
             patch.object(app, "SUBSCRIBE_PATH", Path(temp) / "subscribe.json"):
            original = {"providers": [{"name": "A", "url": "https://example.com/sub"}]}
            app.save_subscribe_data(original)
            for body in ({}, {"providers": []}, {"providers": [], "clear_existing": "false"}):
                self.assertEqual(submit(body).kwargs["status"], HTTPStatus.BAD_REQUEST)
                self.assertEqual(app.load_subscribe_data(), original)
            self.assertTrue(submit({"providers": [], "clear_existing": True}).args[0]["ok"])
            self.assertEqual(app.load_subscribe_data(), {"user_agent": "", "providers": []})
            self.assertTrue(submit({"providers": []}).args[0]["ok"])

    def test_basic_auth_disabled_by_default_and_enforced_when_configured(self):
        with patch.dict("os.environ", {}, clear=False):
            os_env_backup = app.os.environ.pop("WEB_PASSWORD", None)
            try:
                self.assertTrue(app.verify_basic_auth_header(None))
            finally:
                if os_env_backup is not None:
                    app.os.environ["WEB_PASSWORD"] = os_env_backup

        valid = "Basic " + base64.b64encode(b"ops:s3cr3t").decode("ascii")
        wrong = "Basic " + base64.b64encode(b"ops:wrong").decode("ascii")
        with patch.dict("os.environ", {"WEB_USERNAME": "ops", "WEB_PASSWORD": "s3cr3t"}, clear=False):
            self.assertFalse(app.verify_basic_auth_header(None))
            self.assertFalse(app.verify_basic_auth_header("Bearer token"))
            self.assertFalse(app.verify_basic_auth_header(wrong))
            self.assertTrue(app.verify_basic_auth_header(valid))

    def test_unknown_api_get_returns_json_not_found(self):
        handler = SimpleNamespace(
            path="/api/does-not-exist",
            headers={},
            check_auth=lambda: True,
            send_json=Mock(),
        )
        with patch.dict("os.environ", {"WEB_PASSWORD": ""}, clear=False):
            app.AppHandler.do_GET(handler)
        handler.send_json.assert_called_once_with({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)

    def test_unauthorized_request_sends_401_challenge(self):
        wfile = BytesIO()
        handler = SimpleNamespace(
            headers={},
            command="GET",
            wfile=wfile,
            send_response=Mock(),
            send_header=Mock(),
            end_headers=Mock(),
        )
        with patch.dict("os.environ", {"WEB_PASSWORD": "secret"}, clear=False):
            self.assertFalse(app.AppHandler.check_auth(handler))
        handler.send_response.assert_called_once_with(HTTPStatus.UNAUTHORIZED)
        self.assertEqual(json.loads(wfile.getvalue().decode("utf-8")), {"error": "Unauthorized"})


class RemoteSyncAndConcurrencyTests(unittest.TestCase):
    def test_overlapping_config_posts_preserve_both_updates_and_cron_order(self):
        saving = threading.Event()
        release = threading.Event()
        second_started = threading.Event()
        save = app.save_config

        def delayed_save(config):
            if not saving.is_set():
                saving.set()
                self.assertTrue(release.wait(4))
            save(config)

        def post(payload):
            handler = SimpleNamespace(path="/api/config", check_auth=lambda: True,
                                      read_json_body=lambda: payload, send_json=Mock())
            if "url_test" in payload:
                second_started.set()
            app.AppHandler.do_POST(handler)
            return handler.send_json.call_args.args[0]

        with tempfile.TemporaryDirectory() as temp, \
             patch.object(app, "CONFIG_PATH", Path(temp) / "config.json"), \
             patch.object(app, "sync_cron_file", return_value=None) as cron:
            save(app.DEFAULT_CONFIG)
            with patch.object(app, "save_config", side_effect=delayed_save), ThreadPoolExecutor(2) as pool:
                first = pool.submit(post, {"auto_update_cron": "1 7 * * *"})
                try:
                    self.assertTrue(saving.wait(2))
                    second = pool.submit(post, {"url_test": {"interval": 301}})
                    self.assertTrue(second_started.wait(2))
                    with self.assertRaises(TimeoutError):
                        second.result(timeout=0.1)
                finally:
                    release.set()
                self.assertTrue(first.result()["ok"])
                self.assertTrue(second.result()["ok"])
            current = app.load_stored_config()
            self.assertEqual(current["auto_update_cron"], "1 7 * * *")
            self.assertEqual(current["url_test"]["interval"], 301)
            self.assertEqual(cron.call_args.args[0], app.apply_environment_overrides(dict(current)))

    def test_remote_sync_uses_single_listing_skips_unchanged_sha_and_detects_missing(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            geosite_dir = root / "geosite"
            geoip_dir = root / "geoip"
            geosite_dir.mkdir()
            geoip_dir.mkdir()

            existing_bytes = b'{"version": 3, "rules": [{"domain_suffix": ["cn"]}]}\n'
            (geosite_dir / "cn.json").write_bytes(existing_bytes)
            cn_sha = app.compute_git_blob_sha(geosite_dir / "cn.json")

            listing = [
                {
                    "type": "file",
                    "name": "cn.json",
                    "sha": cn_sha,
                    "download_url": "https://raw.example/geosite/cn.json",
                },
                {
                    "type": "file",
                    "name": "google.json",
                    "sha": "deadbeef" * 5,
                    "download_url": "https://raw.example/geosite/google.json",
                },
            ]

            def fake_download(url, output_path, **_kwargs):
                Path(output_path).write_text('{"version": 3, "rules": []}\n', encoding="utf-8")
                return {"ok": True, "size": 28, "elapsed_seconds": 0.01}

            config = {
                "geosite_url": "https://api.github.com/repos/MetaCubeX/meta-rules-dat/contents/geo/geosite?ref=sing",
                "geoip_url": "https://api.github.com/repos/MetaCubeX/meta-rules-dat/contents/geo/geoip?ref=sing",
                "github_token": "",
            }
            required = {"geosite": {"cn", "google", "missing_tag"}, "geoip": set()}

            with patch.object(app, "RULES_DAT_DIR", root), \
                 patch.object(app, "load_remote_json", return_value=listing) as load_json, \
                 patch.object(app, "download_file", side_effect=fake_download) as download_mock, \
                 patch.object(app, "download_rules_dat_rule_file") as per_file_mock:
                result = app.update_remote_rules(config=config, required=required, missing_only=False)

            load_json.assert_called_once()
            per_file_mock.assert_not_called()
            download_mock.assert_called_once()
            geosite_res = result["results"]["geosite"]
            self.assertEqual(geosite_res["unchanged_count"], 1)
            self.assertEqual(geosite_res["downloaded_count"], 1)
            self.assertEqual(geosite_res["skipped_count"], 1)
            self.assertEqual(geosite_res["skipped"][0]["name"], "missing_tag")

    def test_download_file_and_load_remote_json_enforce_size_limits(self):
        class FakeResponse:
            def __init__(self, data):
                self._bio = BytesIO(data)

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self, size=-1):
                return self._bio.read(size)

        with tempfile.TemporaryDirectory() as temp:
            out = Path(temp) / "huge.json"
            with patch("urllib.request.urlopen", return_value=FakeResponse(b"x" * 100)):
                with self.assertRaisesRegex(ValueError, "size limit"):
                    app.download_file("https://example.com/huge.json", out, max_bytes=50)
            self.assertFalse(out.exists())
            self.assertEqual(list(Path(temp).iterdir()), [])

            with patch("urllib.request.urlopen", return_value=FakeResponse(b'{"a":"' + b"y" * 100 + b'"}')):
                with self.assertRaisesRegex(ValueError, "size limit"):
                    app.load_remote_json("https://example.com/list.json", max_bytes=40)

    def test_rule_order_does_not_acquire_config_lock(self):
        with tempfile.TemporaryDirectory() as temp:
            order_path = Path(temp) / "order.json"
            held = threading.Event()
            done = threading.Event()

            def hold_config_lock():
                with app.CONFIG_LOCK:
                    held.set()
                    done.wait(timeout=5)

            worker = threading.Thread(target=hold_config_lock)
            worker.start()
            try:
                self.assertTrue(held.wait(timeout=2))
                with patch.object(app, "ORDER_PATH", order_path):
                    saved = app.save_rule_order(["Direct.txt", "AI.txt"])
                    loaded = app.read_rule_order()
                self.assertEqual(saved, ["Direct.txt", "AI.txt"])
                self.assertEqual(loaded, ["Direct.txt", "AI.txt"])
            finally:
                done.set()
                worker.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
