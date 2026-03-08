#!/usr/bin/env python3
"""
AMD EPYC Data Fabric, xGMI & PCIe + GPU Utilization Real-Time Monitor

Two-column layout:
  LEFT:  Data Fabric links, PCIe IO bandwidth, Network I/O
  RIGHT: Per-GPU SM/MEM utilization, PCIe throughput, power, temp, VRAM

Supports: Genoa (Zen4, EPYC 9004), Turin (Zen5, EPYC 9005)
Requires: root, perf, amd_uncore module
Optional: nvidia-smi

Usage: sudo python3 amd_fabric_monitor.py
"""

import curses
import subprocess
import threading
import time
import os
import signal
import sys
from collections import deque, defaultdict

# --- Constants ---
BYTES_PER_BEAT = 32
INTERVAL_MS = 1000
HISTORY_LEN = 60
SPARK = "▁▂▃▄▅▆▇█"


# ─── Platform Detection ──────────────────────────────────────────────────────

class DFPlatform:
    """Auto-detect AMD EPYC generation and provide event naming."""

    def __init__(self):
        perf_out = ""
        try:
            perf_out = subprocess.check_output(
                ["perf", "list"], text=True, timeout=10, stderr=subprocess.STDOUT)
        except Exception:
            pass

        if "local_socket_outbound_data_beats_link_0" in perf_out:
            # Turin (Zen5, EPYC 9005) - underscore before index
            self.gen = "turin"
            self.num_links = sum(1 for i in range(8)
                                if f"local_socket_outbound_data_beats_link_{i}" in perf_out)
            self.num_io = sum(1 for i in range(16)
                             if f"local_socket_upstream_read_data_beats_io_{i}" in perf_out)
            self.num_cfi = sum(1 for i in range(16)
                              if f"local_socket_outbound_data_beats_cfi_{i}" in perf_out)
            self.bus_per_io = 0x100 // max(self.num_io, 1)
        elif "local_socket_outbound_data_beats_link0" in perf_out:
            # Genoa (Zen4, EPYC 9004) - no underscore
            self.gen = "genoa"
            self.num_links = 8
            self.num_io = 4
            self.num_cfi = 0
            self.bus_per_io = 0x40
        else:
            self.gen = "unknown"
            self.num_links = 0
            self.num_io = 0
            self.num_cfi = 0
            self.bus_per_io = 0x40

    def link_event(self, i):
        if self.gen == "turin":
            return f"amd_df/local_socket_outbound_data_beats_link_{i}/"
        return f"amd_df/local_socket_outbound_data_beats_link{i}/"

    def io_read_event(self, i):
        if self.gen == "turin":
            return f"amd_df/local_socket_upstream_read_data_beats_io_{i}/"
        return f"amd_df/local_socket_upstream_read_beats_iom{i}/"

    def io_write_event(self, i):
        if self.gen == "turin":
            return f"amd_df/local_socket_upstream_write_data_beats_io_{i}/"
        return f"amd_df/local_socket_upstream_write_beats_iom{i}/"

    def rem_io_read_event(self, i):
        if self.gen == "turin":
            return f"amd_df/remote_socket_upstream_read_data_beats_io_{i}/"
        return f"amd_df/remote_socket_upstream_read_beats_iom{i}/"

    def rem_io_write_event(self, i):
        if self.gen == "turin":
            return f"amd_df/remote_socket_upstream_write_data_beats_io_{i}/"
        return f"amd_df/remote_socket_upstream_write_beats_iom{i}/"

    def cfi_event(self, i):
        if self.gen == "turin":
            return f"amd_df/local_socket_outbound_data_beats_cfi_{i}/"
        inf = i // 8
        ccm = i % 8
        return f"amd_df/local_socket_inf{inf}_outbound_data_beats_ccm{ccm}/"

    @property
    def io_label(self):
        return "IO" if self.gen == "turin" else "IOM"

    @property
    def num_cfi_effective(self):
        if self.gen == "turin":
            return self.num_cfi
        return 16  # 2 INFs * 8 CCMs


# ─── Prerequisites & Discovery ───────────────────────────────────────────────

def check_prerequisites():
    errors = []
    if os.geteuid() != 0:
        errors.append("Must run as root (perf requires privileges)")
    subprocess.run(["modprobe", "amd_uncore"], capture_output=True)
    if subprocess.run(["perf", "version"], capture_output=True).returncode != 0:
        errors.append("perf not found")
    if not os.path.exists("/sys/bus/event_source/devices/amd_df"):
        errors.append("amd_df PMU not available")
    return errors


