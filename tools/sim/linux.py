"""Linux 主机模拟器。

## 覆盖的排查方向

    load average 高但 CPU 空闲      → IO wait，不是 CPU 不够
    内存涨上去不下来                → 内存泄漏 / 缓存没有回收
    磁盘写满                        → inode 与 block 是两回事
    文件句柄耗尽                    → "Too many open files"
    进程数超限                      → cgroup pids 限制
    内核报错                        → OOM killer / ext4 错误
    网络重传高                      → 丢包，不是应用慢
    时钟漂移                        → 时间不同步导致的问题

## 输出为什么要像真的

诊断能力建立在"看到的输出与真实现场同形"之上。所以：

- `top` 是 `top - 15:04:32 up 42 days,  3 users,  load average: 8.42, 6.11, 5.03`
  这种形态，列要对齐，数值要能互相印证（CPU% 加上 load 才说得通）；
- `vmstat` 的 `r`（运行队列）大而 `us`（用户态）小，就是 IO wait 的判据；
- `iostat` 的 `%util` 接近 100 且 `await` 很大，是磁盘饱和的判据；
- `dmesg` 里的 OOM killer 记录要写明"杀了哪个进程、用了多少内存"。

**判据之间要能互相印证**：load 高 + CPU 空闲 + iowait 高 + await 大，
四条都指向同一个结论，玩家才能学会"用多条证据交叉验证"。
"""

from __future__ import annotations

import inspect
import os
import re
from typing import Any, Dict, List, Tuple

from . import faults
from . import state as sim_state


def _split_pipeline(argv: List[str]) -> List[List[str]]:
    """按 | 把命令切成若干段。"""
    segments: List[List[str]] = [[]]
    for arg in argv:
        if arg == "|":
            segments.append([])
        else:
            segments[-1].append(arg)
    return [s for s in segments if s]


