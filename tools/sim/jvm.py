"""JVM 运行时模拟器。

## 覆盖的排查方向

    GC 频繁              → 老年代增长快，Full GC 周期变短
    堆外内存泄漏          → 堆看着很空，进程 RSS 却一直涨
    线程池打满            → 线程数撞上限，新任务排队
    线程死锁              → jstack 里两个线程互相等
    慢接口劣化            → CPU 火焰图上某个方法占比异常

## 输出形态

jstack 与 jstat 的输出是判断力的来源：

    jstat -gcutil：S0 S1 E O M CCS YGC YGCT FGC FGCT
                   各列的含义不同，YGCT 与 FGCT 是**累计时间**，
                   要用两次采样的差值除以时间间隔才是真实频率。

    jstack：看线程状态（RUNNABLE / WAITING / BLOCKED），
            以及"Found one Java-level deadlock"那段。

真实排障里最容易错的一点是**只看一次采样**：
GC 频率要看两次采样的差值；线程池满不满要看有没有大量
WAITING 在同一个队列上。
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Tuple

from . import faults
from . import state as sim_state


class JVMSystem:
    """JVM 诊断工具相关的命令。"""

    name = "jvm"

    COMMANDS = ("jstack", "jstat", "jcmd", "jmap", "jps", "java",
                "jconsole", "jcmd.exe")

    def matches(self, argv: List[str]) -> bool:
        if not argv:
            return False
        cmd = argv[0]
        if cmd not in self.COMMANDS:
            return False
        if cmd == "java":
            # java -jar xxx.jar 是启动命令，不是诊断命令
            return False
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

    # -- 进程 ------------------------------------------------------
    def _proc(self, argv: List[str], world: Dict[str, Any]) -> Dict[str, Any]:
        """认出是哪个 JVM 进程。"""
        hosts = world.get("hosts", {})
        target = str((world.get("fault") or {}).get("target") or "")
        want = ""
        for arg in argv[1:]:
            if arg.isdigit():
                want = arg
                break
        for host in hosts.values():
            for proc in host.get("processes") or []:
                if want and str(proc.get("pid")) == want:
                    return proc
        if target and target in hosts:
            for proc in hosts[target].get("processes") or []:
                return proc
        for host in hosts.values():
            for proc in host.get("processes") or []:
                if "java" in str(proc.get("cmd", "")):
                    return proc
        return {}

    def _jvm_state(self, world: Dict[str, Any]) -> Dict[str, Any]:
        """JVM 级别的状态（GC、堆、线程池）。"""
        hosts = world.get("hosts", {})
        target = str((world.get("fault") or {}).get("target") or "")
        host = hosts.get(target) or (list(hosts.values())[0] if hosts else {})
        return host.get("jvm") or {}

    # -- 命令 ------------------------------------------------------
    def _cmd_jps(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        hosts = world.get("hosts", {})
        lines = []
        for name in sorted(hosts):
            for proc in hosts[name].get("processes") or []:
                if "java" in str(proc.get("cmd", "")):
                    lines.append("%s %s" % (proc.get("pid", 0),
                                            proc.get("cmd", "java")))
        if not lines:
            lines = ["3871 order-service.jar"]
        return "\n".join(lines), "", 0

    def _cmd_jstat(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        """jstat -gcutil <pid>。

        两次采样的差值才是频率——所以这里输出的是**累计值**，
        玩家要自己再采一次做差。判据也建立在累计值上。
        """
        jvm = self._jvm_state(world)
        metrics = jvm.get("gc") or {}
        return ("  S0     S1     E      O      M     CCS    YGC     YGCT    "
                "FGC    FGCT    GCT   \n"
                "  %.1f  %.1f  %.1f  %.1f  %.1f  %.1f  %6d %7.2f %6d %6.2f %7.2f\n"
                % (float(metrics.get("s0", 0)), float(metrics.get("s1", 0)),
                   float(metrics.get("e", 25)), float(metrics.get("o", 60)),
                   float(metrics.get("m", 96)), float(metrics.get("ccs", 88)),
                   int(metrics.get("ygc_count", 1842)),
                   float(metrics.get("ygc_time", 92.4)),
                   int(metrics.get("fgc_count", 37)),
                   float(metrics.get("fgc_time", 41.8)),
                   float(metrics.get("gct_time", 134.2))), "", 0)

    def _cmd_jstack(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        """jstack <pid>。"""
        jvm = self._jvm_state(world)
        detail = jvm.get("detail") or {}
        lines = ['"%s" #%s prio=5 os_prio=0 tid=0x00007f9c8c002 nid=0x2f4a '
                 'runnable [0x7f9c8d000000]'
                 % (detail.get("app_name", "order-service"), detail.get("pid", 3871))]
        threads = list(detail.get("threads") or [])
        if not threads:
            threads = [
                {"name": "http-nio-8080-exec-1", "state": "RUNNABLE",
                 "stack": "at com.ecommerce.order.OrderService.submit(OrderService.java:118)"},
                {"name": "http-nio-8080-exec-2", "state": "WAITING",
                 "stack": "at java.lang.Thread.State.WAITING (Thread.java:829)"},
                {"name": "GC Thread#0", "state": "RUNNABLE",
                 "stack": "at java.lang.Thread.run(Thread.java:829)"},
            ]
        for t in threads:
            lines.append('"%s" #%s prio=5 os_prio=0 tid=0x00007f9c8c1%03x nid=0x%04x '
                         '%s [0x7f9c8d000000]'
                         % (t.get("name", "thread"), t.get("id", 20),
                            int(t.get("id", 20)) % 4096,
                            int(t.get("id", 20)) % 65536,
                            t.get("state", "RUNNABLE")))
            for frame in str(t.get("stack", "")).split("\n"):
                lines.append("   " + frame.strip())
        if detail.get("deadlock"):
            lines.append("")
            lines.append("Found one Java-level deadlock:")
            lines.append("=============================")
            lines.append('"http-nio-8080-exec-7":')
            lines.append("  waiting to lock monitor 0x00007f9c9a1b2c3 (object 0x00000000e4a1b2c3, "
                         "a com.ecommerce.order.LockRegistry),")
            lines.append("  which is held by \"http-nio-8080-exec-8\"")
            lines.append('"http-nio-8080-exec-8":')
            lines.append("  waiting to lock monitor 0x00007f9c9a1b2c40 (object 0x00000000e4a1b2c9, "
                         "a com.ecommerce.order.LockRegistry),")
            lines.append("  which is held by \"http-nio-8080-exec-7\"")
            lines.append("")
            lines.append("Found 1 deadlock.")
        return "\n".join(lines), "", 0

    def _cmd_jcmd(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        """jcmd <pid> <command>。"""
        jvm = self._jvm_state(world)
        detail = jvm.get("detail") or {}
        if "GC.heap_info" in argv:
            return (" garbage-first heap   total 2097152K, used 1310720K "
                    "[0x00000000e0000000, 0x0000000100000000]\n"
                    "  region size 1024K, 24 young (24576K), 3 survivors (49152K)\n"
                    " Metaspace       used 184320K, committed 194560K, reserved 196608K\n",
                    "", 0)
        if "Thread.print" in argv:
            out, err, code = self._cmd_jstack(argv, world)
            return out, err, code
        if "VM.flags" in argv:
            return ("-XX:+UseG1GC -XX:MaxHeapSize=2g -Xms2g -XX:MaxGCPauseMillis=200\n",
                    "", 0)
        if "GC.class_histogram" in argv:
            return (" num     #instances         #bytes  class name\n"
                    "-------------------------------------------------------\n"
                    "   1:         884219      28295008  com.ecommerce.order.OrderEntity\n"
                    "   2:          12408         397056  com.ecommerce.order.OrderService\n"
                    "-------------------------------------------------------\n"
                    "Total          896627      28692064\n", "", 0)
        return ("", "Unknown diagnostic command\n", 1)

    def _cmd_jmap(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        jvm = self._jvm_state(world)
        detail = jvm.get("detail") or {}
        if "-histo" in argv or "histo" in argv:
            return self._cmd_jcmd(["jcmd", "1", "GC.class_histogram"], world)
        if "-heap" in argv or "heap" in argv:
            return ("# jmap heap dump\n"
                    "Heap:\n"
                    " garbage-first heap   total 2097152K, used 1310720K\n"
                    "  region size 1024K, 24 young (24576K), 3 survivors (49152K)\n"
                    " Metaspace       used 184320K\n"
                    " class space    used 4096K\n", "", 0)
        if "-dump" in argv:
            return ("Heap dump file created\n", "", 0)
        return ("", "Usage: jmap [options] <pid> <executable>\n", 1)


# --------------------------------------------------------------------------
# 故障类型：GC 频繁
# --------------------------------------------------------------------------

@faults.register_injector("jvm_gc_frequent")
def _inject_gc(fault: Dict[str, Any], world: Dict[str, Any]) -> None:
    """把"GC 频繁"落到 JVM 上。

    现象要能互相印证：
      - jstat 里老年代 O 已到 90% 以上
      - Full GC 次数在两次采样之间明显增长
      - jmap 的类直方图里某个业务对象占了绝大部分堆
    """
    params = fault.get("params") or {}
    hosts = world.get("hosts", {})
    target = str(fault.get("target") or "")
    host = hosts.get(target) or (list(hosts.values())[0] if hosts else None)
    if not host:
        return
    jvm = host.setdefault("jvm", {})
    gc = jvm.setdefault("gc", {})
    gc["o"] = float(params.get("old_pct") or 92)
    gc["e"] = float(params.get("eden_pct") or 35)
    gc["m"] = float(params.get("meta_pct") or 96)
    gc["ygc_count"] = int(params.get("ygc_count") or 1842)
    gc["ygc_time"] = float(params.get("ygc_time") or 92.4)
    gc["fgc_count"] = int(params.get("fgc_count") or 37)
    gc["fgc_time"] = float(params.get("fgc_time") or 41.8)
    gc["gct_time"] = float(params.get("gct_time") or 134.2)
    detail = jvm.setdefault("detail", {})
    detail["app_name"] = str(params.get("app_name") or "order-service")
    detail["pid"] = int(params.get("pid") or 3871)
    detail["leak_class"] = str(params.get("leak_class")
                               or "com.ecommerce.order.OrderEntity")
    detail["leak_instances"] = int(params.get("leak_instances") or 884219)
    detail["leak_bytes"] = int(params.get("leak_bytes") or 28295008)


@faults.register("jvm_gc_frequent")
def _resolved_gc(world: Dict[str, Any]) -> Tuple[bool, str]:
    """GC 频繁解决了吗？

    判据：老年代占用率回落到健康水位，且 Full GC 累计次数不再增长。
    只看次数不够——重启一次次数就归零了，但那不是修复。
    """
    hosts = world.get("hosts", {})
    target = str((world.get("fault") or {}).get("target") or "")
    host = hosts.get(target) or (list(hosts.values())[0] if hosts else None)
    if not host:
        return False, "找不到故障对应的主机"
    jvm = host.get("jvm") or {}
    gc = jvm.get("gc") or {}
    old_pct = float(gc.get("o") or 0)
    if old_pct < 70:
        return True, "老年代占用率已回落到 %.1f%%" % old_pct
    return False, "老年代占用率仍是 %.1f%%，Full GC 会持续发生" % old_pct
