from pathlib import Path
import json
import tempfile
import unittest
from unittest.mock import patch

import yaml

import app


PREAMBLE = """dns:
  enable: true
  nameserver: [https://resolver.example/dns-query]
proxy-groups:
  - name: Proxy
    type: select
    proxies: [DIRECT]
"""
MARKER = "# ===== Generator-Only Sections =====\n"


class TemplateParsingTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        config = root / "config"
        config.mkdir()
        (config / "clash").mkdir()
        rules = root / "rules"
        rules.mkdir()
        output = root / "output"
        output.mkdir()
        paths = {
            "BASE_DIR": root,
            "CONFIG_PATH": config / "config.json",
            "ORDER_PATH": config / "order.json",
            "TEMPLATE_PATH": config / "clash" / "openclash_template.yaml",
            "SUBSCRIBE_PATH": config / "subscribe.json",
            "PORTS_PATH": config / "ports.json",
            "RULES_DIR": rules,
            "OPENCLASH_DIR": output,
        }
        for name, path in paths.items():
            patcher = patch.object(app, name, path)
            patcher.start()
            self.addCleanup(patcher.stop)
        app.CONFIG_PATH.write_text("{}", encoding="utf-8")
        app.SUBSCRIBE_PATH.write_text('{"providers": []}', encoding="utf-8")
        (rules / "Direct.txt").write_text("domain:example.com\n", encoding="utf-8")

    def write_template(self, sections, preamble=PREAMBLE):
        app.TEMPLATE_PATH.write_text(preamble + MARKER + sections, encoding="utf-8")

    def test_inline_comments_removed_and_quoted_characters_preserved(self):
        self.write_template("""rule_mapping: # routing categories
  "Direct": DIRECT # fixed route
  AI: 'AI #1: preferred' # quoted hash and colon
  Media: "Stream's group" # apostrophe inside double quotes
custom_rules: # manual rules
  - 'DOMAIN,custom.example,AI #1: preferred' # rule comment
  - "MATCH,DIRECT" # final route
""")
        parsed = app.read_template()
        self.assertEqual(parsed["rule_mapping"], {
            "Direct": "DIRECT", "AI": "AI #1: preferred", "Media": "Stream's group",
        })
        self.assertEqual(parsed["custom_rules"], [
            "DOMAIN,custom.example,AI #1: preferred", "MATCH,DIRECT",
        ])

    def test_complete_generation_uses_clean_targets_and_custom_rules(self):
        self.write_template("""rule_mapping:
  "Direct": DIRECT # fixed route
custom_rules:
  - 'DOMAIN,custom.example,Proxy' # manual route
  - 'MATCH,DIRECT' # final route
""")
        result = app.generate_all_openclash_rules()
        self.assertTrue(result["ok"], result)
        output = app.OPENCLASH_DIR / app.OPENCLASH_ALL_FILENAME
        generated = yaml.safe_load(output.read_text(encoding="utf-8"))
        self.assertEqual(generated["rules"], [
            "DOMAIN,custom.example,Proxy", "DOMAIN-SUFFIX,example.com,DIRECT", "MATCH,DIRECT",
        ])

    def test_preamble_with_placeholders_is_preserved_without_yaml_parsing(self):
        preamble = "proxy-groups:\n  __PROVIDER_GROUPS__\n"
        self.write_template("rule_mapping: {Direct: DIRECT}\ncustom_rules: []\n", preamble)
        self.assertEqual(app.read_template()["preamble"], preamble.rstrip())
        app.TEMPLATE_PATH.write_text(preamble, encoding="utf-8")
        self.assertEqual(app.read_template(), {
            "preamble": preamble, "rule_mapping": {}, "custom_rules": [],
        })

    def test_empty_or_omitted_sections_use_empty_defaults(self):
        cases = [
            ("# no sections\n", {}, []),
            ("rule_mapping: {}\ncustom_rules: []\n", {}, []),
            ("rule_mapping:\ncustom_rules:\n", {}, []),
            ("rule_mapping: {Direct: DIRECT}\n", {"Direct": "DIRECT"}, []),
            ("custom_rules: ['MATCH,DIRECT']\n", {}, ["MATCH,DIRECT"]),
        ]
        for sections, mapping, rules in cases:
            with self.subTest(sections=sections):
                self.write_template(sections)
                parsed = app.read_template()
                self.assertEqual(parsed["rule_mapping"], mapping)
                self.assertEqual(parsed["custom_rules"], rules)

    def test_invalid_generator_field_types_are_rejected(self):
        for sections in ["- item\n", "scalar\n", "rule_mapping: []\n",
                         "rule_mapping: {Direct: null}\n", "rule_mapping: {1: DIRECT}\n",
                         "custom_rules: MATCH,DIRECT\n", "custom_rules: {}\n",
                         "custom_rules: [123]\n"]:
            with self.subTest(sections=sections):
                self.write_template(sections)
                with self.assertRaises(ValueError):
                    app.read_template()

    def test_invalid_yaml_preserves_previous_full_configuration(self):
        self.write_template("rule_mapping:\n  Direct: [unterminated\n")
        output = app.OPENCLASH_DIR / app.OPENCLASH_ALL_FILENAME
        output.write_text("previous full configuration", encoding="utf-8")
        result = app.generate_all_openclash_rules()
        self.assertFalse(result["ok"])
        self.assertIn("YAML", result["full_config"]["error"])
        self.assertEqual(output.read_text(encoding="utf-8"), "previous full configuration")

    def test_special_targets_round_trip_in_complete_rules(self):
        for target in ["AI #1: preferred", "AI: preferred", "中文's 组", r"AI\primary"]:
            with self.subTest(target=target):
                preamble = yaml.safe_dump({"proxy-groups": [
                    {"name": target, "type": "select", "proxies": ["DIRECT"]},
                ]}, allow_unicode=True, sort_keys=False)
                manual = f"DOMAIN,manual.example,{target}"
                match = f"MATCH,{target}"
                self.write_template(yaml.safe_dump({"rule_mapping": {"Direct": target},
                                                    "custom_rules": [manual, match]}, allow_unicode=True), preamble)
                result = app.generate_all_openclash_rules()
                self.assertTrue(result["ok"], result)
                generated = yaml.safe_load((app.OPENCLASH_DIR / app.OPENCLASH_ALL_FILENAME).read_text(encoding="utf-8"))
                self.assertEqual(generated["rules"], [manual, f"DOMAIN-SUFFIX,example.com,{target}", match])

    def test_invalid_preamble_or_unexpanded_markers_preserve_output_without_dns(self):
        for preamble in ["proxy-groups: [unterminated\n",
                         "proxy-groups:\n  - name: Proxy\n    type: select\n    use:\n      __PROVIDER_NODES__\n",
                         "- scalar root\n"]:
            with self.subTest(preamble=preamble):
                self.write_template("rule_mapping: {Direct: DIRECT}\ncustom_rules: ['MATCH,DIRECT']\n", preamble)
                output = app.OPENCLASH_DIR / app.OPENCLASH_ALL_FILENAME
                output.write_text("previous full configuration", encoding="utf-8")
                result = app.generate_all_openclash_rules()
                self.assertFalse(result["ok"])
                self.assertIsNone(result["combined_output"])
                self.assertEqual(output.read_text(encoding="utf-8"), "previous full configuration")

    def test_valid_yaml_with_mapping_instead_of_rule_string_is_rejected(self):
        content = "rules:\n  - DOMAIN,example.com,AI: preferred\n"
        self.assertIsInstance(yaml.safe_load(content)["rules"][0], dict)
        with self.assertRaisesRegex(ValueError, "rules"):
            app.validate_generated_openclash_config(content)

    def test_unknown_rule_targets_preserve_previous_full_configuration(self):
        cases = [
            {"rule_mapping": {"Direct": "MissingGroup"}, "custom_rules": []},
            {"rule_mapping": {"Direct": "DIRECT"},
             "custom_rules": ["DOMAIN,custom.example,MissingGroup"]},
            {"rule_mapping": {"Direct": "DIRECT"}, "custom_rules": ["MATCH,MissingGroup"]},
        ]
        output = app.OPENCLASH_DIR / app.OPENCLASH_ALL_FILENAME
        for sections in cases:
            with self.subTest(sections=sections):
                self.write_template(yaml.safe_dump(sections))
                output.write_text("previous full configuration", encoding="utf-8")
                result = app.generate_all_openclash_rules()
                self.assertFalse(result["ok"])
                self.assertIn("MissingGroup", result["full_config"]["error"])
                self.assertIsNone(result["combined_output"])
                self.assertEqual(output.read_text(encoding="utf-8"), "previous full configuration")

    def test_duplicate_generated_airport_group_preserves_previous_full_configuration(self):
        app.SUBSCRIBE_PATH.write_text(json.dumps({"providers": [
            {"name": "Proxy", "url": "https://example.test/sub", "use_for_ai": False},
        ]}), encoding="utf-8")
        self.write_template("rule_mapping: {Direct: DIRECT}\ncustom_rules: ['MATCH,DIRECT']\n",
                            PREAMBLE + "  __PROVIDER_GROUPS__\n")
        output = app.OPENCLASH_DIR / app.OPENCLASH_ALL_FILENAME
        output.write_text("previous full configuration", encoding="utf-8")
        result = app.generate_all_openclash_rules()
        self.assertFalse(result["ok"])
        self.assertIn("Proxy", result["full_config"]["error"])
        self.assertIsNone(result["combined_output"])
        self.assertEqual(output.read_text(encoding="utf-8"), "previous full configuration")

    def test_duplicate_groups_nodes_and_builtin_names_are_rejected(self):
        group = {"name": "Proxy", "type": "select", "proxies": ["DIRECT"]}
        node = {"name": "Proxy", "type": "direct"}
        cases = [
            {"proxy-groups": [group, group]},
            {"proxy-groups": [group], "proxies": [node]},
            {"proxies": [node, node]},
            *({"proxy-groups": [{**group, "name": name}]} for name in
              ["DIRECT", "REJECT", "REJECT-DROP", "COMPATIBLE", "PASS", "PASS-RULE"]),
        ]
        for config in cases:
            with self.subTest(config=config):
                with self.assertRaisesRegex(ValueError, "重复"):
                    app.validate_generated_openclash_config(yaml.safe_dump(config))

    def test_invalid_group_sources_and_cycles_preserve_previous_output(self):
        output = app.OPENCLASH_DIR / app.OPENCLASH_ALL_FILENAME
        output.write_text("previous", encoding="utf-8")
        for fields, error in [
            ("proxies: [Removed]", "Removed"),
            ("use: [MissingProvider]", "MissingProvider"),
            ("proxies: []", "没有候选项"),
            ("proxies: null", "没有候选项"),
            ("proxies: DIRECT", "数组"),
            ("use: [null]", "数组"),
            ("proxies: [Proxy]", "循环引用"),
            ("proxies: [Other]\n  - {name: Other, type: select, proxies: [Proxy]}", "循环引用"),
        ]:
            with self.subTest(fields=fields):
                self.write_template("rule_mapping: {Direct: Proxy}\n",
                                    PREAMBLE.replace("proxies: [DIRECT]", fields))
                result = app.generate_all_openclash_rules()
                self.assertEqual(result["status"], "failed")
                self.assertIn(error, result["full_config"]["error"])
                self.assertEqual(output.read_text(encoding="utf-8"), "previous")

    def test_group_sources_allow_forward_references_and_dynamic_selection(self):
        config = {
            "proxy-providers": {"Airport": {"type": "file", "path": "airport.yaml"}},
            "proxies": [{"name": "Local", "type": "direct"}],
            "proxy-groups": [
                {"name": "First", "type": "select", "proxies": ["Next", "Local", "DIRECT"]},
                {"name": "Next", "type": "select", "use": ["Airport"]},
                *({"name": key, "type": "select", key: True}
                  for key in ("include-all", "include-all-providers", "include-all-proxies")),
            ],
        }
        app.validate_generated_openclash_config(yaml.safe_dump(config))

    def test_rule_reference_validation_accepts_builtins_nodes_and_complex_payloads(self):
        config = {
            "proxies": [{"name": "LocalProxy", "type": "direct"}],
            "proxy-groups": [{"name": "Proxy", "type": "select", "proxies": ["LocalProxy"]}],
            "rules": [
                "DOMAIN,example.com,LocalProxy",
                "IP-CIDR,198.51.100.0/24,Proxy,no-resolve",
                "IP-ASN,399358,Proxy,src,no-resolve",
                "AND,((DOMAIN,example.com),(NETWORK,UDP)),Proxy",
                "OR,((DOMAIN,example.com),(NETWORK,UDP)),Proxy",
                "NOT,((NETWORK,UDP)),Proxy",
                r"DOMAIN-REGEX,^test{1,3}\.example$,Proxy",
                r"PROCESS-NAME-REGEX,^client{1,3}\.exe$,Proxy",
                r"PROCESS-PATH-REGEX,^/opt/client{1,3}$,Proxy",
                " domain , example.com , Proxy ",
                *[f"MATCH,{name}" for name in
                  ["DIRECT", "REJECT", "REJECT-DROP", "COMPATIBLE", "PASS", "PASS-RULE", "GLOBAL"]],
            ],
        }
        app.validate_generated_openclash_config(yaml.safe_dump(config))
        for rule in ["IP-CIDR,198.51.100.0/24,MissingGroup,no-resolve",
                     "AND,((DOMAIN,example.com),(NETWORK,UDP)),MissingGroup",
                     r"DOMAIN-REGEX,^test{1,3}\.example$,MissingGroup"]:
            with self.subTest(rule=rule):
                config["rules"] = [rule]
                with self.assertRaisesRegex(ValueError, "MissingGroup"):
                    app.validate_generated_openclash_config(yaml.safe_dump(config))

    def test_sub_rule_targets_use_the_sub_rule_namespace(self):
        config = {"sub-rules": {"AI": ["MATCH,DIRECT"]},
                  "rules": ["SUB-RULE,(NETWORK,TCP),AI", "MATCH,GLOBAL"]}
        app.validate_generated_openclash_config(yaml.safe_dump(config))
        config["rules"][0] = "SUB-RULE,(NETWORK,TCP),MissingSubRule"
        with self.assertRaisesRegex(ValueError, "MissingSubRule"):
            app.validate_generated_openclash_config(yaml.safe_dump(config))
        config["rules"][0] = "SUB-RULE,(NETWORK,TCP),AI"
        config["sub-rules"]["AI"] = ["MATCH,MissingGroup"]
        with self.assertRaisesRegex(ValueError, "MissingGroup"):
            app.validate_generated_openclash_config(yaml.safe_dump(config))

    def test_invalid_subscription_file_preserves_existing_output(self):
        self.write_template("rule_mapping: {Direct: DIRECT}\ncustom_rules: ['MATCH,DIRECT']\n")
        invalid = [b"{", b"\xff", b"[]", b'{"providers": {}}',
                   b'{"providers": [{"name":"Airport","url":"https://example.test/sub","use_for_dns":"false"}]}']
        for content in invalid:
            with self.subTest(content=content):
                app.SUBSCRIBE_PATH.write_bytes(content)
                output = app.OPENCLASH_DIR / app.OPENCLASH_ALL_FILENAME
                output.write_text("previous full configuration", encoding="utf-8")
                result = app.generate_all_openclash_rules()
                self.assertFalse(result["ok"])
                self.assertIn("subscribe.json", result["full_config"]["error"])
                self.assertEqual(output.read_text(encoding="utf-8"), "previous full configuration")

    def test_unreadable_subscription_reports_error_and_preserves_output(self):
        self.write_template("rule_mapping: {Direct: DIRECT}\ncustom_rules: []\n")
        output = app.OPENCLASH_DIR / app.OPENCLASH_ALL_FILENAME
        output.write_text("previous full configuration", encoding="utf-8")
        original_read = Path.read_text

        def read(path, *args, **kwargs):
            if path == app.SUBSCRIBE_PATH:
                raise PermissionError("Access denied")
            return original_read(path, *args, **kwargs)

        with patch.object(Path, "read_text", read):
            result = app.generate_all_openclash_rules()
        self.assertFalse(result["ok"])
        self.assertIn("subscribe.json", result["full_config"]["error"])
        self.assertEqual(output.read_text(encoding="utf-8"), "previous full configuration")

    def test_missing_subscription_keeps_empty_default_and_legacy_ua_is_preserved(self):
        app.SUBSCRIBE_PATH.unlink()
        self.assertEqual(app.load_subscribe_config(), ([], None))
        app.SUBSCRIBE_PATH.write_text(json.dumps({"providers": [], "default_user_agent": "Legacy-UA"}), encoding="utf-8-sig")
        self.assertEqual(app.load_subscribe_config(), ([], "Legacy-UA"))

    def test_generated_provider_strings_round_trip(self):
        ua = 'Client "Desktop"\\Build'
        provider = {"name": "false", "url": "https://example.test/sub", "use_for_ai": False,
                    "override": {"udp": True, "additional-prefix": 'Home "ISP"'}}
        app.SUBSCRIBE_PATH.write_text(json.dumps({"providers": [provider], "user_agent": ua}), encoding="utf-8")
        self.write_template("rule_mapping: {Direct: DIRECT}\ncustom_rules: ['MATCH,DIRECT']\n",
                            "__PROXY_PROVIDERS__\nproxy-groups:\n  __PROVIDER_GROUPS__\n"
                            "  - name: SELECTOR\n    type: select\n    use:\n      __PROVIDER_NODES__\n")
        result = app.generate_all_openclash_rules()
        self.assertTrue(result["ok"], result)
        generated = yaml.safe_load((app.OPENCLASH_DIR / app.OPENCLASH_ALL_FILENAME).read_text(encoding="utf-8"))
        self.assertEqual(generated["proxy-providers"]["false"]["header"]["User-Agent"], [ua])
        self.assertEqual(generated["proxy-providers"]["false"]["override"], provider["override"])
        self.assertEqual([group["name"] for group in generated["proxy-groups"]], ["false", "SELECTOR"])
        self.assertEqual(generated["proxy-groups"][1]["use"], ["false"])

    def test_rule_order_written_only_when_it_changes(self):
        app.list_rules()
        original = app.ORDER_PATH.read_bytes()
        stat = app.ORDER_PATH.stat()
        with patch.object(app, "write_text_file_atomic", wraps=app.write_text_file_atomic) as write:
            app.list_rules()
            app.list_rules()
            app.save_rule_order(["Direct.txt"])
            write.assert_not_called()
        self.assertEqual(app.ORDER_PATH.read_bytes(), original)
        self.assertEqual(app.ORDER_PATH.stat().st_mtime_ns, stat.st_mtime_ns)
        (app.RULES_DIR / "AI.txt").write_text("keyword:openai\n", encoding="utf-8")
        with patch.object(app, "write_text_file_atomic", wraps=app.write_text_file_atomic) as write:
            app.list_rules()
            app.list_rules()
            self.assertEqual(write.call_count, 1)
        self.assertEqual(app.read_rule_order(), ["Direct.txt", "AI.txt"])
        with patch.object(app, "write_text_file_atomic", wraps=app.write_text_file_atomic) as write:
            app.update_rule_order(["AI.txt", "Direct.txt"])
            app.list_rules()
            self.assertEqual(write.call_count, 1)
        self.assertEqual(app.read_rule_order(), ["AI.txt", "Direct.txt"])

    def test_unchanged_legacy_or_compact_order_is_not_rewritten(self):
        for content in ['["Direct.txt"]', "# rule order\nDirect.txt\n"]:
            with self.subTest(content=content):
                app.ORDER_PATH.write_text(content, encoding="utf-8")
                with patch.object(app, "write_text_file_atomic") as write:
                    app.list_rules()
                    write.assert_not_called()
                self.assertEqual(app.ORDER_PATH.read_text(encoding="utf-8"), content)

    def test_batch_reuses_one_snapshot_and_one_conversion_per_merged_rule_set(self):
        self.write_template("rule_mapping: {AI: Proxy, Direct: DIRECT}\ncustom_rules: ['DST-PORT,53,DIRECT', 'MATCH,DIRECT']\n",
                            PREAMBLE + "  - name: Direct\n    type: select\n    proxies: [DIRECT]\n")
        (app.RULES_DIR / "DirectIP.txt").write_text("198.51.100.0/24\ngeoip:cn\n", encoding="utf-8")
        (app.RULES_DIR / "AI.txt").write_text("keyword:openai\n", encoding="utf-8")
        (app.RULES_DIR / "AIIP.txt").write_text("ipasn:AS399358\n2001:db8::/32\n", encoding="utf-8")
        app.PORTS_PATH.write_text('{"direct_ports": ["5000-5010"]}', encoding="utf-8")
        reads = {}
        original_read = Path.read_text

        def read(path, *args, **kwargs):
            if path.parent == app.RULES_DIR:
                reads[path.name] = reads.get(path.name, 0) + 1
            return original_read(path, *args, **kwargs)

        with patch.object(Path, "read_text", read), \
             patch.object(app, "list_rules", wraps=app.list_rules) as listing, \
             patch.object(app, "convert_to_openclash_yaml", wraps=app.convert_to_openclash_yaml) as convert:
            result = app.generate_all_openclash_rules()
        self.assertTrue(result["ok"], result)
        listing.assert_called_once_with()
        self.assertEqual(convert.call_count, 2)
        self.assertEqual(reads, {"Direct.txt": 1, "DirectIP.txt": 1, "AI.txt": 1, "AIIP.txt": 1})
        generated = yaml.safe_load((app.OPENCLASH_DIR / app.OPENCLASH_ALL_FILENAME).read_text(encoding="utf-8"))
        self.assertEqual(generated["rules"], [
            "DST-PORT,53,DIRECT", "DST-PORT,5000-5010,DIRECT", "DOMAIN-KEYWORD,openai,Proxy",
            "IP-ASN,399358,Proxy", "IP-CIDR6,2001:db8::/32,Proxy,no-resolve",
            "DOMAIN-SUFFIX,example.com,DIRECT", "IP-CIDR,198.51.100.0/24,DIRECT,no-resolve",
            "GEOIP,CN,DIRECT,no-resolve", "MATCH,DIRECT",
        ])
        merged = {item["rule"]["name"]: item.get("merged_into") for item in result["results"]}
        self.assertEqual(merged["AIIP"], "AI")
        self.assertEqual(merged["DirectIP"], "Direct")

    def test_rule_changes_after_conversion_do_not_change_the_current_output(self):
        self.write_template("rule_mapping: {Direct: DIRECT}\ncustom_rules: ['MATCH,DIRECT']\n")
        ip_path = app.RULES_DIR / "DirectIP.txt"
        ip_path.write_text("198.51.100.0/24\n", encoding="utf-8")
        original_convert = app.convert_to_openclash_yaml

        def convert(lines, *args, **kwargs):
            converted = original_convert(lines, *args, **kwargs)
            (app.RULES_DIR / "Direct.txt").write_text("ipasn:ASinvalid\n", encoding="utf-8")
            ip_path.write_text("203.0.113.0/24\n", encoding="utf-8")
            (app.RULES_DIR / "Later.txt").write_text("keyword:later\n", encoding="utf-8")
            return converted

        with patch.object(app, "convert_to_openclash_yaml", side_effect=convert) as converter:
            result = app.generate_all_openclash_rules()
        self.assertTrue(result["ok"], result)
        self.assertEqual(converter.call_count, 1)
        self.assertEqual(result["total"], 2)
        generated = yaml.safe_load((app.OPENCLASH_DIR / app.OPENCLASH_ALL_FILENAME).read_text(encoding="utf-8"))
        self.assertEqual(generated["rules"], ["DOMAIN-SUFFIX,example.com,DIRECT",
                                             "IP-CIDR,198.51.100.0/24,DIRECT,no-resolve", "MATCH,DIRECT"])

    def test_standalone_complete_generation_uses_snapshot_without_reloading_files(self):
        self.write_template("rule_mapping: {Direct: DIRECT}\ncustom_rules: ['MATCH,DIRECT']\n")
        (app.RULES_DIR / "DirectIP.txt").write_text("198.51.100.0/24\n", encoding="utf-8")
        with patch.object(app, "list_rules", wraps=app.list_rules) as listing, \
             patch.object(app, "load_rule_lines_with_merged_ip") as reload:
            result = app.generate_full_openclash_config()
        self.assertTrue(result["ok"], result)
        listing.assert_called_once_with()
        reload.assert_not_called()
        generated = yaml.safe_load((app.OPENCLASH_DIR / app.OPENCLASH_ALL_FILENAME).read_text(encoding="utf-8"))
        self.assertIn("IP-CIDR,198.51.100.0/24,DIRECT,no-resolve", generated["rules"])

    def test_rule_only_fallback_preserves_targets_without_a_template(self):
        app.TEMPLATE_PATH.unlink(missing_ok=True)
        (app.RULES_DIR / "DirectIP.txt").write_text("198.51.100.0/24\n", encoding="utf-8")
        with patch.object(app, "convert_to_openclash_yaml", wraps=app.convert_to_openclash_yaml) as convert:
            result = app.generate_all_openclash_rules()
        self.assertTrue(result["ok"], result)
        self.assertEqual(convert.call_count, 1)
        generated = yaml.safe_load((app.OPENCLASH_DIR / app.OPENCLASH_ALL_FILENAME).read_text(encoding="utf-8"))
        self.assertEqual(generated["payload"], ["DOMAIN-SUFFIX,example.com,Direct",
                                               "IP-CIDR,198.51.100.0/24,Direct,no-resolve"])

    def test_legacy_template_path_fallback_still_works(self):
        app.TEMPLATE_PATH.unlink(missing_ok=True)
        legacy = app.CONFIG_PATH.parent / "template.yaml"
        legacy.write_text(
            PREAMBLE + MARKER + "rule_mapping:\n  Direct: DIRECT\ncustom_rules:\n  - 'MATCH,DIRECT'\n",
            encoding="utf-8",
        )
        result = app.generate_all_openclash_rules()
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["full_config"]["ok"], result["full_config"])
        generated = yaml.safe_load((app.OPENCLASH_DIR / app.OPENCLASH_ALL_FILENAME).read_text(encoding="utf-8"))
        self.assertEqual(generated["rules"], ["DOMAIN-SUFFIX,example.com,DIRECT", "MATCH,DIRECT"])

    def test_ports_config_validates_entries_and_uses_mapped_direct_target(self):
        self.write_template("rule_mapping: {Direct: Proxy}\ncustom_rules: ['MATCH,DIRECT']\n")
        app.PORTS_PATH.write_text('{"direct_ports": [22223, "6881-6889", "80/443"]}', encoding="utf-8")
        result = app.generate_full_openclash_config()
        self.assertTrue(result["ok"], result)
        output = app.OPENCLASH_DIR / app.OPENCLASH_ALL_FILENAME
        generated = yaml.safe_load(output.read_text(encoding="utf-8"))
        self.assertEqual(generated["rules"], [
            "DST-PORT,22223,Proxy",
            "DST-PORT,6881-6889,Proxy",
            "DST-PORT,80/443,Proxy",
            "DOMAIN-SUFFIX,example.com,Proxy",
            "MATCH,DIRECT",
        ])
        previous = output.read_text(encoding="utf-8")
        for bad_ports in ('{bad json', '{"direct_ports": [true]}', '{"direct_ports": [70000]}', '{"direct_ports": ["9000-8000"]}'):
            app.PORTS_PATH.write_text(bad_ports, encoding="utf-8")
            failed = app.generate_full_openclash_config()
            self.assertFalse(failed["ok"])
            self.assertEqual(output.read_text(encoding="utf-8"), previous)

    def test_port_edits_update_source_rules_only_in_openclash(self):
        self.write_template("rule_mapping: {Direct: DIRECT}\ncustom_rules: ['DST-PORT,53,DIRECT', 'MATCH,DIRECT']\n")
        app.get_clashmihomo_template_path().write_bytes(app.TEMPLATE_PATH.read_bytes())
        for ports, source in [([41644, 51413], ["30000-30999"]), ([], [51413]), (["6881-6889"], []), ([], [])]:
            with self.subTest(ports=ports, source=source):
                app.save_ports_config({"direct_ports": ports, "source_ports": source})
                result = app.generate_full_openclash_config()
                self.assertTrue(result["ok"], result)
                openclash = app.OPENCLASH_DIR / app.OPENCLASH_ALL_FILENAME
                for output in (openclash, app.get_clashmihomo_output_path()):
                    rules = yaml.safe_load(output.read_text(encoding="utf-8"))["rules"]
                    expected = ["DST-PORT,53,DIRECT"]
                    if output == openclash:
                        expected.extend(f"SRC-PORT,{p},DIRECT" for p in source)
                    expected.extend(f"DST-PORT,{p},DIRECT" for p in ports)
                    self.assertEqual(rules, expected + ["DOMAIN-SUFFIX,example.com,DIRECT", "MATCH,DIRECT"])

    def test_standalone_full_config_fails_instead_of_dropping_invalid_rule_file(self):
        self.write_template("rule_mapping: {Direct: DIRECT}\ncustom_rules: ['MATCH,DIRECT']\n")
        (app.RULES_DIR / "Direct.txt").write_text("ipasn:invalid\n", encoding="utf-8")
        output = app.OPENCLASH_DIR / app.OPENCLASH_ALL_FILENAME
        output.write_text("previous full config", encoding="utf-8")
        result = app.generate_full_openclash_config()
        self.assertFalse(result["ok"])
        self.assertEqual(output.read_text(encoding="utf-8"), "previous full config")

    def test_generate_all_rules_isolates_missing_remote_geo_rule(self):
        rules_dat = app.BASE_DIR / "rules-dat"
        (rules_dat / "geosite").mkdir(parents=True)
        (rules_dat / "geoip").mkdir(parents=True)
        srs_dir = app.BASE_DIR / "rule-set" / "srs"
        srs_dir.mkdir(parents=True)
        (app.RULES_DIR / "Broken.txt").write_text("geosite:nonexistent\n", encoding="utf-8")
        fake_remote = {"ok": False, "results": {"geosite": {"ok": False}, "geoip": {"ok": True}}}
        with patch.object(app, "RULES_DAT_DIR", rules_dat), \
             patch.object(app, "RULE_SET_DIR", srs_dir.parent), \
             patch.object(app, "SRS_DIR", srs_dir), \
             patch.object(app, "ensure_required_geo_rules", return_value=fake_remote), \
             patch.object(app, "compile_singbox_json_to_srs", return_value={"content": b"SRS-DATA", "returncode": 0}):
            result = app.generate_all_rules()
        self.assertFalse(result["ok"])
        self.assertEqual(result["success_count"], 1)
        self.assertEqual(result["failure_count"], 1)
        self.assertTrue((srs_dir / "Direct.srs").is_file())
        self.assertFalse((srs_dir / "Broken.srs").exists())

    def test_cron_content_escapes_percent_and_quotes_and_safe_sync_recovers(self):
        cron_file = app.BASE_DIR / "cron-test"
        env = {
            "GEOSITE_URL": 'https://example.com/geo%20site?q="1"',
            "PYTHON_BIN": "/opt/py bin/python3",
        }
        with patch.dict("os.environ", env, clear=False), \
             patch.object(app, "BASE_DIR", Path("/srv/app%dir")):
            content = app.build_cron_content({"auto_update_enabled": True, "auto_update_cron": "5 4 * * *"})
        self.assertIn("""GEOSITE_URL='https://example.com/geo%20site?q="1"'""", content)
        self.assertIn(r"/srv/app\%dir", content)
        self.assertIn("'/opt/py bin/python3'", content)

        app.CONFIG_PATH.write_text('{"auto_update_enabled": true, "auto_update_cron": "bad cron"}', encoding="utf-8")
        with patch.object(app, "CRON_FILE", cron_file), patch.object(Path, "chmod"):
            synced = app.sync_cron_file_safe(force=True)
        self.assertEqual(synced, str(cron_file))
        self.assertIn("disabled", cron_file.read_text(encoding="utf-8"))


    def test_country_specific_provider_nodes_placeholder(self):
        country_filter = app.CONFIG_PATH.parent / "country_filter.json"
        country_filter.write_text(json.dumps({"countries": [
            {"name": "美国", "enabled": True, "filter": "(?i)US"},
            {"name": "台湾", "enabled": True, "filter": "(?i)TW"},
        ]}, ensure_ascii=False), encoding="utf-8")
        app.SUBSCRIBE_PATH.write_text(json.dumps({"providers": [
            {"name": "MESL", "url": "https://example.test/a", "use_for_ai": True},
            {"name": "YToo", "url": "https://example.test/b", "use_for_ai": True},
            {"name": "Minor", "url": "https://example.test/c", "use_for_ai": False},
        ]}, ensure_ascii=False), encoding="utf-8")
        preamble = (
            "__PROXY_PROVIDERS__\n"
            "proxy-groups:\n"
            "  - name: TWSensitive\n"
            "    type: select\n"
            "    proxies:\n"
            "      - DIRECT\n"
            "      __PROVIDER_COUNTRY_NODES:台湾__\n"
            "      __PROVIDER_COUNTRY_NODES:不存在__\n"
            "      __PROVIDER_NODES__\n"
            "  __PROVIDER_GROUPS__\n"
            "  __PROVIDER_COUNTRY_GROUPS__\n"
        )
        self.write_template("rule_mapping: {Direct: DIRECT}\ncustom_rules: ['MATCH,DIRECT']\n", preamble)
        with patch.object(app, "COUNTRY_FILTER_PATH", country_filter):
            result = app.generate_all_openclash_rules()
        self.assertTrue(result["ok"], result)
        generated = yaml.safe_load((app.OPENCLASH_DIR / app.OPENCLASH_ALL_FILENAME).read_text(encoding="utf-8"))
        tw_group = next(group for group in generated["proxy-groups"] if group["name"] == "TWSensitive")
        self.assertEqual(tw_group["proxies"], [
            "DIRECT", "MESL·台湾", "YToo·台湾", "MESL", "YToo", "Minor",
        ])
        with self.assertRaisesRegex(ValueError, "__PROVIDER_COUNTRY_NODES:台湾__"):
            app.validate_generated_openclash_config("proxy-groups:\n  - name: TW\n    proxies:\n      __PROVIDER_COUNTRY_NODES:台湾__\n")


if __name__ == "__main__":
    unittest.main()
