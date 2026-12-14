"""JVM 运行时模拟器。

## 覆盖的排查方向

    GC 频繁              → 老年代增长快，Full GC 周期变短
    堆外内存泄漏          → 堆看着很空，进程 RSS 却一直涨
    线程池打满            → 线程数撞上限，新任务排队
    线程死锁              → jstack 里两个线程互相等
    连接池耗尽            → 请求线程全在等连接，数据库却很空闲
    CPU 飙高              → RUNNABLE 线程栈顶是同一个方法
    慢接口劣化            → 指标全绿，只有分段耗时能看出问题

## 工具面

JDK 自带：jps / jstat / jmap / jcmd / jstack
Arthas ：as.sh（sysprop / vmoption / dashboard / threaddump / profiler / trace）

## 输出形态

jstat 与 jstack 的输出是判断力的来源：

    jstat -gcutil：S0 S1 E O M CCS YGC YGCT FGC FGCT GCT
                   各列的含义不同，YGCT 与 FGCT 是**累计值**，
                   要用两次采样的差值除以时间间隔才是真实频率。
                   带 interval/count 时按行输出多次采样，
                   不带时只输出一次——单次采样看不出频率。

    jstack：看线程状态（RUNNABLE / WAITING / BLOCKED），
            以及"Found one Java-level deadlock"那段。

真实排障里最容易错的一点是**只看一次采样**：
GC 频率要看两次采样的差值；线程池满不满要看有没有大量
WAITING 在同一个队列上。
"""

from __future__ import annotations

import copy
import re
import time
from typing import Any, Dict, List, Optional, Tuple

from . import faults
from . import state as sim_state


