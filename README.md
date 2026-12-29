# singbox-srs-generator

一个使用 Python 实现的 sing-box 规则集生成工具，支持生成 **sing-box SRS 二进制规则集** 和 **完整 OpenClash 配置文件**。

## 功能

- **规则集管理**：新建、编辑、删除、查看、手动排序 `mapping/rules/*.txt`
- **规则转换**：生成 sing-box JSON 规则文件
- **SRS 生成**：调用 `sing-box rule-set compile` 生成 `.srs`
- **OpenClash / ClashMihomo 完整配置生成**：
  - 从 `mapping/config/subscribe.json` 读取多机场订阅，生成 `proxy-providers`
  - 从 `mapping/config/clash/` 读取 OpenClash、ClashMihomo 模板，一次生成 Fake-IP 和 Redir-Host 两种模式的配置
  - 可按机场启用 DNS 下发，从完整订阅配置提取 DNS，仅适配对应节点服务器域名
  - 从 `mapping/rules/*.txt` 读取规则，内联到 `rules:` 节（无需外部文件引用）
  - IP 规则自动合并（`Direct.txt` + `DirectIP.txt` → `Direct`）
  - 每条规则类别自动生成独立 select 策略组，可手动选节点
- **远程规则同步**：按规则集中使用到的 `geosite:` / `geoip:` 下载对应 JSON
- GitHub token 支持：通过前端配置或 Docker 环境变量 `GITHUB_TOKEN` 配置
- 可选 Web 访问鉴权：通过环境变量 `WEB_PASSWORD`（及可选 `WEB_USERNAME`，默认 `admin`）开启 HTTP Basic Auth
- Docker 部署：内置端口 `9044`
- 模板解析、完整配置校验与 DNS 下发使用 PyYAML，Docker 构建时自动安装

## 目录结构

```text
.
|-- app.py                 # 后端 HTTP 服务
|-- requirements.txt       # Python 依赖（PyYAML）
|-- Dockerfile
|-- docker-compose.yml
|-- docker/
|   `-- entrypoint.sh      # 容器启动与 cron 初始化
|-- mapping/               # 运行时数据（gitignored）
|   |-- bin/               # sing-box 二进制文件
|   |-- config/            # 订阅、模板、country_filter.json、residential_filter.json 等运行时配置
|   |   |-- ports.json     # Clash 直连目标端口和 OpenClash 直连源端口
|   |   |-- clash/         # 同目录存放以 _fake-ip.yaml 或 _redir-host.yaml 结尾的模板
|   |   |-- mobile/        # 手机端模板（surfing_template.yaml、shadowrocket_template.conf）
|   |   `-- providers/     # 下载的机场完整订阅配置，命名为 机场名.yaml
|   |-- rules/             # 用户规则 txt
|   |-- rules-dat/         # 下载的 geosite / geoip JSON
|   `-- rule-set/
|       |-- srs/           # 生成的 SRS 文件
|       |-- clash/         # OpenClash 和 ClashMihomo 的完整配置，按 DNS 模式区分文件名
|       `-- mobile/config.yaml       # Surfing 完整配置（提供手机模板时生成）
|-- web/
|   |-- index.html         # 前端页面及交互
|   |-- style.css          # 桌面与窄屏样式
|   `-- sortable.js        # 行卡片拖动与键盘排序
`-- .gitignore
```

## 快速开始

### Docker Compose

```bash
# 1. 准备运行时目录及私人配置（不会提交 Git）
mkdir -p mapping/config mapping/rules mapping/bin
vim mapping/config/subscribe.json    # 填入真实的订阅 URL

# 2. 编辑 OpenClash 模板（按需调整策略组和规则映射）
vim mapping/config/template.yaml

# 3. 启动服务
docker compose up -d

# 4. 访问 Web 界面
#    http://localhost:9044
```

Compose 设置 `pull_policy: build`，直接从当前源码构建，产物名称为 `srsdocker:latest`。构建设置 `pull: false`，优先复用已有基础镜像；首次构建仍需下载缺少的基础镜像和安装依赖。

### 更新已有 Docker 容器

在部署目录执行。普通的后端、前端或生成器更新无需重新构建镜像：