def discover_pcie_topology(plat):
    io_map = {i: [] for i in range(plat.num_io)}
    bus_to_io = {}
    for i in range(plat.num_io):
        base = i * plat.bus_per_io
        for b in range(base, min(base + plat.bus_per_io, 0x100)):
            bus_to_io[b] = i
    cls_map = {"0300": "GPU", "0302": "GPU", "0200": "NIC",
               "0108": "NVMe", "0107": "SAS", "0104": "RAID"}
    try:
        out = subprocess.check_output(["lspci", "-D", "-mm"], text=True, timeout=5)
    except Exception:
        return {i: "" for i in range(plat.num_io)}
    for line in out.strip().split("\n"):
        parts = line.split('"')
        if len(parts) < 8:
            continue
        slot = parts[0].strip()
        vendor = parts[3] if len(parts) > 3 else ""
        try:
            bus_num = int(slot.split(":")[1], 16)
        except (IndexError, ValueError):
            continue
        cls_code = None
        try:
            with open(f"/sys/bus/pci/devices/{slot}/class") as f:
                cls_code = f.read().strip()[2:6]
        except Exception:
            pass
        if cls_code in cls_map:
            dt = cls_map[cls_code]
            io_idx = bus_to_io.get(bus_num, -1)
            if 0 <= io_idx < plat.num_io:
                ss = slot.replace("0000:", "")
                if dt == "GPU" and "NVIDIA" in vendor.upper():
                    dt = "nGPU"
                elif dt == "GPU" and "ASPEED" in vendor.upper():
                    dt = "BMC"
                io_map[io_idx].append(f"{dt}({ss})")
    return {i: " ".join(v) if v else "(empty)" for i, v in io_map.items()}


# ─── Data Collectors ─────────────────────────────────────────────────────────

class PerfDFCollector:
    def __init__(self, plat):
        self.plat = plat
        self.lock = threading.Lock()
        self.latest = {}
        self.history = defaultdict(lambda: deque(maxlen=HISTORY_LEN))
        self.proc = None
        self._stop = threading.Event()
        self.events = []
        for i in range(plat.num_links):
            self.events.append(plat.link_event(i))
        for i in range(plat.num_io):
            self.events.append(plat.io_read_event(i))
            self.events.append(plat.io_write_event(i))
        for i in range(plat.num_io):
            self.events.append(plat.rem_io_read_event(i))
            self.events.append(plat.rem_io_write_event(i))
        for i in range(plat.num_cfi_effective):
            self.events.append(plat.cfi_event(i))

    def start(self):
        self._stop.clear()
        cmd = ["perf", "stat", "-I", str(INTERVAL_MS), "-x", "|",
               "-e", ",".join(self.events), "-a", "--", "sleep", "86400"]
        self.proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.PIPE, text=True, bufsize=1)
        threading.Thread(target=self._reader, daemon=True).start()

    def _reader(self):
        batch, cur_ts = {}, None
        for line in self.proc.stderr:
            if self._stop.is_set():
                break
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            p = line.split("|")
            if len(p) < 4:
                continue
            try:
                ts = float(p[0])
                cs = p[1].strip()
                if cs in ("<not counted>", "<not supported>"):
                    continue
                cnt = int(cs)
                ev = p[3].strip()
            except (ValueError, IndexError):
                continue
            if cur_ts is not None and abs(ts - cur_ts) > 0.1:
                with self.lock:
                    for k, v in batch.items():
                        self.latest[k] = v
                        self.history[k].append(v)
                batch = {}
            cur_ts = ts
            batch[ev] = cnt * BYTES_PER_BEAT / (INTERVAL_MS / 1000.0)
        if batch:
            with self.lock:
                for k, v in batch.items():
                    self.latest[k] = v
                    self.history[k].append(v)

    def get(self):
        with self.lock:
            return dict(self.latest), {k: list(v) for k, v in self.history.items()}

    def stop(self):
        self._stop.set()
        if self.proc:
            self.proc.terminate()
            try: self.proc.wait(timeout=3)
            except subprocess.TimeoutExpired: self.proc.kill()


