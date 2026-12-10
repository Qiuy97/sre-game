"""网络与接入模拟器。

## 覆盖的排查方向

    DNS 解析慢 / 解析失败   → 权威服务器、TTL、resolv.conf
    TLS 证书过期           → 握手失败，浏览器与 curl 的报错不一样
    502 与 504 的分层定位   → 502 是上游拒绝/协议错，504 是上游超时
    连接被拒 vs 连接超时   → refused 是没人在听，timeout 是包被丢了
    负载不均               → 同一个后端有的忙有的闲
    重传率高               → 链路丢包，不是应用慢

## 为什么 502 与 504 要分开

这两个都是"网关返回的 5xx"，但根因完全相反：

    502 Bad Gateway  上游**回了**一个错（连接被拒、协议不匹配、
                      后端进程崩了）。上游是"能应答但答错了"。
    504 Gateway Timeout  上游**没回**（处理超时、队列打满、
                      后端假死）。上游是"收不到就绪的答复"。

所以它们的排查方向不同：502 往上游的进程与协议查，
504 往上游的耗时与队列查。把它们混为一谈是真实事故里最贵的错误之一。

## 世界里的"网络画像"

每个 host 的 `host["net"]` 是一份接入层画像，字段与含义：

    ip                   这台机器的地址
    listen_ports         在监听的端口（网关自己的 + 它代理的后端）
    endpoints            {路径: {latency_ms, status, body}} 路径级响应
    drop_ports          安全组未放通的端口，外部访问会被静默丢弃
    latency_ms           整机的响应延迟
    loss_pct             丢包率
    retrans_pct          TCP 重传率
    delay_ms             ping 的往返时延
    http_mode            网关对外的应答形态（没有路由信息时的回落口径）
    routes               [{path, host, port}] 网关的上游路由
    pool                 上游池（负载均衡）
    dns                  DNS 画像（见下）
    tls                  证书
    files                文件内容（resolv.conf / nginx.conf / 证书 …）
    units                systemd 单元状态
    routes_table         路由表（ip route）

DNS 画像：

    nameservers          resolv.conf 里的顺序（以文件为准）
    unreachable          不可达的 nameserver
    zone / zone_loaded   权威区是否还在
    answers              域名 -> IP
    fast_ms / slow_ms    正常查询耗时 / 首台 nameserver 不可达时的耗时

## 命令路由上的一个坑

`ping` / `curl` / `ss` / `systemctl` 这几条命令 linux 模拟器也关心，
而两边的输出形态完全不同：linux 看的是本机进程与本机连接，
net 看的是接入层的握手与报文。命令路由按注册顺序问，
所以本模块在导入时把自己提到 linux 前面。

提上来不等于 net 一定接管：net 的 handle 会先看世界属于哪个技术栈，
非 net 的现场（linux / mysql / redis / kafka / jvm）原样交给 linux 处理，
行为一字不变。
"""

from __future__ import annotations

import inspect
import re
import sys
from typing import Any, Dict, List, Optional, Tuple

from . import faults
from . import state as sim_state


# --------------------------------------------------------------------------
# net 关心的文件与目录
# --------------------------------------------------------------------------

# 只读这些文件时归 net 管（linux 也会认 /etc 与 /var/log 下的路径，
# 所以 net 必须先问，否则永远轮不到它）
NET_FILES = (
    "/etc/resolv.conf",
    "/etc/hosts",
    "/etc/nginx/nginx.conf",
    "/etc/nginx/conf.d/shop-upstream.conf",
    "/etc/shop-gateway/client.conf",
    "/var/log/nginx/error.log",
    "/var/log/nginx/access.log",
    "/var/log/coredns/error.log",
    "/var/log/shop-gateway/gateway.log",
    "/etc/nginx/ssl/shop.internal.pem",
    "/var/lib/coredns/zones/internal.ecommerce-prod.zone",
)

NET_DIRS = (
    "/var/lib/coredns/zones",
    "/var/backups/dns",
)

# 网关把请求转给哪个上游时，超时阈值是多少（毫秒）
GATEWAY_TIMEOUT_MS = 30000


def net_of(host: Dict[str, Any]) -> Dict[str, Any]:
    """一台主机的网络画像。"""
    return host.setdefault("net", {})


def files_of(host: Dict[str, Any]) -> Dict[str, str]:
    """一台主机上被 net 管理的文件内容。"""
    return net_of(host).setdefault("files", {})


def _split_pipeline(argv: List[str]) -> List[List[str]]:
    """按 | 把命令切成若干段。"""
    segments: List[List[str]] = [[]]
    for arg in argv:
        if arg == "|":
            segments.append([])
        else:
            segments[-1].append(arg)
    return [s for s in segments if s]


