#!/usr/bin/env python3
"""singbox-srs-generator HTTP service."""

from http import HTTPStatus
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import argparse
import base64
from concurrent.futures import ThreadPoolExecutor
from functools import wraps
from graphlib import CycleError, TopologicalSorter
import hashlib
import hmac
import json
import os
from pathlib import Path
from typing import NamedTuple
import re
import shlex
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import ipaddress
from urllib.parse import urlparse
from urllib.parse import parse_qs
from urllib.parse import urlencode
from urllib.parse import urlunparse


BASE_DIR = Path(__file__).resolve().parent
MAPPING_DIR = BASE_DIR / "mapping"
CONFIG_PATH = Path(os.environ.get("CONFIG_PATH", str(MAPPING_DIR / "config" / "config.json")))
ORDER_PATH = Path(os.environ.get("ORDER_PATH", str(CONFIG_PATH.parent / "order.json")))
WEB_DIR = BASE_DIR / "web"
RULES_DIR = MAPPING_DIR / "rules"
RULE_SET_DIR = MAPPING_DIR / "rule-set"
SRS_DIR = RULE_SET_DIR / "srs"
CLASH_DIR = RULE_SET_DIR / "clash"
OPENCLASH_DIR = CLASH_DIR
OPENCLASH_ALL_FILENAME = "openclash.yaml"
CLASHMIHOMO_ALL_FILENAME = "clashmihomo.yaml"
TEMPLATE_PATH = MAPPING_DIR / "config" / "clash" / "openclash_template.yaml"
CLASHMIHOMO_TEMPLATE_FILENAME = "clashmihomo_template.yaml"
CLASH_DNS_MODES = ("fake-ip", "redir-host")
SUBSCRIBE_PATH = MAPPING_DIR / "config" / "subscribe.json"
PORTS_PATH = MAPPING_DIR / "config" / "ports.json"
RESIDENTIAL_FILTER_PATH = MAPPING_DIR / "config" / "residential_filter.json"
COUNTRY_FILTER_PATH = MAPPING_DIR / "config" / "country_filter.json"
RULES_DAT_DIR = MAPPING_DIR / "rules-dat"
SING_BOX_PATH = Path(os.environ.get("SING_BOX_PATH", str(MAPPING_DIR / "bin" / ("sing-box.exe" if os.name == "nt" else "sing-box"))))
CRON_FILE = Path(os.environ.get("CRON_FILE", "/etc/cron.d/singbox-srs-generator"))
APP_PORT = 9044
MAX_JSON_BODY_BYTES = 1024 * 1024
MAX_SUBSCRIPTION_BYTES = 10 * 1024 * 1024
MAX_REMOTE_RULE_BYTES = 50 * 1024 * 1024
MAX_REMOTE_JSON_BYTES = 20 * 1024 * 1024
REMOTE_DOWNLOAD_WORKERS = 6
DNS_FETCH_WORKERS = 4
DEFAULT_RESIDENTIAL_FILTER = {"keywords": ["家宽"]}

CONFIG_LOCK = threading.RLock()
RULES_LOCK = threading.RLock()
RULES_DAT_LOCK = threading.RLock()
SUBSCRIBE_LOCK = threading.RLock()
GENERATE_LOCK = threading.Lock()
CONFIG_GENERATION_LOCK = threading.RLock()
REMOTE_UPDATE_LOCK = threading.Lock()


DEFAULT_URL_TEST_CONFIG = {
    "url": "https://www.gstatic.com/generate_204",
    "interval": 300,
    "tolerance": 50,
    "timeout": 5000,
    "lazy": True,
}


DEFAULT_CONFIG = {
    "geosite_url": "https://api.github.com/repos/MetaCubeX/meta-rules-dat/contents/geo/geosite?ref=sing",
    "geoip_url": "https://api.github.com/repos/MetaCubeX/meta-rules-dat/contents/geo/geoip?ref=sing",
    "github_token": "",
    "auto_update_enabled": False,
    "auto_update_cron": "0 4 * * *",
    "url_test": DEFAULT_URL_TEST_CONFIG,
}

RULE_NAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
GEO_CODE_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.!@+\-]{0,127}$")
CRON_FIELD_PATTERN = re.compile(r"^[A-Za-z0-9*/,\-]+$")
DOMAIN_LIKE_PATTERN = re.compile(r"^\.?(?=.{1,253}$)(?!-)[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)+\.?$")
KEYWORD_LIKE_PATTERN = re.compile(r"^[A-Za-z0-9_.!@+*-]+$")
PROVIDER_NAME_PATTERN = re.compile(r"^[^\r\n:#{}\[\],&*!|>'\"%@`]{1,128}$")

DEFAULT_COUNTRY_NODE_FILTERS = (
    (
        "美国",
        r"(?i)(美国|美國|\bUS\b|\bUSA\b|United States|洛杉矶|洛杉磯|圣何塞|聖何塞|西雅图|西雅圖|纽约|紐約|芝加哥|达拉斯|達拉斯)",
    ),
    ("新加坡", r"(?i)(新加坡|狮城|獅城|\bSG\b|\bSGP\b|Singapore)"),
    ("台湾", r"(?i)(台湾|台灣|\bTW\b|\bTWN\b|Taiwan|台北|臺北|新北|高雄|台中|臺中)"),
    ("日本", r"(?i)(日本|\bJP\b|\bJPN\b|Japan|东京|東京|大阪|札幌|川崎)"),
)

DEFAULT_COUNTRY_FILTER = {
    "countries": [
        {"name": country, "enabled": True, "filter": node_filter}
        for country, node_filter in DEFAULT_COUNTRY_NODE_FILTERS
    ]
}


class RuleConversionError(Exception):
    def __init__(self, message, result=None):
        super().__init__(message)
        self.result = result or {}


def ensure_directories():
    MAPPING_DIR.mkdir(parents=True, exist_ok=True)
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    TEMPLATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    (SUBSCRIBE_PATH.parent / "providers").mkdir(parents=True, exist_ok=True)
    RULES_DIR.mkdir(exist_ok=True)
    RULE_SET_DIR.mkdir(exist_ok=True)
    SRS_DIR.mkdir(exist_ok=True)
    OPENCLASH_DIR.mkdir(parents=True, exist_ok=True)
    (RULES_DAT_DIR / "geosite").mkdir(parents=True, exist_ok=True)
    (RULES_DAT_DIR / "geoip").mkdir(parents=True, exist_ok=True)
    WEB_DIR.mkdir(exist_ok=True)
    ensure_residential_filter_file()
    ensure_country_filter_file()


def load_stored_config():
    with CONFIG_LOCK:
        if not CONFIG_PATH.exists():
            save_config(DEFAULT_CONFIG)
            return dict(DEFAULT_CONFIG)

        with CONFIG_PATH.open("r", encoding="utf-8") as file:
            data = json.load(file)

        config = dict(DEFAULT_CONFIG)
        config["url_test"] = dict(DEFAULT_URL_TEST_CONFIG)
        config.update({key: value for key, value in data.items() if key != "url_test"})
        if isinstance(data.get("url_test"), dict):
            config["url_test"].update(data["url_test"])
        config.pop("web_port", None)
        return config


def load_config():
    return apply_environment_overrides(load_stored_config())


def apply_environment_overrides(config):
    geosite_url = os.environ.get("GEOSITE_URL")
    if geosite_url:
        config["geosite_url"] = geosite_url

    geoip_url = os.environ.get("GEOIP_URL")
    if geoip_url:
        config["geoip_url"] = geoip_url

    github_token = os.environ.get("GITHUB_TOKEN")
    if github_token and github_token.strip():
        config["github_token"] = github_token

    return config


def write_text_file_atomic(output_path, content, *, newline=None):
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    temp_fd, temp_name = tempfile.mkstemp(
        prefix=f".{output_path.name}.",
        suffix=".tmp",
        dir=str(output_path.parent),
    )
    os.close(temp_fd)
    temp_path = Path(temp_name)

    try:
        temp_path.write_text(content, encoding="utf-8", newline=newline)
        os.replace(temp_path, output_path)
    finally:
        try:
            if temp_path.exists():
                temp_path.unlink()
        except OSError:
            pass


def write_bytes_file_atomic(output_path, data):
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    temp_fd, temp_name = tempfile.mkstemp(
        prefix=f".{output_path.name}.",
        suffix=".tmp",
        dir=str(output_path.parent),
    )
    os.close(temp_fd)
    temp_path = Path(temp_name)

    try:
        temp_path.write_bytes(data)
        os.replace(temp_path, output_path)
    finally:
        try:
            if temp_path.exists():
                temp_path.unlink()
        except OSError:
            pass


def save_config(config):
    with CONFIG_LOCK:
        config = dict(config)
        write_text_file_atomic(
            CONFIG_PATH,
            json.dumps(config, indent=2, ensure_ascii=False) + "\n",
        )


def update_stored_config(payload):
    """Serialize each partial update and its cron side effect as one operation."""
    with CONFIG_LOCK:
        config = load_stored_config()
        for key in ("geosite_url", "geoip_url"):
            if key in payload:
                config[key] = payload[key]

        if "github_token" in payload:
            config["github_token"] = str(payload["github_token"]).strip()

        if "auto_update_enabled" in payload:
            config["auto_update_enabled"] = bool(payload["auto_update_enabled"])

        if "auto_update_cron" in payload:
            config["auto_update_cron"] = validate_cron_expression(payload["auto_update_cron"])

        if "url_test" in payload:
            current_url_test = config.get("url_test")
            merged_url_test = dict(DEFAULT_URL_TEST_CONFIG)
            if isinstance(current_url_test, dict):
                merged_url_test.update(current_url_test)
            if not isinstance(payload["url_test"], dict):
                raise ValueError("URL-test configuration must be an object.")
            merged_url_test.update(payload["url_test"])
            config["url_test"] = validate_url_test_config(merged_url_test)

        save_config(config)
        effective_config = apply_environment_overrides(dict(config))
        response = {
            "ok": True,
            "config": public_config(config),
            "effective_config": public_config(effective_config),
            "config_path": str(CONFIG_PATH),
        }
        try:
            cron_file = sync_cron_file(effective_config)
            if cron_file:
                response["cron_file"] = cron_file
        except OSError as error:
            response["cron_warning"] = str(error)
        return response


def public_config(config):
    public = dict(config)
    token = public.pop("github_token", "")
    env_token = os.environ.get("GITHUB_TOKEN", "")
    env_token_effective = env_token and env_token.strip()
    public["github_token_configured"] = bool(token or env_token_effective)
    public["github_token_source"] = "environment" if env_token_effective else ("config" if token else "none")
    public["config_path"] = str(CONFIG_PATH)
    return public


def normalize_rule_name(name):
    if not isinstance(name, str):
        raise ValueError("Rule name must be a string.")

    normalized = name.strip()
    if normalized.endswith(".txt"):
        normalized = normalized[:-4]

    if not RULE_NAME_PATTERN.fullmatch(normalized):
        raise ValueError("Rule name may only contain letters, numbers, dots, underscores, and hyphens.")

    return normalized


def get_rule_path(name):
    normalized = normalize_rule_name(name)
    rules_root = RULES_DIR.resolve()
    rule_path = (RULES_DIR / f"{normalized}.txt").resolve()

    if rule_path.parent != rules_root:
        raise ValueError("Invalid rule path.")

    return normalized, rule_path


def normalize_rule_filename(filename):
    if not isinstance(filename, str):
        raise ValueError("Rule filename must be a string.")

    normalized = filename.strip()
    if not normalized.endswith(".txt"):
        normalized = f"{normalized}.txt"

    name = normalized[:-4]
    rule_name = normalize_rule_name(name)
    if normalized != f"{rule_name}.txt":
        raise ValueError("Rule filename may only contain letters, numbers, dots, underscores, and hyphens.")

    return normalized


def get_srs_paths(name):
    normalized = normalize_rule_name(name)
    rule_set_root = RULE_SET_DIR.resolve()
    srs_root = SRS_DIR.resolve()
    json_path = (RULE_SET_DIR / f"{normalized}.json").resolve()
    srs_path = (SRS_DIR / f"{normalized}.srs").resolve()

    if json_path.parent != rule_set_root or srs_path.parent != srs_root:
        raise ValueError("Invalid output path.")

    return normalized, json_path, srs_path


def normalize_geo_code(code):
    if not isinstance(code, str):
        raise ValueError("Geo rule code must be a string.")

    normalized = code.strip().lower()
    if normalized.endswith(".json"):
        normalized = normalized[:-5]

    if not GEO_CODE_PATTERN.fullmatch(normalized):
        raise ValueError("Geo rule code may only contain letters, numbers, dots, underscores, hyphens, !, @, and +.")

    return normalized


def get_rules_dat_json_path(kind, code):
    if kind not in ("geosite", "geoip"):
        raise ValueError("Invalid geo rule type.")

    normalized = normalize_geo_code(code)
    root = (RULES_DAT_DIR / kind).resolve()
    path = (RULES_DAT_DIR / kind / f"{normalized}.json").resolve()

    if path.parent != root:
        raise ValueError("Invalid rules-dat path.")

    return normalized, path


def read_rule_order():
    with RULES_LOCK:
        if not ORDER_PATH.exists():
            return []

        ordered = []
        seen = set()
        raw_content = ORDER_PATH.read_text(encoding="utf-8").strip()
        if not raw_content:
            return []

        try:
            data = json.loads(raw_content)
            candidates = data if isinstance(data, list) else []
        except json.JSONDecodeError:
            candidates = [
                line.strip()
                for line in raw_content.splitlines()
                if line.strip() and not line.strip().startswith("#")
            ]

        for item in candidates:
            try:
                filename = normalize_rule_filename(item)
            except ValueError:
                continue

            if filename in seen:
                continue

            seen.add(filename)
            ordered.append(filename)

        return ordered


def save_rule_order(filenames):
    normalized = []
    seen = set()
    for filename in filenames:
        item = normalize_rule_filename(filename)
        if item in seen:
            continue
        seen.add(item)
        normalized.append(item)

    content = json.dumps(normalized, ensure_ascii=False, indent=2) + "\n"

    with RULES_LOCK:
        if ORDER_PATH.exists() and read_rule_order() == normalized:
            return normalized
        ORDER_PATH.parent.mkdir(parents=True, exist_ok=True)
        write_text_file_atomic(ORDER_PATH, content)

    return normalized


def reconcile_rule_order(rules):
    existing = {rule["filename"] for rule in rules}
    current_order = [filename for filename in read_rule_order() if filename in existing]
    current_set = set(current_order)
    missing = [
        rule["filename"]
        for rule in sorted(rules, key=lambda item: (item["created_ns"], item["filename"].lower()))
        if rule["filename"] not in current_set
    ]
    return save_rule_order(current_order + missing)


def apply_rule_order(rules):
    order = reconcile_rule_order(rules)
    positions = {filename: index for index, filename in enumerate(order)}

    for rule in rules:
        rule["order"] = positions.get(rule["filename"], len(positions))

    return sorted(rules, key=lambda rule: (rule["order"], rule["filename"].lower()))


def list_rules():
    with RULES_LOCK:
        rules = []
        for path in RULES_DIR.glob("*.txt"):
            if not path.is_file():
                continue

            stat = path.stat()
            created = getattr(stat, "st_birthtime", stat.st_ctime)
            created_ns = getattr(stat, "st_birthtime_ns", stat.st_ctime_ns)
            rules.append(
                {
                    "name": path.stem,
                    "filename": path.name,
                    "content": path.read_text(encoding="utf-8"),
                    "size": stat.st_size,
                    "created": created,
                    "created_ns": created_ns,
                    "modified": stat.st_mtime,
                }
            )

        return apply_rule_order(rules)


def update_rule_order(filenames):
    requested = []
    seen = set()
    for filename in filenames:
        normalized = normalize_rule_filename(filename)
        if normalized in seen:
            continue
        seen.add(normalized)
        requested.append(normalized)

    with RULES_LOCK:
        existing = existing_rule_filenames()
        unknown = [filename for filename in requested if filename not in existing]
        if unknown:
            raise ValueError(f"Unknown rule filename: {unknown[0]}")

        missing = sorted(existing - set(requested), key=str.lower)
        order = save_rule_order(requested + missing)

    return order


def existing_rule_filenames():
    return {
        path.name
        for path in RULES_DIR.glob("*.txt")
        if path.is_file()
    }


def list_srs_files():
    files = []
    for path in sorted(RULE_SET_DIR.glob("*.json"), key=lambda item: item.name.lower()):
        if not path.is_file():
            continue

        stat = path.stat()
        files.append(
            {
                "filename": path.name,
                "path": str(path.relative_to(BASE_DIR)),
                "size": stat.st_size,
                "modified": stat.st_mtime,
            }
        )

    for path in sorted(SRS_DIR.glob("*.srs"), key=lambda item: item.name.lower()):
        if not path.is_file() or path.suffix not in (".json", ".srs"):
            continue

        stat = path.stat()
        files.append(
            {
                "filename": path.name,
                "path": str(path.relative_to(BASE_DIR)),
                "size": stat.st_size,
                "modified": stat.st_mtime,
            }
        )

    for path in sorted(OPENCLASH_DIR.glob("*.yaml"), key=lambda item: item.name.lower()):
        if not path.is_file():
            continue

        stat = path.stat()
        files.append(
            {
                "filename": path.name,
                "path": str(path.relative_to(BASE_DIR)),
                "size": stat.st_size,
                "modified": stat.st_mtime,
            }
        )

    return files


def write_srs_files_index():
    ensure_directories()
    filenames = [
        path.name
        for path in sorted(SRS_DIR.glob("*.srs"), key=lambda item: item.name.lower())
        if path.is_file()
    ]
    content = "\n".join(filenames)
    if content:
        content += "\n"

    index_path = SRS_DIR / "files.txt"
    write_text_file_atomic(index_path, content)

    return {
        "path": str(index_path.relative_to(BASE_DIR)),
        "count": len(filenames),
        "files": filenames,
    }


def get_remote_rule_files():
    with RULES_DAT_LOCK:
        files = {}
        for kind in ("geosite", "geoip"):
            directory = RULES_DAT_DIR / kind
            items = []
            for path in sorted(directory.glob("*.json"), key=lambda item: item.name.lower()):
                if not path.is_file():
                    continue
                stat = path.stat()
                items.append(
                    {
                        "name": path.stem,
                        "filename": path.name,
                        "path": str(path),
                        "size": stat.st_size,
                        "modified": stat.st_mtime,
                    }
                )
            files[kind] = {
                "path": str(directory),
                "count": len(items),
                "items": items,
            }
        return files


def validate_download_url(url):
    if not isinstance(url, str) or not url.strip():
        raise ValueError("Download URL is empty.")

    parsed = urlparse(url.strip())
    if parsed.scheme not in ("http", "https"):
        raise ValueError("Download URL must use http or https.")

    if not parsed.netloc:
        raise ValueError("Download URL must include a host.")

    return url.strip()


def validate_url_test_config(value):
    """Validate and normalize shared url-test settings."""
    if not isinstance(value, dict):
        raise ValueError("URL-test configuration must be an object.")

    config = dict(DEFAULT_URL_TEST_CONFIG)
    config.update(value)

    url = validate_download_url(config["url"])
    normalized = {"url": url}
    for key, minimum, maximum in (
        ("interval", 10, 86400),
        ("tolerance", 0, 10000),
        ("timeout", 1000, 60000),
    ):
        raw_value = config[key]
        if isinstance(raw_value, bool) or not isinstance(raw_value, int):
            raise ValueError(f"URL-test {key} must be an integer.")
        if not minimum <= raw_value <= maximum:
            raise ValueError(f"URL-test {key} must be between {minimum} and {maximum}.")
        normalized[key] = raw_value

    if not isinstance(config["lazy"], bool):
        raise ValueError("URL-test lazy must be true or false.")
    normalized["lazy"] = config["lazy"]
    return normalized


