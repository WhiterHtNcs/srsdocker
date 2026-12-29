from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import re
import tempfile
import threading
import unittest
from unittest.mock import patch

import yaml

import app


BASE_CONFIG = """dns:
  enable: true
  nameserver: [https://original.example/dns-query]
  proxy-server-nameserver: [https://original.example/dns-query]
  fake-ip-filter: ['+.lan']
proxy-groups:
  - name: SELECTOR
    type: select
    use:
      __PROVIDER_NODES__
  __PROVIDER_GROUPS__
# ===== Generator-Only Sections =====
rule_mapping:
  Direct: DIRECT
custom_rules:
  - 'MATCH,DIRECT'
"""

SURFING_TEMPLATE = """p: &p
  proxy: DIRECT
  health-check: {enable: true, interval: 300}
  header: {User-Agent: [surfing]}
providers: &providers
  use: __PROVIDER_NODES__
proxy-providers:
  __PROXY_PROVIDERS__: {}
profile: {store-selected: true}
dns:
  enable: true
  proxy-server-nameserver: [https://mobile.example/dns-query]
proxy-groups:
  - name: Mobile
    type: select
    <<: *providers
rule-providers:
  Mobile:
    type: file
    path: ./rules/mobile.list
# Keep the phone's rules in template order.
rules:
  - RULE-SET,Mobile,Mobile
  - MATCH,DIRECT
"""

SHADOWROCKET_TEMPLATE = """[General]
dns-server = system
[Proxy Group]
Mobile = select,DIRECT
[Rule]
RULE-SET,https://rules.example/mobile.list,Mobile
FINAL,DIRECT
[Host]
*.example = server:system
localhost = 127.0.0.1
[URL Rewrite]
"""


def subscription(servers, resolvers=None):
    return yaml.safe_dump({
        "dns": {"nameserver": resolvers or ["https://airport.example/dns-query"]},
        "proxies": [{"name": f"node-{i}", "type": "anytls", "server": server}
                    for i, server in enumerate(servers)],
    })


class SubscriptionDnsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        config_dir = root / "config"
        config_dir.mkdir()
        (config_dir / "clash").mkdir()
        (config_dir / "providers").mkdir()
        rules_dir = root / "rules"
        rules_dir.mkdir()
        output_dir = root / "output"
        output_dir.mkdir()
        paths = {
            "BASE_DIR": root, "CONFIG_PATH": config_dir / "config.json",
            "ORDER_PATH": config_dir / "order.json",
            "TEMPLATE_PATH": config_dir / "clash" / "openclash_template.yaml",
            "SUBSCRIBE_PATH": config_dir / "subscribe.json",
            "PORTS_PATH": config_dir / "ports.json",
            "RESIDENTIAL_FILTER_PATH": config_dir / "residential_filter.json",
            "COUNTRY_FILTER_PATH": config_dir / "country_filter.json",
            "RULES_DIR": rules_dir, "OPENCLASH_DIR": output_dir,
        }
        for name, path in paths.items():
            patcher = patch.object(app, name, path)
            patcher.start()
            self.addCleanup(patcher.stop)
        app.TEMPLATE_PATH.write_text(BASE_CONFIG, encoding="utf-8")
        app.CONFIG_PATH.write_text("{}", encoding="utf-8")
        (rules_dir / "Direct.txt").write_text("domain:example.com\n", encoding="utf-8")
        self.providers = [{"name": "Airport A", "url": "https://a.example/sub", "use_for_ai": False}]
        self.save_providers()

    def save_providers(self):
        app.SUBSCRIBE_PATH.write_text(json.dumps({"providers": self.providers}), encoding="utf-8")

    def read_generated(self):
        return yaml.safe_load((app.OPENCLASH_DIR / app.OPENCLASH_ALL_FILENAME).read_text(encoding="utf-8"))

    def assert_partial_generation(self, result, failed_output):
        self.assertEqual(result["status"], "partial")
        self.assertFalse(result["ok"])
        self.assertEqual(result["failure_count"], 0)  # Counts rule conversions only.
        full = result["full_config"]
        self.assertEqual(full["status"], "partial")
        self.assertFalse(full["ok"])
        self.assertFalse(full[failed_output]["ok"])
        self.assertEqual(full["path"], result["combined_output"]["path"])
        self.assertTrue((app.BASE_DIR / full["path"]).is_file())

    def test_clash_and_mobile_wait_before_reading_settings(self):
        template = app.get_surfing_template_path()
        template.parent.mkdir()
        template.write_text(SURFING_TEMPLATE, encoding="utf-8")
        for second in (app.generate_all_openclash_rules, app.generate_mobile_config):
            with self.subTest(second=second.__name__):
                fetching = threading.Event()
                release = threading.Event()
                started = threading.Event()
                second_read = threading.Event()
                self.providers[0]["name"] = "Old"
                self.save_providers()
                load = app.load_subscribe_config

                def read():
                    if fetching.is_set():
                        second_read.set()
                    return load()

                def collect(providers, ua):
                    if providers[0]["name"] == "Old":
                        fetching.set()
                        self.assertTrue(release.wait(5))
                    return {}, {}, {}, {}

                def run_second():
                    started.set()
                    return second()

                with patch.object(app, "load_subscribe_config", side_effect=read), \
                     patch.object(app, "collect_provider_subscription_policies", side_effect=collect), \
                     ThreadPoolExecutor(max_workers=2) as pool:
                    first = pool.submit(app.generate_all_openclash_rules)
                    try:
                        self.assertTrue(fetching.wait(3))
                        self.providers[0]["name"] = "New"
                        self.save_providers()
                        next_job = pool.submit(run_second)
                        self.assertTrue(started.wait(3))
                        self.assertFalse(second_read.wait(0.1))
                    finally:
                        release.set()
                    self.assertEqual(first.result()["status"], "success")
                    self.assertEqual(next_job.result()["status"], "success")
                    self.assertTrue(second_read.is_set())
                mobile = app.OPENCLASH_DIR.parent / "mobile" / "config.yaml"
                self.assertEqual(list(yaml.safe_load(mobile.read_bytes())["proxy-providers"]), ["New"])
                if second is app.generate_all_openclash_rules:
                    self.assertEqual(list(self.read_generated()["proxy-providers"]), ["New"])

    def test_mobile_partial_result_keeps_successful_path(self):
        template = app.get_surfing_template_path()
        template.parent.mkdir()
        template.write_text("proxy-providers: [", encoding="utf-8")
        app.get_shadowrocket_template_path().write_text(SHADOWROCKET_TEMPLATE, encoding="utf-8")
        result = app.generate_mobile_config()
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "partial")
        self.assertFalse(result["surfing"]["ok"])
        self.assertTrue(result["shadowrocket"]["ok"])
        self.assertEqual(result["path"], result["shadowrocket"]["path"])

    def test_openclash_generation_renders_surfing_template_with_shared_dns(self):
        mobile = app.CONFIG_PATH.parent / "mobile"
        mobile.mkdir()
        (mobile / "surfing_template.yaml").write_text(SURFING_TEMPLATE, encoding="utf-8")
        app.get_shadowrocket_template_path().write_text(SHADOWROCKET_TEMPLATE, encoding="utf-8")
        original = mobile / "config.yaml"
        original.write_text("existing configuration", encoding="utf-8")
        self.providers[0].update(use_for_dns=True, user_agent="airport-ua", surfing_prefix="Main",
                                 override={"additional-prefix": "Desktop:", "udp": True})
        self.providers.append({"name": "Airport B", "url": "https://b.example/sub", "use_for_ai": False})
        app.save_subscribe_data(app.validate_subscribe_data({"providers": self.providers}))
        with patch.object(app, "download_provider_subscription", return_value=subscription(["node.example"])) as download:
            result = app.generate_all_openclash_rules()
        self.assertTrue(result["ok"], result)
        download.assert_called_once()
        surfing = result["full_config"]["surfing"]
        self.assertTrue(surfing["ok"], surfing)
        self.assertEqual(app.BASE_DIR / surfing["path"], app.OPENCLASH_DIR.parent / "mobile" / "config.yaml")
        rendered = (app.BASE_DIR / surfing["path"]).read_text(encoding="utf-8")
        config = yaml.safe_load(rendered)
        template = yaml.safe_load(SURFING_TEMPLATE)
        self.assertEqual(config["rules"], template["rules"])
        self.assertEqual(config["rule-providers"], template["rule-providers"])
        self.assertEqual(config["proxy-groups"], [{"name": "Mobile", "type": "select", "use": ["Airport A", "Airport B"]}])
        self.assertEqual([p["url"] for p in config["proxy-providers"].values()], [p["url"] for p in self.providers])
        self.assertEqual(config["proxy-providers"]["Airport A"]["override"], {"additional-prefix": "Main：", "udp": True})
        self.assertEqual(config["proxy-providers"]["Airport B"]["override"], {"additional-prefix": "Minor："})
        self.assertEqual(config["proxy-providers"]["Airport A"]["header"], {"User-Agent": ["airport-ua"]})
        self.assertEqual(config["proxy-providers"]["Airport B"]["health-check"], template["p"]["health-check"])
        policy = {"node.example": ["https://airport.example/dns-query"]}
        openclash = self.read_generated()
        self.assertEqual(openclash["proxy-providers"]["Airport A"]["override"], {"additional-prefix": "Desktop:", "udp": True})
        self.assertNotIn("override", openclash["proxy-providers"]["Airport B"])
        self.assertEqual(openclash["dns"]["proxy-server-nameserver-policy"], policy)
        self.assertEqual(config["dns"], {**template["dns"], "proxy-server-nameserver-policy": policy})
        self.assertEqual(original.read_text(encoding="utf-8"), "existing configuration")
        shadowrocket = result["full_config"]["shadowrocket"]
        self.assertTrue(shadowrocket["ok"], shadowrocket)
        output = app.BASE_DIR / shadowrocket["path"]
        self.assertEqual(output, app.OPENCLASH_DIR.parent / "mobile" / "shadowrocket.conf")
        self.assertEqual(output.read_text(encoding="utf-8"), SHADOWROCKET_TEMPLATE.replace(
            "[Host]\n",
            "[Host]\n# DNS 下发：为下列节点域名指定解析服务器。\n"
            "node.example = server:https://airport.example/dns-query\n",
        ))
        self.assertEqual(app.get_shadowrocket_template_path().read_text(encoding="utf-8"), SHADOWROCKET_TEMPLATE)

    def test_mobile_generation_uses_saved_subscriptions_without_openclash_rules(self):
        template_path = app.get_surfing_template_path()
        template_path.parent.mkdir()
        template_path.write_text(SURFING_TEMPLATE, encoding="utf-8")
        app.get_shadowrocket_template_path().write_text(SHADOWROCKET_TEMPLATE, encoding="utf-8")
        app.TEMPLATE_PATH.unlink()
        desktop = app.OPENCLASH_DIR / app.OPENCLASH_ALL_FILENAME
        desktop.write_text("existing OpenClash configuration", encoding="utf-8")

        self.providers[0].update(surfing_prefix="Main", use_for_dns=True)
        self.save_providers()
        app.get_provider_config_path(self.providers[0]).write_text(subscription(["node.example"]), encoding="utf-8")
        with patch.object(app, "download_provider_subscription", side_effect=ValueError("offline")) as download:
            result = app.generate_mobile_config()

        download.assert_called_once()
        self.assertEqual(result["dns_providers"][0]["source"], "local")
        config = yaml.safe_load((app.BASE_DIR / result["path"]).read_text(encoding="utf-8"))
        self.assertEqual(config["proxy-providers"]["Airport A"]["override"]["additional-prefix"], "Main：")
        self.assertEqual(config["dns"]["proxy-server-nameserver-policy"], {"node.example": ["https://airport.example/dns-query"]})
        self.assertEqual(config["rules"], yaml.safe_load(SURFING_TEMPLATE)["rules"])
        self.assertEqual(desktop.read_text(encoding="utf-8"), "existing OpenClash configuration")
        shadowrocket = (app.BASE_DIR / result["shadowrocket"]["path"]).read_text(encoding="utf-8")
        self.assertIn("node.example = server:https://airport.example/dns-query\n", shadowrocket)

    def test_shadowrocket_only_without_subscriptions_copies_template(self):
        app.SUBSCRIBE_PATH.unlink()
        template_path = app.get_shadowrocket_template_path()
        template_path.parent.mkdir()
        template = SHADOWROCKET_TEMPLATE.replace("\n", "\r\n").encode("utf-8-sig")
        template_path.write_bytes(template)
        with patch.object(app, "download_provider_subscription") as download:
            result = app.generate_mobile_config()
        download.assert_not_called()
        self.assertNotIn("surfing", result)
        self.assertEqual((app.BASE_DIR / result["path"]).read_bytes(), template)

    def test_shadowrocket_dns_conflict_keeps_previous_output(self):
        template_path = app.get_shadowrocket_template_path()
        template_path.parent.mkdir()
        template_path.write_text(SHADOWROCKET_TEMPLATE.replace("[Host]\n", "[Host]\nNODE.EXAMPLE = 192.0.2.1\n"), encoding="utf-8")
        output = app.OPENCLASH_DIR.parent / "mobile" / "shadowrocket.conf"
        output.parent.mkdir()
        output.write_text("previous configuration", encoding="utf-8")
        self.providers[0]["use_for_dns"] = True
        self.save_providers()
        with patch.object(app, "download_provider_subscription", return_value=subscription(["node.example"])):
            result = app.generate_all_openclash_rules()
        self.assert_partial_generation(result, "shadowrocket")
        self.assertIn("冲突", result["full_config"]["shadowrocket"]["error"])
        self.assertEqual(output.read_text(encoding="utf-8"), "previous configuration")

    def test_invalid_surfing_template_keeps_previous_mobile_output(self):
        mobile = app.CONFIG_PATH.parent / "mobile"
        mobile.mkdir()
        (mobile / "surfing_template.yaml").write_text("proxy-providers: [", encoding="utf-8")
        output = app.OPENCLASH_DIR.parent / "mobile" / "config.yaml"
        output.parent.mkdir()
        output.write_text("previous mobile configuration", encoding="utf-8")
        with patch.object(app, "download_provider_subscription") as download:
            result = app.generate_all_openclash_rules()
        download.assert_not_called()
        self.assert_partial_generation(result, "surfing")
        self.assertEqual(output.read_text(encoding="utf-8"), "previous mobile configuration")

    def test_openclash_generation_renders_clashmihomo_template_with_shared_dns(self):
        clashmihomo_template = BASE_CONFIG.replace(
            "dns:\n",
            "find-process-mode: strict\ngeox-url:\n  asn: https://example.com/GeoLite2-ASN.mmdb\ndns:\n",
            1,
        )
        app.get_clashmihomo_template_path().write_text(clashmihomo_template, encoding="utf-8")
        self.providers[0]["use_for_dns"] = True
        self.save_providers()
        with patch.object(app, "download_provider_subscription", return_value=subscription(["node.example"])) as download:
            result = app.generate_all_openclash_rules()
        self.assertTrue(result["ok"], result)
        download.assert_called_once()
        clashmihomo = result["full_config"]["clashmihomo"]
        self.assertTrue(clashmihomo["ok"], clashmihomo)
        output = app.BASE_DIR / clashmihomo["path"]
        self.assertEqual(output, app.get_clashmihomo_output_path())
        rendered = yaml.safe_load(output.read_text(encoding="utf-8"))
        self.assertEqual(rendered["find-process-mode"], "strict")
        self.assertEqual(rendered["geox-url"]["asn"], "https://example.com/GeoLite2-ASN.mmdb")
        self.assertEqual(rendered["dns"]["proxy-server-nameserver-policy"], {
            "node.example": ["https://airport.example/dns-query"],
        })
        self.assertEqual(rendered["rules"], ["DOMAIN-SUFFIX,example.com,DIRECT", "MATCH,DIRECT"])

    def test_mode_suffixes_share_subscriptions_and_keep_client_port_rules(self):
        self.providers[0]["use_for_dns"] = True
        self.save_providers()
        app.save_ports_config({"direct_ports": [1234], "source_ports": [5678]})
        expected = {}
        for client in ("openclash", "clashmihomo"):
            for mode in ("fake-ip", "redir-host"):
                path = app.TEMPLATE_PATH.with_name(f"{client}_template_{mode}.yaml")
                path.write_text(BASE_CONFIG.replace("dns:\n", f"dns:\n  enhanced-mode: {mode}\n"),
                                encoding="utf-8")
                expected[f"{client}_{mode}"] = (mode, client)
        # A previous deployment's unsuffixed template must not produce a fifth file.
        with patch.object(app, "download_provider_subscription", return_value=subscription(["a.example"])) as dl:
            result = app.generate_all_openclash_rules()
        self.assertTrue(result["ok"], result)
        dl.assert_called_once()
        full = result["full_config"]
        self.assertEqual(result["combined_output"]["path"], full["path"])
        self.assertEqual(Path(full["path"]).name, "openclash_fake-ip.yaml")
        self.assertEqual(Path(full["clashmihomo"]["path"]).name, "clashmihomo_fake-ip.yaml")
        self.assertEqual(set(full["clash_outputs"]), set(expected))
        self.assertEqual({f.stem for f in app.OPENCLASH_DIR.glob("*.yaml")}, set(expected))
        for key, (mode, client) in expected.items():
            output = app.BASE_DIR / full["clash_outputs"][key]["path"]
            self.assertEqual(output.name, key + ".yaml")
            config = yaml.safe_load(output.read_bytes())
            self.assertEqual(config["dns"]["enhanced-mode"], mode)
            self.assertIn("a.example", config["dns"]["proxy-server-nameserver-policy"])
            self.assertIn("DST-PORT,1234,DIRECT", config["rules"])
            self.assertEqual("SRC-PORT,5678,DIRECT" in config["rules"], client == "openclash")

    def test_mislabeled_template_keeps_previous_variant_and_reports_partial(self):
        template = BASE_CONFIG.replace("dns:\n", "dns:\n  enhanced-mode: fake-ip\n")
        for mode in ("fake-ip", "redir-host"):
            app.TEMPLATE_PATH.with_name(f"openclash_template_{mode}.yaml").write_text(template, encoding="utf-8")
        previous = app.OPENCLASH_DIR / "openclash_redir-host.yaml"
        previous.write_bytes(b"last good file")
        result = app.generate_all_openclash_rules()
        self.assertEqual(result["status"], "partial")
        variants = result["full_config"]["clash_outputs"]
        self.assertTrue(variants["openclash_fake-ip"]["ok"])
        self.assertIn("enhanced-mode", variants["openclash_redir-host"]["error"])
        self.assertEqual(previous.read_bytes(), b"last good file")

    def test_invalid_clashmihomo_template_keeps_previous_output_and_succeeds_openclash(self):
        app.get_clashmihomo_template_path().write_text("proxy-groups: [\n# ===== Generator-Only Sections =====\nrule_mapping:\n  Direct: DIRECT\n", encoding="utf-8")
        output = app.get_clashmihomo_output_path()
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text("previous clashmihomo configuration", encoding="utf-8")
        with patch.object(app, "download_provider_subscription") as download:
            result = app.generate_all_openclash_rules()
        download.assert_not_called()
        self.assert_partial_generation(result, "clashmihomo")
        self.assertEqual(output.read_text(encoding="utf-8"), "previous clashmihomo configuration")

    def save_countries(self, countries):
        app.COUNTRY_FILTER_PATH.write_text(json.dumps({"countries": countries}), encoding="utf-8")

    def use_country_template(self):
        app.TEMPLATE_PATH.write_text(BASE_CONFIG.replace(
            "# ===== Generator-Only Sections",
            "  __PROVIDER_RESIDENTIAL_GROUPS__\n"
            "  __PROVIDER_COUNTRY_GROUPS__\n"
            "  - name: AI\n    type: select\n    proxies:\n"
            "      __RESIDENTIAL_NODE__\n      __PROVIDER_COUNTRY_NODES__\n"
            "      - DIRECT\n# ===== Generator-Only Sections"
        ), encoding="utf-8")

    def test_option_defaults_off_and_rejects_non_boolean(self):
        payload = {"providers": self.providers}
        self.assertFalse(app.validate_subscribe_data(payload)["providers"][0]["use_for_dns"])
        for value in ["true", 1, None, []]:
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "use_for_dns"):
                app.validate_subscribe_data({"providers": [{**self.providers[0], "use_for_dns": value}]})
        normalized = app.validate_subscribe_data({"providers": [{**self.providers[0], "use_for_dns": True, "extra": "keep"}]})
        app.save_subscribe_data(normalized)
        self.assertTrue(app.load_subscribe_data()["providers"][0]["use_for_dns"])
        self.assertEqual(app.load_subscribe_data()["providers"][0]["extra"], "keep")

    def test_surfing_prefix_rejects_unrecognized_values(self):
        for prefix in (None, True, "", "Main：", "Other"):
            with self.subTest(prefix=prefix), self.assertRaisesRegex(ValueError, "surfing_prefix"):
                app.validate_subscribe_data({"providers": [{**self.providers[0], "surfing_prefix": prefix}]})

    def test_no_selection_skips_download_and_keeps_output_identical(self):
        with patch.object(app, "download_provider_subscription") as download:
            unchanged, info = app.apply_provider_dns_policy("arbitrary original text", self.providers)
            self.assertEqual(unchanged, "arbitrary original text")
            self.assertEqual(info["dns_policy_count"], 0)
            self.assertTrue(app.generate_full_openclash_config()["ok"])
            download.assert_not_called()
        self.assertNotIn("proxy-server-nameserver-policy", self.read_generated()["dns"])

    def test_extract_normalizes_domains_and_skips_ipv4_ipv6(self):
        policy = app.extract_subscription_dns_policy(subscription([
            "Node.Example.", "node.example", "1.2.3.4", "2001:db8::1", "[2001:db8::2]",
        ]))
        self.assertEqual(policy, {"node.example": ["https://airport.example/dns-query"]})

    def test_node_resolvers_take_priority_over_global_resolvers(self):
        content = yaml.safe_load(subscription(["node.example"]))
        content["dns"]["proxy-server-nameserver"] = ["https://node-dns.example/query"]
        self.assertEqual(app.extract_subscription_dns_policy(yaml.safe_dump(content))["node.example"],
                         ["https://node-dns.example/query"])

    def test_loopback_dns_resolvers_are_filtered_and_fall_back_to_nameserver(self):
        content = yaml.safe_load(subscription(["node.example"], [
            "https://zone.rlose.com:39933/api-query",
            "https://radar.rlose.com/api-query",
        ]))
        content["dns"]["proxy-server-nameserver"] = [
            "udp://127.0.0.1:7874",
            "udp://127.0.0.1:1053#DIRECT",
            "localhost:53",
            "[::1]:53",
        ]
        self.assertEqual(
            app.extract_subscription_dns_policy(yaml.safe_dump(content))["node.example"],
            [
                "https://zone.rlose.com:39933/api-query",
                "https://radar.rlose.com/api-query",
            ],
        )

    def test_loopback_only_subscription_dns_is_rejected_and_preserves_local_cache(self):
        bad_online = yaml.safe_dump({
            "dns": {
                "proxy-server-nameserver": ["udp://127.0.0.1:7874"],
                "nameserver": ["127.0.0.1:7874", "0.0.0.0:1053"],
            },
            "proxies": [{"name": "n1", "type": "anytls", "server": "stale.example"}],
        })
        with self.assertRaisesRegex(ValueError, "本机环回地址"):
            app.extract_subscription_dns_policy(bad_online)

        path = app.get_provider_config_path(self.providers[0])
        good_local = subscription(["good.example"], ["https://zone.rlose.com:39933/api-query"])
        path.write_text(good_local, encoding="utf-8")
        with patch.object(app, "download_provider_subscription", return_value=bad_online):
            policy, info = app.load_provider_dns_policy(self.providers[0])
        self.assertEqual(policy, {"good.example": ["https://zone.rlose.com:39933/api-query"]})
        self.assertEqual(info["source"], "local")
        self.assertEqual(path.read_text(encoding="utf-8"), good_local)

    def test_hosts_option_defaults_off_and_rejects_non_boolean(self):
        self.assertFalse(app.validate_subscribe_data({"providers": self.providers})["providers"][0]["use_for_hosts"])
        for value in ["true", 1, None, []]:
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "use_for_hosts"):
                app.validate_subscribe_data({"providers": [{**self.providers[0], "use_for_hosts": value}]})

    def test_hosts_policy_extracts_node_matches_and_merges_only_clash_outputs(self):
        mobile = app.CONFIG_PATH.parent / "mobile"
        mobile.mkdir()
        (mobile / "surfing_template.yaml").write_text(SURFING_TEMPLATE, encoding="utf-8")
        app.get_shadowrocket_template_path().write_text(SHADOWROCKET_TEMPLATE, encoding="utf-8")

        clash_with_hosts = "hosts:\n  '*.local.test': 192.168.5.224\n" + BASE_CONFIG
        app.TEMPLATE_PATH.write_text(clash_with_hosts, encoding="utf-8")
        app.get_clashmihomo_template_path().write_text(BASE_CONFIG, encoding="utf-8")

        ytoo_sub = yaml.safe_dump({
            "dns": {"enable": True, "nameserver": ["https://doh.pub/dns-query"], "proxy-server-nameserver": ["udp://127.0.0.1:1053"]},
            "hosts": {
                "a.163cdn-agent.net": "real-a.163cdn-agent.net",
                "unrelated.example": "192.0.2.99",
            },
            "proxies": [{"name": "HK 01", "type": "anytls", "server": "a.163cdn-agent.net"}],
        })
        self.providers = [
            {"name": "MESL", "url": "https://mesl.example/sub", "use_for_ai": False, "use_for_dns": True, "use_for_hosts": False},
            {"name": "YToo", "url": "https://ytoo.example/sub", "use_for_ai": False, "use_for_dns": False, "use_for_hosts": True},
        ]
        self.save_providers()

        def fake_download(provider, _ua=None):
            if provider["name"] == "MESL":
                return subscription(["node.mesl.example"], ["https://zone.rlose.com:39933/api-query"])
            return ytoo_sub

        with patch.object(app, "download_provider_subscription", side_effect=fake_download) as download:
            result = app.generate_all_openclash_rules()

        self.assertTrue(result["ok"], result)
        self.assertEqual(download.call_count, 2)
        fc = result["full_config"]
        self.assertEqual(fc["hosts_policy_count"], 1)
        self.assertEqual(fc["hosts_providers"][0]["name"], "YToo")

        openclash = self.read_generated()
        self.assertEqual(openclash["hosts"], {
            "*.local.test": "192.168.5.224",
            "a.163cdn-agent.net": "real-a.163cdn-agent.net",
        })
        self.assertEqual(openclash["dns"]["proxy-server-nameserver-policy"], {
            "node.mesl.example": ["https://zone.rlose.com:39933/api-query"],
        })

        clashmihomo = yaml.safe_load(app.get_clashmihomo_output_path().read_text(encoding="utf-8"))
        self.assertEqual(clashmihomo["hosts"], {"a.163cdn-agent.net": "real-a.163cdn-agent.net"})
        self.assertIn("a.163cdn-agent.net", openclash["dns"]["fake-ip-filter"])
        self.assertIn("a.163cdn-agent.net", clashmihomo["dns"]["fake-ip-filter"])

        surfing = yaml.safe_load((app.OPENCLASH_DIR.parent / "mobile" / "config.yaml").read_text(encoding="utf-8"))
        self.assertEqual(surfing["hosts"], {"a.163cdn-agent.net": "real-a.163cdn-agent.net"})
        shadowrocket = (app.OPENCLASH_DIR.parent / "mobile" / "shadowrocket.conf").read_text(encoding="utf-8")
        self.assertNotIn("real-a.163cdn-agent.net", shadowrocket)

    def test_surfing_hosts_policy_pins_targets_to_direct_proxy_and_uses_listen_port(self):
        mobile = app.CONFIG_PATH.parent / "mobile"
        mobile.mkdir()
        surfing_tpl = """p: &p
  proxy: DIRECT
  health-check: {enable: true, interval: 300}
  header: {User-Agent: [surfing]}
providers: &providers
  use: __PROVIDER_NODES__
proxy-providers:
  __PROXY_PROVIDERS__: {}
profile: {store-selected: true}
hosts:
  '*.local.test': 192.168.5.224
dns:
  enable: true
  listen: 0.0.0.0:1053
  enhanced-mode: fake-ip
  fake-ip-filter:
    - '*.local.test'
  proxy-server-nameserver:
    - https://1.12.12.12:443/dns-query#🌐 本机·本地直连&h3=false
    - https://223.5.5.5:443/dns-query#🌐 本机·本地直连&h3=true
  nameserver-policy:
    'RULE-SET:CN_域':
      - https://1.12.12.12:443/dns-query#🌐 本机·本地直连&h3=false
  nameserver:
    - https://8.8.8.8:443/dns-query#DNS连接&h3=true
proxies:
  - {name: 🌐 本机·本地直连, type: direct, udp: true}
proxy-groups:
  - name: Mobile
    type: select
    <<: *providers
  - name: DNS连接
    type: select
    proxies: [Mobile]
rule-providers:
  Mobile:
    type: file
    path: ./rules/mobile.list
rules:
  - RULE-SET,Mobile,Mobile
  - MATCH,DIRECT
"""
        (mobile / "surfing_template.yaml").write_text(surfing_tpl, encoding="utf-8")
        app.get_shadowrocket_template_path().write_text(SHADOWROCKET_TEMPLATE, encoding="utf-8")

        ytoo_sub = yaml.safe_dump({
            "dns": {"enable": True, "nameserver": ["https://doh.pub/dns-query"], "proxy-server-nameserver": ["udp://127.0.0.1:1053"]},
            "hosts": {
                "a.163cdn-agent.net": "real-a.163cdn-agent.net",
                "b.163cdn-agent.net": "real-b.163cdn-agent.net",
            },
            "proxies": [
                {"name": "HK 01", "type": "anytls", "server": "a.163cdn-agent.net"},
                {"name": "JP 01", "type": "anytls", "server": "b.163cdn-agent.net"},
            ],
        })
        self.providers = [
            {"name": "MESL", "url": "https://mesl.example/sub", "use_for_ai": False, "use_for_dns": True, "use_for_hosts": False},
            {"name": "YToo", "url": "https://ytoo.example/sub", "use_for_ai": False, "use_for_dns": False, "use_for_hosts": True},
        ]
        self.save_providers()

        def fake_download(provider, _ua=None):
            if provider["name"] == "MESL":
                return subscription(["node.mesl.example"], ["https://zone.rlose.com:39933/api-query"])
            return ytoo_sub

        with patch.object(app, "download_provider_subscription", side_effect=fake_download):
            result = app.generate_mobile_config()

        self.assertTrue(result["surfing"]["ok"], result)
        self.assertEqual(result["hosts_policy_count"], 2)
        surfing = yaml.safe_load((app.OPENCLASH_DIR.parent / "mobile" / "config.yaml").read_text(encoding="utf-8"))
        self.assertEqual(surfing["hosts"], {
            "*.local.test": "192.168.5.224",
            "a.163cdn-agent.net": "real-a.163cdn-agent.net",
            "b.163cdn-agent.net": "real-b.163cdn-agent.net",
        })
        self.assertEqual(surfing["dns"]["fake-ip-filter"], [
            "*.local.test",
            "a.163cdn-agent.net",
            "b.163cdn-agent.net",
            "real-a.163cdn-agent.net",
            "real-b.163cdn-agent.net",
        ])
        self.assertEqual(surfing["dns"]["nameserver-policy"], {
            "RULE-SET:CN_域": ["https://1.12.12.12:443/dns-query#🌐 本机·本地直连&h3=false"],
            "real-a.163cdn-agent.net": [
                "https://1.12.12.12:443/dns-query#🌐 本机·本地直连&h3=false",
                "https://223.5.5.5:443/dns-query#🌐 本机·本地直连&h3=true",
            ],
            "real-b.163cdn-agent.net": [
                "https://1.12.12.12:443/dns-query#🌐 本机·本地直连&h3=false",
                "https://223.5.5.5:443/dns-query#🌐 本机·本地直连&h3=true",
            ],
        })
        self.assertEqual(surfing["dns"]["proxy-server-nameserver-policy"], {
            "node.mesl.example": ["https://zone.rlose.com:39933/api-query"],
            "a.163cdn-agent.net": ["udp://127.0.0.1:1053"],
            "b.163cdn-agent.net": ["udp://127.0.0.1:1053"],
        })
        shadowrocket = (app.OPENCLASH_DIR.parent / "mobile" / "shadowrocket.conf").read_text(encoding="utf-8")
        self.assertNotIn("163cdn-agent.net", shadowrocket)

    def test_extract_dns_listen_port_handles_valid_and_invalid_values(self):
        self.assertEqual(app.extract_dns_listen_port({"listen": "0.0.0.0:7874"}), 7874)
        self.assertEqual(app.extract_dns_listen_port({"listen": "127.0.0.1:1053"}), 1053)
        self.assertEqual(app.extract_dns_listen_port({"listen": ":1053"}), 1053)
        self.assertEqual(app.extract_dns_listen_port({"listen": "[::]:7874"}), 7874)
        self.assertEqual(app.extract_dns_listen_port({"listen": "[::1]:1053"}), 1053)
        for bad in [{}, {"listen": ""}, {"listen": "0.0.0.0"}, {"listen": "0.0.0.0:0"},
                    {"listen": "0.0.0.0:70000"}, {"listen": "::1"}, {"listen": 7874}, None]:
            with self.subTest(bad=bad):
                self.assertIsNone(app.extract_dns_listen_port(bad))

    def test_hosts_policy_auto_reads_dns_listen_port_for_openclash_and_clashmihomo(self):
        openclash_tpl = BASE_CONFIG.replace(
            "  fake-ip-filter: ['+.lan']\n",
            "  enhanced-mode: fake-ip\n  listen: 0.0.0.0:7874\n  fake-ip-filter: ['+.lan']\n"
            "  fallback: ['https://dns.google/dns-query#SELECTOR']\n",
        )
        mihomo_tpl = BASE_CONFIG.replace(
            "  fake-ip-filter: ['+.lan']\n",
            "  enhanced-mode: fake-ip\n  listen: 127.0.0.1:1053\n  fake-ip-filter: ['+.lan']\n",
        )
        app.TEMPLATE_PATH.write_text(openclash_tpl, encoding="utf-8")
        app.get_clashmihomo_template_path().write_text(mihomo_tpl, encoding="utf-8")

        ytoo_sub = yaml.safe_dump({
            "dns": {"enable": True, "nameserver": ["https://doh.pub/dns-query"], "proxy-server-nameserver": ["udp://127.0.0.1:1053"]},
            "hosts": {
                "a.163cdn-agent.net": "real-a.163cdn-agent.net",
                "b.163cdn-agent.net": "real-b.163cdn-agent.net",
                "ip-node.example": "198.51.100.10",
            },
            "proxies": [
                {"name": "HK 01", "type": "anytls", "server": "a.163cdn-agent.net"},
                {"name": "JP 01", "type": "anytls", "server": "b.163cdn-agent.net"},
                {"name": "SG 01", "type": "anytls", "server": "ip-node.example"},
            ],
        })
        self.providers = [
            {"name": "MESL", "url": "https://mesl.example/sub", "use_for_ai": False, "use_for_dns": True, "use_for_hosts": False},
            {"name": "YToo", "url": "https://ytoo.example/sub", "use_for_ai": False, "use_for_dns": False, "use_for_hosts": True},
        ]
        self.save_providers()

        def fake_download(provider, _ua=None):
            if provider["name"] == "MESL":
                return subscription(["node.mesl.example"], ["https://zone.rlose.com:39933/api-query"])
            return ytoo_sub

        with patch.object(app, "download_provider_subscription", side_effect=fake_download):
            result = app.generate_all_openclash_rules()

        self.assertTrue(result["ok"], result)
        openclash = self.read_generated()
        self.assertEqual(openclash["dns"]["fake-ip-filter"], [
            "+.lan",
            "a.163cdn-agent.net",
            "b.163cdn-agent.net",
            "ip-node.example",
            "real-a.163cdn-agent.net",
            "real-b.163cdn-agent.net",
        ])
        self.assertEqual(openclash["dns"]["nameserver-policy"], {
            "real-a.163cdn-agent.net": ["https://original.example/dns-query"],
            "real-b.163cdn-agent.net": ["https://original.example/dns-query"],
        })
        self.assertEqual(openclash["dns"]["proxy-server-nameserver-policy"], {
            "node.mesl.example": ["https://zone.rlose.com:39933/api-query"],
            "a.163cdn-agent.net": ["udp://127.0.0.1:7874"],
            "b.163cdn-agent.net": ["udp://127.0.0.1:7874"],
            "ip-node.example": ["udp://127.0.0.1:7874"],
        })

        clashmihomo = yaml.safe_load(app.get_clashmihomo_output_path().read_text(encoding="utf-8"))
        self.assertEqual(clashmihomo["dns"]["fake-ip-filter"], [
            "+.lan",
            "a.163cdn-agent.net",
            "b.163cdn-agent.net",
            "ip-node.example",
            "real-a.163cdn-agent.net",
            "real-b.163cdn-agent.net",
        ])
        self.assertNotIn("nameserver-policy", clashmihomo["dns"])
        self.assertEqual(clashmihomo["dns"]["proxy-server-nameserver-policy"], {
            "node.mesl.example": ["https://zone.rlose.com:39933/api-query"],
            "a.163cdn-agent.net": ["udp://127.0.0.1:1053"],
            "b.163cdn-agent.net": ["udp://127.0.0.1:1053"],
            "ip-node.example": ["udp://127.0.0.1:1053"],
        })

        # Idempotent if merged a second time (no duplicate fake-ip-filter entries).
        raw_openclash = (app.OPENCLASH_DIR / app.OPENCLASH_ALL_FILENAME).read_text(encoding="utf-8")
        self.assertEqual(
            app.merge_provider_hosts_policy(raw_openclash, {
                "a.163cdn-agent.net": "real-a.163cdn-agent.net",
                "b.163cdn-agent.net": "real-b.163cdn-agent.net",
                "ip-node.example": "198.51.100.10",
            }),
            raw_openclash,
        )

    def test_hosts_policy_overrides_dns_policy_with_loopback_when_listen_is_set(self):
        tpl = BASE_CONFIG.replace(
            "  fake-ip-filter: ['+.lan']\n",
            "  enhanced-mode: fake-ip\n  listen: 0.0.0.0:7874\n  fake-ip-filter: ['+.lan']\n",
        )
        app.TEMPLATE_PATH.write_text(tpl, encoding="utf-8")
        combined_sub = yaml.safe_dump({
            "dns": {"enable": True, "nameserver": ["https://airport.example/dns-query"]},
            "hosts": {"alias.example": "real.example"},
            "proxies": [
                {"name": "n1", "type": "anytls", "server": "alias.example"},
                {"name": "n2", "type": "anytls", "server": "normal.example"},
            ],
        })
        self.providers[0].update(use_for_dns=True, use_for_hosts=True)
        self.save_providers()
        with patch.object(app, "download_provider_subscription", return_value=combined_sub):
            result = app.generate_full_openclash_config()
        self.assertTrue(result["ok"], result)
        generated = self.read_generated()
        self.assertEqual(generated["dns"]["proxy-server-nameserver-policy"], {
            "alias.example": ["udp://127.0.0.1:7874"],
            "normal.example": ["https://airport.example/dns-query"],
        })
        self.assertEqual(generated["dns"]["nameserver-policy"], {
            "real.example": ["https://airport.example/dns-query"],
        })

    def test_three_providers_keep_alias_resolvers_separate_across_outputs_and_cache(self):
        mobile = app.get_surfing_template_path()
        mobile.parent.mkdir()
        app.get_shadowrocket_template_path().write_text(SHADOWROCKET_TEMPLATE, encoding="utf-8")
        for path, template, port in (
            (app.TEMPLATE_PATH, BASE_CONFIG, 7874),
            (app.get_clashmihomo_template_path(), BASE_CONFIG, 1053),
            (mobile, SURFING_TEMPLATE, 1053),
        ):
            settings = (f"  listen: 127.0.0.1:{port}\n  enhanced-mode: fake-ip\n"
                        "  fallback: [https://fallback.example/query]\n"
                        "  nameserver-policy: {local.example: 192.0.2.1}\n")
            path.write_text(template.replace("dns:\n", "dns:\n" + settings), encoding="utf-8")
        self.providers = []
        responses = {}
        for name in ("mesl", "creamdata", "ytoo"):
            self.providers.append({"name": name, "url": f"https://{name}.example/sub",
                                   "use_for_dns": name != "ytoo", "use_for_hosts": True})
            responses[name] = yaml.safe_dump({
                "dns": {"proxy-server-nameserver": ["udp://127.0.0.1:7874"],
                        "nameserver": [f"https://{name}.example/query"]},
                "proxies": [{"server": f"{name}.example"}],
                "hosts": {f"{name}.example": f"real-{name}.example"},
            })
        self.save_providers()
        with patch.object(app, "download_provider_subscription",
                          side_effect=lambda p, ua: responses[p["name"]]) as download:
            result = app.generate_full_openclash_config()
        self.assertTrue(result["ok"], result)
        self.assertEqual(download.call_count, 3)
        with patch.object(app, "download_provider_subscription", side_effect=ValueError("offline")):
            result = app.generate_mobile_config()
        self.assertTrue(result["ok"], result)
        self.assertTrue(all(p["source"] == "local" for p in result["hosts_providers"]))
        mobile_dir = app.OPENCLASH_DIR.parent / "mobile"
        for path, port, direct in (
            (app.OPENCLASH_DIR / app.OPENCLASH_ALL_FILENAME, 7874, "original"),
            (app.get_clashmihomo_output_path(), 1053, "original"),
            (mobile_dir / "config.yaml", 1053, "mobile"),
        ):
            dns = yaml.safe_load(path.read_bytes())["dns"]
            self.assertEqual(dns["proxy-server-nameserver-policy"], {
                f"{name}.example": [f"udp://127.0.0.1:{port}"] for name in responses
            })
            self.assertEqual(dns["nameserver-policy"], {
                "local.example": "192.0.2.1",
                "real-mesl.example": ["https://mesl.example/query"],
                "real-creamdata.example": ["https://creamdata.example/query"],
                "real-ytoo.example": [f"https://{direct}.example/dns-query"],
            })
            self.assertEqual(dns["proxy-server-nameserver"], [f"https://{direct}.example/dns-query"])
        shadow = (mobile_dir / "shadowrocket.conf").read_text(encoding="utf-8")
        self.assertIn("mesl.example = server:https://mesl.example/query", shadow)
        self.assertIn("creamdata.example = server:https://creamdata.example/query", shadow)
        self.assertNotIn("real-", shadow)
        self.assertNotIn("ytoo.example", shadow)

    def test_conflicting_alias_resolvers_do_not_replace_outputs(self):
        self.providers = [
            {"name": name, "url": f"https://{name}.example/sub", "use_for_dns": True, "use_for_hosts": True}
            for name in ("first", "second")
        ]
        output = app.OPENCLASH_DIR / app.OPENCLASH_ALL_FILENAME
        output.write_bytes(b"previous")

        def download(provider, ua):
            name = provider["name"]
            return yaml.safe_dump({
                "dns": {"nameserver": [f"https://{name}.example/query"]},
                "proxies": [{"server": f"{name}.example"}],
                "hosts": {f"{name}.example": "Shared.Example."},
            })

        with patch.object(app, "download_provider_subscription", side_effect=download):
            for second_dns in (True, False):
                self.providers[1]["use_for_dns"] = second_dns
                self.save_providers()
                self.assertIn("冲突", app.generate_full_openclash_config()["error"])
            self.providers.pop()
            self.save_providers()
            app.TEMPLATE_PATH.write_text(BASE_CONFIG.replace(
                "  enable: true", "  enable: true\n  nameserver-policy: {shared.example: 192.0.2.1}"
            ), encoding="utf-8")
            self.assertIn("冲突", app.generate_full_openclash_config()["error"])
        self.assertEqual(output.read_bytes(), b"previous")

    def test_provider_with_both_dns_and_hosts_downloads_once_and_conflicts_fail(self):
        combined_sub = yaml.safe_dump({
            "dns": {"enable": True, "nameserver": ["https://airport.example/dns-query"]},
            "hosts": {"node.example": "real.example"},
            "proxies": [{"name": "n1", "type": "anytls", "server": "node.example"}],
        })
        self.providers[0].update(use_for_dns=True, use_for_hosts=True)
        self.save_providers()
        with patch.object(app, "download_provider_subscription", return_value=combined_sub) as download:
            result = app.generate_all_openclash_rules()
        self.assertTrue(result["ok"], result)
        download.assert_called_once()
        generated = self.read_generated()
        self.assertEqual(generated["hosts"], {"node.example": "real.example"})
        self.assertEqual(generated["dns"]["proxy-server-nameserver-policy"], {
            "node.example": ["https://airport.example/dns-query"],
        })

        app.TEMPLATE_PATH.write_text("hosts:\n  node.example: other.example\n" + BASE_CONFIG, encoding="utf-8")
        output = app.OPENCLASH_DIR / app.OPENCLASH_ALL_FILENAME
        previous = output.read_text(encoding="utf-8")
        with patch.object(app, "download_provider_subscription", return_value=combined_sub):
            conflict = app.generate_all_openclash_rules()
        self.assertFalse(conflict["ok"])
        self.assertEqual(conflict["status"], "failed")
        self.assertEqual(conflict["full_config"]["status"], "failed")
        self.assertIn("冲突", conflict["full_config"]["error"])
        self.assertEqual(output.read_text(encoding="utf-8"), previous)

    def test_multiple_airports_only_selected_domains_are_merged(self):
        self.providers = [
            {**self.providers[0], "use_for_dns": True},
            {"name": "Airport B", "url": "https://b.example/sub", "use_for_dns": False},
            {"name": "Airport C", "url": "https://c.example/sub", "use_for_dns": True},
        ]
        self.save_providers()
        responses = {
            "Airport A": subscription(["a.example", "a.example"]),
            "Airport C": subscription(["c.example"], ["https://c-dns.example/query"]),
        }
        # Workers can start in either order. The merged output must follow subscribe.json.
        with patch.object(app, "download_provider_subscription",
                          side_effect=lambda provider, ua: responses[provider["name"]]) as download:
            result = app.generate_full_openclash_config()
        self.assertTrue(result["ok"], result)
        self.assertCountEqual([call.args[0]["name"] for call in download.call_args_list], responses.keys())
        self.assertEqual([item["name"] for item in result["dns_providers"]], ["Airport A", "Airport C"])
        config = self.read_generated()
        policy = config["dns"]["proxy-server-nameserver-policy"]
        self.assertEqual(list(policy), ["a.example", "c.example"])
        self.assertEqual(policy["a.example"], ["https://airport.example/dns-query"])
        self.assertEqual(policy["c.example"], ["https://c-dns.example/query"])
        original_dns = yaml.safe_load(BASE_CONFIG.split("proxy-groups:", 1)[0])["dns"]
        for key, value in original_dns.items():
            self.assertEqual(config["dns"][key], value)
        self.assertEqual(result["dns_policy_count"], 2)
        self.assertEqual([group["name"] for group in config["proxy-groups"]],
                         ["SELECTOR", "Airport A", "Airport B", "Airport C"])

    def test_existing_policy_preserved_and_missing_node_resolver_filled(self):
        baseline = yaml.safe_load(BASE_CONFIG.split("proxy-groups:", 1)[0])
        baseline["dns"].pop("proxy-server-nameserver")
        baseline["dns"]["proxy-server-nameserver-policy"] = {"old.example": "https://old.example/query"}
        provider = {**self.providers[0], "use_for_dns": True}
        with patch.object(app, "download_provider_subscription", return_value=subscription(["new.example"])):
            output, _ = app.apply_provider_dns_policy(yaml.safe_dump(baseline), [provider])
        dns = yaml.safe_load(output)["dns"]
        self.assertEqual(dns["proxy-server-nameserver"], baseline["dns"]["nameserver"])
        self.assertEqual(dns["proxy-server-nameserver-policy"]["old.example"], "https://old.example/query")
        self.assertIn("new.example", dns["proxy-server-nameserver-policy"])

    def test_ip_only_nodes_create_no_policy(self):
        provider = {**self.providers[0], "use_for_dns": True}
        with patch.object(app, "download_provider_subscription", return_value=subscription(["1.2.3.4"])):
            output, info = app.apply_provider_dns_policy("original", [provider])
        self.assertEqual(output, "original")
        self.assertEqual(info["dns_policy_count"], 0)

    def test_domain_dns_conflicts_fail(self):
        providers = [{**self.providers[0], "use_for_dns": True},
                     {"name": "Airport B", "use_for_dns": True}]
        responses = {
            "Airport A": subscription(["shared.example"]),
            "Airport B": subscription(["shared.example"], ["https://other.example/query"]),
        }
        with patch.object(app, "download_provider_subscription",
                          side_effect=lambda provider, ua: responses[provider["name"]]), \
             self.assertRaisesRegex(ValueError, "冲突"):
            app.apply_provider_dns_policy("original", providers)
        baseline = {"dns": {"enable": True, "nameserver": ["1.1.1.1"],
                            "proxy-server-nameserver-policy": {"shared.example": ["9.9.9.9"]}}}
        with patch.object(app, "download_provider_subscription", return_value=subscription(["shared.example"])), \
             self.assertRaisesRegex(ValueError, "冲突"):
            app.apply_provider_dns_policy(yaml.safe_dump(baseline), providers[:1])

    def test_invalid_or_node_only_subscription_fails_without_leaking_content(self):
        for content in ["proxies: []", "dns: [", "dmxlc3M6Ly9zZWNyZXQ=", "dns: {}\nproxies: []",
                        "!!python/object/apply:builtins.eval ['1+1']"]:
            with self.subTest(content=content), self.assertRaises(ValueError):
                app.extract_subscription_dns_policy(content)

    def test_download_uses_effective_user_agent_and_decodes_bom(self):
        provider = {**self.providers[0], "user_agent": ["Custom-UA", "Other-UA"]}
        with patch.object(app.urllib.request, "urlopen") as urlopen:
            urlopen.return_value.__enter__.return_value.read.return_value = b"\xef\xbb\xbfdns: {}"
            self.assertEqual(app.download_provider_subscription(provider, "Global-UA"), "dns: {}")
            self.assertEqual(urlopen.call_args.args[0].get_header("User-agent"), "Custom-UA")
            self.assertEqual(urlopen.call_args.kwargs["timeout"], 20)
            app.download_provider_subscription(self.providers[0], ["Global-UA", "Other-UA"])
            self.assertEqual(urlopen.call_args.args[0].get_header("User-agent"), "Global-UA")
            app.download_provider_subscription(self.providers[0])
            self.assertEqual(urlopen.call_args.args[0].get_header("User-agent"), "clash.meta")

    def test_download_errors_are_sanitized_and_oversized_responses_rejected(self):
        error = app.urllib.error.URLError("https://secret.example/?token=private")
        with patch.object(app.urllib.request, "urlopen", side_effect=error), self.assertRaises(ValueError) as caught:
            app.download_provider_subscription(self.providers[0])
        self.assertNotIn("private", str(caught.exception))
        with patch.object(app.urllib.request, "urlopen") as urlopen, self.assertRaisesRegex(ValueError, "10 MiB"):
            urlopen.return_value.__enter__.return_value.read.return_value = b"x" * (10 * 1024 * 1024 + 1)
            app.download_provider_subscription(self.providers[0])

    def test_failure_does_not_overwrite_existing_config_through_public_generator(self):
        self.providers[0]["use_for_dns"] = True
        self.save_providers()
        output = app.OPENCLASH_DIR / app.OPENCLASH_ALL_FILENAME
        for failure in [ValueError("下载订阅失败。"), None]:
            with self.subTest(failure=failure):
                output.write_text("previous full configuration", encoding="utf-8")
                with patch.object(app, "download_provider_subscription", side_effect=failure, return_value="proxies: []"):
                    result = app.generate_all_openclash_rules()
                self.assertFalse(result["full_config"]["ok"])
                self.assertFalse(result["ok"])
                self.assertIsNone(result["combined_output"])
                self.assertEqual(output.read_text(encoding="utf-8"), "previous full configuration")

    def test_valid_download_saved_under_exact_airport_name_and_refreshed(self):
        provider = {"name": "测试机场", "url": "https://example.test/sub"}
        path = app.SUBSCRIBE_PATH.parent / "providers" / "测试机场.yaml"
        for domain in ["first.example", "updated.example"]:
            content = subscription([domain])
            with patch.object(app, "download_provider_subscription", return_value=content):
                policy, info = app.load_provider_dns_policy(provider)
            self.assertEqual(path.read_text(encoding="utf-8"), content)
            self.assertIn(domain, policy)
            self.assertEqual(info, {"source": "download", "file": "测试机场.yaml"})

    def test_failed_download_uses_local_file_through_public_generator(self):
        self.providers[0]["use_for_dns"] = True
        self.save_providers()
        path = app.get_provider_config_path(self.providers[0])
        content = subscription(["cached.example"])
        path.write_text(content, encoding="utf-8")
        with patch.object(app, "download_provider_subscription", side_effect=ValueError("下载订阅失败（HTTP 403）。")):
            result = app.generate_all_openclash_rules()
        self.assertTrue(result["ok"], result)
        info = result["full_config"]["dns_providers"][0]
        self.assertEqual(info["source"], "local")
        self.assertEqual(info["file"], "Airport A.yaml")
        self.assertIn("403", info["fallback_reason"])
        self.assertIn("cached.example", self.read_generated()["dns"]["proxy-server-nameserver-policy"])
        self.assertEqual(path.read_text(encoding="utf-8"), content)

    def test_old_cache_migrates_to_providers_and_remains_usable_when_download_fails(self):
        old_path = app.SUBSCRIBE_PATH.parent / "Airport A.yaml"
        content = subscription(["old-cache.example"])
        old_path.write_text(content, encoding="utf-8")
        providers_dir = app.SUBSCRIBE_PATH.parent / "providers"
        providers_dir.rmdir()
        with patch.object(app, "download_provider_subscription", side_effect=ValueError("HTTP 403")):
            policy, info = app.load_provider_dns_policy(self.providers[0])
        self.assertIn("old-cache.example", policy)
        self.assertEqual(info["source"], "local")
        self.assertFalse(old_path.exists())
        self.assertEqual((providers_dir / "Airport A.yaml").read_text(encoding="utf-8"), content)

    def test_existing_providers_cache_takes_priority_over_legacy_file(self):
        old_path = app.SUBSCRIBE_PATH.parent / "Airport A.yaml"
        old_content = subscription(["old-cache.example"])
        old_path.write_text(old_content, encoding="utf-8")
        path = app.get_provider_config_path(self.providers[0])
        content = subscription(["current-cache.example"])
        path.write_text(content, encoding="utf-8")
        with patch.object(app, "download_provider_subscription", side_effect=ValueError("HTTP 403")):
            policy, info = app.load_provider_dns_policy(self.providers[0])
        self.assertEqual(list(policy), ["current-cache.example"])
        self.assertEqual(info["source"], "local")
        self.assertEqual(path.read_text(encoding="utf-8"), content)
        self.assertEqual(old_path.read_text(encoding="utf-8"), old_content)

    def test_invalid_online_config_does_not_replace_usable_local_file(self):
        path = app.get_provider_config_path(self.providers[0])
        content = subscription(["cached.example"])
        path.write_text(content, encoding="utf-8-sig")
        original_bytes = path.read_bytes()
        for invalid in ["proxies: []", "<html>Forbidden</html>", "dns: ["]:
            with self.subTest(invalid=invalid), patch.object(app, "download_provider_subscription", return_value=invalid):
                policy, info = app.load_provider_dns_policy(self.providers[0])
            self.assertIn("cached.example", policy)
            self.assertEqual(info["source"], "local")
            self.assertEqual(path.read_bytes(), original_bytes)

    def test_missing_or_invalid_local_file_reports_both_failures(self):
        path = app.get_provider_config_path(self.providers[0])
        with patch.object(app, "download_provider_subscription", side_effect=ValueError("HTTP 403")):
            with self.assertRaisesRegex(ValueError, "Airport A.yaml 不存在"):
                app.load_provider_dns_policy(self.providers[0])
            path.write_text("proxies: []", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "本地文件 Airport A.yaml 也无法使用"):
                app.load_provider_dns_policy(self.providers[0])

    def test_unsafe_airport_cache_names_cannot_overwrite_template_or_escape_config(self):
        original = app.TEMPLATE_PATH.read_bytes()
        for name in ["../outside", "Airport/Other", "Airport\\Other", "template", "TEMPLATE"]:
            with self.subTest(name=name), patch.object(app, "download_provider_subscription") as download:
                with self.assertRaises(ValueError):
                    app.load_provider_dns_policy({"name": name})
                download.assert_not_called()
        self.assertEqual(app.TEMPLATE_PATH.read_bytes(), original)

    def test_no_dns_selection_ignores_local_configs(self):
        path = app.get_provider_config_path(self.providers[0])
        path.write_text("invalid local file", encoding="utf-8")
        with patch.object(app, "load_provider_dns_policy") as loader:
            output, _ = app.apply_provider_dns_policy("unchanged", self.providers)
            loader.assert_not_called()
        self.assertEqual(output, "unchanged")
        self.assertEqual(path.read_text(encoding="utf-8"), "invalid local file")

    def test_residential_defaults_created_once_without_overwriting_edits(self):
        app.ensure_residential_filter_file()
        self.assertEqual(json.loads(app.RESIDENTIAL_FILTER_PATH.read_text(encoding="utf-8")), {"keywords": ["家宽"]})
        custom = {"keywords": ["住宅"]}
        app.RESIDENTIAL_FILTER_PATH.write_text(json.dumps(custom), encoding="utf-8")
        app.ensure_residential_filter_file()
        self.assertEqual(json.loads(app.RESIDENTIAL_FILTER_PATH.read_text(encoding="utf-8")), custom)

    def test_residential_keywords_reload_without_country_restrictions(self):
        default = re.compile(app.get_residential_node_filter())
        for node in ["SG 新加坡 家宽", "香港 家宽", "家宽", "未知地区 家宽"]:
            self.assertIsNotNone(default.search(node), node)
        self.assertIsNone(default.search("US 美国 Residential"))
        app.RESIDENTIAL_FILTER_PATH.write_text(json.dumps({"keywords": ["家寬", "Residential"]}), encoding="utf-8")
        current = re.compile(app.get_residential_node_filter())
        for node in ["US 美国 residential 01", "Residential JP 日本 02", "台湾 家寬", "新加坡 家寬",
                     "香港 家寬", "英国 Residential", "Residential", "未知地区 家寬"]:
            self.assertIsNotNone(current.search(node), node)
        for node in ["US 美国 普通线路", "台湾 家宽"]:
            self.assertIsNone(current.search(node), node)
        self.assertEqual(set(json.loads(app.RESIDENTIAL_FILTER_PATH.read_text(encoding="utf-8"))), {"keywords"})

    def test_residential_keywords_are_literal_and_yaml_quotes_round_trip(self):
        app.RESIDENTIAL_FILTER_PATH.write_text(json.dumps({"keywords": ["Home+", "Home's"]}), encoding="utf-8")
        provider = {**self.providers[0], "use_for_residential": True}
        rendered = app.generate_provider_residential_groups_yaml([provider])
        group = yaml.safe_load("proxy-groups:\n  " + rendered)["proxy-groups"][0]
        pattern = re.compile(group["filter"])
        self.assertIsNotNone(pattern.search("US Home+"))
        self.assertIsNotNone(pattern.search("Home's 台湾"))
        self.assertIsNone(pattern.search("US Homeeeee"))
        self.assertEqual(group["name"], "Airport A·家宽")
        self.assertEqual(group["type"], "select")

    def test_invalid_residential_config_reports_error_only_when_group_enabled(self):
        for value in ["{", "[]", '{"keywords": []}', '{"keywords": [true]}']:
            with self.subTest(value=value):
                app.RESIDENTIAL_FILTER_PATH.write_text(value, encoding="utf-8")
                with self.assertRaises(ValueError):
                    app.get_residential_node_filter()
                self.assertEqual(app.get_provider_residential_groups(self.providers), [])
        app.TEMPLATE_PATH.write_text(BASE_CONFIG.replace(
            "# ===== Generator-Only Sections", "  __PROVIDER_RESIDENTIAL_GROUPS__\n# ===== Generator-Only Sections"
        ), encoding="utf-8")
        self.providers[0]["use_for_residential"] = True
        self.save_providers()
        output = app.OPENCLASH_DIR / app.OPENCLASH_ALL_FILENAME
        output.write_text("previous full configuration", encoding="utf-8")
        result = app.generate_full_openclash_config()
        self.assertFalse(result["ok"])
        self.assertIn("residential_filter.json", result["error"])
        self.assertEqual(output.read_text(encoding="utf-8"), "previous full configuration")

    def test_country_defaults_created_once_and_keep_existing_edits(self):
        app.ensure_country_filter_file()
        self.assertEqual([name for name, _ in app.get_country_node_filters()],
                         ["美国", "新加坡", "台湾", "日本"])
        self.save_countries([{"name": "加拿大", "filter": r"(?i)(加拿大|\bCA\b)"}])
        original = app.COUNTRY_FILTER_PATH.read_bytes()
        app.ensure_country_filter_file()
        self.assertEqual(app.COUNTRY_FILTER_PATH.read_bytes(), original)
        self.assertEqual([name for name, _ in app.get_country_node_filters()], ["加拿大"])

    def test_country_selection_only_changes_ai_groups(self):
        self.use_country_template()
        self.providers = [
            {**self.providers[0], "use_for_ai": True, "use_for_residential": True},
            {"name": "Airport B", "url": "https://b.example/sub", "use_for_ai": True},
        ]
        self.save_providers()
        countries = [
            {"name": "加拿大", "enabled": True, "filter": r"(?i)(加拿大|\bCA\b)"},
            {"name": "美国", "enabled": False, "filter": r"(?i)(美国|\bUS\b)"},
            {"name": "新加坡", "enabled": True, "filter": r"(?i)(新加坡|\bSG\b)"},
        ]
        self.save_countries(countries)
        with patch.object(app, "get_country_node_filters", wraps=app.get_country_node_filters) as load:
            result = app.generate_full_openclash_config()
            load.assert_called_once_with()
        self.assertTrue(result["ok"], result)
        groups = self.read_generated()["proxy-groups"]
        by_name = {group["name"]: group for group in groups}
        country_names = [group["name"] for group in groups if "·" in group["name"] and "家宽" not in group["name"]]
        self.assertEqual(country_names, ["Airport A·加拿大", "Airport A·新加坡", "Airport B·加拿大", "Airport B·新加坡"])
        self.assertEqual(by_name["AI"]["proxies"], ["Airport A·家宽", *country_names, "DIRECT"])
        self.assertEqual(by_name["Airport A·加拿大"]["filter"], countries[0]["filter"])
        home = by_name["Airport A·家宽"]
        self.assertEqual(home["type"], "select")
        self.assertEqual(home["use"], ["Airport A"])
        self.assertNotIn("Airport B·家宽", by_name)
        pattern = re.compile(home["filter"])
        for node in ["ca 家宽", "家宽 加拿大", "SG 家宽", "家宽 新加坡", "US 家宽",
                     "日本 家宽", "家宽 香港", "家宽"]:
            self.assertIsNotNone(pattern.search(node), node)
        self.assertIsNone(pattern.search("CA 普通"))

        self.save_countries([{"name": "日本", "enabled": True, "filter": r"(?i)(日本|\bJP\b)"}])
        self.assertTrue(app.generate_full_openclash_config()["ok"])
        updated = {group["name"]: group for group in self.read_generated()["proxy-groups"]}
        self.assertEqual(updated["AI"]["proxies"], ["Airport A·家宽", "Airport A·日本", "Airport B·日本", "DIRECT"])
        self.assertEqual(updated["Airport A·家宽"]["filter"], home["filter"])
        self.assertIsNotNone(re.search(updated["Airport A·家宽"]["filter"], "CA 家宽"))
        self.assertIsNotNone(re.search(updated["Airport A·家宽"]["filter"], "JP 家宽"))

    def test_empty_or_disabled_countries_keep_residential_groups_and_references(self):
        self.use_country_template()
        self.providers[0].update(use_for_ai=True, use_for_residential=True)
        self.save_providers()
        for countries in [[], [{"name": "美国", "enabled": False, "filter": "US"}]]:
            with self.subTest(countries=countries):
                self.save_countries(countries)
                result = app.generate_full_openclash_config()
                self.assertTrue(result["ok"], result)
                groups = self.read_generated()["proxy-groups"]
                self.assertEqual([group["name"] for group in groups], ["SELECTOR", "Airport A", "Airport A·家宽", "AI"])
                self.assertEqual(groups[-1]["proxies"], ["Airport A·家宽", "DIRECT"])
                self.assertIsNotNone(re.search(groups[2]["filter"], "US 家宽"))

    def test_country_yaml_quotes_and_flags_round_trip(self):
        self.save_countries([{"name": "自定义", "filter": r"(?i)(US|John's)"}])
        rendered = app.generate_provider_country_groups_yaml(self.providers, app.DEFAULT_URL_TEST_CONFIG)
        group = yaml.safe_load("proxy-groups:\n  " + rendered)["proxy-groups"][0]
        self.assertEqual(group["filter"], r"(?i)(US|John's)")
        pattern = re.compile(group["filter"])
        self.assertIsNotNone(pattern.search("john's 普通线路"))
        self.assertIsNotNone(pattern.search("普通线路 us"))

    def test_ai_country_case_rules_do_not_limit_residential_keywords(self):
        self.save_countries([{"name": "美国", "filter": r"\bUS\b"}])
        app.RESIDENTIAL_FILTER_PATH.write_text(json.dumps({"keywords": ["Home"]}), encoding="utf-8")
        ai = re.compile(app.get_provider_country_groups(self.providers)[0][2])
        home = re.compile(app.get_residential_node_filter())
        for node in ["US home", "HOME US"]:
            self.assertIsNotNone(ai.search(node))
            self.assertIsNotNone(home.search(node))
        for node in ["us home", "HOME us"]:
            self.assertIsNone(ai.search(node))
            self.assertIsNotNone(home.search(node))

    def test_residential_generation_ignores_country_file_when_ai_disabled(self):
        self.use_country_template()
        self.providers[0]["use_for_residential"] = True
        self.save_providers()
        for content in [None, "invalid", '{"countries": []}',
                        '{"countries": [{"name": "美国", "filter": "["}]}']:
            with self.subTest(content=content):
                if content is None:
                    app.COUNTRY_FILTER_PATH.unlink(missing_ok=True)
                else:
                    app.COUNTRY_FILTER_PATH.write_text(content, encoding="utf-8")
                with patch.object(app, "get_country_node_filters", wraps=app.get_country_node_filters) as load:
                    result = app.generate_full_openclash_config()
                    self.assertTrue(result["ok"], result)
                    load.assert_not_called()
                groups = {group["name"]: group for group in self.read_generated()["proxy-groups"]}
                self.assertEqual(groups["AI"]["proxies"], ["Airport A·家宽", "DIRECT"])
                self.assertEqual(groups["Airport A·家宽"]["use"], ["Airport A"])
                self.assertIsNotNone(re.search(groups["Airport A·家宽"]["filter"], "香港 家宽"))

    def test_invalid_country_configs_fail_without_overwriting_existing_output(self):
        self.use_country_template()
        self.providers[0].update(use_for_ai=True, use_for_residential=True)
        self.save_providers()
        output = app.OPENCLASH_DIR / app.OPENCLASH_ALL_FILENAME
        invalid = ["{", "[]", '{"countries": {}}']
        invalid += [json.dumps({"countries": countries}) for countries in [
            [True], [{"name": "", "filter": "US"}], [{"name": "美国:节点", "filter": "US"}],
            [{"name": "美国", "filter": "US"}, {"name": "美国", "filter": "USA"}],
            [{"name": "美国", "enabled": "true", "filter": "US"}],
            [{"name": "美国", "filter": "["}], [{"name": "美国", "filter": "US\nSG"}],
        ]]
        for value in invalid:
            with self.subTest(value=value):
                app.COUNTRY_FILTER_PATH.write_text(value, encoding="utf-8")
                output.write_text("previous full configuration", encoding="utf-8")
                result = app.generate_full_openclash_config()
                self.assertFalse(result["ok"])
                self.assertIn("country_filter.json", result["error"])
                self.assertEqual(output.read_text(encoding="utf-8"), "previous full configuration")

    def test_invalid_country_file_ignored_when_ai_and_residential_are_disabled(self):
        self.use_country_template()
        app.COUNTRY_FILTER_PATH.write_text("invalid", encoding="utf-8")
        with patch.object(app, "get_country_node_filters") as load:
            self.assertTrue(app.generate_full_openclash_config()["ok"])
            load.assert_not_called()
        self.assertEqual(app.get_provider_country_groups([]), [])
        self.assertEqual(app.get_provider_residential_groups(self.providers), [])


if __name__ == "__main__":
    unittest.main()
