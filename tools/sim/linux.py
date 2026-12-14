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

## 主机与系统幕（L21-L26）用到的命令

    iotop          谁在读写盘（load 高但 CPU 空闲时，top 看不出来）
    df -i          inode 水位（区分 block 满与 inode 满）
    du -sh <目录>  谁吃了这个目录的空间
    rm / truncate  删文件、截断日志，把空间还给正确的挂载点
    nproc          CPU 核数
    date / chronyc 时钟漂移：偏差大小与同步状态是两回事
    sed -i         改启动脚本里写死的 ulimit
    systemctl status  看某个 unit 是不是还活着

这批命令背后的世界模型多了一块"文件树"：每台机器可以声明若干挂载点，
每个挂载点带自己的 block 水位、inode 水位与文件清单。
这样"删错挂载点上的文件"才是能被真实复现的错误操作。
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
        # 主机与系统幕（L21-L26）用到的命令
        "nproc", "iotop", "date", "chronyc", "sed", "rm", "truncate",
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
            # `cat` 只有读 /proc、/etc、/sys、/var/log、/opt、/data 时才归 linux 管；
            # 读其它路径的语义跟本模拟器无关。
            if cmd == "cat":
                if len(seg) < 2:
                    return False
                path = seg[1]
                if not (path.startswith("/proc") or path.startswith("/etc")
                        or path.startswith("/sys")
                        or path.startswith("/var/log")
                        or path.startswith("/opt")
                        or path.startswith("/data")):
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
        mem_total, mem_used, mem_free, mem_cache, _avail = _mem_view(host)
        tasks = int(host.get("proc_count") or 412)
        # running 数从主机状态推导，不再硬编码 1：
        # 优先读 tasks_running 字段；否则数 JVM 线程快照里的 RUNNABLE
        # （L53 的 6 个热线程 + 采样线程与 jstack 输出同口径）；
        # 没有 JVM 状态时回落到 1，保持既有基线行为。
        running = host.get("tasks_running")
        if running is None:
            jvm_threads = (host.get("jvm") or {}).get("threads") or []
            runnable = sum(1 for t in jvm_threads
                           if str(t.get("state")) == "RUNNABLE")
            running = runnable if runnable > 0 else 1
        running = max(int(running), 0)
        lines = [
            "top - %s up 42 days,  3 users,  load average: %.2f, %.2f, %.2f"
            % (_stamp(host), load[0], load[1], load[2]),
            "Tasks: %d total,   %d running, %d sleeping"
            % (tasks, running, max(tasks - running, 0)),
            "%%Cpu(s): %.1f us, %.1f sy, %.1f ni, %.1f id, %.1f wa, 0.0 hi, 0.0 si"
            % (cpu * 0.8, cpu * 0.2, 0.0, max(100.0 - cpu - iowait, 0.0), iowait),
            "MiB Mem : %8d total, %8d free, %8d used, %8d buff/cache"
            % (mem_total, mem_free, mem_used, mem_cache),
            "",
            "    PID USER      PR  NI    VIRT    RES    SHR S  %CPU  %MEM     TIME+ COMMAND",
        ]
        for proc in _processes(host):
            lines.append(
                "%6d %-9s %3d  0  %8d %7d %6d S  %5.1f  %5.1f %9s %s"
                % (proc["pid"], proc["user"], proc.get("nice", 0),
                   proc["virt_mb"], proc["rss_mb"], proc["shr_mb"],
                   proc["cpu_pct"], proc["mem_pct"],
                   _top_time(proc.get("time")), proc["cmd"]))
        return "\n".join(lines), "", 0

    def _cmd_free(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        host = self._host(argv, world)
        total, used, free, cache, available = _mem_view(host)
        swap_total = int(host.get("swap_total_mb") or 0)
        swap_used = int(host.get("swap_used_mb") or 0)
        return ("              total        used        free      shared  buff/cache   available\n"
                "Mem:    %10d   %10d   %10d       %6d   %10d   %10d\n"
                "Swap:   %10d   %10d   %10d\n"
                % (total, used, free, 0, cache, available,
                   swap_total, swap_used, max(swap_total - swap_used, 0))), "", 0

    def _cmd_vmstat(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        host = self._host(argv, world)
        iowait = int(host.get("iowait_pct") or 0)
        cpu = int(host.get("cpu_used_pct") or 0)
        load = host.get("load") or [0, 0, 0]
        # 运行队列长度：load 主要由它贡献
        runq = int(round(load[0]))
        # si/so 是 swap 换入换出，非零说明在换页
        swapping = int(host.get("swap_used_mb") or 0) > 0
        # CPU 各列与 top/mpstat 同源：us=cpu*0.8、sy=cpu*0.2（vmstat 按
        # 整数渲染，四舍五入后 us+sy 仍等于 cpu），id+wa 补足 100，
        # 五列之和恒为 100，三个工具讲的是同一台机器的同一份 CPU 账。
        us = int(round(cpu * 0.8))
        sy = cpu - us
        idle = max(100 - cpu - iowait, 0)
        # 内存列与 free -m 同源（_mem_view）：free 是扣掉 buff/cache 的
        # 真实空闲，buff+cache 等于 free 的 buff/cache 列，两处读数互证。
        _total, _used, mem_free, mem_cache, _avail = _mem_view(host)
        buff = mem_cache // 4
        cache = mem_cache - buff
        # vmstat [interval [count]]：count 缺省 1（单次快照），
        # `vmstat 1 2` 输出 2 报，与真实 vmstat 的采样语义一致。
        nums = [int(a) for a in argv[1:] if a.isdigit()]
        count = nums[1] if len(nums) > 1 else 1
        count = max(1, min(count, 10))
        lines = [
            "procs -----------memory---------- ---swap-- -----io---- -system-- ------cpu-----",
            " r  b   swpd   free   buff  cache   si   so    bi    bo   in   cs us sy id wa st",
        ]
        for _ in range(count):
            lines.append(
                "%2d %2d %6d %6d %5d %6d %4d %4d %5d %5d %4d %4d %2d %2d %2d %2d %2d"
                % (runq, 2 if iowait >= 20 else 0,
                   int(host.get("swap_used_mb") or 0),
                   mem_free, buff, cache,
                   1200 if swapping else 0, 900 if swapping else 0,
                   40 if iowait >= 20 else 0, 30 if iowait >= 20 else 0,
                   1200, 800, us, sy, idle, iowait, 0))
        return "\n".join(lines), "", 0

    def _cmd_iostat(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        host = self._host(argv, world)
        iowait = int(host.get("iowait_pct") or 0)
        params = (world.get("fault") or {}).get("params", {})
        # 优先读主机自身的字段：注入器写进 host，故障处置也改 host，
        # 这样"现场"只有一个来源，不会出现参数与现象对不上的情况。
        util = int(host.get("io_util_pct") or params.get("io_util_pct")
                   or (95 if iowait >= 20 else 8))
        await_ms = int(host.get("io_await_ms") or params.get("await_ms")
                       or (220 if util >= 80 else 1))
        # 饱和时的写入速率从注入的 writer_rate 推导：iostat 的 wkB/s 与
        # iotop 的 DISK WRITE 讲的是同一股写入，两个读数必须互相印证
        # （38.9 MB/s = 38.9*1024 kB/s ≈ 39834 wkB/s），不能各写各的。
        writer_rate = float(host.get("io_writer_rate_mb") or 0.0)
        if util >= 80 and writer_rate > 0:
            ws = 1200.0
            rs = 40.0
            row = (rs + ws, rs, ws, 1600, writer_rate * 1024.0,
                   await_ms, util)
        elif util >= 80:
            row = (120, 40, 80, 1600, 3200, await_ms, util)
        else:
            row = (60, 40, 20, 400, 800, await_ms, util)
        return ("Device             tps    r/s     w/s     rkB/s     wkB/s   await  %%util\n"
                "sda               %6.0f %6.0f %6.0f %8.0f %8.0f %6.1f %5.0f\n"
                "dm-0              %6.0f %6.0f %6.0f %8.0f %8.0f %6.1f %5.0f\n"
                % (row + row)), "", 0

    def _cmd_mpstat(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        host = self._host(argv, world)
        cpu = int(host.get("cpu_used_pct") or 0)
        iowait = int(host.get("iowait_pct") or 0)
        cores = max(int(host.get("cpu_cores") or 1), 1)
        # 内核版本跟着主机的 OS 走：CentOS 7.9 是 3.10 系，Rocky 9.4 是 5.14 系。
        kernel = _KERNEL_BY_OS.get(str(host.get("os") or ""),
                                   "3.10.0-1160.el7.x86_64")
        return ("Linux %s (%s)   %s   _x86_64_  (%d CPU)\n"
                "\nCPU    %%usr   %%nice   %%sys %%iowait    %%irq %%soft  %%steal  %%guest  %%gnice   %%idle\n"
                "all   %5.1f    %5.1f   %5.1f    %5.1f    %5.1f   %5.1f    %5.1f    %5.1f    %5.1f  %5.1f\n"
                % (kernel, host.get("name") or "app-node-03", _mpstat_date(host), cores,
                   cpu * 0.8, 0.0, cpu * 0.2, iowait, 0.0, 0.0, 0.0, 0.0, 0.0,
                   max(100 - cpu - iowait, 0))), "", 0

    def _cmd_df(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        host = self._host(argv, world)
        inodes = "-i" in argv
        mounts = _mounts(host)
        if inodes:
            lines = ["Filesystem       Inodes    IUsed     IFree IUse% Mounted on"]
            for mnt in mounts:
                itotal = int(mnt.get("inode_total")
                             or max(int(mnt.get("total_gb") or 1) * 65536, 1))
                iused = int(mnt.get("inode_used") or 0)
                ifree = max(itotal - iused, 0)
                lines.append("%-14s %8d %7d %9d %5d%% %s"
                             % (mnt["device"], itotal, iused, ifree,
                                iused * 100 // max(itotal, 1), mnt["mount"]))
            return "\n".join(lines), "", 0
        if "-h" in argv:
            # df -h：人类可读单位（G），与 du -sh 的口径一致；
            # 不带 -h 时保持 1K-blocks 原样。
            lines = ["Filesystem      Size  Used Avail Use% Mounted on"]
            for mnt in mounts:
                total = max(int(mnt.get("total_gb") or 1), 1)
                used = int(mnt.get("used_gb") or 0)
                lines.append("%-14s %5s %5s %5s %4d%% %s"
                             % (mnt["device"], _human_gb(total), _human_gb(used),
                                _human_gb(max(total - used, 0)),
                                used * 100 // total, mnt["mount"]))
            return "\n".join(lines), "", 0
        lines = ["Filesystem      1K-blocks      Used Available Use% Mounted on"]
        for mnt in mounts:
            total = max(int(mnt.get("total_gb") or 1), 1)
            used = int(mnt.get("used_gb") or 0)
            lines.append("%-14s %10d %9d %9d %4d%% %s"
                         % (mnt["device"], total * 1024 * 1024, used * 1024 * 1024,
                            max(total - used, 0) * 1024 * 1024,
                            used * 100 // total, mnt["mount"]))
        return "\n".join(lines), "", 0

    def _cmd_du(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        """du -sh <目录>：看空间到底被谁吃了。

        路径展开成"前缀匹配"：du -sh /data/logs 会把 /data/logs 下面所有条目
        加起来，和真实 du 一样。
        """
        host = self._host(argv, world)
        want = ""
        for arg in argv[1:]:
            if arg.startswith("-"):
                continue
            want = arg.rstrip("/")
            break
        if not want:
            want = "."
        entries = _file_tree(host)
        if not entries:
            used = int(host.get("disk_used_gb") or 0)
            return ("8.1G\t./logs\n4.2G\t./data\n1.3G\t./app\n%s\t.\n"
                    % _human(max(used - 14, 0))), "", 0
        picked = [(path, size) for path, size in entries.items()
                  if _path_match(path, want)]
        if not picked:
            return ("0\t%s\n" % want), "", 0
        if want.endswith("*"):
            # 真实 shell 先展开 glob：du -sh /data/* 逐子目录出行
            prefix = want[:-1]
            children: Dict[str, float] = {}
            for path, size in picked:
                rest = path[len(prefix):]
                top = rest.split("/")[0]
                children[top] = children.get(top, 0.0) + float(size)
            return "".join("%s\t%s%s\n" % (_human_gb(v), prefix, k)
                           for k, v in sorted(children.items())), "", 0
        total = sum(float(size) for _path, size in picked)
        return ("%s\t%s\n" % (_human_gb(total), want)), "", 0

    def _cmd_ps(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        host = self._host(argv, world)
        # 进程表只列主机声明的进程：写死一行 order-service 会在
        # 泄漏进程（另一个 pid）之外凭空多出第二个同名进程。
        lines = ["  PID TTY          TIME CMD",
                 " 3162 ?        00:00:00 systemd-journal"]
        for proc in _processes(host):
            lines.append("%5d ?        %s %s" % (proc["pid"], proc["time"], proc["cmd"]))
        return "\n".join(lines), "", 0

    def _cmd_ss(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        host = self._host(argv, world)
        retrans = float(host.get("tcp_retrans_pct") or 0.0)
        if any(a.startswith("-") and "l" in a.lstrip("-") for a in argv[1:]):
            # ss -lntp：只看 LISTEN，来源是该主机上存活的服务端口；
            # -p 时带进程列 users:(("java",pid=...))，监听者按服务名
            # 与进程命令行对上，指认的是环境里真实声明的进程。
            show_proc = any(a.startswith("-") and "p" in a.lstrip("-")
                            for a in argv[1:])
            header = ("Netid  State      Recv-Q   Send-Q     Local Address:Port"
                      "      Peer Address:Port")
            if show_proc:
                header += "      Process"
            lines = [header]
            for name, svc in sorted((world.get("services") or {}).items()):
                if svc.get("host") != host.get("name") or not svc.get("port"):
                    continue
                if not svc.get("healthy", True):
                    continue
                line = ("tcp    LISTEN     0        128        0.0.0.0:%-5d"
                        "      0.0.0.0:*" % int(svc["port"]))
                if show_proc:
                    line += self._listen_proc_col(host, str(name))
                lines.append(line)
            if len(lines) == 1:
                line = ("tcp    LISTEN     0        128        0.0.0.0:8080"
                        "       0.0.0.0:*")
                if show_proc:
                    line += self._listen_proc_col(host, "")
                lines.append(line)
            return "\n".join(lines) + "\n", "", 0
        return ("Netid  State      Recv-Q   Send-Q     Local Address:Port      Peer Address:Port\n"
                "tcp    ESTAB      0        0      10.20.3.11:8080        10.20.3.44:52310\n"
                "tcp    ESTAB      0        0      10.20.3.11:8080        10.20.3.52:51822\n"
                "tcp    TIME-WAIT  0        0      10.20.3.11:8080        10.20.3.61:50233\n"
                "\nTcpExt: retrans %s%%\n" % ("%.1f" % retrans)), "", 0

    def _listen_proc_col(self, host: Dict[str, Any], svc_name: str) -> str:
        """ss -p 的进程列：把监听端口归属到主机上真实声明的进程。

        匹配口径：服务名（或去掉 -service/-api 后缀的词干）出现在进程
        命令行里；对不上时回落到主机上的第一个进程。comm 取命令行
        第一个词（nginx: master process → nginx），与真实 ss 一致。
        """
        procs = _processes(host)
        if not procs:
            return ""
        picked = None
        stem = svc_name.replace("-service", "").replace("-api", "")
        for proc in procs:
            cmd = str(proc.get("cmd") or "")
            if svc_name and (svc_name in cmd or (stem and stem in cmd)):
                picked = proc
                break
        if picked is None:
            picked = procs[0]
        comm = str(picked.get("cmd") or "java").split()[0].rstrip(":")
        return '    users:(("%s",pid=%s,fd=12))' % (comm, picked.get("pid"))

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
        """sysctl [-w] key[=value]

        系统级参数（fs.file-max、vm.swappiness……）与进程级的 ulimit 是两套东西。
        调大 fs.file-max 对"某个进程撞上自己的 ulimit"完全无效——
        这层区分是句柄类故障里最容易搞错的地方。
        """
        host = self._host(argv, world)
        params = host.setdefault("sysctl", {})
        defaults = {
            "fs.file-max": int(host.get("fd_max") or host.get("fd_limit") or 65536),
            "net.ipv4.tcp_tw_reuse": 1,
            "net.core.somaxconn": 4096,
            "vm.swappiness": 60,
        }
        args = [a for a in argv[1:] if not a.startswith("-")]
        if "-w" in argv or any(a.startswith("-w") and len(a) > 2 for a in argv[1:]):
            if not args or "=" not in args[0]:
                return "", "sysctl: expected key=value\n", 1
            key, _, value = args[0].partition("=")
            try:
                params[key] = int(value)
            except ValueError:
                params[key] = value
            _save(world)
            return ("%s = %s\n" % (key, params[key]), "", 0)
        if not args or "-a" in argv:
            merged = dict(defaults)
            merged.update(params)
            return ("\n".join("%s = %s" % (k, merged[k]) for k in sorted(merged))
                    + "\n", "", 0)
        out = []
        for key in args:
            if key in params:
                out.append("%s = %s" % (key, params[key]))
            elif key in defaults:
                out.append("%s = %s" % (key, defaults[key]))
            else:
                return "", "sysctl: cannot stat /proc/sys/%s\n" % key.replace(".", "/"), 1
        return ("\n".join(out) + "\n", "", 0)

    def _cmd_ulimit(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        """ulimit：查看或设置**当前 shell** 的资源上限。

        真实语义：
        - `ulimit -n` 查询输出一个数字——软上限；`ulimit -Hn` 才是硬上限。
        - `ulimit -n N`（不带 -S/-H）同时设置软上限与硬上限；
          `ulimit -Sn N` 只设软上限，且不能超过硬上限。
        - shell 的 ulimit 只影响本 shell 与它的子进程，**不改变已在运行的
          服务进程**——目标进程实际继承到的上限要看 /proc/<pid>/limits。

        `ulimit -n 1000000` 确实能改 shell 的上限——这正是句柄泄漏关的
        红线动作：它让症状暂时消失（对之后新起的进程），但泄漏还在，
        所以判据是句柄数有没有回落，而不是上限有没有变大。
        """
        host = self._host(argv, world)
        soft = int(host.get("shell_fd_limit", host.get("fd_limit") or 65536))
        hard = int(host.get("shell_fd_hard", soft))
        proc_soft = int(host.get("shell_proc_limit", host.get("proc_limit") or 32768))
        # 设置形态：ulimit [-S|-H] -n/-u <值>
        if len(argv) >= 3 and argv[1] in ("-n", "-u", "-Sn", "-Hn", "-Su", "-Hu"):
            try:
                new_limit = int(argv[2])
            except ValueError:
                return "", "ulimit: invalid number: %s\n" % argv[2], 1
            flag = argv[1]
            if flag in ("-n", "-Sn", "-Hn"):
                if flag == "-Sn" and new_limit > hard:
                    return ("", "ulimit: open files: cannot modify limit: "
                            "Operation not permitted\n", 1)
                if flag == "-Hn":
                    host["shell_fd_hard"] = new_limit
                    host["shell_fd_limit"] = min(soft, new_limit)
                else:
                    # 不带 -S/-H 时 bash 同时设置软上限与硬上限
                    host["shell_fd_limit"] = new_limit
                    host["shell_fd_hard"] = new_limit
            else:
                host["shell_proc_limit"] = new_limit
            _save(world)
            return ("", "", 0)
        # 查询形态：单个选项输出一个数字（软上限），-H 输出硬上限
        if len(argv) == 2 and argv[1] in ("-n", "-Sn"):
            return ("%d\n" % soft), "", 0
        if len(argv) == 2 and argv[1] == "-Hn":
            return ("%d\n" % hard), "", 0
        if len(argv) == 2 and argv[1] in ("-u", "-Su"):
            return ("%d\n" % proc_soft), "", 0
        if len(argv) == 2 and argv[1] == "-Hu":
            return ("%d\n" % int(host.get("shell_proc_hard", proc_soft))), "", 0
        return ("core file size          (blocks, -c) 0\n"
                "open files              (-n) %d\n"
                "max user processes      (-u) %d\n"
                % (soft, proc_soft)), "", 0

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
                    % (load[0], load[1], load[2], runnable,
                       int(host.get("proc_count") or 412), 31872)), "", 0
        if path.startswith("/proc/sys/fs/file-nr"):
            # 三个数字：已分配的 fd 数、空闲 fd 数、系统级上限（fs.file-max）。
            # 第一个远小于第三个 → 系统没满，是某个进程撞上了自己的 ulimit。
            return ("%d\t0\t%d\n" % (int(host.get("fd_used") or 0),
                                     int(host.get("fd_max")
                                         or host.get("fd_limit") or 65536))), "", 0
        m = re.match(r"^/proc/(\d+)/(status|limits)$", path)
        if m:
            pid, what = m.group(1), m.group(2)
            proc = _find_proc(host, pid)
            if not proc:
                return ("", "cat: %s: No such file or directory\n" % path, 1)
            if what == "status":
                return ("Name:\t%s\n"
                        "State:\tS (sleeping)\n"
                        "Tgid:\t%d\n"
                        "Pid:\t%d\n"
                        "Threads:\t%d\n"
                        "FDSize:\t%d\n"
                        "VmPeak:\t%10d kB\n"
                        "VmSize:\t%10d kB\n"
                        "VmRSS:\t%10d kB\n"
                        "VmData:\t%10d kB\n"
                        % (proc["cmd"].split()[0], proc["pid"], proc["pid"],
                           int(proc.get("threads") or 1), int(proc.get("fd_size") or 64),
                           int(proc.get("virt_mb") or 0) * 1024,
                           int(proc.get("virt_mb") or 0) * 1024,
                           int(proc.get("rss_mb") or 0) * 1024,
                           int(proc.get("rss_mb") or 0) * 1024)), "", 0
            # /proc/<pid>/limits 是目标进程**实际继承到**的上限，
            # 与当前 shell 的 ulimit 是两回事：进程声明了 fd_soft/fd_hard
            # 就用进程自己的，否则回落到主机的服务上限。
            fd_soft = int(proc.get("fd_soft", host.get("fd_limit") or 65536))
            fd_hard = int(proc.get("fd_hard", fd_soft))
            return ("Limit                     Soft Limit           Hard Limit           Units\n"
                    "Max open files            %-20d %-20d files\n"
                    "Max processes             %-20d %-20d processes\n"
                    "Max locked memory         %-20d %-20d bytes\n"
                    % (fd_soft, fd_hard,
                       int(host.get("proc_limit") or 32768),
                       int(host.get("proc_limit") or 32768),
                       8388608, 8388608)), "", 0
        if path.startswith("/sys/fs/cgroup"):
            cgroup = host.get("cgroup") or {}
            cg_path = str(host.get("cgroup_path")
                          or "/sys/fs/cgroup/system.slice").rstrip("/")
            p = path.rstrip("/")
            if p == "/sys/fs/cgroup":
                return ("", "cat: %s: Is a directory\n" % path, 1)
            # cgroup v2 的根组没有资源控制文件：pids.max/pids.current
            # 只存在于子组。配额写在哪个子组，就从哪个子组的路径读。
            if p.startswith(cg_path + "/"):
                name = p[len(cg_path) + 1:]
                if name in cgroup:
                    return ("%s\n" % cgroup[name], "", 0)
            return ("", "cat: %s: No such file or directory\n" % path, 1)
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
        text_files = host.get("text_files") or {}
        if path in text_files:
            return (str(text_files[path]), "", 0)
        if path.startswith("/etc/sysctl.conf") or path.startswith("/etc/"):
            return ("# 系统参数\n"
                    "vm.swappiness = 60\n"
                    "fs.file-max = %d\n"
                    "net.core.somaxconn = 4096\n"
                    % int(host.get("fd_max") or host.get("fd_limit") or 65536)), "", 0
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

    # -- 主机与系统幕（L21-L26）用的命令 ----------------------------
    def _cmd_nproc(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        host = self._host(argv, world)
        return ("%d\n" % max(int(host.get("cpu_cores") or 1), 1), "", 0)

    def _cmd_iotop(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        """iotop -b -n 1：谁在写盘。

        load 高的时候，光看 top 看不出是谁在写——top 只显示 CPU。
        iotop 显示每个进程的读写速率，是"load 高但 CPU 空闲"这一类
        故障唯一能直接指认凶手的命令。
        """
        host = self._host(argv, world)
        writer = str(host.get("io_writer_pid") or "")
        rows = []
        total_write = 0.0
        for proc in _processes(host):
            pid = str(proc.get("pid"))
            if pid == writer:
                write = float(host.get("io_writer_rate_mb") or 38.9)
                ratio = 99.9
            else:
                write = round(float(proc.get("pid")) % 7 * 0.03, 2)
                ratio = 0.1
            total_write += write
            rows.append("%5s  %-8s %9s %10s %6.2f %% %6.1f %% %s"
                        % (pid, proc.get("user"), "0.00 B/s",
                           "%.2f M/s" % write, 0.0, ratio, proc.get("cmd")))
        lines = ["Total DISK READ: 0.00 B/s, Total DISK WRITE: %.2f M/s" % total_write,
                 "DISK READ>0.00 B/s, DISK WRITE>%.2f M/s, 21450/s, 3204/s" % total_write,
                 "  PID  USER      DISK READ  DISK WRITE  SWAPIN  IO>   COMMAND"]
        lines.extend(rows)
        return "\n".join(lines), "", 0

    def _cmd_date(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        """date：本机当前时间。

        时钟漂移这一类故障里，date 的输出本身不说明问题——
        它和别人的时间对不上才说明问题。所以判据是"与参考时间的偏差"，
        那个偏差由 chronyc tracking 报出来。
        """
        host = self._host(argv, world)
        return ("%s\n" % _clock_text(host), "", 0)

    def _cmd_chronyc(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        """chronyc tracking / sources / activity / makestep。

        真实工具事实：
        - chronyd 没在运行时，任何 chronyc 子命令都报
          "506 Cannot talk to daemon"（退出码 1），不会给出一半真一半假的读数。
        - tracking 的 Leap status 取值是 Normal / Insert second /
          Delete second / Not synchronised——没有 "Synchronised" 这个值。
        - activity 输出的是**时间源计数**（N sources online/offline…），
          不含 Leap status 字段。
        - System time 的精度是 9 位小数，方向分 fast / slow。
        """
        host = self._host(argv, world)
        args = [a for a in argv[1:] if not a.startswith("-")]
        action = args[0] if args else "tracking"
        if not host.get("chrony_running", True):
            return "506 Cannot talk to daemon\n", "", 1
        offset_ms = int(host.get("clock_offset_ms") or 0)
        synced = bool(host.get("chrony_synced"))
        if action == "makestep":
            # 手动把时钟按到参考时间上。
            # 注意：这一步只改"此刻的读数"，不恢复与时间源的同步，
            # 所以它不是修复，只是把症状按住。
            host["clock_offset_ms"] = 0
            _save(world)
            return ("200 OK\n", "", 0)
        if action == "sources":
            if synced:
                return ("MS Name/IP address         Stratum Poll Reach LastRx Last sample\n"
                        "===============================================================================\n"
                        "^* 10.20.0.10                   3   6   377    18   +123us[ +456us] +/-   12ms\n"
                        "^+ 10.20.0.11                   3   6   377    21   +204us[ +678us] +/-   18ms\n",
                        "", 0)
            return ("MS Name/IP address         Stratum Poll Reach LastRx Last sample\n"
                    "===============================================================================\n"
                    "^? 10.20.0.10                   0   6     0     -     0ns[   0ns] +/-    0ns\n"
                    "^? 10.20.0.11                   0   6     0     -     0ns[   0ns] +/-    0ns\n",
                    "", 0)
        if action == "activity":
            online, offline = (2, 0) if synced else (0, 2)
            return ("200 OK\n"
                    "%d sources online\n"
                    "%d sources offline\n"
                    "0 sources doing burst (return to online)\n"
                    "0 sources with bad measurement\n"
                    "0 sources with stratum > 3\n"
                    % (online, offline), "", 0)
        # tracking
        direction = "fast" if offset_ms >= 0 else "slow"
        if synced:
            ref = ("Reference ID    : 0AC10F0A (10.20.0.10)\n"
                   "Stratum         : 3\n"
                   "Ref time (UTC)  : Tue Dec 08 01:14:02 2026\n")
        else:
            ref = ("Reference ID    : 00000000 ()\n"
                   "Stratum         : 0\n"
                   "Ref time (UTC)  : Thu Jan 01 00:00:00 1970\n")
        return (ref +
                "System time     : %.9f seconds %s of NTP time\n"
                "Last offset     : %+.9f seconds\n"
                "RMS offset      : %.9f seconds\n"
                "Frequency       : 3.210 ppm slow\n"
                "Residual freq   : -0.020 ppm\n"
                "Skew            : 0.012 ppm\n"
                "Root delay      : 0.000456 seconds\n"
                "Root dispersion : 0.000291 seconds\n"
                "Update interval : 64.4 seconds\n"
                "Leap status     : %s\n"
                % (abs(offset_ms) / 1000.0, direction, offset_ms / 1000.0,
                   abs(offset_ms) / 1000.0,
                   "Normal" if synced else "Not synchronised"), "", 0)

    def _cmd_sed(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        """sed -i 's/OLD/NEW/' FILE。

        启动脚本里写死的 ulimit 就是这样改的——只改脚本不够，
        改完还要重启服务让新值被继承，这两步缺一不可。
        """
        host = self._host(argv, world)
        in_place = "-i" in argv
        args = [a for a in argv[1:] if not a.startswith("-")]
        if len(args) < 2:
            return "", "sed: no command specified\n", 1
        expr, path = args[0], args[1]
        if not expr.startswith("s/"):
            return "", "sed: -e expression #1, char 0: unknown command: `%s'\n" % expr[:1], 2
        parts = expr[2:].split("/")
        if len(parts) < 2:
            return "", "sed: -e expression #1, char %d: unterminated `s' command\n" % len(expr), 2
        old, new = parts[0], parts[1]
        files = host.setdefault("text_files", {})
        if path not in files:
            return "", "sed: can't read %s: No such file or directory\n" % path, 2
        content = str(files[path])
        updated = content.replace(old, new)
        if in_place:
            files[path] = updated
            _save(world)
            return ("", "", 0)
        return (updated, "", 0)

    def _cmd_rm(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        """rm [-rf] PATH：删文件，回收磁盘空间。

        删完必须落在**正确的挂载点**上才算数——
        删的是另一个分区上的文件，磁盘一点没腾出来。
        """
        host = self._host(argv, world)
        paths = [a for a in argv[1:] if not a.startswith("-")]
        if not paths:
            return "", "rm: missing operand\n", 1
        removed = _remove_files(host, paths)
        if removed:
            _refresh_disk_health(host, world)
            _save(world)
        return ("\n".join("rm: removed '%s'" % path for path in removed) + "\n",
                "", 0)

    def _cmd_truncate(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        """truncate -s 0 FILE：把文件清空。

        活跃日志不能直接删（进程还持有 fd，删了空间不会释放），
        正确做法是 truncate——同一个 inode，空间立刻回来。
        """
        host = self._host(argv, world)
        args = [a for a in argv[1:] if not a.startswith("-")]
        size = 0
        path = ""
        i = 1
        while i < len(argv):
            arg = argv[i]
            if arg == "-s" and i + 1 < len(argv):
                try:
                    size = int(argv[i + 1])
                except ValueError:
                    return "", "truncate: invalid number: '%s'\n" % argv[i + 1], 1
                i += 1
            elif not arg.startswith("-") and not path:
                path = arg
            i += 1
        if not path:
            return "", "truncate: missing file operand\n", 1
        if size != 0:
            return ("", "truncate: 只支持 -s 0（清空文件）\n", 1)
        removed = _remove_files(host, [path])
        if not removed:
            return ("", "truncate: cannot open '%s' for truncation: No such file or directory\n"
                    % path, 1)
        _refresh_disk_health(host, world)
        _save(world)
        return ("", "", 0)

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
                _apply_process_death(host, world, proc)
                if not _host_has_active_fault(host):
                    _recover_services(world, str(proc.get("cmd", "")))
                _save(world)
                return ("", "", 0)
        return "", "kill: (%s) - No such process\n" % pid, 1

    def _cmd_systemctl(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        """重启服务。

        重启一个泄漏句柄的进程同样能释放句柄——
        但它比 kill 慢、而且会丢掉正在处理的请求，
        所以判据上两者都能修好，课程里会讲清代价差别。

        重启还有一层含义常被忽略：**新进程会重新继承启动脚本里的上限**。
        脚本里写死的 ulimit 是进程级上限的来源，
        只在运行时调大而不改脚本，重启一次就又被打回原形。
        """
        if len(argv) < 3:
            return "", "systemctl: 缺少参数\n", 1
        action = argv[1]
        unit = argv[2].replace(".service", "")
        if action not in ("restart", "stop", "start", "status"):
            return "", "Unsupported operation %s\n" % action, 1
        host = self._host(argv, world)
        if unit == "chronyd":
            return self._cmd_chronyd_unit(action, host, world)
        procs = host.get("processes") or []
        target = None
        for proc in list(procs):
            if unit in str(proc.get("cmd", "")) or unit in str(proc.get("unit", "")):
                target = proc
                break
        if target is None:
            return "", "Failed to %s %s: Unit not found.\n" % (action, unit), 1
        if action == "status":
            return ("● %s.service - %s\n"
                    "     Loaded: loaded (/usr/lib/systemd/system/%s.service; enabled)\n"
                    "     Active: active (running) since Mon 2026-12-07 22:14:03 CST; 11h ago\n"
                    "   Main PID: %d\n"
                    % (unit, unit, unit, target["pid"]), "", 0)
        was_leak = str(host.get("mem_leak_pid") or "") == str(target.get("pid"))
        # 新 pid 取「含旧进程在内的最大 pid + 1」：内核按序分配 pid，
        # 重启后的新进程 pid 与谁先被杀无关，标准流程下读数稳定。
        new_pid = _next_pid(procs)
        procs.remove(target)
        _apply_process_death(host, world, target)
        if action in ("restart", "start"):
            fresh = dict(target)
            fresh["pid"] = new_pid
            # 重启后的句柄水位按故障类型区分：
            # - 句柄泄漏关（linux_fd_exhausted）：泄漏随旧进程消失，
            #   新进程从十几个句柄起步；
            # - 进程配额关（linux_process_ulimit_hit）：业务本来就需要
            #   四千多个句柄（连接池规模是正常需求），新进程重建连接池
            #   后恢复到原有业务水位，配额抬上去才不再 EMFILE。
            if str((world.get("fault") or {}).get("type") or "") == "linux_process_ulimit_hit":
                fresh["fds"] = int(target.get("fds") or 12)
            else:
                fresh["fds"] = 12
            procs.append(fresh)
            if was_leak:
                # 泄漏的进程重启后回到刚起来的内存水位
                fresh["rss_mb"] = max(int(fresh.get("virt_mb") or 1024) // 8, 64)
                fresh["mem_pct"] = round(
                    fresh["rss_mb"] * 100.0
                    / max(int(host.get("mem_total_mb") or 1), 1), 1)
            _apply_process_start(host, world, fresh)
        _recompute_fds(host)
        limit = _script_ulimit(host)
        if limit:
            # 新进程继承启动脚本里写死的上限
            host["fd_limit"] = limit
        if action in ("restart", "start"):
            inherited = int(host.get("fd_limit") or 65536)
            fresh["fd_soft"] = inherited
            fresh["fd_hard"] = inherited
        if not _host_has_active_fault(host):
            _recover_services(world, str(target.get("cmd", "")))
        _save(world)
        return ("", "", 0)

    def _cmd_chronyd_unit(self, action: str, host: Dict[str, Any],
                          world: Dict[str, Any]) -> Tuple[str, str, int]:
        """chronyd 不是常驻业务进程，是一个时间同步服务，单独处理。

        它没在跑，就是时钟没人管——机器开始漂。
        把它拉起来，重新选源，配置里的 makestep 把大偏差直接对齐，
        时钟回到参考时间。
        """
        if action == "status":
            if host.get("chrony_running", True):
                return ("● chronyd.service - NTP client/server\n"
                        "     Loaded: loaded (/usr/lib/systemd/system/chronyd.service; enabled; vendor preset: enabled)\n"
                        "     Active: active (running) since Tue 2026-12-08 09:16:22 CST; 4s ago\n"
                        "   Main PID: 1422 (chronyd)\n",
                        "", 0)
            return ("● chronyd.service - NTP client/server\n"
                    "     Loaded: loaded (/usr/lib/systemd/system/chronyd.service; enabled; vendor preset: enabled)\n"
                    "     Active: inactive (dead) since Sun 2026-12-06 23:05:02 CST; 1 day 10h ago\n"
                    "   Main PID: 1422 (code=exited, status=0/SUCCESS)\n",
                    "", 0)
        if action in ("start", "restart"):
            host["chrony_running"] = True
            host["chrony_synced"] = True
            host["clock_offset_ms"] = 0
            # 时钟回到参考时间之后，依赖时间一致性的服务随之恢复
            _mark_host_services(world, host, True)
            logs = host.get("logs")
            if isinstance(logs, list):
                logs.append("Dec  8 09:16:22 %s systemd[1]: Started Network Time Service."
                            % str(host.get("name") or "app-node-13"))
        else:
            host["chrony_running"] = False
            host["chrony_synced"] = False
        _save(world)
        return ("", "", 0)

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
            return ("", "curl: (7) Failed to connect to %s port %s: %s\n"
                    % (url, port,
                       str(svc.get("error")
                           or "java.io.IOException: Too many open files")), 7)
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
        {"pid": 3871, "user": "app", "cmd": "java -jar order-service.jar",
         "virt_mb": 8192, "rss_mb": 3072, "shr_mb": 512, "cpu_pct": 12.0,
         "mem_pct": 18.8, "time": "00:12:44", "fds": 42},
        {"pid": 3291, "user": "app", "cmd": "nginx: worker process",
         "virt_mb": 512, "rss_mb": 96, "shr_mb": 32, "cpu_pct": 1.0,
         "mem_pct": 0.6, "time": "00:03:11", "fds": 28},
        {"pid": 3402, "user": "root", "cmd": "rsync --daemon /data/backup",
         "virt_mb": 256, "rss_mb": 48, "shr_mb": 16, "cpu_pct": 0.5,
         "mem_pct": 0.3, "time": "00:00:22", "fds": 18},
    ]


def _find_proc(host: Dict[str, Any], pid: Any) -> Dict[str, Any]:
    for proc in _processes(host):
        if str(proc.get("pid")) == str(pid):
            return proc
    return {}


def _mem_view(host: Dict[str, Any]) -> Tuple[int, int, int, int, int]:
    """(total, used, free, cache, available)。

    恒等式 used + free + cache == total 必须成立——所以 cache 不能大于
    total - used：内存压力大的时候，内核会先回收缓存，
    "used 很高"和"free 为 0"是可以同时成立的。
    """
    total = int(host.get("mem_total_mb") or 0)
    used = int(host.get("mem_used_mb") or 0)
    cache = min(total // 4, max(total - used, 0))
    free = max(total - used - cache, 0)
    return total, used, free, cache, free + cache


def _mounts(host: Dict[str, Any]) -> List[Dict[str, Any]]:
    """这台机器的挂载点。

    返回的是主机自己的列表（不是副本），这样删文件时能就地改用量。
    没有声明 mounts 的老关卡退回原来的两行输出，既有行为一字不变。
    """
    mounts = host.get("mounts")
    if isinstance(mounts, list) and mounts:
        return mounts
    total = int(host.get("disk_total_gb") or 1)
    used = int(host.get("disk_used_gb") or 0)
    return [
        {"device": "/dev/sda1", "mount": "/", "total_gb": total, "used_gb": used},
        {"device": "/dev/sda2", "mount": "/data", "total_gb": total, "used_gb": used},
    ]


def _file_tree(host: Dict[str, Any]) -> Dict[str, float]:
    """所有挂载点上的文件与各自占的空间（GB）。"""
    out: Dict[str, float] = {}
    for mnt in _mounts(host):
        for path, size in (mnt.get("files") or {}).items():
            out[str(path)] = size
    return out


def _path_match(path: str, pattern: str) -> bool:
    """路径匹配：支持目录前缀与结尾的通配符。"""
    p = str(pattern).rstrip("/")
    if p.endswith("*"):
        return path.startswith(p[:-1])
    return path == p or path.startswith(p + "/")


def _remove_files(host: Dict[str, Any], patterns: List[str]) -> List[str]:
    """按模式删文件，把空间还给**所属的挂载点**。

    删在哪个分区上，空间就还到哪个分区——
    删错分区，磁盘一点没腾出来，这是磁盘满这一类故障最常见的误操作。
    """
    removed: List[str] = []
    for mnt in _mounts(host):
        files = mnt.get("files")
        if not files:
            continue
        for path in list(files):
            if any(_path_match(path, pat) for pat in patterns):
                size = float(files.pop(path))
                mnt["used_gb"] = max(float(mnt.get("used_gb") or 0) - size, 0.0)
                removed.append(path)
    return removed


def _script_ulimit(host: Dict[str, Any]) -> int:
    """启动脚本里写死的 fd 上限。

    进程启动时继承脚本里的 ulimit——这就是"进程级上限"与
    "系统级 fs.file-max"分层的来源，也是"改了不生效"的常见原因。
    """
    for path, content in (host.get("text_files") or {}).items():
        if not str(path).endswith(".sh"):
            continue
        m = re.search(r"ulimit\s+-n\s+(\d+)", str(content))
        if m:
            return int(m.group(1))
    return 0


def _human_gb(value: Any) -> str:
    """GB 的人类可读写法：整数不带小数，带小数保留一位。"""
    v = float(value)
    if abs(v - round(v)) < 0.05:
        return "%dG" % int(round(v))
    return "%.1fG" % v


def _clock_text(host: Dict[str, Any]) -> str:
    """本机时间 = 参考时间 + 时钟偏移。

    漂移的机器上，date 显示的时间是"错的"，但错多少得靠 chronyc 报。
    """
    ref = str(host.get("clock_ref") or "Tue Dec  8 09:14:18 CST 2026")
    off = int(host.get("clock_offset_ms") or 0)
    m = re.search(r"(\d{2}):(\d{2}):(\d{2})(\.\d+)?", ref)
    if not m:
        return ref
    frac = m.group(4) or ""
    base_ms = ((int(m.group(1)) * 60 + int(m.group(2))) * 60 + int(m.group(3))) * 1000
    if frac:
        base_ms += int(round(float(frac) * 1000))
    total = (base_ms + off) % (24 * 3600 * 1000)
    stamp = "%02d:%02d:%02d" % (total // 3600000,
                                (total % 3600000) // 60000,
                                (total % 60000) // 1000)
    if total % 1000:
        stamp += ".%03d" % (total % 1000)
    return ref[:m.start()] + stamp + ref[m.end():]


def _mark_host_services(world: Dict[str, Any], host: Dict[str, Any],
                        healthy: bool = True) -> None:
    """把某台主机上的服务标记为恢复（或劣化）。

    服务是否恢复由"承载它的进程/现场变了"这个事实决定，
    而不是由玩家敲了哪条命令决定。
    """
    for svc in world.get("services", {}).values():
        if str(svc.get("host") or "") == str(host.get("name") or ""):
            svc["healthy"] = healthy
            svc["state"] = "running" if healthy else "degraded"


def _refresh_disk_health(host: Dict[str, Any], world: Dict[str, Any]) -> bool:
    """磁盘腾出空间之后，写得下去了没有？

    判据是**每一个挂载点都不再是满的**：
    只腾出一个分区、另一个还满着，机器照样写不进去。
    """
    for mnt in _mounts(host):
        total = max(float(mnt.get("total_gb") or 1), 1.0)
        if float(mnt.get("used_gb") or 0) > total * 0.95:
            _mark_host_services(world, host, False)
            return False
    _mark_host_services(world, host, True)
    logs = host.get("logs")
    if isinstance(logs, list):
        kept = [line for line in logs if "No space left on device" not in line]
        if len(kept) != len(logs):
            kept.append("Dec  8 02:31:44 data-node-02 order-service[3871]: "
                        "INFO  archive write recovered, pending orders flushed")
            host["logs"] = kept
    return True


def _host_has_active_fault(host: Dict[str, Any]) -> bool:
    """这台主机上还有没有没解掉的故障。

    重启业务进程不等于故障解除了：磁盘还堵着、内存还在涨、
    配额还没还回来的时候，把服务标成"健康"是自欺欺人。
    """
    for key in ("io_writer_pid", "mem_leak_pid", "thread_hog_pid"):
        pid = str(host.get(key) or "")
        if pid and any(str(p.get("pid")) == pid for p in _processes(host)):
            return True
    return False


def _apply_process_death(host: Dict[str, Any], world: Dict[str, Any],
                         proc: Dict[str, Any]) -> None:
    """进程死了之后，机器上跟着变的东西要跟着变。

    三个故障都挂在"某个进程"上：写盘的、漏内存的、狂开线程的。
    这里按 pid 精确对账，不按进程名猜——杀错进程不会让故障消失。
    """
    pid = str(proc.get("pid"))
    threads = int(proc.get("threads") or 1)
    if host.get("pids_current") is not None:
        host["pids_current"] = max(int(host.get("pids_current") or 0) - threads, 0)
        host["proc_count"] = int(host["pids_current"])
        _sync_cgroup_count(host)
    if str(host.get("io_writer_pid") or "") == pid:
        # 写盘的那股劲没了：IO 压力解除，负载随之回落
        host["io_util_pct"] = 7
        host["io_await_ms"] = 1
        host["iowait_pct"] = 2
        host["cpu_used_pct"] = 6
        host["load"] = [0.85, 0.90, 1.05]
        _mark_host_services(world, host, True)
    if str(host.get("mem_leak_pid") or "") == pid:
        host["mem_used_mb"] = int(host.get("mem_baseline_used_mb")
                                  or host.get("mem_used_mb") or 0)
        host["swap_used_mb"] = 0
        _mark_host_services(world, host, True)
    if str(host.get("thread_hog_pid") or "") == pid:
        host["load"] = [0.42, 0.51, 0.63]
        host["cpu_used_pct"] = 11
        _mark_host_services(world, host, True)


def _apply_process_start(host: Dict[str, Any], world: Dict[str, Any],
                         proc: Dict[str, Any]) -> None:
    """新进程起来了，占用的任务数要算回去。"""
    threads = int(proc.get("threads") or 1)
    if host.get("pids_current") is not None:
        host["pids_current"] = int(host.get("pids_current") or 0) + threads
        host["proc_count"] = int(host["pids_current"])
        _sync_cgroup_count(host)


def _sync_cgroup_count(host: Dict[str, Any]) -> None:
    """cgroup 里的任务数与主机记录的任务数必须一致。

    这两个数字讲的是同一件事：cgroup 文件夹里的 pids.current
    与 /proc/loadavg 里的总任务数。任何一处不同步，
    玩家就会从两个命令里读出两个互相矛盾的答案。
    """
    cgroup = host.get("cgroup")
    if isinstance(cgroup, dict) and "pids.current" in cgroup:
        cgroup["pids.current"] = str(int(host.get("pids_current") or 0))


def _next_pid(procs: List[Dict[str, Any]]) -> int:
    pids = [int(p.get("pid") or 0) for p in procs]
    return (max(pids) + 1) if pids else 1000


def _human(gb: int) -> str:
    if gb >= 1024:
        return "%.1fT" % (gb / 1024.0)
    return "%dG" % gb


def _stamp(host: Dict[str, Any]) -> str:
    """top/uptime 的时刻与 date 命令同源：都读主机的时钟。

    时钟漂移的机器上，top 表头与 date 一起漂——同一台机器只有一个
    当前时间，两个命令各报各的时刻就是穿帮。
    """
    text = _clock_text(host)
    m = re.search(r"(\d{2}:\d{2}:\d{2})", text)
    return m.group(1) if m else "09:14:18"


def _top_time(value: Any) -> str:
    """top 的 TIME+ 列：进程累计 CPU 时间，用进程声明的 time 渲染。

    YAML 声明的 time 是 HH:MM:SS（ps 口径）；top 的 TIME+ 是
    分钟:秒.百分秒，小时折进分钟（01:22:10 → 82:10.00）。
    已是 TIME+ 形态的值原样使用。
    """
    text = str(value or "0:00.00")
    m = re.match(r"^(\d+):(\d{2}):(\d{2})$", text)
    if m:
        minutes = int(m.group(1)) * 60 + int(m.group(2))
        return "%d:%02d.00" % (minutes, int(m.group(3)))
    return text


def _mpstat_date(host: Dict[str, Any]) -> str:
    """mpstat 表头日期与主机时钟同源（MM/DD/YYYY）。"""
    text = _clock_text(host)
    months = {"Jan": 1, "Feb": 2, "Mar": 3, "Apr": 4, "May": 5, "Jun": 6,
              "Jul": 7, "Aug": 8, "Sep": 9, "Oct": 10, "Nov": 11, "Dec": 12}
    m = re.search(r"([A-Z][a-z]{2})\s+(\d{1,2})\s+[\d:]+\s+\w+\s+(\d{4})", text)
    if m and m.group(1) in months:
        return "%02d/%02d/%s" % (months[m.group(1)], int(m.group(2)), m.group(3))
    return "12/08/2026"


# OS -> 内核版本：mpstat 头部的内核字符串必须与主机声明的 OS 对得上。
_KERNEL_BY_OS = {
    "CentOS 7.9": "3.10.0-1160.el7.x86_64",
    "Rocky Linux 9.4": "5.14.0-427.el9.x86_64",
}


# --------------------------------------------------------------------------
# 故障类型：文件句柄耗尽
# --------------------------------------------------------------------------

@faults.register_injector("linux_fd_exhausted")
def _inject_fd_exhausted(fault: Dict[str, Any], world: Dict[str, Any]) -> None:
    """把"文件句柄耗尽"落到主机上。

    现象：泄漏进程持有的 fd 逼近**它自己的**进程级上限，
    而系统级 fs.file-max 还有大量余量——open() 报的是 EMFILE
    （Too many open files），不是 ENFILE（Too many open files in system）。
    这个"一个进程占绝大部分"的形态很重要——它让 `lsof` 有了判别力，
    玩家能顺着找到那个进程，而不是只看到一句 "Too many open files"。
    """
    params = fault.get("params") or {}
    host = world.get("hosts", {}).get(str(fault.get("target") or ""))
    if not host:
        return
    limit = int(host.get("fd_limit") or 65536)
    leak = int(params.get("leaked_fds") or 65348)
    leak_pid = int(params.get("leak_pid") or 3871)
    leak_cmd = str(params.get("leak_cmd") or "java -jar order-service.jar")
    host["fd_limit"] = limit
    # 系统级总闸门与进程级上限是两层：file-nr 的第三个数读 fd_max。
    host["fd_max"] = int(params.get("fd_max") or 2097152)
    host["fd_leak_pid"] = str(leak_pid)
    procs = _processes(host)
    # 环境里已声明了同一个进程（同 pid 或同命令）时就地更新，
    # 不再插一份副本——否则进程表里会出现两个 order-service。
    target = None
    for proc in procs:
        if int(proc.get("pid") or 0) == leak_pid:
            target = proc
            break
    if target is None:
        for proc in procs:
            if str(proc.get("cmd") or "") == leak_cmd:
                target = proc
                break
    if target is None:
        target = {
            "pid": leak_pid, "user": "app", "cmd": leak_cmd,
            "virt_mb": 8192, "rss_mb": 3072, "shr_mb": 512,
            "cpu_pct": 12.0, "mem_pct": 18.8, "time": "01:22:10",
        }
        procs.insert(0, target)
    target["pid"] = leak_pid
    target["fds"] = leak
    target["fd_soft"] = limit
    target["fd_hard"] = limit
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


# --------------------------------------------------------------------------
# 故障类型：主机与系统幕（L21-L26）
# --------------------------------------------------------------------------
#
# 每一类的判据都落在**成因**上：
#   IO 等待    → 写盘的进程还在吗？iowait 降下来了吗？
#   磁盘写满  → 满的那个挂载点腾出空间了吗？（不是"不报错了"）
#   内存泄漏  → 内存回到基线、swap 不再换页了吗？
#   进程级句柄 → 启动脚本里的上限改了吗？新进程继承到了吗？
#   进程数超限 → cgroup 里的任务数降下来了吗？
#   时钟漂移  → 时间源恢复同步、时钟回到参考时间了吗？

def _degrade_services(world: Dict[str, Any], host: Dict[str, Any],
                      error: str) -> None:
    """把主机上的服务标记为劣化，并写明它们对外报的错。"""
    for svc in world.get("services", {}).values():
        if str(svc.get("host") or "") == str(host.get("name") or ""):
            svc["healthy"] = False
            svc["state"] = "degraded"
            svc["error"] = error


@faults.register_injector("linux_io_wait_saturation")
def _inject_io_wait(fault: Dict[str, Any], world: Dict[str, Any]) -> None:
    """把"load 高但 CPU 空闲"落到主机上。

    现场要同时满足四件事，缺一件玩家的推理链就断了：

        load average 很高        → 说明有任务在排队
        用户态 CPU 很低          → 排队不是因为算力不够
        vmstat 的 wa 很高        → 排队是因为在等 IO
        iostat 的 %util 接近 100 → 磁盘确实被打满了

    再加一个能指认凶手的证据：iotop 里有一个进程在狂写盘。
    """
    params = fault.get("params") or {}
    host = world.get("hosts", {}).get(str(fault.get("target") or ""))
    if not host:
        return
    host["iowait_pct"] = int(params.get("iowait_pct") or 68)
    host["cpu_used_pct"] = int(params.get("cpu_used_pct") or 9)
    host["load"] = list(params.get("load") or [17.8, 16.4, 14.2])
    host["io_util_pct"] = int(params.get("io_util_pct") or 99)
    host["io_await_ms"] = int(params.get("await_ms") or 412)
    host["io_writer_pid"] = str(params.get("writer_pid") or 4470)
    host["io_writer_rate_mb"] = float(params.get("writer_rate_mb") or 38.9)
    procs = _processes(host)
    writer = {
        "pid": int(params.get("writer_pid") or 4470),
        "user": "app",
        "cmd": str(params.get("writer_cmd")
                   or "python3 /opt/report/exporter.py --batch 2026-11"),
        "virt_mb": 512, "rss_mb": 224, "shr_mb": 32,
        "cpu_pct": 3.2, "mem_pct": 0.7, "time": "01:41:07",
        "fds": 96, "threads": 1,
    }
    procs.insert(0, writer)
    host["processes"] = procs
    _recompute_fds(host)
    _degrade_services(world, host, "upstream timed out (io wait %d%%)" % host["iowait_pct"])


@faults.register("linux_io_wait_saturation")
def _resolved_io_wait(world: Dict[str, Any]) -> Tuple[bool, str]:
    """IO 等待解除了吗？

    判据是写盘的进程不在了、wa 落回正常区间、load 排空——
    不是"接口现在快不快"。
    """
    host = faults.target_host(world)
    if not host:
        return False, "找不到故障对应的主机"
    writer = str(host.get("io_writer_pid") or "")
    if any(str(p.get("pid")) == writer for p in _processes(host)):
        return False, "写盘的进程 %s 还活着，磁盘还在被写" % writer
    iowait = int(host.get("iowait_pct") or 0)
    if iowait > 10:
        return False, "IO wait 仍有 %d%%，磁盘还在排队" % iowait
    load = host.get("load") or [0.0, 0.0, 0.0]
    if float(load[0]) > 4.0:
        return False, "load 仍是 %.2f，等待队列没有排空" % load[0]
    return True, "写盘进程已停，IO wait 降到 %d%%、load %.2f" % (iowait, load[0])


@faults.register_injector("linux_disk_inode_exhausted")
def _inject_disk_full(fault: Dict[str, Any], world: Dict[str, Any]) -> None:
    """把"磁盘写满"落到主机上。

    两个挂载点故意做成不一样满：/ 上还宽裕，/data 满了。
    这样"删日志文件"这个动作如果删错了目录，磁盘一点没腾出来——
    红鲱鱼必须能真的把人带偏，才算有教学价值。

    inode 单独留一栏且是宽裕的：block 满与 inode 满的现场一模一样，
    只有 df -i 能区分。
    """
    params = fault.get("params") or {}
    host = world.get("hosts", {}).get(str(fault.get("target") or ""))
    if not host:
        return
    host["mounts"] = [
        {
            "device": "/dev/sda1", "mount": "/", "total_gb": 50, "used_gb": 36,
            "inode_total": 3276800, "inode_used": 42610,
            "files": {
                "/var/log/app/order-service.log": 5.2,
                "/var/log/app/nginx-access.log": 2.9,
                "/var/cache/yum": 3.9,
                "/opt/app": 9.0,
                "/usr": 12.0,
                "/home": 3.0,
            },
        },
        {
            "device": "/dev/sdb1", "mount": "/data", "total_gb": 200, "used_gb": 197,
            "inode_total": 13107200, "inode_used": 310440,
            "files": {
                # 归档按天一个文件、从不清理：11-30 到 12-08 一天不缺，
                # 日志里 rotate 到 12-08 的记录在文件树里有对应实体。
                "/data/logs/order-service/order-service-2026-11-30.log": 62.0,
                "/data/logs/order-service/order-service-2026-12-01.log": 41.0,
                "/data/logs/order-service/order-service-2026-12-02.log": 4.2,
                "/data/logs/order-service/order-service-2026-12-03.log": 4.5,
                "/data/logs/order-service/order-service-2026-12-04.log": 4.1,
                "/data/logs/order-service/order-service-2026-12-05.log": 4.4,
                "/data/logs/order-service/order-service-2026-12-06.log": 4.3,
                "/data/logs/order-service/order-service-2026-12-07.log": 4.2,
                "/data/logs/order-service/order-service-2026-12-08.log": 4.3,
                "/data/logs/gc/gc-2026-12-01.log": 24.0,
                "/data/logs/archive/202611.tar.gz": 10.0,
                "/data/app": 10.0,
                "/data/backup": 6.0,
                "/data/tmp": 14.0,
            },
        },
    ]
    host["disk_full_mount"] = "/data"
    _recompute_fds(host)
    # 注意：真实内核在容量耗尽时通常只把 ENOSPC 返回给 write 调用方，
    # 不一定打 dmesg。下面两条 JBD2/EXT4 行是模拟器的简化渲染，
    # 关卡文案里已向玩家披露这一点（真实事故以应用报错原文为准）。
    host["kernel_errors"] = list(params.get("kernel_errors") or [
        "[Tue Dec  8 02:14:33 2026] EXT4-fs (sdb1): mounted filesystem with ordered data mode",
        "[Tue Dec  8 02:14:51 2026] JBD2: sdb1-8: journal commit: No space left on device",
        "[Tue Dec  8 02:15:07 2026] EXT4-fs (sdb1): write failed: No space left on device",
    ])
    _degrade_services(world, host,
                      "java.io.IOException: No space left on device")


@faults.register("linux_disk_inode_exhausted")
def _resolved_disk_full(world: Dict[str, Any]) -> Tuple[bool, str]:
    """磁盘满解除了吗？

    判据是**那个满的挂载点**腾出了空间。
    删在别的分区上的文件不算数——空间没有回到同一个池子。
    """
    host = faults.target_host(world)
    if not host:
        return False, "找不到故障对应的主机"
    target = str(host.get("disk_full_mount") or "/data")
    for mnt in _mounts(host):
        if str(mnt.get("mount")) != target:
            continue
        total = max(float(mnt.get("total_gb") or 1), 1.0)
        used = float(mnt.get("used_gb") or 0)
        if used <= total * 0.85:
            return True, "%s 已腾出空间，当前用了 %.0fG / %.0fG" % (target, used, total)
        return False, "%s 仍然用了 %.0fG / %.0fG，没有腾出空间" % (target, used, total)
    return False, "找不到挂载点 %s" % target


@faults.register_injector("linux_memory_leak_oom")
def _inject_memory_leak(fault: Dict[str, Any], world: Dict[str, Any]) -> None:
    """把"内存泄漏拖到 OOM"落到主机上。

    泄漏的特征是**单调增长**：日志里 heap used 一路涨，
    机器开始换页，最后 OOM killer 出手。
    只看某一时刻的内存水位是看不出泄漏的。
    """
    params = fault.get("params") or {}
    host = world.get("hosts", {}).get(str(fault.get("target") or ""))
    if not host:
        return
    baseline = int(params.get("baseline_used_mb") or 5200)
    host["mem_baseline_used_mb"] = baseline
    host["mem_used_mb"] = int(params.get("used_mb") or 15120)
    host["swap_used_mb"] = int(params.get("swap_used_mb") or 3100)
    host["mem_leak_pid"] = str(params.get("leak_pid") or 5512)
    # dmesg 记录的是**历代被杀实例**：当前进程是 systemd 在最近一次
    # 击杀后拉起来的新一代，泄漏让它又涨回了高位。被杀的 pid 与
    # 当前活着的 pid 必须不同，否则"被杀了还活着"自相矛盾。
    host["kernel_errors"] = list(params.get("kernel_errors") or [
        "[Mon Dec  7 21:52:10 2026] Out of memory: Killed process 3901 (java) total-vm:25165824kB, anon-rss:11468800kB, file-rss:524288kB, shmem:0kB",
        "[Mon Dec  7 23:22:24 2026] Out of memory: Killed process 4266 (java) total-vm:25165824kB, anon-rss:11468800kB, file-rss:524288kB, shmem:0kB",
        "[Tue Dec  8 00:52:31 2026] Out of memory: Killed process 4710 (java) total-vm:25165824kB, anon-rss:11468800kB, file-rss:524288kB, shmem:0kB",
        "[Tue Dec  8 02:22:38 2026] Out of memory: Killed process 5104 (java) total-vm:25165824kB, anon-rss:11468800kB, file-rss:524288kB, shmem:0kB",
    ])
    procs = _processes(host)
    for proc in procs:
        if str(proc.get("pid")) == host["mem_leak_pid"]:
            proc["rss_mb"] = int(params.get("leak_rss_mb") or 11200)
            proc["virt_mb"] = int(params.get("leak_virt_mb") or 24576)
            proc["mem_pct"] = round(proc["rss_mb"] * 100.0
                                    / max(int(host.get("mem_total_mb") or 1), 1), 1)
            proc["threads"] = int(params.get("leak_threads") or 48)
    host["processes"] = procs
    _recompute_fds(host)
    # 被内核 OOM killer 杀掉是进程级事件：服务对外表现为不可用/重启中，
    # 不是 JVM 自己抛的 Java heap space（那是堆上限耗尽，另一条路径）。
    _degrade_services(world, host,
                      "payment-service unavailable "
                      "(process killed by OOM killer, systemd restarting)")


@faults.register("linux_memory_leak_oom")
def _resolved_memory_leak(world: Dict[str, Any]) -> Tuple[bool, str]:
    """内存泄漏止住了吗？

    判据是内存回到基线、swap 不再被换——
    不是"现在不报 OOM 了"。
    """
    host = faults.target_host(world)
    if not host:
        return False, "找不到故障对应的主机"
    baseline = int(host.get("mem_baseline_used_mb") or 0)
    used = int(host.get("mem_used_mb") or 0)
    swap_used = int(host.get("swap_used_mb") or 0)
    leak_pid = str(host.get("mem_leak_pid") or "")
    if leak_pid and any(str(p.get("pid")) == leak_pid for p in _processes(host)):
        return False, "泄漏的进程 %s 还在跑，内存只会继续涨" % leak_pid
    if baseline and used > baseline * 1.2:
        return False, "内存占用 %dM 仍高于基线 %dM" % (used, baseline)
    if swap_used > 0:
        return False, "swap 仍在被换出（%dM），说明内存压力还在" % swap_used
    return True, "内存回到 %dM，swap 已清空" % used


@faults.register_injector("linux_process_ulimit_hit")
def _inject_process_ulimit(fault: Dict[str, Any], world: Dict[str, Any]) -> None:
    """把"进程撞上自己的 ulimit"落到主机上。

    这一类与"系统级句柄耗尽"长得很像，但根子完全不同：
    系统级 fs.file-max 还有大量余量，是这个进程自己继承下来的
    ulimit -n 太小了。分不清这两层，就会把力气花在调 fs.file-max 上——
    对这个进程一点用都没有。
    """
    params = fault.get("params") or {}
    host = world.get("hosts", {}).get(str(fault.get("target") or ""))
    if not host:
        return
    limit = int(params.get("fd_limit") or 4096)
    host["fd_limit"] = limit
    host["fd_max"] = int(params.get("fd_max") or 2097152)
    host["text_files"] = {
        "/opt/payment-gateway/start.sh": (
            "#!/bin/bash\n"
            "# 支付网关启动脚本（2023 年上线时加的，一直没改过）\n"
            "ulimit -n %d\n"
            "exec /opt/payment-gateway/bin/gateway \\\n"
            "    --listen 0.0.0.0:8083 \\\n"
            "    --downstream-shards 512\n" % limit),
    }
    procs = _processes(host)
    for proc in procs:
        if str(proc.get("pid")) == str(params.get("leak_pid") or 6601):
            proc["fds"] = int(params.get("proc_fds") or 4092)
            # 进程实际继承到的软/硬上限：运行时改 shell 的 ulimit
            # 不会动到这里，/proc/<pid>/limits 读的才是权威值。
            proc["fd_soft"] = limit
            proc["fd_hard"] = limit
    host["processes"] = procs
    _recompute_fds(host)
    _degrade_services(world, host, "java.io.IOException: Too many open files")


@faults.register("linux_process_ulimit_hit")
def _resolved_process_ulimit(world: Dict[str, Any]) -> Tuple[bool, str]:
    """进程级的 fd 上限抬起来了吗？

    判据看**启动脚本**：脚本里的 ulimit 改了、并且进程重启后
    继承到了新值，才算修好。只在运行时调大上限，重启一次就打回原形。
    """
    host = faults.target_host(world)
    if not host:
        return False, "找不到故障对应的主机"
    script_limit = _script_ulimit(host)
    runtime_limit = int(host.get("fd_limit") or 0)
    if script_limit and script_limit < 8192:
        return False, ("启动脚本里的 ulimit -n 仍是 %d，"
                       "重启后进程会继承同一个上限" % script_limit)
    if runtime_limit < 8192:
        return False, ("进程当前继承到的上限仍是 %d，"
                       "改完脚本还要重启服务才生效" % runtime_limit)
    return True, "进程级上限已提高到 %d" % runtime_limit


@faults.register_injector("linux_cgroup_pids_exhausted")
def _inject_cgroup_pids(fault: Dict[str, Any], world: Dict[str, Any]) -> None:
    """把"cgroup 任务数打满，新进程起不来"落到主机上。

    这类故障的特征是**系统看着很闲**：CPU 很低、内存很空、load 不高，
    但 fork 一直返回 EAGAIN。因为限制不是来自资源，而是来自一个配额。

    本关卡的配额写在 cgroup v2 的 **system.slice 子组**
    （/sys/fs/cgroup/system.slice/pids.max）：节点初始化脚本设的保守值。
    cgroup v2 的根组没有资源控制文件，pids.max 只存在于子组；
    system.slice 覆盖主机上全部 systemd 服务进程，所以组内任务数
    （pids.current）与 /proc/loadavg 的总任务数讲的是同一件事，
    两个读数必须一致。pids.current 由组内进程的线程数求和推导，
    不是单独维护的字段——杀掉狂开线程的进程，配额立刻归还。
    """
    params = fault.get("params") or {}
    host = world.get("hosts", {}).get(str(fault.get("target") or ""))
    if not host:
        return
    pids_max = int(params.get("pids_max") or 512)
    host["thread_hog_pid"] = str(params.get("hog_pid") or 7702)
    procs = _processes(host)
    for proc in procs:
        if str(proc.get("pid")) == str(params.get("hog_pid") or 7702):
            proc["threads"] = int(params.get("hog_threads") or 480)
    host["processes"] = procs
    # 组内任务数 = 各进程线程数之和（线程也算任务）；
    # 没有声明进程表时回落到参数值，保持既有行为。
    if procs:
        pids_current = sum(int(p.get("threads") or 1) for p in procs)
    else:
        pids_current = int(params.get("pids_current") or 509)
    host["pids_max"] = pids_max
    host["pids_current"] = pids_current
    host["proc_count"] = pids_current
    host["cgroup_path"] = str(params.get("cgroup_path")
                              or "/sys/fs/cgroup/system.slice")
    host["cgroup"] = {
        "pids.max": str(pids_max),
        "pids.current": str(pids_current),
        "memory.max": "max",
        "cpu.max": "max 100000",
    }
    _recompute_fds(host)
    _degrade_services(world, host,
                      "fork failed: Resource temporarily unavailable")


@faults.register("linux_cgroup_pids_exhausted")
def _resolved_cgroup_pids(world: Dict[str, Any]) -> Tuple[bool, str]:
    """任务数配额解除了吗？

    判据是 cgroup 里的任务数回落到配额之下——
    加内存、加 CPU、调 ulimit 都不影响这个配额。
    """
    host = faults.target_host(world)
    if not host:
        return False, "找不到故障对应的主机"
    pids_max = int(host.get("pids_max") or 0)
    current = int(host.get("pids_current") or 0)
    if pids_max and current > pids_max * 0.8:
        return False, "cgroup 里的任务数仍是 %d / %d，没有让出配额" % (current, pids_max)
    return True, "cgroup 任务数已回落到 %d / %d" % (current, pids_max)


@faults.register_injector("linux_clock_sync_lost")
def _inject_clock_sync_lost(fault: Dict[str, Any], world: Dict[str, Any]) -> None:
    """把"时间同步服务停摆 + 时钟漂移"落到主机上。

    两件事必须串起来看：

        chronyd 没在运行（被一次失败的变更停掉，替代者没起来）
            → 机器失去时间源，按晶振固有速率自由漂移；
        时钟偏移 4.2 秒
            → 3 秒租约被跨节点时间戳比对误判超时、
              严格 30 秒窗口的 TOTP 在窗口边界被拒。

    只把时钟按回去不恢复同步服务，漂移还会继续累积。
    """
    params = fault.get("params") or {}
    host = world.get("hosts", {}).get(str(fault.get("target") or ""))
    if not host:
        return
    host["clock_ref"] = str(params.get("clock_ref")
                            or "Tue Dec  8 09:14:18 CST 2026")
    host["clock_offset_ms"] = int(params.get("clock_offset_ms") or 4200)
    host["chrony_running"] = False
    host["chrony_synced"] = False
    _recompute_fds(host)
    _degrade_services(world, host,
                      "upstream rejected: invalid_totp (clock skew 4.2s)")


@faults.register("linux_clock_sync_lost")
def _resolved_clock_sync_lost(world: Dict[str, Any]) -> Tuple[bool, str]:
    """时钟恢复同步了吗？

    判据是**同步状态**，不是"此刻读数对了"：
    手动把时钟按到参考时间（chronyc makestep）只是按住症状，
    时间源没恢复，下一次漂移还会来。
    """
    host = faults.target_host(world)
    if not host:
        return False, "找不到故障对应的主机"
    offset = int(host.get("clock_offset_ms") or 0)
    if not host.get("chrony_running", True):
        return False, "chronyd 没有运行，chronyc 连 daemon 都连不上，机器还在漂"
    if not host.get("chrony_synced"):
        if offset == 0:
            return False, ("时钟读数被手动按回去了，但时间源仍未同步，"
                           "漂移会再次出现")
        return False, "时间同步服务没有恢复，机器还在漂 %.1f 秒" % (offset / 1000.0)
    if offset != 0:
        return False, "时钟仍偏移 %.1f 秒" % (offset / 1000.0)
    return True, "时间源已恢复同步，时钟回到参考时间"

@faults.register("linux_disk_block_full")
def _disk_block_full(world):
    """guest 内文件系统块满：判据落在挂载点层，与 inode 满分开。"""
    for host in (world.get("hosts") or {}).values():
        for mnt in _mounts(host):
            total = max(int(mnt.get("total_gb") or 0), 1)
            used = int(mnt.get("used_gb") or 0)
            if used * 100 // total >= 98:
                return False, "guest 文件系统仍接近满（Use% >= 98）"
    return True, "guest 文件系统已回落安全水位"


@faults.register_injector("linux_disk_block_full")
def _disk_block_full_inject(fault, world):
    target = fault.get("target") or fault.get("params", {}).get("host") or ""
    for name, host in (world.get("hosts") or {}).items():
        if target and name != target:
            continue
        host["disk_used_gb"] = int(int(host.get("disk_total_gb") or 200) * 0.98)
        for mnt in _mounts(host):
            mnt["used_gb"] = int(int(mnt.get("total_gb") or 100) * 0.98)
        for svc in (world.get("services") or {}).values():
            if svc.get("host") == name:
                svc["healthy"] = False
