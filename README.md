# LAN Discovery Hub

[![hacs_badge](https://img.shields.io/badge/HACS-Custom-41BDF5.svg)](https://github.com/hacs/integration)
![HA Version](https://img.shields.io/badge/Home%20Assistant-2026.10%2B-03A9F4)

> English summary: LAN Discovery Hub fills the gap left by Home Assistant's built-in discovery —
> it lists every device on the LAN (mDNS, SSDP, TCP/ARP, MQTT, Bluetooth, serial), merges each
> device into one row, and tells you which integration can add it, including third-party
> integrations you have not installed yet. The sidebar panel and notifications are bilingual
> (English / 简体中文) and follow your Home Assistant language. It never adds anything without
> your confirmation.


给 Home Assistant 补上官方「发现」看不见的那一块：**把局域网里所有设备收进一张台账，
并告诉你每台设备该用哪个集成接入——包括你还没装过的第三方集成。**

官方发现只对「镜像里已有 manifest 的集成」生效：core 集成本来就能发现，
真正漏掉的是从未下载过的第三方自定义集成，以及没有任何集成认领的设备。
本集成用 mDNS + SSDP + TCP/ARP 三个通道把这些设备找出来。

**不会自动添加任何设备。**接入动作始终由你确认，符合 HA 的安全模型。

## 它解决什么问题

| 场景 | 官方发现 | 本集成 |
| --- | --- | --- |
| Shelly / ESPHome / Cast / Matter 等 core 集成设备 | ✅ | ✅（并聚合到同一台账） |
| 已安装的第三方自定义集成设备 | ✅ | ✅ |
| **未安装的第三方集成设备**（如 Sonoff/eWeLink） | ❌ 完全不发现 | ✅ 匹配到仓库并引导安装 |
| **没有集成认领的设备**（未知 NAS、摄像头、IoT） | ❌ | ⚠️ 记录 + 标注「未知」，不能接入 |
| 一台设备被多个协议公告（Apple TV 三条记录） | 三条 | **一条**，附带全部服务 |
| 全局清单 / 导出 / 历史 | ❌ | ✅ 侧栏面板 |

## 三个扫描通道

- **mDNS**：复用 HA 自己的 zeroconf 实例，浏览 core 生成表里的全部服务类型，
  外加 `_smb` / `_http` / `_https` / `_afpovertcp` / `_nfs` / `_ssh` 等官方不映射的类型；
  再通过 `_services._dns-sd._udp` 元查询把网络上实际在用的服务类型全部追加订阅
  （上限 200 种），所以打印机、NAS、厂商 SDK 这类 core 表里没有的设备也能被发现。
- **SSDP / UPnP**：主动 `M-SEARCH`（`ssdp:all` + 常用 ST），并读取 device description
  拿到 friendlyName / manufacturer / model。不占用 1900 端口，不与官方 ssdp 抢 socket。
- **TCP 探测 + ARP 缓存**：对已发现的 IP 试 15 个常见端口做指纹，并读取
  `/proc/net/arp` 补上 MAC —— 这是把「mDNS 的一条」「SSDP 的一条」「ARP 的一条」
  合并成一体的关键。

可选的「全网段扫描」会对本机 `/24` 逐主机探测 80/443/22，默认关闭。

## 三态与动作

| 状态 | 含义 | 面板动作 |
| --- | --- | --- |
| 已接入 | device registry 里已有这台设备 | — |
| 可接入 | 集成已在镜像里（core 或已装） | **配置接入**：直接拉起该集成的官方 config flow |
| 需安装集成 | 匹配到第三方集成但本地没有 | **安装集成**：调用内置 Marketplace 安装（需确认，装完提示重启）/ 安装说明 |
| 未知设备 | 没有任何集成认领 | 只能记录；给出手动排查建议 |

「配置接入」不会静默创建配置项：它启动目标集成的 flow，然后把你带到
**设置 → 设备与服务**，在那里完成剩余的步骤。你始终是决定者。

## 面板

侧栏 **局域网发现**：设备列表（名称 / IP / MAC / 协议 / 建议集成 / 状态），
支持按名称、IP、MAC、集成筛选，可重新扫描、全网段扫描、标记已处理、移除。

面板是实时的：zeroconf 一有公告、ARP 或租约导入改动了台账，后端会把变化合并成
一条事件推给前端，面板自己刷新（约 0.7 秒去抖），新出现的设备带底色高亮并提示
「刚刚发现 N 台新设备」，不需要手动点重新扫描。弹窗打开期间不会被打断。

`sensor.lan_discovery_hub_discovered_devices` 只保留汇总数字与需要关注的设备，
完整清单在面板里。

## 通知

新设备进入「可接入 / 需安装集成」时，发一条**汇总**持久通知
（「发现 3 台可接入设备」+ 前 8 台），不再逐台刷屏，也不再塞满 Repairs。

## 安装

HACS → 自定义存储库 → 类别 `Integration` → 填入本仓库 → 安装 → 重启 HA →
设置 → 设备与服务 → 添加集成 → **LAN Discovery Hub**。

手动安装：复制 `custom_components/lan_discovery_hub/` 到配置目录同名路径，重启。

首次扫描在启动约 20 秒后开始，之后按选项里的间隔（默认 300 秒）重复。

## 路由器租约（批量补齐主机名）

路由器后台的「DHCP 客户端列表 / 已连接设备」里有每台设备自己报的主机名，
HA 拿不到这张表——所以面板提供一个粘贴入口：把整表选中复制，点「导入租约」。

- IP、MAC、主机名按内容识别，不看列顺序；逗号、制表符、空格对齐、dnsmasq
  `leases` 文件、`aabb.ccdd.eeff` 这种 MAC 写法都能读。
- 默认只**补齐已有设备**的主机名与 MAC，不会凭空多出一堆记录。勾选
  「把面板还没发现的设备也加进台账」才会把租约里没被扫描到设备也列进来。
- 租约里的地址只有在没有别的设备占用时才被采纳，避免两台设备共用一条记录。
- 导错了不用慌：同一个弹窗里有「撤销上次导入」，会把租约带来的主机名与记录一并清掉。

## 自定义映射

想让某类指纹指向你自己的集成，在配置目录放 `lan_discovery_hub_map.json`：

```json
[
  {
    "source": "mdns",
    "kind": "_mydevice._tcp.local.",
    "name": "*",
    "domain": "my_integration",
    "integration": "My Integration",
    "repo": "owner/repo"
  }
]
```

`source` 可为 `mdns` / `ssdp` / `probe` / `arp`，`kind` 支持 fnmatch 通配，
可选的 `props` 用于匹配 TXT 记录（例如 `{"type": "*"}`）。用户映射优先级最高，
其次是 core 生成表，最后是内置的 `integration_map.json`。

## 已知限制

- **没有集成认领的设备无法接入。**HA 没有通用设备驱动，本集成只能把它记进台账。
- **不做 ICMP 扫段。**容器通常没有 `NET_RAW`，用 TCP connect 代替。
- **不做 Wi‑Fi 邻近扫描。**系统接口给不到周边 AP/STA 列表；BLE 请用官方 `bluetooth`。
- **ARP 只能读缓存**，不是主动发现；DHCP 被动嗅探仍在评估。
- 内置 `integration_map.json` 只收录已验证的第三方映射，需要持续人工补充。

## 设备身份

面板每台设备显示「类型 · 厂商 · 型号」，地址副行优先给出主机名或 MAC。
类型来自四层证据，按可信度排序：设备自述（`model` / `name` / 网页标题）→
特征厂商（NAS / 打印机 / 摄像头 / 家电 / 智能设备）→ 协议公告（mDNS 服务类型、
SSDP deviceType）→ 端口指纹 → 网页标题。

认不出的设备仍是纯 IP/MAC——HA 侧拿不到路由器租约表，只能靠协议自述。

## 语言

面板与通知跟随 `hass.config.language`：中文环境出中文，其余出英文。

## 诊断

`lan_discovery_hub/http_probe`（`ip` + `port`）返回状态码、`<title>`、正文产品词、
以及跳转壳页的落地地址，用来判断一台陌生设备到底是什么。