class GpuCollector:
    """Full GPU metrics via nvidia-smi dmon -s utpm."""

    # dmon -s utpm columns:
    # gpu sm mem enc dec jpg ofa rxpci txpci pwr gtemp mtemp fb bar1 ccpm
    FIELDS = ["sm", "mem", "enc", "dec", "jpg", "ofa",
              "rxpci", "txpci", "pwr", "gtemp", "mtemp", "fb", "bar1", "ccpm"]
    HIST_FIELDS = ["sm", "mem", "rxpci", "txpci", "pwr"]

    def __init__(self):
        self.lock = threading.Lock()
        self.gpu_info = []   # [(idx, name, bus_id, vram_mb, pwr_limit, sm_max, mem_max)]
        self.latest = {}     # idx -> {field: value}
        self.history = defaultdict(lambda: {f: deque(maxlen=HISTORY_LEN)
                                            for f in self.HIST_FIELDS})
        self.proc = None
        self._stop = threading.Event()
        self._discover()

    def _discover(self):
        try:
            out = subprocess.check_output([
                "nvidia-smi",
                "--query-gpu=index,name,pci.bus_id,memory.total,power.limit,"
                "clocks.max.sm,clocks.max.mem",
                "--format=csv,noheader,nounits"
            ], text=True, timeout=5)
            for line in out.strip().split("\n"):
                p = [x.strip() for x in line.split(",")]
                if len(p) >= 7:
                    self.gpu_info.append((
                        int(p[0]), p[1], p[2],
                        int(float(p[3])),  # vram_mb
                        int(float(p[4])),  # pwr_limit
                        int(float(p[5])),  # sm_max_mhz
                        int(float(p[6])),  # mem_max_mhz
                    ))
        except Exception:
            pass

    def start(self):
        if not self.gpu_info:
            return
        self._stop.clear()
        cmd = ["nvidia-smi", "dmon", "-s", "utpm", "-d", "1"]
        self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL, text=True, bufsize=1)
        threading.Thread(target=self._reader, daemon=True).start()

    def _reader(self):
        for line in self.proc.stdout:
            if self._stop.is_set():
                break
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split()
            if len(parts) < len(self.FIELDS) + 1:
                continue
            try:
                idx = int(parts[0])
                vals = {}
                for i, f in enumerate(self.FIELDS):
                    raw = parts[i + 1]
                    vals[f] = int(raw) if raw != "-" else 0
                with self.lock:
                    self.latest[idx] = vals
                    for f in self.HIST_FIELDS:
                        self.history[idx][f].append(vals[f])
            except (ValueError, IndexError):
                continue

    def get(self):
        with self.lock:
            lat = {k: dict(v) for k, v in self.latest.items()}
            hist = {k: {f: list(d) for f, d in v.items()}
                    for k, v in self.history.items()}
            return lat, hist

    def stop(self):
        self._stop.set()
        if self.proc:
            self.proc.terminate()
            try: self.proc.wait(timeout=3)
            except subprocess.TimeoutExpired: self.proc.kill()


class NetStats:
    def __init__(self):
        self.interfaces = []
        self._prev = {}
        self._prev_t = None
        self.latest = {}
        self.history = defaultdict(lambda: {"rx": deque(maxlen=HISTORY_LEN),
                                            "tx": deque(maxlen=HISTORY_LEN)})
        skip = {"lo", "docker0"}
        net = "/sys/class/net"
        if os.path.exists(net):
            for i in sorted(os.listdir(net)):
                if i not in skip and not i.startswith(("veth", "br-")):
                    if os.path.exists(f"{net}/{i}/statistics"):
                        self.interfaces.append(i)

    def sample(self):
        now = time.monotonic()
        cur = {}
        for i in self.interfaces:
            try:
                with open(f"/sys/class/net/{i}/statistics/rx_bytes") as f:
                    rx = int(f.read())
                with open(f"/sys/class/net/{i}/statistics/tx_bytes") as f:
                    tx = int(f.read())
                cur[i] = (rx, tx)
            except Exception:
                continue
        if self._prev_t is not None:
            dt = now - self._prev_t
            if dt > 0:
                for i in self.interfaces:
                    if i in cur and i in self._prev:
                        drx = (cur[i][0] - self._prev[i][0]) / dt
                        dtx = (cur[i][1] - self._prev[i][1]) / dt
                        self.latest[i] = {"rx": drx, "tx": dtx}
                        self.history[i]["rx"].append(drx)
                        self.history[i]["tx"].append(dtx)
        self._prev = cur
        self._prev_t = now