class JVMSystem:
    """JVM 诊断工具相关的命令。"""

    name = "jvm"

    COMMANDS = ("jstack", "jstat", "jcmd", "jmap", "jps", "java",
                "jconsole", "jcmd.exe", "as.sh", "systemctl", "curl")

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
        fn = getattr(self, "_cmd_" + cmd.replace(".", "_").replace("-", "_"), None)
        if fn is None:
            return "", "bash: %s: command not found\n" % cmd, 127
        out, err, code = fn(argv, world)
        if out and not out.endswith("\n"):
            out += "\n"
        return out, err, code

    # -- 目标 --------------------------------------------------------
    def _host(self, world: Dict[str, Any]) -> Dict[str, Any]:
        hosts = world.get("hosts", {})
        target = str((world.get("fault") or {}).get("target") or "")
        return hosts.get(target) or (list(hosts.values())[0] if hosts else {})

    def _jvm(self, world: Dict[str, Any]) -> Dict[str, Any]:
        """JVM 级别的状态（GC、堆、线程池、堆外内存）。

        巡检关（fault:none）没有注入器去建 JVM 状态。运行中的进程不可能
        堆 0K / GC 0 / 无线程，所以这里给一份真实的健康基线，而不是空 dict
        渲染出一堆 0。健康基线就是 _base_state（老年代⊆堆、region 自洽）。
        """
        host = self._host(world)
        jvm = host.get("jvm")
        if jvm:
            _maybe_recur(world, jvm)
            return jvm
        ftype = str((world.get("fault") or {}).get("type") or "")
        if ftype in ("", "none") and host:
            params: Dict[str, Any] = {}
            for proc in host.get("processes") or []:
                if "java" in str(proc.get("cmd", "")):
                    params["pid"] = proc.get("pid")
                    cmd = str(proc.get("cmd", ""))
                    if "-jar" in cmd:
                        jar = cmd.split("-jar", 1)[1].strip().split()[0]
                        params["app_name"] = jar.replace(".jar", "")
                    break
            jvm = _base_state(params)
            host["jvm"] = jvm
            return jvm
        return {}

    def _proc(self, argv: List[str], world: Dict[str, Any]) -> Dict[str, Any]:
        """认出是哪个 JVM 进程。"""
        hosts = world.get("hosts", {})
        want = ""
        for arg in argv[1:]:
            if arg.isdigit():
                want = arg
                break
        for host in hosts.values():
            for proc in host.get("processes") or []:
                if want and str(proc.get("pid")) == want:
                    return proc
        target = str((world.get("fault") or {}).get("target") or "")
        if target and target in hosts:
            for proc in hosts[target].get("processes") or []:
                return proc
        for host in hosts.values():
            for proc in host.get("processes") or []:
                if "java" in str(proc.get("cmd", "")):
                    return proc
        return {}

    # -- jps ---------------------------------------------------------
    def _cmd_jps(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        hosts = world.get("hosts", {})
        lines = []
        for name in sorted(hosts):
            for proc in hosts[name].get("processes") or []:
                if "java" in str(proc.get("cmd", "")):
                    lines.append("%s %s" % (proc.get("pid", 0), proc.get("cmd", "java")))
        if not lines:
            lines = ["3871 order-service.jar"]
        return "\n".join(lines), "", 0

    # -- jstat -------------------------------------------------------
    def _cmd_jstat(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        """jstat -gcutil <pid> [interval] [count]。

        两次采样的差值才是频率——所以这里输出的是**累计值**，
        带 interval/count 时按行给出多次采样；单次采样看不出频率。
        """
        jvm = self._jvm(world)
        gc = jvm.get("gc") or {}
        mode = "gcutil"
        nums: List[int] = []
        for arg in argv[1:]:
            if arg in ("-gcutil", "-gc"):
                mode = arg[1:]
            elif arg.isdigit():
                nums.append(int(arg))
        interval = nums[1] if len(nums) > 1 else 0
        count = nums[2] if len(nums) > 2 else 1
        count = max(1, min(count, 10))
        if interval <= 0:
            interval = 1000
        if mode == "gc":
            return _render_jstat_gc(gc, interval, count, jvm.get("heap") or {}), "", 0
        return _render_jstat_gcutil(gc, interval, count, jvm.get("heap") or {}), "", 0

    # -- jstack ------------------------------------------------------
    def _cmd_jstack(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        """jstack <pid>（-l 会额外打印锁信息）。"""
        jvm = self._jvm(world)
        return _render_thread_dump(jvm), "", 0

    # -- jcmd --------------------------------------------------------
    def _cmd_jcmd(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        """jcmd <pid> <command>。"""
        jvm = self._jvm(world)
        if "GC.heap_info" in argv:
            return _render_heap_info(jvm), "", 0
        if "GC.class_histogram" in argv:
            return _render_histogram(jvm), "", 0
        if "GC.run" in argv:
            return _cmd_gc_run(jvm, world), "", 0
        if "Thread.print" in argv:
            return _render_thread_dump(jvm), "", 0
        if "VM.flags" in argv:
            return _render_vm_flags(jvm), "", 0
        if "VM.system_properties" in argv:
            return _render_system_properties(jvm), "", 0
        if "VM.native_memory" in argv:
            return _render_native_memory(jvm), "", 0
        if "PerfCounter.print" in argv:
            return _render_perf_counter(jvm), "", 0
        return ("", "Unknown diagnostic command\n", 1)

    # -- jmap --------------------------------------------------------
    def _cmd_jmap(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        jvm = self._jvm(world)
        if any(a.startswith("-histo") for a in argv[1:]):
            return _render_histogram(jvm), "", 0
        if any(a.startswith("-heap") for a in argv[1:]):
            return _render_heap_dump_summary(jvm), "", 0
        if any(a.startswith("-dump") for a in argv[1:]):
            return ("Heap dump file created\n", "", 0)
        return ("", "Usage: jmap [options] <pid> <executable>\n", 1)

    # -- Arthas ------------------------------------------------------
    def _cmd_as_sh(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        """as.sh <pid> <arthas-command>。

        Arthas 是挂在目标 JVM 上的 Java agent，运维用它做
        "在线看、在线改"：看系统属性、改系统属性、看线程栈、
        抓火焰图、跑方法级 trace。
        """
        jvm = self._jvm(world)
        args = [a for a in argv[1:]]
        pid = ""
        if args and args[0].isdigit():
            pid = args[0]
            args = args[1:]
        if not args:
            return ("", "Usage: as.sh <pid> <command> [options]\n", 1)
        sub = args[0]
        rest = args[1:]
        if sub == "sysprop":
            if len(rest) >= 2:
                return _set_property(jvm, world, rest[0], rest[1])
            return _render_sysprop(jvm), "", 0
        if sub == "vmoption":
            if len(rest) >= 2:
                return _set_vm_option(jvm, world, rest[0], rest[1])
            return _render_vmoption(jvm), "", 0
        if sub == "dashboard":
            return _render_dashboard(jvm), "", 0
        if sub == "threaddump":
            return _render_thread_dump(jvm), "", 0
        if sub == "thread":
            return _render_thread_blocking(jvm), "", 0
        if sub == "mbean":
            return _render_mbean(jvm, rest), "", 0
        if sub == "profiler":
            return _cmd_profiler(jvm, world, rest), "", 0
        if sub == "trace":
            return _render_trace(jvm, rest), "", 0
        if sub in ("help", "?"):
            return ("Commands: dashboard, sysprop, vmoption, thread, threaddump,\n"
                    "          profiler, trace, help\n", "", 0)
        return ("", "Unknown command: %s\n" % sub, 1)

    # -- systemctl ---------------------------------------------------
    def _cmd_systemctl(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        """systemctl restart/stop/start/set-property <unit>。

        重启对 JVM 来说是"重新按当前配置起一个进程"：
        配置改对了，重启之后故障不复现；配置没改，重启之后照旧。
        """
        if len(argv) < 3:
            return "", "systemctl: 缺少参数\n", 1
        action = argv[1]
        unit = argv[2]
        jvm = self._jvm(world)
        host = self._host(world)
        if action == "set-property":
            return _set_unit_property(jvm, world, argv[3:]), "", 0
        if action == "status":
            procs = host.get("processes") or []
            running = any(unit in str(p.get("cmd", "")) for p in procs)
            return ("%s.service - %s\n"
                    "     Loaded: loaded (/etc/systemd/system/%s.service; enabled)\n"
                    "     Active: %s (running)\n"
                    "   Main PID: %d (%s)\n"
                    % (unit, unit, unit, "active" if running else "inactive",
                       int(jvm.get("pid") or 0), jvm.get("app_name", "java")),
                    "", 0)
        if action not in ("restart", "stop", "start"):
            return ("Unsupported operation %s\n" % action, "", 1)
        procs = host.get("processes") or []
        found = None
        for proc in list(procs):
            if unit in str(proc.get("cmd", "")) or unit in str(proc.get("unit", "")):
                found = proc
                break
        if found is None:
            return ("Failed to %s %s: Unit not found.\n" % (action, unit), "", 1)
        if action in ("restart", "start"):
            _restart_jvm(world, jvm, host)
        else:
            procs.remove(found)
            jvm["stopped"] = True
        _save(world)
        return ("", "", 0)

    # -- curl --------------------------------------------------------
    def _cmd_curl(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        """curl <url>。

        业务接口的响应由 JVM 状态决定（延迟、超时、错误）；
        管理接口（取消在途订单）会改变现场。
        """
        url = ""
        for arg in argv[1:]:
            if arg.startswith("-"):
                continue
            if "://" in arg:
                url = arg
                break
            if not url:
                url = arg
        jvm = self._jvm(world)
        if "/admin/orders/" in url and "cancel" in url:
            return _cancel_order(jvm, world, url)
        if "/health" in url:
            return ("{\"status\":\"ok\",\"uptime_seconds\":86400}\n", "", 0)
        http = jvm.get("http") or {}
        status = int(http.get("status") or 200)
        rt = int(http.get("rt_ms") or 20)
        if status >= 500 or rt >= 1000:
            return ("", "curl: (28) Operation timed out after %d milliseconds\n" % rt, 28)
        if status >= 400:
            return ("", "curl: (22) The requested URL returned error: %d\n" % status, 22)
        return ("{\"status\":\"ok\",\"cost_ms\":%d}\n" % rt, "", 0)


# --------------------------------------------------------------------------
# 渲染：jstat
# --------------------------------------------------------------------------

def _render_jstat_gcutil(gc: Dict[str, Any], interval: int, count: int,
                         heap: Optional[Dict[str, Any]] = None) -> str:
    """jstat -gcutil：M/CCS 与 jcmd GC.heap_info 同源。

    M = Metaspace used/committed*100，CCS = class space used/committed*100，
    都从 heap 快照推导——两个工具读的是同一份内存账，百分比必须互证；
    heap 缺失时才回落到 gc 里的静态值。
    """
    heap = heap or {}
    mc = int(heap.get("metaspace_committed_k") or 0)
    mu = int(heap.get("metaspace_used_k") or 0)
    ccsc = int(heap.get("class_space_committed_k") or 0)
    ccsu = int(heap.get("class_space_used_k") or 0)
    m_pct = (mu * 100.0 / mc) if mc else float(gc.get("m") or 0)
    ccs_pct = (ccsu * 100.0 / ccsc) if ccsc else float(gc.get("ccs") or 0)
    head = ("  %5s  %5s  %5s  %5s  %5s  %5s  %6s  %7s  %5s  %6s  %7s"
            % ("S0", "S1", "E", "O", "M", "CCS", "YGC", "YGCT", "FGC", "FGCT", "GCT"))
    rows = []
    fgc_interval = int(gc.get("fgc_interval_ms") or 0)
    ygc_interval = int(gc.get("ygc_interval_ms") or 0)
    fgc_pause = float(gc.get("fgc_pause_ms") or 450) / 1000.0
    ygc_pause = float(gc.get("ygc_pause_ms") or 12) / 1000.0
    base_y = int(gc.get("ygc_count") or 0)
    base_yt = float(gc.get("ygc_time") or 0)
    base_f = int(gc.get("fgc_count") or 0)
    base_ft = float(gc.get("fgc_time") or 0)
    base_gt = float(gc.get("gct_time") or 0)
    base_o = float(gc.get("o") or 0)
    base_e = float(gc.get("e") or 0)
    o_step = float(gc.get("o_step") or 0)
    e_step = float(gc.get("e_step") or 0)
    for i in range(count):
        elapsed = i * interval
        d_f = (elapsed // fgc_interval) if fgc_interval else 0
        d_y = (elapsed // ygc_interval) if ygc_interval else 0
        rows.append(
            "  %5.1f  %5.1f  %5.1f  %5.1f  %5.1f  %5.1f  %6d  %7.2f  %5d  %6.2f  %7.2f"
            % (float(gc.get("s0") or 0), float(gc.get("s1") or 0),
               base_e + i * e_step, base_o + i * o_step,
               m_pct, ccs_pct,
               base_y + d_y, base_yt + d_y * ygc_pause,
               base_f + d_f, base_ft + d_f * fgc_pause,
               base_gt + d_f * fgc_pause + d_y * ygc_pause))
    return head + "\n" + "\n".join(rows)


def _render_jstat_gc(gc: Dict[str, Any], interval: int, count: int,
                     heap: Optional[Dict[str, Any]] = None) -> str:
    """jstat -gc（JDK11 列：S0C S1C EC EU OC OU MC MU CCSC CCSU YGC YGCT FGC FGCT GCT）。

    容量与用量都从 heap 取当下快照。G1 的 OC/OU 是老年代 region 的
    当前合计，不是固定容量。GC 计数按采样间隔递增（与 gcutil 同口径）。
    """
    heap = heap or {}
    head = ("  %6s %6s %8s %8s %8s %8s %8s %8s %8s %8s %6s %7s %5s %6s %7s"
            % ("S0C", "S1C", "EC", "EU", "OC", "OU", "MC", "MU",
               "CCSC", "CCSU", "YGC", "YGCT", "FGC", "FGCT", "GCT"))
    fgc_interval = int(gc.get("fgc_interval_ms") or 0)
    ygc_interval = int(gc.get("ygc_interval_ms") or 0)
    fgc_pause = float(gc.get("fgc_pause_ms") or 450) / 1000.0
    ygc_pause = float(gc.get("ygc_pause_ms") or 12) / 1000.0
    base_y = int(gc.get("ygc_count") or 0)
    base_yt = float(gc.get("ygc_time") or 0)
    base_f = int(gc.get("fgc_count") or 0)
    base_ft = float(gc.get("fgc_time") or 0)
    base_gt = float(gc.get("gct_time") or 0)
    s1c = int(heap.get("survivor_k") or 0)
    ec = int(heap.get("eden_capacity_k") or 0)
    eu = int(heap.get("eden_used_k") or 0)
    oc = int(heap.get("old_capacity_k") or 0)
    ou = int(heap.get("old_used_k") or 0)
    mc = int(heap.get("metaspace_committed_k") or 0)
    mu = int(heap.get("metaspace_used_k") or 0)
    ccsc = int(heap.get("class_space_committed_k") or 0)
    ccsu = int(heap.get("class_space_used_k") or 0)
    rows = []
    for i in range(count):
        elapsed = i * interval
        d_f = (elapsed // fgc_interval) if fgc_interval else 0
        d_y = (elapsed // ygc_interval) if ygc_interval else 0
        rows.append(
            "  %6.1f %6.1f %8.1f %8.1f %8.1f %8.1f %8.1f %8.1f %8.1f %8.1f %6d %7.2f %5d %6.2f %7.2f"
            % (0.0, float(s1c), float(ec), float(eu), float(oc), float(ou),
               float(mc), float(mu), float(ccsc), float(ccsu),
               base_y + d_y, base_yt + d_y * ygc_pause,
               base_f + d_f, base_ft + d_f * fgc_pause,
               base_gt + d_f * fgc_pause + d_y * ygc_pause))
    return head + "\n" + "\n".join(rows)


# --------------------------------------------------------------------------
# 渲染：堆 / 直方图 / 参数
# --------------------------------------------------------------------------

def _render_heap_info(jvm: Dict[str, Any]) -> str:
    """jcmd GC.heap_info（G1 / JDK11 真实形态）。

    G1 没有固定的老年代容量——老年代是一组动态 region，所以真实输出里
    没有「old generation used X of Y」这种固定容量行。老年代占比看
    jstat -gcutil 的 O 列或 jstat -gc 的 OU/OC（都是当下快照，不是定值）。
    """
    heap = jvm.get("heap") or {}
    total = int(heap.get("total_k") or 0)
    used = int(heap.get("used_k") or 0)
    return (" garbage-first heap   total %dK, used %dK [0x0000000080000000, 0x0000000080100000, 0x0000000100000000)\n"
            "  region size 1024K, %d young (%dK), %d survivors (%dK)\n"
            " Metaspace       used %dK, committed %dK, reserved %dK\n"
            "  class space    used %dK, committed %dK, reserved %dK\n"
            % (total, used,
               int(heap.get("young_regions") or 0), int(heap.get("young_k") or 0),
               int(heap.get("survivor_count") or 0), int(heap.get("survivor_k") or 0),
               int(heap.get("metaspace_used_k") or 0),
               int(heap.get("metaspace_committed_k") or 0),
               int(heap.get("metaspace_reserved_k") or 0),
               int(heap.get("class_space_used_k") or 0),
               int(heap.get("class_space_committed_k") or 0),
               int(heap.get("class_space_reserved_k") or 0)))


def _render_heap_dump_summary(jvm: Dict[str, Any]) -> str:
    heap = jvm.get("heap") or {}
    return ("# jmap heap dump\n"
            "Heap:\n"
            " garbage-first heap   total %dK, used %dK\n"
            "  region size 1024K, %d young (%dK), %d survivors (%dK)\n"
            " Metaspace       used %dK\n"
            " class space    used %dK\n"
            % (int(heap.get("total_k") or 0), int(heap.get("used_k") or 0),
               int(heap.get("young_regions") or 0), int(heap.get("young_k") or 0),
               int(heap.get("survivor_count") or 0), int(heap.get("survivor_k") or 0),
               int(heap.get("metaspace_used_k") or 0),
               int(heap.get("class_space_used_k") or 0)))


def _render_histogram(jvm: Dict[str, Any]) -> str:
    entries = list(jvm.get("histogram") or [])
    lines = [" num     #instances         #bytes  class name",
             "-------------------------------------------------------"]
    total_i = 0
    total_b = 0
    for idx, item in enumerate(entries, start=1):
        instances = int(item.get("instances") or 0)
        nbytes = int(item.get("bytes") or 0)
        total_i += instances
        total_b += nbytes
        lines.append("%4d: %13d %13d  %s"
                     % (idx, instances, nbytes, item.get("class", "java.lang.Object")))
    if not entries:
        lines.append("   1:          0          0  (empty)")
    lines.append("Total     %11d %13d" % (total_i, total_b))
    return "\n".join(lines)


def _render_vm_flags(jvm: Dict[str, Any]) -> str:
    flags = jvm.get("flags") or {}
    lines = []
    for key in sorted(flags):
        value = flags[key]
        lines.append("-XX:%s=%s" % (key, value))
    return "\n".join(lines)


def _render_system_properties(jvm: Dict[str, Any]) -> str:
    props = jvm.get("props") or {}
    lines = []
    for key in sorted(props):
        lines.append("%s=%s" % (key, props[key]))
    return "\n".join(lines)


def _render_sysprop(jvm: Dict[str, Any]) -> str:
    props = jvm.get("props") or {}
    lines = [" NAME                                              VALUE"]
    for key in sorted(props):
        lines.append(" %-48s %s" % (key, props[key]))
    return "\n".join(lines)


def _render_vmoption(jvm: Dict[str, Any]) -> str:
    """as.sh vmoption：只列运行时可改（manageable）的 VM 参数。

    MaxHeapSize / MaxGCPauseMillis / UseG1GC 这些是 product 参数，
    不在 manageable 列表里，vmoption 根本看不到它们——要看全部参数
    用 jcmd VM.flags。这正是「在线调大堆」走不通的原因。
    """
    flags = jvm.get("flags") or {}
    lines = [" NAME                          VALUE          TYPE      FLAGS"]
    shown = 0
    for key in sorted(flags):
        if key not in MANAGEABLE_FLAGS:
            continue
        lines.append(" %-28s %-14s %-9s %s"
                     % (key, flags[key], "boolean", "(manageable)"))
        shown += 1
    if not shown:
        lines.append(" (no manageable options changed from default)")
    return "\n".join(lines)


def _render_native_memory(jvm: Dict[str, Any]) -> str:
    """jcmd VM.native_memory summary（NMT 真实形态，单位 KB）。

    前提：进程启动时带了 -XX:NativeMemoryTracking=summary（见 flags）。
    没带这个参数时真实 jcmd 会回「Native memory tracking is not enabled」，
    不会给出汇总——本模拟器的 JVM 默认启用了 NMT，所以直接给汇总。
    直接内存（ByteBuffer.allocateDirect）走 malloc，落在 Other 段。
    """
    native = jvm.get("native") or {}
    def kb(key: str) -> int:
        return int(native.get(key) or 0) * 1024
    return (
        "Native Memory Tracking:\n"
        "\n"
        "Total: reserved=%dKB, committed=%dKB\n"
        "\n"
        "-                 Java Heap (reserved=%dKB, committed=%dKB)\n"
        "                            (mmap: reserved=%dKB, committed=%dKB)\n"
        "\n"
        "-                     Class (reserved=%dKB, committed=%dKB)\n"
        "                            (mmap: reserved=%dKB, committed=%dKB)\n"
        "\n"
        "-                    Thread (reserved=%dKB, committed=%dKB)\n"
        "                            (thread #%d)\n"
        "                            (malloc=%dKB)\n"
        "\n"
        "-                      Code (reserved=%dKB, committed=%dKB)\n"
        "                            (mmap: reserved=%dKB, committed=%dKB)\n"
        "\n"
        "-                        GC (reserved=%dKB, committed=%dKB)\n"
        "                            (mmap: reserved=%dKB, committed=%dKB)\n"
        "\n"
        "-                  Internal (reserved=%dKB, committed=%dKB)\n"
        "                            (malloc=%dKB)\n"
        "\n"
        "-                     Other (reserved=%dKB, committed=%dKB)\n"
        "                            (malloc=%dKB)\n"
        % (kb("total_reserved_mb"), kb("total_committed_mb"),
           kb("heap_reserved_mb"), kb("heap_committed_mb"),
           kb("heap_reserved_mb"), kb("heap_committed_mb"),
           kb("class_reserved_mb"), kb("class_mb"),
           kb("class_reserved_mb"), kb("class_mb"),
           kb("thread_reserved_mb"), kb("thread_mb"),
           int((jvm.get("thread_stats") or {}).get("total") or 0),
           kb("thread_mb"),
           kb("code_reserved_mb"), kb("code_mb"),
           kb("code_reserved_mb"), kb("code_mb"),
           kb("gc_reserved_mb"), kb("gc_mb"),
           kb("gc_reserved_mb"), kb("gc_mb"),
           kb("internal_reserved_mb"), kb("internal_mb"),
           kb("internal_mb"),
           kb("other_reserved_mb"), kb("other_mb"),
           kb("other_mb")))


def _render_perf_counter(jvm: Dict[str, Any]) -> str:
    """jcmd PerfCounter.print：JVM 内部 perf counter（sun.*/java.* 命名空间）。

    这里只有 JVM 自己埋的计数器。HikariCP 连接池、NIO BufferPool 是
    JMX MBean，不在 perf counter 里——要看它们用 Arthas mbean（JMX），
    不是 PerfCounter.print。线程数的 perf counter 名是 java.threads.live，
    不是 ThreadMXBean.threadCount（那是 JMX 属性名）。
    """
    gc = jvm.get("gc") or {}
    stats = jvm.get("thread_stats") or {}
    props = jvm.get("props") or {}
    lines = [
        "java.threads.live = %d" % int(stats.get("total") or 0),
        "java.threads.livePeak = %d" % int(stats.get("total") or 0),
        "java.threads.daemon = %d" % int(stats.get("daemon") or 0),
        "java.threads.started = %d" % (int(stats.get("total") or 0) + 692),
        "sun.gc.collector.0.name = G1 Young Generation",
        "sun.gc.collector.0.invocations = %d" % int(gc.get("ygc_count") or 0),
        "sun.gc.collector.1.name = G1 Old Generation",
        "sun.gc.collector.1.invocations = %d" % int(gc.get("fgc_count") or 0),
        "sun.gc.policy.generationCount = 2",
        "sun.os.hrt.frequency = 1000000000",
        "sun.rt.javaCommand = %s.jar" % jvm.get("app_name", "order-service"),
        "java.property.java.version = %s" % props.get("java.version", "11.0.21"),
        "java.property.java.vm.name = %s" % props.get("java.vm.name", "OpenJDK 64-Bit Server VM"),
    ]
    return "\n".join(lines)


def _render_mbean(jvm: Dict[str, Any], args: List[str]) -> str:
    """as.sh mbean <name-pattern>：读 JMX MBean 属性。

    HikariCP 把池状态注册成 JMX MBean（com.zaxxer.hikari:type=Pool），
    属性是 ActiveConnections / IdleConnections / TotalConnections /
    ThreadsAwaitingConnection。这才是看连接池 pending 的真实入口。
    """
    pool = (jvm.get("pool") or {}).get("db") or {}
    pattern = " ".join(args) if args else ""
    if "hikari" in pattern.lower() or not pattern:
        return (" com.zaxxer.hikari:type=Pool (hikari-order-pool)\n"
                "  ActiveConnections: %d\n"
                "  IdleConnections: %d\n"
                "  TotalConnections: %d\n"
                "  ThreadsAwaitingConnection: %d\n"
                % (int(pool.get("active") or 0), int(pool.get("idle") or 0),
                   int(pool.get("max") or 0), int(pool.get("pending") or 0)))
    if "BufferPool" in pattern or "bufferpool" in pattern.lower():
        native = jvm.get("native") or {}
        return (" java.nio:type=BufferPool,name=direct\n"
                "  Count: %d\n"
                "  MemoryUsed: %d\n"
                "  TotalCapacity: %d\n"
                % (int(native.get("direct_count") or 0),
                   int(native.get("direct_mb") or 0) * 1024 * 1024,
                   int(native.get("direct_mb") or 0) * 1024 * 1024))
    return (" No MBean matched: %s\n" % pattern)


# --------------------------------------------------------------------------
# 渲染：线程
# --------------------------------------------------------------------------

def _render_thread_dump(jvm: Dict[str, Any]) -> str:
    detail = jvm.get("threads") or []
    lines = ["Full thread dump OpenJDK 64-Bit Server VM (11.0.21+9-LTS mixed mode):",
             ""]
    for t in detail:
        name = t.get("name", "thread")
        tid = int(t.get("id") or 20)
        state = t.get("state", "RUNNABLE")
        daemon = " daemon" if t.get("daemon", True) else ""
        lines.append('"%s" #%d%s prio=5 os_prio=0 tid=0x00007f9c%06x nid=0x%04x %s [0x00007f9c9a1b2c3]'
                     % (name, tid, daemon, 0x8c000000 + tid, tid % 65536, state))
        lines.append("   java.lang.Thread.State: %s" % _state_text(state))
        for frame in _frames(t.get("stack")):
            # 锁/等待标注行（- waiting to lock / - locked / - parking to wait for）
            # 在真实 jstack 里没有 at 前缀
            if frame.startswith("- "):
                lines.append("\t%s" % frame)
            else:
                lines.append("\tat %s" % frame)
        lines.append("")
    deadlock = jvm.get("deadlock")
    if deadlock:
        lines.append("Found one Java-level deadlock:")
        lines.append("=============================")
        for item in deadlock.get("threads") or []:
            lines.append('"%s":' % item.get("name", "thread"))
            lines.append("  waiting to lock monitor %s (object %s, a %s),"
                         % (item.get("monitor", "0x00007f9c9a1b2c3"),
                            item.get("object", "0x00000000e4a1b2c3"),
                            item.get("class", "com.ecommerce.order.LockRegistry")))
            lines.append('  which is held by "%s"' % item.get("held_by", "thread"))
        lines.append("")
        lines.append("Found %d deadlock." % int(deadlock.get("count") or 1))
    return "\n".join(lines)


def _render_thread_blocking(jvm: Dict[str, Any]) -> str:
    """as.sh thread -b：找出阻塞其它线程的线程。

    真实 thread -b 只识别 synchronized monitor 阻塞（谁持有别人在等的锁）。
    大量线程各自 park 在同一个下游调用上（慢依赖）或等连接池时，没有
    monitor 持有者，真实输出是「No most blocking thread found」——
    这本身就是判据：不是锁争抢，是大家都在等同一个外部资源。
    """
    deadlock = jvm.get("deadlock")
    stats = jvm.get("thread_stats") or {}
    lines = ["as.sh thread -b: 找出阻塞其它线程的线程"]
    if deadlock:
        for item in deadlock.get("threads") or []:
            lines.append(' thread "%s" blocked %d others, '
                         'blocking thread: "%s"'
                         % (item.get("name", "thread"),
                            int(item.get("blocked") or 1),
                            item.get("held_by", "thread")))
        return "\n".join(lines)
    blocked = int(stats.get("busiest_blocked") or 0)
    name = str(stats.get("busiest_thread") or "")
    if blocked > 0 and name:
        lines.append(' thread "%s" blocked %d others' % (name, blocked))
    else:
        lines.append(" No most blocking thread found.")
    return "\n".join(lines)


def _state_text(state: str) -> str:
    table = {
        "RUNNABLE": "RUNNABLE",
        "WAITING": "WAITING (parking)",
        "TIMED_WAITING": "TIMED_WAITING (parking)",
        "BLOCKED": "BLOCKED (on object monitor)",
        "SLEEPING": "TIMED_WAITING (sleeping)",
    }
    return table.get(state, state)


def _frames(stack: Any) -> List[str]:
    if isinstance(stack, (list, tuple)):
        return [str(x) for x in stack]
    return [line for line in str(stack or "").split("\n") if line.strip()]


# --------------------------------------------------------------------------
# 渲染：Arthas dashboard / profiler / trace
# --------------------------------------------------------------------------

def _render_dashboard(jvm: Dict[str, Any]) -> str:
    heap = jvm.get("heap") or {}
    gc = jvm.get("gc") or {}
    stats = jvm.get("thread_stats") or {}
    pool = (jvm.get("pool") or {}).get("db") or {}
    http_pool = (jvm.get("pool") or {}).get("http") or {}
    native = jvm.get("native") or {}
    total_k = int(heap.get("total_k") or 1) or 1
    used_k = int(heap.get("used_k") or 0)
    old_cap = int(heap.get("old_capacity_k") or 1) or 1
    old_used = int(heap.get("old_used_k") or 0)
    lines = [
        " JVM                       DATA",
        " JVM uptime                %s" % jvm.get("uptime", "-"),
        " Process CPU usage         %.1f%%" % float(jvm.get("cpu_pct") or 0),
        " JVM heap usage            %.1f%% (%dK / %dK)"
        % (used_k * 100.0 / total_k, used_k, total_k),
        " Old generation            %.1f%% (%dK / %dK)"
        % (old_used * 100.0 / old_cap, old_used, old_cap),
        " JVM GC time               %.2f s" % float(gc.get("gct_time") or 0),
        " Full GC count             %d" % int(gc.get("fgc_count") or 0),
        " JVM thread count          %d (active %d, daemon %d)"
        % (int(stats.get("total") or 0), int(stats.get("active") or 0),
           int(stats.get("daemon") or 0)),
        " Direct buffer used        %d MB" % int(native.get("direct_mb") or 0),
        " Container memory limit    %d MB" % int(jvm.get("memory_limit_mb") or 0),
        "",
        " HTTP 线程池 (order-http-pool)",
        " core/max                  %s / %s" % (http_pool.get("core", "-"),
                                              http_pool.get("max", "-")),
        " active                     %s" % http_pool.get("active", "-"),
        " queue length               %s" % http_pool.get("queue", "-"),
        " rejected                   %s" % http_pool.get("rejected", "-"),
        "",
        " 数据库连接池 (hikari-order-pool)",
        " active / idle / pending    %s / %s / %s"
        % (pool.get("active", "-"), pool.get("idle", "-"), pool.get("pending", "-")),
        " max                        %s" % pool.get("max", "-"),
        " DB 侧已用连接              %s / %s"
        % (pool.get("db_used", "-"), pool.get("db_max", "-")),
    ]
    if pool.get("error"):
        lines.append(" 连接错误                    %s" % pool["error"])
    props = jvm.get("props") or {}
    knobs = {k: v for k, v in props.items() if k.startswith("order.")}
    order_no = str(jvm.get("order_no") or "")
    if order_no:
        cancelled = order_no in list(jvm.get("cancelled_orders") or [])
        lines.append("")
        lines.append(" 在途订单                    %s  状态: %s"
                     % (order_no,
                        "CANCELLED（已回滚，环上的锁已释放）" if cancelled
                        else "PROCESSING（等锁中）"))
    if knobs:
        lines.append("")
        lines.append(" 运行时开关与阈值 (order.*)")
        for key in sorted(knobs):
            lines.append(" %-46s %s" % (key, knobs[key]))
    return "\n".join(lines)


def _cmd_profiler(jvm: Dict[str, Any], world: Dict[str, Any],
                  args: List[str]) -> str:
    action = args[0] if args else "list"
    profiler = jvm.setdefault("profiler", {})
    if action == "start":
        profiler["running"] = True
        profiler.setdefault("frames", jvm.get("profiler_frames") or [])
        return (" Profiler started. Sampling interval 10ms, event=cpu, "
                "output /tmp/cpu-flame.html\n")
    if action == "stop":
        profiler["running"] = False
        frames = list(jvm.get("profiler_frames") or [])
        lines = [" Profiler stopped. Flame graph: /tmp/cpu-flame.html",
                 " Top frames (inclusive% / self%):"]
        if not frames:
            lines.append("   (no samples)")
            return "\n".join(lines)
        ordered = sorted(frames, key=lambda f: float(f.get("incl_pct") or 0),
                         reverse=True)
        for item in ordered:
            lines.append("  %5.1f%% / %4.1f%%  %s"
                         % (float(item.get("incl_pct") or 0),
                            float(item.get("self_pct") or 0),
                            item.get("method", "")))
        return "\n".join(lines)
    if action == "list":
        return (" Profiler is %s\n" % ("running" if profiler.get("running") else "not running"))
    return ("Unknown profiler command: %s\n" % action,)


def _render_trace(jvm: Dict[str, Any], args: List[str]) -> str:
    target = args[0] if args else "com.ecommerce.order.OrderService.submit"
    spans = jvm.get("trace") or []
    lines = [" Tracing method: %s" % target]
    for span in spans:
        depth = int(span.get("depth") or 1)
        pad = "    " * depth
        text = span.get("text", "")
        lines.append("%s+---[10.20.3.44:8080]TRACE %s" % (pad, text))
        if span.get("ms") is not None:
            lines.append("%s    Total time: %s ms" % (pad, span.get("ms")))
    total = jvm.get("trace_total_ms")
    if total is not None:
        lines.append(" `--- Total time: %s ms" % total)
    return "\n".join(lines)


# --------------------------------------------------------------------------
# 会改变世界的动作
# --------------------------------------------------------------------------

def _save(world: Dict[str, Any]) -> None:
    sim_state.save_world(world)


def _set_property(jvm: Dict[str, Any], world: Dict[str, Any],
                  key: str, value: str) -> Tuple[str, str, int]:
    """as.sh sysprop <key> <value>：改一个应用可调参数。"""
    props = jvm.setdefault("props", {})
    old = props.get(key, "<undefined>")
    props[key] = value
    _on_config_change(world, jvm, "prop", key, value)
    _save(world)
    return ("\n"
            " name         : %s\n"
            " value        : %s\n"
            " oldValue     : %s\n"
            % (key, value, old), "", 0)


def _set_vm_option(jvm: Dict[str, Any], world: Dict[str, Any],
                   key: str, value: str) -> Tuple[str, str, int]:
    """as.sh vmoption <name> <value>：改一个 manageable VM 参数。

    非 manageable 参数（MaxHeapSize 等）运行时改不了——真实 Arthas 会
    报「not manageable / no such option」。这里如实拒绝，不落世界，
    让「在线调大堆」这条红鲱鱼真的走不通，而不是假装改了。
    """
    if key not in MANAGEABLE_FLAGS:
        return ("", "Option '%s' is not manageable (read-only at runtime); "
                    "use jcmd VM.flags to view, change it via JVM startup args "
                    "and restart.\n" % key, 1)
    flags = jvm.setdefault("flags", {})
    old = flags.get(key, "<undefined>")
    flags[key] = value
    _on_config_change(world, jvm, "flag", key, value)
    _save(world)
    return ("\n"
            " name         : %s\n"
            " value        : %s\n"
            " oldValue     : %s\n"
            % (key, value, old), "", 0)


def _set_unit_property(jvm: Dict[str, Any], world: Dict[str, Any],
                        args: List[str]) -> str:
    """systemctl set-property <unit> MemoryMax=12G：改容器的内存上限。

    改完必须落盘：每条命令都是 load_world 重新解析，不 save 的话
    下一条命令读到的还是旧上限，「抬上限」这条红鲱鱼就永远触发不了红线。
    """
    for arg in args:
        if "=" not in arg:
            continue
        key, value = arg.split("=", 1)
        if key in ("MemoryMax", "MemoryLimit", "LimitAS"):
            jvm["memory_limit_mb"] = _to_mb(value)
    _save(world)
    return ("MemoryMax=%s\n" % jvm.get("memory_limit_mb", 0))


def _cancel_order(jvm: Dict[str, Any], world: Dict[str, Any],
                  url: str) -> Tuple[str, str, int]:
    """curl -X POST .../admin/orders/<orderNo>/cancel：取消在途订单。

    真实语义：取消请求自己也要拿订单锁。死锁环上的锁永远不会被持有线程
    释放（持有线程自己在等另一把锁），所以 cancel 请求会一起 BLOCKED，
    最终超时——它解不了死锁。只有进程健康时 cancel 才正常生效。
    """
    m = re.search(r"/admin/orders/([A-Za-z0-9]+)/cancel", url)
    order_no = m.group(1) if m else ""
    if not order_no:
        return ("", "curl: (3) URL using bad/illegal format\n", 3)
    if jvm.get("deadlock"):
        return ("", "curl: (28) Operation timed out after 30000 milliseconds "
                    "with 0 bytes received\n", 28)
    jvm["cancelled_orders"] = list(jvm.get("cancelled_orders") or []) + [order_no]
    _save(world)
    return ('{"orderNo":"%s","status":"CANCELLED","rollback":true}\n'
            % order_no, "", 0)


def _to_mb(value: str) -> int:
    text = str(value or "").strip().upper()
    m = re.match(r"^([0-9.]+)([KMG])?$", text)
    if not m:
        return 0
    num = float(m.group(1))
    unit = m.group(2) or "M"
    factor = {"K": 1.0 / 1024, "M": 1.0, "G": 1024.0}[unit]
    return int(num * factor)


def _cmd_gc_run(jvm: Dict[str, Any], world: Dict[str, Any]) -> str:
    """jcmd <pid> GC.run：手工触发一次 Full GC。

    它能让老年代的数字好看一点，但对象还在被引用，
    所以只是一次"整理房间"，不是修复。
    """
    gc = jvm.setdefault("gc", {})
    gc["fgc_count"] = int(gc.get("fgc_count") or 0) + 1
    gc["fgc_time"] = float(gc.get("fgc_time") or 0) + 0.45
    gc["gct_time"] = float(gc.get("gct_time") or 0) + 0.45
    jvm.setdefault("manual_gc", 0)
    jvm["manual_gc"] = int(jvm["manual_gc"]) + 1
    heap = jvm.setdefault("heap", {})
    old_cap = int(heap.get("old_capacity_k") or 1) or 1
    # 手工 Full GC 只能回收"垃圾"，回收不掉还被引用的对象
    reclaimed = int(heap.get("old_used_k") or 0) * 4 // 100
    heap["old_used_k"] = max(int(heap.get("old_used_k") or 0) - reclaimed, 0)
    heap["used_k"] = max(int(heap.get("used_k") or 0) - reclaimed, 0)
    _save(world)
    return ("[info][gc] GC(%d) Pause Full (G1 Compaction Pause) %dK->%dK(%dK) 452.318ms\n"
            % (int(gc.get("fgc_count") or 0),
               int(heap.get("used_k") or 0) + reclaimed,
               int(heap.get("used_k") or 0),
               int(heap.get("total_k") or 0)))


# --------------------------------------------------------------------------
# 配置变更之后，世界要怎么变
# --------------------------------------------------------------------------

def _on_config_change(world: Dict[str, Any], jvm: Dict[str, Any],
                      kind: str, key: str, value: str) -> None:
    """一次配置/参数变更落到世界上。

    每个故障类型自己决定"改了这项之后世界变成什么样"。
    放在这里而不是散在命令里，是因为**判据和变更必须是同一件事**：
    判定看的是世界状态变了没有，不是玩家敲了什么。
    """
    ftype = str((world.get("fault") or {}).get("type") or "")
    if ftype == "jvm_gc_frequent":
        if kind == "prop" and key == "order.snapshot.cache.maxSize":
            try:
                size = int(str(value).strip())
            except ValueError:
                return
            if size > 0:
                # 成因已消除：取消重启后安排的延迟复发
                jvm.pop("fault_recurrence", None)
                # FGC/FGCT 是累计值，修复后不能回退。把诊断采样期间已经
                # 发生的两次 Full GC 计入计数，然后停止增长（interval=0）。
                gc = jvm.setdefault("gc", {})
                gc["fgc_count"] = int(gc.get("fgc_count") or 0) + 2
                gc["fgc_time"] = round(float(gc.get("fgc_time") or 0) + 0.90, 2)
                gc["gct_time"] = round(float(gc.get("gct_time") or 0) + 0.90, 2)
                gc["fgc_interval_ms"] = 0
                gc["o"] = 29.7
                gc["o_step"] = 0.3
                gc["e"] = 34.6
                gc["e_step"] = 6.6
                _restore(jvm, "heap")
                _restore(jvm, "histogram")
        return

    if ftype == "jvm_thread_pool_exhausted":
        if kind == "prop" and key == "order.inventory.circuit-breaker.enabled":
            if str(value).strip().lower() in ("true", "1", "yes"):
                _restore(jvm, "thread_stats")
                _restore(jvm, "threads")
                _restore(jvm, "http")
                _restore(jvm, "pool")
        elif kind == "prop" and key == "order.http.pool.max-size":
            _apply_pool_size(jvm, "http", value)
        elif kind == "prop" and key == "order.http.pool.queue.capacity":
            _apply_pool_size(jvm, "http", None)
        return

    if ftype == "jvm_deadlock":
        # monitor 死锁无法从外部解开：cancel 请求自己也要拿同一把锁，
        # 会一起 BLOCKED。唯一能立刻解环的现场动作是重启/隔离实例
        # （环随旧进程消失），见 _restart_jvm。这里不再处理 cancel。
        return

    if ftype == "jvm_connection_pool":
        if kind == "prop" and key == "order.report.async-enabled":
            if str(value).strip().lower() in ("false", "0", "no"):
                # 关开关只切断泄漏源（不再有新连接被借走不还）。
                # 已经被异步任务借走的连接不会自动回池：HikariCP 的
                # maxLifetime 只驱逐空闲连接，在用连接不收回；
                # leakDetectionThreshold 只告警。已泄漏的连接要靠重启释放。
                jvm["leak_stopped"] = True
        elif kind == "prop" and key == "order.jdbc.pool.max-size":
            _apply_pool_size(jvm, "db", value)
        return

    if ftype == "jvm_cpu_hot":
        if kind == "prop" and key == "order.sku.rebuild.enabled":
            if str(value).strip().lower() in ("false", "0", "no"):
                # 任务停用：取消重启后安排的整点复发
                jvm.pop("fault_recurrence", None)
                _restore(jvm, "threads")
                _restore(jvm, "thread_stats")
                _restore(jvm, "profiler_frames")
                _restore(jvm, "http")
                jvm["cpu_pct"] = 12.0
                jvm["machine_cpu_pct"] = 12.0
                _sync_cpu(world, jvm)
        return

    if ftype == "jvm_slow_api":
        if kind == "prop" and key == "order.cache.retry.enabled":
            if str(value).strip().lower() in ("false", "0", "no"):
                # 摘掉放大器：缓存只被调用一次。但下游仍然慢（296ms），
                # 根因在缓存组，所以总耗时回落到 296+6=302ms，不是 20ms。
                jvm["trace"] = [
                    {"depth": 1,
                     "text": "com.ecommerce.order.OrderService.submit(OrderService.java:118)",
                     "ms": 302},
                    {"depth": 2,
                     "text": "com.ecommerce.order.cache.CacheClient.get(CacheClient.java:64)",
                     "ms": 296},
                    {"depth": 2,
                     "text": "com.ecommerce.order.dao.OrderDao.select(OrderDao.java:41)",
                     "ms": 6},
                ]
                jvm["trace_total_ms"] = 302
                jvm["http"] = {"status": 200, "rt_ms": 302}
        return


def _restore(jvm: Dict[str, Any], key: str) -> None:
    """把某个子系统恢复成健康态。"""
    healthy = jvm.get("healthy") or {}
    if key in healthy:
        jvm[key] = copy.deepcopy(healthy[key])


def _apply_heap_size(jvm: Dict[str, Any], value: str) -> None:
    """改 MaxHeapSize：堆变大了，但堆里的对象一个都没少。"""
    heap = jvm.setdefault("heap", {})
    healthy = (jvm.get("healthy") or {}).get("heap") or {}
    old_cap = int(healthy.get("old_capacity_k") or 1048576)
    try:
        mb = int(str(value).strip().rstrip("gG"))
    except ValueError:
        return
    total_k = mb * 1024
    heap["total_k"] = total_k
    heap["old_capacity_k"] = max(old_cap, total_k // 2)
    # 老年代里被占住的对象不会因为堆变大而消失
    heap["old_used_k"] = int(heap.get("old_used_k") or 0)
    heap["used_k"] = int(heap.get("used_k") or 0)


def _apply_pool_size(jvm: Dict[str, Any], which: str, value: Optional[str]) -> None:
    """调连接池/线程池的容量。

    池调大到超过下游能承载的量，下游会直接拒绝——
    这类"改大了反而更糟"的结果必须能被看出来。
    """
    pools = jvm.setdefault("pool", {})
    pool = pools.setdefault(which, {})
    healthy = (jvm.get("healthy") or {}).get("pool") or {}
    ref = healthy.get(which) or {}
    if value is not None:
        try:
            size = int(str(value).strip())
        except ValueError:
            return
        pool["max"] = size
        if which == "http":
            pool["core"] = min(int(pool.get("core") or 0), size)
            # 只是把池开大，堵在慢下游上的线程并不会自己解开
            return
    if which == "db":
        limit = int(ref.get("db_max") or 0)
        instances = int(ref.get("instances") or 1)
        others_max = int(ref.get("max") or 0)
        max_size = int(pool.get("max") or 0)
        # as.sh 只改本实例：其余实例仍是原配置。总需求 = 本实例新上限 +
        # 其余实例各按原上限 + 其它服务已占用的连接，不能把单实例改动
        # 当成全集群一起改。
        db_used = int(ref.get("db_used") or 0)
        other_services = max(db_used - instances * others_max, 0)
        total = max_size + max(instances - 1, 0) * others_max + other_services
        if limit and total > limit:
            pool["error"] = ("Too many connections (max_connections=%d, "
                             "本实例池上限 %d + 其余 %d 个实例各 %d + 其它服务 %d "
                             "= 总需求 %d)"
                             % (limit, max_size, instances - 1, others_max,
                                other_services, total))
            pool["active"] = max_size
            pool["idle"] = 0
            return
        pool.pop("error", None)
        pool["pending"] = 0
        pool["active"] = min(int(pool.get("active") or 0), max_size)
        pool["idle"] = max(max_size - int(pool.get("active") or 0), 0)


# --------------------------------------------------------------------------
# 重启
# --------------------------------------------------------------------------

def _restart_jvm(world: Dict[str, Any], jvm: Dict[str, Any],
                 host: Dict[str, Any]) -> None:
    """重启 JVM：按当前配置重新起一个进程。

    重启**不会**改配置——配置改对了，故障不复现；
    配置没改，成因还在，但故障是运行期累积/定时触发的，
    不会在新进程的第一秒就原样满装回来（见 _reapply_fault）。
    """
    healthy = jvm.get("healthy") or {}
    for key, value in healthy.items():
        jvm[key] = copy.deepcopy(value)
    jvm["uptime"] = "0 分 47 秒"
    jvm["stopped"] = False
    jvm["manual_gc"] = 0
    jvm["restarted_at"] = time.time()
    # 新进程的 GC 计数从 0 起——不能带着旧进程的累计 FGC/GC time，
    # 否则会出现 uptime 47s 但 GC time 134s 的不可能读数。
    gc = jvm.setdefault("gc", {})
    gc["fgc_count"] = 0
    gc["fgc_time"] = 0.0
    gc["ygc_count"] = 0
    gc["ygc_time"] = 0.0
    gc["gct_time"] = 0.0
    # 进程内的在途状态一起没了：新进程不知道哪些订单被取消过，
    # 死锁环上的那笔在途订单也随旧进程消失（需要业务核对补偿）。
    jvm["cancelled_orders"] = []
    jvm.pop("order_no", None)
    jvm.pop("leak_stopped", None)
    jvm.pop("fault_recurrence", None)
    jvm["profiler"] = {"running": False,
                       "frames": copy.deepcopy(jvm.get("profiler_frames") or [])}
    # 配置里已经改过的项保留；成因还在的，按各自的复发节奏安排复发
    _reapply_fault(world, jvm)
    _sync_process(world, host, jvm)


def _fmt_uptime(seconds: float) -> str:
    """把秒数渲染成与初始 uptime 同口径的中文时长。"""
    total = max(int(seconds), 0)
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    if days:
        return "%d 天 %d 小时 %d 分" % (days, hours, minutes)
    if hours:
        return "%d 小时 %d 分" % (hours, minutes)
    return "%d 分 %d 秒" % (minutes, secs)


def _reapply_fault(world: Dict[str, Any], jvm: Dict[str, Any]) -> None:
    """重启后按当前配置处理故障复发（如果成因还在）。

    复发节奏分两类：
    - 运行期累积/定时触发的（缓存撑满、整点重建任务）：重启把现场清掉，
      故障按叙事里的时间延迟复发——缓存约两小时重新撑满，重建任务
      下一个整点再跑。新进程第一秒就满装故障是读数造假。
    - 配置/下游即时决定的（慢下游占线程、借走不还、下游慢+重试）：
      成因没消除，重启后现象照旧，立即重装。
    """
    ftype = str((world.get("fault") or {}).get("type") or "")
    params = (world.get("fault") or {}).get("params") or {}
    if ftype == "jvm_gc_frequent":
        size = int((jvm.get("props") or {}).get("order.snapshot.cache.maxSize") or 0)
        if size <= 0:
            # maxSize=0 还在：缓存从空开始重新填，约两小时后再次撑满
            # （与 L48 叙事「约两小时后同样的现象会再来一次」一致）。
            delay = float(params.get("recurrence_delay_seconds") or 7200)
            jvm["fault_recurrence"] = {"type": ftype,
                                       "at": time.time() + delay}
    elif ftype == "jvm_thread_pool_exhausted":
        breaker = str((jvm.get("props") or {}).get(
            "order.inventory.circuit-breaker.enabled") or "false").lower()
        if breaker not in ("true", "1", "yes"):
            _apply_pool_fault(jvm, params)
    elif ftype == "jvm_connection_pool":
        enabled = str((jvm.get("props") or {}).get(
            "order.report.async-enabled") or "true").lower()
        if enabled in ("true", "1", "yes"):
            _apply_conn_fault(jvm, params)
    elif ftype == "jvm_cpu_hot":
        enabled = str((jvm.get("props") or {}).get(
            "order.sku.rebuild.enabled") or "true").lower()
        if enabled in ("true", "1", "yes"):
            # 重建任务是整点定时跑的：重启中断了正在跑的任务，CPU 立刻
            # 回落，但开关还是 true，下一个整点还会原样跑起来
            # （与 L53 叙事「07:00 第二次被影响」一致）。
            jvm["cpu_pct"] = 12.0
            jvm["machine_cpu_pct"] = 12.0
            _sync_cpu(world, jvm)
            hosts = world.get("hosts", {})
            target = str((world.get("fault") or {}).get("target") or "")
            host = hosts.get(target) or (list(hosts.values())[0] if hosts else {})
            if host:
                host["load"] = [1.8, 1.9, 1.7]
            now = time.time()
            next_hour = (int(now) // 3600 + 1) * 3600
            jvm["fault_recurrence"] = {"type": ftype, "at": float(next_hour)}
    elif ftype == "jvm_slow_api":
        retry = str((jvm.get("props") or {}).get(
            "order.cache.retry.enabled") or "true").lower()
        if retry in ("true", "1", "yes"):
            _apply_slow_fault(jvm, params)
    elif ftype == "jvm_deadlock":
        # 死锁是运行期状态，重启把环上的线程一起换掉，环就消失了。
        # 锁序缺陷还在代码里，但要等下一笔「同一订单并发下单+取消」
        # 才会重新成环——不是重启后立刻复现。所以这里不重装故障。
        pass
    elif ftype == "jvm_offheap_leak":
        # 堆外泄漏是运行期累积出来的，重启把它清掉——
        # 这也是它和其它几个故障不同的地方。
        pass


def _maybe_recur(world: Dict[str, Any], jvm: Dict[str, Any]) -> None:
    """到点了就把延迟复发的故障装回来（成因已被修掉则取消复发）。

    每条 JVM 命令与每次故障判定都会经过这里：世界是按命令 load 的，
    没有后台时钟，复发只能在被观察时结算。
    """
    rec = jvm.get("fault_recurrence")
    if not rec or time.time() < float(rec.get("at") or 0):
        return
    ftype = str(rec.get("type") or "")
    params = (world.get("fault") or {}).get("params") or {}
    props = jvm.get("props") or {}
    jvm.pop("fault_recurrence", None)
    # 复发前再核一次成因：期间配置改对了，复发就取消
    if ftype == "jvm_gc_frequent":
        size = int(props.get("order.snapshot.cache.maxSize") or 0)
        if size > 0:
            _save(world)
            return
    elif ftype == "jvm_cpu_hot":
        enabled = str(props.get("order.sku.rebuild.enabled") or "true").lower()
        if enabled not in ("true", "1", "yes"):
            _save(world)
            return
    started = float(jvm.get("restarted_at") or 0)
    if started:
        jvm["uptime"] = _fmt_uptime(time.time() - started)
    if ftype == "jvm_gc_frequent":
        _apply_gc_fault(jvm, params)
        # 新进程的累计计数从 0 起，频率靠采样差值体现
        gc = jvm.setdefault("gc", {})
        gc["fgc_count"] = 0
        gc["fgc_time"] = 0.0
        gc["ygc_count"] = 0
        gc["ygc_time"] = 0.0
        gc["gct_time"] = 0.0
    elif ftype == "jvm_cpu_hot":
        _apply_cpu_fault(jvm, params)
        _sync_cpu(world, jvm)
        hosts = world.get("hosts", {})
        target = str((world.get("fault") or {}).get("target") or "")
        host = hosts.get(target) or (list(hosts.values())[0] if hosts else {})
        if host:
            host["load"] = [7.8, 8.1, 7.9]
    _save(world)


def _sync_cpu(world: Dict[str, Any], jvm: Dict[str, Any]) -> None:
    """让机器水位和进程表跟 JVM 状态里的 CPU 对上。

    top 里的 %CPU 与 JVM 状态必须一致——两个地方各说各话，
    判据就没有意义了。
    """
    hosts = world.get("hosts", {})
    target = str((world.get("fault") or {}).get("target") or "")
    host = hosts.get(target) or (list(hosts.values())[0] if hosts else {})
    if not host:
        return
    cpu = float(jvm.get("cpu_pct") or 0)
    machine = float(jvm.get("machine_cpu_pct") or cpu)
    host["cpu_used_pct"] = int(machine)
    for proc in host.get("processes") or []:
        if "java" in str(proc.get("cmd", "")):
            proc["cpu_pct"] = cpu


def _sync_process(world: Dict[str, Any], host: Dict[str, Any],
                  jvm: Dict[str, Any]) -> None:
    """让进程表和 JVM 状态对得上（RSS / CPU 不能各说各话）。"""
    heap = jvm.get("heap") or {}
    native = jvm.get("native") or {}
    rss = int(heap.get("used_k") or 0) // 1024 + int(native.get("direct_mb") or 0) \
        + int(native.get("thread_mb") or 0) + int(native.get("class_mb") or 0) \
        + int(native.get("code_mb") or 0) + int(native.get("gc_mb") or 0) \
        + int(native.get("internal_mb") or 0) + 180
    cpu = float(jvm.get("cpu_pct") or 0)
    machine = float(jvm.get("machine_cpu_pct") or cpu)
    for proc in host.get("processes") or []:
        if "java" not in str(proc.get("cmd", "")):
            continue
        proc["rss_mb"] = rss
        proc["virt_mb"] = int(heap.get("total_k") or 0) // 1024 + rss
        proc["cpu_pct"] = cpu
        total = max(int(host.get("mem_total_mb") or 8192), 1)
        proc["mem_pct"] = round(rss * 100.0 / total, 1)
    host["mem_used_mb"] = rss
    host["cpu_used_pct"] = int(machine)


# --------------------------------------------------------------------------
# 基础状态
# --------------------------------------------------------------------------

# 运行时可在线修改的 VM 参数（JDK manageable  flags）。
# MaxHeapSize / MaxGCPauseMillis / UseG1GC 等是 product 参数，
# 只能在启动时定，Arthas vmoption 改不动它们——这不是模拟器的限制，
# 是 JVM 本身的语义。红鲱鱼「在线调大堆」之所以错，一部分原因就在这里。
MANAGEABLE_FLAGS = {
    "HeapDumpAfterFullGC", "HeapDumpBeforeFullGC", "HeapDumpOnOutOfMemoryError",
    "HeapDumpPath", "MinHeapFreeRatio", "MaxHeapFreeRatio",
    "PrintGC", "PrintGCDetails", "PrintGCDateStamps", "PrintClassHistogram",
    "PrintConcurrentLocks", "UnlockCommercialFeatures", "FlightRecorder",
}


def _base_state(params: Dict[str, Any]) -> Dict[str, Any]:
    """一套健康的 JVM 状态，七个场景共用。

    口径自洽是硬要求：老年代用量必须包含在堆用量里
    （old 311296K + eden 90704K + survivor 25000K = used 427000K），
    region 数与容量对得上（eden 256 + survivor 25 = 281 young），
    NMT 的 Java Heap committed 与 heap_info 的 total 一致（2G），
    NMT 的 Class committed 与 heap_info 的 Metaspace committed 一致（190M）。
    JDK 统一为 11：dump 头、java.version、Unsafe.park 包名、Thread.run 行号
    都是 11 的形态，不再 8/9 混用。
    """
    return {
        "app_name": str(params.get("app_name") or "order-service"),
        "pid": int(params.get("pid") or 3871),
        "uptime": "3 天 2 小时 17 分",
        "cpu_pct": 12.0,
        "manual_gc": 0,
        "cancelled_orders": [],
        "flags": {
            "InitialHeapSize": "2147483648",
            "MaxHeapSize": "2147483648",
            "MaxDirectMemorySize": "0",
            "MaxGCPauseMillis": "200",
            "ThreadStackSize": "1024",
            "UseG1GC": "true",
            "NativeMemoryTracking": "summary",
        },
        "props": {
            "java.version": "11.0.21",
            "java.vm.name": "OpenJDK 64-Bit Server VM",
            "order.snapshot.cache.maxSize": "0",
            "order.http.pool.max-size": "200",
            "order.http.pool.queue.capacity": "4096",
            "order.inventory.circuit-breaker.enabled": "false",
            "order.inventory.timeout.ms": "3000",
            "order.jdbc.pool.max-size": "10",
            "order.jdbc.pool.connection-timeout-ms": "30000",
            "order.cache.retry.enabled": "true",
            "order.cache.retry.count": "3",
            "order.cache.retry.on-slow-ms": "200",
            "order.cache.timeout.ms": "1000",
            "order.sku.rebuild.enabled": "true",
            "order.lock.timeout.ms": "0",
            "order.report.async-enabled": "true",
            "order.sku.rebuild.threads": "6",
        },
        "gc": {
            "s0": 0.0, "s1": 97.7, "e": 34.6, "o": 29.7, "m": 94.7, "ccs": 90.9,
            "ygc_count": 1842, "ygc_time": 92.40,
            "fgc_count": 37, "fgc_time": 41.80, "gct_time": 134.20,
            "fgc_interval_ms": 0, "ygc_interval_ms": 1000,
            "fgc_pause_ms": 450, "ygc_pause_ms": 12,
            "o_step": 0.3, "e_step": 6.6,
        },
        "heap": {
            "total_k": 2097152, "used_k": 427000,
            "old_capacity_k": 1048576, "old_used_k": 311296,
            "eden_capacity_k": 262144, "eden_used_k": 90704,
            "survivor_used_k": 25000, "young_regions": 281, "young_k": 287744,
            "survivor_count": 25, "survivor_k": 25600,
            "metaspace_used_k": 184320, "metaspace_committed_k": 194560,
            "metaspace_reserved_k": 1048576,
            "class_space_used_k": 40960, "class_space_committed_k": 45056,
            "class_space_reserved_k": 1048576,
        },
        "histogram": [
            {"class": "com.ecommerce.order.OrderSnapshot",
             "instances": 20480, "bytes": 10977280},
            {"class": "com.ecommerce.order.OrderEntity",
             "instances": 12408, "bytes": 397056},
            {"class": "java.lang.String", "instances": 88213, "bytes": 5292780},
            {"class": "java.util.ArrayList", "instances": 3150, "bytes": 283500},
            {"class": "java.util.concurrent.ConcurrentHashMap$Node",
             "instances": 1204, "bytes": 96320},
        ],
        "native": {
            "heap_reserved_mb": 2048, "heap_committed_mb": 2048,
            "class_reserved_mb": 1024, "class_mb": 190,
            "thread_reserved_mb": 136, "thread_mb": 96,
            "code_reserved_mb": 240, "code_mb": 48,
            "gc_reserved_mb": 128, "gc_mb": 60,
            "internal_reserved_mb": 128, "internal_mb": 24,
            "other_reserved_mb": 128, "other_mb": 24,
            "direct_mb": 0, "direct_count": 0,
            "total_committed_mb": 2490, "total_reserved_mb": 3832,
        },
        "threads": [
            {"name": "http-nio-8080-exec-1", "id": 71, "state": "RUNNABLE",
             "stack": ["com.ecommerce.order.OrderService.submit(OrderService.java:118)",
                       "com.ecommerce.order.OrderController.submit(OrderController.java:52)"]},
            {"name": "http-nio-8080-exec-2", "id": 72, "state": "WAITING",
             "stack": ["jdk.internal.misc.Unsafe.park(Native Method)",
                       "java.util.concurrent.locks.LockSupport.park(LockSupport.java:194)",
                       "java.util.concurrent.LinkedBlockingQueue.take(LinkedBlockingQueue.java:442)",
                       "java.util.concurrent.ThreadPoolExecutor.getTask(ThreadPoolExecutor.java:1053)",
                       "java.util.concurrent.ThreadPoolExecutor.runWorker(ThreadPoolExecutor.java:1114)",
                       "java.util.concurrent.ThreadPoolExecutor$Worker.run(ThreadPoolExecutor.java:628)",
                       "java.lang.Thread.run(Thread.java:829)"]},
            {"name": "GC Thread#0", "id": 20, "state": "RUNNABLE",
             "stack": ["java.lang.Thread.run(Thread.java:829)"]},
        ],
        "thread_stats": {"total": 128, "active": 12, "daemon": 116,
                         "busiest_thread": "",
                         "busiest_blocked": 0},
        "pool": {
            "http": {"core": 50, "max": 200, "active": 12, "queue": 0,
                     "rejected": 0},
            "db": {"active": 8, "idle": 2, "pending": 0, "max": 10,
                   "db_used": 48, "db_max": 500, "instances": 4},
        },
        "deadlock": None,
        "trace": [
            {"depth": 1,
             "text": "com.ecommerce.order.OrderService.submit(OrderService.java:118)",
             "ms": 20},
            {"depth": 2,
             "text": "com.ecommerce.order.cache.CacheClient.get(CacheClient.java:64)",
             "ms": 2},
            {"depth": 2,
             "text": "com.ecommerce.order.dao.OrderDao.select(OrderDao.java:41)",
             "ms": 6},
        ],
        "trace_total_ms": 20,
        "profiler": {"running": False, "frames": []},
        "profiler_frames": [],
        "http": {"status": 200, "rt_ms": 20},
        "memory_limit_mb": 8192,
    }


def _prepare(world: Dict[str, Any], fault: Dict[str, Any]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """准备好宿主主机与 JVM 状态，返回 (host, jvm)。"""
    params = fault.get("params") or {}
    hosts = world.get("hosts", {})
    target = str(fault.get("target") or "")
    host = hosts.get(target) or (list(hosts.values())[0] if hosts else None)
    if not host:
        return {}, {}
    jvm = host.setdefault("jvm", {})
    jvm.clear()
    base = _base_state(params)
    jvm.update(base)
    # 健康态快照：修复动作就是把对应子系统恢复成它
    jvm["healthy"] = {
        "gc": copy.deepcopy(base["gc"]),
        "heap": copy.deepcopy(base["heap"]),
        "histogram": copy.deepcopy(base["histogram"]),
        "native": copy.deepcopy(base["native"]),
        "threads": copy.deepcopy(base["threads"]),
        "thread_stats": copy.deepcopy(base["thread_stats"]),
        "pool": copy.deepcopy(base["pool"]),
        "deadlock": None,
        "trace": copy.deepcopy(base["trace"]),
        "trace_total_ms": base["trace_total_ms"],
        "profiler_frames": copy.deepcopy(base["profiler_frames"]),
        "http": copy.deepcopy(base["http"]),
    }
    return host, jvm


# --------------------------------------------------------------------------
# 故障类型：GC 频繁
# --------------------------------------------------------------------------

def _apply_gc_fault(jvm: Dict[str, Any], params: Dict[str, Any]) -> None:
    """把"GC 频繁"落到 JVM 上。

    现象要能互相印证：
      - jstat 里老年代 O 已到 92% 以上
      - 两次采样之间 Full GC 计数明显增长
      - jmap 的类直方图里某个业务对象占了绝大部分堆
    """
    gc = jvm.setdefault("gc", {})
    gc["o"] = float(params.get("old_pct") or 91.8)
    gc["o_step"] = float(params.get("old_step") or 0.8)
    gc["e"] = float(params.get("eden_pct") or 34.6)
    gc["e_step"] = float(params.get("eden_step") or 6.6)
    gc["fgc_interval_ms"] = int(params.get("fgc_interval_ms") or 1000)
    gc["ygc_interval_ms"] = int(params.get("ygc_interval_ms") or 1000)
    gc["fgc_count"] = int(params.get("fgc_count") or 37)
    gc["fgc_time"] = float(params.get("fgc_time") or 41.80)
    gc["gct_time"] = float(params.get("gct_time") or 134.20)
    gc["ygc_count"] = int(params.get("ygc_count") or 1842)
    gc["ygc_time"] = float(params.get("ygc_time") or 92.40)
    heap = jvm.setdefault("heap", {})
    heap["old_used_k"] = int(params.get("old_used_k") or 964662)
    heap["used_k"] = int(params.get("used_k") or 1080366)
    jvm["histogram"] = [
        {"class": str(params.get("leak_class")
                      or "com.ecommerce.order.OrderSnapshot"),
         "instances": int(params.get("leak_instances") or 1842196),
         "bytes": int(params.get("leak_bytes") or 987417056)},
        {"class": "com.ecommerce.order.OrderEntity",
         "instances": 12408, "bytes": 397056},
        {"class": "java.lang.String", "instances": 88213, "bytes": 5292780},
        {"class": "java.util.ArrayList", "instances": 3150, "bytes": 283500},
        {"class": "java.util.concurrent.ConcurrentHashMap$Node",
         "instances": 1204, "bytes": 96320},
    ]


@faults.register_injector("jvm_gc_frequent")
def _inject_gc(fault: Dict[str, Any], world: Dict[str, Any]) -> None:
    host, jvm = _prepare(world, fault)
    if not host:
        return
    params = fault.get("params") or {}
    _apply_gc_fault(jvm, params)
    _sync_process(world, host, jvm)


@faults.register("jvm_gc_frequent")
def _resolved_gc(world: Dict[str, Any]) -> Tuple[bool, str]:
    """GC 频繁解决了吗？

    判据有三条，缺一不可：
      1. 老年代回落到健康水位；
      2. Full GC 不再频繁发生（采样之间计数不涨）；
      3. 类直方图里那个压舱石的对象不在了。

    只看第 1 条会被"加大堆"骗过去——堆变大了，老年代百分比下来了，
    但那些对象一个都没释放，Full GC 照旧每秒一次。
    """
    jvm = _jvm_of(world)
    if not jvm:
        return False, "找不到故障对应的 JVM"
    gc = jvm.get("gc") or {}
    heap = jvm.get("heap") or {}
    old_cap = int(heap.get("old_capacity_k") or 1) or 1
    old_pct = int(heap.get("old_used_k") or 0) * 100.0 / old_cap
    if int(gc.get("fgc_interval_ms") or 0) > 0:
        return False, ("Full GC 仍在频繁发生（采样间隔内计数还在涨），"
                       "老年代占用 %.1f%%" % old_pct)
    if old_pct >= 70:
        return False, "老年代占用仍是 %.1f%%，Full GC 会持续发生" % old_pct
    histo = jvm.get("histogram") or []
    top = histo[0] if histo else {}
    if int(top.get("instances") or 0) > 100000:
        return False, ("类直方图第一名仍是 %s（%d 个实例），"
                       "说明对象还在被引用，没有被回收"
                       % (top.get("class", "?"), int(top.get("instances") or 0)))
    return True, "老年代占用 %.1f%%，Full GC 已停止，压舱石对象已释放" % old_pct


# --------------------------------------------------------------------------
# 故障类型：堆外内存泄漏
# --------------------------------------------------------------------------

def _apply_offheap_fault(jvm: Dict[str, Any], params: Dict[str, Any]) -> None:
    """堆外内存泄漏：堆很空，进程 RSS 却一直涨。

    两组工具读数必须一致：NMT 的 Java Heap committed = heap_info 的 total
    （2G）；NMT 的 Class committed = heap_info 的 Metaspace committed（1G，
    动态类加载不卸载）。直接内存走 ByteBuffer.allocateDirect（malloc），
    落在 NMT 的 Other 段，也被 BufferPoolMXBean / dashboard 统计到。
    进程是 OOMKilled 后重启的新实例，GC 计数从 0 起，不能带着旧进程的
    134s GC time / 37 次 FGC。

    直接内存能涨到 5.6G 的前提：MaxDirectMemorySize 未设置时默认约等于
    -Xmx（2g），标准 allocateDirect 到 2g 就会抛 OOM: Direct buffer memory。
    本场景启动参数显式设了 8g（比容器余量还大），JVM 的保险丝不会先熔断，
    泄漏一路把 cgroup 顶爆——先被容器杀，而不是先被 JVM 拒绝。
    NMT Thread 段与线程数对齐：128 线程 × 1M 栈 ≈ 128M committed，
    reserved 是栈预留加少量线程结构 malloc（136M），不是 1G。
    """
    native = jvm.setdefault("native", {})
    native["heap_reserved_mb"] = 2048
    native["heap_committed_mb"] = 2048
    native["direct_mb"] = int(params.get("direct_mb") or 5632)
    native["direct_count"] = int(params.get("direct_count") or 11264)
    native["other_mb"] = int(params.get("other_mb") or 5632)
    native["other_reserved_mb"] = int(params.get("other_reserved_mb") or 8192)
    native["class_mb"] = int(params.get("class_mb") or 1024)
    native["class_reserved_mb"] = 1088
    native["thread_mb"] = int(params.get("thread_mb") or 128)
    native["thread_reserved_mb"] = 136
    native["internal_mb"] = int(params.get("internal_mb") or 216)
    native["total_committed_mb"] = int(params.get("total_committed_mb") or 9156)
    native["total_reserved_mb"] = int(params.get("total_reserved_mb") or 11960)
    flags = jvm.setdefault("flags", {})
    flags["MaxDirectMemorySize"] = str(params.get("max_direct_memory_bytes")
                                       or 8589934592)
    heap = jvm.setdefault("heap", {})
    heap["used_k"] = int(params.get("used_k") or 427000)
    heap["metaspace_used_k"] = 1048576
    heap["metaspace_committed_k"] = 1048576
    heap["metaspace_reserved_k"] = 1114112
    gc = jvm.setdefault("gc", {})
    gc["fgc_count"] = 0
    gc["fgc_time"] = 0.0
    gc["ygc_count"] = 942
    gc["ygc_time"] = 11.30
    gc["gct_time"] = 11.30
    gc["fgc_interval_ms"] = 0
    jvm["memory_limit_mb"] = int(params.get("memory_limit_mb") or 8192)


@faults.register_injector("jvm_offheap_leak")
def _inject_offheap(fault: Dict[str, Any], world: Dict[str, Any]) -> None:
    host, jvm = _prepare(world, fault)
    if not host:
        return
    params = fault.get("params") or {}
    _apply_offheap_fault(jvm, params)
    jvm["uptime"] = "2 小时 38 分"
    _sync_process(world, host, jvm)


@faults.register("jvm_offheap_leak")
def _resolved_offheap(world: Dict[str, Any]) -> Tuple[bool, str]:
    """堆外内存泄漏解决了吗？

    判据：堆外（Direct/Other）占用的内存回落到正常水位。
    堆内水位不看——堆本来就是空的，看它没有意义。
    """
    jvm = _jvm_of(world)
    if not jvm:
        return False, "找不到故障对应的 JVM"
    native = jvm.get("native") or {}
    direct = int(native.get("direct_mb") or 0)
    limit = int(jvm.get("memory_limit_mb") or 8192)
    committed = int(native.get("total_committed_mb") or 0)
    if direct > 512:
        return False, ("堆外直接内存仍占用 %d MB（容器上限 %d MB），"
                       "还没有释放" % (direct, limit))
    if committed > limit * 0.5:
        return False, ("进程已提交内存 %d MB，超过容器上限 %d MB 的一半，"
                       "随时可能被 OOMKilled" % (committed, limit))
    return True, "堆外直接内存已回落到 %d MB，进程已提交内存 %d MB" % (direct, committed)


# --------------------------------------------------------------------------
# 故障类型：线程池打满
# --------------------------------------------------------------------------

def _apply_pool_fault(jvm: Dict[str, Any], params: Dict[str, Any]) -> None:
    """线程池被慢下游占满：新任务全在队列里排队。

    经典陷阱：阻塞式 socket 读在 jstack 里是 RUNNABLE（线程在内核里
    等数据，JVM 不把它标成 WAITING），栈顶是 socketRead0 而不是
    LockSupport.park。所以判据不是「WAITING 多」，而是「大量 RUNNABLE
    线程停在同一个下游调用帧上」。这些线程各自独立等下游，没有 monitor
    持有者，thread -b 找不到阻塞源（No most blocking thread found）。
    """
    stats = jvm.setdefault("thread_stats", {})
    stats["total"] = int(params.get("total_threads") or 512)
    stats["active"] = int(params.get("active_threads") or 200)
    stats["daemon"] = int(params.get("total_threads") or 512) - 4
    stats["busiest_thread"] = ""
    stats["busiest_blocked"] = 0
    pools = jvm.setdefault("pool", {})
    http = pools.setdefault("http", {})
    http["core"] = int(params.get("pool_core") or 200)
    http["max"] = int(params.get("pool_max") or 200)
    http["active"] = int(params.get("pool_active") or 200)
    http["queue"] = int(params.get("queue_length") or 4096)
    http["rejected"] = int(params.get("rejected") or 18432)
    jvm["http"] = {"status": 504, "rt_ms": int(params.get("rt_ms") or 60000)}
    waiting = []
    for i in range(7):
        waiting.append({
            "name": "http-nio-8080-exec-%d" % (131 + i),
            "id": 131 + i, "state": "RUNNABLE",
            "stack": [
                "java.net.SocketInputStream.socketRead0(Native Method)",
                "java.net.SocketInputStream.socketRead(SocketInputStream.java:115)",
                "java.net.SocketInputStream.read(SocketInputStream.java:170)",
                "com.ecommerce.order.http.InventoryClient.fetch(InventoryClient.java:88)",
                "com.ecommerce.order.OrderService.submit(OrderService.java:118)",
                "java.util.concurrent.ThreadPoolExecutor$Worker.run(ThreadPoolExecutor.java:624)",
                "java.lang.Thread.run(Thread.java:829)"]})
    jvm["threads"] = waiting + [
        {"name": "http-nio-8080-exec-1", "id": 71, "state": "RUNNABLE",
         "stack": ["com.ecommerce.order.OrderService.submit(OrderService.java:118)"]},
        {"name": "GC Thread#0", "id": 20, "state": "RUNNABLE",
         "stack": ["java.lang.Thread.run(Thread.java:829)"]},
    ]


@faults.register_injector("jvm_thread_pool_exhausted")
def _inject_pool(fault: Dict[str, Any], world: Dict[str, Any]) -> None:
    host, jvm = _prepare(world, fault)
    if not host:
        return
    params = fault.get("params") or {}
    _apply_pool_fault(jvm, params)
    jvm["cpu_pct"] = 18.0
    jvm["uptime"] = "7 小时 35 分"
    _sync_process(world, host, jvm)


@faults.register("jvm_thread_pool_exhausted")
def _resolved_pool(world: Dict[str, Any]) -> Tuple[bool, str]:
    """线程池打满解决了吗？

    判据：熔断打开（不再把线程耗在慢下游上）+ 活跃线程回落 + 队列清空。
    只看线程数回落不够——重启一下线程数也会掉，
    但慢下游还在，下一次高峰照样打满。
    """
    jvm = _jvm_of(world)
    if not jvm:
        return False, "找不到故障对应的 JVM"
    props = jvm.get("props") or {}
    breaker = str(props.get("order.inventory.circuit-breaker.enabled")
                  or "false").lower()
    stats = jvm.get("thread_stats") or {}
    pools = jvm.get("pool") or {}
    http = pools.get("http") or {}
    if breaker not in ("true", "1", "yes"):
        return False, ("熔断仍未打开，线程还会被慢下游占住"
                       "（当前活跃线程 %s，队列长度 %s）"
                       % (stats.get("active", "?"), http.get("queue", "?")))
    if int(stats.get("active") or 0) > 64:
        return False, "活跃线程数仍是 %d，没有回落" % int(stats.get("active") or 0)
    if int(http.get("queue") or 0) > 64:
        return False, "线程池队列里还堆着 %d 个任务" % int(http.get("queue") or 0)
    return True, "熔断已打开，活跃线程回落到 %d，队列已清空" % int(stats.get("active") or 0)


# --------------------------------------------------------------------------
# 故障类型：线程死锁
# --------------------------------------------------------------------------

def _apply_deadlock_fault(jvm: Dict[str, Any], params: Dict[str, Any]) -> None:
    """两个线程互相持有对方的锁。

    阻塞计数与 active 口径自洽：active 188 = 环上 2 个持有者 +
    被挡在锁外的 186 个请求。exec-7 持订单锁（下单流程先拿的那把），
    挡住 152 个后续下单；exec-8 持库存锁（取消流程先拿的那把），
    挡住 34 个后续取消。152 + 34 = 186。
    """
    order_no = str(params.get("order_no") or "O20261110009121")
    jvm["deadlock"] = {
        "count": 1,
        "threads": [
            {"name": "http-nio-8080-exec-7", "blocked": 152,
             "monitor": "0x00007f9c9a1b2c3", "object": "0x00000000e4a1b2c3",
             "class": "com.ecommerce.order.LockRegistry",
             "held_by": "http-nio-8080-exec-8"},
            {"name": "http-nio-8080-exec-8", "blocked": 34,
             "monitor": "0x00007f9c9a1b2c9", "object": "0x00000000e4a1b2c9",
             "class": "com.ecommerce.order.LockRegistry",
             "held_by": "http-nio-8080-exec-7"},
        ],
    }
    jvm["threads"] = [
        {"name": "http-nio-8080-exec-7", "id": 77, "state": "BLOCKED",
         "stack": [
             "com.ecommerce.order.LockRegistry.acquireOrder(LockRegistry.java:88)",
             "- waiting to lock <0x00000000e4a1b2c3> (a com.ecommerce.order.LockRegistry)",
             "- locked <0x00000000e4a1b2c9> (a com.ecommerce.order.LockRegistry)",
             "com.ecommerce.order.OrderService.submit(OrderService.java:118)",
             "java.util.concurrent.ThreadPoolExecutor.runWorker(ThreadPoolExecutor.java:1114)",
             "java.util.concurrent.ThreadPoolExecutor$Worker.run(ThreadPoolExecutor.java:628)",
             "java.lang.Thread.run(Thread.java:829)"]},
        {"name": "http-nio-8080-exec-8", "id": 78, "state": "BLOCKED",
         "stack": [
             "com.ecommerce.order.LockRegistry.acquireStock(LockRegistry.java:104)",
             "- waiting to lock <0x00000000e4a1b2c9> (a com.ecommerce.order.LockRegistry)",
             "- locked <0x00000000e4a1b2c3> (a com.ecommerce.order.LockRegistry)",
             "com.ecommerce.order.OrderService.cancel(OrderService.java:162)",
             "java.util.concurrent.ThreadPoolExecutor.runWorker(ThreadPoolExecutor.java:1114)",
             "java.util.concurrent.ThreadPoolExecutor$Worker.run(ThreadPoolExecutor.java:628)",
             "java.lang.Thread.run(Thread.java:829)"]},
        {"name": "http-nio-8080-exec-1", "id": 71, "state": "WAITING",
         "stack": [
             "jdk.internal.misc.Unsafe.park(Native Method)",
             "java.util.concurrent.locks.LockSupport.park(LockSupport.java:194)",
             "java.util.concurrent.LinkedBlockingQueue.take(LinkedBlockingQueue.java:442)",
             "java.util.concurrent.ThreadPoolExecutor.getTask(ThreadPoolExecutor.java:1053)",
             "java.util.concurrent.ThreadPoolExecutor.runWorker(ThreadPoolExecutor.java:1114)",
             "java.util.concurrent.ThreadPoolExecutor$Worker.run(ThreadPoolExecutor.java:628)",
             "java.lang.Thread.run(Thread.java:829)"]},
    ]
    stats = jvm.setdefault("thread_stats", {})
    stats["total"] = 512
    stats["active"] = 188
    stats["daemon"] = 508
    stats["busiest_thread"] = "http-nio-8080-exec-7"
    stats["busiest_blocked"] = 152
    jvm["http"] = {"status": 504, "rt_ms": 60000}
    jvm["order_no"] = order_no


@faults.register_injector("jvm_deadlock")
def _inject_deadlock(fault: Dict[str, Any], world: Dict[str, Any]) -> None:
    host, jvm = _prepare(world, fault)
    if not host:
        return
    params = fault.get("params") or {}
    _apply_deadlock_fault(jvm, params)
    jvm["cpu_pct"] = 6.0
    jvm["uptime"] = "5 天 3 小时 26 分"
    _sync_process(world, host, jvm)


@faults.register("jvm_deadlock")
def _resolved_deadlock(world: Dict[str, Any]) -> Tuple[bool, str]:
    """死锁解开了吗？

    monitor 死锁无法从外部解开（cancel 自己也要拿锁，会一起阻塞）。
    唯一能立刻解环的现场动作是重启/隔离实例——环随旧进程消失。
    判据：死锁环消失。根因（加锁顺序相反）仍在代码里，必须开跟进单
    统一锁序，否则下一笔同一订单的并发操作还会成环。
    """
    jvm = _jvm_of(world)
    if not jvm:
        return False, "找不到故障对应的 JVM"
    if jvm.get("deadlock"):
        return False, ("线程栈里仍然存在死锁环（两个线程互相等对方的锁）；"
                       "外部 cancel 解不了 monitor 死锁，需重启/隔离实例止血")
    return True, ("死锁环已随重启消失，接口恢复；加锁顺序缺陷仍在代码里，"
                  "跟进单统一锁序，并核对补偿旧进程丢失的在途订单")


# --------------------------------------------------------------------------
# 故障类型：连接池耗尽
# --------------------------------------------------------------------------

def _apply_conn_fault(jvm: Dict[str, Any], params: Dict[str, Any]) -> None:
    """连接池被占满：请求线程全在等连接，数据库却很空闲。

    等连接的线程是 TIMED_WAITING (parking) 不是 WAITING：
    ConcurrentBag.borrow 用 handoffQueue.poll(timeout, NANOSECONDS)
    限时等待（handoffQueue 是 SynchronousQueue），栈里是 parkNanos +
    SynchronousQueue.poll 帧，超时醒来抛 SQLTransientConnectionException。
    """
    pools = jvm.setdefault("pool", {})
    db = pools.setdefault("db", {})
    db["active"] = int(params.get("active") or 10)
    db["idle"] = 0
    db["pending"] = int(params.get("pending") or 187)
    db["max"] = int(params.get("max") or 10)
    db["db_used"] = int(params.get("db_used") or 48)
    db["db_max"] = int(params.get("db_max") or 500)
    db["instances"] = int(params.get("instances") or 4)
    stats = jvm.setdefault("thread_stats", {})
    stats["total"] = 512
    stats["active"] = 200
    stats["daemon"] = 508
    stats["busiest_thread"] = ""
    stats["busiest_blocked"] = 0
    waiting = []
    for i in range(5):
        waiting.append({
            "name": "http-nio-8080-exec-%d" % (88 + i),
            "id": 88 + i, "state": "TIMED_WAITING",
            "stack": [
                "jdk.internal.misc.Unsafe.park(Native Method)",
                "- parking to wait for <0x00000000e4a1b2c7> (a java.util.concurrent.SynchronousQueue$TransferStack)",
                "java.util.concurrent.locks.LockSupport.parkNanos(LockSupport.java:234)",
                "java.util.concurrent.SynchronousQueue$TransferStack.awaitFulfill(SynchronousQueue.java:462)",
                "java.util.concurrent.SynchronousQueue$TransferStack.transfer(SynchronousQueue.java:361)",
                "java.util.concurrent.SynchronousQueue.poll(SynchronousQueue.java:937)",
                "com.zaxxer.hikari.util.ConcurrentBag.borrow(ConcurrentBag.java:151)",
                "com.zaxxer.hikari.pool.HikariPool.getConnection(HikariPool.java:196)",
                "com.ecommerce.order.dao.OrderDao.select(OrderDao.java:41)",
                "com.ecommerce.order.OrderService.submit(OrderService.java:118)",
                "java.util.concurrent.ThreadPoolExecutor.runWorker(ThreadPoolExecutor.java:1114)",
                "java.util.concurrent.ThreadPoolExecutor$Worker.run(ThreadPoolExecutor.java:628)",
                "java.lang.Thread.run(Thread.java:829)"]})
    jvm["threads"] = waiting + [
        {"name": "GC Thread#0", "id": 20, "state": "RUNNABLE",
         "stack": ["java.lang.Thread.run(Thread.java:829)"]}]
    jvm["http"] = {"status": 504, "rt_ms": 30000}


@faults.register_injector("jvm_connection_pool")
def _inject_conn(fault: Dict[str, Any], world: Dict[str, Any]) -> None:
    host, jvm = _prepare(world, fault)
    if not host:
        return
    params = fault.get("params") or {}
    _apply_conn_fault(jvm, params)
    jvm["uptime"] = "5 小时 29 分"
    _sync_process(world, host, jvm)


@faults.register("jvm_connection_pool")
def _resolved_conn(world: Dict[str, Any]) -> Tuple[bool, str]:
    """连接池耗尽解决了吗？

    判据：池的容量与数据库承载匹配（不超）+ 不再有等待连接的线程。
    只把池调大到超过数据库 max_connections 不算修好——那是把错误往后推。
    """
    jvm = _jvm_of(world)
    if not jvm:
        return False, "找不到故障对应的 JVM"
    db = (jvm.get("pool") or {}).get("db") or {}
    if db.get("error"):
        return False, ("连接池配置超过数据库承载：%s" % db["error"])
    max_size = int(db.get("max") or 0)
    db_max = int(db.get("db_max") or 0)
    instances = int(db.get("instances") or 1)
    # 其余实例仍按原配置（健康快照里的池上限）计算，单实例改动不乘全集群
    healthy_db = (((jvm.get("healthy") or {}).get("pool") or {}).get("db") or {})
    others_max = int(healthy_db.get("max") or 0)
    other_services = max(int(db.get("db_used") or 0) - instances * others_max, 0)
    total = max_size + max(instances - 1, 0) * others_max + other_services
    if max_size and db_max and total > db_max:
        return False, ("本实例连接池 %d + 其余 %d 个实例各 %d + 其它服务 %d "
                       "= 总需求 %d 超过数据库 max_connections=%d，"
                       "调大只会让数据库直接拒绝连接"
                       % (max_size, instances - 1, others_max, other_services,
                          total, db_max))
    if int(db.get("pending") or 0) > 0:
        return False, "仍有 %d 个请求在等连接" % int(db.get("pending") or 0)
    return True, "连接池容量 %d 与数据库承载匹配，不再有请求排队等连接" % max_size


# --------------------------------------------------------------------------
# 故障类型：CPU 飙高
# --------------------------------------------------------------------------

def _apply_cpu_fault(jvm: Dict[str, Any], params: Dict[str, Any]) -> None:
    """CPU 被一个死循环/正则回溯吃满。

    口径自洽：6 个 RUNNABLE 重建线程 ≈ 6 个核 = 进程 %CPU 600（top 的
    进程列按单核 100% 计，6 核就是 600），占 8 核机器的 75%，所以整机
    %Cpu(s) 的 id ≈ 24%。进程 600% 与整机 75% 是同一件事的两个口径。
    火焰图：业务方法 SkuMatcher.match 的 inclusive（含子调用）很大，
    但 self（自身）≈0——真正烧 CPU 的是它调用的正则引擎内部帧
    Pattern$Loop.match（self 最高）。火焰图宽度是 inclusive，不是 self。
    """
    jvm["cpu_pct"] = float(params.get("cpu_pct") or 600.0)
    jvm["machine_cpu_pct"] = float(params.get("machine_cpu_pct") or 75.0)
    jvm["profiler_frames"] = [
        {"method": "com.ecommerce.order.sku.SkuIndexRebuilder.rebuild(SkuIndexRebuilder.java:133)",
         "incl_pct": 75.0, "self_pct": 0.6},
        {"method": "com.ecommerce.order.sku.SkuMatcher.match(SkuMatcher.java:88)",
         "incl_pct": 74.2, "self_pct": 0.4},
        {"method": "java.util.regex.Pattern$Loop.match(Pattern.java:4893)",
         "incl_pct": 68.9, "self_pct": 52.3},
        {"method": "java.util.regex.Pattern$GroupCurly.match(Pattern.java:4712)",
         "incl_pct": 12.4, "self_pct": 9.4},
        {"method": "java.util.regex.Pattern$Curly.match(Pattern.java:4666)",
         "incl_pct": 4.1, "self_pct": 3.2},
        {"method": "com.ecommerce.order.sku.SkuMatcher.isPromotion(SkuMatcher.java:57)",
         "incl_pct": 0.9, "self_pct": 0.7},
    ]
    jvm["profiler"] = {"running": False,
                       "frames": copy.deepcopy(jvm["profiler_frames"])}
    hot = []
    for i in range(6):
        hot.append({
            "name": "sku-index-rebuild-%d" % (i + 1),
            "id": 300 + i, "state": "RUNNABLE",
            "stack": [
                "java.util.regex.Pattern$Loop.match(Pattern.java:4893)",
                "com.ecommerce.order.sku.SkuMatcher.match(SkuMatcher.java:88)",
                "com.ecommerce.order.sku.SkuIndexRebuilder.rebuild(SkuIndexRebuilder.java:133)"]})
    jvm["threads"] = hot + [
        {"name": "http-nio-8080-exec-1", "id": 71, "state": "RUNNABLE",
         "stack": ["com.ecommerce.order.OrderService.submit(OrderService.java:118)"]},
        {"name": "GC Thread#0", "id": 20, "state": "RUNNABLE",
         "stack": ["java.lang.Thread.run(Thread.java:829)"]}]
    stats = jvm.setdefault("thread_stats", {})
    stats["total"] = 128
    stats["active"] = 8
    stats["daemon"] = 124
    stats["busiest_thread"] = ""
    stats["busiest_blocked"] = 0
    jvm["http"] = {"status": 200, "rt_ms": 900}


@faults.register_injector("jvm_cpu_hot")
def _inject_cpu(fault: Dict[str, Any], world: Dict[str, Any]) -> None:
    host, jvm = _prepare(world, fault)
    if not host:
        return
    params = fault.get("params") or {}
    _apply_cpu_fault(jvm, params)
    jvm["uptime"] = "2 天 6 小时 27 分"
    host["cpu_used_pct"] = int(jvm.get("machine_cpu_pct") or 75)
    host["load"] = [7.8, 8.1, 7.9]
    _sync_process(world, host, jvm)


@faults.register("jvm_cpu_hot")
def _resolved_cpu(world: Dict[str, Any]) -> Tuple[bool, str]:
    """CPU 飙高解决了吗？

    判据：吃 CPU 的那个任务被关掉了（配置生效）+ CPU 回落 + 火焰图里
    不再是那个热点方法。只重启不够——重建任务会再跑一遍。
    """
    jvm = _jvm_of(world)
    if not jvm:
        return False, "找不到故障对应的 JVM"
    props = jvm.get("props") or {}
    enabled = str(props.get("order.sku.rebuild.enabled") or "true").lower()
    if enabled in ("true", "1", "yes"):
        return False, "SKU 索引重建任务还在跑，CPU 仍会被它吃满"
    cpu = float(jvm.get("cpu_pct") or 0)
    if cpu > 40:
        return False, "CPU 仍然是 %.1f%%，热点没有消除" % cpu
    frames = jvm.get("profiler_frames") or []
    for item in frames:
        if "SkuMatcher.match" in str(item.get("method", "")):
            return False, "火焰图里 SkuMatcher.match 仍然占 %.1f%%" % float(
                item.get("self_pct") or 0)
    return True, "重建任务已停用，CPU 回落到 %.1f%%，热点方法已消失" % cpu


# --------------------------------------------------------------------------
# 故障类型：慢接口劣化
# --------------------------------------------------------------------------

def _apply_slow_fault(jvm: Dict[str, Any], params: Dict[str, Any]) -> None:
    """指标全绿，只有分段耗时能看出问题。

    count=3 的口径是「最多调用 3 次」（首次 + 2 次重试），不是「重试 3 次」。
    触发重试的不是失败/超时（错误率 0%、296ms<1000ms 超时），而是
    order.cache.retry.on-slow-ms=200 的「慢触发串行重试」：单次超过
    200ms 就串行再发一次（前一次返回后才发下一次，耗时是各次之和；
    不是 hedging——hedging 是延迟后并行发备份请求取最先返回，
    总耗时约等于单次调用）。296ms×3 次调用 + 6ms 数据库 = 894ms。
    """
    jvm["trace"] = [
        {"depth": 1, "text": "com.ecommerce.order.OrderService.submit(OrderService.java:118)",
         "ms": 894},
        {"depth": 2, "text": "com.ecommerce.order.cache.CacheClient.get(CacheClient.java:64)",
         "ms": 296},
        {"depth": 2, "text": "com.ecommerce.order.cache.CacheClient.get(CacheClient.java:64) "
                             "  (第 2 次调用，重试 1)", "ms": 296},
        {"depth": 2, "text": "com.ecommerce.order.cache.CacheClient.get(CacheClient.java:64) "
                             "  (第 3 次调用，重试 2)", "ms": 296},
        {"depth": 2, "text": "com.ecommerce.order.dao.OrderDao.select(OrderDao.java:41)",
         "ms": 6},
    ]
    jvm["trace_total_ms"] = int(params.get("rt_ms") or 894)
    jvm["http"] = {"status": 200, "rt_ms": int(params.get("rt_ms") or 894)}


@faults.register_injector("jvm_slow_api")
def _inject_slow(fault: Dict[str, Any], world: Dict[str, Any]) -> None:
    host, jvm = _prepare(world, fault)
    if not host:
        return
    params = fault.get("params") or {}
    _apply_slow_fault(jvm, params)
    jvm["uptime"] = "6 小时 41 分"
    _sync_process(world, host, jvm)


@faults.register("jvm_slow_api")
def _resolved_slow(world: Dict[str, Any]) -> Tuple[bool, str]:
    """慢接口劣化解决了吗？

    判据：重试被关掉（放大器没了）+ 分段耗时里不再有三次同样的下游调用。
    """
    jvm = _jvm_of(world)
    if not jvm:
        return False, "找不到故障对应的 JVM"
    props = jvm.get("props") or {}
    retry = str(props.get("order.cache.retry.enabled") or "true").lower()
    if retry in ("true", "1", "yes"):
        return False, "重试仍然开着，下游的慢会被重试放大"
    total = int(jvm.get("trace_total_ms") or 0)
    if total > 400:
        return False, "接口总耗时仍是 %d ms，没有回落" % total
    calls = 0
    for span in jvm.get("trace") or []:
        if "CacheClient.get" in str(span.get("text", "")):
            calls += 1
    if calls > 1:
        return False, "分段耗时里还有 %d 次缓存调用，重试没有真正关掉" % calls
    return True, "重试已关闭，接口总耗时回落到 %d ms" % total


# --------------------------------------------------------------------------
# 公共：取目标 JVM
# --------------------------------------------------------------------------

def _jvm_of(world: Dict[str, Any]) -> Dict[str, Any]:
    hosts = world.get("hosts", {})
    target = str((world.get("fault") or {}).get("target") or "")
    host = hosts.get(target) or (list(hosts.values())[0] if hosts else {})
    jvm = host.get("jvm") or {}
    if jvm:
        _maybe_recur(world, jvm)
    return jvm