```bash
cd /你的/srsdocker/部署目录
git pull --ff-only
docker compose restart
```

若本次更新包含 `Dockerfile`、`docker-compose.yml` 或容器依赖变更，则改用重新构建：

```bash
cd /你的/srsdocker/部署目录
git pull --ff-only
docker compose up -d --build
```

`mapping/` 是挂载的运行时数据目录，执行上述更新不会覆盖其中的订阅、模板、规则和已生成配置。更新后刷新网页；若修改了生成逻辑或模板，再点击“生成 Clash”生成新的配置文件。

### 本地运行

```bash
python -m pip install -r requirements.txt
python app.py
```

## 配置说明

### `mapping/config/subscribe.json`

记录机场订阅信息，**私人配置，不提交 Git**：

```json
{
  "user_agent": [
    "clash-verge/v2.2.3",
    "ClashMetaForAndroid/2.11.2.Meta"
  ],
  "providers": [
    {
      "name": "YToo_Trojan",
      "url": "https://your-subscribe-url",
      "interval": 86400,
      "use_for_ai": true,
      "use_for_residential": false,
      "use_for_dns": false,
      "use_for_latency": false,
      "surfing_prefix": "Main"
    }
  ]
}
```

| 字段 | 说明 |
|------|------|
| `user_agent` | 全局 UA（字符串或数组），各 provider 可单独覆盖 |
| `providers[].name` | 提供商名称 |
| `providers[].url` | 订阅地址 |
| `providers[].interval` | 更新间隔（秒，默认 86400） |
| `providers[].health_check` | 可选，健康检查配置 |
| `providers[].use_for_ai` | 是否为 AI 策略组生成“机场·国家”测速组，默认 `true` |
| `providers[].use_for_residential` | 是否创建该机场的家宽手动选择组，独立于 AI 开关，默认 `false` |
| `providers[].use_for_dns` | 是否从订阅提取 DNS 并为该机场节点服务器域名生成定向解析策略，默认 `false` |
| `providers[].use_for_hosts` | 是否从订阅提取与节点服务器域名匹配的 `hosts` 映射并合并到 Clash / Surfing 配置（OpenClash / ClashMihomo / Surfing），同时自动写入 `dns.fake-ip-filter`、`dns.nameserver-policy`（防代理回环）并按模板 `dns.listen` 端口配置本机回环 `proxy-server-nameserver-policy`，默认 `false` |
| `providers[].use_for_latency` | 是否让该机场组自动选择延迟最低节点，默认 `false` |
| `providers[].surfing_prefix` | Surfing 节点前缀，可选 `Main` 或 `Minor`，默认 `Minor` |
| `providers[].override.additional-prefix` | 节点名前缀 |

生成时会严格读取并校验订阅配置；JSON 损坏、文件无法读取或订阅字段格式无效时明确报错，保留已有完整输出。文件不存在仍视为空订阅，旧的 `default_user_agent` 字段继续兼容。

订阅加载失败时，网页会暂停编辑和保存，重新加载成功后即可继续。要清空已有订阅，请在网页删除全部机场后点击「保存订阅」。直接调用 `POST /api/subscribe` 时，清空已有订阅需要同时传入 `"providers": []` 和 `"clear_existing": true`。后者只用于本次请求，不写入订阅文件。

### `mapping/config/config.json`

除远程规则源与定时任务外，此文件还保存全部测速组共用的参数：

```json
{
  "url_test": {
    "url": "https://www.gstatic.com/generate_204",
    "interval": 300,
    "tolerance": 50,
    "timeout": 5000,
    "lazy": true
  }
}
```

- `interval`：测速间隔，单位秒。
- `tolerance`：切换容差，单位毫秒。
- `timeout`：单次测速超时，单位毫秒。
- `lazy`：是否按需测速。

可在 Web UI 的“测速设置”标签页修改；保存后需重新生成 Clash 配置才会写入 YAML。

### 网页排序

拖动卡片左侧的六点手柄调整顺序。鼠标和触屏均可使用。拖动时按 Esc 取消，聚焦手柄后可用 ↑、↓ 逐行移动，或用 Home、End 移到首尾。