# ─── Formatting ──────────────────────────────────────────────────────────────

def fmt_bw(bps):
    if bps >= 1e9:  return f"{bps/1e9:6.2f} GB/s"
    if bps >= 1e6:  return f"{bps/1e6:6.1f} MB/s"
    if bps >= 1e3:  return f"{bps/1e3:6.1f} KB/s"
    return f"{bps:6.0f}  B/s"

def sparkline(data, w=20):
    if not data:
        return SPARK[0] * w
    d = data[-w:] if len(data) >= w else [0.0]*(w-len(data)) + data
    mx = max(d)
    if mx <= 0:
        return SPARK[0] * w
    n = len(SPARK) - 1
    return "".join(SPARK[min(int(v/mx*n), n)] for v in d)

def sparkline_pct(data, w=20):
    """Sparkline where max is always 100 (for percentages)."""
    if not data:
        return SPARK[0] * w
    d = data[-w:] if len(data) >= w else [0.0]*(w-len(data)) + data
    n = len(SPARK) - 1
    return "".join(SPARK[min(int(v/100*n), n)] for v in d)

def hbar(val, mx, w=30):
    if mx <= 0: return "░" * w
    f = min(int(val / mx * w), w)
    return "█" * f + "░" * (w - f)

def pct_bar(pct, w=20):
    """Bar for 0-100% value."""
    f = min(int(pct / 100 * w), w)
    return "█" * f + "░" * (w - f)

def auto_max(h, fb):
    if h:
        mx = max(h)
        if mx > 0: return mx * 1.3
    return fb


# ─── ncurses helpers ─────────────────────────────────────────────────────────

def sa(scr, r, c, txt, a=0):
    """safe addstr"""
    try: scr.addstr(r, c, txt, a)
    except curses.error: pass

def draw_hdr(scr, r, c, title, end_col, attr):
    sa(scr, r, c, f"── {title} ", attr)
    rem = end_col - c - len(title) - 4
    if rem > 0:
        sa(scr, r, c + len(title) + 4, "─" * rem, attr)


# ─── Main UI ─────────────────────────────────────────────────────────────────

