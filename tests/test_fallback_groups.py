import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import yaml

import app


TEMPLATE = """__PROXY_PROVIDERS__
proxy-groups:
  - name: Traffic
    type: select
    proxies:
      __PROVIDER_NODES__
  - name: AI
    type: select
    proxies:
      __RESIDENTIAL_NODE__
      __PROVIDER_COUNTRY_NODES__
      - DIRECT
  - {name: Game, type: select, proxies: [AI]}
  __PROVIDER_GROUPS__
  __PROVIDER_COUNTRY_GROUPS__
  __PROVIDER_RESIDENTIAL_GROUPS__
# ===== Generator-Only Sections =====
rule_mapping: {Traffic: Traffic}
custom_rules: [ 'MATCH,AI' ]
"""


class FallbackTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        paths = patch.multiple(
            app, BASE_DIR=root, CONFIG_PATH=root / "config.json", RULES_DIR=root,
            ORDER_PATH=root / "order.json", TEMPLATE_PATH=root / "openclash_template.yaml",
            OPENCLASH_DIR=root / "clash", SUBSCRIBE_PATH=root / "subscribe.json",
            RESIDENTIAL_FILTER_PATH=root / "residential_filter.json",
            COUNTRY_FILTER_PATH=root / "country_filter.json", PORTS_PATH=root / "ports.json",
        )
        paths.start()
        self.addCleanup(paths.stop)
        for template in (app.TEMPLATE_PATH, app.get_clashmihomo_template_path()):
            template.write_text(TEMPLATE, encoding="utf-8")
        (root / "Traffic.txt").write_text("domain:example.org\n", encoding="utf-8")
        app.CONFIG_PATH.write_text('{"url_test":{"timeout":4000}}', encoding="utf-8")
        app.COUNTRY_FILTER_PATH.write_text(json.dumps({"countries": [
            {"name": "日本", "filter": "Japan"}, {"name": "美国", "filter": "USA", "enabled": False},
        ]}), encoding="utf-8")
        self.providers = [
            {"name": "A", "url": "https://a.example/secret", "use_for_ai": False},
            {"name": "B", "url": "https://b.example/secret", "use_for_ai": True, "use_for_residential": True},
        ]
        app.save_subscribe_data({"providers": self.providers})
        self.groups = [
            {"target": "Traffic", "name": "流量备用", "proxies": ["A", "B"]},
            {"target": "AI", "name": "AI备用", "proxies": ["B·家宽", "B·日本"], "interval": 30},
        ]

    def save(self, groups, expected=200):
        handler = SimpleNamespace(path="/api/fallback-groups", check_auth=lambda: True,
                                  read_json_body=lambda: {"groups": groups}, send_json=Mock())
        app.AppHandler.do_POST(handler)
        call = handler.send_json.call_args
        self.assertEqual(call.kwargs.get("status", 200), expected, call.args)
        return call.args[0]

    def test_only_real_shared_groups_are_offered(self):
        app.get_clashmihomo_template_path().write_text(TEMPLATE.replace("name: Game", "name: Other"),
                                                       encoding="utf-8")
        data = app.fallback_editor_data([])
        self.assertEqual(data["providers"], {"A": [], "B": ["日本"]})
        self.assertIn("B·家宽", data["policies"])
        self.assertNotIn("Game", data["targets"])
        self.assertNotIn("Other", data["policies"])
        self.assertNotIn("secret", json.dumps(data))
        self.assertIn("失效", self.save([{**self.groups[0], "proxies": ["A·日本", "B"]}], 400)["error"])
        self.assertFalse(app.fallback_groups_path().exists())

    def test_mode_specific_groups_must_exist_in_every_active_template(self):
        for client in ("openclash", "clashmihomo"):
            for mode in ("fake-ip", "redir-host"):
                path = app.TEMPLATE_PATH.with_name(f"{client}_template_{mode}.yaml")
                content = TEMPLATE
                if client == "clashmihomo" and mode == "redir-host":
                    content = content.replace("name: Game", "name: Other")
                path.write_text(f"dns: {{enhanced-mode: {mode}}}\n" + content, encoding="utf-8")
        data = app.fallback_editor_data([])
        self.assertNotIn("Game", data["targets"])
        self.assertNotIn("Other", data["policies"])
        self.save(self.groups)
        result = app.generate_full_openclash_config()
        self.assertTrue(result["ok"], result)
        self.assertEqual(len(result["clash_outputs"]), 4)
        for output in result["clash_outputs"].values():
            config = yaml.safe_load((app.BASE_DIR / output["path"]).read_bytes())
            self.assertEqual([g["name"] for g in config["proxy-groups"][-2:]], ["流量备用", "AI备用"])

    def test_generation_and_removal_preserve_rules_and_existing_choices(self):
        self.assertTrue(app.generate_full_openclash_config()["ok"])
        files = [app.OPENCLASH_DIR / app.OPENCLASH_ALL_FILENAME, app.get_clashmihomo_output_path()]
        original = {file: file.read_bytes() for file in files}
        self.assertEqual(self.save(self.groups)["groups"], app.load_fallback_groups())
        result = app.generate_full_openclash_config()
        self.assertTrue(result["clashmihomo"]["ok"], result)
        for file in files:
            content = yaml.safe_load(file.read_bytes())
            self.assertEqual(content["rules"], yaml.safe_load(original[file])["rules"])
            groups = {g["name"]: g for g in content["proxy-groups"]}
            self.assertEqual(list(groups)[-2:], ["流量备用", "AI备用"])
            self.assertEqual(groups["Traffic"]["proxies"], ["流量备用", "A", "B"])
            self.assertEqual(groups["AI"]["proxies"], ["AI备用", "B·家宽", "B·日本", "DIRECT"])
            self.assertEqual(groups["流量备用"]["interval"], 60)
            self.assertEqual(groups["AI备用"]["type"], "fallback")
            self.assertEqual(groups["AI备用"]["proxies"], ["B·家宽", "B·日本"])
            self.assertEqual(groups["AI备用"]["interval"], 30)
            self.assertEqual(groups["AI备用"]["timeout"], 4000)
            self.assertFalse(groups["AI备用"]["lazy"])
            self.assertNotIn("A·日本", groups)
        self.save([])
        self.assertTrue(app.generate_full_openclash_config()["ok"])
        for file in files:
            self.assertEqual(file.read_bytes(), original[file])

    def test_latency_group_stays_last_in_both_clash_outputs(self):
        marker = "# ===== Generator-Only Sections ====="
        template = TEMPLATE.replace(marker, (
            "  - {name: ALL·延迟最低, type: url-test, use: [A, B]}\n" + marker
        ))
        for path in (app.TEMPLATE_PATH, app.get_clashmihomo_template_path()):
            path.write_text(template, encoding="utf-8")
        self.save(self.groups)
        result = app.generate_full_openclash_config()
        self.assertTrue(result["ok"], result)
        for path in (app.OPENCLASH_DIR / app.OPENCLASH_ALL_FILENAME, app.get_clashmihomo_output_path()):
            groups = yaml.safe_load(path.read_bytes())["proxy-groups"]
            self.assertEqual([g["name"] for g in groups[-3:]], ["流量备用", "AI备用", "ALL·延迟最低"])
            self.assertEqual(groups[-1]["use"], ["A", "B"])
            self.assertEqual(groups[0]["proxies"], ["流量备用", "A", "B"])

    def test_invalid_changes_do_not_overwrite_saved_groups(self):
        saved = self.save(self.groups)["groups"]
        for change in ({"target": "B·日本"}, {"name": "AI"}, {"name": "GLOBAL"}, {"interval": 0},
                       {"proxies": ["A"]}, {"proxies": ["B", "B"]}, {"proxies": ["B", "B·美国"]},
                       {"proxies": ["Traffic", "A"]}):
            with self.subTest(change=change):
                self.save([{**self.groups[0], **change}], 400)
        self.save([self.groups[0], self.groups[0]], 400)
        # Game already includes AI, so AI -> fallback -> Game would be a loop.
        loop = {**self.groups[1], "proxies": ["Game", "B"]}
        self.assertIn("循环引用", self.save([loop], 400)["error"])
        self.assertEqual(app.load_fallback_groups(), saved)

    def test_unchecking_ai_invalidates_saved_country_and_keeps_previous_output(self):
        self.save(self.groups)
        self.assertTrue(app.generate_full_openclash_config()["ok"])
        output = app.OPENCLASH_DIR / app.OPENCLASH_ALL_FILENAME
        previous = output.read_bytes()
        self.providers[1]["use_for_ai"] = False
        app.save_subscribe_data({"providers": self.providers})
        with patch.object(app, "get_country_node_filters") as read:
            editor = app.fallback_editor_data(app.load_fallback_groups())
            result = app.generate_full_openclash_config()
            read.assert_not_called()
        self.assertEqual(editor["providers"]["B"], [])
        self.assertIn("B·家宽", editor["policies"])
        self.assertIn("B·日本", result["error"])
        self.assertEqual(output.read_bytes(), previous)