- 规则集松开后自动保存顺序，编辑框中的草稿保持不变。
- 机场订阅排序后点击「保存订阅」。
- 故障转移组和组内候选分别排序。候选只在当前组内移动，完成后点击「保存配置」并重新生成 Clash。
- 故障转移有未保存的修改时，所有「生成 Clash」按钮都会暂停使用。保存或重新加载故障转移配置后即可恢复，期间仍可生成 Mobile。

### Clash 故障转移

在「故障转移」页添加组，选择所属手动策略组，按优先级添加至少两个不同的候选。保存后点击「生成 Clash」，加载新配置并在所属策略组中选中该故障转移组。已记住的手动选择可能需要切换一次。

- 机场选「全部」直接引用该机场组，沿用组内的手动或自动选择。仅勾选「AI 策略」的机场可选国家，范围取自 `country_filter.json` 中已启用且实际生成的机场国家组。
- 已勾选的机场家宽组和其他现有策略组可在「策略组」中选择。两个桌面模板同时存在时，只列出两者共有的选项。
- 每组按列表顺序检测可用性，优先使用第一个可用候选。检测间隔默认 60 秒，检测地址和超时沿用「测速设置」，固定 `lazy: false`。已断开的连接可能需要重连。
- 故障转移组排在所属组原有选项前面。保存和生成时检查重名、失效候选及循环引用。更改机场、家宽开关或国家配置后，如有失效项，请在此页替换或移除。
- 在 `proxy-groups` 列表中，故障转移组按网页保存的顺序排列，已有的 `ALL·延迟最低` 组排在最后。模板中没有该组时，故障转移组直接追加到末尾。

设置单独保存到 `mapping/config/fallback_groups.json`，文件缺失或内容为 `[]` 时不生成故障转移组。无需修改模板，仅影响 OpenClash 和 ClashMihomo。示例中的名称须与实际生成的策略组一致。

```json
[
  {
    "name": "HighTraffic·故障转移",
    "target": "HighTraffic",
    "interval": 60,
    "proxies": ["机场甲", "机场乙"]
  },
  {
    "name": "AI·故障转移",
    "target": "AI",
    "interval": 60,
    "proxies": ["机场甲·家宽", "机场乙·新加坡"]
  }
]
```

### Clash 直连端口

在 **配置 → Clash 直连端口** 中分别填写目标端口和源端口，用逗号、空格或换行分隔。点击「保存端口」写入 `mapping/config/ports.json`，再点击「生成 Clash」并在客户端重新加载配置。清空其中一栏并保存只会移除该栏生成的规则。

- `direct_ports` 同时用于 OpenClash 和 ClashMihomo，生成目标端口规则 `DST-PORT`。端口范围为 1–65535，也支持 `80/443` 这样的组合。
- `source_ports` 仅用于 OpenClash，生成源端口规则 `SRC-PORT`。例如，若 qBittorrent 已配置出站端口范围 `30000-30999`，可只在源端口一栏填写该范围。监听端口不一定用于主动连接。端口规则适用于所有设备。
- 旧配置中 `openclash_match_source` 为 `true` 时，首次加载将目标端口也填入源端口栏，否则源端口为空。保存后分别存储两栏，移除旧开关。已有的 `source_ports` 列表优先，包括空数组。
- 端口规则使用模板的 `rule_mapping.Direct`，默认指向 `DIRECT`。模板中的自定义规则仍然优先匹配（`MATCH` 除外）。若原先在 `custom_rules` 手写了 PT 端口，改用页面管理时应移除对应的手写规则，避免改端口后旧规则继续生效。

### Clash 配置模板

将模板直接放在 `mapping/config/clash/` 下，无需按模式建子目录。模板属于私人配置，不提交 Git。点击一次「生成 Clash」，即可用同一份订阅、规则和 DNS/Hosts 下发数据生成下表中已有模板对应的文件。

| 模板文件 | `dns.enhanced-mode` | 输出文件（位于 `mapping/rule-set/clash/`） |
|---|---|---|
| `openclash_template_fake-ip.yaml` | `fake-ip` | `openclash_fake-ip.yaml` |
| `openclash_template_redir-host.yaml` | `redir-host` | `openclash_redir-host.yaml` |
| `clashmihomo_template_fake-ip.yaml` | `fake-ip` | `clashmihomo_fake-ip.yaml` |
| `clashmihomo_template_redir-host.yaml` | `redir-host` | `clashmihomo_redir-host.yaml` |