def get_url_test_option_lines(url_test_config):
    """Return url-test settings as YAML key/value lines without indentation."""
    return [
        f"url: {json.dumps(url_test_config['url'], ensure_ascii=False)}",
        f"interval: {url_test_config['interval']}",
        f"tolerance: {url_test_config['tolerance']}",
        f"timeout: {url_test_config['timeout']}",
        f"lazy: {str(url_test_config['lazy']).lower()}",
    ]


def generate_url_test_options_yaml(url_test_config, continuation_indent="    "):
    """Generate options for a template marker whose first line inherits its indent."""
    lines = get_url_test_option_lines(url_test_config)
    return "\n".join([lines[0], *[f"{continuation_indent}{line}" for line in lines[1:]]])


def validate_cron_expression(expression):
    if not isinstance(expression, str):
        raise ValueError("Cron expression must be a string.")

    fields = expression.strip().split()
    if len(fields) != 5:
        raise ValueError("Cron expression must contain exactly 5 fields.")

    for field in fields:
        if not CRON_FIELD_PATTERN.fullmatch(field):
            raise ValueError("Cron expression contains invalid characters.")

    return " ".join(fields)


def download_file(url, output_path, timeout=60, github_token=None, max_bytes=MAX_REMOTE_RULE_BYTES):
    url = validate_download_url(url)
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    temp_fd, temp_name = tempfile.mkstemp(prefix=f".{output_path.name}.", suffix=".download", dir=str(output_path.parent))
    os.close(temp_fd)
    temp_path = Path(temp_name)
    started_at = time.time()

    try:
        request = urllib.request.Request(url, headers=build_download_headers(github_token))
        total_bytes = 0
        with urllib.request.urlopen(request, timeout=timeout) as response:
            with temp_path.open("wb") as file:
                while True:
                    chunk = response.read(min(1024 * 1024, max_bytes - total_bytes + 1))
                    if not chunk:
                        break
                    total_bytes += len(chunk)
                    if total_bytes > max_bytes:
                        raise ValueError(f"Downloaded file exceeds size limit ({max_bytes} bytes).")
                    file.write(chunk)

        with RULES_DAT_LOCK:
            os.replace(temp_path, output_path)
            stat = output_path.stat()
        return {
            "ok": True,
            "url": url,
            "path": str(output_path),
            "size": stat.st_size,
            "elapsed_seconds": round(time.time() - started_at, 3),
        }
    finally:
        try:
            if temp_path.exists():
                temp_path.unlink()
        except OSError:
            pass


def build_download_headers(github_token=None, accept="application/json"):
    headers = {
        "Accept": accept,
        "User-Agent": "singbox-srs-generator/0.1",
    }

    token = github_token or ""
    if token:
        headers["Authorization"] = f"Bearer {token}"

    return headers