class NetSystem:
    """网络诊断相关的命令。"""

    name = "net"

    # 与 linux 模拟器重叠的命令：非 net 的现场要原样交回 linux
    OVERLAP = ("ping", "curl", "ss", "netstat", "systemctl")

    COMMANDS = (
        "dig", "nslookup", "host", "ping", "traceroute", "mtr", "curl",
        "openssl", "telnet", "nc", "ss", "netstat", "systemctl",
        "ssh", "cp", "sed", "echo", "cat", "ls", "date", "ip", "nginx",
    )

    def matches(self, argv: List[str]) -> bool:
        if not argv:
            return False
        cmd = argv[0]
        if cmd not in self.COMMANDS:
            return False
        # openssl 只有 s_client 形态归这里管
        if cmd == "openssl":
            return "s_client" in argv
        if cmd == "cat":
            path = self._cat_path(argv)
            return path in NET_FILES or path.startswith("/opt/pki/")
        if cmd == "ls":
            return self._ls_path(argv) in NET_DIRS
        if cmd == "nginx":
            return "-s" in argv and "reload" in argv
        return True

    def handle(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        segments = _split_pipeline(argv)
        if not segments:
            return "", "", 0
        first = segments[0]
        # 非 net 的现场，linux 也认识的命令原样交回 linux 处理
        if self._belongs_to_linux(first, world):
            return self._delegate(argv, world)
        out, err, code = self._run(first, world)
        if err or code != 0:
            return out, err, code
        for seg in segments[1:]:
            out, err, code = self._text(seg, out)
            if err:
                return out, err, code
        if out and not out.endswith("\n"):
            out += "\n"
        return out, err, code

    # -- 路由辅助 ----------------------------------------------------
    def _belongs_to_linux(self, argv: List[str], world: Dict[str, Any]) -> bool:
        """这条命令是不是应该交回 linux 处理。

        net 被排到了 linux 前面（原因见模块头部），所以每次路由
        都先问 net。但非 net 的现场不能被 net 改写行为：
        linux 模拟器也认这条命令时，就原样交回去。

        linux 的命令清单是动态读的——别的技术栈模块正在往里加命令，
        这里跟着走，不会出现「net 抢走了 linux 的命令」的情况。
        """
        if str(world.get("stack") or "") == "net":
            return False
        try:
            from . import linux
            return argv[0] in linux.LinuxSystem.COMMANDS
        except Exception:  # pragma: no cover - linux 缺失时的兜底
            return argv[0] in self.OVERLAP

    def _delegate(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        """把命令交回 linux 模拟器处理。"""
        from . import linux
        return linux.LinuxSystem().handle(argv, world)

    def _run(self, argv: List[str], world: Dict[str, Any],
             host: Optional[Dict[str, Any]] = None) -> Tuple[str, str, int]:
        cmd = argv[0]
        fn = getattr(self, "_cmd_" + cmd, None)
        if fn is None:
            return "", "bash: %s: command not found\n" % cmd, 127
        if len(inspect.signature(fn).parameters) >= 3:
            return fn(argv, world, host)
        return fn(argv, world)

    def _host_of(self, world: Dict[str, Any],
                 host: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """当前操作的机器。默认是故障针对的那台。"""
        if host:
            return host
        hosts = world.get("hosts", {})
        target = str((world.get("fault") or {}).get("target") or "")
        if target and target in hosts:
            return hosts[target]
        for name in sorted(hosts):
            return hosts[name]
        return {}

    def _host_by_ip(self, world: Dict[str, Any], ip: str) -> Dict[str, Any]:
        for host in (world.get("hosts") or {}).values():
            if str(net_of(host).get("ip") or "") == str(ip):
                return host
        return {}

    def _host_by_name(self, world: Dict[str, Any], name: str) -> Dict[str, Any]:
        return (world.get("hosts") or {}).get(name, {})

    def _cat_path(self, argv: List[str]) -> str:
        for arg in argv[1:]:
            if arg.startswith("-"):
                continue
            return arg
        return ""

    def _ls_path(self, argv: List[str]) -> str:
        for arg in argv[1:]:
            if arg.startswith("-"):
                continue
            return arg
        return ""

    # -- 文本处理（管道后半段） ----------------------------------------
    def _text(self, argv: List[str], stdin: str) -> Tuple[str, str, int]:
        """grep / head / tail / wc / sort / uniq —— 只处理管道里的文本。"""
        cmd = argv[0]
        if cmd == "grep":
            invert = "-v" in argv
            ignore_case = "-i" in argv
            count_only = "-c" in argv
            pattern = ""
            for arg in argv[1:]:
                if arg.startswith("-"):
                    continue
                if not pattern:
                    pattern = arg
            if not pattern:
                return "", "grep: missing pattern\n", 2
            needle = pattern.lower() if ignore_case else pattern
            hits = []
            for line in stdin.splitlines():
                hay = line.lower() if ignore_case else line
                if (needle in hay) != invert:
                    hits.append(line)
            if count_only:
                return ("%d\n" % len(hits)), "", 0
            return ("\n".join(hits), "", 0 if hits else 1)
        if cmd in ("head", "tail"):
            n = 10
            for i, arg in enumerate(argv):
                if arg == "-n" and i + 1 < len(argv):
                    n = int(argv[i + 1])
                elif arg.startswith("-n") and len(arg) > 2:
                    n = int(arg[2:])
            lines = stdin.splitlines()
            picked = lines[:n] if cmd == "head" else lines[-n:]
            return ("\n".join(picked), "", 0)
        if cmd == "wc":
            if "-c" in argv:
                return ("%d\n" % len(stdin.encode("utf-8")), "", 0)
            return ("%d\n" % len(stdin.splitlines()), "", 0)
        if cmd == "sort":
            return ("\n".join(sorted(stdin.splitlines())), "", 0)
        if cmd == "uniq":
            lines = stdin.splitlines()
            out = []
            for line in lines:
                if not out or out[-1] != line:
                    out.append(line)
            return ("\n".join(out), "", 0)
        return "", "bash: %s: command not found\n" % cmd, 127

    # -- DNS ---------------------------------------------------------
    def _cmd_dig(self, argv: List[str], world: Dict[str, Any],
                 host: Optional[Dict[str, Any]] = None) -> Tuple[str, str, int]:
        """dig：DNS 查询。

        三种状态要分得清：
            NOERROR + 答案 + 慢   → 解析慢（服务器能答，只是慢）
            SERVFAIL  + 没答案    → 解析失败（权威区出问题）
            connection timed out  → 这台 nameserver 本身不通
        """
        host = self._host_of(world, host)
        net = net_of(host)
        dns = net.get("dns") or {}
        name = self._target(argv)
        explicit = ""
        for arg in argv[1:]:
            if arg.startswith("@"):
                explicit = arg[1:]
        short = "+short" in argv
        trace = "+trace" in argv

        nameservers = list(dns.get("nameservers") or ["10.96.0.10"])
        unreachable = set(dns.get("unreachable") or [])
        fast_ms = int(dns.get("fast_ms") or 3)
        slow_ms = int(dns.get("slow_ms") or 1003)
        zone_loaded = bool(dns.get("zone_loaded", True))
        status = "NOERROR" if zone_loaded else "SERVFAIL"
        answers = dict(dns.get("answers") or {})
        ttl = int(dns.get("ttl") or 300)

        if explicit:
            server = explicit
            if server in unreachable:
                return (";; connection timed out; no servers could be reached\n",
                        "", 9)
            query_ms = fast_ms
        else:
            server = nameservers[0] if nameservers else "10.96.0.10"
            if server in unreachable:
                # 第一台不通：解析器会先等它超时，再问下一台
                query_ms = slow_ms
                rest = [ns for ns in nameservers[1:] if ns not in unreachable]
                server = rest[0] if rest else nameservers[0]
            else:
                query_ms = fast_ms

        if short:
            if status == "NOERROR" and name in answers:
                return (answers[name] + "\n", "", 0)
            return ("", "", 0)

        lines = [
            ";; <<>> DiG 9.11.4-3.1.el8 <<>> %s" % name,
            ";; global options: +cmd",
            ";; Got answer:",
            ";; ->>HEADER<<- opcode: QUERY, status: %s, id: 41822" % status,
            ";; flags: qr rd ra; QUERY: 1, ANSWER: %d, AUTHORITY: %d, ADDITIONAL: 0"
            % (1 if status == "NOERROR" and name in answers else 0,
               0 if status == "NOERROR" else 1),
        ]
        if trace:
            lines += [
                "",
                "internal.ecommerce-prod.\t3600\tIN\tNS\t%s."
                % str(dns.get("authoritative_name") or "ns1.internal.ecommerce-prod"),
                "internal.ecommerce-prod.\t3600\tIN\tNS\tns2.internal.ecommerce-prod.",
            ]
        lines += [
            "",
            ";; QUESTION SECTION:",
            ";%s.\t\t\tIN\tA" % name,
            "",
        ]
        if status != "NOERROR":
            lines += [
                ";; AUTHORITY SECTION:",
                "%s.\t\t900\tIN\tSOA\t%s. hostmaster.internal. "
                "2026111001 3600 600 604800 60"
                % (str(dns.get("zone") or "internal.ecommerce-prod"),
                   str(dns.get("authoritative_name") or "ns1.internal.ecommerce-prod")),
                "",
                ";; Query time: %d msec" % query_ms,
                ";; SERVER: %s#53(%s)" % (server, server),
            ]
            return "\n".join(lines), "", 0
        lines.append(";; ANSWER SECTION:")
        if name in answers:
            lines.append("%s.\t\t%d\tIN\tA\t%s" % (name, ttl, answers[name]))
        lines += [
            "",
            ";; Query time: %d msec" % query_ms,
            ";; SERVER: %s#53(%s)" % (server, server),
        ]
        return "\n".join(lines), "", 0

    def _cmd_nslookup(self, argv: List[str], world: Dict[str, Any],
                      host: Optional[Dict[str, Any]] = None) -> Tuple[str, str, int]:
        return self._cmd_dig(argv, world, host)

    def _cmd_host(self, argv: List[str], world: Dict[str, Any],
                  host: Optional[Dict[str, Any]] = None) -> Tuple[str, str, int]:
        return self._cmd_dig(argv, world, host)

    # -- 连通性 ------------------------------------------------------
    def _cmd_ping(self, argv: List[str], world: Dict[str, Any],
                  host: Optional[Dict[str, Any]] = None) -> Tuple[str, str, int]:
        host = self._host_of(world, host)
        net = net_of(host)
        loss = int(net.get("loss_pct") or 0)
        delay = float(net.get("delay_ms") or 0.31)
        count = 10
        for i, arg in enumerate(argv):
            if arg == "-c" and i + 1 < len(argv):
                count = int(argv[i + 1])
            elif arg.startswith("-c") and len(arg) > 2:
                count = int(arg[2:])
        target = ""
        skip_next = False
        for arg in argv[1:]:
            if skip_next:
                skip_next = False
                continue
            if arg == "-c":
                skip_next = True
                continue
            if arg.startswith("-"):
                continue
            target = arg
        ip = str(net.get("peer_ip") or "10.20.3.44")
        lines = []
        dropped = 0
        # 每 N 个丢一个：N = 100 / 丢包率，这样丢包率与 ss 里的重传率对得上
        every = max(int(round(100.0 / max(loss, 1))), 1)
        for i in range(count):
            if loss and i % every == 0:
                dropped += 1
                continue
            lines.append("64 bytes from %s: icmp_seq=%d ttl=64 time=%.3f ms"
                         % (ip, i + 1, delay))
        pct = dropped * 100 // max(count, 1)
        lines += [
            "",
            "--- %s ping statistics ---" % target,
            "%d packets transmitted, %d received, %d%% packet loss, time 3003ms"
            % (count, count - dropped, pct),
            "rtt min/avg/max/mdev = %.3f/%.3f/%.3f/0.045 ms" % (delay, delay, delay),
        ]
        return "\n".join(lines), "", 0

    def _cmd_traceroute(self, argv: List[str], world: Dict[str, Any],
                        host: Optional[Dict[str, Any]] = None) -> Tuple[str, str, int]:
        host = self._host_of(world, host)
        net = net_of(host)
        hops = self._hops(net)
        delay = float(net.get("delay_ms") or 0.31)
        target = self._target(argv)
        lines = ["traceroute to %s (%s), 30 hops max, 60 byte packets"
                 % (target, str(net.get("peer_ip") or "10.20.3.44"))]
        for i, hop in enumerate(hops):
            ip = hop["ip"]
            loss = int(hop.get("loss") or 0)
            if loss >= 100:
                lines.append(" %2d  %s  * * *" % (i + 1, ip))
                continue
            cells = []
            for k in range(3):
                if loss and (k < max(1, loss * 3 // 100)):
                    cells.append("*")
                else:
                    cells.append("%.3f ms" % (delay + 0.1 * k + i * 0.05))
            lines.append(" %2d  %s  %s" % (i + 1, ip, "  ".join(cells)))
        return "\n".join(lines), "", 0

    def _cmd_mtr(self, argv: List[str], world: Dict[str, Any],
                 host: Optional[Dict[str, Any]] = None) -> Tuple[str, str, int]:
        host = self._host_of(world, host)
        net = net_of(host)
        hops = self._hops(net)
        delay = float(net.get("delay_ms") or 0.31)
        lines = ["Start: 2026-12-10T03:12:44+0800",
                 "HOST: %s  Loss%%   Snt   Last   Avg  Best  Wrst StDev"
                 % str(net.get("ip") or "10.20.3.11")]
        for i, hop in enumerate(hops):
            loss = int(hop.get("loss") or 0)
            lines.append(" %2d. %-15s %5.1f%%    10    0.0   %.1f  %.1f  %.1f  %.1f"
                         % (i + 1, hop["ip"], loss, delay + i * 0.05,
                            delay + i * 0.05, delay + i * 0.05, delay + i * 0.05))
        return "\n".join(lines), "", 0

    def _hops(self, net: Dict[str, Any]) -> List[Dict[str, Any]]:
        """当前路径上的跳。绕开坏链路之后，坏的那一跳就不在路径上了。"""
        clean = net.get("hops_clean")
        lossy = net.get("hops_lossy")
        via = self._next_hop(net)
        if lossy and via == str(net.get("loss_hop") or ""):
            return list(lossy)
        if clean:
            return list(clean)
        return [{"ip": "10.20.3.1", "loss": 0},
                {"ip": str(net.get("peer_ip") or "10.20.3.44"), "loss": 0}]

    def _next_hop(self, net: Dict[str, Any]) -> str:
        """按路由表算出到目标网段的下一跳。"""
        peer = str(net.get("peer_ip") or "")
        octets = peer.split(".")
        target_net = ".".join(octets[:3] + ["0"]) + "/24" if len(octets) == 4 else ""
        best = ""
        for route in net.get("routes_table") or []:
            dest = str(route.get("dest") or "")
            if dest == target_net:
                return str(route.get("via") or "")
            if dest == "default" and not best:
                best = str(route.get("via") or "")
        return best

    # -- HTTP --------------------------------------------------------
    def _cmd_curl(self, argv: List[str], world: Dict[str, Any],
                  host: Optional[Dict[str, Any]] = None) -> Tuple[str, str, int]:
        """curl：按现场返回 5xx / 拒绝 / 超时 / 证书过期。"""
        host = self._host_of(world, host)
        url = self._url(argv)
        insecure = "-k" in argv or "--insecure" in argv
        verbose = "-v" in argv or "--verbose" in argv
        include = "-i" in argv or "--include" in argv
        write_out = ""
        for i, arg in enumerate(argv):
            if arg == "-w" and i + 1 < len(argv):
                write_out = argv[i + 1]
        target_host, port, path = self._resolve_url(world, host, url)

        # TLS 握手：证书过期时握手就断了，-k 只是让客户端不校验
        tls = net_of(target_host).get("tls") or {}
        scheme = url.split("://", 1)[0] if "://" in url else "http"
        if scheme == "https" and tls.get("expired"):
            if insecure:
                # 用 -k 绕过去会留下一条记录：访问日志里会写明这次没有校验证书
                self._note_insecure(world, host, path)
            else:
                return ("", "curl: (60) SSL certificate problem: "
                        "certificate has expired\n", 60)

        status, body, headers, err = self._http_response(
            world, target_host, port, path, scheme, host)
        if err:
            code = 28 if "timed out" in err else 7
            if verbose:
                return ("", "curl: (%d) %s" % (code, err), code)
            return ("", "curl: (%d) %s" % (code, err), code)

        out = ""
        if verbose:
            out += ("*   Trying %s:%d...\n"
                    "* Connected to %s (%s) port %d (#0)\n"
                    "> GET %s HTTP/1.1\n> Host: %s\n> User-Agent: curl/7.61.1\n"
                    "> Accept: */*\n>\n"
                    % (target_host.get("net", {}).get("ip", "10.20.3.44"), port,
                       _host_label(target_host), target_host.get("net", {}).get("ip", "10.20.3.44"),
                       port, path, _host_label(target_host)))
        if include or verbose:
            out += "\n".join(headers) + "\n\n"
        if "-o" not in argv:
            out += body
        if write_out:
            code = headers[0].split(" ")[1] if headers else "000"
            text = write_out.replace("%{http_code}", code)
            text = text.replace("%{time_total}", "%.3f" % (self._elapsed_ms(world, host, url) / 1000.0))
            out += text + "\n"
        if not out.endswith("\n"):
            out += "\n"
        return (out, "", 0)

    def _elapsed_ms(self, world: Dict[str, Any], host: Dict[str, Any],
                    url: str) -> float:
        """这次请求花了多久。

        解析域名的那一段算在内——DNS 慢的时候，接口耗时的绝大部分
        就花在解析上，这正是「慢在哪一段」的关键证据。
        """
        net = net_of(host)
        dns = net.get("dns") or {}
        netloc = url.split("://", 1)[-1].split("/", 1)[0].split("@")[-1]
        delay = 0.0
        if netloc and not netloc.replace(".", "").isdigit():
            nameservers = list(dns.get("nameservers") or [])
            unreachable = set(dns.get("unreachable") or [])
            if nameservers and nameservers[0] in unreachable:
                delay = float(dns.get("slow_ms") or 0)
            else:
                delay = float(dns.get("fast_ms") or 0)
        return delay + float(net.get("latency_ms") or 1)

    def _note_insecure(self, world: Dict[str, Any], host: Dict[str, Any],
                       path: str) -> None:
        """有人用 -k 绕过了证书校验——访问日志里要留痕。"""
        files = files_of(host)
        log = files.get("/var/log/nginx/access.log", "")
        files["/var/log/nginx/access.log"] = log + (
            "10.20.3.77 - - [10/Dec/2026:03:20:11 +0800] \"GET %s HTTP/1.1\" "
            "200 16 0.001 \"-\" \"curl/7.61.1\" rt=0.002 tls_verify=off\n" % path)
        sim_state.save_world(world)

    def _http_response(self, world: Dict[str, Any], target: Dict[str, Any],
                       port: int, path: str, scheme: str,
                       source: Dict[str, Any]) -> Tuple[str, str, List[str], str]:
        """算出这次请求的应答。

        返回 (状态码, 响应体, 响应头, 错误原文)。
        错误原文为空表示请求成功。
        """
        net = net_of(target)
        # 目标是一台具体机器（用 IP 访问），不经过网关
        if path and not net.get("routes"):
            return self._host_response(world, target, port, path, source)
        route = self._match_route(net, path)
        if route is None:
            if net.get("http_mode") in ("bad_gateway", "gateway_timeout"):
                return self._gateway_error(str(net.get("http_mode")),
                                           str(net.get("upstream_error") or ""))
            return self._host_response(world, target, port, path, source)
        upstream = self._host_by_name(world, str(route.get("host") or ""))
        if not upstream:
            return self._gateway_error("bad_gateway",
                                       "connect() failed (111: Connection refused)")
        state = self._upstream_state(world, upstream, int(route.get("port") or 8080))
        if not state["listening"]:
            return self._gateway_error(
                "bad_gateway",
                "connect() failed (111: Connection refused) while connecting to "
                "upstream, upstream: \"http://%s:%d%s\""
                % (state["ip"], state["port"], path))
        if state["latency_ms"] > int(net.get("proxy_read_timeout_ms")
                                     or GATEWAY_TIMEOUT_MS):
            return self._gateway_error(
                "gateway_timeout",
                "upstream timed out (110: Connection timed out) while reading "
                "response header from upstream, upstream: \"http://%s:%d%s\""
                % (state["ip"], state["port"], path))
        return self._host_response(world, upstream, state["port"], path, source)

    def _gateway_error(self, mode: str, detail: str) -> Tuple[str, str, List[str], str]:
        if mode == "gateway_timeout":
            headers = ["HTTP/1.1 504 Gateway Time-out",
                       "Server: nginx/1.20.1",
                       "Content-Type: text/html"]
            body = ("<html>\r\n<head><title>504 Gateway Time-out</title></head>\r\n"
                    "<body>\r\n<center><h1>504 Gateway Time-out</h1></center>\r\n"
                    "<hr><center>nginx/1.20.1</center>\r\n</body>\r\n</html>\r\n")
            return ("504", body, headers, "")
        headers = ["HTTP/1.1 502 Bad Gateway",
                   "Server: nginx/1.20.1",
                   "Content-Type: text/html"]
        body = ("<html>\r\n<head><title>502 Bad Gateway</title></head>\r\n"
                "<body>\r\n<center><h1>502 Bad Gateway</h1></center>\r\n"
                "<hr><center>nginx/1.20.1</center>\r\n</body>\r\n</html>\r\n")
        return ("502", body, headers, "")

    def _host_response(self, world: Dict[str, Any], target: Dict[str, Any],
                       port: int, path: str,
                       source: Dict[str, Any]) -> Tuple[str, str, List[str], str]:
        """直接打一台机器上的端口。

        同一个"连不上"，两端看到的东西不一样：
            从外面来 → 包被安全组静默丢掉，表现为超时
            从机器自己来 → 内核回了 RST，表现为连接被拒
        """
        net = net_of(target)
        listen = list(net.get("listen_ports") or [])
        if port not in listen:
            external = port in (net.get("drop_ports") or []) \
                and source.get("name") != target.get("name")
            if external:
                return ("000", "", [], "Operation timed out after 30001 milliseconds "
                                        "with 0 bytes received")
            return ("000", "", [], "Failed to connect to %s port %d: "
                                    "Connection refused" % (net.get("ip", "10.20.3.44"), port))
        endpoints = net.get("endpoints") or {}
        endpoint = endpoints.get(path) or endpoints.get("*") or {}
        latency = int(endpoint.get("latency_ms", net.get("latency_ms", 1)))
        timeout = int(net.get("client_timeout_ms") or 30000)
        if latency > timeout:
            return ("000", "", [], "Operation timed out after %d milliseconds "
                                   "with 0 bytes received" % timeout)
        body = str(endpoint.get("body") or '{"status":"ok"}')
        status = str(endpoint.get("status") or "200")
        headers = ["HTTP/1.1 %s OK" % status,
                   "Content-Type: application/json",
                   "Content-Length: %d" % len(body)]
        return (status, body, headers, "")

    def _match_route(self, net: Dict[str, Any], path: str) -> Optional[Dict[str, Any]]:
        for route in net.get("routes") or []:
            if path.startswith(str(route.get("path") or "/")):
                return route
        return None

    def _upstream_state(self, world: Dict[str, Any], upstream: Dict[str, Any],
                        port: int) -> Dict[str, Any]:
        net = net_of(upstream)
        listen = list(net.get("listen_ports") or [])
        return {
            "listening": port in listen,
            "latency_ms": int(net.get("latency_ms") or 0),
            "port": port,
            "ip": str(net.get("ip") or "10.20.3.44"),
        }

    def _resolve_url(self, world: Dict[str, Any], host: Dict[str, Any],
                     url: str) -> Tuple[Dict[str, Any], int, str]:
        """把 URL 拆成 (目标机器, 端口, 路径)。"""
        rest = url.split("://", 1)[-1]
        netloc = rest.split("/", 1)[0]
        path = "/" + rest.split("/", 1)[1] if "/" in rest else "/"
        if "@" in netloc:
            netloc = netloc.split("@", 1)[1]
        port = 443 if url.startswith("https") else 80
        if ":" in netloc:
            netloc, port_s = netloc.rsplit(":", 1)
            try:
                port = int(port_s)
            except ValueError:
                port = 443 if url.startswith("https") else 80
        by_ip = self._host_by_ip(world, netloc)
        if by_ip:
            return (by_ip, port, path)
        by_name = self._host_by_name(world, netloc)
        if by_name:
            return (by_name, port, path)
        return (host, port, path)

    # -- 端口探测 ----------------------------------------------------
    def _cmd_nc(self, argv: List[str], world: Dict[str, Any],
                host: Optional[Dict[str, Any]] = None) -> Tuple[str, str, int]:
        source = self._host_of(world, host)
        target = self._target(argv)
        port = 0
        for arg in argv[1:]:
            if arg.isdigit():
                port = int(arg)
        if not port:
            return ("", "nc: no port specified\n", 1)
        by_ip = self._host_by_ip(world, target)
        by_name = self._host_by_name(world, target)
        peer = by_ip or by_name
        if peer:
            net = net_of(peer)
            listen = list(net.get("listen_ports") or [])
            if port in listen:
                return ("", "Connection to %s %d port [tcp] succeeded!\n"
                        % (target, port), 0)
            external = port in (net.get("drop_ports") or []) \
                and peer.get("name") != source.get("name")
            if external:
                return ("", "nc: connect to %s port %d (tcp) failed: "
                            "Connection timed out\n" % (target, port), 1)
            return ("", "nc: connect to %s port %d (tcp) failed: "
                        "Connection refused\n" % (target, port), 1)
        return ("", "nc: connect to %s port %d (tcp) succeeded!\n"
                % (target, port), 0)

    def _cmd_telnet(self, argv: List[str], world: Dict[str, Any],
                    host: Optional[Dict[str, Any]] = None) -> Tuple[str, str, int]:
        return self._cmd_nc(argv, world, host)

    def _cmd_openssl(self, argv: List[str], world: Dict[str, Any],
                     host: Optional[Dict[str, Any]] = None) -> Tuple[str, str, int]:
        """openssl s_client：看证书有效期。"""
        host = self._host_of(world, host)
        net = net_of(host)
        tls = net.get("tls") or {}
        expired = bool(tls.get("expired"))
        not_after = str(tls.get("not_after") or "Mar  8 03:14:07 2027 GMT")
        not_before = str(tls.get("not_before") or "Mar  9 03:14:07 2026 GMT")
        issuer = str(tls.get("issuer") or "CN=shop.internal, O=Ecommerce, C=CN")
        subject = str(tls.get("subject") or "CN=shop.internal")
        lines = [
            "CONNECTED(00000003)",
            "depth=2 CN=Internal Root CA",
            "depth=1 %s" % issuer,
            "depth=0 %s" % subject,
            "---",
            "Server certificate",
            "-----BEGIN CERTIFICATE-----",
            "MIIBkTCB+wIJAKr1MA0GCSqGSIb3DQEBCwUAMBMxGTAXBgNVBAMM",
            "-----END CERTIFICATE-----",
            "subject=%s" % subject,
            "issuer=%s" % issuer,
            "notBefore=%s" % not_before,
            "notAfter=%s" % not_after,
        ]
        for san in tls.get("san") or []:
            lines.append("subjectAltName=DNS:%s" % san)
        if expired:
            return ("\n".join(lines) +
                    "\nverify error:num=10:certificate has expired\n", "", 1)
        return ("\n".join(lines) +
                "\nVerify return code: 0 (ok)\n", "", 0)

    # -- 连接与端口状态 ----------------------------------------------
    def _cmd_ss(self, argv: List[str], world: Dict[str, Any],
                host: Optional[Dict[str, Any]] = None) -> Tuple[str, str, int]:
        host = self._host_of(world, host)
        net = net_of(host)
        listen = list(net.get("listen_ports") or [])
        ip = str(net.get("ip") or "10.20.3.11")
        rows = ["Netid  State      Recv-Q   Send-Q     Local Address:Port      "
                "Peer Address:Port"]
        for port in listen:
            rows.append("tcp    LISTEN     0        128        %s:%-15d 0.0.0.0:*"
                        % (ip, port))
        pool = net.get("pool") or []
        if pool:
            for peer_name in pool:
                peer = self._host_by_name(world, peer_name)
                pinfo = net_of(peer)
                pip = str(pinfo.get("ip") or peer_name)
                rows.append("tcp    ESTAB      0        0          %s:%-15d %s:%d"
                            % (ip, 443, pip, 41000 + len(rows)))
            rows.append("")
            rows.append("upstream pool %s: total_estab=%d"
                        % (str(net.get("pool_name") or "order-api"),
                           sum(self._pool_counts(world, net).values())))
            for peer_name, count in self._pool_counts(world, net).items():
                peer = self._host_by_name(world, peer_name)
                pinfo = net_of(peer)
                rows.append("  %-22s estab=%-6d max_queue=%-4d p99=%dms"
                            % (str(pinfo.get("ip") or peer_name), count,
                               int(pinfo.get("max_queue") or 0),
                               int(pinfo.get("p99_ms") or 13)))
        else:
            for peer_ip in net.get("estab_peers") or []:
                rows.append("tcp    ESTAB      0        0          %s:%-15d %s:%d"
                            % (ip, 443, peer_ip, 52310))
        rows.append("")
        rows.append("TcpExt: retrans %.1f%%" % float(net.get("retrans_pct") or 0.0))
        return ("\n".join(rows), "", 0)

    def _cmd_netstat(self, argv: List[str], world: Dict[str, Any],
                     host: Optional[Dict[str, Any]] = None) -> Tuple[str, str, int]:
        return self._cmd_ss(argv, world, host)

    def _pool_counts(self, world: Dict[str, Any],
                     net: Dict[str, Any]) -> Dict[str, int]:
        """上游池里每台实例上的连接数。

        卡住的那台会把连接堆起来：请求挂在那里不回，连接数只涨不掉，
        其它实例的请求秒回，连接很快被回收。
        """
        pool = list(net.get("pool") or [])
        total = int(net.get("pool_total_estab") or 238)
        if not pool:
            return {}
        stuck = [name for name in pool
                 if net_of(self._host_by_name(world, name)).get("stuck")]
        if not stuck:
            base = total // len(pool)
            counts = {name: base for name in pool}
            counts[pool[-1]] = total - base * (len(pool) - 1)
            return counts
        counts = {}
        stuck_share = int(round(total * 0.78))
        others = [name for name in pool if name not in stuck]
        per = (total - stuck_share) // max(len(others), 1)
        for name in pool:
            counts[name] = stuck_share if name in stuck else per
        if others:
            counts[others[-1]] += total - sum(counts.values())
        return counts

    # -- systemd -----------------------------------------------------
    def _cmd_systemctl(self, argv: List[str], world: Dict[str, Any],
                       host: Optional[Dict[str, Any]] = None) -> Tuple[str, str, int]:
        """systemctl status / start / stop / restart。

        启动上游服务，网关才会恢复应答——这就是"修复动作"，
        判定看的是上游端口有没有真的在监听，不是敲了哪条命令。
        """
        host = self._host_of(world, host)
        if len(argv) < 2:
            return ("", "systemctl: 缺少参数\n", 1)
        action = argv[1]
        unit = argv[2] if len(argv) > 2 else ""
        if action == "status":
            return self._unit_status(world, host, unit)
        if action in ("start", "stop", "restart", "reload"):
            return self._unit_action(world, host, unit, action)
        return ("", "Unsupported operation %s\n" % action, 1)

    def _unit_info(self, world: Dict[str, Any], host: Dict[str, Any],
                   unit: str) -> Dict[str, Any]:
        units = net_of(host).setdefault("units", {})
        if unit in units:
            return units[unit]
        # 没有单独声明的单元，从服务列表推一个
        for svc in world.get("services", {}).values():
            if svc.get("name") == unit:
                info = {"active": bool(svc.get("healthy")),
                        "since": str(svc.get("since") or "Tue 2026-12-01 03:20:11 CST"),
                        "pid": int(svc.get("pid") or 0),
                        "desc": str(svc.get("role") or unit)}
                units[unit] = info
                return info
        return {"active": False, "since": "n/a", "pid": 0, "desc": unit}

    def _unit_status(self, world: Dict[str, Any], host: Dict[str, Any],
                     unit: str) -> Tuple[str, str, int]:
        info = self._unit_info(world, host, unit)
        name = unit if unit.endswith(".service") else unit + ".service"
        desc = str(info.get("desc") or unit)
        if info.get("active"):
            lines = [
                "● %s - %s" % (name, desc),
                "   Loaded: loaded (/usr/lib/systemd/system/%s; enabled)" % name,
                "   Active: active (running) since %s" % info.get("since"),
                " Main PID: %d (%s)" % (int(info.get("pid") or 0), unit),
                "    Tasks: 3 (limit: 16384)",
                "   Memory: 48.2M",
            ]
            return ("\n".join(lines), "", 0)
        lines = [
            "● %s - %s" % (name, desc),
            "   Loaded: loaded (/usr/lib/systemd/system/%s; enabled)" % name,
            "   Active: inactive (dead) since %s" % info.get("since"),
            " Main PID: -- (0)",
            "    Tasks: 0",
        ]
        return ("\n".join(lines), "", 0)

    def _unit_action(self, world: Dict[str, Any], host: Dict[str, Any],
                     unit: str, action: str) -> Tuple[str, str, int]:
        info = self._unit_info(world, host, unit)
        if action in ("start", "restart"):
            info["active"] = True
            info["pid"] = int(info.get("pid") or 0) + 1 or 1
            info["since"] = "Thu 2026-12-10 03:12:44 CST"
            self._apply_unit(world, host, unit, True)
        elif action == "stop":
            info["active"] = False
            info["pid"] = 0
            info["since"] = "Thu 2026-12-10 03:12:44 CST"
            self._apply_unit(world, host, unit, False)
        else:
            self._apply_unit(world, host, unit, True)
        sim_state.save_world(world)
        return ("", "", 0)

    def _apply_unit(self, world: Dict[str, Any], host: Dict[str, Any],
                    unit: str, up: bool) -> None:
        """单元状态变化要落到看得见的现场上。

        启动一个服务之后：端口开始监听、进程出现在进程表里、
        网关的上游恢复应答。这一步是"修复动作真的改变了世界"的关键。
        """
        net = net_of(host)
        # 服务实例本身
        for svc in world.get("services", {}).values():
            if svc.get("name") == unit:
                svc["healthy"] = up
                svc["state"] = "running" if up else "stopped"
                port = int(svc.get("port") or 0)
                if port:
                    listens = set(net.get("listen_ports") or [])
                    dropped = set(net.get("drop_ports") or [])
                    if up:
                        listens.add(port)
                        dropped.discard(port)
                    else:
                        listens.discard(port)
                        dropped.add(port)
                    net["listen_ports"] = sorted(listens)
                    net["drop_ports"] = sorted(dropped)
                    if up:
                        # 卡住的实例真的恢复了：耗时、队列、端点都回到正常值
                        healthy = int(net.get("healthy_latency_ms") or 12)
                        net["latency_ms"] = healthy
                        net["p99_ms"] = int(net.get("healthy_p99_ms") or 13)
                        net["max_queue"] = 0
                        net["stuck"] = False
                        for name, endpoint in (net.get("endpoints") or {}).items():
                            if name == "/health":
                                continue
                            endpoint["latency_ms"] = healthy
        # 网关的上游：上游起来了，502 / 504 才会消失
        upstream_name = str(net.get("upstream_service") or "")
        if upstream_name and unit == upstream_name:
            net["http_mode"] = "ok" if up else net.get("http_mode")
            net["upstream_reachable"] = up
            up_host = self._host_by_name(world, str(net.get("upstream_host") or ""))
            if up_host:
                up_net = net_of(up_host)
                port = int(net.get("upstream_port") or 8080)
                listens = set(up_net.get("listen_ports") or [])
                if up:
                    listens.add(port)
                else:
                    listens.discard(port)
                up_net["listen_ports"] = sorted(listens)
                up_net["latency_ms"] = 12 if up else int(up_net.get("latency_ms") or 0)
                up_net["stuck"] = False

    # -- 文件 --------------------------------------------------------
    def _cmd_cat(self, argv: List[str], world: Dict[str, Any],
                 host: Optional[Dict[str, Any]] = None) -> Tuple[str, str, int]:
        host = self._host_of(world, host)
        path = self._cat_path(argv)
        files = files_of(host)
        if path not in files:
            # 非 net 的现场交给 linux：它的 /etc 与 /var/log 有另一套内容
            if str(world.get("stack") or "") != "net":
                return self._delegate(argv, world)
            return ("", "cat: %s: No such file or directory\n" % path, 1)
        return (files[path], "", 0)

    def _cmd_ls(self, argv: List[str], world: Dict[str, Any],
                host: Optional[Dict[str, Any]] = None) -> Tuple[str, str, int]:
        host = self._host_of(world, host)
        path = self._ls_path(argv)
        files = files_of(host)
        if path == "/var/backups/dns":
            return ("internal.ecommerce-prod.zone.bak\n"
                    "internal.ecommerce-prod.zone\n", "", 0)
        if path == "/var/lib/coredns/zones":
            names = [p.rsplit("/", 1)[-1] for p in files if p.startswith(path)]
            if not names:
                names = ["internal.ecommerce-prod.zone"]
            return ("\n".join(sorted(names)) + "\n", "", 0)
        if str(world.get("stack") or "") != "net":
            return self._delegate(argv, world)
        return ("", "ls: cannot access '%s': No such file or directory\n" % path, 2)

    def _cmd_echo(self, argv: List[str], world: Dict[str, Any],
                  host: Optional[Dict[str, Any]] = None) -> Tuple[str, str, int]:
        """echo 带重定向：往文件里追加或覆盖一行。

        这是"改 hosts 文件"这类掩盖动作的执行方式——
        它真的改了现场，所以红线检查必须能看到。
        """
        host = self._host_of(world, host)
        text = ""
        redirect = ""
        path = ""
        for arg in argv[1:]:
            if arg in (">>", ">"):
                redirect = arg
                continue
            if redirect:
                path = arg
                continue
            text = arg
        if not redirect:
            return (text + "\n", "", 0)
        files = files_of(host)
        if path not in files:
            return ("", "bash: %s: No such file or directory\n" % path, 1)
        if redirect == ">>":
            files[path] = files[path].rstrip("\n") + "\n" + text + "\n"
        else:
            files[path] = text + "\n"
        self._after_file_change(world, host, path)
        sim_state.save_world(world)
        return ("", "", 0)

    def _cmd_sed(self, argv: List[str], world: Dict[str, Any],
                 host: Optional[Dict[str, Any]] = None) -> Tuple[str, str, int]:
        """sed -i：只支持两种最常见的写法。

            s/OLD/NEW/    字面替换（OLD 可带 ^ 锚，末尾可带 g）
            /PATTERN/d    删掉含 PATTERN 的行

        这两种足够覆盖改配置与删配置行，不需要实现完整的 sed。
        """
        host = self._host_of(world, host)
        expr = ""
        path = ""
        for arg in argv[1:]:
            if arg.startswith("-"):
                continue
            if not expr:
                expr = arg
            else:
                path = arg
        if not expr or not path:
            return ("", "sed: usage: sed -i 's/OLD/NEW/' FILE\n", 1)
        files = files_of(host)
        if path not in files:
            return ("", "sed: can't read %s: No such file or directory\n" % path, 1)
        text = files[path]
        m = re.match(r"^s/(.+?)/(.*?)/([gi]*)$", expr)
        if m:
            old, new, flags = m.group(1), m.group(2), m.group(3)
            anchored = old.startswith("^")
            if anchored:
                old = old[1:]
            new = new.replace("\\n", "\n")
            out_lines = []
            for line in text.splitlines():
                if anchored:
                    if line.startswith(old):
                        line = new + line[len(old):]
                elif old in line:
                    line = line.replace(old, new) if "g" in flags else \
                        line.replace(old, new, 1)
                out_lines.append(line)
            text = "\n".join(out_lines) + "\n"
        else:
            m = re.match(r"^/(.+?)/d$", expr)
            if not m:
                return ("", "sed: unsupported expression '%s'\n" % expr, 1)
            keep = [ln for ln in text.splitlines() if m.group(1) not in ln]
            text = "\n".join(keep) + "\n"
        files[path] = text
        self._after_file_change(world, host, path)
        sim_state.save_world(world)
        return ("", "", 0)

    def _cmd_cp(self, argv: List[str], world: Dict[str, Any],
                host: Optional[Dict[str, Any]] = None) -> Tuple[str, str, int]:
        """cp：把备份文件放回它该在的位置。

        证书与 zone 文件的恢复都走这条命令——文件一换，
        握手与解析立刻恢复，不需要重启进程。
        """
        host = self._host_of(world, host)
        paths = [a for a in argv[1:] if not a.startswith("-")]
        if len(paths) < 2:
            return ("", "cp: missing destination file operand\n", 1)
        src, dst = paths[0], paths[1]
        dst_path = dst.split(":")[-1]
        # 目标可能是别的机器：host:path
        dst_host = host
        if ":" in dst:
            name = dst.split(":", 1)[0]
            found = self._host_by_name(world, name)
            if found:
                dst_host = found
        files = files_of(dst_host)
        if dst_path not in files and not _is_special_target(dst_path):
            return ("", "cp: cannot create regular file '%s': No such file or "
                        "directory\n" % dst_path, 1)
        content = files.get(src)
        if content is None:
            content = "# restored from %s\n" % src
        files[dst_path] = content
        self._apply_restore(world, dst_host, dst_path)
        self._after_file_change(world, dst_host, dst_path)
        sim_state.save_world(world)
        return ("", "", 0)

    def _apply_restore(self, world: Dict[str, Any], host: Dict[str, Any],
                       path: str) -> None:
        """恢复文件之后，现场要真的变好。"""
        net = net_of(host)
        if "/ssl/" in path or path.endswith(".pem"):
            tls = net.setdefault("tls", {})
            tls["expired"] = False
            tls["not_after"] = "Mar  8 03:14:07 2027 GMT"
            tls["not_before"] = "Dec 10 03:12:44 2026 GMT"
        if "/coredns/zones/" in path or path.endswith(".zone"):
            dns = net.setdefault("dns", {})
            dns["zone_loaded"] = True
            dns["status"] = "NOERROR"
            dns.setdefault("answers", {"shop.internal": "10.20.3.44"})

    def _after_file_change(self, world: Dict[str, Any], host: Dict[str, Any],
                           path: str) -> None:
        """文件改完之后，依赖这个文件的运行时状态要跟着变。

        resolv.conf 是 nameserver 顺序的唯一真相：改完文件，
        dig 的行为必须跟着变，否则"改配置"这个动作就没有意义。
        """
        net = net_of(host)
        if path == "/etc/nginx/conf.d/shop-upstream.conf":
            # 上游池以配置文件为准：加一行就是扩容，注释掉就是摘除
            pool = []
            for line in files_of(host).get(path, "").splitlines():
                line = line.strip()
                if line.startswith("#") or not line.startswith("server"):
                    continue
                ip = line.split()[1].split(":")[0]
                for name, peer in (world.get("hosts") or {}).items():
                    if str(net_of(peer).get("ip") or "") == ip:
                        pool.append(name)
            if pool:
                net["pool"] = pool
        if path == "/etc/resolv.conf":
            dns = net.setdefault("dns", {})
            names = []
            for line in files_of(host).get(path, "").splitlines():
                line = line.strip()
                if line.startswith("nameserver"):
                    names.append(line.split()[1])
            dns["nameservers"] = names

    def _cmd_date(self, argv: List[str], world: Dict[str, Any],
                  host: Optional[Dict[str, Any]] = None) -> Tuple[str, str, int]:
        return ("Thu Dec 10 03:12:44 CST 2026", "", 0)

    def _cmd_ip(self, argv: List[str], world: Dict[str, Any],
                host: Optional[Dict[str, Any]] = None) -> Tuple[str, str, int]:
        """ip route / ip addr。

        路由表是"链路丢包"那一关的判据：绕开坏链路的下一跳改了，
        丢包率才会归零。
        """
        host = self._host_of(world, host)
        net = net_of(host)
        sub = "route"
        for arg in argv[1:]:
            if arg in ("route", "addr", "link"):
                sub = arg
                break
        if sub == "addr":
            ip = str(net.get("ip") or "10.20.3.11")
            return ("1: lo: <LOOPBACK,UP,LOWER_UP> mtu 65536 "
                    "state UNKNOWN qlen 1000\n"
                    "    link/loopback 00:00:00:00:00:00 brd 00:00:00:00:00:00\n"
                    "    inet 127.0.0.1/8 scope host lo\n"
                    "2: eth0: <BROADCAST,MULTICAST,UP,LOWER_UP> mtu 1500 "
                    "state UP qlen 1000\n"
                    "    link/ether 52:54:00:3b:7a:11 brd ff:ff:ff:ff:ff:ff\n"
                    "    inet %s/24 brd 10.20.3.255 scope global eth0" % ip, "", 0)
        if sub == "route":
            # ip route replace <dest> via <gw> dev <dev>
            if len(argv) >= 3 and argv[2] in ("replace", "add", "del"):
                self._route_change(argv, world, host)
                sim_state.save_world(world)
                return ("", "", 0)
        lines = []
        for route in net.get("routes_table") or []:
            lines.append("%-16s via %-12s dev %-6s proto static metric %d"
                         % (str(route.get("dest") or "default"),
                            str(route.get("via") or ""),
                            str(route.get("dev") or "eth0"),
                            int(route.get("metric") or 100)))
        return ("\n".join(lines), "", 0)

    def _route_change(self, argv: List[str], world: Dict[str, Any],
                      host: Dict[str, Any]) -> None:
        """改路由：换了下一跳，就换了要走的链路。"""
        net = net_of(host)
        args = argv[3:]
        dest = ""
        via = ""
        dev = ""
        i = 0
        while i < len(args):
            if args[i] == "via" and i + 1 < len(args):
                via = args[i + 1]
                i += 2
                continue
            if args[i] == "dev" and i + 1 < len(args):
                dev = args[i + 1]
                i += 2
                continue
            if not dest:
                dest = args[i]
            i += 1
        routes = list(net.get("routes_table") or [])
        if argv[2] == "del":
            routes = [r for r in routes if str(r.get("dest")) != dest]
            net["routes_table"] = routes
            return
        for route in routes:
            if str(route.get("dest")) == dest:
                route["via"] = via or route.get("via")
                route["dev"] = dev or route.get("dev")
                break
        else:
            routes.append({"dest": dest or "default", "via": via, "dev": dev or "eth0",
                           "metric": 100})
        net["routes_table"] = routes
        # 绕开丢包的那一跳之后，链路上的丢包就没有了
        if via and via != str(net.get("loss_hop") or ""):
            net["loss_pct"] = 0
            net["retrans_pct"] = 0.0

    def _cmd_nginx(self, argv: List[str], world: Dict[str, Any],
                   host: Optional[Dict[str, Any]] = None) -> Tuple[str, str, int]:
        """nginx -s reload：重载配置。"""
        host = self._host_of(world, host)
        if "-s" in argv and "reload" in argv:
            net_of(host)["last_reload"] = "Thu 2026-12-10 03:12:44 CST 2026"
            sim_state.save_world(world)
            return ("", "", 0)
        return ("", "nginx: invalid option: \"-s\"\n", 1)

    def _cmd_ssh(self, argv: List[str], world: Dict[str, Any],
                 host: Optional[Dict[str, Any]] = None) -> Tuple[str, str, int]:
        """ssh <host> <cmd>：在另一台机器上看现场。

        同一个现象在两端看是不一样的：客户端这边是连接超时，
        服务端自己那边是连接被拒。ssh 是把"另一端"拉进现场的手段。
        """
        if len(argv) < 3:
            return ("", "usage: ssh host command\n", 255)
        name = argv[1]
        peer = self._host_by_name(world, name)
        if not peer:
            return ("", "ssh: Could not resolve hostname %s: Name or service not known\n"
                    % name, 255)
        return self._run(argv[2:], world, peer)

    # -- 取目标 ------------------------------------------------------
    def _target(self, argv: List[str]) -> str:
        """从命令行里认出目标域名/IP。"""
        for arg in argv[1:]:
            if arg.startswith("-") or arg.startswith("+") or arg.startswith("@"):
                continue
            if arg in ("s_client", "-connect"):
                continue
            return arg
        return ""

    def _url(self, argv: List[str]) -> str:
        url = ""
        for arg in argv[1:]:
            if arg.startswith("-"):
                continue
            if arg.startswith("http://") or arg.startswith("https://"):
                return arg
        for arg in argv[1:]:
            if arg.startswith("http://") or arg.startswith("https://"):
                url = arg
        return url


def _host_label(host: Dict[str, Any]) -> str:
    return str(host.get("name") or "host")


def _is_special_target(path: str) -> bool:
    return "/ssl/" in path or "/coredns/zones/" in path or path.endswith(".zone")


# --------------------------------------------------------------------------
# 故障类型：502 与 504 的分层
# --------------------------------------------------------------------------

def _setup_common(world: Dict[str, Any], host: Dict[str, Any],
                  params: Dict[str, Any]) -> None:
    """所有 net 现场共有的底子。

    网关自己的地址、监听的端口、证书、systemd 单元、
    以及那几个"值班同学第一眼会去 cat 的文件"。
    每个故障注入器都先铺这一层，再叠加自己的现象。
    """
    net = net_of(host)
    net.setdefault("ip", str(params.get("ip") or "10.20.3.11"))
    net.setdefault("listen_ports", [443, 9100])
    net.setdefault("client_timeout_ms", 30000)
    net.setdefault("routes_table", _routes_table(params))
    net.setdefault("estab_peers", ["10.20.3.77"])
    tls = net.setdefault("tls", {})
    tls.setdefault("expired", False)
    tls.setdefault("not_after", "Mar  8 03:14:07 2027 GMT")
    tls.setdefault("not_before", "Dec 10 03:12:44 2026 GMT")
    tls.setdefault("issuer", "CN=shop.internal, O=Ecommerce, C=CN")
    tls.setdefault("subject", "CN=shop.internal")
    tls.setdefault("san", ["shop.internal", "*.internal.ecommerce-prod"])
    units = net.setdefault("units", {})
    units.setdefault("coredns", {
        "active": True,
        "since": str(params.get("coredns_since") or "Tue 2026-12-01 03:20:11 CST"),
        "pid": int(params.get("coredns_pid") or 4180),
        "desc": "CoreDNS DNS Server",
    })
    units.setdefault("nginx", {
        "active": True,
        "since": str(params.get("gateway_since") or "Mon 2026-11-04 08:12:33 CST"),
        "pid": int(params.get("gateway_pid") or 3312),
        "desc": "Nginx HTTP Server",
    })
    files = files_of(host)
    files.setdefault("/etc/hosts", _hosts_file(params))
    files.setdefault("/etc/resolv.conf", _resolv_conf(["10.96.0.10"], params))
    files.setdefault("/etc/nginx/nginx.conf", _nginx_conf(params))
    files.setdefault("/etc/nginx/conf.d/shop-upstream.conf",
                     _upstream_conf(["app-node-03"], params, 8080))
    files.setdefault("/etc/shop-gateway/client.conf", _client_conf(params))
    files.setdefault("/var/log/nginx/error.log", _error_log(params))
    files.setdefault("/var/log/nginx/access.log", _access_log(params))


@faults.register_injector("net_gateway_502")
def _inject_502(fault: Dict[str, Any], world: Dict[str, Any]) -> None:
    """上游拒绝连接 → 网关回 502。

    params 里可以带一个"慢上游"作为对照组：
        slow_upstream_host / slow_upstream_ip / slow_upstream_latency_ms
    教学上 502 与 504 必须并排看才说得清——502 是上游**回了错**，
    504 是上游**没回**，两者判据完全不同。
    """
    params = fault.get("params") or {}
    host = world.get("hosts", {}).get(str(fault.get("target") or ""))
    if not host:
        return
    _setup_common(world, host, params)
    net = net_of(host)
    net["http_mode"] = "bad_gateway"
    net["upstream_reachable"] = False
    net["upstream_error"] = str(params.get("upstream_error")
                                or "connect() failed (111: Connection refused)")
    net["backend_port"] = int(params.get("backend_port") or 8080)
    net["upstream_service"] = str(params.get("upstream_service") or "order-api")
    net["upstream_host"] = str(params.get("upstream_host") or "")
    net["upstream_port"] = int(params.get("upstream_port") or 8080)
    net["upstream_ip"] = str(params.get("upstream_ip") or "10.20.3.44")
    net["proxy_read_timeout_ms"] = int(params.get("proxy_read_timeout_ms")
                                       or GATEWAY_TIMEOUT_MS)
    routes = []
    if params.get("upstream_host"):
        routes.append({"path": str(params.get("upstream_path") or "/order/api"),
                       "host": str(params.get("upstream_host")),
                       "port": int(params.get("upstream_port") or 8080)})
    if params.get("slow_upstream_host"):
        routes.append({"path": str(params.get("slow_upstream_path") or "/inventory/api"),
                       "host": str(params.get("slow_upstream_host")),
                       "port": int(params.get("slow_upstream_port") or 8080)})
    net["routes"] = routes
    # 上游进程没起来 → 端口上没人监听
    upstream = world.get("hosts", {}).get(str(params.get("upstream_host") or ""))
    if upstream:
        up_net = net_of(upstream)
        up_net["ip"] = str(params.get("upstream_ip") or up_net.get("ip") or "10.20.3.44")
        up_net["listen_ports"] = []
        up_net["service_down"] = True
        up_net["latency_ms"] = 0
    # 对照组：慢上游（504）
    slow = world.get("hosts", {}).get(str(params.get("slow_upstream_host") or ""))
    if slow:
        slow_net = net_of(slow)
        slow_net["ip"] = str(params.get("slow_upstream_ip")
                             or slow_net.get("ip") or "10.20.3.55")
        slow_net["listen_ports"] = [int(params.get("slow_upstream_port") or 8080)]
        slow_net["latency_ms"] = int(params.get("slow_upstream_latency_ms") or 31000)
        slow_net["p99_ms"] = int(params.get("slow_upstream_latency_ms") or 31000)
    # 网关的错误日志：今天的 502 与昨晚那条 504 摆在一起对照
    files = files_of(host)
    files["/var/log/nginx/error.log"] = _error_log(params)
    files["/var/log/nginx/access.log"] = _access_log(params)


@faults.register_injector("net_gateway_504")
def _inject_504(fault: Dict[str, Any], world: Dict[str, Any]) -> None:
    """上游处理超时 → 网关回 504。"""
    params = fault.get("params") or {}
    host = world.get("hosts", {}).get(str(fault.get("target") or ""))
    if not host:
        return
    _setup_common(world, host, params)
    net = net_of(host)
    net["http_mode"] = "gateway_timeout"
    net["upstream_reachable"] = True
    net["upstream_latency_ms"] = int(params.get("upstream_latency_ms") or 31000)
    net["backend_port"] = int(params.get("backend_port") or 8080)
    net["upstream_service"] = str(params.get("upstream_service") or "order-api")
    net["upstream_host"] = str(params.get("upstream_host") or "")
    net["upstream_port"] = int(params.get("upstream_port") or 8080)
    net["upstream_ip"] = str(params.get("upstream_ip") or "10.20.3.44")
    net["proxy_read_timeout_ms"] = int(params.get("proxy_read_timeout_ms")
                                       or GATEWAY_TIMEOUT_MS)
    if params.get("upstream_host"):
        net["routes"] = [{"path": str(params.get("upstream_path") or "/order/api"),
                          "host": str(params.get("upstream_host")),
                          "port": int(params.get("upstream_port") or 8080)}]
    upstream = world.get("hosts", {}).get(str(params.get("upstream_host") or ""))
    if upstream:
        up_net = net_of(upstream)
        up_net["ip"] = str(params.get("upstream_ip") or up_net.get("ip") or "10.20.3.44")
        up_net["listen_ports"] = [int(params.get("upstream_port") or 8080)]
        up_net["latency_ms"] = int(params.get("upstream_latency_ms") or 31000)
        up_net["p99_ms"] = int(params.get("upstream_latency_ms") or 31000)


@faults.register_injector("net_tls_expired")
def _inject_tls(fault: Dict[str, Any], world: Dict[str, Any]) -> None:
    """证书过期 → 握手失败。"""
    params = fault.get("params") or {}
    host = world.get("hosts", {}).get(str(fault.get("target") or ""))
    if not host:
        return
    _setup_common(world, host, params)
    net = net_of(host)
    net["http_mode"] = "tls_expired"
    tls = net.setdefault("tls", {})
    tls["expired"] = True
    tls["not_after"] = str(params.get("not_after") or "Nov 19 03:14:07 2026 GMT")
    tls["not_before"] = str(params.get("not_before") or "Nov 19 03:14:07 2025 GMT")
    tls["issuer"] = str(params.get("issuer") or "CN=shop.internal, O=Ecommerce, C=CN")
    tls["subject"] = str(params.get("subject") or "CN=shop.internal")
    tls["san"] = list(params.get("san") or ["shop.internal", "*.internal.ecommerce-prod"])
    files = files_of(host)
    cert_path = str(params.get("cert_path") or "/etc/nginx/ssl/shop.internal.pem")
    files[cert_path] = _cert_pem(tls)
    if params.get("new_cert_path"):
        files[str(params["new_cert_path"])] = _cert_pem(
            {"expired": False, "not_after": "Mar  8 03:14:07 2027 GMT",
             "not_before": "Dec 10 03:12:44 2026 GMT",
             "issuer": tls["issuer"], "subject": tls["subject"]})


@faults.register_injector("net_dns_slow")
def _inject_dns_slow(fault: Dict[str, Any], world: Dict[str, Any]) -> None:
    """DNS 解析慢：结果是对的，延迟不对。

    根因是 resolv.conf 里排在前面的 nameserver 不可达，
    解析器每次都要先等它超时，再去问下一台。
    """
    params = fault.get("params") or {}
    host = world.get("hosts", {}).get(str(fault.get("target") or ""))
    if not host:
        return
    _setup_common(world, host, params)
    net = net_of(host)
    dns = net.setdefault("dns", {})
    nameservers = list(params.get("nameservers")
                       or ["10.96.0.10", "10.96.0.11", "10.96.0.12"])
    dns["nameservers"] = nameservers
    dns["unreachable"] = list(params.get("unreachable") or [nameservers[0]])
    dns["answers"] = dict(params.get("answers") or {"shop.internal": "10.20.3.44"})
    dns["ttl"] = int(params.get("ttl") or 300)
    dns["fast_ms"] = int(params.get("fast_ms") or 3)
    dns["slow_ms"] = int(params.get("slow_ms") or 1003)
    dns["zone"] = str(params.get("zone") or "internal.ecommerce-prod")
    dns["authoritative_name"] = str(params.get("authoritative_name")
                                    or "ns1.internal.ecommerce-prod")
    dns["authoritative_ip"] = str(params.get("authoritative_ip") or "10.96.0.53")
    dns["zone_loaded"] = True
    files = files_of(host)
    files["/etc/resolv.conf"] = _resolv_conf(nameservers, params)
    # 应用侧解析器的日志：第一台 nameserver 超时、退到下一台，这一轮花了多久
    dead = dns["unreachable"][0] if dns["unreachable"] else ""
    rest = [ns for ns in nameservers if ns != dead]
    files["/var/log/shop-gateway/gateway.log"] = (
        "2026-12-10 03:12:41 WARN  [resolver] query shop.internal timed out on "
        "nameserver %s after 1000ms, falling back to %s\n"
        "2026-12-10 03:12:42 INFO  [resolver] query shop.internal answered by %s "
        "in %dms\n"
        "2026-12-10 03:13:12 WARN  [resolver] query shop.internal timed out on "
        "nameserver %s after 1000ms, falling back to %s\n"
        % (dead, rest[0] if rest else "", rest[0] if rest else "",
           int(params.get("slow_ms") or 1003), dead, rest[0] if rest else ""))


@faults.register_injector("net_dns_fail")
def _inject_dns_fail(fault: Dict[str, Any], world: Dict[str, Any]) -> None:
    """DNS 解析失败：权威区的 zone 丢了，所有解析器都 SERVFAIL。"""
    params = fault.get("params") or {}
    host = world.get("hosts", {}).get(str(fault.get("target") or ""))
    if not host:
        return
    _setup_common(world, host, params)
    net = net_of(host)
    dns = net.setdefault("dns", {})
    nameservers = list(params.get("nameservers") or ["10.96.0.10", "10.96.0.11"])
    dns["nameservers"] = nameservers
    dns["unreachable"] = list(params.get("unreachable") or [])
    dns["answers"] = dict(params.get("answers") or {"shop.internal": "10.20.3.44"})
    dns["ttl"] = int(params.get("ttl") or 300)
    dns["fast_ms"] = int(params.get("fast_ms") or 3)
    dns["slow_ms"] = int(params.get("slow_ms") or 1003)
    dns["zone"] = str(params.get("zone") or "internal.ecommerce-prod")
    dns["authoritative_name"] = str(params.get("authoritative_name")
                                    or "ns1.internal.ecommerce-prod")
    dns["authoritative_ip"] = str(params.get("authoritative_ip") or "10.96.0.53")
    dns["zone_loaded"] = False
    dns["status"] = "SERVFAIL"
    files = files_of(host)
    files["/etc/resolv.conf"] = _resolv_conf(nameservers, params)
    files["/etc/hosts"] = _hosts_file(params)
    # 备份与被清空的 zone 文件：清理任务把记录截掉了，只剩两行注释
    files["/var/lib/coredns/zones/internal.ecommerce-prod.zone"] = (
        "; zone file for %s\n"
        "; truncated by cleanup-job at 2026-12-10 02:03:11\n"
        % str(params.get("zone") or "internal.ecommerce-prod"))
    files["/var/backups/dns/internal.ecommerce-prod.zone"] = _zone_file(params)
    files["/var/log/coredns/error.log"] = (
        "2026/12/10 02:03:11 [INFO] plugin/file: reading zone %s\n"
        "2026/12/10 02:03:11 [WARNING] plugin/file: zone %s: no SOA record found, "
        "zone disabled\n"
        "2026/12/10 02:03:11 [ERROR] plugin/errors: 2 plugin/reload: 0 "
        "plugin/ready: 1\n"
        "2026/12/10 02:03:12 [ERROR] plugin/errors: SERVFAIL: no SOA record for "
        "zone %s, refusing to answer\n"
        % (str(params.get("zone") or "internal.ecommerce-prod"),
           str(params.get("zone") or "internal.ecommerce-prod"),
           str(params.get("zone") or "internal.ecommerce-prod")))


@faults.register_injector("net_conn_refused")
def _inject_conn_refused(fault: Dict[str, Any], world: Dict[str, Any]) -> None:
    """客户端连接超时，服务端连接被拒。

    同一个"连不上"，两端看到的东西不一样：
        客户端 → SYN 被安全组静默丢弃 → 等到超时
        服务端 → 内核回了 RST（端口上没人监听）
    """
    params = fault.get("params") or {}
    host = world.get("hosts", {}).get(str(fault.get("target") or ""))
    if not host:
        return
    _setup_common(world, host, params)
    net = net_of(host)
    net["peer_ip"] = str(params.get("peer_ip") or "10.20.3.44")
    net["peer_name"] = str(params.get("peer_name") or "app-node-03")
    server = world.get("hosts", {}).get(str(params.get("server_host") or ""))
    if server:
        s_net = net_of(server)
        s_net["ip"] = str(params.get("peer_ip") or s_net.get("ip") or "10.20.3.44")
        s_net["listen_ports"] = [22]
        s_net["estab_peers"] = ["10.20.3.66"]
        # 安全组按服务声明的端口放通：服务没起来，那个端口在策略里就是关着的，
        # 外部访问会被静默丢弃——客户端只看到超时，看不到"连接被拒"
        s_net["drop_ports"] = [int(params.get("service_port") or 8080)]
        s_net["service_port"] = int(params.get("service_port") or 8080)
        s_net["service_down"] = True
        s_net.setdefault("units", {})[str(params.get("service") or "payment-service")] = {
            "active": False,
            "since": str(params.get("down_since")
                         or "Tue 2026-12-10 02:14:07 CST"),
            "pid": 0,
            "desc": "Payment Service",
        }
    # 客户端侧记下这一条，便于回看
    files = files_of(host)
    files.setdefault("/var/log/shop-gateway/gateway.log", "")


@faults.register_injector("net_load_imbalance")
def _inject_load_imbalance(fault: Dict[str, Any], world: Dict[str, Any]) -> None:
    """负载不均：池子里有一台实例卡住了，但健康检查看不出来。"""
    params = fault.get("params") or {}
    host = world.get("hosts", {}).get(str(fault.get("target") or ""))
    if not host:
        return
    _setup_common(world, host, params)
    net = net_of(host)
    pool = list(params.get("pool") or ["app-node-03", "app-node-04", "app-node-05"])
    net["pool"] = pool
    net["pool_name"] = str(params.get("pool_name") or "order-api")
    net["pool_total_estab"] = int(params.get("total_estab") or 238)
    net["proxy_read_timeout_ms"] = int(params.get("proxy_read_timeout_ms")
                                       or GATEWAY_TIMEOUT_MS)
    stuck_host = str(params.get("stuck_host") or pool[0])
    for name, ip in (params.get("ips") or {}).items():
        peer = world.get("hosts", {}).get(name, {})
        if peer:
            net_of(peer)["ip"] = str(ip)
    for name in pool:
        peer = world.get("hosts", {}).get(name, {})
        p_net = net_of(peer)
        p_net["ip"] = str(params.get("ips", {}).get(name) or p_net.get("ip") or name)
        p_net["listen_ports"] = [int(params.get("port") or 8080)]
        p_net["latency_ms"] = int(params.get("healthy_latency_ms") or 12)
        p_net["p99_ms"] = int(params.get("healthy_p99_ms") or 13)
        p_net["endpoints"] = {
            "/health": {"latency_ms": 2, "status": 200,
                        "body": '{"status":"ok","instance":"%s"}' % name},
            "*": {"latency_ms": int(params.get("healthy_latency_ms") or 12),
                  "status": 200, "body": '{"status":"ok"}'},
        }
        if name == stuck_host:
            p_net["stuck"] = True
            p_net["latency_ms"] = int(params.get("stuck_latency_ms") or 30000)
            p_net["p99_ms"] = int(params.get("stuck_p99_ms") or 30012)
            p_net["max_queue"] = int(params.get("stuck_max_queue") or 42)
            p_net["endpoints"] = {
                "/health": {"latency_ms": 2, "status": 200,
                            "body": '{"status":"ok","instance":"%s"}' % name},
                "*": {"latency_ms": int(params.get("stuck_latency_ms") or 30000),
                      "status": 200, "body": '{"status":"ok"}'},
            }
    files = files_of(host)
    files["/etc/nginx/conf.d/shop-upstream.conf"] = _upstream_conf(
        pool, params, int(params.get("port") or 8080))
    files["/etc/nginx/nginx.conf"] = _nginx_conf(params)


@faults.register_injector("net_packet_loss")
def _inject_packet_loss(fault: Dict[str, Any], world: Dict[str, Any]) -> None:
    """链路丢包：某一跳开始丢包，TCP 只好重传。"""
    params = fault.get("params") or {}
    host = world.get("hosts", {}).get(str(fault.get("target") or ""))
    if not host:
        return
    _setup_common(world, host, params)
    net = net_of(host)
    loss = int(params.get("loss_pct") or 20)
    net["loss_pct"] = loss
    net["retrans_pct"] = float(params.get("retrans_pct") or loss)
    net["delay_ms"] = float(params.get("delay_ms") or 12.4)
    net["peer_ip"] = str(params.get("peer_ip") or "10.20.3.44")
    net["loss_hop"] = str(params.get("loss_hop") or "10.20.3.2")
    net["hops_lossy"] = [{"ip": "10.20.3.1", "loss": 0},
                         {"ip": str(net["loss_hop"]), "loss": loss},
                         {"ip": str(net["peer_ip"]), "loss": 0}]
    net["hops_clean"] = [{"ip": "10.20.3.1", "loss": 0},
                         {"ip": str(net["peer_ip"]), "loss": 0}]
    net["routes_table"] = _routes_table(params)
    net["estab_peers"] = [str(net["peer_ip"])]


# --------------------------------------------------------------------------
# 判定：成因有没有被消除
# --------------------------------------------------------------------------

@faults.register("net_gateway_502")
def _resolved_502(world: Dict[str, Any]) -> Tuple[bool, str]:
    """502 修好了吗？

    判据：上游**能应答**了。
    注意不是"接口不报 502 了"——上游进程起来但立刻崩掉，
    网关一样会回 502，所以要看上游端口有没有在监听。
    """
    host = faults.target_host(world)
    if not host:
        return False, "找不到故障对应的主机"
    net = net_of(host)
    upstream = world.get("hosts", {}).get(str(net.get("upstream_host") or ""))
    if upstream:
        state = _upstream_of(world, upstream, int(net.get("upstream_port") or 8080))
        if state["listening"] and state["latency_ms"] < GATEWAY_TIMEOUT_MS:
            return True, "上游已恢复应答（端口在监听，响应 %d ms）" % state["latency_ms"]
        return False, "上游端口仍未监听或响应 %d ms，网关还会回 5xx" % state["latency_ms"]
    if net.get("upstream_reachable") and net.get("http_mode") != "bad_gateway":
        return True, "上游已恢复应答"
    return False, "上游仍然无法应答，网关还会回 502"


@faults.register("net_gateway_504")
def _resolved_504(world: Dict[str, Any]) -> Tuple[bool, str]:
    """504 修好了吗？

    判据：上游响应时间回到网关超时阈值以内。
    """
    host = faults.target_host(world)
    if not host:
        return False, "找不到故障对应的主机"
    net = net_of(host)
    upstream = world.get("hosts", {}).get(str(net.get("upstream_host") or ""))
    if upstream:
        state = _upstream_of(world, upstream, int(net.get("upstream_port") or 8080))
        if state["listening"] and state["latency_ms"] < GATEWAY_TIMEOUT_MS:
            return True, "上游响应时间已回到 %d ms" % state["latency_ms"]
        return False, "上游响应时间仍是 %d ms，超过网关超时阈值" % state["latency_ms"]
    latency = int(net.get("upstream_latency_ms") or 0)
    if net.get("http_mode") != "gateway_timeout" and latency < GATEWAY_TIMEOUT_MS:
        return True, "上游响应时间已回到 %d ms" % latency
    return False, "上游响应时间仍是 %d ms，超过网关超时阈值" % latency


@faults.register("net_tls_expired")
def _resolved_tls(world: Dict[str, Any]) -> Tuple[bool, str]:
    """证书过期修好了吗？判据是握手能过。"""
    host = faults.target_host(world)
    if not host:
        return False, "找不到故障对应的主机"
    net = net_of(host)
    tls = net.get("tls") or {}
    if not tls.get("expired"):
        return True, "证书已更新，握手可以完成"
    return False, "证书仍然过期，握手失败"


@faults.register("net_dns_slow")
def _resolved_dns_slow(world: Dict[str, Any]) -> Tuple[bool, str]:
    """解析慢修好了吗？判据是 resolv.conf 里的第一台 nameserver 是通的。"""
    host = faults.target_host(world)
    if not host:
        return False, "找不到故障对应的主机"
    dns = net_of(host).get("dns") or {}
    nameservers = list(dns.get("nameservers") or [])
    unreachable = set(dns.get("unreachable") or [])
    if not nameservers:
        return False, "resolv.conf 里没有 nameserver"
    first = nameservers[0]
    if first not in unreachable:
        return True, "第一台 nameserver %s 是通的，解析不会再等超时" % first
    return False, "resolv.conf 里第一台 nameserver 仍是 %s，它不可达，每次解析都要先等它超时" % first


@faults.register("net_dns_fail")
def _resolved_dns_fail(world: Dict[str, Any]) -> Tuple[bool, str]:
    """解析失败修好了吗？判据是权威区的 zone 回来了。"""
    host = faults.target_host(world)
    if not host:
        return False, "找不到故障对应的主机"
    dns = net_of(host).get("dns") or {}
    if dns.get("zone_loaded"):
        return True, "权威区 %s 已恢复，解析可以拿到答案" % str(dns.get("zone") or "")
    return False, "权威区 %s 的 zone 仍然缺失，解析还是 SERVFAIL" % str(dns.get("zone") or "")


@faults.register("net_conn_refused")
def _resolved_conn_refused(world: Dict[str, Any]) -> Tuple[bool, str]:
    """连不上修好了吗？判据是服务端口上有人在听。"""
    host = faults.target_host(world)
    if not host:
        return False, "找不到故障对应的主机"
    net = net_of(host)
    server = world.get("hosts", {}).get(str(net.get("peer_name") or ""))
    if not server:
        return False, "找不到对端主机"
    s_net = net_of(server)
    service = str(params_service(world, server) or "payment-service")
    port = int(s_net.get("service_port") or 8080)
    if port in (s_net.get("listen_ports") or []):
        return True, "%s 已经在 %d 端口上监听" % (service, port)
    return False, "%s 仍然没有在 %d 端口上监听" % (service, port)


@faults.register("net_load_imbalance")
def _resolved_load_imbalance(world: Dict[str, Any]) -> Tuple[bool, str]:
    """负载不均修好了吗？

    判据：池子里没有卡住的实例了——要么它恢复了，
    要么它被摘出了池子。两条路都算把成因切断了。
    """
    host = faults.target_host(world)
    if not host:
        return False, "找不到故障对应的主机"
    net = net_of(host)
    pool = list(net.get("pool") or [])
    if not pool:
        return False, "找不到上游池"
    stuck = [name for name in pool
             if net_of(world.get("hosts", {}).get(name, {})).get("stuck")]
    if not stuck:
        return True, "上游池里没有卡住的实例，请求分发已经恢复均匀"
    return False, "实例 %s 仍然卡住并且还在池子里，请求还在往它身上压" % "、".join(stuck)


@faults.register("net_packet_loss")
def _resolved_packet_loss(world: Dict[str, Any]) -> Tuple[bool, str]:
    """丢包修好了吗？判据是丢包率归零。"""
    host = faults.target_host(world)
    if not host:
        return False, "找不到故障对应的主机"
    net = net_of(host)
    loss = int(net.get("loss_pct") or 0)
    if loss == 0:
        return True, "链路丢包率已归零"
    return False, "链路仍有 %d%% 丢包，重传率还是高" % loss


# --------------------------------------------------------------------------
# 辅助
# --------------------------------------------------------------------------

def _upstream_of(world: Dict[str, Any], upstream: Dict[str, Any],
                 port: int) -> Dict[str, Any]:
    un = net_of(upstream)
    return {
        "listening": port in (un.get("listen_ports") or []),
        "latency_ms": int(un.get("latency_ms") or 0),
        "port": port,
        "ip": str(un.get("ip") or "10.20.3.44"),
    }


def params_service(world: Dict[str, Any], server: Dict[str, Any]) -> str:
    """这台机器上承载的服务名。"""
    for name in server.get("services") or []:
        return str(name)
    for svc in world.get("services", {}).values():
        if svc.get("host") == server.get("name"):
            return str(svc.get("name") or "")
    return ""


def _resolv_conf(nameservers: List[str], params: Dict[str, Any]) -> str:
    lines = ["# Generated by NetworkManager",
             "search %s" % str(params.get("search") or "internal.ecommerce-prod")]
    for ns in nameservers:
        lines.append("nameserver %s" % ns)
    lines.append("options ndots:2 timeout:1 attempts:2")
    return "\n".join(lines) + "\n"


def _hosts_file(params: Dict[str, Any]) -> str:
    lines = ["127.0.0.1\tlocalhost localhost.localdomain",
             "10.20.3.11\tedge-node-01 edge-node-01.internal.ecommerce-prod",
             "::1\tip6-localhost ip6-loopback"]
    return "\n".join(lines) + "\n"


def _zone_file(params: Dict[str, Any]) -> str:
    zone = str(params.get("zone") or "internal.ecommerce-prod")
    lines = ["$ORIGIN %s." % zone,
             "$TTL 300",
             "@   IN  SOA ns1.%s. hostmaster.internal. (" % zone,
             "            2026111001 ; serial",
             "            3600       ; refresh",
             "            600        ; retry",
             "            604800     ; expire",
             "            60         ; negative",
             "            )",
             "@   IN  NS  ns1.%s." % zone,
             "@   IN  NS  ns2.%s." % zone]
    for name, ip in (params.get("answers") or {"shop.internal": "10.20.3.44"}).items():
        lines.append("%-24s IN  A   %s" % (name, ip))
    return "\n".join(lines) + "\n"


def _cert_pem(tls: Dict[str, Any]) -> str:
    return ("-----BEGIN CERTIFICATE-----\n"
            "MIIBkTCB+wIJAKr1MA0GCSqGSIb3DQEBCwUAMBMxGTAXBgNVBAMM\n"
            "-----END CERTIFICATE-----\n"
            "subject=%s\nissuer=%s\nnotBefore=%s\nnotAfter=%s\n"
            % (tls.get("subject", "CN=shop.internal"),
               tls.get("issuer", "CN=shop.internal, O=Ecommerce, C=CN"),
               tls.get("not_before", "Nov 19 03:14:07 2025 GMT"),
               tls.get("not_after", "Nov 19 03:14:07 2026 GMT")))


def _upstream_conf(pool: List[str], params: Dict[str, Any], port: int) -> str:
    ips = params.get("ips") or {}
    lines = ["upstream order-api {",
             "    least_conn;"]
    for name in pool:
        lines.append("    server %s:%d;" % (ips.get(name, name), port))
    lines += ["    keepalive 32;",
              "}",
              ""]
    return "\n".join(lines)


def _client_conf(params: Dict[str, Any]) -> str:
    """网关客户端参数。改超时时间这种"掩盖"动作改的就是这个文件。"""
    return ("# shop-gateway 客户端参数\n"
            "upstream-host = %s\n"
            "connect-timeout = %d\n"
            "read-timeout = %d\n"
            "retry = %d\n"
            % (str(params.get("upstream_host") or "shop.internal"),
               int(params.get("connect_timeout_s") or 30),
               int(params.get("read_timeout_s") or 30),
               int(params.get("retry") or 0)))


def _error_log(params: Dict[str, Any]) -> str:
    """网关的错误日志。

    里面同时留着两类上游错误：连接被拒（502）与读取响应头超时（504）。
    值班同学第一眼看到的往往只是状态码，真正区分两者的是这里的原文。
    """
    lines: List[str] = []
    up_ip = str(params.get("upstream_ip") or "")
    up_path = str(params.get("upstream_path") or "/order/api")
    if up_ip:
        lines.append(
            "2026/12/10 03:12:44 [error] 8811#8811: *12 connect() failed "
            "(111: Connection refused) while connecting to upstream, "
            "client: 10.20.3.77, server: shop.internal, request: \"GET %s HTTP/1.1\", "
            "upstream: \"http://%s:8080%s\", host: \"shop.internal\""
            % (up_path, up_ip, up_path))
        lines.append(
            "2026/12/10 03:11:58 [error] 8811#8811: *11 connect() failed "
            "(111: Connection refused) while connecting to upstream, "
            "client: 10.20.3.66, server: shop.internal, request: \"GET %s HTTP/1.1\", "
            "upstream: \"http://%s:8080%s\", host: \"shop.internal\""
            % (up_path, up_ip, up_path))
    slow_ip = str(params.get("slow_upstream_ip") or "")
    slow_path = str(params.get("slow_upstream_path") or "/inventory/api")
    if slow_ip:
        lines.append(
            "2026/12/09 22:14:02 [error] 8811#8811: *9 upstream timed out "
            "(110: Connection timed out) while reading response header from upstream, "
            "client: 10.20.3.91, server: shop.internal, request: \"GET %s HTTP/1.1\", "
            "upstream: \"http://%s:8080%s\", host: \"shop.internal\""
            % (slow_path, slow_ip, slow_path))
    ips = params.get("ips") or {}
    stuck = str(params.get("stuck_host") or "")
    if stuck and ips.get(stuck):
        lines.append(
            "2026/12/10 03:12:31 [error] 8811#8811: *22 upstream timed out "
            "(110: Connection timed out) while reading response header from upstream, "
            "client: 10.20.3.66, server: shop.internal, request: \"GET /order/api HTTP/1.1\", "
            "upstream: \"http://%s:8080/order/api\", host: \"shop.internal\""
            % ips[stuck])
    lines.append(
        "2026/12/09 21:02:18 [warn] 8811#8811: *7 upstream server temporarily "
        "disabled while connecting to upstream, upstream: \"http://%s:8080%s\""
        % (up_ip or "10.20.3.44", up_path))
    return "\n".join(lines) + "\n"


def _access_log(params: Dict[str, Any]) -> str:
    """网关的访问日志：状态码、耗时、上游，三列对得上。"""
    lines: List[str] = []
    up_ip = str(params.get("upstream_ip") or "10.20.3.44")
    up_path = str(params.get("upstream_path") or "/order/api")
    lines.append(
        "10.20.3.77 - - [10/Dec/2026:03:12:44 +0800] \"GET %s HTTP/1.1\" "
        "502 154 0.002 \"-\" \"curl/7.61.1\" rt=0.002 "
        "upstream=\"http://%s:8080%s\" status=502" % (up_path, up_ip, up_path))
    lines.append(
        "10.20.3.66 - - [10/Dec/2026:03:11:58 +0800] \"GET %s HTTP/1.1\" "
        "502 154 0.002 \"-\" \"Java/1.8.0_281\" rt=0.002 "
        "upstream=\"http://%s:8080%s\" status=502" % (up_path, up_ip, up_path))
    slow_ip = str(params.get("slow_upstream_ip") or "10.20.3.55")
    slow_path = str(params.get("slow_upstream_path") or "/inventory/api")
    if slow_ip:
        lines.append(
            "10.20.3.91 - - [09/Dec/2026:22:14:02 +0800] \"GET %s HTTP/1.1\" "
            "504 157 30.011 \"-\" \"Java/1.8.0_281\" rt=30.012 "
            "upstream=\"http://%s:8080%s\" status=504" % (slow_path, slow_ip, slow_path))
    ips = params.get("ips") or {}
    stuck = str(params.get("stuck_host") or "")
    if stuck and ips.get(stuck):
        lines.append(
            "10.20.3.66 - - [10/Dec/2026:03:12:31 +0800] \"GET /order/api HTTP/1.1\" "
            "504 157 30.010 \"-\" \"Java/1.8.0_281\" rt=30.011 "
            "upstream=\"http://%s:8080/order/api\" status=504" % ips[stuck])
    return "\n".join(lines) + "\n"


def _nginx_conf(params: Dict[str, Any]) -> str:
    timeout = int(params.get("proxy_read_timeout_ms") or GATEWAY_TIMEOUT_MS) // 1000
    return ("user nginx;\n"
            "worker_processes auto;\n"
            "error_log /var/log/nginx/error.log warn;\n"
            "http {\n"
            "    upstream order-api {\n"
            "        least_conn;\n"
            "        server 10.20.3.44:8080;\n"
            "        server 10.20.3.45:8080;\n"
            "        server 10.20.3.46:8080;\n"
            "    }\n"
            "    server {\n"
            "        listen 443 ssl;\n"
            "        ssl_certificate /etc/nginx/ssl/shop.internal.pem;\n"
            "        location /order/api {\n"
            "            proxy_pass http://order-api;\n"
            "            proxy_read_timeout %ds;\n"
            "        }\n"
            "    }\n"
            "}\n" % timeout)


def _routes_table(params: Dict[str, Any]) -> List[Dict[str, Any]]:
    return [
        {"dest": "default", "via": "10.20.3.2", "dev": "eth0", "metric": 100},
        {"dest": "10.20.3.0/24", "via": str(params.get("loss_hop") or "10.20.3.2"),
         "dev": "eth0", "metric": 100},
        {"dest": "10.20.0.0/16", "via": "10.20.3.1", "dev": "eth0", "metric": 100},
    ]


# --------------------------------------------------------------------------
# 把 net 排到 linux 前面
# --------------------------------------------------------------------------

def _promote_net_first() -> None:
    """让 net 排在 linux 前面。

    ping / curl / ss / systemctl / cat 这几条命令 linux 模拟器也关心，
    而两边的输出形态完全不同：linux 看的是本机进程与本机连接，
    net 看的是接入层的握手与报文。命令路由按注册顺序问，
    所以本模块被导入时把自己提到最前面。

    提上来不等于 net 一定接管：net 的 handle 会先看世界属于哪个技术栈，
    非 net 的现场原样交回 linux 处理，行为一字不变。
    """
    pkg = sys.modules.get(__package__)
    systems = getattr(pkg, "SYSTEMS", None)
    if not isinstance(systems, dict):
        return
    systems["net"] = NetSystem()
    ordered = [("net", systems["net"])]
    ordered += [(k, v) for k, v in systems.items() if k != "net"]
    systems.clear()
    systems.update(ordered)


_promote_net_first()