每个客户端优先使用带后缀的模板。该客户端没有任何带后缀的模板时，仍兼容原来的 `openclash_template.yaml` 或 `clashmihomo_template.yaml` 及无后缀输出。OpenClash 也兼容旧路径 `mapping/config/template.yaml`。迁移后请同步更新订阅地址和下载脚本，旧文件名不会继续更新。

模板后缀与实际 DNS 模式不一致时，保留该版本的旧文件，其他版本独立生成。故障转移编辑器仅列出全部启用模板共有的候选。生成接口在 `full_config.clash_outputs` 中按输出文件名（不含扩展名）返回各版本的路径或错误。
- 基础设置（端口、DNS、Sniffer 等）
- 策略组结构（proxy-groups）
- 规则映射（rule_mapping）
- 自定义规则（custom_rules）

模板中使用占位符自动替换：

| 占位符 | 替换为 |
|--------|--------|
| `__PROVIDER_NODES__` | 全部节点（机场名列表，放 `proxies:` 引用机场组，放 `use:` 平铺所有节点） |
| `__PROVIDER_GROUPS__` | 各机场策略组定义；`use_for_latency: true` 时为 url-test，否则为 select |
| `__PROVIDER_COUNTRY_GROUPS__` | 所有启用 AI 的“机场·国家”延迟测速组定义，国家及过滤规则由 country_filter.json 决定 |
| `__PROVIDER_COUNTRY_NODES__` | 所有启用 AI 的“机场·国家”组名称列表，可嵌入 AI 的 `proxies:` |
| `__PROVIDER_RESIDENTIAL_GROUPS__` | 每个勾选家宽的机场一个独立“机场·家宽”手动选择组定义；无人勾选时为空 |
| `__RESIDENTIAL_NODE__` | 所有勾选家宽的“机场·家宽”组名称列表，可嵌入 AI 或其他策略组的 `proxies:`；无人勾选时为空 |
| `__RULE_GROUPS__` | 各规则类别对应的 select 策略组（rule_mapping 中值=键的条目） |
| `__PROXY_PROVIDERS__` | proxy-providers 插入位置 |
| `__URL_TEST_OPTIONS__` | 统一的 url-test 参数（url、interval、tolerance、timeout、lazy） |

订阅页面的家宽策略默认不勾选，独立于 AI 开关。每个勾选的机场只生成一个独立的“机场·家宽”手动选择组，AI 直接引用各机场家宽组；无人勾选时不创建机场家宽组。每个机场家宽组仅引用对应机场的订阅，按 residential_filter.json 中的关键词筛选节点名称，不限制国家，也不要求名称中包含国家标识。勾选后即创建组，不预先检查订阅中是否有匹配节点。

AI 国家组使用 `mapping/config/country_filter.json`，默认包含美国、新加坡、台湾、日本，保留原有中文、英文、地区缩写及城市名过滤规则。家宽组不读取该文件。配置格式如下（示例仅列出两个国家）：

```json
{
  "countries": [
    {"name": "美国", "enabled": true, "filter": "(?i)(美国|美國|\\bUS\\b|\\bUSA\\b|United States)"},
    {"name": "日本", "enabled": true, "filter": "(?i)(日本|\\bJP\\b|\\bJPN\\b|Japan)"}
  ]
}
```

`name` 用于生成“机场·国家”组名，必须唯一；`enabled` 控制是否启用该国家，省略时为 `true`；`filter` 是节点名称的单行正则表达式，使用 Mihomo 支持的语法，建议以地区关键词的子串匹配为主。`(?i)` 表示忽略大小写，JSON 中正则的反斜杠需写成 `\\`。可增删国家或修改过滤规则，数组顺序决定每个机场的 AI 国家组顺序。禁用国家后，AI 不创建该国家组；全部禁用或设置 `countries: []` 时，不创建 AI 国家组及其引用，家宽组及其引用继续按订阅开关生成。模板内手写的普通地区策略组仍由模板定义。