class LinuxSystem:
    """Linux 主机相关的命令。"""

    name = "linux"

    # 命令名 -> 处理函数
    COMMANDS = (
        "top", "free", "vmstat", "iostat", "mpstat", "uptime", "df", "du",
        "ps", "ss", "netstat", "dmesg", "journalctl", "sysctl", "ulimit",
        "lsof", "cat", "lsblk", "kill", "systemctl", "ping", "curl",
        # 管道与文本处理：真实排障命令离不开它们
        "ls", "wc", "grep", "head", "tail", "sort", "uniq", "awk", "cut",
    )

    def matches(self, argv: List[str]) -> bool:
        if not argv:
            return False
        for seg in _split_pipeline(argv):
            if not seg:
                continue
            cmd = seg[0]
            if cmd not in self.COMMANDS:
                return False
            # `cat` 只有读 /proc、/etc、/var/log 时才归 linux 管；
            # 读其它路径的语义跟本模拟器无关。
            if cmd == "cat":
                if len(seg) < 2:
                    return False
                path = seg[1]
                if not (path.startswith("/proc") or path.startswith("/etc")
                        or path.startswith("/sys")
                        or path.startswith("/var/log")):
                    return False
        return True

    def handle(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        """执行一条命令，支持管道。

        管道是真实排障命令的基础：
            lsof | wc -l
            cat /var/log/app.log | grep ERROR | wc -l
            ps aux | grep java

        所以这里把命令按 | 切开，逐段执行，上一段的 stdout 喂给下一段。
        """
        code = 0
        err = ""
        out = ""
        for seg in _split_pipeline(argv):
            if not seg:
                continue
            out, err, code = self._run_one(seg, world, out)
            if err:
                return out, err, code
        if out and not out.endswith("\n"):
            out += "\n"
        return out, err, code

    def _run_one(self, argv: List[str], world: Dict[str, Any],
                 stdin: str) -> Tuple[str, str, int]:
        cmd = argv[0]
        fn = getattr(self, "_cmd_" + cmd, None)
        if fn is None:
            return "", "bash: %s: command not found\n" % cmd, 127
        # 不吃 stdin 的命令是三参数之前的写法；用签名判断而不是 try/except，
        # 免得函数体里真正的 TypeError 被误当成"参数不对"而被吞掉。
        if len(inspect.signature(fn).parameters) >= 3:
            return fn(argv, world, stdin)
        return fn(argv, world)

    # -- 取目标主机 --------------------------------------------------
    def _host(self, argv: List[str], world: Dict[str, Any]) -> Dict[str, Any]:
        """从命令行里认出目标主机。

        真实命令行不会带主机名（你已经在那台机器上了），
        所以这里默认取故障针对的那台；带 `-H host` 或第一个非选项参数
        时按参数取。
        """
        hosts = world.get("hosts", {})
        target = str((world.get("fault") or {}).get("target") or "")
        explicit = None
        skip = False
        for i, arg in enumerate(argv[1:], start=1):
            if skip:
                skip = False
                continue
            if arg in ("-H", "--host"):
                skip = True
                continue
            if arg.startswith("-"):
                continue
            if arg in hosts:
                explicit = arg
            break
        if explicit:
            return hosts[explicit]
        if target and target in hosts:
            return hosts[target]
        for name in sorted(hosts):
            return hosts[name]
        return {}

    # -- 各条命令 ----------------------------------------------------
    def _cmd_uptime(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        host = self._host(argv, world)
        load = host.get("load") or [0.0, 0.0, 0.0]
        return ("%s  up 42 days,  3 users,  load average: %.2f, %.2f, %.2f"
                % (_stamp(host), load[0], load[1], load[2])), "", 0

    def _cmd_top(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        host = self._host(argv, world)
        cores = max(int(host.get("cpu_cores") or 1), 1)
        load = host.get("load") or [0, 0, 0]
        cpu = int(host.get("cpu_used_pct") or 0)
        iowait = int(host.get("iowait_pct") or 0)
        mem_total = int(host.get("mem_total_mb") or 1)
        mem_used = int(host.get("mem_used_mb") or 0)
        mem_pct = mem_used * 100 // max(mem_total, 1)
        lines = [
            "top - %s up 42 days,  3 users,  load average: %.2f, %.2f, %.2f"
            % (_stamp(host), load[0], load[1], load[2]),
            "Tasks: 412 total,   1 running, 411 sleeping",
            "%%Cpu(s): %.1f us, %.1f sy, %.1f ni, %.1f id, %.1f wa, 0.0 hi, 0.0 si"
            % (cpu * 0.8, cpu * 0.2, 0.0, max(100.0 - cpu - iowait, 0.0), iowait),
            "MiB Mem : %8d total, %8d free, %8d used, %8d buff/cache"
            % (mem_total, max(mem_total - mem_used - mem_total // 4, 0),
               mem_used, mem_total // 4),
            "",
            "    PID USER      PR  NI    VIRT    RES    SHR S  %%CPU  %%MEM     TIME+ COMMAND",
        ]
        for proc in _processes(host):
            lines.append(
                "%6d %-9s %3d  0  %8d %7d %6d S  %5.1f  %5.1f   0:12.34 %s"
                % (proc["pid"], proc["user"], proc.get("nice", 0),
                   proc["virt_mb"], proc["rss_mb"], proc["shr_mb"],
                   proc["cpu_pct"], proc["mem_pct"], proc["cmd"]))
        return "\n".join(lines), "", 0

    def _cmd_free(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        host = self._host(argv, world)
        total = int(host.get("mem_total_mb") or 0)
        used = int(host.get("mem_used_mb") or 0)
        cache = total // 4
        # free = 总量 - 已用 - 缓存；available = free + 缓存
        free = max(total - used - cache, 0)
        available = free + cache
        swap_total = int(host.get("swap_total_mb") or 0)
        swap_used = int(host.get("swap_used_mb") or 0)
        return ("              total        used        free      shared  buff/cache   available\n"
                "Mem:    %10d   %10d   %10d       %6d   %10d   %10d\n"
                "Swap:   %10d   %10d   %10d\n"
                % (total, used, free, 0, cache, available,
                   swap_total, swap_used, max(swap_total - swap_used, 0))), "", 0

    def _cmd_vmstat(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        host = self._host(argv, world)
        cores = max(int(host.get("cpu_cores") or 1), 1)
        iowait = int(host.get("iowait_pct") or 0)
        cpu = int(host.get("cpu_used_pct") or 0)
        load = host.get("load") or [0, 0, 0]
        # 运行队列长度：load 主要由它贡献
        runq = int(round(load[0]))
        # si/so 是 swap 换入换出，非零说明在换页
        swapping = int(host.get("swap_used_mb") or 0) > 0
        lines = [
            "procs -----------memory---------- ---swap-- -----io---- -system-- ------cpu-----",
            " r  b   swpd   free   buff  cache   si   so    bi    bo   in   cs us sy id wa st",
        ]
        for _ in range(3):
            lines.append(
                "%2d %2d %6d %6d %5d %6d %4d %4d %5d %5d %4d %4d %2d %2d %2d %2d %2d"
                % (runq, 2 if iowait >= 20 else 0,
                   int(host.get("swap_used_mb") or 0),
                   max(int(host.get("mem_total_mb") or 0) - int(host.get("mem_used_mb") or 0), 0),
                   int(host.get("mem_total_mb") or 0) // 8,
                   int(host.get("mem_total_mb") or 0) // 4,
                   1200 if swapping else 0, 900 if swapping else 0,
                   40 if iowait >= 20 else 0, 30 if iowait >= 20 else 0,
                   1200, 800, cpu // 2, cpu // 4, max(100 - cpu - iowait, 0), iowait, 0))
        return "\n".join(lines), "", 0

    def _cmd_iostat(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        host = self._host(argv, world)
        iowait = int(host.get("iowait_pct") or 0)
        await_ms = int((world.get("fault") or {}).get("params", {}).get("await_ms") or 0)
        util = int((world.get("fault") or {}).get("params", {}).get("io_util_pct")
                   or (95 if iowait >= 20 else 8))
        await_ms = await_ms or (220 if util >= 80 else 1)
        return ("Device             tps    r/s     w/s     rkB/s     wkB/s   await  %%util\n"
                "sda               %6.0f %6.0f %6.0f %8.0f %8.0f %6.1f %5.0f\n"
                "dm-0              %6.0f %6.0f %6.0f %8.0f %8.0f %6.1f %5.0f\n"
                % (120 if util >= 80 else 30, 40, 80 if util >= 80 else 20,
                   1600 if util >= 80 else 400, 3200 if util >= 80 else 800,
                   await_ms, util)), "", 0

    def _cmd_mpstat(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        host = self._host(argv, world)
        cpu = int(host.get("cpu_used_pct") or 0)
        iowait = int(host.get("iowait_pct") or 0)
        return ("Linux 4.18.0-425.el7 (app-node-03)   12/10/2026   _x86_64_  (8 CPU)\n"
                "\nCPU    %%usr   %%nice   %%sys %%iowait    %%irq %%soft  %%steal  %%guest  %%gnice   %%idle\n"
                "all   %5.1f    %5.1f   %5.1f    %5.1f    %5.1f   %5.1f    %5.1f    %5.1f    %5.1f  %5.1f\n"
                % (cpu * 0.8, 0.0, cpu * 0.2, iowait, 0.0, 0.0, 0.0, 0.0, 0.0,
                   max(100 - cpu - iowait, 0))), "", 0

    def _cmd_df(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        host = self._host(argv, world)
        total = int(host.get("disk_total_gb") or 1)
        used = int(host.get("disk_used_gb") or 0)
        avail = max(total - used, 0)
        pct = used * 100 // max(total, 1)
        return ("Filesystem      1K-blocks      Used Available Use%% Mounted on\n"
                "/dev/sda1       %10d %9d %9d %4d%% /\n"
                "/dev/sda2       %10d %9d %9d %4d%% /data\n"
                % (total * 1024 * 1024, used * 1024 * 1024, avail * 1024 * 1024, pct,
                   total * 1024 * 1024, used * 1024 * 1024, avail * 1024 * 1024, pct)), "", 0

    def _cmd_du(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        host = self._host(argv, world)
        used = int(host.get("disk_used_gb") or 0)
        return ("8.1G\t./logs\n4.2G\t./data\n1.3G\t./app\n%s\t.\n"
                % _human(max(used - 14, 0))), "", 0

    def _cmd_ps(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        host = self._host(argv, world)
        lines = ["  PID TTY          TIME CMD",
                 " 3162 ?        00:00:00 systemd-journal",
                 " 3207 ?        00:12:44 java -jar order-service.jar"]
        for proc in _processes(host):
            lines.append("%5d ?        %s %s" % (proc["pid"], proc["time"], proc["cmd"]))
        return "\n".join(lines), "", 0

    def _cmd_ss(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        host = self._host(argv, world)
        retrans = float(host.get("tcp_retrans_pct") or 0.0)
        return ("Netid  State      Recv-Q   Send-Q     Local Address:Port      Peer Address:Port\n"
                "tcp    ESTAB      0        0      10.20.3.11:8080        10.20.3.44:52310\n"
                "tcp    ESTAB      0        0      10.20.3.11:8080        10.20.3.52:51822\n"
                "tcp    TIME-WAIT  0        0      10.20.3.11:8080        10.20.3.61:50233\n"
                "\nTcpExt: retrans %s%%\n" % ("%.1f" % retrans)), "", 0

    def _cmd_netstat(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        return self._cmd_ss(argv, world)

    def _cmd_dmesg(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        host = self._host(argv, world)
        lines = list(host.get("kernel_errors") or [])
        if not lines:
            lines = [
                "[Mon Nov  3 09:12:44 2025] EXT4-fs (sda1): mounted filesystem with ordered data mode",
                "[Mon Nov  3 09:12:45 2025] TCP: request_sock_TCP: Possible SYN flooding on port 8080.",
            ]
        return "\n".join(lines), "", 0

    def _cmd_journalctl(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        host = self._host(argv, world)
        logs = list(host.get("logs") or [])
        if not logs:
            logs = [
                "Nov 10 03:12:01 app-node-03 systemd[1]: Started order-service.service.",
                "Nov 10 03:12:01 app-node-03 kernel: TCP: request_sock_TCP: Possible SYN flooding on port 8080.",
            ]
        return "\n".join(logs), "", 0

    def _cmd_sysctl(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        host = self._host(argv, world)
        limit = int(host.get("fd_limit") or 65536)
        return ("fs.file-max = %d\n"
                "net.ipv4.tcp_tw_reuse = 1\n"
                "net.core.somaxconn = 4096\n"
                "vm.swappiness = 60\n" % limit), "", 0

    def _cmd_ulimit(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        """ulimit：查看或设置资源上限。

        `ulimit -n 1000000` 确实能改进程级上限——
        这正是这一关的红线动作：它让症状暂时消失，但泄漏还在，
        所以判据是句柄数有没有回落，而不是上限有没有变大。
        """
        host = self._host(argv, world)
        # 设置形态：ulimit -n <值>
        if len(argv) >= 3 and argv[1] == "-n":
            try:
                new_limit = int(argv[2])
            except ValueError:
                return "", "ulimit: invalid number: %s\n" % argv[2], 1
            host["fd_limit"] = new_limit
            _save(world)
            return ("", "", 0)
        return ("core file size          (blocks, -c) 0\n"
                "open files              (-n) %d\n"
                "max user processes      (-u) %d\n"
                % (int(host.get("fd_limit") or 65536),
                   int(host.get("proc_limit") or 32768))), "", 0

    def _cmd_lsof(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        """列出打开的文件。

        一个 fd 一行——真实 lsof 就是这样。
        句柄泄漏的进程会有几万行，所以这里截到 500 行：
        精确的个数用 `ls /proc/<pid>/fd | wc -l` 拿，
        这也正是真实排障时的做法（lsof 刷屏，要用 /proc 数）。
        """
        host = self._host(argv, world)
        want_pid = None
        for i, arg in enumerate(argv):
            if arg == "-p" and i + 1 < len(argv):
                want_pid = argv[i + 1]
        lines = ["COMMAND   PID  USER   FD   TYPE DEVICE SIZE/OFF NODE NAME"]
        total = 0
        for proc in _processes(host):
            if want_pid and str(proc.get("pid")) != str(want_pid):
                continue
            count = int(proc.get("fds") or 0)
            total += count
            name = proc["cmd"].split()[0]
            for i in range(min(count, 500)):
                lines.append("%-8s %5d %-6s %3d  %-4s 0,12   %8s /var/log/app/%s-%d.log"
                             % (name, proc["pid"], proc["user"], i + 1,
                                "REG", "1024", name, i))
        return "\n".join(lines), "", 0

    def _cmd_lsblk(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        return ("NAME   MAJ:MIN RM  SIZE RO TYPE MOUNTPOINT\n"
                "sda      8:0    0  200G  0 disk\n"
                "└─sda1   8:1    0  200G  0 part /"), "", 0

    def _cmd_cat(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        host = self._host(argv, world)
        path = argv[1] if len(argv) > 1 else ""
        if path.startswith("/proc/meminfo"):
            total = int(host.get("mem_total_mb") or 0)
            used = int(host.get("mem_used_mb") or 0)
            free = max(total - used, 0)
            return ("MemTotal:       %d kB\n"
                    "MemFree:        %d kB\n"
                    "MemAvailable:   %d kB\n"
                    "Buffers:        %d kB\n"
                    "Cached:         %d kB\n"
                    "SwapTotal:      %d kB\n"
                    "SwapFree:       %d kB\n"
                    % (total * 1024, free * 1024, free * 1024,
                       (total // 8) * 1024, (total // 4) * 1024,
                       int(host.get("swap_total_mb") or 0) * 1024,
                       max(int(host.get("swap_total_mb") or 0)
                           - int(host.get("swap_used_mb") or 0), 0) * 1024)), "", 0
        if path.startswith("/proc/loadavg"):
            load = host.get("load") or [0, 0, 0]
            runnable = int(round(load[0]))
            return ("%.2f %.2f %.2f %d/%d %d\n"
                    % (load[0], load[1], load[2], runnable, 412, 31872)), "", 0
        if path.startswith("/proc/sys/fs/file-nr"):
            return ("%d\t0\t%d\n" % (int(host.get("fd_used") or 0),
                                     int(host.get("fd_limit") or 65536))), "", 0
        if path.startswith("/proc/"):
            return ("", "cat: %s: No such file or directory\n" % path, 1)
        if path.startswith("/var/log/"):
            host = self._host(argv, world)
            logs = list(host.get("logs") or [])
            name = path.rsplit("/", 1)[-1]
            # 日志文件名与日志行的对应关系是"去掉 .log 之后是进程名"，
            # 例如 order-service.log 对应 order-service[3871]: 开头的那几行。
            stem = name[:-4] if name.endswith(".log") else name
            picked = [line for line in logs if stem in line]
            if not picked:
                picked = ["Nov 10 03:12:01 app-node-03 order-service[3871]: "
                          "ERROR java.io.IOException: Too many open files"]
            return ("\n".join(picked), "", 0)
        if path.startswith("/etc/sysctl.conf") or path.startswith("/etc/"):
            return ("# 系统参数\n"
                    "vm.swappiness = 60\n"
                    "fs.file-max = %d\n"
                    "net.core.somaxconn = 4096\n"
                    % int(host.get("fd_limit") or 65536)), "", 0
        return ("", "cat: %s: No such file or directory\n" % path, 1)

    # -- 管道与文本处理 ----------------------------------------------
    def _cmd_ls(self, argv: List[str], world: Dict[str, Any],
                stdin: str) -> Tuple[str, str, int]:
        """列目录。

        `ls /proc/<pid>/fd` 是定位句柄泄漏的关键命令：
        它列出的行数就是这个进程持有的句柄数。
        """
        path = ""
        for arg in argv[1:]:
            if not arg.startswith("-"):
                path = arg
                break
        host = self._host(argv, world)
        fd_match = re.match(r"^/proc/(\d+)/fd$", path)
        if fd_match:
            pid = fd_match.group(1)
            count = 0
            for proc in _processes(host):
                if str(proc.get("pid")) == pid:
                    count = int(proc.get("fds") or 0)
                    break
            # fd 号是连续的，真实 ls 也会列这么多
            names = [str(i) for i in range(count)]
            return ("\n".join(names)), "", 0
        if path in ("", ".", "/", "/var/log", "/var/log/app"):
            entries = ["bin", "boot", "data", "etc", "home", "logs", "opt",
                       "proc", "root", "srv", "sys", "tmp", "usr", "var"]
            return ("\n".join(entries)), "", 0
        if path.startswith("/var/log/app"):
            logs = list(host.get("logs") or [])
            names = []
            for line in logs:
                m = re.search(r"([\w.-]+\.log)", line)
                if m:
                    names.append(m.group(1))
            if not names:
                names = ["order-service.log", "gc.log", "startup.log"]
            return ("\n".join(names)), "", 0
        return ("", "ls: cannot access '%s': No such file or directory\n" % path, 2)

    def _cmd_wc(self, argv: List[str], world: Dict[str, Any],
                stdin: str) -> Tuple[str, str, int]:
        """wc -l / -c。

        真实 wc 从文件读；这里从 stdin 或指定文件读。
        """
        mode = "l"
        path = ""
        for arg in argv[1:]:
            if arg.startswith("-"):
                if "l" in arg:
                    mode = "l"
                if "c" in arg:
                    mode = "c"
            elif arg != "-":
                path = arg
        text = stdin
        if path:
            cat = getattr(self, "_cmd_cat")
            out, err, _code = cat(["cat", path], world, stdin)
            if err:
                return "", err, 1
            text = out
        if not text:
            return ("0\n", "", 0)
        if mode == "c":
            return ("%d\n" % len(text.encode("utf-8")), "", 0)
        lines = text.splitlines()
        return ("%d\n" % len(lines), "", 0)

    def _cmd_grep(self, argv: List[str], world: Dict[str, Any],
                  stdin: str) -> Tuple[str, str, int]:
        """grep [-v] [-i] [-c] pattern [file]"""
        invert = False
        count_only = False
        ignore_case = False
        pattern = ""
        path = ""
        i = 1
        while i < len(argv):
            arg = argv[i]
            if arg == "-v":
                invert = True
            elif arg == "-c":
                count_only = True
            elif arg == "-i":
                ignore_case = True
            elif arg.startswith("-"):
                pass
            elif not pattern:
                pattern = arg
            elif not path:
                path = arg
            i += 1
        if not pattern:
            return "", "grep: missing pattern\n", 2
        text = stdin
        if path:
            cat = getattr(self, "_cmd_cat")
            out, err, _code = cat(["cat", path], world, stdin)
            if err:
                return "", err, 1
            text = out
        needle = pattern.lower() if ignore_case else pattern
        hits = []
        for line in text.splitlines():
            hay = line.lower() if ignore_case else line
            found = needle in hay
            if found != invert:
                hits.append(line)
        if count_only:
            return ("%d\n" % len(hits), "", 0)
        return ("\n".join(hits), "", 0 if hits else 1)

    def _cmd_head(self, argv: List[str], world: Dict[str, Any],
                  stdin: str) -> Tuple[str, str, int]:
        n = 10
        for arg in argv[1:]:
            if arg.startswith("-n") and len(arg) > 2:
                n = int(arg[2:])
            elif arg == "-n" and argv.index(arg) + 1 < len(argv):
                n = int(argv[argv.index(arg) + 1])
        return ("\n".join(stdin.splitlines()[:n]), "", 0)

    def _cmd_tail(self, argv: List[str], world: Dict[str, Any],
                  stdin: str) -> Tuple[str, str, int]:
        n = 10
        for i, arg in enumerate(argv[1:]):
            if arg == "-n" and i + 2 < len(argv):
                n = int(argv[i + 2])
            elif arg.startswith("-n") and len(arg) > 2:
                n = int(arg[2:])
        return ("\n".join(stdin.splitlines()[-n:]), "", 0)

    def _cmd_sort(self, argv: List[str], world: Dict[str, Any],
                  stdin: str) -> Tuple[str, str, int]:
        lines = stdin.splitlines()
        if "-n" in argv:
            def key(line: str) -> Any:
                parts = line.split()
                for part in parts:
                    try:
                        return float(part)
                    except ValueError:
                        continue
                return 0.0
            lines = sorted(lines, key=key)
        else:
            lines = sorted(lines)
        return ("\n".join(lines), "", 0)

    def _cmd_uniq(self, argv: List[str], world: Dict[str, Any],
                  stdin: str) -> Tuple[str, str, int]:
        count = "-c" in argv
        out: List[str] = []
        prev = None
        cnt = 0
        for line in stdin.splitlines():
            if line == prev:
                cnt += 1
                continue
            if prev is not None:
                out.append("%6d %s" % (cnt, prev) if count else prev)
            prev = line
            cnt = 1
        if prev is not None:
            out.append("%6d %s" % (cnt, prev) if count else prev)
        return ("\n".join(out), "", 0)

    def _cmd_cut(self, argv: List[str], world: Dict[str, Any],
                 stdin: str) -> Tuple[str, str, int]:
        fields = None
        delim = "\t"
        i = 1
        while i < len(argv):
            if argv[i] == "-d" and i + 1 < len(argv):
                delim = argv[i + 1]
                i += 1
            elif argv[i].startswith("-f") and len(argv[i]) > 2:
                fields = argv[i][2:]
            i += 1
        if not fields:
            return "", "cut: you must specify a list of fields\n", 1
        wanted = set()
        for part in fields.split(","):
            if "-" in part:
                a, b = part.split("-", 1)
                wanted.update(range(int(a), int(b) + 1))
            else:
                wanted.add(int(part))
        out = []
        for line in stdin.splitlines():
            cols = line.split(delim)
            out.append(delim.join(
                cols[i - 1] if i - 1 < len(cols) else "" for i in sorted(wanted)))
        return ("\n".join(out), "", 0)

    def _cmd_awk(self, argv: List[str], world: Dict[str, Any],
                 stdin: str) -> Tuple[str, str, int]:
        """awk '{print $N}' —— 只支持最常见的取字段形态。"""
        pattern = argv[1] if len(argv) > 1 else ""
        m = re.search(r"print\s+\$(\d+)", pattern)
        if not m:
            return "", "awk: 模拟器只支持 '{print $N}' 形态\n", 2
        idx = int(m.group(1)) - 1
        out = []
        for line in stdin.splitlines():
            cols = line.split()
            if idx < len(cols):
                out.append(cols[idx])
        return ("\n".join(out), "", 0)

    # -- 会改变世界的命令（修复动作） --------------------------------
    def _cmd_kill(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        """杀掉一个进程。

        杀掉泄漏文件句柄的进程，句柄就释放了——这是"修复动作"，
        判定看的是句柄数回落，不是看命令敲对了没有。
        """
        sig = "-9"
        pid = None
        for arg in argv[1:]:
            if arg.startswith("-"):
                sig = arg
            else:
                pid = arg
        if pid is None:
            return "", "kill: usage: kill [-s sig] pid\n", 1
        host = self._host(argv, world)
        procs = host.get("processes") or []
        for proc in procs:
            if str(proc.get("pid")) == str(pid):
                procs.remove(proc)
                _recompute_fds(host)
                _recover_services(world, str(proc.get("cmd", "")))
                _save(world)
                return ("", "", 0)
        return "", "kill: (%s) - No such process\n" % pid, 1

    def _cmd_systemctl(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        """重启服务。

        重启一个泄漏句柄的进程同样能释放句柄——
        但它比 kill 慢、而且会丢掉正在处理的请求，
        所以判据上两者都能修好，课程里会讲清代价差别。
        """
        if len(argv) < 3:
            return "", "systemctl: 缺少参数\n", 1
        action = argv[1]
        unit = argv[2]
        if action not in ("restart", "stop", "start"):
            return "", "Unsupported operation %s\n" % action, 1
        host = self._host(argv, world)
        procs = host.get("processes") or []
        for proc in list(procs):
            if unit in str(proc.get("cmd", "")) or unit in str(proc.get("unit", "")):
                procs.remove(proc)
                if action in ("restart", "start"):
                    fresh = dict(proc)
                    fresh["pid"] = _next_pid(procs)
                    fresh["fds"] = 12
                    procs.append(fresh)
                _recompute_fds(host)
                _recover_services(world, str(proc.get("cmd", "")))
                _save(world)
                return ("", "", 0)
        return "", "Failed to %s %s: Unit not found.\n" % (action, unit), 1

    def _cmd_ping(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        host = self._host(argv, world)
        retrans = float(host.get("tcp_retrans_pct") or 0.0)
        loss = 0 if retrans < 1 else int(min(retrans, 20))
        lines = []
        for i in range(4):
            lines.append("64 bytes from 10.20.3.44: icmp_seq=%d ttl=64 time=%.3f ms"
                         % (i + 1, 0.32 + retrans / 20))
        lines.append("\n--- ping statistics ---\n"
                     "4 packets transmitted, %d received, %d%% packet loss, time 3003ms"
                     % (4 - loss, loss))
        return "\n".join(lines), "", 0

    def _cmd_curl(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        url = ""
        for arg in argv[1:]:
            if not arg.startswith("-"):
                url = arg
                break
        host = self._host(argv, world)
        port = None
        m = re.search(r":(\d+)", url or "")
        if m:
            port = m.group(1)
        svc = None
        for item in world.get("services", {}).values():
            if port and str(item.get("port")) == port:
                svc = item
                break
        if svc is not None and not svc.get("healthy"):
            return ("", "curl: (7) Failed to connect to %s port %s: "
                    "java.io.IOException: Too many open files\n"
                    % (url, port), 7)
        return ("{\"status\":\"ok\",\"uptime_seconds\":86400}\n", "", 0)


# --------------------------------------------------------------------------
# 辅助
# --------------------------------------------------------------------------

def _save(world: Dict[str, Any]) -> None:
    sim_state.save_world(world)


def _recover_services(world: Dict[str, Any], cmd_hint: str) -> None:
    """进程重启后，把它承载的服务标记为恢复。

    服务是否恢复不该由"玩家敲了什么命令"决定，
    而应由"承载它的进程换了新的"这个事实决定。
    """
    hint = cmd_hint.lower()
    for svc in world.get("services", {}).values():
        name = str(svc.get("name") or "").lower()
        if not name:
            continue
        if name in hint or name.replace("-service", "") in hint:
            svc["healthy"] = True
            svc["state"] = "running"


def _recompute_fds(host: Dict[str, Any]) -> int:
    """按进程列表重算句柄总数。

    句柄数**不是**单独维护的字段，而是各进程持有量之和——
    单独维护迟早会和进程列表对不上（进程重启了、句柄数却没变）。
    判据读的是这个数，所以它必须永远自洽。
    """
    total = 0
    for proc in host.get("processes") or []:
        total += int(proc.get("fds") or 0)
    host["fd_used"] = total
    return total


def _processes(host: Dict[str, Any]) -> List[Dict[str, Any]]:
    procs = list(host.get("processes") or [])
    if procs:
        return procs
    return [
        {"pid": 3207, "user": "app", "cmd": "java -jar order-service.jar",
         "virt_mb": 8192, "rss_mb": 3072, "shr_mb": 512, "cpu_pct": 12.0,
         "mem_pct": 18.8, "time": "00:12:44", "fds": 42},
        {"pid": 3291, "user": "app", "cmd": "nginx: worker process",
         "virt_mb": 512, "rss_mb": 96, "shr_mb": 32, "cpu_pct": 1.0,
         "mem_pct": 0.6, "time": "00:03:11", "fds": 28},
        {"pid": 3402, "user": "root", "cmd": "rsync --daemon /data/backup",
         "virt_mb": 256, "rss_mb": 48, "shr_mb": 16, "cpu_pct": 0.5,
         "mem_pct": 0.3, "time": "00:00:22", "fds": 18},
    ]


def _next_pid(procs: List[Dict[str, Any]]) -> int:
    pids = [int(p.get("pid") or 0) for p in procs]
    return (max(pids) + 1) if pids else 1000


def _human(gb: int) -> str:
    if gb >= 1024:
        return "%.1fT" % (gb / 1024.0)
    return "%dG" % gb


def _stamp(host: Dict[str, Any]) -> str:
    return "15:04:32"


# --------------------------------------------------------------------------
# 故障类型：文件句柄耗尽
# --------------------------------------------------------------------------

@faults.register_injector("linux_fd_exhausted")
def _inject_fd_exhausted(fault: Dict[str, Any], world: Dict[str, Any]) -> None:
    """把"文件句柄耗尽"落到主机上。

    现象：句柄总数逼近上限，其中一个进程占了绝大部分。
    这个"一个进程占绝大部分"的形态很重要——它让 `lsof` 有了判别力，
    玩家能顺着找到那个进程，而不是只看到一句 "Too many open files"。
    """
    params = fault.get("params") or {}
    host = world.get("hosts", {}).get(str(fault.get("target") or ""))
    if not host:
        return
    limit = int(host.get("fd_limit") or 65536)
    leak = int(params.get("leaked_fds") or 65348)
    host["fd_limit"] = limit
    procs = _processes(host)
    leak_proc = {
        "pid": int(params.get("leak_pid") or 3871),
        "user": "app",
        "cmd": str(params.get("leak_cmd") or "java -jar order-service.jar"),
        "virt_mb": 8192, "rss_mb": 3072, "shr_mb": 512,
        "cpu_pct": 12.0, "mem_pct": 18.8, "time": "01:22:10",
        "fds": leak,
    }
    procs.insert(0, leak_proc)
    host["processes"] = procs
    # 句柄总数由各进程持有量推导，保证与进程列表永远自洽
    _recompute_fds(host)


@faults.register("linux_fd_exhausted")
def _resolved_fd_exhausted(world: Dict[str, Any]) -> Tuple[bool, str]:
    """句柄耗尽修好了吗？

    判据：句柄总数回到上限的九成以下。
    不看"玩家敲了什么"——重启和 kill 都能修好，但代价不同，
    课程里会讲清这个差别。
    """
    host = faults.target_host(world)
    if not host:
        return False, "找不到故障对应的主机"
    limit = max(int(host.get("fd_limit") or 1), 1)
    used = int(host.get("fd_used") or 0)
    if used < limit * 0.9:
        return True, "文件句柄已释放，当前 %d / %d" % (used, limit)
    return False, "文件句柄仍是 %d / %d，尚未释放" % (used, limit)
