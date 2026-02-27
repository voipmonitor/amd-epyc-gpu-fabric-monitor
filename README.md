# amd-epyc-gpu-fabric-monitor

Real-time ncurses monitor for AMD EPYC Data Fabric (xGMI), PCIe IOM bandwidth, and NVIDIA GPU utilization with bottleneck detection.

Built for multi-GPU servers with AMD EPYC CPUs (Genoa/Turin/Bergamo) where you need to understand interconnect and GPU utilization at a glance.

![Python](https://img.shields.io/badge/python-3.10+-blue)
![License](https://img.shields.io/badge/license-MIT-green)

## What it monitors

### Left Panel: AMD Data Fabric & PCIe

| Metric | Source | Description |
|--------|--------|-------------|
| **DF Fabric Links** | `amd_df` PMU via `perf stat` | xGMI / inter-CCD outbound bandwidth (8 links) |
| **PCIe IOM** | `amd_df` PMU | Per-IOM upstream DMA read/write (4 IOMs per socket) |
| **Remote IOM** | `amd_df` PMU | Cross-socket PCIe traffic via xGMI (toggle with `r`) |
| **Network I/O** | `/sys/class/net/*/statistics/` | Per-interface RX/TX throughput |

### Right Panel: GPU Dashboard (requires terminal >= 160 columns)

| Metric | Source | Description |
|--------|--------|-------------|
| **SM %** | `nvidia-smi dmon` | Streaming Multiprocessor utilization (compute activity) |
| **MEM %** | `nvidia-smi dmon` | Memory bandwidth utilization (HBM bus activity) |
| **PCIe RX/TX** | `nvidia-smi dmon` | Per-GPU PCIe throughput in MB/s |
| **Power** | `nvidia-smi dmon` | Current draw vs TDP |
| **Temperature** | `nvidia-smi dmon` | GPU core temperature |
| **VRAM** | `nvidia-smi dmon` | Framebuffer usage |
| **ENC/DEC** | `nvidia-smi dmon` | Video encoder/decoder utilization |

### Bottleneck Detection

The tool automatically detects and color-codes bottleneck conditions per GPU:

| Tag | Color | Condition | Meaning |
|-----|-------|-----------|---------|
| `MEM BOUND` | Red | SM < 50%, MEM >= 70% | GPU is starved for data from HBM |
| `PCIe BOUND` | Yellow | SM < 50%, PCIe > 100 MB/s | GPU is waiting for data over PCIe |
| `SATURATED` | Red | SM >= 50%, MEM >= 80% | Both compute and memory at limit |
| `COMPUTE` | Green | SM >= 70% | GPU is compute-bound (good) |

## Requirements

- **Linux** with kernel 5.x+ (perf support for AMD uncore PMU)
- **AMD EPYC** CPU (Genoa, Turin, Bergamo, or newer)
- **Root privileges** (for `perf stat` and `modprobe`)
- **perf** (`linux-tools` package)
- **Python 3.10+** (uses only stdlib: `curses`, `subprocess`, `threading`)
- **Optional**: `nvidia-smi` for GPU monitoring (NVIDIA driver required)

### Kernel module

The `amd_uncore` kernel module must be loadable. The tool loads it automatically via `modprobe amd_uncore`.

Verify availability:
```bash
modprobe amd_uncore
ls /sys/bus/event_source/devices/amd_df
```

## Installation

```bash
git clone https://github.com/voipmonitor/amd-epyc-gpu-fabric-monitor.git
cd amd-epyc-gpu-fabric-monitor
```

No dependencies to install. Single-file Python script using only stdlib.

## Usage

```bash
sudo python3 amd_fabric_monitor.py
```

### Keyboard controls

| Key | Action |
|-----|--------|
| `q` | Quit |
| `p` | Pause/resume updates |
| `r` | Toggle remote socket IOM display (cross-socket xGMI traffic) |
| `z` | Hide/show zero-traffic fabric links |

### Terminal size

- **Minimum**: 80 columns (left panel only)
- **Recommended**: 160+ columns (two-column layout with GPU dashboard)
- Height: 50+ rows for 8 GPUs

## How it works

### AMD Data Fabric counters

Uses `perf stat -I 1000` with `amd_df` PMU events to sample hardware counters at 1-second intervals. Each "beat" on the Data Fabric = 32 bytes (AMD Zen4/Zen5).

Events monitored:
- `local_socket_outbound_data_beats_link{0-7}` -- xGMI/fabric link bandwidth
- `local_socket_upstream_{read,write}_beats_iom{0-3}` -- PCIe IOM DMA bandwidth
- `remote_socket_upstream_{read,write}_beats_iom{0-3}` -- cross-socket PCIe traffic
- `local_socket_inf{0-1}_outbound_data_beats_ccm{0-7}` -- inter-socket fabric interface

### PCIe IOM to device mapping

AMD EPYC Genoa has 4 I/O Masters (IOMs) per socket, each serving a range of PCIe bus numbers:

| IOM | Bus range | Typical devices |
|-----|-----------|-----------------|
| IOM0 | 00-3F | GPUs, NICs |
| IOM1 | 40-7F | GPUs |
| IOM2 | 80-BF | GPUs |
| IOM3 | C0-FF | GPUs, NVMe, SAS |

The tool auto-discovers the actual topology via `lspci`.

### GPU metrics

Uses `nvidia-smi dmon -s utpm` for continuous 1-second sampling of all GPU metrics in a single stream. No polling overhead.

### Understanding SM% vs MEM% for bottleneck analysis

| SM% | MEM% | Power | Diagnosis |
|-----|------|-------|-----------|
| High | High | High (~TDP) | Fully utilized (ideal) |
| High | High | Low (~50% TDP) | Alternating compute/communication phases (typical for multi-GPU TP) |
| High | Low | Low | Kernels are latency-bound (waiting for memory or PCIe) |
| Low | High | Medium | Memory bandwidth bottleneck |
| Low | Low | Low | GPU idle or severely underutilized |

**Important**: SM% is a *time* metric, not a *throughput* metric. SM=99% means a kernel is running 99% of the time, but doesn't indicate how efficiently the SMs are utilized. Check power draw for actual compute intensity.

## Example output

```
 AMD EPYC DF & PCIe + GPU Monitor  [LIVE]
 q:quit p:pause r:remote z:hide-zero

── DF Fabric Links (xGMI/Inter-CCD) ────────────────
 L0: ██████░░░░░░░░░░░░  65.5 MB/s  ▁▂▃▅▆█▇▅▃▂
 L1: ██░░░░░░░░░░░░░░░░  27.9 MB/s  ▁▁▂▃▂▁▁▁▁▁
 L2: ██████░░░░░░░░░░░░  64.2 MB/s  ▁▂▃▅▆█▇▅▃▂
 L3: ████░░░░░░░░░░░░░░  36.5 MB/s  ▁▁▂▃▃▂▁▁▁▁
 Tot:                   194.1 MB/s

── PCIe IOM (upstream DMA) ──────────────────────────
 IOM0 [nGPU(01:00.0) NIC(02:00.0) nGPU(21:00.0)]
   R: ░░░  30.0 KB/s  W: █░░  254.0 KB/s
 IOM1 [nGPU(41:00.0) nGPU(61:00.0) BMC(63:00.0)]
   R: ░░░     0  B/s  W: ░░░     0  B/s
 ...
                              │
── GPU Utilization ──────────────────────────────
 SM =compute   MEM =membw   MEM BOUND  PCIe BOUND

 GPU0 [01:00.0]  295/600W  55°C  VRAM: 94.6/96G
   SM : ████████████████████  99%  ▇▇▇▇▇▇▇▇▇▇
   MEM: ██████████░░░░░░░░░░  51%  ▅▅▅▅▅▅▅▅▅▅
 ··············································
 GPU1 [21:00.0]  297/600W  55°C  VRAM: 94.8/96G
   SM : ████████████████████  99%  ▇▇▇▇▇▇▇▇▇▇
   MEM: ██████████░░░░░░░░░░  51%  ▅▅▅▅▅▅▅▅▅▅
```

## Tested on

- AMD EPYC 9554 (Genoa, Zen4) dual-socket
- 8x NVIDIA RTX PRO 6000 Blackwell (PCIe Gen5 x16, no NVLink)
- Ubuntu 24.04 with kernel 6.17
- Python 3.12

Should work on any AMD EPYC system with `amd_uncore` PMU support. GPU panel requires NVIDIA GPUs with `nvidia-smi`.

## License

MIT