该文件在启动或首次生成 AI 国家组时自动创建，已有文件不覆盖；启用 AI 时每次生成读取一次。修改后重新生成即可生效，无需重启或修改模板。启用 AI 时，文件格式或过滤规则无效会使生成报错，并保留已有完整配置。无人启用 AI 时不读取该文件，即便已启用家宽组。

家宽关键词在 `mapping/config/residential_filter.json` 中配置，JSON 只定义名称识别，不包含国家：

```json
{
  "keywords": ["家宽"]
}
```

节点名包含任一关键词即可匹配家宽组，不区分大小写，关键词按普通文本匹配（不是正则表达式），不受 country_filter.json 中的国家选择和过滤规则影响。可自行添加 `家寬`、`住宅`、`Residential` 等命名。文件在启动或首次生成家宽组时自动创建，已有文件不覆盖；修改后下次生成生效，无需重启。`keywords` 必须是非空字符串数组。这两个 JSON 与其他运行时配置一样不提交 Git，部署时可同步已有文件或由程序创建默认文件。

现有模板需在 `proxy-groups:` 下加入 `__PROVIDER_RESIDENTIAL_GROUPS__`（缩进两个空格），并在 AI 等入口的 `proxies:` 下加入 `__RESIDENTIAL_NODE__`（缩进六个空格）。本地 `mapping/config/template.yaml` 已在现有版本上补充这些位置；部署时也需同步这份模板。

#### DNS 与 Hosts 下发

每个机场独立设置，两个开关默认关闭。OpenClash、ClashMihomo 和 Surfing 共用以下逻辑。

| DNS 下发 | Hosts 下发 | 节点解析方式 |
|---|---|---|
| 关 | 关 | 沿用模板，不为此机场下载配置 |
| 开 | 关 | 节点域名使用该机场的 DNS |
| 关 | 开 | 使用订阅的 Hosts 映射，目标域名沿用模板解析。模板带有 fallback 或代理 DNS 时优先使用模板里的直连 DNS |
| 开 | 开 | 节点域名按 Hosts 映射，目标域名使用同一机场的专用 DNS。未命中映射的节点仍用该机场的 DNS |

开启 Hosts 下发时，模板应启用 DNS 和 Hosts，并配置 `dns.listen`。生成器按模板的监听端口将映射源域名交给本机 DNS，目标域名的定向解析写入 `dns.nameserver-policy`。源域名和目标域名会加入 Fake-IP 排除列表，直接映射到 IP 的条目无需解析目标。不同机场对同一目标域名的解析要求不兼容，或专用 DNS 与模板已有同名策略冲突时，生成器会报错并保留原输出。小火箭仅使用 DNS 下发，为原始节点域名生成 `[Host]` 规则。

单次生成时，每个勾选了下发选项的机场只下载一次订阅（20 秒超时、最大 10 MiB），按机场单独 UA、全局 UA、`clash.meta` 的顺序选择 User-Agent。UA 为数组时使用第一项。

在线配置成功下载且能提取 DNS 后，原始 YAML 自动保存到 `mapping/config/providers/机场名.yaml`（例如 `providers/MESL.yaml`），目录自动创建。HTTP 403、网络错误、返回无效或不含 DNS 的在线配置时，尝试从该目录的同名本地文件提取 DNS；可手动放入从机场下载的完整配置。首次为该机场执行 DNS 下发时，原来位于 `mapping/config/机场名.yaml` 的缓存自动迁移到 `providers/`；目标已存在则优先使用目标文件，不覆盖或删除旧文件。无效在线响应不会覆盖已有有效文件。生成结果显示所用本地文件名，并在 `full_config.dns_providers` 中返回来源 `source`（`download`/`local`）及回退原因。机场名须适用于文件名，不能包含斜杠等特殊字符或与 `template.yaml` 冲突。

启用 DNS 下发时，订阅须返回包含 `dns` 和内联 `proxies` 的完整 Clash/Mihomo YAML。优先提取 `dns.proxy-server-nameserver`，为空或只含本机回环地址时使用 `dns.nameserver`。只筛选节点 `server` 中的域名，跳过 IPv4/IPv6，去重后合并到生成配置的 `dns.proxy-server-nameserver-policy`。模板原有的全局 DNS 保持不变。若模板没有 `proxy-server-nameserver`，使用模板原有 `nameserver` 或 `default-nameserver` 补齐，使定向策略生效。