def draw_ui(stdscr, plat, df, gpu, net, io_devs):
    curses.curs_set(0)
    curses.start_color()
    curses.use_default_colors()

    curses.init_pair(1, curses.COLOR_GREEN, -1)    # headers
    curses.init_pair(2, curses.COLOR_CYAN, -1)     # values
    curses.init_pair(3, curses.COLOR_YELLOW, -1)   # bars
    curses.init_pair(4, curses.COLOR_RED, -1)      # alert
    curses.init_pair(5, curses.COLOR_MAGENTA, -1)  # sparklines
    curses.init_pair(6, curses.COLOR_WHITE, -1)    # text
    curses.init_pair(7, curses.COLOR_BLACK, curses.COLOR_RED)     # MEM BOUND
    curses.init_pair(8, curses.COLOR_BLACK, curses.COLOR_YELLOW)  # PCIe BOUND
    curses.init_pair(9, curses.COLOR_BLACK, curses.COLOR_GREEN)   # OK

    H = curses.color_pair(1) | curses.A_BOLD
    V = curses.color_pair(2)
    B = curses.color_pair(3)
    A = curses.color_pair(4) | curses.A_BOLD
    S = curses.color_pair(5)
    T = curses.color_pair(6)
    D = curses.color_pair(6) | curses.A_DIM
    TAG_MEM = curses.color_pair(7) | curses.A_BOLD
    TAG_PCIE = curses.color_pair(8) | curses.A_BOLD
    TAG_OK = curses.color_pair(9)

    # Color helpers for utilization percentages
    def pct_color(p):
        if p >= 80: return A
        if p >= 50: return B
        return V

    stdscr.nodelay(True)
    stdscr.timeout(1000)

    paused = False
    show_remote = False
    hide_zero = False

    while True:
        ch = stdscr.getch()
        if ch in (ord("q"), ord("Q")): break
        elif ch in (ord("p"), ord("P")): paused = not paused
        elif ch in (ord("r"), ord("R")): show_remote = not show_remote
        elif ch in (ord("z"), ord("Z")): hide_zero = not hide_zero

        if not paused:
            net.sample()

        stdscr.erase()
        scr_h, scr_w = stdscr.getmaxyx()

        dfd, dfh = df.get()
        gd, gh = gpu.get()

        # Decide layout: two-column if terminal wide enough
        two_col = scr_w >= 160 and gpu.gpu_info
        if two_col:
            left_w = scr_w // 2 - 1
            right_x = scr_w // 2 + 1
            right_w = scr_w - right_x - 1
        else:
            left_w = scr_w - 2
            right_x = 0
            right_w = scr_w - 2

        bar_w = max(5, min(25, left_w - 55))
        spk_w = max(5, min(20, left_w - 60))

        # ─────────────── Title ───────────────
        row = 0
        gen_str = f" [{plat.gen.upper()}]" if plat.gen != "unknown" else ""
        title = f"AMD EPYC DF & PCIe + GPU Monitor{gen_str}"
        st = "PAUSED" if paused else "LIVE"
        sa(stdscr, row, 1, f" {title} ", H)
        sa(stdscr, row, len(title) + 4, f" [{st}] ", A if paused else V)
        row += 1
        sa(stdscr, row, 2, "q:quit p:pause r:remote z:hide-zero", D)
        row += 2

        # ─────────────── LEFT PANEL ───────────────

        # ── DF Fabric Links ──
        draw_hdr(stdscr, row, 0, "DF Fabric Links (xGMI/Inter-CCD)", left_w, H)
        row += 1
        total_link = 0
        shown = 0
        for i in range(plat.num_links):
            k = plat.link_event(i)
            bw = dfd.get(k, 0)
            total_link += bw
            hl = dfh.get(k, [])
            ever = any(v > 0 for v in hl) if hl else False
            if hide_zero and bw == 0 and not ever:
                continue
            if row >= scr_h - 2:
                break
            shown += 1
            mx = auto_max(hl, 50e9)
            sa(stdscr, row, 2, f"L{i}:", T)
            sa(stdscr, row, 6, hbar(bw, mx, bar_w), B)
            sa(stdscr, row, 7+bar_w, fmt_bw(bw),
               A if bw > mx*0.7 else V)
            sa(stdscr, row, 20+bar_w, sparkline(hl, spk_w), S)
            row += 1
        if shown == 0 and hide_zero:
            sa(stdscr, row, 3, "(idle)", D)
            row += 1
        sa(stdscr, row, 2, "Tot:", T|curses.A_BOLD)
        sa(stdscr, row, 7+bar_w, fmt_bw(total_link), V|curses.A_BOLD)
        row += 2

        # ── PCIe IO ──
        if row < scr_h - 8:
            lbl = plat.io_label
            draw_hdr(stdscr, row, 0,
                     f"PCIe {lbl} (upstream DMA)", left_w, H)
            row += 1
            hb = max(3, bar_w // 2)
            for i in range(plat.num_io):
                if row >= scr_h - 3: break
                rk = plat.io_read_event(i)
                wk = plat.io_write_event(i)
                rb, wb = dfd.get(rk, 0), dfd.get(wk, 0)
                rhl, whl = dfh.get(rk, []), dfh.get(wk, [])
                devs = io_devs.get(i, "")
                ml = min(left_w - 12, 40)
                if len(devs) > ml: devs = devs[:ml-2]+".."
                sa(stdscr, row, 2, f"{lbl}{i}", T|curses.A_BOLD)
                sa(stdscr, row, 2 + len(lbl) + 2, f"[{devs}]", D)
                row += 1
                if row >= scr_h - 2: break
                rmx, wmx = auto_max(rhl, 64e9), auto_max(whl, 64e9)
                sa(stdscr, row, 3, "R:", T)
                sa(stdscr, row, 6, hbar(rb, rmx, hb), B)
                sa(stdscr, row, 7+hb, fmt_bw(rb), V)
                o = 21+hb
                sa(stdscr, row, o, "W:", T)
                sa(stdscr, row, o+3, hbar(wb, wmx, hb), B)
                sa(stdscr, row, o+4+hb, fmt_bw(wb), V)
                row += 1

            if show_remote and row < scr_h - 8:
                row += 1
                sa(stdscr, row, 2,
                   f"Remote {lbl} (via xGMI):", T|curses.A_BOLD)
                row += 1
                for i in range(plat.num_io):
                    if row >= scr_h - 2: break
                    rk = plat.rem_io_read_event(i)
                    wk = plat.rem_io_write_event(i)
                    rb, wb = dfd.get(rk, 0), dfd.get(wk, 0)
                    sa(stdscr, row, 3, f"{lbl}{i} R:", T)
                    sa(stdscr, row, 13, fmt_bw(rb), V)
                    sa(stdscr, row, 26, "W:", T)
                    sa(stdscr, row, 29, fmt_bw(wb), V)
                    row += 1
            row += 1

        # ── Network ──
        if row < scr_h - 5 and net.interfaces:
            draw_hdr(stdscr, row, 0, "Network I/O", left_w, H)
            row += 1
            nb = max(3, bar_w // 2)
            for ifc in net.interfaces:
                if row >= scr_h - 2: break
                nd = net.latest.get(ifc, {"rx":0, "tx":0})
                rx, tx = nd["rx"], nd["tx"]
                nhr = list(net.history[ifc]["rx"]) if ifc in net.history else []
                nht = list(net.history[ifc]["tx"]) if ifc in net.history else []
                sa(stdscr, row, 2, f"{ifc:<14s}", T)
                sa(stdscr, row, 17, "R:", T)
                sa(stdscr, row, 20, hbar(rx, auto_max(nhr, 1e9), nb), B)
                sa(stdscr, row, 21+nb, fmt_bw(rx), V)
                o = 35+nb
                sa(stdscr, row, o, "T:", T)
                sa(stdscr, row, o+3, hbar(tx, auto_max(nht, 1e9), nb), B)
                sa(stdscr, row, o+4+nb, fmt_bw(tx), V)
                row += 1
            row += 1

        # ── Summary ──
        if row < scr_h - 5:
            draw_hdr(stdscr, row, 0, "Summary", left_w, H)
            row += 1
            tr = sum(dfd.get(plat.io_read_event(i), 0)
                     for i in range(plat.num_io))
            tw = sum(dfd.get(plat.io_write_event(i), 0)
                     for i in range(plat.num_io))
            ti = sum(dfd.get(plat.cfi_event(i), 0)
                     for i in range(plat.num_cfi_effective))
            tgr = sum(gd.get(i, {}).get("rxpci", 0)
                      for i in range(len(gpu.gpu_info)))
            tgt = sum(gd.get(i, {}).get("txpci", 0)
                      for i in range(len(gpu.gpu_info)))
            lbl = plat.io_label
            cfi_lbl = "CFI" if plat.gen == "turin" else "INF"
            sa(stdscr, row, 2,
               f"Fabric: {fmt_bw(total_link)}  {cfi_lbl}: {fmt_bw(ti)}", V)
            row += 1
            sa(stdscr, row, 2,
               f"{lbl}: R {fmt_bw(tr)} W {fmt_bw(tw)}", V)
            row += 1
            if gpu.gpu_info:
                sa(stdscr, row, 2,
                   f"GPU PCIe: RX {tgr:5d} TX {tgt:5d} MB/s", V)
                row += 1

        # ── Divider for two-column mode ──
        if two_col:
            div_x = scr_w // 2
            for r in range(0, scr_h):
                sa(stdscr, r, div_x, "│", D)

        # ─────────────── RIGHT PANEL: GPU Dashboard ───────────────
        if gpu.gpu_info:
            gpu_start_row = 0 if two_col else row + 1
            x0 = right_x if two_col else 0
            pw = right_w if two_col else scr_w - 2  # panel width

            gr = gpu_start_row

            # Panel header
            draw_hdr(stdscr, gr, x0,
                     "GPU Utilization & Bottleneck Analysis", x0+pw, H)
            gr += 1

            # Legend
            sa(stdscr, gr, x0+1, "SM", A)
            sa(stdscr, gr, x0+4, "=compute  ", D)
            sa(stdscr, gr, x0+14, "MEM", A)
            sa(stdscr, gr, x0+18, "=membw  ", D)
            sa(stdscr, gr, x0+26, " MEM BOUND ", TAG_MEM)
            sa(stdscr, gr, x0+38, " PCIe BOUND ", TAG_PCIE)
            sa(stdscr, gr, x0+51, " IDLE/OK ", TAG_OK)
            gr += 2

            # Per-GPU bars
            gb = max(5, min(20, pw - 55))   # bar width for SM/MEM
            spk_g = max(5, min(15, pw - 65))  # sparkline width

            for idx, name, bus_id, vram_mb, pwr_lim, sm_max, mem_max in gpu.gpu_info:
                if gr >= scr_h - 1:
                    break
                g = gd.get(idx, {})
                ghi = gh.get(idx, {})

                sm_pct = g.get("sm", 0)
                mem_pct = g.get("mem", 0)
                enc_pct = g.get("enc", 0)
                dec_pct = g.get("dec", 0)
                rxpci = g.get("rxpci", 0)
                txpci = g.get("txpci", 0)
                pwr = g.get("pwr", 0)
                gtemp = g.get("gtemp", 0)
                fb_mb = g.get("fb", 0)

                sm_h = ghi.get("sm", [])
                mem_h = ghi.get("mem", [])
                pwr_h = ghi.get("pwr", [])

                short_bus = bus_id.replace("00000000:", "")

                # Bottleneck detection
                tag = ""
                tag_attr = TAG_OK
                if sm_pct > 5 or mem_pct > 5:  # GPU is doing something
                    if sm_pct < 50 and mem_pct >= 70:
                        tag = " MEM BOUND "
                        tag_attr = TAG_MEM
                    elif sm_pct < 50 and rxpci + txpci > 100:
                        tag = " PCIe BOUND "
                        tag_attr = TAG_PCIE
                    elif sm_pct >= 50 and mem_pct >= 80:
                        tag = " SATURATED "
                        tag_attr = TAG_MEM
                    elif sm_pct >= 70:
                        tag = " COMPUTE "
                        tag_attr = TAG_OK
                    else:
                        tag = " OK "
                        tag_attr = TAG_OK

                # Line 1: GPU header + power/temp/vram
                vram_g = fb_mb / 1024.0
                vram_tot = vram_mb / 1024.0
                pwr_pct = int(pwr / pwr_lim * 100) if pwr_lim > 0 else 0
                sa(stdscr, gr, x0+1,
                   f"GPU{idx}", T|curses.A_BOLD)
                sa(stdscr, gr, x0+5,
                   f"[{short_bus}]", D)
                sa(stdscr, gr, x0+17,
                   f"{pwr:3.0f}/{pwr_lim}W", pct_color(pwr_pct))
                sa(stdscr, gr, x0+29,
                   f"{gtemp:2d}°C", A if gtemp >= 80 else V)
                sa(stdscr, gr, x0+35,
                   f"VRAM:{vram_g:5.1f}/{vram_tot:.0f}G", V)
                sa(stdscr, gr, x0+52,
                   f"ENC:{enc_pct:2d}% DEC:{dec_pct:2d}%",
                   V if enc_pct + dec_pct > 0 else D)
                if tag:
                    tag_x = x0 + pw - len(tag) - 1
                    if tag_x > x0 + 68:
                        sa(stdscr, gr, tag_x, tag, tag_attr)
                gr += 1
                if gr >= scr_h - 1: break

                # Line 2: SM bar + sparkline
                sa(stdscr, gr, x0+2, "SM :", T)
                sa(stdscr, gr, x0+6, pct_bar(sm_pct, gb),
                   A if sm_pct >= 80 else B)
                sa(stdscr, gr, x0+7+gb,
                   f"{sm_pct:3d}%", pct_color(sm_pct))
                sa(stdscr, gr, x0+12+gb,
                   sparkline_pct(sm_h, spk_g), S)
                # PCIe on same line
                pcie_x = x0 + 14 + gb + spk_g
                sa(stdscr, gr, pcie_x,
                   f"PCIe RX:{rxpci:5d} TX:{txpci:5d} MB/s", V)
                gr += 1
                if gr >= scr_h - 1: break

                # Line 3: MEM bar + sparkline
                sa(stdscr, gr, x0+2, "MEM:", T)
                sa(stdscr, gr, x0+6, pct_bar(mem_pct, gb),
                   A if mem_pct >= 80 else B)
                sa(stdscr, gr, x0+7+gb,
                   f"{mem_pct:3d}%", pct_color(mem_pct))
                sa(stdscr, gr, x0+12+gb,
                   sparkline_pct(mem_h, spk_g), S)
                # Power sparkline on same line
                pwr_x = x0 + 14 + gb + spk_g
                sa(stdscr, gr, pwr_x,
                   f"Pwr: {sparkline(pwr_h, min(10, spk_g))}",
                   S)
                gr += 1
                if gr >= scr_h - 1: break

                # Separator line
                sa(stdscr, gr, x0+1, "·" * min(pw - 2, 78), D)
                gr += 1

            # ── GPU Totals ──
            if gr < scr_h - 3:
                gr += 1
                draw_hdr(stdscr, gr, x0, "GPU Totals", x0+pw, H)
                gr += 1
                n = len(gpu.gpu_info)
                avg_sm = sum(gd.get(i, {}).get("sm", 0) for i in range(n)) / max(n, 1)
                avg_mem = sum(gd.get(i, {}).get("mem", 0) for i in range(n)) / max(n, 1)
                tot_pwr = sum(gd.get(i, {}).get("pwr", 0) for i in range(n))
                tot_vram = sum(gd.get(i, {}).get("fb", 0) for i in range(n)) / 1024.0
                tot_rx = sum(gd.get(i, {}).get("rxpci", 0) for i in range(n))
                tot_tx = sum(gd.get(i, {}).get("txpci", 0) for i in range(n))
                max_pwr = sum(gi[4] for gi in gpu.gpu_info)
                max_vram = sum(gi[3] for gi in gpu.gpu_info) / 1024.0

                sa(stdscr, gr, x0+1,
                   f"Avg SM: {avg_sm:5.1f}%  Avg MEM: {avg_mem:5.1f}%  "
                   f"Power: {tot_pwr:.0f}/{max_pwr}W  "
                   f"VRAM: {tot_vram:.1f}/{max_vram:.0f}G", V)
                gr += 1
                sa(stdscr, gr, x0+1,
                   f"PCIe total: RX {tot_rx:6d} MB/s  TX {tot_tx:6d} MB/s  "
                   f"({n} GPUs)", V)

                # Overall bottleneck summary
                gr += 1
                if avg_sm > 5 or avg_mem > 5:
                    if avg_sm < 40 and avg_mem > 60:
                        sa(stdscr, gr, x0+1,
                           " >> MEMORY BANDWIDTH BOTTLENECK << ", TAG_MEM)
                    elif avg_sm < 40 and tot_rx + tot_tx > n * 100:
                        sa(stdscr, gr, x0+1,
                           " >> PCIe BANDWIDTH BOTTLENECK << ", TAG_PCIE)
                    elif avg_sm > 70 and avg_mem > 70:
                        sa(stdscr, gr, x0+1,
                           " >> FULLY SATURATED (good) << ", TAG_OK)
                    elif avg_sm > 60:
                        sa(stdscr, gr, x0+1,
                           " >> COMPUTE BOUND (good) << ", TAG_OK)

        # Bottom bar
        sa(stdscr, scr_h-1, 0, "─"*min(scr_w-1, 300), H)

        stdscr.refresh()


# ─── Main ────────────────────────────────────────────────────────────────────

def main():
    errors = check_prerequisites()
    if errors:
        for e in errors:
            print(f"ERROR: {e}", file=sys.stderr)
        print("\nUsage: sudo python3 amd_fabric_monitor.py", file=sys.stderr)
        sys.exit(1)

    print("Detecting platform...")
    plat = DFPlatform()
    print(f"  Detected: {plat.gen.upper()} "
          f"({plat.num_links} links, {plat.num_io} {plat.io_label} ports, "
          f"{plat.num_cfi_effective} CFI/INF)")

    print("Discovering PCIe topology...")
    io_devs = discover_pcie_topology(plat)
    for i, devs in sorted(io_devs.items()):
        print(f"  {plat.io_label}{i}: {devs}")

    df_coll = PerfDFCollector(plat)
    gpu_coll = GpuCollector()
    net_stats = NetStats()

    print(f"Starting perf with {len(df_coll.events)} DF events...")
    df_coll.start()
    gpu_coll.start()
    print(f"Found {len(gpu_coll.gpu_info)} GPUs, "
          f"{len(net_stats.interfaces)} NICs")
    if gpu_coll.gpu_info:
        gi = gpu_coll.gpu_info[0]
        print(f"  GPU: {gi[1]}  VRAM: {gi[3]}MB  TDP: {gi[4]}W  "
              f"SM max: {gi[5]}MHz  MEM max: {gi[6]}MHz")
    print("Waiting for first sample...")
    time.sleep(1.5)
    net_stats.sample()

    def cleanup():
        df_coll.stop()
        gpu_coll.stop()

    signal.signal(signal.SIGTERM, lambda *a: (cleanup(), sys.exit(0)))

    try:
        curses.wrapper(
            lambda s: draw_ui(s, plat, df_coll, gpu_coll, net_stats, io_devs))
    finally:
        cleanup()


if __name__ == "__main__":
    main()