def load_remote_json(url, github_token=None, timeout=60, max_bytes=MAX_REMOTE_JSON_BYTES):
    url = validate_download_url(url)
    request = urllib.request.Request(
        url,
        headers=build_download_headers(github_token, accept="application/vnd.github+json, application/json"),
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        raw = response.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise ValueError(f"Remote JSON response exceeds size limit ({max_bytes} bytes).")
    return json.loads(raw.decode("utf-8"))


def normalize_rules_dat_listing_url(url, kind):
    url = validate_download_url(url)
    parsed = urlparse(url)

    if kind not in ("geosite", "geoip"):
        raise ValueError("Invalid geo rule type.")

    if parsed.netloc.lower() == "github.com":
        parts = [part for part in parsed.path.split("/") if part]
        if len(parts) >= 4 and parts[2] in ("tree", "blob"):
            owner, repo, _, branch = parts[:4]
            repo_path_parts = parts[4:]
            if not repo_path_parts:
                repo_path_parts = ["geo", kind]
            elif repo_path_parts[-1] == "geo":
                repo_path_parts.append(kind)
            elif repo_path_parts[-1] not in ("geosite", "geoip"):
                repo_path_parts.append(kind)

            api_path = "/".join(repo_path_parts)
            return f"https://api.github.com/repos/{owner}/{repo}/contents/{api_path}?ref={branch}"

    if parsed.netloc.lower() == "api.github.com" and "/contents/" in parsed.path:
        path = parsed.path
        query = parse_qs(parsed.query)

        if path.endswith("/geo"):
            path = f"{path}/{kind}"
        elif not path.endswith(f"/{kind}"):
            path = f"{path.rstrip('/')}/{kind}"

        query_string = urlencode({key: values[-1] for key, values in query.items()})
        return urlunparse(parsed._replace(path=path, query=query_string))

    return url


def normalize_rules_dat_file_url(url, kind, code):
    url = validate_download_url(url)
    normalized_code = normalize_geo_code(code)
    parsed = urlparse(url)

    if kind not in ("geosite", "geoip"):
        raise ValueError("Invalid geo rule type.")

    filename = f"{normalized_code}.json"

    if parsed.netloc.lower() == "github.com":
        parts = [part for part in parsed.path.split("/") if part]
        if len(parts) >= 4 and parts[2] in ("tree", "blob"):
            owner, repo, _, branch = parts[:4]
            repo_path_parts = parts[4:]
            if repo_path_parts and repo_path_parts[-1].endswith(".json"):
                api_path = "/".join(repo_path_parts)
            else:
                if not repo_path_parts:
                    repo_path_parts = ["geo", kind]
                elif repo_path_parts[-1] == "geo":
                    repo_path_parts.append(kind)
                elif repo_path_parts[-1] not in ("geosite", "geoip"):
                    repo_path_parts.append(kind)
                repo_path_parts.append(filename)
                api_path = "/".join(repo_path_parts)

            return f"https://api.github.com/repos/{owner}/{repo}/contents/{api_path}?ref={branch}"

    if parsed.netloc.lower() == "api.github.com" and "/contents/" in parsed.path:
        path = parsed.path.rstrip("/")
        if not path.endswith(".json"):
            if path.endswith("/geo"):
                path = f"{path}/{kind}"
            elif not path.endswith(f"/{kind}"):
                path = f"{path}/{kind}"
            path = f"{path}/{filename}"

        query = parse_qs(parsed.query)
        query_string = urlencode({key: values[-1] for key, values in query.items()})
        return urlunparse(parsed._replace(path=path, query=query_string))

    if parsed.netloc.lower() == "raw.githubusercontent.com":
        path = parsed.path.rstrip("/")
        if not path.endswith(".json"):
            if path.endswith("/geo"):
                path = f"{path}/{kind}"
            elif not path.endswith(f"/{kind}"):
                path = f"{path}/{kind}"
            path = f"{path}/{filename}"
        return urlunparse(parsed._replace(path=path, query=""))

    path = parsed.path.rstrip("/")
    if not path.endswith(".json"):
        path = f"{path}/{filename}"
    return urlunparse(parsed._replace(path=path))


def download_rules_dat_collection(listing_url, kind, github_token=None):
    ensure_directories()
    started_at = time.time()
    normalized_url = normalize_rules_dat_listing_url(listing_url, kind)
    target_dir = RULES_DAT_DIR / kind
    listing = load_remote_json(normalized_url, github_token=github_token)

    if not isinstance(listing, list):
        raise ValueError("Remote rules-dat listing must be a JSON array.")

    downloaded = []
    skipped = []
    for item in listing:
        if not isinstance(item, dict):
            continue

        name = item.get("name", "")
        download_url = item.get("download_url")
        item_type = item.get("type")

        if item_type != "file" or not name.endswith(".json"):
            skipped.append(name)
            continue

        code = name[:-5]
        _, output_path = get_rules_dat_json_path(kind, code)
        result = download_file(download_url, output_path, github_token=github_token)
        downloaded.append(
            {
                "name": code,
                "filename": name,
                "url": download_url,
                "size": result["size"],
            }
        )

    return {
        "ok": True,
        "kind": kind,
        "url": normalized_url,
        "path": str(target_dir),
        "downloaded_count": len(downloaded),
        "skipped_count": len(skipped),
        "downloaded": downloaded,
        "elapsed_seconds": round(time.time() - started_at, 3),
    }


def download_rules_dat_rule_file(base_url, kind, code, github_token=None):
    ensure_directories()
    normalized_code, output_path = get_rules_dat_json_path(kind, code)
    file_url = normalize_rules_dat_file_url(base_url, kind, normalized_code)

    if urlparse(file_url).netloc.lower() == "api.github.com":
        metadata = load_remote_json(file_url, github_token=github_token)
        if not isinstance(metadata, dict):
            raise ValueError(f"{kind}:{normalized_code} metadata response is invalid.")

        download_url = metadata.get("download_url")
        if not download_url:
            raise ValueError(f"{kind}:{normalized_code} does not have a download_url.")
    else:
        download_url = file_url

    result = download_file(download_url, output_path, github_token=github_token)
    return {
        "ok": True,
        "kind": kind,
        "name": normalized_code,
        "filename": output_path.name,
        "url": file_url,
        "download_url": download_url,
        "path": str(output_path),
        "size": result["size"],
        "elapsed_seconds": result["elapsed_seconds"],
    }


def collect_geo_rules_from_lines(rule_lines):
    required = {
        "geosite": set(),
        "geoip": set(),
    }

    for raw_line in rule_lines:
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue

        geo_reference = parse_geo_reference(line)
        if not geo_reference:
            continue

        kind, code = geo_reference
        required[kind].add(normalize_geo_code(code))

    return required


def collect_required_geo_rules():
    required = {
        "geosite": set(),
        "geoip": set(),
    }

    for rule in list_rules():
        rule_required = collect_geo_rules_from_lines(rule["content"].splitlines())
        for kind in required:
            required[kind].update(rule_required[kind])

    return required


def rules_dat_rule_is_complete(kind, code):
    normalized, path = get_rules_dat_json_path(kind, code)

    if not path.exists() or not path.is_file():
        return False

    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return False

    return isinstance(data.get("rules"), list)


def collect_incomplete_geo_rules(required):
    incomplete = {
        "geosite": set(),
        "geoip": set(),
    }

    with RULES_DAT_LOCK:
        for kind in incomplete:
            for code in required.get(kind, set()):
                if not rules_dat_rule_is_complete(kind, code):
                    incomplete[kind].add(normalize_geo_code(code))

    return incomplete


def update_remote_rules(config=None, required=None, missing_only=False):
    with REMOTE_UPDATE_LOCK:
        return _update_remote_rules(config, required=required, missing_only=missing_only)


def ensure_required_geo_rules(required, config=None):
    return update_remote_rules(config=config, required=required, missing_only=True)


def compute_git_blob_sha(path):
    try:
        raw = Path(path).read_bytes()
    except OSError:
        return None
    header = f"blob {len(raw)}\x00".encode("ascii")
    return hashlib.sha1(header + raw).hexdigest()


def try_load_rules_dat_listing_index(base_url, kind, github_token=None):
    """Fetch GitHub directory listing once to avoid N per-file metadata API calls.

    Returns (index_by_code, is_complete_listing), or (None, False) when the base
    URL is not a GitHub directory listing or the listing call fails.
    """
    try:
        listing_url = normalize_rules_dat_listing_url(base_url, kind)
    except ValueError:
        return None, False
    parsed = urlparse(listing_url)
    if parsed.netloc.lower() != "api.github.com" or "/contents/" not in parsed.path or parsed.path.endswith(".json"):
        return None, False
    try:
        listing = load_remote_json(listing_url, github_token=github_token)
    except (ValueError, OSError, urllib.error.URLError, TimeoutError, json.JSONDecodeError):
        return None, False
    if not isinstance(listing, list):
        return None, False

    index = {}
    for item in listing:
        if not isinstance(item, dict) or item.get("type") != "file":
            continue
        name = item.get("name", "")
        download_url = item.get("download_url")
        if not isinstance(name, str) or not name.endswith(".json") or not download_url:
            continue
        try:
            code = normalize_geo_code(name[:-5])
        except ValueError:
            continue
        index[code] = {
            "download_url": download_url,
            "sha": item.get("sha") if isinstance(item.get("sha"), str) else None,
            "url": item.get("url") or listing_url,
        }
    # GitHub's Contents API caps directory listings at 1,000 entries.
    return index, len(listing) < 1000


def _sync_single_remote_rule(base_url, kind, code, *, github_token=None, listing_index=None, listing_complete=False, missing_only=False):
    normalized_code, output_path = get_rules_dat_json_path(kind, code)
    if listing_index is not None:
        entry = listing_index.get(normalized_code)
        if entry is not None:
            remote_sha = entry.get("sha")
            if not missing_only and remote_sha:
                with RULES_DAT_LOCK:
                    up_to_date = (
                        rules_dat_rule_is_complete(kind, normalized_code)
                        and compute_git_blob_sha(output_path) == remote_sha
                    )
                if up_to_date:
                    return ("unchanged", {"name": normalized_code, "filename": output_path.name, "sha": remote_sha})
            result = download_file(entry["download_url"], output_path, github_token=github_token)
            return (
                "downloaded",
                {
                    "ok": True,
                    "kind": kind,
                    "name": normalized_code,
                    "filename": output_path.name,
                    "url": entry["url"],
                    "download_url": entry["download_url"],
                    "path": str(output_path),
                    "size": result["size"],
                    "elapsed_seconds": result["elapsed_seconds"],
                },
            )
        if listing_complete:
            return ("skipped", {"name": normalized_code, "error": "remote JSON rule not found"})

    return ("downloaded", download_rules_dat_rule_file(base_url, kind, normalized_code, github_token=github_token))


def _update_remote_rules(config=None, required=None, missing_only=False):
    config = config or load_config()
    github_token = config.get("github_token", "")
    targets = {
        "geosite": "geosite_url",
        "geoip": "geoip_url",
    }
    results = {}
    required = required or collect_required_geo_rules()
    missing = collect_incomplete_geo_rules(required) if missing_only else None

    for name, config_key in targets.items():
        codes = sorted((missing if missing_only else required)[name])
        downloaded = []
        unchanged = []
        failed = []
        skipped = []
        started_at = time.time()

        if not codes:
            results[name] = {
                "ok": True,
                "kind": name,
                "needed_count": len(required.get(name, [])),
                "download_needed_count": 0,
                "downloaded_count": 0,
                "unchanged_count": 0,
                "failed_count": 0,
                "skipped_count": 0,
                "downloaded": [],
                "unchanged": [],
                "failed": [],
                "skipped": [],
                "elapsed_seconds": 0,
            }
            continue

        try:
            base_url = validate_download_url(config.get(config_key, ""))
            listing_index, listing_complete = try_load_rules_dat_listing_index(
                base_url, name, github_token=github_token
            )

            def sync_code(code):
                try:
                    return _sync_single_remote_rule(
                        base_url,
                        name,
                        code,
                        github_token=github_token,
                        listing_index=listing_index,
                        listing_complete=listing_complete,
                        missing_only=missing_only,
                    )
                except urllib.error.HTTPError as error:
                    if error.code == 404:
                        return ("skipped", {"name": code, "error": "remote JSON rule not found"})
                    return ("failed", {"name": code, "error": str(error)})
                except (ValueError, OSError, urllib.error.URLError, TimeoutError, json.JSONDecodeError) as error:
                    return ("failed", {"name": code, "error": str(error)})

            if len(codes) == 1:
                outcomes = [sync_code(codes[0])]
            else:
                with ThreadPoolExecutor(max_workers=min(REMOTE_DOWNLOAD_WORKERS, len(codes))) as pool:
                    outcomes = list(pool.map(sync_code, codes))

            for status, payload in outcomes:
                if status == "downloaded":
                    downloaded.append(payload)
                elif status == "unchanged":
                    unchanged.append(payload)
                elif status == "skipped":
                    skipped.append(payload)
                else:
                    failed.append(payload)

            results[name] = {
                "ok": not failed and not skipped,
                "kind": name,
                "url": config.get(config_key, ""),
                "path": str(RULES_DAT_DIR / name),
                "needed_count": len(required.get(name, [])),
                "download_needed_count": len(codes),
                "downloaded_count": len(downloaded),
                "unchanged_count": len(unchanged),
                "failed_count": len(failed),
                "skipped_count": len(skipped),
                "downloaded": downloaded,
                "unchanged": unchanged,
                "failed": failed,
                "skipped": skipped,
                "elapsed_seconds": round(time.time() - started_at, 3),
            }
        except Exception as error:
            results[name] = {
                "ok": False,
                "kind": name,
                "url": config.get(config_key, ""),
                "path": str(RULES_DAT_DIR / name),
                "needed_count": len(required.get(name, [])),
                "download_needed_count": len(codes),
                "downloaded_count": len(downloaded),
                "unchanged_count": len(unchanged),
                "failed_count": len(failed) + 1,
                "skipped_count": len(skipped),
                "downloaded": downloaded,
                "unchanged": unchanged,
                "failed": failed + [{"error": str(error)}],
                "skipped": skipped,
                "elapsed_seconds": round(time.time() - started_at, 3),
            }

    return {
        "ok": all(item.get("ok") for item in results.values()),
        "rules_dat_dir": str(RULES_DAT_DIR),
        "required": {kind: sorted(codes) for kind, codes in required.items()},
        "missing_only": missing_only,
        "incomplete": {kind: sorted(codes) for kind, codes in (missing or {}).items()},
        "files": {
            "geosite": "rules-dat/geosite/*.json",
            "geoip": "rules-dat/geoip/*.json",
        },
        "results": results,
    }


def format_cron_env_assignment(key, value):
    if "\n" in value or "\r" in value:
        raise ValueError(f"Environment variable {key} must not contain newlines.")
    if '"' not in value:
        return f'{key}="{value}"'
    if "'" not in value:
        return f"{key}='{value}'"
    raise ValueError(f"Environment variable {key} contains unsupported quote characters for crontab.")


def build_cron_content(config):
    enabled = bool(config.get("auto_update_enabled", False))
    schedule = validate_cron_expression(config.get("auto_update_cron", DEFAULT_CONFIG["auto_update_cron"]))
    env_lines = []
    for key in ("GEOSITE_URL", "GEOIP_URL", "GITHUB_TOKEN"):
        value = os.environ.get(key)
        if value and "\n" not in value and "\r" not in value:
            try:
                env_lines.append(format_cron_env_assignment(key, value))
            except ValueError:
                continue

    if not enabled:
        return "\n".join(env_lines + ["# singbox-srs-generator remote rule auto update is disabled", ""])

    python_bin = os.environ.get("PYTHON_BIN", sys.executable)
    command = (
        f"cd {shlex.quote(BASE_DIR.as_posix())} && "
        f"{shlex.quote(str(python_bin))} {shlex.quote((BASE_DIR / 'app.py').as_posix())} "
        "--update-remote-rules >> /proc/1/fd/1 2>> /proc/1/fd/2"
    ).replace("%", r"\%")
    job = f"{schedule} root {command}"
    return "\n".join(env_lines + [job, ""])


def sync_cron_file(config, *, force=False):
    if os.name == "nt" and not force:
        return None

    content = build_cron_content(config)
    write_text_file_atomic(CRON_FILE, content)
    CRON_FILE.chmod(0o644)
    return str(CRON_FILE)


def sync_cron_file_safe(*, force=False):
    """Initialize crontab on container startup without failing on malformed config."""
    try:
        config = load_config()
        return sync_cron_file(config, force=force)
    except (ValueError, OSError) as error:
        print(f"Warning: invalid cron configuration ({error}); disabling auto-update.", file=sys.stderr)
        fallback = dict(DEFAULT_CONFIG)
        fallback["auto_update_enabled"] = False
        return sync_cron_file(fallback, force=force)


def load_rules_dat_rule(kind, code, line_number=None):
    normalized, path = get_rules_dat_json_path(kind, code)

    with RULES_DAT_LOCK:
        if not path.exists() or not path.is_file():
            prefix = f"Line {line_number}: " if line_number is not None else ""
            raise ValueError(f"{prefix}{kind}:{normalized} not found in rules-dat. Run remote update first.")

        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as error:
            prefix = f"Line {line_number}: " if line_number is not None else ""
            raise ValueError(f"{prefix}{path.name} is not valid JSON: {error}") from error

    rules = data.get("rules")
    if not isinstance(rules, list):
        prefix = f"Line {line_number}: " if line_number is not None else ""
        raise ValueError(f"{prefix}{path.name} does not contain a rules array.")

    return {
        "kind": kind,
        "name": normalized,
        "path": str(path),
        "rules": rules,
    }


def parse_geo_reference(line):
    lower_line = line.lower()
    for kind in ("geosite", "geoip"):
        prefix = f"{kind}:"
        if lower_line.startswith(prefix):
            return kind, line[len(prefix) :].strip()

        csv_prefix = f"{kind},"
        if lower_line.startswith(csv_prefix):
            parts = [part.strip() for part in line.split(",")]
            if len(parts) >= 2:
                return kind, parts[1]

    return None


def is_plain_domain(value):
    if not isinstance(value, str):
        return False

    candidate = value.strip()
    if not candidate or any(char.isspace() for char in candidate):
        return False

    try:
        ipaddress.ip_network(candidate, strict=False)
        return False
    except ValueError:
        pass

    return bool(DOMAIN_LIKE_PATTERN.fullmatch(candidate))


def parse_plain_ip_cidr(value):
    if not isinstance(value, str):
        return None

    candidate = value.strip()
    if not candidate:
        return None

    try:
        return str(ipaddress.ip_network(candidate, strict=False))
    except ValueError:
        return None


def is_plain_keyword(value):
    if not isinstance(value, str):
        return False

    candidate = value.strip()
    if not candidate or any(char.isspace() for char in candidate):
        return False

    if ":" in candidate or "," in candidate or "/" in candidate:
        return False

    return bool(KEYWORD_LIKE_PATTERN.fullmatch(candidate))


def convert_to_singbox_json(rule_lines):
    domain = []
    domain_suffix = []
    domain_keyword = []
    domain_regex = []
    ip_cidr = []
    merged_rules = []

    for line_number, raw_line in enumerate(rule_lines, start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue

        if line.startswith("ipasn:"):
            # ASN rules are OpenClash-only and do not enter SRS rule sets.
            continue

        geo_reference = parse_geo_reference(line)
        if geo_reference:
            kind, code = geo_reference
            source = load_rules_dat_rule(kind, code, line_number=line_number)
            merged_rules.extend(source["rules"])
            continue

        if line.startswith("domain:"):
            value = line[len("domain:") :].strip()
            if not value:
                raise ValueError(f"Line {line_number}: domain value is empty.")
            domain_suffix.append(value)
            continue

        if line.startswith("full:"):
            value = line[len("full:") :].strip()
            if not value:
                raise ValueError(f"Line {line_number}: full value is empty.")
            domain.append(value.rstrip("."))
            continue

        if line.startswith("keyword:"):
            value = line[len("keyword:") :].strip()
            if not value:
                raise ValueError(f"Line {line_number}: keyword value is empty.")
            domain_keyword.append(value)
            continue

        if line.startswith("regexp:"):
            value = line[len("regexp:") :].strip()
            if not value:
                raise ValueError(f"Line {line_number}: regexp value is empty.")
            domain_regex.append(value)
            continue

        if is_plain_domain(line):
            domain_suffix.append(line.lstrip(".").rstrip("."))
            continue

        parsed_ip_cidr = parse_plain_ip_cidr(line)
        if parsed_ip_cidr:
            ip_cidr.append(parsed_ip_cidr)
            continue

        if is_plain_keyword(line):
            domain_keyword.append(line)
            continue

        raise ValueError(f"Line {line_number}: unsupported rule format.")

    rule = {}
    if domain:
        rule["domain"] = domain
    if domain_suffix:
        rule["domain_suffix"] = domain_suffix
    if domain_keyword:
        rule["domain_keyword"] = domain_keyword
    if domain_regex:
        rule["domain_regex"] = domain_regex
    if ip_cidr:
        rule["ip_cidr"] = ip_cidr

    if rule:
        merged_rules.append(rule)

    return {
        "version": 3,
        "rules": merged_rules,
    }


def openclash_rule_type_for_ip_cidr(value):
    return "IP-CIDR6" if ":" in str(value) else "IP-CIDR"


def append_openclash_rule(lines, seen, rule_type, value, options=None):
    if value is None:
        return

    item = str(value).strip()
    if not item:
        return

    parts = [rule_type, item]
    if options:
        parts.extend(options)
    line = ",".join(parts)

    if line in seen:
        return

    seen.add(line)
    lines.append(line)


def dump_openclash_yaml(payload):
    if not payload:
        return "# Generated by singbox-srs-generator.\npayload: []\n"

    lines = [
        "# Generated by singbox-srs-generator.",
        "payload:",
    ]
    lines.extend(f"  - {dump_yaml_value(item)}" for item in payload)
    return "\n".join(lines) + "\n"


def dump_yaml_value(value):
    """JSON values are valid YAML and preserve string quoting and native types."""
    return json.dumps(value, ensure_ascii=False)


def openclash_rule_options(rule_target=None, no_resolve=False):
    options = []
    if rule_target:
        options.append(str(rule_target).strip())
    if no_resolve:
        options.append("no-resolve")
    return options


def target_openclash_rule(rule, rule_target):
    """Attach a policy to a cached rule while retaining IP resolution options."""
    options = openclash_rule_options(rule_target)
    if not options:
        return rule
    if rule.startswith(("IP-CIDR,", "IP-CIDR6,", "GEOIP,")) and rule.endswith(",no-resolve"):
        return ",".join([rule[:-len(",no-resolve")], *options, "no-resolve"])
    return ",".join([rule, *options])


def convert_to_openclash_yaml(rule_lines, rule_target=None):
    payload = []
    seen = set()

    for line_number, raw_line in enumerate(rule_lines, start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue

        if line.startswith("ipasn:"):
            value = line[len("ipasn:") :].strip()
            match = re.fullmatch(r"AS([0-9]{1,10})", value, flags=re.IGNORECASE)
            if not match or not 1 <= int(match[1]) <= 4294967295:
                raise ValueError(f"Line {line_number}: ipasn must be AS followed by an ASN from 1 to 4294967295.")
            append_openclash_rule(
                payload, seen, "IP-ASN", str(int(match[1])),
                options=openclash_rule_options(rule_target),
            )
            continue

        geo_reference = parse_geo_reference(line)
        if geo_reference:
            kind, code = geo_reference
            normalized_code = normalize_geo_code(code)
            if kind == "geosite":
                append_openclash_rule(
                    payload,
                    seen,
                    "GEOSITE",
                    normalized_code,
                    options=openclash_rule_options(rule_target),
                )
            else:
                append_openclash_rule(
                    payload,
                    seen,
                    "GEOIP",
                    normalized_code.upper(),
                    options=openclash_rule_options(rule_target, no_resolve=True),
                )
            continue

        if line.startswith("domain:"):
            value = line[len("domain:") :].strip()
            if not value:
                raise ValueError(f"Line {line_number}: domain value is empty.")
            append_openclash_rule(payload, seen, "DOMAIN-SUFFIX", value, options=openclash_rule_options(rule_target))
            continue

        if line.startswith("full:"):
            value = line[len("full:") :].strip()
            if not value:
                raise ValueError(f"Line {line_number}: full value is empty.")
            append_openclash_rule(payload, seen, "DOMAIN", value.rstrip("."), options=openclash_rule_options(rule_target))
            continue

        if line.startswith("keyword:"):
            value = line[len("keyword:") :].strip()
            if not value:
                raise ValueError(f"Line {line_number}: keyword value is empty.")
            append_openclash_rule(payload, seen, "DOMAIN-KEYWORD", value, options=openclash_rule_options(rule_target))
            continue

        if line.startswith("regexp:"):
            value = line[len("regexp:") :].strip()
            if not value:
                raise ValueError(f"Line {line_number}: regexp value is empty.")
            append_openclash_rule(payload, seen, "DOMAIN-REGEX", value, options=openclash_rule_options(rule_target))
            continue

        if is_plain_domain(line):
            append_openclash_rule(
                payload,
                seen,
                "DOMAIN-SUFFIX",
                line.lstrip(".").rstrip("."),
                options=openclash_rule_options(rule_target),
            )
            continue

        parsed_ip_cidr = parse_plain_ip_cidr(line)
        if parsed_ip_cidr:
            append_openclash_rule(
                payload,
                seen,
                openclash_rule_type_for_ip_cidr(parsed_ip_cidr),
                parsed_ip_cidr,
                options=openclash_rule_options(rule_target, no_resolve=True),
            )
            continue

        if is_plain_keyword(line):
            append_openclash_rule(payload, seen, "DOMAIN-KEYWORD", line, options=openclash_rule_options(rule_target))
            continue

        raise ValueError(f"Line {line_number}: unsupported rule format.")

    return {
        "yaml": dump_openclash_yaml(payload),
        "payload": payload,
        "skipped": [],
    }


def compile_singbox_json_to_srs(singbox_json):
    if not SING_BOX_PATH.exists():
        raise RuleConversionError("sing-box binary not found.", {"command": [str(SING_BOX_PATH)]})

    ensure_directories()
    json_fd, temp_json_name = tempfile.mkstemp(prefix=".srs-build-", suffix=".json", dir=str(RULE_SET_DIR))
    srs_fd, temp_srs_name = tempfile.mkstemp(prefix=".srs-build-", suffix=".srs", dir=str(SRS_DIR))
    os.close(json_fd)
    os.close(srs_fd)

    temp_json_path = Path(temp_json_name)
    temp_srs_path = Path(temp_srs_name)

    try:
        temp_json_path.write_text(json.dumps(singbox_json, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        temp_srs_path.unlink()
        command = [
            str(SING_BOX_PATH),
            "rule-set",
            "compile",
            str(temp_json_path),
            "-o",
            str(temp_srs_path),
        ]
        completed = subprocess.run(
            command,
            cwd=str(BASE_DIR),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        result = {
            "command": command,
            "returncode": completed.returncode,
            "stdout": completed.stdout,
            "stderr": completed.stderr,
        }

        if completed.returncode != 0:
            raise RuleConversionError("sing-box rule-set compile failed.", result)

        if not temp_srs_path.exists():
            raise RuleConversionError("sing-box did not create an SRS file.", result)

        result["content"] = temp_srs_path.read_bytes()
        return result
    finally:
        for path in (temp_json_path, temp_srs_path):
            try:
                if path.exists():
                    path.unlink()
            except OSError:
                pass


def convert_to_srs(rule_lines):
    return compile_singbox_json_to_srs(convert_to_singbox_json(rule_lines))


def load_rule_lines_with_merged_ip(name):
    """Read a rule file and append its companion XIP.txt file when present.

    Calling this with DirectIP while Direct.txt exists resolves to Direct, so
    both single-rule and batch generation produce one merged rule set.
    """
    normalized_name = normalize_rule_name(name)
    if normalized_name.endswith("IP"):
        base_name = normalized_name[:-2]
        if base_name:
            _, base_rule_path = get_rule_path(base_name)
            if base_rule_path.is_file():
                normalized_name = base_name

    _, rule_path = get_rule_path(normalized_name)
    if not rule_path.is_file():
        raise FileNotFoundError("Rule not found.")

    rule_lines = rule_path.read_text(encoding="utf-8").splitlines()
    ip_rule_name = f"{normalized_name}IP"
    _, ip_rule_path = get_rule_path(ip_rule_name)
    if ip_rule_path.is_file():
        rule_lines.extend(ip_rule_path.read_text(encoding="utf-8").splitlines())

    return normalized_name, rule_path, rule_lines


def get_snapshot_rule_lines(name, rule_snapshot):
    """Merge a rule and its IP companion from captured contents without I/O."""
    normalized_name = normalize_rule_name(name)
    if normalized_name.endswith("IP") and normalized_name[:-2] in rule_snapshot:
        normalized_name = normalized_name[:-2]
    if normalized_name not in rule_snapshot:
        raise FileNotFoundError("Rule not found in generation snapshot.")
    lines = rule_snapshot[normalized_name].splitlines()
    lines.extend(rule_snapshot.get(f"{normalized_name}IP", "").splitlines())
    return lines


def generate_rule_by_name(name, ensure_remote_rules=True):
    with GENERATE_LOCK:
        with RULES_LOCK:
            normalized_name, rule_path, rule_lines = load_rule_lines_with_merged_ip(name)

        _, json_path, srs_path = get_srs_paths(normalized_name)

        remote_update_result = None
        if ensure_remote_rules:
            required_geo_rules = collect_geo_rules_from_lines(rule_lines)
            remote_update_result = ensure_required_geo_rules(required_geo_rules, load_config())
            if not remote_update_result["ok"]:
                raise RuleConversionError(
                    "Referenced remote JSON rules could not be synchronized.",
                    {"remote_update": remote_update_result},
                )

        with RULES_DAT_LOCK:
            singbox_json = convert_to_singbox_json(rule_lines)

        srs_result = compile_singbox_json_to_srs(singbox_json)
        srs_content = srs_result.pop("content")

        write_text_file_atomic(
            json_path,
            json.dumps(singbox_json, ensure_ascii=False, indent=2) + "\n",
        )
        write_bytes_file_atomic(srs_path, srs_content)
        files_index = write_srs_files_index()

        return {
            "ok": True,
            "rule": {"name": normalized_name, "filename": rule_path.name},
            "outputs": {
                "json": str(json_path.relative_to(BASE_DIR)),
                "srs": str(srs_path.relative_to(BASE_DIR)),
            },
            "singbox_json": singbox_json,
            "execution": srs_result,
            "files_index": files_index,
            "remote_update": remote_update_result,
        }


def generate_all_rules(ensure_remote_rules=True):
    results = []
    rules = list_rules()
    _, ip_skip_rules = get_merged_rule_names(rules)
    generated_rules = [rule for rule in rules if rule["name"] not in ip_skip_rules]
    remote_update_result = None

    if ensure_remote_rules:
        required_geo_rules = {
            "geosite": set(),
            "geoip": set(),
        }
        for rule in rules:
            rule_required = collect_geo_rules_from_lines(rule["content"].splitlines())
            for kind in required_geo_rules:
                required_geo_rules[kind].update(rule_required[kind])
        remote_update_result = ensure_required_geo_rules(required_geo_rules, load_config())

    for rule in generated_rules:
        try:
            result = generate_rule_by_name(rule["name"], ensure_remote_rules=False)
            results.append(result)
        except Exception as error:
            results.append(
                {
                    "ok": False,
                    "rule": {"name": rule["name"], "filename": rule["filename"]},
                    "error": str(error),
                }
            )

    success_count = sum(1 for result in results if result.get("ok"))
    failure_count = len(results) - success_count
    return {
        "ok": failure_count == 0 and (remote_update_result is None or remote_update_result["ok"]),
        "total": len(results),
        "success_count": success_count,
        "failure_count": failure_count,
        "results": results,
        "remote_update": remote_update_result,
    }


def get_merged_rule_names(rules):
    """Build (merged_names, ip_skip) where XIP rules are merged into X.

    If Direct.txt and DirectIP.txt both exist, DirectIP is merged into Direct.
    If only DirectIP.txt exists (no Direct), it stays standalone.
    """
    names = {r["name"] for r in rules}
    merged = set()
    ip_skip = set()
    for name in sorted(names):
        if name.endswith("IP") and name[:-2] in names:
            ip_skip.add(name)
        else:
            merged.add(name)
    return merged, ip_skip


def serialized_config_generation(generate):
    """Clash and Mobile share outputs. Lock before taking any input snapshot.

    The full Clash renderer can be called directly or by the rule converter.
    Keep this lock independent of SRS compilation and configuration edits.
    """
    @wraps(generate)
    def run(*args, **kwargs):
        with CONFIG_GENERATION_LOCK:
            return generate(*args, **kwargs)
    return run


def generation_failure(error):
    return {"ok": False, "status": "failed", "error": str(error)}


@serialized_config_generation
def generate_all_openclash_rules():
    results = []
    rules = list_rules()
    rule_snapshot = {rule["name"]: rule["content"] for rule in rules}
    converted_rules = {}
    combined_payload = []
    seen = set()
    skipped = []

    # Build merge map: XIP rules that should be merged into their base X
    _, ip_skip_rules = get_merged_rule_names(rules)

    for rule in rules:
        if rule["name"] in ip_skip_rules:
            results.append(
                {
                    "ok": True,
                    "rule": {"name": rule["name"], "filename": rule["filename"]},
                    "payload_count": 0,
                    "skipped": [],
                    "merged_into": rule["name"][:-2],
                }
            )
            continue

        try:
            rule_lines = get_snapshot_rule_lines(rule["name"], rule_snapshot)
            openclash = convert_to_openclash_yaml(rule_lines)
            converted_rules[rule["name"]] = openclash["payload"]

            for item in openclash["payload"]:
                item = target_openclash_rule(item, rule["name"])
                if item in seen:
                    continue
                seen.add(item)
                combined_payload.append(item)

            if openclash["skipped"]:
                skipped.append(
                    {
                        "rule": {"name": rule["name"], "filename": rule["filename"]},
                        "skipped": openclash["skipped"],
                    }
                )

            results.append(
                {
                    "ok": True,
                    "rule": {"name": rule["name"], "filename": rule["filename"]},
                    "payload_count": len(openclash["payload"]),
                    "skipped": openclash["skipped"],
                }
            )
        except Exception as error:
            results.append(
                {
                    "ok": False,
                    "rule": {"name": rule["name"], "filename": rule["filename"]},
                    "error": str(error),
                }
            )

    success_count = sum(1 for result in results if result.get("ok"))
    failure_count = len(results) - success_count
    combined_output = None
    full_config_result = None
    status = "failed"
    if failure_count == 0:
        output_path = OPENCLASH_DIR / OPENCLASH_ALL_FILENAME
        # Do not replace an existing full config with rule-only YAML before DNS
        # downloads/validation succeed. Retain the legacy output without a template.
        if installed_clash_variants():
            try:
                full_config_result = generate_full_openclash_config(rules_list=rules, converted_rules=converted_rules)
            except Exception as error:
                full_config_result = generation_failure(error)
            status = full_config_result["status"]
        else:
            write_text_file_atomic(output_path, dump_openclash_yaml(combined_payload))
            status = "success"
        if status != "failed":
            combined_output = {
                "path": full_config_result["path"] if full_config_result else str(output_path.relative_to(BASE_DIR)),
                "payload_count": len(combined_payload),
                "skipped": skipped,
            }

    return {
        "ok": status == "success",
        "status": status,
        "total": len(results),
        "success_count": success_count,
        "failure_count": failure_count,
        "results": results,
        "combined_output": combined_output,
        "full_config": full_config_result,
    }


def load_subscribe_config():
    """Read subscribe.json and return (providers list, global_user_agent)."""
    data = load_subscribe_data()
    try:
        data = validate_subscribe_data(data)
    except ValueError as error:
        raise ValueError(f"Invalid subscribe.json: {error}") from error
    return data["providers"], data.get("user_agent") or data.get("default_user_agent")


def load_subscribe_data():
    """Read the full editable subscription configuration for the web UI."""
    with SUBSCRIBE_LOCK:
        try:
            data = json.loads(SUBSCRIBE_PATH.read_text(encoding="utf-8-sig"))
        except FileNotFoundError:
            return {"user_agent": "", "providers": []}
        except (ValueError, OSError) as error:
            raise ValueError(f"Unable to read subscribe.json: {error}") from error

    if not isinstance(data, dict):
        raise ValueError("subscribe.json must contain a JSON object.")
    return data


def validate_subscribe_data(payload):
    """Validate editable subscription data while preserving supported extra fields."""
    if not isinstance(payload, dict):
        raise ValueError("Subscription configuration must be an object.")

    normalized = dict(payload)
    user_agent = payload.get("user_agent", "")
    if isinstance(user_agent, str):
        normalized_user_agent = user_agent.strip()
        if len(normalized_user_agent) > 1024:
            raise ValueError("User-Agent is too long.")
    elif isinstance(user_agent, list):
        if len(user_agent) > 20 or not all(isinstance(item, str) and item.strip() for item in user_agent):
            raise ValueError("User-Agent list must contain at most 20 non-empty strings.")
        normalized_user_agent = [item.strip() for item in user_agent]
    else:
        raise ValueError("User-Agent must be a string or a list of strings.")

    providers = payload.get("providers", [])
    if not isinstance(providers, list) or len(providers) > 100:
        raise ValueError("providers must be a list containing at most 100 items.")

    normalized_providers = []
    provider_names = set()
    for index, provider in enumerate(providers, start=1):
        if not isinstance(provider, dict):
            raise ValueError(f"Provider {index} must be an object.")

        name = provider.get("name", "")
        url = provider.get("url", "")
        if not isinstance(name, str) or not PROVIDER_NAME_PATTERN.fullmatch(name.strip()):
            raise ValueError(f"Provider {index} has an invalid name.")
        if not isinstance(url, str):
            raise ValueError(f"Provider {index} URL must be a string.")

        name = name.strip()
        url = url.strip()
        parsed_url = urlparse(url)
        if parsed_url.scheme not in ("http", "https") or not parsed_url.netloc:
            raise ValueError(f"Provider {index} URL must be a valid HTTP(S) URL.")
        if name in provider_names:
            raise ValueError(f"Provider name '{name}' is duplicated.")
        provider_names.add(name)

        interval = provider.get("interval", 86400)
        if isinstance(interval, bool):
            raise ValueError(f"Provider {index} interval must be a number.")
        try:
            interval = int(interval)
        except (TypeError, ValueError) as error:
            raise ValueError(f"Provider {index} interval must be a number.") from error
        if not 60 <= interval <= 2_592_000:
            raise ValueError(f"Provider {index} interval must be between 60 and 2592000 seconds.")

        use_for_ai = provider.get("use_for_ai", True)
        if not isinstance(use_for_ai, bool):
            raise ValueError(f"Provider {index} use_for_ai must be true or false.")

        use_for_latency = provider.get("use_for_latency", False)
        if not isinstance(use_for_latency, bool):
            raise ValueError(f"Provider {index} use_for_latency must be true or false.")

        use_for_residential = provider.get("use_for_residential", False)
        if not isinstance(use_for_residential, bool):
            raise ValueError(f"Provider {index} use_for_residential must be true or false.")

        use_for_dns = provider.get("use_for_dns", False)
        if not isinstance(use_for_dns, bool):
            raise ValueError(f"Provider {index} use_for_dns must be true or false.")

        use_for_hosts = provider.get("use_for_hosts", False)
        if not isinstance(use_for_hosts, bool):
            raise ValueError(f"Provider {index} use_for_hosts must be true or false.")

        surfing_prefix = provider.get("surfing_prefix", "Minor")
        if surfing_prefix not in ("Main", "Minor"):
            raise ValueError(f"Provider {index} surfing_prefix must be Main or Minor.")

        canonical_keys = {
            "name", "url", "interval", "use_for_ai", "use_for_latency",
            "use_for_residential", "use_for_dns", "use_for_hosts", "surfing_prefix",
        }
        normalized_provider = {
            "name": name,
            "url": url,
            "interval": interval,
            "use_for_ai": use_for_ai,
            "use_for_latency": use_for_latency,
            "use_for_residential": use_for_residential,
            "use_for_dns": use_for_dns,
            "use_for_hosts": use_for_hosts,
            "surfing_prefix": surfing_prefix,
        }
        normalized_provider.update(
            {key: value for key, value in provider.items() if key not in canonical_keys}
        )
        normalized_providers.append(normalized_provider)

    normalized["user_agent"] = normalized_user_agent
    normalized["providers"] = normalized_providers
    return normalized


def save_subscribe_data(data):
    """Atomically save the editable subscription configuration."""
    with SUBSCRIBE_LOCK:
        write_text_file_atomic(
            SUBSCRIBE_PATH,
            json.dumps(data, ensure_ascii=False, indent=2) + "\n",
        )


def download_provider_subscription(provider, global_user_agent=None):
    """Download a full Clash subscription only when DNS adaptation is enabled."""
    user_agent = provider.get("user_agent") or global_user_agent or "clash.meta"
    if isinstance(user_agent, list):
        user_agent = user_agent[0] if user_agent else "clash.meta"
    request = urllib.request.Request(
        validate_download_url(provider.get("url", "")),
        headers={"User-Agent": str(user_agent), "Accept": "application/yaml, text/yaml, */*"},
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            content = response.read(MAX_SUBSCRIPTION_BYTES + 1)
    except urllib.error.HTTPError as error:
        raise ValueError(f"下载订阅失败（HTTP {error.code}）。") from error
    except (OSError, urllib.error.URLError, TimeoutError) as error:
        # Do not expose subscription URLs/tokens in API errors.
        raise ValueError("下载订阅失败，请检查订阅地址及网络连接。") from error
    if len(content) > MAX_SUBSCRIPTION_BYTES:
        raise ValueError("订阅配置超过 10 MiB，无法提取 DNS。")
    try:
        return content.decode("utf-8-sig")
    except UnicodeDecodeError as error:
        raise ValueError("订阅不是 UTF-8 编码的 Clash/Mihomo 配置。") from error


def get_yaml_module():
    try:
        import yaml
    except ImportError as error:
        raise ValueError("配置解析需要 PyYAML，请重新构建 Docker 镜像或安装 requirements.txt。") from error
    return yaml


def is_local_loopback_dns_resolver(resolver):
    """Return True if a Clash/Mihomo DNS resolver points to a local loopback or unspecified address."""
    if not isinstance(resolver, str):
        return False
    endpoint = resolver.strip().partition("#")[0].strip()
    if not endpoint:
        return False
    host = None
    if "://" in endpoint:
        try:
            host = urlparse(endpoint).hostname
        except ValueError:
            return False
    else:
        stripped = endpoint.strip("[]")
        try:
            ip = ipaddress.ip_address(stripped)
            return ip.is_loopback or ip.is_unspecified
        except ValueError:
            pass
        try:
            host = urlparse(f"udp://{endpoint}").hostname
        except ValueError:
            return False
    if not host:
        return False
    normalized_host = host.strip("[]").rstrip(".").lower()
    if normalized_host == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(normalized_host)
    except ValueError:
        return False
    return ip.is_loopback or ip.is_unspecified


def extract_usable_dns_resolvers(raw_value):
    """Normalize a DNS resolver list and drop local loopback entries like 127.0.0.1:7874."""
    if raw_value is None:
        return []
    items = [raw_value] if isinstance(raw_value, str) else raw_value
    if not isinstance(items, list) or any(not isinstance(item, str) or not item.strip() for item in items):
        raise ValueError("订阅中没有有效的 DNS 服务器列表。")
    cleaned = list(dict.fromkeys(item.strip() for item in items))
    return [item for item in cleaned if not is_local_loopback_dns_resolver(item)]


def extract_subscription_node_domains(config):
    """Extract normalized non-IP server domains from inline subscription proxies."""
    proxies = config.get("proxies")
    if not isinstance(proxies, list) or not proxies:
        raise ValueError("订阅中没有内联节点，无法提取节点服务器域名。")
    domains = []
    seen = set()
    for proxy in proxies:
        if not isinstance(proxy, dict) or not isinstance(proxy.get("server"), str):
            raise ValueError("订阅节点缺少有效的 server 字段。")
        server = proxy["server"].strip().rstrip(".")
        try:
            ipaddress.ip_address(server.strip("[]"))
            continue
        except ValueError:
            pass
        try:
            domain = server.encode("idna").decode("ascii").lower()
        except UnicodeError as error:
            raise ValueError("订阅包含无效的节点服务器域名。") from error
        if len(domain) > 253 or not re.fullmatch(
            r"[a-z0-9](?:[a-z0-9_.-]*[a-z0-9])?", domain
        ) or any(not label or len(label) > 63 for label in domain.split(".")):
            raise ValueError("订阅包含无效的节点服务器域名。")
        if domain not in seen:
            seen.add(domain)
            domains.append(domain)
    return domains


def _normalize_host_entry_key(key):
    if not isinstance(key, str) or not key.strip() or any(ch in key for ch in ("\r", "\n", "\x00")):
        raise ValueError("订阅 hosts 包含无效的域名键。")
    cleaned = key.strip()
    prefix = ""
    if cleaned.startswith(("+.", "*.", ".")):
        prefix = cleaned[:2] if cleaned.startswith(("+.", "*.")) else "."
        body = cleaned[len(prefix) :].rstrip(".")
    else:
        body = cleaned.rstrip(".")
    if not body:
        raise ValueError("订阅 hosts 包含无效的域名键。")
    try:
        normalized_body = body.encode("idna").decode("ascii").lower()
    except UnicodeError as error:
        raise ValueError("订阅 hosts 包含无效的域名键。") from error
    return f"{prefix}{normalized_body}"


def _host_key_matches_domain(host_key, domain):
    if host_key == domain:
        return True
    if host_key.startswith("+."):
        suffix = host_key[2:]
        return domain == suffix or domain.endswith("." + suffix)
    if host_key.startswith("*."):
        suffix = host_key[2:]
        return domain.endswith("." + suffix) and domain.count(".") == suffix.count(".") + 1
    if host_key.startswith("."):
        suffix = host_key[1:]
        return domain.endswith("." + suffix)
    return False


def _normalize_host_entry_value(value):
    if isinstance(value, str):
        cleaned = value.strip()
        if not cleaned or any(ch in cleaned for ch in ("\r", "\n", "\x00")):
            raise ValueError("订阅 hosts 包含无效的映射目标。")
        return cleaned
    if isinstance(value, list) and value:
        cleaned_list = []
        for item in value:
            if not isinstance(item, str) or not item.strip() or any(ch in item for ch in ("\r", "\n", "\x00")):
                raise ValueError("订阅 hosts 包含无效的映射目标列表。")
            cleaned_list.append(item.strip())
        deduped = list(dict.fromkeys(cleaned_list))
        return deduped[0] if len(deduped) == 1 else deduped
    raise ValueError("订阅 hosts 的映射值必须是非空字符串或字符串数组。")


def _host_value_as_set(value):
    if isinstance(value, list):
        return {str(item).strip().lower() for item in value}
    return {str(value).strip().lower()}


def extract_subscription_hosts_policy(content):
    """Extract subscription hosts entries matching inline proxy server domains."""
    yaml = get_yaml_module()
    try:
        config = yaml.safe_load(content)
    except yaml.YAMLError as error:
        raise ValueError("订阅不是有效的 Clash/Mihomo YAML 配置。") from error
    if not isinstance(config, dict) or not isinstance(config.get("hosts"), dict) or not config["hosts"]:
        raise ValueError("订阅中没有 hosts 映射，请确认该机场订阅包含 hosts 字段。")
    node_domains = extract_subscription_node_domains(config)
    if not node_domains:
        return {}
    matched = {}
    for raw_key, raw_value in config["hosts"].items():
        host_key = _normalize_host_entry_key(raw_key)
        if not any(_host_key_matches_domain(host_key, domain) for domain in node_domains):
            continue
        normalized_value = _normalize_host_entry_value(raw_value)
        if host_key in matched and _host_value_as_set(matched[host_key]) != _host_value_as_set(normalized_value):
            raise ValueError(f"订阅 hosts 中域名「{host_key}」存在冲突映射。")
        matched[host_key] = normalized_value
    if not matched:
        raise ValueError("订阅 hosts 中没有匹配任何节点服务器域名的条目。")
    return matched


def extract_subscription_dns_policy(content):
    """Map inline node server domains to the subscription's DNS resolvers."""
    yaml = get_yaml_module()
    try:
        config = yaml.safe_load(content)
    except yaml.YAMLError as error:
        raise ValueError("订阅不是有效的 Clash/Mihomo YAML 配置。") from error
    if not isinstance(config, dict) or not isinstance(config.get("dns"), dict):
        raise ValueError("订阅中没有 DNS，请使用包含 dns 的完整 Clash/Mihomo 配置。")
    dns = config["dns"]
    raw_proxy_ns = dns.get("proxy-server-nameserver")
    raw_ns = dns.get("nameserver")
    resolvers = extract_usable_dns_resolvers(raw_proxy_ns) if raw_proxy_ns else []
    if not resolvers and raw_ns:
        resolvers = extract_usable_dns_resolvers(raw_ns)
    if not resolvers:
        if raw_proxy_ns or raw_ns:
            raise ValueError("订阅 DNS 仅包含本机环回地址（如 127.0.0.1），无法用于 DNS 下发。")
        raise ValueError("订阅中没有有效的 DNS 服务器列表。")
    domains = extract_subscription_node_domains(config)
    return {domain: list(resolvers) for domain in domains}


def get_provider_config_path(provider):
    """Keep airport YAML files inside config/providers with their original names."""
    name = provider.get("name", "")
    if not isinstance(name, str) or not name.strip() or re.search(r'[\\/:*?"<>|\x00-\x1f]', name):
        raise ValueError("机场名称不能用于配置文件名，请移除斜杠等文件名特殊字符。")
    config_dir = SUBSCRIBE_PATH.parent.resolve()
    providers_dir = (config_dir / "providers").resolve()
    path = providers_dir / f"{name}.yaml"
    reserved_names = {
        TEMPLATE_PATH.name.casefold(),
        get_clashmihomo_template_path().name.casefold(),
        "template.yaml",
    }
    if (providers_dir.parent != config_dir or path.resolve().parent != providers_dir
            or path.name.casefold() in reserved_names):
        raise ValueError("机场配置文件名与模板冲突或超出 config/providers 目录。")
    return path


def migrate_provider_config_file(provider):
    """Move an old airport cache only when the new location has no file."""
    path = get_provider_config_path(provider)
    if path.exists():
        return path
    config_dir = SUBSCRIBE_PATH.parent.resolve()
    old_path = config_dir / path.name
    if old_path.is_file() and old_path.resolve().parent == config_dir:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            old_path.rename(path)
        except OSError as error:
            raise ValueError(f"无法将旧配置 {path.name} 迁移到 config/providers 目录。") from error
    return path


def load_provider_subscription_policies(provider, global_user_agent=None, *, need_dns=False, need_hosts=False):
    """Fetch or fall back to cached subscription YAML once and extract requested policies."""
    path = migrate_provider_config_file(provider)

    def extract_requested(content):
        dns_policy = extract_subscription_dns_policy(content) if need_dns else {}
        hosts_policy = extract_subscription_hosts_policy(content) if need_hosts else {}
        return dns_policy, hosts_policy

    try:
        content = download_provider_subscription(provider, global_user_agent)
        dns_policy, hosts_policy = extract_requested(content)
    except (ValueError, OSError) as online_error:
        if not path.is_file():
            raise ValueError(f"在线配置不可用（{online_error}），且本地文件 {path.name} 不存在。") from online_error
        try:
            if path.stat().st_size > MAX_SUBSCRIPTION_BYTES:
                raise ValueError("本地配置超过 10 MiB。")
            dns_policy, hosts_policy = extract_requested(path.read_text(encoding="utf-8-sig"))
        except (ValueError, OSError) as local_error:
            raise ValueError(f"在线配置不可用（{online_error}），本地文件 {path.name} 也无法使用（{local_error}）。") from local_error
        return dns_policy, hosts_policy, {"source": "local", "file": path.name, "fallback_reason": str(online_error)}
    try:
        write_text_file_atomic(path, content)
    except OSError as error:
        raise ValueError(f"已获取在线配置，但无法保存本地文件 {path.name}。") from error
    return dns_policy, hosts_policy, {"source": "download", "file": path.name}


def load_provider_dns_policy(provider, global_user_agent=None):
    """Refresh a usable YAML cache, or read it when the online config is unavailable."""
    dns_policy, _, source_info = load_provider_subscription_policies(
        provider, global_user_agent, need_dns=True, need_hosts=False
    )
    return dns_policy, source_info


def apply_provider_dns_policy(full_yaml, providers, global_user_agent=None):
    """Merge exact node-domain policies; keep unselected output byte-identical."""
    incoming, info = collect_provider_dns_policy(providers, global_user_agent)
    return merge_provider_dns_policy(full_yaml, incoming), info


def collect_provider_dns_policy(providers, global_user_agent=None):
    """Collect one snapshot of the subscription DNS policies across opted-in providers."""
    selected = [provider for provider in providers if provider.get("use_for_dns", False) is True]
    incoming = {}
    adapted = []
    if not selected:
        return incoming, {"dns_policy_count": 0, "dns_providers": adapted}

    def fetch_one(provider):
        try:
            return load_provider_dns_policy(provider, global_user_agent), None
        except ValueError as error:
            return None, error

    if len(selected) == 1:
        fetched = [fetch_one(selected[0])]
    else:
        with ThreadPoolExecutor(max_workers=min(DNS_FETCH_WORKERS, len(selected))) as pool:
            fetched = list(pool.map(fetch_one, selected))

    for provider, (loaded, error) in zip(selected, fetched):
        name = provider.get("name", "Unknown")
        if error is not None:
            raise ValueError(f"机场「{name}」DNS 下发失败：{error}") from error
        policy, source_info = loaded
        for domain, resolvers in policy.items():
            if domain in incoming and set(incoming[domain]) != set(resolvers):
                raise ValueError(f"机场「{name}」DNS 策略冲突：多个机场对同一节点域名指定了不同 DNS。")
            incoming[domain] = resolvers
        adapted.append({"name": name, "domain_count": len(policy), **source_info})
    return incoming, {"dns_policy_count": len(incoming), "dns_providers": adapted}


def collect_provider_subscription_policies(providers, global_user_agent=None):
    """Collect DNS and Clash hosts policies in one download pass per opted-in provider."""
    selected = [
        (provider, provider.get("use_for_dns", False) is True, provider.get("use_for_hosts", False) is True)
        for provider in providers
        if provider.get("use_for_dns", False) is True or provider.get("use_for_hosts", False) is True
    ]
    incoming_dns = {}
    incoming_hosts = {}
    target_dns = {}
    dns_adapted = []
    hosts_adapted = []
    if not selected:
        return incoming_dns, incoming_hosts, target_dns, {
            "dns_policy_count": 0,
            "dns_providers": dns_adapted,
            "hosts_policy_count": 0,
            "hosts_providers": hosts_adapted,
        }

    def fetch_one(item):
        provider, need_dns, need_hosts = item
        try:
            if need_dns and not need_hosts:
                dns_policy, source_info = load_provider_dns_policy(provider, global_user_agent)
                return (dns_policy, {}, source_info), None
            return load_provider_subscription_policies(
                provider, global_user_agent, need_dns=need_dns, need_hosts=need_hosts
            ), None
        except ValueError as error:
            return None, error

    if len(selected) == 1:
        fetched = [fetch_one(selected[0])]
    else:
        with ThreadPoolExecutor(max_workers=min(DNS_FETCH_WORKERS, len(selected))) as pool:
            fetched = list(pool.map(fetch_one, selected))

    for (provider, need_dns, need_hosts), (loaded, error) in zip(selected, fetched):
        name = provider.get("name", "Unknown")
        if error is not None:
            label = "DNS/Hosts" if (need_dns and need_hosts) else ("DNS" if need_dns else "Hosts")
            raise ValueError(f"机场「{name}」{label} 下发失败：{error}") from error
        dns_policy, hosts_policy, source_info = loaded
        if need_dns:
            for domain, resolvers in dns_policy.items():
                if domain in incoming_dns and set(incoming_dns[domain]) != set(resolvers):
                    raise ValueError(f"机场「{name}」DNS 策略冲突：多个机场对同一节点域名指定了不同 DNS。")
                incoming_dns[domain] = resolvers
            dns_adapted.append({"name": name, "domain_count": len(dns_policy), **source_info})
        if need_hosts:
            for host_key, target in hosts_policy.items():
                if host_key in incoming_hosts and _host_value_as_set(incoming_hosts[host_key]) != _host_value_as_set(target):
                    raise ValueError(f"机场「{name}」Hosts 策略冲突：多个机场对同一节点域名「{host_key}」指定了不同映射。")
                incoming_hosts[host_key] = target
            # Keep the provider boundary here. All node domains in one subscription
            # receive the same resolver list. Hosts-only aliases keep template DNS.
            resolvers = next(iter(dns_policy.values()), [])
            for domain in _extract_host_target_domains(hosts_policy):
                if domain in target_dns and set(target_dns[domain]) != set(resolvers):
                    raise ValueError(f"机场「{name}」Hosts 目标域名「{domain}」的 DNS 策略与其他机场冲突。")
                target_dns[domain] = resolvers
            hosts_adapted.append({"name": name, "host_count": len(hosts_policy), **source_info})

    return incoming_dns, incoming_hosts, target_dns, {
        "dns_policy_count": len(incoming_dns),
        "dns_providers": dns_adapted,
        "hosts_policy_count": len(incoming_hosts),
        "hosts_providers": hosts_adapted,
    }


def extract_dns_listen_port(dns_config):
    """Extract a valid port from Clash dns.listen (e.g. '0.0.0.0:7874' -> 7874)."""
    if not isinstance(dns_config, dict):
        return None
    raw_listen = dns_config.get("listen")
    if not isinstance(raw_listen, str):
        return None
    listen = raw_listen.strip()
    if not listen:
        return None
    if listen.startswith("["):
        _, sep, port_str = listen.rpartition("]:")
    else:
        if listen.count(":") != 1:
            return None
        _, sep, port_str = listen.rpartition(":")
    if not sep or not port_str.isdigit():
        return None
    port = int(port_str)
    if not (1 <= port <= 65535):
        return None
    return port


def _extract_host_target_domains(incoming_hosts):
    """Extract normalized non-IP domain targets from a hosts mapping (e.g. alias -> real domain)."""
    targets = []
    seen = set()
    for value in incoming_hosts.values():
        items = [value] if isinstance(value, str) else (value if isinstance(value, list) else [])
        for raw in items:
            if not isinstance(raw, str):
                continue
            candidate = raw.strip().rstrip(".")
            if not candidate:
                continue
            try:
                ipaddress.ip_address(candidate.strip("[]"))
                continue
            except ValueError:
                pass
            if candidate.startswith("rule-set:") or "/" in candidate or ":" in candidate:
                continue
            try:
                domain = candidate.encode("idna").decode("ascii").lower()
            except UnicodeError:
                continue
            if domain not in seen:
                seen.add(domain)
                targets.append(domain)
    return targets


def _extract_direct_proxy_names(config):
    """Return names of proxies explicitly defined with type: direct in the template."""
    if not isinstance(config, dict):
        return set()
    proxies = config.get("proxies")
    if not isinstance(proxies, list):
        return set()
    return {
        proxy["name"].strip()
        for proxy in proxies
        if isinstance(proxy, dict)
        and proxy.get("type") == "direct"
        and isinstance(proxy.get("name"), str)
        and proxy["name"].strip()
    }


def _is_proxy_tagged_dns_resolver(resolver, direct_proxy_names=None):
    """Return True if a DNS resolver routes through a non-direct proxy/group fragment."""
    fragment = resolver.partition("#")[2].split("&", 1)[0]
    if not fragment or "=" in fragment:
        return False
    allowed = {"DIRECT", "h3", "skip-cert-verify", "disable-ipv4", "disable-ipv6"}
    if direct_proxy_names:
        allowed |= direct_proxy_names
    return fragment not in allowed


def _nameserver_uses_proxy(dns_config, direct_proxy_names=None):
    """Return True if dns.nameserver contains any entry routed through a proxy group."""
    raw = dns_config.get("nameserver")
    if not raw:
        return False
    items = [raw] if isinstance(raw, str) else (raw if isinstance(raw, list) else [])
    return any(
        isinstance(item, str) and item.strip() and _is_proxy_tagged_dns_resolver(item.strip(), direct_proxy_names)
        for item in items
    )


def _extract_direct_dns_resolvers(dns_config, direct_proxy_names=None):
    """Return usable direct DNS resolvers from the template (excluding loopback and proxy-tagged entries)."""
    for field in ("proxy-server-nameserver", "nameserver", "default-nameserver"):
        raw = dns_config.get(field)
        if not raw:
            continue
        items = [raw] if isinstance(raw, str) else (raw if isinstance(raw, list) else [])
        direct = []
        for item in items:
            if not isinstance(item, str) or not item.strip():
                continue
            cleaned = item.strip()
            if is_local_loopback_dns_resolver(cleaned):
                continue
            if _is_proxy_tagged_dns_resolver(cleaned, direct_proxy_names):
                continue
            if cleaned not in direct:
                direct.append(cleaned)
        if direct:
            return direct
    return []


def merge_provider_hosts_policy(full_yaml, incoming_hosts, target_dns=None):
    """Merge extracted subscription node hosts into root-level Clash hosts and DNS rules."""
    if not incoming_hosts:
        return full_yaml
    yaml = get_yaml_module()
    try:
        config = yaml.safe_load(full_yaml)
        root = yaml.compose(full_yaml, Loader=yaml.SafeLoader)
    except yaml.YAMLError as error:
        raise ValueError("生成配置的 YAML 无效，无法合并 Hosts 策略。") from error
    if not isinstance(config, dict):
        raise ValueError("生成配置的 YAML 顶层必须是映射。")
    dns = config.get("dns")
    if isinstance(dns, dict) and dns.get("use-hosts") is False:
        raise ValueError("Hosts 下发需要在模板中启用 dns.use-hosts（或省略以使用默认值 true）。")
    raw_hosts = config.get("hosts")
    if raw_hosts is not None and not isinstance(raw_hosts, dict):
        raise ValueError("模板中的 hosts 必须是映射。")
    existing = dict(raw_hosts) if isinstance(raw_hosts, dict) else {}
    existing_by_lower = {str(k).strip().lower(): (k, v) for k, v in existing.items()}

    added_keys = []
    for host_key, target in incoming_hosts.items():
        lower_key = host_key.lower()
        if lower_key in existing_by_lower:
            _, existing_val = existing_by_lower[lower_key]
            if _host_value_as_set(existing_val) != _host_value_as_set(target):
                raise ValueError(f"下发 Hosts 与模板中已有的「{host_key}」映射冲突。")
            continue
        existing[host_key] = target
        existing_by_lower[lower_key] = (host_key, target)
        added_keys.append(host_key)

    dns_modified = False
    added_loopback_policy = False
    has_other_policy = False
    target_domains = _extract_host_target_domains(incoming_hosts)
    direct_proxy_names = _extract_direct_proxy_names(config)
    if isinstance(dns, dict) and dns.get("enable") is True:
        # 1) Keep BOTH host keys and domain-type alias targets out of Fake-IP:
        #    Mihomo's withHosts middleware rewrites A -> B before withFakeIP runs,
        #    so B must also match fake-ip-filter or Fake-IP (198.18.x.x) is returned.
        if dns.get("enhanced-mode") == "fake-ip" or "fake-ip-filter" in dns:
            raw_filter = dns.get("fake-ip-filter")
            if raw_filter is None:
                fake_ip_filter = []
            elif isinstance(raw_filter, list):
                fake_ip_filter = list(raw_filter)
            else:
                raise ValueError("模板中的 fake-ip-filter 必须是列表。")
            existing_filter_lower = {str(item).strip().lower() for item in fake_ip_filter}
            filter_added = False
            for filter_domain in [*incoming_hosts.keys(), *target_domains]:
                if filter_domain.lower() not in existing_filter_lower:
                    fake_ip_filter.append(filter_domain)
                    existing_filter_lower.add(filter_domain.lower())
                    filter_added = True
            if filter_added:
                dns["fake-ip-filter"] = fake_ip_filter
                dns_modified = True

        # 2) After hosts rewrites A to B, the regular resolver looks up B.
        #    Only Hosts-only aliases need the template's proxy-loop safeguard.
        target_dns = target_dns or {}
        direct_resolvers = []
        if target_domains and (dns.get("fallback") or _nameserver_uses_proxy(dns, direct_proxy_names)):
            direct_resolvers = _extract_direct_dns_resolvers(dns, direct_proxy_names)
        if target_domains and (direct_resolvers or any(target_dns.values())):
            ns_policy = dns.get("nameserver-policy")
            if ns_policy is None:
                ns_policy = {}
            if not isinstance(ns_policy, dict):
                raise ValueError("模板中的 nameserver-policy 必须是映射。")
            existing_targets = {str(k).strip().rstrip(".").lower(): v for k, v in ns_policy.items()}
            for domain in target_domains:
                dedicated = target_dns.get(domain)
                resolvers = dedicated or direct_resolvers
                if not resolvers:
                    continue
                if domain in existing_targets:
                    current = existing_targets[domain]
                    current = [current] if isinstance(current, str) else current
                    if dedicated and (not isinstance(current, list) or
                                      not all(isinstance(r, str) for r in current) or
                                      set(current) != set(dedicated)):
                        raise ValueError(f"Hosts 目标域名「{domain}」的 DNS 策略与模板冲突。")
                    continue
                ns_policy[domain] = list(resolvers)
                dns_modified = True
            if ns_policy:
                dns["nameserver-policy"] = ns_policy

        # 3) Route host-mapped node domains to Mihomo's own dns.listen port so
        #    proxy-server-nameserver hits top-level hosts (Mihomo Issue #3478).
        listen_port = extract_dns_listen_port(dns)
        if listen_port is not None:
            loopback_resolver = f"udp://127.0.0.1:{listen_port}"
            raw_policy = dns.get("proxy-server-nameserver-policy")
            if raw_policy is None:
                existing_policy = {}
            elif isinstance(raw_policy, dict):
                existing_policy = dict(raw_policy)
            else:
                raise ValueError("模板中的 proxy-server-nameserver-policy 必须是映射。")
            existing_policy_by_lower = {str(k).strip().lower(): k for k in existing_policy}
            incoming_lower = {k.lower() for k in incoming_hosts}
            has_other_policy = any(str(k).strip().lower() not in incoming_lower for k in existing_policy)
            policy_changed = False
            for host_key in incoming_hosts:
                lower_key = host_key.lower()
                if lower_key in existing_policy_by_lower:
                    orig_key = existing_policy_by_lower[lower_key]
                    current = existing_policy[orig_key]
                    current_list = [current] if isinstance(current, str) else current
                    if current_list == [loopback_resolver]:
                        continue
                    existing_policy[orig_key] = [loopback_resolver]
                    policy_changed = True
                else:
                    existing_policy[host_key] = [loopback_resolver]
                    existing_policy_by_lower[lower_key] = host_key
                    policy_changed = True
            if policy_changed:
                dns["proxy-server-nameserver-policy"] = existing_policy
                if not dns.get("proxy-server-nameserver"):
                    baseline = dns.get("nameserver") or dns.get("default-nameserver")
                    if baseline:
                        dns["proxy-server-nameserver"] = baseline
                dns_modified = True
                added_loopback_policy = True

    if not added_keys and not dns_modified:
        return full_yaml

    if added_keys:
        base_hosts = {k: v for k, v in existing.items() if k not in added_keys}
        new_hosts = {k: existing[k] for k in added_keys}
        lines = ["hosts:"]
        if base_hosts:
            base_dumped = yaml.safe_dump(base_hosts, allow_unicode=True, sort_keys=False)
            lines.extend(f"  {line}" for line in base_dumped.splitlines())
        lines.append("  # Hosts 下发：为下列节点域名指定映射。")
        new_dumped = yaml.safe_dump(new_hosts, allow_unicode=True, sort_keys=False)
        lines.extend(f"  {line}" for line in new_dumped.splitlines())
        replacement = "\n".join(lines) + "\n"

        hosts_pair = next(((key, value) for key, value in root.value if key.value == "hosts"), None)
        if hosts_pair is not None:
            hosts_key, hosts_value = hosts_pair
            if hosts_value.flow_style:
                replacement = replacement.rstrip("\n")
            full_yaml = full_yaml[:hosts_key.start_mark.index] + replacement + full_yaml[hosts_value.end_mark.index:]
        else:
            dns_pair = next(((key, value) for key, value in root.value if key.value == "dns"), None)
            if dns_pair is not None:
                insert_at = dns_pair[0].start_mark.index
                full_yaml = full_yaml[:insert_at] + replacement + "\n" + full_yaml[insert_at:]
            else:
                full_yaml = replacement + "\n" + full_yaml

    if dns_modified:
        root = yaml.compose(full_yaml, Loader=yaml.SafeLoader)
        dns_key, dns_value = next((key, value) for key, value in root.value if key.value == "dns")
        dns_replacement = yaml.safe_dump({"dns": dns}, allow_unicode=True, sort_keys=False)
        if added_loopback_policy:
            policy_comment = (
                "# DNS / Hosts 下发：为节点域名指定解析服务器（Hosts 节点走本机 DNS 以命中 hosts）。"
                if has_other_policy
                else "# Hosts 下发：节点域名走本机 DNS 监听端口以命中 hosts。"
            )
            dns_replacement = dns_replacement.replace(
                "\n  proxy-server-nameserver-policy:",
                f"\n  {policy_comment}\n  proxy-server-nameserver-policy:",
                1,
            )
        elif "proxy-server-nameserver-policy" in dns:
            dns_replacement = dns_replacement.replace(
                "\n  proxy-server-nameserver-policy:",
                "\n  # DNS 下发：为下列节点域名指定解析服务器。\n  proxy-server-nameserver-policy:",
                1,
            )
        if dns_value.flow_style:
            dns_replacement = dns_replacement.rstrip("\n")
        full_yaml = full_yaml[:dns_key.start_mark.index] + dns_replacement + full_yaml[dns_value.end_mark.index:]

    try:
        yaml.safe_load(full_yaml)
    except yaml.YAMLError as error:
        raise ValueError("Hosts 合并后的 YAML 无效，请检查模板格式。") from error
    return full_yaml


def merge_provider_dns_policy(full_yaml, incoming):
    if not incoming:
        return full_yaml
    yaml = get_yaml_module()
    try:
        config = yaml.safe_load(full_yaml)
        root = yaml.compose(full_yaml, Loader=yaml.SafeLoader)
    except yaml.YAMLError as error:
        raise ValueError("生成配置的 YAML 无效，无法合并 DNS 策略。") from error
    dns = config.get("dns") if isinstance(config, dict) else None
    if not isinstance(dns, dict) or dns.get("enable") is not True:
        raise ValueError("DNS 下发需要在模板中启用 dns.enable。")
    existing = dns.get("proxy-server-nameserver-policy", {})
    if not isinstance(existing, dict):
        raise ValueError("模板中的 proxy-server-nameserver-policy 必须是映射。")
    existing = dict(existing)
    group_names = {group.get("name") for group in config.get("proxy-groups", []) if isinstance(group, dict)}
    proxy_names = {proxy.get("name") for proxy in config.get("proxies", []) if isinstance(proxy, dict)}
    for domain, resolvers in incoming.items():
        for resolver in resolvers:
            # Subscription-only proxy group names cannot be carried into our template.
            fragment = resolver.partition("#")[2].split("&", 1)[0]
            if fragment and "=" not in fragment and fragment not in {
                "DIRECT", "RULES", "h3", "skip-cert-verify", "disable-ipv4", "disable-ipv6"
            } | group_names | proxy_names:
                raise ValueError("订阅 DNS 引用了生成配置中不存在的代理或接口，请使用直连 DNS 地址。")
        if domain in existing:
            current = existing[domain]
            if isinstance(current, str):
                current = [current]
            if not isinstance(current, list) or set(current) != set(resolvers):
                raise ValueError("下发 DNS 与模板中已有的节点域名 DNS 策略冲突。")
        existing[domain] = resolvers
    dns["proxy-server-nameserver-policy"] = existing
    if not dns.get("proxy-server-nameserver"):
        baseline = dns.get("nameserver") or dns.get("default-nameserver")
        if not baseline:
            raise ValueError("模板需配置 proxy-server-nameserver 或 nameserver，避免改变其他机场的解析。")
        dns["proxy-server-nameserver"] = baseline
    # Replace only the generated DNS section; preserve the rest of the configuration.
    dns_key, dns_value = next((key, value) for key, value in root.value if key.value == "dns")
    replacement = yaml.safe_dump({"dns": dns}, allow_unicode=True, sort_keys=False)
    replacement = replacement.replace(
        "\n  proxy-server-nameserver-policy:",
        "\n  # DNS 下发：为下列节点域名指定解析服务器。\n  proxy-server-nameserver-policy:",
        1,
    )
    if dns_value.flow_style:
        replacement = replacement.rstrip("\n")
    full_yaml = full_yaml[:dns_key.start_mark.index] + replacement + full_yaml[dns_value.end_mark.index:]
    try:
        yaml.safe_load(full_yaml)
    except yaml.YAMLError as error:
        raise ValueError("DNS 合并后的 YAML 无效，请检查模板中的 YAML 锚点引用。") from error
    return full_yaml


def generate_proxy_providers_yaml(providers, global_user_agent=None):
    """Generate proxy-providers YAML section from subscribe.json providers list."""

    lines = [
        "# ===== 代理提供商（自动生成，编辑 config/subscribe.json 修改）=====",
    ]

    # If there's a global UA, define it once as a YAML anchor
    ua_anchor = None
    if global_user_agent:
        ua_list = global_user_agent if isinstance(global_user_agent, list) else [global_user_agent]
        ua_anchor = "x-ua"
        lines.append(f"{ua_anchor}: &{ua_anchor}")
        lines.append(f"  header:")
        lines.append(f"    User-Agent:")
        for ua in ua_list:
            lines.append(f"      - {dump_yaml_value(ua)}")
        lines.append("")

    lines.append("proxy-providers:")

    for p in providers:
        name = p.get("name", "Unknown")
        url = str(p.get("url", ""))
        interval = int(p.get("interval", 86400))
        hc = p.get("health_check")
        override = p.get("override", {})

        lines.append(f"  {dump_yaml_value(name)}:")

        # If provider has its own UA, write inline; otherwise use anchor
        custom_ua = p.get("user_agent")
        if ua_anchor and not custom_ua:
            lines.append(f"    <<: *{ua_anchor}")
        elif custom_ua:
            ua_list = custom_ua if isinstance(custom_ua, list) else [custom_ua]
            lines.append(f"    header:")
            lines.append(f"      User-Agent:")
            for ua in ua_list:
                lines.append(f"        - {dump_yaml_value(ua)}")

        lines.append(f"    type: http")
        lines.append(f"    interval: {interval}")

        # Health check (only when explicitly configured)
        if isinstance(hc, dict) and hc.get("enable", True):
            hc_url = dump_yaml_value(
                hc.get("url", "https://www.gstatic.com/generate_204")
            )
            hc_interval = int(hc.get("interval", 300))
            lines.append(f"    health-check:")
            lines.append(f"      enable: true")
            lines.append(f"      url: {hc_url}")
            lines.append(f"      interval: {hc_interval}")

        # Override (e.g. additional-prefix)
        if override:
            lines.append(f"    override:")
            for k, v in override.items():
                # Normalize underscores to hyphens for OpenClash YAML keys
                yaml_key = k.replace("_", "-")
                lines.append(f"      {dump_yaml_value(yaml_key)}: {dump_yaml_value(v)}")

        # Path and URL - keep Unicode characters, only strip forbidden path chars
        safe_name = re.sub(r'[\\/:*?"<>|]', '_', name)
        lines.append(f"    path: {dump_yaml_value(f'./proxies/{safe_name}.yaml')}")
        lines.append(f"    url: {dump_yaml_value(url)}")

    return "\n".join(lines) + "\n"


def ensure_country_filter_file():
    """Provision AI country defaults without replacing edits."""
    if not COUNTRY_FILTER_PATH.exists():
        write_text_file_atomic(
            COUNTRY_FILTER_PATH,
            json.dumps(DEFAULT_COUNTRY_FILTER, ensure_ascii=False, indent=2) + "\n",
        )


def get_country_node_filters():
    """Reload enabled country names and filters in the configured order."""
    ensure_country_filter_file()
    try:
        config = json.loads(COUNTRY_FILTER_PATH.read_text(encoding="utf-8-sig"))
    except (ValueError, OSError) as error:
        raise ValueError("无法读取 country_filter.json，请检查文件和 JSON 格式。") from error
    countries = config.get("countries") if isinstance(config, dict) else None
    if not isinstance(countries, list):
        raise ValueError("country_filter.json 中 countries 必须是数组。")
    names = set()
    filters = []
    for index, country in enumerate(countries, 1):
        prefix = f"country_filter.json 中第 {index} 个国家"
        if not isinstance(country, dict):
            raise ValueError(f"{prefix}必须是对象。")
        name = country.get("name")
        if not isinstance(name, str) or not PROVIDER_NAME_PATTERN.fullmatch(name.strip()):
            raise ValueError(f"{prefix}的 name 不能为空或包含 YAML 特殊字符。")
        name = name.strip()
        if name in names:
            raise ValueError(f"{prefix}的 name 重复：{name}。")
        names.add(name)
        enabled = country.get("enabled", True)
        if not isinstance(enabled, bool):
            raise ValueError(f"{prefix}的 enabled 必须是 true 或 false。")
        node_filter = country.get("filter")
        if (not isinstance(node_filter, str) or not node_filter.strip()
                or "\n" in node_filter or "\r" in node_filter):
            raise ValueError(f"{prefix}的 filter 必须是非空单行正则表达式。")
        try:
            re.compile(node_filter)
            re.compile(scope_country_filter(node_filter))
        except re.error as error:
            raise ValueError(f"{prefix}的 filter 正则表达式无效。") from error
        if enabled:
            filters.append((name, node_filter))
    return filters


def scope_country_filter(node_filter):
    """Keep leading regex flags scoped when joining country alternatives."""
    flags = re.match(r"^\(\?([aiLmsux]+)\)", node_filter)
    if flags:
        return f"(?{flags[1]}:{scope_country_filter(node_filter[flags.end():])})"
    return f"(?:{node_filter})"


def get_provider_country_groups(providers, country_filters=None):
    """Return (group_name, provider_name, filter) tuples for every airport/country pair."""
    if not providers:
        return []
    if country_filters is None:
        country_filters = get_country_node_filters()
    return [
        (f"{provider.get('name', 'Unknown')}·{country}", provider.get("name", "Unknown"), node_filter)
        for provider in providers
        for country, node_filter in country_filters
    ]


def get_ai_providers(providers):
    """Return providers enabled for the AI policy group (enabled by default)."""
    return [provider for provider in providers if provider.get("use_for_ai", True)]


def ensure_residential_filter_file():
    """Provision editable defaults on fresh installations without replacing edits."""
    if not RESIDENTIAL_FILTER_PATH.exists():
        write_text_file_atomic(
            RESIDENTIAL_FILTER_PATH,
            json.dumps(DEFAULT_RESIDENTIAL_FILTER, ensure_ascii=False, indent=2) + "\n",
        )


def get_residential_node_filter():
    ensure_residential_filter_file()
    try:
        config = json.loads(RESIDENTIAL_FILTER_PATH.read_text(encoding="utf-8-sig"))
    except (ValueError, OSError) as error:
        raise ValueError("无法读取 residential_filter.json，请检查文件和 JSON 格式。") from error
    keywords = config.get("keywords") if isinstance(config, dict) else None
    if not isinstance(keywords, list) or not keywords or any(
        not isinstance(keyword, str) or not keyword.strip() or "\n" in keyword or "\r" in keyword
        for keyword in keywords
    ):
        raise ValueError("residential_filter.json 中 keywords 必须是非空字符串数组。")
    keywords = list(dict.fromkeys(keyword.strip() for keyword in keywords))
    return "(?i:" + "|".join(re.escape(keyword) for keyword in keywords) + ")"


def get_residential_providers(providers):
    return [provider for provider in providers if provider.get("use_for_residential", False)]


def get_provider_residential_groups(providers):
    """Return one residential group per opted-in provider matching only keywords."""
    selected = get_residential_providers(providers)
    if not selected:
        return []
    node_filter = get_residential_node_filter()
    return [(f"{provider.get('name', 'Unknown')}·家宽", provider.get("name", "Unknown"), node_filter)
            for provider in selected]


def generate_provider_country_groups_yaml(providers, url_test_config, country_filters=None):
    """Generate latency-test groups that filter one provider to one country/region."""
    groups = get_provider_country_groups(providers, country_filters)
    lines = []
    for index, (group_name, provider_name, node_filter) in enumerate(groups):
        if index:
            lines.append("")
        prefix = "- name" if index == 0 else "  - name"
        escaped_filter = node_filter.replace("'", "''")
        lines.extend(
            [
                f"{prefix}: {dump_yaml_value(group_name)}",
                "    type: url-test",
                *[f"    {line}" for line in get_url_test_option_lines(url_test_config)],
                "    use:",
                f"      - {dump_yaml_value(provider_name)}",
                f"    filter: '{escaped_filter}'",
            ]
        )
    return "\n".join(lines)


def generate_provider_country_references_yaml(providers, country_filters=None, country_name=None):
    """Generate proxy-group references for every airport/country pair, optionally filtered by country."""
    if country_name is not None:
        if country_filters is None:
            country_filters = get_country_node_filters()
        country_filters = [(name, node_filter) for name, node_filter in country_filters if name == country_name]
    names = [group_name for group_name, _, _ in get_provider_country_groups(providers, country_filters)]
    if not names:
        return ""
    return "\n".join([f"- {dump_yaml_value(names[0])}", *[f"      - {dump_yaml_value(name)}" for name in names[1:]]])


def generate_provider_residential_groups_yaml(providers):
    """Generate one standalone residential manual group per opted-in provider."""
    groups = get_provider_residential_groups(providers)
    lines = []
    for index, (group_name, provider_name, node_filter) in enumerate(groups):
        if index:
            lines.append("")
        prefix = "- name" if index == 0 else "  - name"
        escaped_filter = node_filter.replace("'", "''")
        lines.extend(
            [
                f"{prefix}: {dump_yaml_value(group_name)}",
                "    type: select",
                "    use:",
                f"      - {dump_yaml_value(provider_name)}",
                f"    filter: '{escaped_filter}'",
            ]
        )
    return "\n".join(lines)


def generate_residential_reference_yaml(providers):
    """Reference opted-in providers' residential groups directly."""
    names = [name for name, _, _ in get_provider_residential_groups(providers)]
    if not names:
        return ""
    return "\n".join([f"- {dump_yaml_value(names[0])}", *[f"      - {dump_yaml_value(name)}" for name in names[1:]]])


class ClashVariant(NamedTuple):
    client: str
    mode: str
    template: Path
    output: Path


def clash_variants(client):
    """Prefer mode-specific files per client, preserving legacy installations."""
    variants = []
    for mode in CLASH_DNS_MODES:
        path = TEMPLATE_PATH.with_name(f"{client}_template_{mode}.yaml")
        if path.is_file():
            variants.append(ClashVariant(client, mode, path, OPENCLASH_DIR / f"{client}_{mode}.yaml"))
    if variants:
        return variants
    if client == "openclash":
        legacy = CONFIG_PATH.parent / "template.yaml"
        path = legacy if not TEMPLATE_PATH.exists() and legacy.is_file() else TEMPLATE_PATH
        return [ClashVariant(client, "", path, OPENCLASH_DIR / OPENCLASH_ALL_FILENAME)]
    return [ClashVariant(client, "", TEMPLATE_PATH.with_name(CLASHMIHOMO_TEMPLATE_FILENAME),
                         OPENCLASH_DIR / CLASHMIHOMO_ALL_FILENAME)]


def installed_clash_variants():
    return [v for client in ("openclash", "clashmihomo") for v in clash_variants(client)
            if v.template.is_file()]


def get_openclash_template_path():
    return clash_variants("openclash")[0].template


def get_clashmihomo_template_path():
    return clash_variants("clashmihomo")[0].template


def get_clashmihomo_output_path():
    return clash_variants("clashmihomo")[0].output


def read_template(template_path=None):
    """Read a Clash template YAML, return preamble + parsed generator sections.

    Returns:
        dict with keys: preamble, rule_mapping, custom_rules
        Returns None if template not found.
    """
    path = get_openclash_template_path() if template_path is None else Path(template_path)
    if not path.exists():
        return None

    text = path.read_text(encoding="utf-8")

    # Split at the generator-only marker
    marker = "# ===== Generator-Only Sections"
    marker_idx = text.find(marker)

    if marker_idx == -1:
        # No marker — whole file is preamble
        return {
            "preamble": text,
            "rule_mapping": {},
            "custom_rules": [],
        }

    preamble = text[:marker_idx].rstrip()
    generator_text = text[marker_idx:]

    # The preamble contains placeholders that are not valid YAML until expanded.
    # Parse only the generator section so YAML handles comments and quoting.
    yaml = get_yaml_module()
    try:
        sections = yaml.safe_load(generator_text)
    except yaml.YAMLError as error:
        raise ValueError("Template generator sections are not valid YAML.") from error
    if sections is None:
        sections = {}
    if not isinstance(sections, dict):
        raise ValueError("Template generator sections must be a YAML mapping.")

    rule_mapping = sections.get("rule_mapping")
    if rule_mapping is None:
        rule_mapping = {}
    if not isinstance(rule_mapping, dict) or any(
        not isinstance(name, str) or not name.strip()
        or not isinstance(target, str) or not target.strip()
        for name, target in rule_mapping.items()
    ):
        raise ValueError("rule_mapping must map non-empty rule names to non-empty proxy group names.")

    custom_rules = sections.get("custom_rules")
    if custom_rules is None:
        custom_rules = []
    if not isinstance(custom_rules, list) or any(
        not isinstance(rule, str) or not rule.strip() for rule in custom_rules
    ):
        raise ValueError("custom_rules must be a list of non-empty strings.")

    return {
        "preamble": preamble,
        "rule_mapping": rule_mapping,
        "custom_rules": custom_rules,
    }


def validate_direct_port(entry):
    if isinstance(entry, bool):
        raise ValueError("ports.json 中端口不能是布尔值。")
    if isinstance(entry, int):
        if not 1 <= entry <= 65535:
            raise ValueError(f"ports.json 中端口超出范围（1-65535）：{entry}。")
        return str(entry)
    if isinstance(entry, str):
        text = entry.strip()
        if text and re.fullmatch(r"[0-9]{1,5}(?:[-/][0-9]{1,5})*", text):
            for part in text.split("/"):
                if "-" in part:
                    bounds = part.split("-")
                    if len(bounds) != 2:
                        raise ValueError(f"ports.json 中端口范围格式无效：{entry}。")
                    start, end = int(bounds[0]), int(bounds[1])
                    if not (1 <= start <= end <= 65535):
                        raise ValueError(f"ports.json 中端口范围无效：{entry}。")
                else:
                    port = int(part)
                    if not 1 <= port <= 65535:
                        raise ValueError(f"ports.json 中端口超出范围（1-65535）：{entry}。")
            return text
    raise ValueError(f"ports.json 中包含无效端口配置：{entry!r}。")


def normalize_port_list(entries, label):
    if not isinstance(entries, list):
        raise ValueError(f"{label}列表必须是数组。")
    ports = []
    for entry in entries:
        try:
            port = validate_direct_port(entry)
        except ValueError as error:
            raise ValueError(f"{label}校验失败。{error}") from error
        ports.append(int(port) if port.isdigit() else port)
    return list(dict.fromkeys(ports))


def normalize_ports_config(data):
    direct = normalize_port_list(data.get("direct_ports", []), "目标端口")
    if "source_ports" in data:
        source = normalize_port_list(data["source_ports"], "源端口")
    else:
        # Older configs used the same list in both directions when enabled.
        match_source = data.get("openclash_match_source", False)
        if not isinstance(match_source, bool):
            raise ValueError("openclash_match_source 必须是布尔值。")
        source = direct.copy() if match_source else []
    return {"direct_ports": direct, "source_ports": source}


def read_ports_file():
    if not PORTS_PATH.exists():
        return {}
    try:
        data = json.loads(PORTS_PATH.read_text(encoding="utf-8-sig"))
    except (ValueError, OSError) as error:
        raise ValueError("无法读取 ports.json，请检查文件和 JSON 格式。") from error
    if not isinstance(data, dict):
        raise ValueError("ports.json 顶层必须是 JSON 对象。")
    return data


def load_ports_config():
    return normalize_ports_config(read_ports_file())


def save_ports_config(payload):
    if "direct_ports" not in payload and "source_ports" not in payload:
        raise ValueError("请提供目标端口或源端口列表。")
    with CONFIG_LOCK:
        data = read_ports_file()
        if "source_ports" in payload:
            data["source_ports"] = payload["source_ports"]
        elif "openclash_match_source" in payload:
            # Support a save from an older client.
            data.pop("source_ports", None)
            data["openclash_match_source"] = payload["openclash_match_source"]
        elif "source_ports" not in data:
            data["source_ports"] = normalize_ports_config(data)["source_ports"]
        if "direct_ports" in payload:
            data["direct_ports"] = payload["direct_ports"]
        ports = normalize_ports_config(data)
        data.pop("openclash_match_source", None)
        data.update(ports)
        write_text_file_atomic(PORTS_PATH, json.dumps(data, indent=2, ensure_ascii=False) + "\n")
        return ports


def generate_rules_yaml(rule_mapping, custom_rules, direct_ports=None, rule_snapshot=None, converted_rules=None,
                        *, source_ports=None):
    """Generate rules: YAML section with inline rules from rules/*.txt + custom_rules.

    Use cached conversions or captured contents when supplied; standalone calls
    can still read files. Attach mapped policies and inline classical rules.
    No external rule-provider references needed.
    """
    if not rule_mapping:
        return ""

    lines = [
        "# ===== 分流规则（自动生成）=====",
        "rules:",
    ]

    # Non-MATCH custom rules first (DST-PORT etc.)
    match_rules = [r for r in custom_rules if r.startswith("MATCH,")]
    for rule in custom_rules:
        if not rule.startswith("MATCH,"):
            lines.append(f"  - {dump_yaml_value(rule)}")

    # BT/PT direct ports from ports.json
    direct_target = rule_mapping.get("Direct", "DIRECT")
    for direction, ports in (("SRC-PORT", source_ports), ("DST-PORT", direct_ports)):
        for port_range in ports or []:
            rule = f"{direction},{port_range},{direct_target}"
            if rule not in custom_rules:
                lines.append(f"  - {dump_yaml_value(rule)}")

    # Inline rules from each mapped rule file (in template definition order)
    for rule_name, proxy_group in rule_mapping.items():
        if converted_rules is not None:
            if rule_name not in converted_rules:
                continue
            payload = [target_openclash_rule(item, proxy_group) for item in converted_rules[rule_name]]
        else:
            if rule_snapshot is not None:
                if rule_name not in rule_snapshot and f"{rule_name}IP" not in rule_snapshot:
                    continue
                rule_lines = get_snapshot_rule_lines(rule_name, rule_snapshot)
            else:
                try:
                    _, _, rule_lines = load_rule_lines_with_merged_ip(rule_name)
                except FileNotFoundError:
                    continue
            payload = convert_to_openclash_yaml(rule_lines, rule_target=proxy_group)["payload"]
        for item in payload:
            lines.append(f"  - {dump_yaml_value(item)}")

    # MATCH rules at the very end (catch-all)
    for rule in match_rules:
        lines.append(f"  - {dump_yaml_value(rule)}")

    return "\n".join(lines) + "\n"


def validate_proxy_groups(config):
    """Validate the complete group graph, including forward references, before writing YAML."""
    # Inline nodes and groups share a namespace with Mihomo's built-in policies.
    proxy_names = {"DIRECT", "REJECT", "REJECT-DROP", "COMPATIBLE", "PASS", "PASS-RULE"}
    for section in ("proxies", "proxy-groups"):
        definitions = config.get(section)
        if definitions is None:
            continue
        if not isinstance(definitions, list):
            raise ValueError(f"生成配置的 {section} 必须是数组。")
        for index, definition in enumerate(definitions):
            name = definition.get("name") if isinstance(definition, dict) else None
            if not isinstance(name, str) or not name:
                raise ValueError(f"生成配置的 {section}[{index}] 必须包含非空字符串 name。")
            if name in proxy_names:
                raise ValueError(
                    f"生成配置的策略组或节点名称「{name}」重复（{section}[{index}]），"
                    "请修改机场名或模板中的名称。"
                )
            proxy_names.add(name)
    providers = config.get("proxy-providers", {})
    if not isinstance(providers, dict):
        raise ValueError("生成配置的 proxy-providers 必须是映射。")
    graph = {}
    for group in config.get("proxy-groups") or []:
        name = group["name"]
        for field, available in (("proxies", proxy_names), ("use", providers)):
            items = group.get(field)
            if items is None:
                continue
            if not isinstance(items, list) or any(not isinstance(item, str) or not item.strip() for item in items):
                raise ValueError(f"策略组「{name}」的 {field} 必须是非空名称组成的数组。")
            for item in items:
                if item not in available:
                    kind = "机场订阅" if field == "use" else "策略组或节点"
                    raise ValueError(f"策略组「{name}」的 {field} 引用了不存在的{kind}「{item}」。")
        dynamic = any(group.get(key) is True for key in
                      ("include-all", "include-all-providers", "include-all-proxies"))
        if not (group.get("proxies") or group.get("use") or dynamic):
            raise ValueError(f"策略组「{name}」没有候选项，请检查订阅开关、国家筛选和模板中的 proxies / use。")
        graph[name] = group.get("proxies") or []
    try:
        TopologicalSorter(graph).prepare()
    except CycleError as error:
        raise ValueError("策略组存在循环引用，" + " → ".join(error.args[1])) from error
    return proxy_names


def validate_generated_openclash_config(content):
    """Validate rendered YAML before replacing the previous full configuration."""
    yaml = get_yaml_module()
    try:
        config = yaml.safe_load(content)
    except yaml.YAMLError as error:
        raise ValueError("生成配置的 YAML 无效，请检查模板和配置字段。") from error
    if not isinstance(config, dict):
        raise ValueError("生成配置的 YAML 顶层必须是映射。")
    unresolved = re.search(
        r"__(?:PROVIDER_NODES|PROVIDER_GROUPS|RULE_GROUPS|PROVIDER_COUNTRY_GROUPS|"
        r"PROVIDER_COUNTRY_NODES(?::[^\r\n]+?)?|PROVIDER_RESIDENTIAL_GROUPS|RESIDENTIAL_NODE|"
        r"URL_TEST_OPTIONS|PROXY_PROVIDERS)__", content,
    )
    if unresolved:
        raise ValueError(f"生成配置仍包含未展开的占位符 {unresolved[0]}，请检查订阅和模板。")
    rules = config.get("rules")
    if rules is not None and (not isinstance(rules, list) or any(not isinstance(rule, str) for rule in rules)):
        raise ValueError("生成配置的 rules 必须是字符串数组。")

    proxy_names = validate_proxy_groups(config)
    # The implicit GLOBAL is available to rules only, after groups have been built.
    proxy_names.add("GLOBAL")

    sub_rules = config.get("sub-rules")
    if sub_rules is None:
        sub_rules = {}
    if not isinstance(sub_rules, dict):
        raise ValueError("生成配置的 sub-rules 必须是映射。")
    rule_sections = {"rules": rules if rules is not None else []}
    rule_sections.update((f"sub-rules[{name}]", items) for name, items in sub_rules.items())
    for section, items in rule_sections.items():
        if not isinstance(items, list) or any(not isinstance(rule, str) for rule in items):
            raise ValueError(f"生成配置的 {section} 必须是字符串数组。")
        for index, rule in enumerate(items):
            # Match Mihomo's ParseRulePayload: regular rules have a third-field
            # target; regex/logical rules allow commas in their payload and use
            # the final field, while MATCH has no payload.
            fields = [field.strip(" ") for field in rule.split(",")]
            rule_type = fields[0].upper()
            target = ""
            if rule_type == "MATCH" and len(fields) >= 2:
                target = fields[1]
            elif len(fields) >= 3:
                if rule_type in {"NOT", "OR", "AND", "SUB-RULE", "DOMAIN-REGEX",
                                 "PROCESS-NAME-REGEX", "PROCESS-PATH-REGEX"}:
                    target = fields[-1]
                else:
                    target = fields[2]
            if not target:
                raise ValueError(f"生成配置的 {section}[{index}] 缺少规则目标。")
            if rule_type == "SUB-RULE":
                if target not in sub_rules:
                    raise ValueError(f"生成配置的 {section}[{index}] 引用了不存在的子规则「{target}」。")
            elif target not in proxy_names:
                raise ValueError(
                    f"生成配置的 {section}[{index}] 引用了不存在的策略组或节点「{target}」，"
                    "请检查 rule_mapping 和 custom_rules。"
                )
    return config


def get_surfing_template_path():
    return CONFIG_PATH.parent / "mobile" / "surfing_template.yaml"


def get_shadowrocket_template_path():
    return get_surfing_template_path().with_name("shadowrocket_template.conf")


def generate_surfing_config(proxy_providers_yaml, providers, dns_policy, hosts_policy=None, target_dns=None):
    """Render the mobile template using the same subscriptions as OpenClash."""
    try:
        template = get_surfing_template_path().read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return None

    if not proxy_providers_yaml:
        raise ValueError("Surfing 配置至少需要一个机场订阅。")
    yaml = get_yaml_module()
    try:
        config = yaml.safe_load(template)
        root = yaml.compose(template, Loader=yaml.SafeLoader)
    except yaml.YAMLError as error:
        raise ValueError("surfing_template.yaml 不是有效的 YAML。") from error

    provider_section = config.get("proxy-providers") if isinstance(config, dict) else None
    marker = "__PROXY_PROVIDERS__"
    if not isinstance(provider_section, dict) or set(provider_section) != {marker}:
        raise ValueError("surfing_template.yaml 的 proxy-providers 需要包含 __PROXY_PROVIDERS__ 占位符。")
    if "use: __PROVIDER_NODES__" not in template:
        raise ValueError("surfing_template.yaml 的订阅引用必须包含 use: __PROVIDER_NODES__。")

    subscriptions = yaml.safe_load(proxy_providers_yaml)["proxy-providers"]
    provider_lines = []
    for provider in providers:
        name = provider["name"]
        subscription = subscriptions[name]
        subscription.setdefault("override", {})["additional-prefix"] = f"{provider['surfing_prefix']}："
        provider_lines.append(f"  {dump_yaml_value(name)}:")
        provider_lines.append("    <<: *p")
        fields = yaml.safe_dump(subscription, allow_unicode=True, sort_keys=False)
        provider_lines.extend(f"    {line}" for line in fields.splitlines())

    # Keep the section marker used by Surfing's backup script, and edit only its contents.
    provider_node = next(value for key, value in root.value if key.value == "proxy-providers")
    start = template.rfind("\n", 0, provider_node.start_mark.index) + 1
    rendered = template[:start] + "\n".join(provider_lines) + "\n" + template[provider_node.end_mark.index:]
    rendered = rendered.replace("use: __PROVIDER_NODES__", f"use: {dump_yaml_value(list(subscriptions))}")
    rendered = merge_provider_dns_policy(rendered, dns_policy)
    rendered = merge_provider_hosts_policy(rendered, hosts_policy, target_dns)
    config = validate_generated_openclash_config(rendered)
    for group in config.get("proxy-groups") or []:
        use = group.get("use", [])
        if not isinstance(use, list) or any(not isinstance(name, str) or name not in subscriptions for name in use):
            raise ValueError(f"Surfing 策略组「{group['name']}」引用了不存在的机场订阅。")

    output_path = OPENCLASH_DIR.parent / "mobile" / "config.yaml"
    write_text_file_atomic(output_path, rendered)
    return {"ok": True, "path": str(output_path.relative_to(BASE_DIR)), "provider_count": len(subscriptions)}


def format_shadowrocket_dns_resolver(resolver):
    endpoint, _, options = resolver.partition("#")
    # Mihomo's explicit DIRECT uses the same local path as a plain Host resolver.
    error = "小火箭 DNS 下发需要可直连的 DNS 地址，订阅包含无法转换的 DNS 格式或选项。"
    if options not in ("", "DIRECT") or re.search(r"[\s,;\x00-\x1f\x7f]", endpoint):
        raise ValueError(error)
    endpoint = endpoint.removeprefix("udp://")
    if endpoint == "system":
        return endpoint
    try:
        ipaddress.ip_address(endpoint)
        return endpoint
    except ValueError:
        pass
    try:
        parsed = urlparse(endpoint if "://" in endpoint else f"//{endpoint}")
        port = parsed.port
        if parsed.hostname and parsed.username is None:
            if parsed.scheme in ("https", "h3", "quic", "tls", "tcp"):
                return endpoint
            if not parsed.scheme and not (parsed.path or parsed.query or parsed.params):
                ipaddress.ip_address(parsed.hostname)
                if port or endpoint.startswith("["):
                    return endpoint
    except ValueError as cause:
        raise ValueError(error) from cause
    raise ValueError(error)


def merge_shadowrocket_dns_policy(template, dns_policy):
    if not dns_policy:
        return template

    lines = template.splitlines(keepends=True)
    newline = "\r\n" if "\r\n" in template else "\n"
    host_index = next((i for i, line in enumerate(lines) if line.strip().lstrip("\ufeff").lower() == "[host]"), None)
    existing = {}
    if host_index is not None:
        for line in lines[host_index + 1:]:
            line = line.strip()
            if line.startswith("["):
                break
            domain, separator, value = line.partition("=")
            if separator:
                existing[domain.strip().rstrip(".").lower()] = value.strip()

    entries = []
    for domain, resolvers in dns_policy.items():
        addresses = dict.fromkeys(format_shadowrocket_dns_resolver(resolver) for resolver in resolvers)
        if domain in existing:
            prefix, _, value = existing[domain].partition(":")
            if prefix.strip().lower() != "server" or set(addresses) != {item.strip() for item in value.split(",")}:
                raise ValueError(f"小火箭模板 [Host] 中的「{domain}」与下发 DNS 冲突。")
            continue
        entries.append(f"{domain} = server:{','.join(addresses)}")

    if not entries:
        return template
    block = newline.join(["# DNS 下发：为下列节点域名指定解析服务器。", *entries, ""])
    if host_index is None:
        separator = newline if template.endswith(("\n", "\r")) else newline * 2
        return template + separator + "[Host]" + newline + block

    header_end = host_index + 1
    before = "".join(lines[:header_end])
    if not before.endswith(("\n", "\r")):
        before += newline
    return before + block + "".join(lines[header_end:])


def generate_shadowrocket_config(dns_policy):
    try:
        with get_shadowrocket_template_path().open(encoding="utf-8", newline="") as template_file:
            template = template_file.read()
    except FileNotFoundError:
        return None
    except UnicodeDecodeError as error:
        raise ValueError("小火箭模板需要使用 UTF-8 编码。") from error

    rendered = merge_shadowrocket_dns_policy(template, dns_policy)
    output_path = OPENCLASH_DIR.parent / "mobile" / "shadowrocket.conf"
    write_text_file_atomic(output_path, rendered, newline="")
    return {"ok": True, "path": str(output_path.relative_to(BASE_DIR))}


def generate_mobile_outputs(proxy_providers_yaml, providers, dns_policy, hosts_policy=None, target_dns=None):
    outputs = {}
    errors = []
    for name, generate, args in (
        ("surfing", generate_surfing_config, (proxy_providers_yaml, providers, dns_policy, hosts_policy, target_dns)),
        ("shadowrocket", generate_shadowrocket_config, (dns_policy,)),
    ):
        try:
            result = generate(*args)
        except (OSError, ValueError) as error:
            errors.append(error)
            result = {"ok": False, "error": str(error)}
        if result is not None:
            outputs[name] = result
    return outputs, errors


@serialized_config_generation
def generate_mobile_config():
    """Generate the mobile templates from one snapshot of the saved DNS/Hosts policies."""
    has_surfing = get_surfing_template_path().is_file()
    if not has_surfing and not get_shadowrocket_template_path().is_file():
        raise ValueError("找不到手机模板 config/mobile/surfing_template.yaml 或 shadowrocket_template.conf。")

    providers, global_ua = load_subscribe_config()
    proxy_providers_yaml = (
        generate_proxy_providers_yaml(providers, global_ua) if has_surfing and providers else ""
    )
    if has_surfing:
        dns_policy, hosts_policy, target_dns, policy_info = collect_provider_subscription_policies(providers, global_ua)
    else:
        dns_policy, policy_info = collect_provider_dns_policy(providers, global_ua)
        hosts_policy = {}
        target_dns = {}
    outputs, errors = generate_mobile_outputs(proxy_providers_yaml, providers, dns_policy, hosts_policy, target_dns)
    result = next((output for output in outputs.values() if output["ok"]), None)
    if result is None:
        if errors:
            raise errors[0]
        raise ValueError("找不到可用的手机模板。")
    return {**result, **policy_info, **outputs, "ok": not errors, "status": "partial" if errors else "success"}


def fallback_groups_path():
    return SUBSCRIBE_PATH.with_name("fallback_groups.json")


def normalize_fallback_groups(groups):
    if not isinstance(groups, list):
        raise ValueError("故障转移组必须是数组。")
    result = []
    names = set()
    for i, item in enumerate(groups, 1):
        if not isinstance(item, dict):
            raise ValueError(f"第 {i} 个故障转移组格式错误。")
        name = item.get("name")
        if not isinstance(name, str) or not PROVIDER_NAME_PATTERN.fullmatch(name.strip()):
            raise ValueError(f"第 {i} 个故障转移组名称无效，请填写名称并避免 YAML 特殊字符。")
        name = name.strip()
        if name in names:
            raise ValueError(f"故障转移组「{name}」重复。")
        names.add(name)
        target = item.get("target")
        if not isinstance(target, str) or not target:
            raise ValueError(f"请为「{name}」选择所属策略组。")
        proxies = item.get("proxies")
        if (not isinstance(proxies, list) or len(proxies) < 2
                or any(not isinstance(p, str) or not p.strip() for p in proxies)):
            raise ValueError(f"「{name}」至少需要两个候选项，请完成选择。")
        if len(set(proxies)) != len(proxies):
            raise ValueError(f"「{name}」的候选项不能重复。")
        interval = item.get("interval", 60)
        if type(interval) is not int or not 10 <= interval <= 86400:
            raise ValueError(f"「{name}」的检测间隔必须为 10 到 86400 秒之间的整数。")
        result.append({"name": name, "target": target, "proxies": proxies, "interval": interval})
    return result


def load_fallback_groups():
    try:
        data = json.loads(fallback_groups_path().read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return []
    except ValueError as error:
        raise ValueError("无法解析 fallback_groups.json，请检查 JSON 格式。") from error
    return normalize_fallback_groups(data)


def parse_clash_preamble(preamble):
    yaml = get_yaml_module()
    try:
        config = yaml.safe_load(preamble)
    except yaml.YAMLError as error:
        raise ValueError("无法读取 Clash 模板的策略组，请检查模板格式。") from error
    groups = config.get("proxy-groups") if isinstance(config, dict) else None
    if not isinstance(groups, list) or any(
        not isinstance(g, dict) or not isinstance(g.get("name"), str) for g in groups
    ):
        raise ValueError("Clash 模板缺少有效的 proxy-groups。")
    return config


def add_fallback_groups(config, groups, url_test):
    """Resolve ordered group names and check the final dependency graph before writing."""
    definitions = config["proxy-groups"]
    existing = {g["name"]: g for g in definitions}
    reserved = {"DIRECT", "GLOBAL", "REJECT", "REJECT-DROP", "COMPATIBLE", "PASS", "PASS-RULE"}
    reserved.update(p["name"] for p in config.get("proxies") or [] if isinstance(p, dict) and "name" in p)
    reserved.update(config.get("proxy-providers") or {})
    reserved.update(existing)
    targets = {}
    for group in groups:
        name, target = group["name"], group["target"]
        if name in reserved:
            raise ValueError(f"故障转移组「{name}」与已有名称冲突。")
        if existing.get(target, {}).get("type") != "select":
            raise ValueError(f"「{name}」的所属策略组「{target}」不存在或不是手动选择组。")
        for proxy in group["proxies"]:
            if proxy not in existing:
                raise ValueError(f"「{name}」的候选「{proxy}」已失效，请检查订阅、AI / 家宽开关和国家配置。")
        definitions.append({
            "name": name, "type": "fallback", "proxies": group["proxies"],
            "url": url_test["url"], "interval": group["interval"], "timeout": url_test["timeout"],
            "lazy": False,
        })
        targets.setdefault(target, []).append(name)
    # Keep the all-node latency group last without changing any group's candidate order.
    latency_group = existing.get("ALL·延迟最低")
    if latency_group is not None:
        definitions.remove(latency_group)
        definitions.append(latency_group)
    for target, names in targets.items():
        existing[target]["proxies"] = names + (existing[target].get("proxies") or [])


def apply_fallback_groups(preamble, groups, url_test):
    config = parse_clash_preamble(preamble)
    add_fallback_groups(config, groups, url_test)
    # Replace just the group section. Keep DNS, providers, rules and template files intact.
    yaml = get_yaml_module()
    root = yaml.compose(preamble, Loader=yaml.SafeLoader)
    key, value = next((k, v) for k, v in root.value if k.value == "proxy-groups")
    body = yaml.safe_dump(config["proxy-groups"], allow_unicode=True, sort_keys=False, width=4096)
    section = "proxy-groups:\n" + "".join("  " + line for line in body.splitlines(keepends=True))
    return preamble[:key.start_mark.index] + section + preamble[value.end_mark.index:]


def fallback_editor_data(groups, *, validate=False):
    """Expose only names shared by installed desktop templates. No downloads or cached outputs."""
    providers, ua = load_subscribe_config()
    ai_providers = get_ai_providers(providers)
    country_filters = get_country_node_filters() if ai_providers else []
    url_test = validate_url_test_config(load_stored_config().get("url_test", {}))
    effective, _ = get_merged_rule_names([{"name": Path(f).stem} for f in existing_rule_filenames()])
    provider_yaml = generate_proxy_providers_yaml(providers, ua)
    names = targets = None
    for variant in installed_clash_variants():
        preamble, _ = expand_clash_preamble(read_template(variant.template), effective, providers, url_test,
                                             country_filters, provider_yaml)
        if not providers:
            preamble = preamble.replace("__PROVIDER_NODES__", "").replace("__PROVIDER_GROUPS__", "")
        config = parse_clash_preamble(preamble)
        options = [g["name"] for g in config["proxy-groups"]]
        selectors = [g["name"] for g in config["proxy-groups"] if g.get("type") == "select"]
        names = options if names is None else [n for n in names if n in options]
        targets = selectors if targets is None else [n for n in targets if n in selectors]
        if validate and groups:
            add_fallback_groups(config, groups, url_test)
            validate_proxy_groups(config)
    if names is None:
        raise ValueError("请先配置 Clash 模板。")
    airports = {p["name"]: [] for p in providers if p["name"] in names}
    airport_groups = set(airports)
    for provider in ai_providers:
        airport = provider["name"]
        if airport in airports:
            for country, _ in country_filters:
                if f"{airport}·{country}" in names:
                    airports[airport].append(country)
                    airport_groups.add(f"{airport}·{country}")
    return {
        "groups": groups, "targets": targets, "providers": airports,
        "policies": [name for name in names if name not in airport_groups],
    }


def expand_clash_preamble(template, effective_names, providers, url_test_config, country_filters,
                          proxy_providers_yaml):
    """Share the actual template expansion between the editor and both Clash outputs."""
    rule_mapping = {
        k: v for k, v in template.get("rule_mapping", {}).items() if k in effective_names
    }

    provider_names = [p.get("name", "Unknown") for p in providers]
    ai_providers = get_ai_providers(providers)
    preamble = template["preamble"]

    if provider_names and "__PROVIDER_NODES__" in preamble:
        # First line inherits indentation from where __PROVIDER_NODES__ sits in the template
        provider_lines = [f"- {dump_yaml_value(provider_names[0])}"]
        provider_lines += [f"      - {dump_yaml_value(name)}" for name in provider_names[1:]]
        preamble = preamble.replace("__PROVIDER_NODES__", "\n".join(provider_lines))

    if provider_names and "__PROVIDER_GROUPS__" in preamble:
        group_lines = []
        for i, provider in enumerate(providers):
            name = provider.get("name", "Unknown")
            if i == 0:
                # First line inherits template indentation
                group_lines.append(f"- name: {dump_yaml_value(name)}")
            else:
                group_lines.append(f"  - name: {dump_yaml_value(name)}")
            group_lines.append("    type: url-test" if provider.get("use_for_latency", False) else "    type: select")
            if provider.get("use_for_latency", False):
                group_lines.extend(f"    {line}" for line in get_url_test_option_lines(url_test_config))
            group_lines.append("    use:")
            group_lines.append(f"      - {dump_yaml_value(name)}")
        preamble = preamble.replace("__PROVIDER_GROUPS__", "\n".join(group_lines))

    if "__PROVIDER_COUNTRY_GROUPS__" in preamble:
        preamble = preamble.replace(
            "__PROVIDER_COUNTRY_GROUPS__",
            generate_provider_country_groups_yaml(ai_providers, url_test_config, country_filters),
        )

    if "__PROVIDER_RESIDENTIAL_GROUPS__" in preamble:
        preamble = preamble.replace(
            "__PROVIDER_RESIDENTIAL_GROUPS__",
            generate_provider_residential_groups_yaml(providers),
        )

    if "__RESIDENTIAL_NODE__" in preamble:
        preamble = preamble.replace(
            "__RESIDENTIAL_NODE__",
            generate_residential_reference_yaml(providers),
        )

    if "__URL_TEST_OPTIONS__" in preamble:
        preamble = preamble.replace(
            "__URL_TEST_OPTIONS__",
            generate_url_test_options_yaml(url_test_config),
        )

    if "__PROVIDER_COUNTRY_NODES__" in preamble:
        preamble = preamble.replace(
            "__PROVIDER_COUNTRY_NODES__",
            generate_provider_country_references_yaml(ai_providers, country_filters),
        )

    if "__PROVIDER_COUNTRY_NODES:" in preamble:
        preamble = re.sub(
            r"__PROVIDER_COUNTRY_NODES:([^\r\n]+?)__",
            lambda match: generate_provider_country_references_yaml(
                ai_providers, country_filters, country_name=match.group(1),
            ),
            preamble,
        )

    if "__RULE_GROUPS__" in preamble:
        rule_group_lines = []
        # Auto-generate select groups for rules where rule_name == target_group
        auto_rules = [(k, v) for k, v in sorted(rule_mapping.items()) if k == v]
        for i, (rule_name, _) in enumerate(auto_rules):
            if i > 0:
                rule_group_lines.append("")
            if len(rule_group_lines) == 0:
                rule_group_lines.append(f"- name: {dump_yaml_value(rule_name)}")
            else:
                rule_group_lines.append(f"  - name: {dump_yaml_value(rule_name)}")
            rule_group_lines.append("  type: select")
            rule_group_lines.append("  proxies:")
            rule_group_lines.append("    - ALL·延迟最低")
            for name in provider_names:
                rule_group_lines.append(f"    - {dump_yaml_value(name)}")
            rule_group_lines.append("    - 🌐 本机·本地直连")
        preamble = preamble.replace("__RULE_GROUPS__", "\n".join(rule_group_lines))

    # Insert proxy-providers at __PROXY_PROVIDERS__ marker in the preamble
    proxy_marker = "__PROXY_PROVIDERS__"
    if proxy_marker in preamble and proxy_providers_yaml:
        before, after = preamble.split(proxy_marker, 1)
        parts = [before.rstrip(), "", proxy_providers_yaml.rstrip(), after]
    else:
        # No marker: append at end (fallback)
        parts = [preamble.rstrip()]
        if proxy_providers_yaml:
            parts.append("")
            parts.append(proxy_providers_yaml.rstrip())

    return "\n".join(parts), rule_mapping


def expand_clash_template(
    template,
    *,
    effective_names,
    providers,
    url_test_config,
    country_filters,
    proxy_providers_yaml,
    direct_ports,
    rule_snapshot,
    converted_rules,
    fallback_groups=None,
    source_ports=None,
):
    """Expand a Clash template preamble and append inline rules."""
    preamble, rule_mapping = expand_clash_preamble(
        template, effective_names, providers, url_test_config, country_filters, proxy_providers_yaml,
    )
    if not rule_mapping:
        raise ValueError("rule_mapping is empty in template.")
    if fallback_groups:
        preamble = apply_fallback_groups(preamble, fallback_groups, url_test_config)
    rules_yaml = generate_rules_yaml(
        rule_mapping, template.get("custom_rules", []), direct_ports,
        rule_snapshot=rule_snapshot, converted_rules=converted_rules, source_ports=source_ports,
    )
    return preamble + "\n\n" + rules_yaml.rstrip() + "\n", rule_mapping


def write_clash_variant(variant, rendered, rule_mapping, providers, dns_policy, hosts_policy, target_dns):
    """Validate the rendered DNS mode before replacing this variant's last good file."""
    rendered = merge_provider_dns_policy(rendered, dns_policy)
    rendered = merge_provider_hosts_policy(rendered, hosts_policy, target_dns)
    config = validate_generated_openclash_config(rendered)
    if variant.mode:
        dns = config.get("dns")
        if not isinstance(dns, dict) or dns.get("enhanced-mode") != variant.mode:
            raise ValueError(f"{variant.template.name} 的 dns.enhanced-mode 必须为 {variant.mode}。")
    write_text_file_atomic(variant.output, rendered)
    return {
        "ok": True,
        "path": str(variant.output.relative_to(BASE_DIR)),
        "mapping_count": len(rule_mapping),
        "provider_count": len(providers),
    }


@serialized_config_generation
def generate_full_openclash_config(rules_list=None, converted_rules=None):
    """Render every installed desktop template from one rule and subscription snapshot."""
    variants = installed_clash_variants()
    if not variants:
        return generation_failure("找不到 Clash 模板，请检查 config/clash 目录。")

    if rules_list is None:
        rules_list = list_rules()
    rule_snapshot = {rule["name"]: rule["content"] for rule in rules_list}
    effective_names, _ = get_merged_rule_names(rules_list)

    try:
        providers, global_ua = load_subscribe_config()
        fallback_groups = load_fallback_groups()
        country_filters = get_country_node_filters() if get_ai_providers(providers) else []
        ports = load_ports_config()
    except (ValueError, OSError) as error:
        return generation_failure(error)
    try:
        url_test_config = validate_url_test_config(load_stored_config().get("url_test", {}))
    except ValueError as error:
        return generation_failure(f"Invalid URL-test configuration: {error}")

    proxy_providers_yaml = generate_proxy_providers_yaml(providers, global_ua) if providers else ""
    clash_outputs = {}
    policies = None
    for variant in variants:
        key = variant.output.stem
        try:
            template = read_template(variant.template)
            if template is None:
                raise ValueError(f"找不到模板 {variant.template.name}。")
            rendered, mapping = expand_clash_template(
                template,
                effective_names=effective_names,
                providers=providers,
                url_test_config=url_test_config,
                country_filters=country_filters,
                proxy_providers_yaml=proxy_providers_yaml,
                direct_ports=ports["direct_ports"],
                source_ports=ports["source_ports"] if variant.client == "openclash" else None,
                rule_snapshot=rule_snapshot,
                converted_rules=converted_rules,
                fallback_groups=fallback_groups,
            )
        except (ValueError, OSError) as error:
            clash_outputs[key] = generation_failure(error)
            continue

        if policies is None:
            try:
                policies = collect_provider_subscription_policies(providers, global_ua)
            except (ValueError, OSError) as error:
                return generation_failure(error)
            dns_policy, hosts_policy, target_dns, policy_info = policies
        try:
            clash_outputs[key] = write_clash_variant(
                variant, rendered, mapping, providers, dns_policy, hosts_policy, target_dns
            )
        except (ValueError, OSError) as error:
            clash_outputs[key] = generation_failure(error)

    primary = next((output for output in clash_outputs.values() if output["ok"]), None)
    if primary is None:
        first = next(iter(clash_outputs.values()))
        return {**first, "clash_outputs": clash_outputs}

    mobile_outputs, _ = generate_mobile_outputs(proxy_providers_yaml, providers, dns_policy, hosts_policy, target_dns)
    complete = all(output["ok"] for output in (*clash_outputs.values(), *mobile_outputs.values()))
    # Retain the original single-output fields for existing API consumers.
    mihomo = next((clash_outputs[v.output.stem] for v in variants if v.client == "clashmihomo"), None)
    return {
        **primary,
        "ok": complete,
        "status": "success" if complete else "partial",
        "proxy_providers": [p.get("name", "Unknown") for p in providers],
        "clash_outputs": clash_outputs,
        **({"clashmihomo": mihomo} if mihomo is not None else {}),
        **mobile_outputs,
        **policy_info,
    }


def update_remote_rules_and_generate(config=None):
    remote_result = update_remote_rules(config)
    generate_result = generate_all_rules(ensure_remote_rules=False)

    return {
        "ok": remote_result["ok"] and generate_result["ok"],
        "remote_update": remote_result,
        "generate_all": generate_result,
    }


def verify_basic_auth_header(auth_header):
    """Verify HTTP Basic Auth when WEB_PASSWORD is set; allow all when unset."""
    expected_password = os.environ.get("WEB_PASSWORD", "")
    if not expected_password:
        return True
    if not isinstance(auth_header, str) or not auth_header.startswith("Basic "):
        return False
    token = auth_header[len("Basic ") :].strip()
    try:
        decoded = base64.b64decode(token, validate=True).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return False
    if ":" not in decoded:
        return False
    username, password = decoded.split(":", 1)
    expected_username = os.environ.get("WEB_USERNAME", "admin")
    return (
        hmac.compare_digest(username, expected_username)
        and hmac.compare_digest(password, expected_password)
    )


class AppHandler(SimpleHTTPRequestHandler):
    server_version = "SingboxSrsGenerator/0.1"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(WEB_DIR), **kwargs)

    def end_headers(self):
        if urlparse(self.path).path in ("/", "/index.html"):
            self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def check_auth(self):
        if verify_basic_auth_header(self.headers.get("Authorization")):
            return True
        body = json.dumps({"error": "Unauthorized"}, ensure_ascii=False).encode("utf-8")
        self.send_response(HTTPStatus.UNAUTHORIZED)
        self.send_header('WWW-Authenticate', 'Basic realm="singbox-srs-generator", charset="UTF-8"')
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)
        return False

    def list_directory(self, path):
        self.send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)
        return None

    def do_HEAD(self):
        if not self.check_auth():
            return
        parsed = urlparse(self.path)
        if parsed.path == "/api" or parsed.path.startswith("/api/"):
            self.send_response(HTTPStatus.NOT_FOUND)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        super().do_HEAD()

    def do_GET(self):
        if not self.check_auth():
            return
        parsed = urlparse(self.path)

        if parsed.path == "/api/config":
            self.send_json(public_config(load_config()))
            return

        if parsed.path == "/api/ports":
            try:
                self.send_json(load_ports_config())
            except (ValueError, OSError) as error:
                self.send_json({"error": str(error)}, status=HTTPStatus.INTERNAL_SERVER_ERROR)
            return

        if parsed.path == "/api/fallback-groups":
            try:
                self.send_json(fallback_editor_data(load_fallback_groups()))
            except (ValueError, OSError) as error:
                self.send_json({"error": str(error)}, status=HTTPStatus.INTERNAL_SERVER_ERROR)
            return

        if parsed.path == "/api/subscribe":
            try:
                self.send_json({"subscribe": load_subscribe_data(), "subscribe_path": str(SUBSCRIBE_PATH)})
            except ValueError as error:
                self.send_json({"error": str(error)}, status=HTTPStatus.INTERNAL_SERVER_ERROR)
            return

        if parsed.path == "/api/rules":
            self.send_json({"rules": list_rules()})
            return

        if parsed.path == "/api/rules/order":
            self.send_json({"order": read_rule_order(), "order_path": str(ORDER_PATH)})
            return

        if parsed.path == "/api/srs":
            self.send_json({"files": list_srs_files()})
            return

        if parsed.path == "/api/remote/status":
            self.send_json({"rules_dat_dir": str(RULES_DAT_DIR), "files": get_remote_rule_files()})
            return

        if parsed.path == "/api" or parsed.path.startswith("/api/"):
            self.send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)
            return

        if parsed.path in ("/", "/index.html"):
            self.path = "/index.html"
            # The frontend is an inline HTML/JS page. Always serve the current
            # file so source updates do not leave the browser using stale code.
            del self.headers["If-Modified-Since"]
            del self.headers["If-None-Match"]

        super().do_GET()

    def do_POST(self):
        if not self.check_auth():
            return
        parsed = urlparse(self.path)

        if parsed.path == "/api/config":
            payload = self.read_json_body()
            if payload is None:
                return

            try:
                response = update_stored_config(payload)
            except ValueError as error:
                self.send_json({"error": str(error)}, status=HTTPStatus.BAD_REQUEST)
                return
            except OSError as error:
                self.send_json({"error": str(error)}, status=HTTPStatus.INTERNAL_SERVER_ERROR)
                return
            self.send_json(response)
            return

        if parsed.path == "/api/ports":
            payload = self.read_json_body()
            if payload is None:
                return
            try:
                self.send_json({"ok": True, **save_ports_config(payload)})
            except ValueError as error:
                self.send_json({"error": str(error)}, status=HTTPStatus.BAD_REQUEST)
            except OSError as error:
                self.send_json({"error": str(error)}, status=HTTPStatus.INTERNAL_SERVER_ERROR)
            return

        if parsed.path == "/api/fallback-groups":
            payload = self.read_json_body()
            if payload is None:
                return
            try:
                groups = normalize_fallback_groups(payload.get("groups"))
                data = fallback_editor_data(groups, validate=True)
                write_text_file_atomic(fallback_groups_path(), json.dumps(groups, ensure_ascii=False, indent=2) + "\n")
                self.send_json({"ok": True, **data})
            except ValueError as error:
                self.send_json({"error": str(error)}, status=HTTPStatus.BAD_REQUEST)
            except OSError as error:
                self.send_json({"error": str(error)}, status=HTTPStatus.INTERNAL_SERVER_ERROR)
            return

        if parsed.path == "/api/subscribe":
            payload = self.read_json_body()
            if payload is None:
                return
            try:
                clear_existing = payload.pop("clear_existing", False) is True
                if "providers" not in payload:
                    raise ValueError("缺少机场订阅列表，请重新加载后再保存。")
                subscribe_data = validate_subscribe_data(payload)
                with SUBSCRIBE_LOCK:
                    if not subscribe_data["providers"] and not clear_existing and load_subscribe_data().get("providers"):
                        raise ValueError("无法用空列表覆盖已有订阅，请重新加载后再操作。")
                    save_subscribe_data(subscribe_data)
            except ValueError as error:
                self.send_json({"error": str(error)}, status=HTTPStatus.BAD_REQUEST)
                return
            except OSError as error:
                self.send_json({"error": str(error)}, status=HTTPStatus.INTERNAL_SERVER_ERROR)
                return
            self.send_json(
                {
                    "ok": True,
                    "subscribe": subscribe_data,
                    "subscribe_path": str(SUBSCRIBE_PATH),
                }
            )
            return

        if parsed.path == "/api/rules/create":
            self.handle_rule_create()
            return

        if parsed.path == "/api/rules/update":
            self.handle_rule_update()
            return

        if parsed.path == "/api/rules/delete":
            self.handle_rule_delete()
            return

        if parsed.path == "/api/rules/order":
            self.handle_rule_order()
            return

        if parsed.path == "/api/generate":
            self.handle_generate()
            return

        if parsed.path == "/api/generate/all":
            self.handle_generate_all()
            return

        if parsed.path == "/api/generate/openclash/all":
            self.handle_generate_openclash_all()
            return

        if parsed.path == "/api/generate/mobile":
            self.handle_generate_mobile()
            return

        if parsed.path == "/api/remote/update":
            self.handle_remote_update()
            return

        self.send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)

    def handle_rule_create(self):
        payload = self.read_json_body()
        if payload is None:
            return

        content = payload.get("content", "")
        if not isinstance(content, str):
            self.send_json({"error": "Rule content must be a string."}, status=HTTPStatus.BAD_REQUEST)
            return

        try:
            name, rule_path = get_rule_path(payload.get("name"))
        except ValueError as error:
            self.send_json({"error": str(error)}, status=HTTPStatus.BAD_REQUEST)
            return

        with RULES_LOCK:
            if rule_path.exists():
                self.send_json({"error": "Rule already exists."}, status=HTTPStatus.CONFLICT)
                return

            write_text_file_atomic(rule_path, content)
            existing = existing_rule_filenames()
            current_order = [
                filename
                for filename in read_rule_order()
                if filename in existing and filename != rule_path.name
            ]
            save_rule_order(current_order + [rule_path.name])
        self.send_json({"ok": True, "rule": {"name": name, "filename": rule_path.name}}, status=HTTPStatus.CREATED)

    def handle_rule_update(self):
        payload = self.read_json_body()
        if payload is None:
            return

        content = payload.get("content", "")
        if not isinstance(content, str):
            self.send_json({"error": "Rule content must be a string."}, status=HTTPStatus.BAD_REQUEST)
            return

        try:
            name, rule_path = get_rule_path(payload.get("name"))
        except ValueError as error:
            self.send_json({"error": str(error)}, status=HTTPStatus.BAD_REQUEST)
            return

        with RULES_LOCK:
            if not rule_path.exists() or not rule_path.is_file():
                self.send_json({"error": "Rule not found."}, status=HTTPStatus.NOT_FOUND)
                return

            write_text_file_atomic(rule_path, content)
        self.send_json({"ok": True, "rule": {"name": name, "filename": rule_path.name}})

    def handle_rule_delete(self):
        payload = self.read_json_body()
        if payload is None:
            return

        try:
            name, rule_path = get_rule_path(payload.get("name"))
        except ValueError as error:
            self.send_json({"error": str(error)}, status=HTTPStatus.BAD_REQUEST)
            return

        with RULES_LOCK:
            if not rule_path.exists() or not rule_path.is_file():
                self.send_json({"error": "Rule not found."}, status=HTTPStatus.NOT_FOUND)
                return

            rule_path.unlink()
            existing = existing_rule_filenames()
            save_rule_order([filename for filename in read_rule_order() if filename in existing])
        self.send_json({"ok": True, "rule": {"name": name, "filename": rule_path.name}})

    def handle_rule_order(self):
        payload = self.read_json_body()
        if payload is None:
            return

        filenames = payload.get("order", payload.get("filenames"))
        if not isinstance(filenames, list):
            self.send_json({"error": "Rule order must be a list of filenames."}, status=HTTPStatus.BAD_REQUEST)
            return

        try:
            order = update_rule_order(filenames)
        except ValueError as error:
            self.send_json({"error": str(error)}, status=HTTPStatus.BAD_REQUEST)
            return
        except OSError as error:
            self.send_json({"error": str(error)}, status=HTTPStatus.INTERNAL_SERVER_ERROR)
            return

        self.send_json({"ok": True, "order": order, "order_path": str(ORDER_PATH)})

    def handle_generate(self):
        payload = self.read_json_body()
        if payload is None:
            return

        try:
            result = generate_rule_by_name(payload.get("name"))
        except ValueError as error:
            self.send_json({"error": str(error)}, status=HTTPStatus.BAD_REQUEST)
            return
        except FileNotFoundError:
            self.send_json({"error": "Rule not found."}, status=HTTPStatus.NOT_FOUND)
            return
        except subprocess.TimeoutExpired as error:
            self.send_json(
                {
                    "error": "sing-box rule-set compile timed out.",
                    "command": error.cmd,
                    "timeout": error.timeout,
                },
                status=HTTPStatus.INTERNAL_SERVER_ERROR,
            )
            return
        except OSError as error:
            self.send_json({"error": str(error)}, status=HTTPStatus.INTERNAL_SERVER_ERROR)
            return
        except RuleConversionError as error:
            response = {"error": str(error)}
            response.update(error.result)
            self.send_json(response, status=HTTPStatus.INTERNAL_SERVER_ERROR)
            return

        self.send_json(result)

    def handle_generate_all(self):
        self.send_json(generate_all_rules())

    def handle_generate_openclash_all(self):
        self.send_json(generate_all_openclash_rules())

    def handle_generate_mobile(self):
        try:
            result = generate_mobile_config()
        except ValueError as error:
            self.send_json(generation_failure(error), status=HTTPStatus.BAD_REQUEST)
        except OSError as error:
            self.send_json(generation_failure(error), status=HTTPStatus.INTERNAL_SERVER_ERROR)
        else:
            self.send_json(result)

    def handle_remote_update(self):
        result = update_remote_rules(load_config())
        status = HTTPStatus.OK if result["ok"] else HTTPStatus.BAD_GATEWAY
        self.send_json(result, status=status)

    def read_json_body(self):
        content_length = self.headers.get("Content-Length", "0")
        try:
            length = int(content_length)
        except ValueError:
            self.send_json({"error": "Invalid Content-Length"}, status=HTTPStatus.BAD_REQUEST)
            return None

        if length < 0:
            self.send_json({"error": "Invalid Content-Length"}, status=HTTPStatus.BAD_REQUEST)
            return None

        if length > MAX_JSON_BODY_BYTES:
            self.send_json(
                {
                    "error": "JSON body is too large.",
                    "max_bytes": MAX_JSON_BODY_BYTES,
                },
                status=HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
            )
            return None

        raw_body = self.rfile.read(length) if length > 0 else b"{}"
        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except UnicodeDecodeError:
            self.send_json({"error": "JSON body must use valid UTF-8."}, status=HTTPStatus.BAD_REQUEST)
            return None
        except json.JSONDecodeError:
            self.send_json({"error": "Invalid JSON body"}, status=HTTPStatus.BAD_REQUEST)
            return None

        if not isinstance(payload, dict):
            self.send_json({"error": "JSON body must be an object."}, status=HTTPStatus.BAD_REQUEST)
            return None

        return payload

    def send_json(self, payload, status=HTTPStatus.OK):
        body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def run():
    ensure_directories()

    server = ThreadingHTTPServer(("0.0.0.0", APP_PORT), AppHandler)
    print(f"singbox-srs-generator listening on http://127.0.0.1:{APP_PORT}")

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nServer stopped.")
    finally:
        server.server_close()


def main(argv=None):
    parser = argparse.ArgumentParser(description="singbox-srs-generator")
    parser.add_argument(
        "--update-remote-rules",
        action="store_true",
        help="Download remote sing-box geosite and geoip JSON rule files, generate all rule sets, then exit.",
    )
    parser.add_argument(
        "--sync-cron",
        action="store_true",
        help="Synchronize crontab file from current configuration and exit.",
    )
    args = parser.parse_args(argv)

    if args.sync_cron:
        sync_cron_file_safe()
        return 0

    if args.update_remote_rules:
        result = update_remote_rules_and_generate(load_config())
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result["ok"] else 1

    run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