在线配置不可用且本地文件不存在或无效、同一节点域名对应不同 DNS、与模板已有同域名策略冲突时，完整配置生成会报错并保留原输出。策略按域名匹配，无法区分共用同一服务器域名的不同机场。节点或 DNS 更新后需重新生成并加载完整配置；客户端仅更新代理订阅不会更新这部分策略。DNS 下发需要 PyYAML 依赖，尚未安装依赖的旧 Docker 镜像需重新构建；本次本地回退及关键词配置更新只需同步代码后重启。

#### rule_mapping 说明

`rule_mapping` 和 `custom_rules` 须放在模板的 `# ===== Generator-Only Sections =====` 分隔行之后。该部分按 YAML 解析，支持行尾注释和带引号的字符串：注释不会进入策略名称，引号内的 `#`、冒号等字符会保留。模板前半段及其占位符仍按原文保留。

`rule_mapping` 的键和值须为非空字符串，`custom_rules` 须为非空字符串组成的数组；省略或留空的字段视为空配置。生成器配置段格式无效时，生成报错并保留已有输出。此解析需要 PyYAML，旧环境可执行 `python -m pip install -r requirements.txt` 安装，Docker 镜像缺少依赖时需重新构建。

生成的规则、机场名称、User-Agent 等值会进行 YAML 转义，保留引号、反斜杠、`#` 和冒号等字符。无论是否启用 DNS 下发，完整 YAML 配置写入前都会检查格式、残留生成器占位符、规则列表类型和策略组引用。缺少候选来源、`proxies` 或 `use` 引用不存在的名称、策略组循环引用时，会报错并保留对应的旧文件。动态选点组允许使用 `include-all`、`include-all-providers` 或 `include-all-proxies`。运行时实际能筛出哪些节点仍由 Mihomo 和订阅内容决定。

```yaml
rule_mapping:
  Direct: 🌐 本机·本地直连   # 固定路由
  HighTraffic: HighTraffic   # 值=键 → 自动生成 select 策略组
  AI: AI                     # 同上，可在面板手动选节点
  Proxy: Proxy               # 对应现有的 Proxy 组
```

## 生成逻辑

查看或生成规则时，只有规则顺序实际变化才保存 `order.json`，顺序不变时保留原文件和修改时间；已有的逐行格式和 JSON 顺序文件继续兼容。

### ASN 规则（仅 OpenClash）

规则文件支持每行填写 `ipasn:AS399358`，转换为 OpenClash 的 `IP-ASN,399358`。完整配置根据 `rule_mapping` 追加策略组，例如在 `AIIP.txt` 中填写该规则，且已有 `AI.txt` 和 `AI: AI` 映射时，合并后生成：

```yaml
- IP-ASN,399358,AI
```

前缀使用小写 `ipasn:`，值使用 `AS` 加 ASN 数字（`AS` 不区分大小写，数字范围为 1–4294967295）。格式或数字无效时，OpenClash 转换会报告所在行。规则匹配依赖客户端 Mihomo 的 ASN 数据库，不会在生成时下载或展开路由前缀。原有 `keyword:` 仍转换为 `DOMAIN-KEYWORD`。

生成 sing-box JSON/SRS 时直接跳过所有 `ipasn:` 行，其他规则正常生成；仅包含 ASN 行的文件生成空规则集。

### OpenClash 配置生成流程

```
点击 "生成 Clash"
        │
        ▼
generate_all_openclash_rules()
  ├── 一次读取规则文件，保存本次生成的内容快照
  ├── 规则合并：X.txt + XIP.txt → X，每个合并后的规则集转换一次
  └── 调用 generate_full_openclash_config()，传入快照及转换结果
        ├── 读取 clash/ 下各客户端的模板 → base settings + proxy-groups + rule_mapping
        ├── 读取 subscribe.json → proxy-providers
        ├── 替换占位符（__PROVIDER_NODES__ 等）
        ├── 复用转换结果，按 rule_mapping 追加策略组并生成内联 rules
        └── 按客户端和 DNS 模式分别写入 mapping/rule-set/clash/
```

