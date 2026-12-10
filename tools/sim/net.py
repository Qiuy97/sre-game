"""网络与接入模拟器。

## 覆盖的排查方向

    DNS 解析慢 / 解析失败   → 权威��务器、TTL、resolv.conf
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
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Tuple

from . import faults
from . import state as sim_state


class NetSystem:
    """网络诊断相关的命令。"""

    name = "net"

    COMMANDS = ("dig", "nslookup", "host", "ping", "traceroute", "curl",
                "openssl", "telnet", "nc")

    def matches(self, argv: List[str]) -> bool:
        if not argv:
            return False
        cmd = argv[0]
        if cmd not in self.COMMANDS:
            return False
        # openssl 只有 s_client 形态归这里管
        if cmd == "openssl":
            return "s_client" in argv
        return True

    def handle(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        cmd = argv[0]
        fn = getattr(self, "_cmd_" + cmd, None)
        if fn is None:
            return "", "bash: %s: command not found\n" % cmd, 127
        out, err, code = fn(argv, world)
        if out and not out.endswith("\n"):
            out += "\n"
        return out, err, code

    # -- 取目标 ----------------------------------------------------
    def _target(self, argv: List[str]) -> str:
        """从命令行里认出目标域名/IP。"""
        for arg in argv[1:]:
            if arg.startswith("-"):
                continue
            if arg in ("s_client", "-connect"):
                continue
            return arg
        return ""

    def _host_of(self, world: Dict[str, Any]) -> Dict[str, Any]:
        hosts = world.get("hosts", {})
        target = str((world.get("fault") or {}).get("target") or "")
        if target and target in hosts:
            return hosts[target]
        for name in sorted(hosts):
            return hosts[name]
        return {}

    # -- 命令 ------------------------------------------------------
    def _cmd_dig(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        """dig：DNS 查询。"""
        name = self._target(argv)
        host = self._host_of(world)
        dns = host.get("dns") or {}
        answers = dns.get("answers") or {}
        delay = int(dns.get("query_ms") or 3)
        status = str(dns.get("status") or "NOERROR")
        lines = [
            "; <<>> DiG 9.11.4-3.1.el8 <<>> %s" % name,
            ";; global options: +cmd",
            ";; Got answer:",
            ";; ->>HEADER<<- opcode: QUERY, status: %s, id: 41822" % status,
            ";; flags: qr rd ra; QUERY: 1, ANSWER: %d, AUTHORITY: 0, ADDITIONAL: 0"
            % (1 if status == "NOERROR" else 0),
            "",
            ";; QUESTION SECTION:",
            ";%s.\t\t\tIN\tA" % name,
            "",
            ";; ANSWER SECTION:",
        ]
        if status != "NOERROR":
            lines.append(";; AUTHORITY SECTION:")
            lines.append("%s.\t\t900\tIN\tSOA\tns.internal. "
                         "hostmaster.internal. 2026111001 3600 600 604800 60"
                         % name)
            lines.append("")
            lines.append(";; Query time: %d msec" % delay)
            lines.append(";; SERVER: 10.96.0.10#53(10.96.0.10)")
            return "\n".join(lines), "", 0
        for ip in answers:
            lines.append("%s.\t\t%d\tIN\tA\t%s" % (name, int(dns.get("ttl") or 300), ip))
        lines.append("")
        lines.append(";; Query time: %d msec" % delay)
        lines.append(";; SERVER: 10.96.0.10#53(10.96.0.10)")
        return "\n".join(lines), "", 0

    def _cmd_nslookup(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        out, err, code = self._cmd_dig(argv, world)
        return out, err, code

    def _cmd_host(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        out, err, code = self._cmd_dig(argv, world)
        return out, err, code

    def _cmd_ping(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        host = self._host_of(world)
        net = host.get("net") or {}
        loss = int(net.get("loss_pct") or 0)
        delay = float(net.get("delay_ms") or 0.31)
        lines = []
        for i in range(4):
            if loss and i < loss:
                continue
            lines.append("64 bytes from 10.20.3.44: icmp_seq=%d ttl=64 time=%.3f ms"
                         % (i + 1, delay))
        lines.append("")
        lines.append("--- %s ping statistics ---" % self._target(argv))
        lines.append("4 packets transmitted, %d received, %d%% packet loss, time 3003ms"
                     % (4 - loss, loss))
        return "\n".join(lines), "", 0

    def _cmd_traceroute(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        host = self._host_of(world)
        net = host.get("net") or {}
        delay = float(net.get("delay_ms") or 0.31)
        lines = ["traceroute to %s (10.20.3.44), 30 hops max, 60 byte packets"
                 % self._target(argv)]
        for i, hop in enumerate(["10.20.3.1", "10.20.3.2", "10.20.3.44"]):
            lines.append(" %2d  %s  %.3f ms  %.3f ms  %.3f ms"
                         % (i + 1, hop, delay, delay + 0.1, delay + 0.2))
        return "\n".join(lines), "", 0

    def _cmd_curl(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        """curl：按故障类型返回 502 / 504 / 拒绝 / 超时。"""
        host = self._host_of(world)
        net = host.get("net") or {}
        mode = str(net.get("http_mode") or "ok")
        url = self._target(argv)
        headers = []
        for i, arg in enumerate(argv):
            if arg in ("-s", "-i", "-v", "-w", "-o"):
                continue
        if "-i" in argv or "--include" in argv:
            headers = ["HTTP/1.1 200 OK",
                       "Server: nginx/1.20.1",
                       "Content-Type: application/json"]
        if mode == "bad_gateway":
            headers = ["HTTP/1.1 502 Bad Gateway",
                       "Server: nginx/1.20.1",
                       "Content-Type: text/html"]
            body = ("<html><head><title>502 Bad Gateway</title></head>"
                    "<body><center><h1>502 Bad Gateway</h1></center>"
                    "<hr><center>nginx/1.20.1</center></body></html>")
            return ("\n".join(headers) + "\n\n" + body), "", 0
        if mode == "gateway_timeout":
            headers = ["HTTP/1.1 504 Gateway Time-out",
                       "Server: nginx/1.20.1",
                       "Content-Type: text/html"]
            body = ("<html><head><title>504 Gateway Time-out</title></head>"
                    "<body><center><h1>504 Gateway Time-out</h1></center>"
                    "<hr><center>nginx/1.20.1</center></body></html>")
            return ("\n".join(headers) + "\n\n" + body), "", 0
        if mode == "refused":
            return ("", "curl: (7) Failed to connect to %s port 443: "
                    "Connection refused\n" % url, 7)
        if mode == "timeout":
            return ("", "curl: (28) Operation timed out after 30001 milliseconds "
                    "with 0 bytes received\n", 28)
        if mode == "tls_expired":
            return ("", "curl: (60) SSL certificate problem: certificate has expired\n", 60)
        payload = '{"status":"ok"}'
        if headers:
            headers.append("Content-Length: %d" % len(payload))
            return ("\n".join(headers) + "\n\n" + payload), "", 0
        return (payload + "\n", "", 0)

    def _cmd_openssl(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        """openssl s_client：看证书有效期。"""
        host = self._host_of(world)
        net = host.get("net") or {}
        tls = net.get("tls") or {}
        expired = bool(tls.get("expired"))
        not_after = str(tls.get("not_after") or "Dec  9 00:00:00 2026 GMT")
        not_before = str(tls.get("not_before") or "Dec 10 00:00:00 2025 GMT")
        issuer = str(tls.get("issuer") or "CN=shop.internal, O=Ecommerce, C=CN")
        lines = [
            "CONNECTED(00000003)",
            "depth=2 CN=Internal Root CA",
            "depth=1 CN=%s" % issuer,
            "depth=0 CN=shop.internal",
            "---",
            "Server certificate",
            "-----BEGIN CERTIFICATE-----",
            "MIIBkTCB+wIJAKr1MA0GCSqGSIb3DQEBCwUAMBMxGTAXBgNVBAMM",
            "-----END CERTIFICATE-----",
            "subject=CN=shop.internal",
            "issuer=%s" % issuer,
            "notBefore=%s" % not_before,
            "notAfter=%s" % not_after,
        ]
        if expired:
            return ("\n".join(lines) +
                    "\nverify error:num=10:certificate has expired\n", "", 1)
        return ("\n".join(lines) +
                "\nVerify return code: 0 (ok)\n", "", 0)

    def _cmd_nc(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        host = self._host_of(world)
        net = host.get("net") or {}
        if str(net.get("http_mode") or "ok") == "refused":
            return ("", "nc: connect to 10.20.3.44 port 443 (tcp) failed: "
                    "Connection refused\n", 1)
        return ("", "", 0)

    def _cmd_telnet(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        return self._cmd_nc(argv, world)


# --------------------------------------------------------------------------
# 故障类型：502 与 504 的分层
# --------------------------------------------------------------------------

@faults.register_injector("net_gateway_502")
def _inject_502(fault: Dict[str, Any], world: Dict[str, Any]) -> None:
    """上游拒绝连接 → 网关回 502。"""
    params = fault.get("params") or {}
    host = world.get("hosts", {}).get(str(fault.get("target") or ""))
    if not host:
        return
    net = host.setdefault("net", {})
    net["http_mode"] = "bad_gateway"
    net["upstream_reachable"] = False
    net["upstream_error"] = str(params.get("upstream_error")
                                or "connect() failed (111: Connection refused)")
    net["backend_port"] = int(params.get("backend_port") or 8080)


@faults.register_injector("net_gateway_504")
def _inject_504(fault: Dict[str, Any], world: Dict[str, Any]) -> None:
    """上游处理超时 → 网关回 504。"""
    params = fault.get("params") or {}
    host = world.get("hosts", {}).get(str(fault.get("target") or ""))
    if not host:
        return
    net = host.setdefault("net", {})
    net["http_mode"] = "gateway_timeout"
    net["upstream_reachable"] = True
    net["upstream_latency_ms"] = int(params.get("upstream_latency_ms") or 31000)
    net["backend_port"] = int(params.get("backend_port") or 8080)


@faults.register_injector("net_tls_expired")
def _inject_tls(fault: Dict[str, Any], world: Dict[str, Any]) -> None:
    """证书过期 → 握手失败。"""
    host = world.get("hosts", {}).get(str(fault.get("target") or ""))
    if not host:
        return
    net = host.setdefault("net", {})
    net["http_mode"] = "tls_expired"
    net.setdefault("tls", {})["expired"] = True
    net["tls"]["not_after"] = "Nov 19 03:14:07 2026 GMT"


@faults.register("net_gateway_502")
def _resolved_502(world: Dict[str, Any]) -> Tuple[bool, str]:
    """502 修好了吗？

    判据：上游**能应答**了。
    注意不是"接口不报 502 了"——上游进程起来但立刻崩掉，
    网关一样会回 502，所以要看上游是否真的活着。
    """
    host = faults.target_host(world)
    if not host:
        return False, "找不到故障对应的主机"
    net = host.get("net") or {}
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
    net = host.get("net") or {}
    latency = int(net.get("upstream_latency_ms") or 0)
    if net.get("http_mode") != "gateway_timeout" and latency < 30000:
        return True, "上游响应时间已回到 %d ms" % latency
    return False, "上游响应时间仍是 %d ms，超过网关超时阈值" % latency


@faults.register("net_tls_expired")
def _resolved_tls(world: Dict[str, Any]) -> Tuple[bool, str]:
    """证书过期修好了吗？判据是握手能过。"""
    host = faults.target_host(world)
    if not host:
        return False, "找不到故障对应的主机"
    net = host.get("net") or {}
    tls = net.get("tls") or {}
    if not tls.get("expired"):
        return True, "证书已更新，握手可以完成"
    return False, "证书仍然过期，握手失败"