规则校验和完整配置输出使用同一份规则内容。快照读取后对规则文件的修改、增删在下一次生成生效；配套 IP 规则、`no-resolve`、模板映射及自定义规则的原有顺序保持一致。

同一服务进程内，「生成 Clash」和「生成 Mobile」共用一把锁，前一次生成结束后，下一次才读取最新配置。单次任务内的机场下载仍可并行。

生成接口通过 `status` 区分 `success`（全部成功）、`partial`（部分文件已生成）和 `failed`（生成失败）。只有全部成功才返回 `ok: true`。未配置的可选模板不计为失败。Clash 的 `success_count` 和 `failure_count` 只统计规则集转换，不能用于判断所有配置是否生成成功。部分成功时，已写入的文件仍返回路径，各失败项单独返回原因。

### 输出说明

每份输出都是**自包含的完整配置**：
- 所有规则内联在 `rules:` 节，无需外部文件
- 多机场订阅节点自动聚合
- 每条规则类别有独立 select 组，可手动选节点
- 区域策略组通过正则自动过滤节点

## API 参考

| 路径 | 方法 | 说明 |
|------|------|------|
| `/api/config` | GET / POST | 获取或更新远程规则与定时任务配置 |
| `/api/ports` | GET / POST | 读取或保存目标端口 `direct_ports` 和源端口 `source_ports` 数组。更新时可只提交其中一项 |
| `/api/subscribe` | GET / POST | 获取或保存机场订阅、全局 User-Agent 与 AI、家宽、DNS、测速开关 |
| `/api/rules` | GET | 获取规则列表 |
| `/api/rules/order` | GET / POST | 获取或更新规则显示顺序 |
| `/api/rules/create`、`/api/rules/update`、`/api/rules/delete` | POST | 管理规则文件 |
| `/api/generate`、`/api/generate/all` | POST | 生成一个或全部 SRS 规则集 |
| `/api/srs` | GET | 获取生成的 SRS 文件列表 |
| `/api/remote/status`、`/api/remote/update` | GET / POST | 查看或更新远程规则源 |
| `/api/generate/openclash/all` | POST | 生成完整 OpenClash 配置 |
| `/api/generate/mobile` | POST | 生成 Surfing 和小火箭配置 |

## OpenClash 使用方式

### 上传完整配置

在 OpenClash → 配置文件管理中导入 `openclash_fake-ip.yaml` 或 `openclash_redir-host.yaml`，并将插件的运行模式设为对应模式。

## 维护说明

`mapping/config/mobile/surfing_template.yaml` 存在时，生成完整 OpenClash 配置也会生成 `mapping/rule-set/mobile/config.yaml`。手机的规则、规则集和策略组结构沿用手机模板，机场列表、订阅地址和节点 DNS 策略使用同一次生成的订阅数据。模板中共享订阅设置由 `&p` 提供，`use: __PROVIDER_NODES__` 展开为机场名称列表，`proxy-providers` 下的 `__PROXY_PROVIDERS__: {}` 展开为订阅定义。在订阅管理中选择 Surfing 前缀并保存，生成时会写成 `Main：` 或 `Minor：`。生成状态会单独显示 Surfing 的输出路径或错误。

`mapping/config/mobile/shadowrocket_template.conf` 存在时，生成完整 OpenClash 配置也会生成 `mapping/rule-set/mobile/shadowrocket.conf`。生成器在 `[Host]` 中加入勾选「DNS 下发」的机场节点域名解析策略，模板中的节点、策略组和分流规则按原文输出。

在规则管理或订阅管理中点击「生成 Mobile」也可直接生成已有模板对应的手机配置。

### 添加新机场

1. 在 `mapping/config/subscribe.json` 的 `providers` 数组中添加条目
2. 如果模板策略组需要引用新提供商，`mapping/config/template.yaml` 中 `__PROVIDER_NODES__` 会自动展开

### 添加新规则

1. 在 `mapping/rules/` 目录创建 `xxx.txt`
2. 在 `mapping/config/template.yaml` 的 `rule_mapping` 中添加对应条目
3. 重新生成 OpenClash 配置
