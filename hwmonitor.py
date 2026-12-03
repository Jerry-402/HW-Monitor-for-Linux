#!/usr/bin/env python3
"""
HW Monitor
==========
A lightweight, HWInfo-style hardware sensor monitor for Linux, built with
Qt6 (PySide6) so it's a native citizen on KDE Plasma - same toolkit as
Plasma itself, System Settings, Dolphin, etc. Tested on CachyOS (Arch-based)
running Plasma, but works on any distro with PySide6 (Debian/Ubuntu/Mint via
apt, Fedora via dnf, Arch/CachyOS via pacman). Missing-dependency messages
auto-detect the local package manager and print the right install command.

Shows a live, expandable tree of sensor readings - CPU, memory (including
DIMM temperatures), GPU, motherboard (voltages / fans / fan duty cycles /
temps via lm-sensors, or straight from sysfs without it), storage, network
and battery - each with Current / Minimum / Maximum / Average columns,
similar to HWInfo's "Sensors" tab.

Double-clicking a numeric sensor row pops out a small, independent live-graph
window for it - you can have several open, just like HWiNFO's floating
sensor graphs. New graphs stack down the left edge of the screen one below
the other, starting a new column when one is full. Graphs include labeled
X (Time) and Y (Value) axes.

Graphs show the exact values under the mouse, min / avg / max for the visible
window, can combine several sensors that share a unit (right-click a sensor >
Add to graph), offer auto / from-zero / fixed Y axes (right-click the graph),
and reopen where they were the next time the app starts.

More, HWiNFO style:
- Right-click a sensor > Customize: rename it, scale it (multiplier and
  offset, e.g. for raw motherboard voltages), set orange/red levels, and get
  a desktop notification when it goes red.
- Admin Sensors: one password prompt for per-core effective clocks (the real
  average clock over each second) and, where the kernel restricts it, CPU power.
- Start Log: record every visible sensor to a CSV file once a second.
- System tray: chosen sensors' values as tray icons, and optionally keep
  running in the tray when the window is closed.
- Overlay: a small always-on-top panel with chosen sensors, for gaming.
- Top Processes: the programs using the most CPU and memory right now.

Theming: because this is a real Qt6 app, it automatically inherits whatever
color scheme, accent color, and widget style you have set in Plasma's System
Settings - no manual theme-file parsing needed. The handful of places that
draw themselves manually (the live-graph windows, category headers, and
warning/critical sensor colors) read their colors from the app's live
QPalette, and refresh immediately via Qt's paletteChanged signal whenever
you change your Plasma theme while the app is running.

Every hardware source is read defensively: if a tool or sysfs path isn't
available, that category (or row) is simply skipped rather than crashing.
"""

import shutil
import sys


def _detect_package_manager():
    """Best-effort detection of the system package manager, so dependency
    hints can be accurate on Arch/CachyOS (pacman), Debian/Ubuntu/Mint
    (apt), and Fedora (dnf) alike."""
    for pm in ("pacman", "apt", "dnf", "zypper"):
        if shutil.which(pm):
            return pm
    return None


PKG_MANAGER = _detect_package_manager()


def install_cmd(pacman=None, apt=None, dnf=None):
    """Returns a ready-to-run install command for the detected package
    manager. If none of the known ones were found, lists every option we
    have so the message is still useful."""
    if PKG_MANAGER == "pacman" and pacman:
        return f"sudo pacman -S {pacman}"
    if PKG_MANAGER == "apt" and apt:
        return f"sudo apt install {apt}"
    if PKG_MANAGER == "dnf" and dnf:
        return f"sudo dnf install {dnf}"
    options = []
    if pacman:
        options.append(f"sudo pacman -S {pacman}")
    if apt:
        options.append(f"sudo apt install {apt}")
    if dnf:
        options.append(f"sudo dnf install {dnf}")
    return " / ".join(options)


try:
    from PySide6 import QtCore, QtGui, QtWidgets
    from PySide6.QtCore import Qt
except ImportError as exc:
    sys.exit(
        "HW Monitor needs PySide6 (the official Qt6 bindings for Python).\n"
        "Install it with:\n"
        f"    {install_cmd(pacman='pyside6', apt='python3-pyside6', dnf='python3-pyside6')}\n"
        "If your distribution doesn't package PySide6, use a virtual environment and:\n"
        "    pip install PySide6\n"
        f"\n(underlying error: {exc})"
    )

import bisect
import collections
import csv
import glob
import html
import json
import math
import os
import re
import secrets
import shlex
import subprocess
import threading
import time
import traceback

try:
    import psutil
except ImportError:
    psutil = None
    print(
        "Note: psutil is not installed, so CPU / memory / storage / network / "
        "battery readings will be unavailable.\n"
        f"Install it with: {install_cmd(pacman='python-psutil', apt='python3-psutil', dnf='python3-psutil')}",
        file=sys.stderr,
    )

# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------

def run(cmd, timeout=2):
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        if result.returncode == 0:
            return result.stdout
    except Exception:
        pass
    return None


def read_sysfs(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except Exception:
        return None


def safe_int(value, default=0):
    """int() for text read from the kernel, where 'N/A', '' or 'max' do turn up."""
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def plain_tip(text):
    """Tooltip text that is always shown literally. Qt would otherwise render
    any HTML found in a hardware-supplied string (a drive model, a Wi-Fi name)."""
    return "<p style='white-space:pre-wrap'>" + html.escape(str(text)) + "</p>"


def find_pkexec():
    """The polkit launcher, preferring the system's own copy over whatever
    happens to come first on the user's PATH."""
    for path in ("/usr/bin/pkexec", "/bin/pkexec"):
        if os.access(path, os.X_OK):
            return path
    return shutil.which("pkexec")


# Network interfaces that come and go constantly (one per container, bridge
# per Docker network, ...). Showing them would pile up dead rows forever.
NOISY_NIC_PREFIXES = ("lo", "veth", "docker", "br-", "virbr", "vnet", "cali", "cni", "flannel", "lxc", "podman", "ifb")


def nic_is_noise(name):
    return name == "lo" or name.startswith(NOISY_NIC_PREFIXES)


def fmt(value, unit, decimals=1):
    if value is None:
        return "-"
    if isinstance(value, float):
        return f"{value:.{decimals}f} {unit}".strip()
    return f"{value} {unit}".strip()


def read_uptime_seconds():
    """Seconds since boot. /proc/uptime counts time spent suspended too."""
    raw = read_sysfs("/proc/uptime")
    try:
        value = float(raw.split()[0])
        if math.isfinite(value) and value >= 0:
            return value
    except (AttributeError, IndexError, ValueError):
        pass
    if psutil:
        try:
            return time.time() - psutil.boot_time()
        except Exception:
            pass
    return None


def fmt_uptime(seconds):
    """3d 04:12:09, or 04:12:09 when under a day. Fixed-width fields so the
    summary card doesn't jiggle as the digits change."""
    seconds = int(seconds)
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    clock = f"{hours:02d}:{minutes:02d}:{secs:02d}"
    return f"{days}d {clock}" if days else clock


def get_hardware_names():
    names = {
        "cpu": "Processor",
        "mem": "Memory",
        "gpu": "Graphics",
        "mobo": "Motherboard",
        "net": "Network"
    }
    
    try:
        with open("/proc/cpuinfo") as f:
            for line in f:
                if line.lower().startswith("model name"):
                    names["cpu"] = line.split(":", 1)[1].strip()
                    break
    except Exception:
        pass

    vendor = read_sysfs("/sys/class/dmi/id/board_vendor")
    name = read_sysfs("/sys/class/dmi/id/board_name")
    if vendor and name:
        names["mobo"] = f"Motherboard [{vendor} {name}]"
    elif name:
        names["mobo"] = f"Motherboard [{name}]"

    total_gb = 0
    if psutil:
        try:
            vm = psutil.virtual_memory()
            total_gb = vm.total / (1024**3)
            names["mem"] = f"Memory [{total_gb:.0f} GB]"
        except Exception:
            pass

    try:
        out = run(["dmidecode", "-t", "memory"], timeout=2)
        if out:
            manufacturer = re.search(r"Manufacturer:\s*(.+)", out)
            part = re.search(r"Part Number:\s*(.+)", out)
            if manufacturer and part:
                m = manufacturer.group(1).strip()
                p = part.group(1).strip()
                if m not in ("Unknown", "None", "") and p not in ("Unknown", "None", ""):
                    names["mem"] = f"Memory [{m} {p} ({total_gb:.0f} GB)]"
    except Exception:
        pass

    lspci = run(["lspci"])
    if lspci:
        for line in lspci.splitlines():
            lower_line = line.lower()
            if "vga compatible controller" in lower_line or "3d controller" in lower_line or "display controller" in lower_line:
                gpu_name = re.sub(r'^.*controller: ', '', line)
                gpu_name = re.sub(r'\s*\(rev.*\)$', '', gpu_name).strip()
                if gpu_name:
                    names["gpu"] = f"Graphics [{gpu_name}]"
            elif "ethernet controller" in lower_line or "network controller" in lower_line:
                net_name = re.sub(r'^.*controller: ', '', line)
                net_name = re.sub(r'\s*\(rev.*\)$', '', net_name).strip()
                if net_name:
                    names["net"] = f"Network [{net_name}]"

    return names


# Kernel sysfs locations. Kept as module constants (rather than scattered
# string literals) so the discovery code below can be tested against a fake
# tree, and so there's one place to look when a path moves between kernels.
SYS_BLOCK = "/sys/block"
SYS_CLASS_BLOCK = "/sys/class/block"
SYS_CLASS_HWMON = "/sys/class/hwmon"
SYS_CLASS_THERMAL = "/sys/class/thermal"
SYS_CLASS_DRM = "/sys/class/drm"
SYS_CLASS_DEVFREQ = "/sys/class/devfreq"
SYS_CLASS_NVME = "/sys/class/nvme"
SYS_PCI_DEVICES = "/sys/bus/pci/devices"
SYS_POWERCAP = "/sys/class/powercap"

# Whole-disk names we treat as drives: SATA/SAS/USB (sd), legacy IDE (hd),
# virtio and Xen virtual disks (vd/xvd), NVMe namespaces, and SD/eMMC cards
# (mmcblk, but not their boot0/boot1/rpmb pseudo-devices).
DRIVE_RE = re.compile(r"^(sd[a-z]+|hd[a-z]+|vd[a-z]+|xvd[a-z]+|nvme\d+n\d+|mmcblk\d+)$")


def drive_model(base):
    """Human-readable model name for a whole-disk device like 'sda'."""
    model = read_sysfs(f"{SYS_BLOCK}/{base}/device/model")
    if not model and base.startswith("nvme"):
        model = read_sysfs(f"{SYS_CLASS_NVME}/{re.sub(r'n[0-9]+$', '', base)}/model")
    if not model and base.startswith("mmcblk"):
        name = read_sysfs(f"{SYS_BLOCK}/{base}/device/name")
        kind = read_sysfs(f"{SYS_BLOCK}/{base}/device/type")  # "SD" or "MMC"
        model = f"{kind} card {name}" if kind and name else name
    if not model and base.startswith(("vd", "xvd")):
        model = "Virtual disk"
    return (model or base).strip()


def _resolve_disks(name, depth=0):
    """Whole-disk names underneath a block device, following partitions and
    stacked devices (LVM, LUKS/dm-crypt, md RAID) down to the real disks."""
    if depth > 8:
        return []
    sys_path = os.path.realpath(f"{SYS_CLASS_BLOCK}/{name}")
    if not os.path.isdir(sys_path):
        return []
    if os.path.exists(os.path.join(sys_path, "partition")):
        sys_path = os.path.dirname(sys_path)  # a partition lives inside its disk's directory
        name = os.path.basename(sys_path)
    slaves = os.path.join(sys_path, "slaves")
    if os.path.isdir(slaves):
        found = []
        for slave in sorted(os.listdir(slaves)):
            for disk in _resolve_disks(slave, depth + 1):
                if disk not in found:
                    found.append(disk)
        if found:
            return found
    return [name]


def base_disks_for_device(device):
    """Physical disk(s) behind a mounted device path such as /dev/nvme0n1p2,
    /dev/mapper/luks-... or /dev/md0. First entry is the primary disk."""
    try:
        return _resolve_disks(os.path.basename(os.path.realpath(device)))
    except Exception:
        return []


def get_storage_groups():
    groups = {}
    try:
        for base in sorted(os.listdir(SYS_BLOCK)):
            if DRIVE_RE.match(base):
                groups.setdefault(drive_model(base), []).append(base)
    except Exception:
        pass

    group_list = list(groups.items())

    # Put the drive holding "/" first
    if psutil:
        try:
            for part in psutil.disk_partitions(all=False):
                if part.mountpoint == "/":
                    root_disks = base_disks_for_device(part.device)
                    for i, (model, devs) in enumerate(group_list):
                        if root_disks and root_disks[0] in devs:
                            group_list.insert(0, group_list.pop(i))
                            break
                    break
        except Exception:
            pass

    return group_list


# --------------------------------------------------------------------------
# Motherboard sensor chips (hwmon)
# --------------------------------------------------------------------------

# Chips that other categories already show (CPU, GPU, drives), so the
# Motherboard list doesn't repeat them. Memory-module sensors are moved to
# the Memory category separately (see dimm_sensor_slot).
MOBO_SKIP_CHIPS = {"coretemp", "k10temp", "zenpower", "amd_energy", "nvme", "drivetemp",
                   "amdgpu", "nouveau", "radeon", "i915", "xe"}

# The board's own monitoring chips: Super I/O chips (Nuvoton, ITE, Winbond,
# Fintek, SMSC), embedded controllers and vendor firmware interfaces.
BOARD_CHIP_RE = re.compile(r"^(nct\d|it8\d|it87|w83|f71|f81|sch5|asusec|asus_ec|asus_wmi_sensors|"
                           r"gigabyte_wmi|dell_smm|thinkpad|applesmc|hp_wmi_sensors)", re.IGNORECASE)

# SMBIOS chassis types for desktop-style cases, where a missing Super I/O
# driver is worth pointing out (on laptops there's usually nothing to load)
DESKTOP_CHASSIS = {3, 4, 5, 6, 7, 13, 15, 16, 17, 23, 24, 35}

# Reading kinds shared by lm-sensors and the kernel: unit, decimals shown,
# and the kernel's sysfs scale (millivolts, millidegrees, microwatts ...)
HWMON_KINDS = {
    "in": ("V", 2, 1000), "fan": ("RPM", 0, 1), "temp": ("°C", 1, 1000),
    "power": ("W", 1, 1_000_000), "curr": ("A", 2, 1000), "humidity": ("%", 0, 1000),
}
GENERIC_FEATURE_RE = re.compile(r"^(in|fan|temp|power|curr|humidity)(\d+)$")
FEATURE_WORDS = {"in": "Voltage in", "fan": "Fan ", "temp": "Temperature ",
                 "power": "Power ", "curr": "Current ", "humidity": "Humidity "}


def chip_prefix(chip_name):
    """'nct6798-isa-0290' -> 'nct6798' (hwmon names never contain '-')."""
    return (chip_name or "").split("-", 1)[0]


def libsensors_name(hwmon, name):
    """The chip name lm-sensors prints for a hwmon device ('nct6798-isa-0290',
    'spd5118-i2c-0-51', 'k10temp-pci-00c3', ...), so readings taken straight
    from sysfs line up with `sensors -j` output. None when unsure."""
    device = os.path.join(hwmon, "device")
    if not os.path.exists(device):
        return f"{name}-virtual-0"
    dev = os.path.realpath(device)
    dev_name = os.path.basename(dev)
    subsystem = os.path.basename(os.path.realpath(os.path.join(dev, "subsystem")))
    if subsystem == "i2c":
        m = re.fullmatch(r"(\d+)-([0-9a-fA-F]{4})", dev_name)
        return f"{name}-i2c-{int(m.group(1))}-{int(m.group(2), 16):02x}" if m else None
    if subsystem == "pci":
        m = re.fullmatch(r"([0-9a-fA-F]{4}):([0-9a-fA-F]{2}):([0-9a-fA-F]{2})\.([0-7])", dev_name)
        if not m:
            return None
        dom, bus, slot, fn = (int(x, 16) for x in m.groups())
        return f"{name}-pci-{(dom << 16) + (bus << 8) + (slot << 3) + fn:04x}"
    if subsystem in ("platform", "of_platform"):
        m = re.fullmatch(r"[a-z0-9_]+\.(\d+)", dev_name)
        return f"{name}-isa-{int(m.group(1)) if m else 0:04x}"
    if subsystem == "acpi":
        m = re.fullmatch(r"[A-Za-z0-9_]+:(\d+)", dev_name)
        return f"{name}-acpi-{int(m.group(1)) if m else 0:x}"
    if subsystem == "hid":
        m = re.fullmatch(r"([0-9a-fA-F]{4}):[0-9a-fA-F]{4}:[0-9a-fA-F]{4}\.([0-9a-fA-F]{4})", dev_name)
        return f"{name}-hid-{int(m.group(1), 16)}-{int(m.group(2), 16):x}" if m else None
    return None


def hwmon_key(path, name, lib):
    """A name for a chip that stays the same across reboots (hwmonN doesn't)."""
    if lib:
        return lib
    device = os.path.join(path, "device")
    where = os.path.basename(os.path.realpath(device)) if os.path.exists(device) else os.path.basename(path)
    return f"{name}-{where}"


def hwmon_chips():
    """Every hardware-monitoring device: [(sysfs path, chip name, lm-sensors name or None)]."""
    chips = []
    try:
        paths = glob.glob(f"{SYS_CLASS_HWMON}/hwmon*")
    except Exception:
        return chips
    for path in sorted(paths, key=lambda p: safe_int(os.path.basename(p)[5:], 10**6)):
        name = read_sysfs(os.path.join(path, "name"))
        if not name:
            continue
        try:
            lib = libsensors_name(path, name)
        except Exception:
            lib = None
        chips.append((path, name, lib))
    return chips


def dimm_sensor_slot(chip_name):
    """(bus, address) when an lm-sensors chip is a memory module's own
    temperature sensor - a DDR5 SPD hub (spd5118) or a DDR4 JC-42.4 sensor at
    the DIMM addresses 0x18-0x1f - otherwise None."""
    m = re.fullmatch(r"(spd5118|jc42)-i2c-(\d+)-([0-9a-fA-F]+)", chip_name or "")
    if not m:
        return None
    kind, bus, addr = m.group(1), int(m.group(2)), int(m.group(3), 16)
    if kind == "spd5118" or 0x18 <= addr <= 0x1f:
        return bus, addr
    return None


def mobo_skips_chip(chip_name):
    return chip_prefix(chip_name).lower() in MOBO_SKIP_CHIPS or dimm_sensor_slot(chip_name) is not None


def chip_display_name(prefix):
    """Readable name for a chip, used to tag rows when several chips report."""
    p = prefix.lower()
    fixed = {"acpitz": "ACPI", "asusec": "ASUS EC", "asus_ec": "ASUS EC", "asus_wmi_sensors": "ASUS WMI",
             "gigabyte_wmi": "Gigabyte WMI", "dell_smm": "Dell SMM", "thinkpad": "ThinkPad EC",
             "applesmc": "Apple SMC", "hp_wmi_sensors": "HP WMI", "spd5118": "DIMM", "jc42": "JC-42 sensor"}
    if p in fixed:
        return fixed[p]
    for start, vendor in (("nct", "Nuvoton"), ("it8", "ITE"), ("w83", "Winbond"),
                          ("f71", "Fintek"), ("f81", "Fintek"), ("sch5", "SMSC")):
        if p.startswith(start):
            return f"{vendor} {prefix.upper()}"
    if p.startswith("pch_"):
        return "Chipset (PCH)"
    if p.startswith("iwlwifi") or re.match(r"^mt7\d+_phy", p) or p.startswith("ath1"):
        return "Wi-Fi"
    if re.match(r"^bat\d", p):
        return "Battery"
    return prefix


def feature_label(feat_name):
    """'in3' -> 'Voltage in3', 'fan2' -> 'Fan 2'; real labels pass through."""
    m = GENERIC_FEATURE_RE.match(feat_name)
    return FEATURE_WORDS[m.group(1)] + m.group(2) if m else feat_name


def sysfs_features(hwmon):
    """A chip's readings straight from sysfs, shaped like lm-sensors output:
    [(feature name, subfeature, value)] in V / °C / RPM / W / A / %. Used when
    the `sensors` tool isn't installed. Unlike lm-sensors, no sensors.conf
    labels or voltage-divider corrections get applied."""
    order = list(HWMON_KINDS)
    found = []
    for path in glob.glob(os.path.join(hwmon, "*_input")):
        m = re.fullmatch(r"([a-z]+)(\d+)_input", os.path.basename(path))
        if not m or m.group(1) not in HWMON_KINDS:
            continue
        kind, n = m.group(1), int(m.group(2))
        raw = read_sysfs(path)
        if raw is None or not raw.lstrip("-").isdigit():
            continue
        base = f"{kind}{n}"
        label = read_sysfs(os.path.join(hwmon, f"{base}_label")) or base
        found.append(((order.index(kind), n), label, f"{base}_input", int(raw) / HWMON_KINDS[kind][2]))
    found.sort()
    return [(label, sub, value) for _, label, sub, value in found]


def pwm_duty(hwmon):
    """{output number: duty cycle %} from a chip's PWM fan-control outputs.
    lm-sensors doesn't report these, but the files are world-readable."""
    duty = {}
    for path in glob.glob(os.path.join(hwmon, "pwm*")):
        m = re.fullmatch(r"pwm(\d+)", os.path.basename(path))
        raw = read_sysfs(path) if m else None
        if raw and raw.isdigit() and int(raw) <= 255:
            duty[int(m.group(1))] = int(raw) / 255 * 100
    return dict(sorted(duty.items()))


def board_driver_hint():
    """What to try when no motherboard sensor chip driver is loaded, tailored
    to the board maker where there's a well-known answer. None on laptops and
    other machines where there's normally nothing extra to load."""
    chassis = safe_int(read_sysfs("/sys/class/dmi/id/chassis_type"), 0)
    vendor = " ".join(v for v in (read_sysfs("/sys/class/dmi/id/board_vendor"),
                                  read_sysfs("/sys/class/dmi/id/sys_vendor")) if v).lower()
    if shutil.which("sensors-detect"):
        detect = "sudo sensors-detect"
    else:
        detect = f"{install_cmd(pacman='lm_sensors', apt='lm-sensors', dnf='lm_sensors')} && sudo sensors-detect"
    if "dell" in vendor:
        return "fan speeds need the Dell SMM driver - try: sudo modprobe dell_smm_hwmon"
    if chassis not in DESKTOP_CHASSIS and chassis not in (0, 1, 2):
        return None
    if "asus" in vendor:
        return ("no sensor chip driver loaded - try: sudo modprobe nct6775 (and asus_ec_sensors "
                f"for VRM / chipset temps on supported boards), or run: {detect}")
    if "gigabyte" in vendor:
        return ("Gigabyte boards use ITE chips the stock it87 driver often won't drive - try: "
                "sudo modprobe gigabyte_wmi (temperatures only), or the out-of-tree it87 driver "
                "(github.com/frankcrawford/it87) for fans and voltages")
    if "micro-star" in vendor:
        return ("no sensor chip driver loaded - try: sudo modprobe nct6775; recent MSI boards need "
                "the out-of-tree nct6687d driver (github.com/Fred78290/nct6687d)")
    return f"no motherboard sensor chip driver loaded - run: {detect}"


# --------------------------------------------------------------------------
# Graphics devices
# --------------------------------------------------------------------------

GPU_VENDOR_SHORT = {"0x10de": "NVIDIA", "0x1002": "AMD", "0x8086": "Intel"}
# Platform (non-PCI) GPUs on ARM boards show up as devfreq devices
SOC_GPU_HINTS = ("gpu", "mali", "kgsl", "v3d", "panfrost", "agx", "adreno")


def _gpu_pci_name(addr, vendor):
    short = GPU_VENDOR_SHORT.get(vendor, "")
    out = run(["lspci", "-mm", "-s", addr])
    if out and out.strip():
        try:
            fields = shlex.split(out.strip().splitlines()[0])  # slot, class, vendor, device, ...
            device = fields[3]
            bracket = re.search(r"\[([^\]]+)\]\s*$", device)
            device = bracket.group(1) if bracket else device
            vend = short or re.sub(r"\s*(\[.*\]|Corporation|Corp\.?|Inc\.?|Ltd\.?).*$", "", fields[2]).strip()
            return f"{vend} {device}".strip()
        except Exception:
            pass
    return f"{short or 'Unknown'} graphics device ({addr})"


def get_gpus():
    """Every graphics device: PCI display controllers (class 0x03xx, which
    includes the '3D controller' class used by laptop discrete GPUs), plus
    devfreq-based GPUs on ARM SoCs."""
    gpus = []
    try:
        cards = {}
        for card in glob.glob(f"{SYS_CLASS_DRM}/card*"):
            if re.search(r"/card\d+$", card):
                cards[os.path.realpath(card + "/device")] = card
        for dev in sorted(glob.glob(f"{SYS_PCI_DEVICES}/*")):
            if not (read_sysfs(dev + "/class") or "").startswith("0x03"):
                continue
            addr = os.path.basename(dev)
            vendor = (read_sysfs(dev + "/vendor") or "").lower()
            driver = os.path.basename(os.path.realpath(dev + "/driver")) if os.path.exists(dev + "/driver") else ""
            gpus.append({
                "addr": addr, "path": dev, "vendor": vendor, "driver": driver,
                "name": _gpu_pci_name(addr, vendor), "card": cards.get(os.path.realpath(dev)),
            })
    except Exception:
        pass
    try:
        for path in sorted(glob.glob(f"{SYS_CLASS_DEVFREQ}/*")):
            base = os.path.basename(path)
            if any(hint in base.lower() for hint in SOC_GPU_HINTS):
                gpus.append({"addr": base, "path": path, "vendor": None, "driver": "",
                             "name": base, "card": None, "devfreq": path})
    except Exception:
        pass
    return gpus


def _first_int(paths):
    for path in paths:
        value = read_sysfs(path)
        if value and value.strip().isdigit():
            return int(value)
    return None


# --------------------------------------------------------------------------
# Sensor value store
# --------------------------------------------------------------------------

# How much graph history to keep per sensor. The pop-out graphs show more
# time the wider you make them (see LiveGraph), so this just needs to exceed
# the widest realistic window: 30 minutes is ~27,000 px of graph at the
# default scale.
HISTORY_SECONDS = 1800

# How long one update round waits for slow hardware before moving on, and how
# long a vanished network/drive row lingers before it is cleaned up.
COLLECT_TIMEOUT = 8
DETAILS_TIMEOUT = 20
PRUNE_AFTER = 900


class SensorStore:
    def __init__(self):
        self.data = {}

    def update(self, sensor_id, label, value, unit, decimals=1):
        if value is None:
            return
        is_text = isinstance(value, str)
        if not is_text and (isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value)):
            return  # NaN/inf would permanently ruin this sensor's min, max and average
        d = self.data.get(sensor_id)
        if d is not None and d["is_text"] != is_text:
            d = None  # the sensor changed kind (text <-> number): start it over instead of mixing the two
        if d is None:
            d = {"unit": unit, "decimals": decimals, "is_text": is_text, "history": collections.deque()}
            if not is_text:
                d.update(min=value, max=value, sum=0.0, n=0)
            self.data[sensor_id] = d
        d["label"] = label
        d["cur"] = value
        if not is_text:
            d["min"] = min(d["min"], value)
            d["max"] = max(d["max"], value)
            d["sum"] += value
            d["n"] += 1
            now = time.time()
            hist = d["history"]
            hist.append((now, value))  # (timestamp, value): the graph's x-axis is real time
            cutoff = now - HISTORY_SECONDS
            while hist and hist[0][0] < cutoff:
                hist.popleft()

    def reset_minmax(self):
        for d in self.data.values():
            if d.get("is_text") or "cur" not in d:
                continue
            d["min"] = d["cur"]
            d["max"] = d["cur"]
            d["sum"] = d["cur"]
            d["n"] = 1
            d["history"] = collections.deque([(time.time(), d["cur"])])

    def row(self, sensor_id):
        d = self.data[sensor_id]
        if d.get("is_text"):
            return (str(d["cur"]), "", "", "")
        avg = d["sum"] / d["n"] if d["n"] else d["cur"]
        dec = d["decimals"]
        return (
            fmt(d["cur"], d["unit"], dec),
            fmt(d["min"], d["unit"], dec),
            fmt(d["max"], d["unit"], dec),
            fmt(avg, d["unit"], dec),
        )

    def get_history(self, sensor_id):
        d = self.data.get(sensor_id)
        if d and not d.get("is_text"):
            return d.get("history", [])
        return []


# --------------------------------------------------------------------------
# Hardware collectors
# --------------------------------------------------------------------------

class AdminHelper:
    """Reads, as root, the two things the kernel only lets root see:

    * the CPU's energy counters (RAPL), on machines where they're
      root-only. That covers most AMD Ryzen systems and recent Intel ones:
      since 2020 the kernel restricts these files because they could be
      used as a side channel to leak secrets.
    * each core's APERF counter, which counts the clock cycles the core
      actually ran. Its change per second is the "effective clock" HWiNFO
      shows: the real average clock over the second, sleep included,
      instead of a single instant snapshot that jumps between idle and boost.

    One polkit password prompt starts a tiny fixed shell loop that prints
    those counters once a second. It is a fixed command run through /bin/sh
    (never a user-writable script), and it ends on its own when this app
    closes, because its output pipe breaks."""

    # APERF is MSR 0xE8; /dev/cpu/N/msr is read in 8-byte records, and
    # record 29 starts at byte 0xE8 (29 * 8 = 232).
    APERF_RECORD = 29

    def __init__(self):
        self.state = "idle"   # idle | starting | running | denied | stopped | failed
        self.watts = {}       # RAPL zone name -> latest watts
        self.clocks = {}      # logical CPU number -> effective clock in MHz
        self._prev = {}
        self._lock = threading.Lock()
        self._proc = None

    @classmethod
    def script(cls):
        return (f'modprobe msr 2>/dev/null; '
                f'while :; do echo "T $(date +%s.%N)"; '
                f'for z in {SYS_POWERCAP}/intel-rapl:?; do '
                f'[ -r "$z/energy_uj" ] && echo "Z $(cat "$z/name") $(cat "$z/energy_uj")"; '
                f'done; '
                f'for c in /dev/cpu/[0-9]*; do '
                f'v=$(dd if="$c/msr" bs=8 count=1 skip={cls.APERF_RECORD} 2>/dev/null | od -An -tu8); '
                f'[ -n "$v" ] && echo "A ${{c##*/}} $v"; '
                f'done; sleep 1; done')

    def start(self):
        if self.state in ("starting", "running"):
            return
        pkexec = find_pkexec()
        if not pkexec:
            self.state = "failed"
            return
        with self._lock:
            self.watts, self.clocks, self._prev = {}, {}, {}
        self.state = "starting"
        try:
            self._proc = subprocess.Popen(
                [pkexec, "/bin/sh", "-c", self.script()],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                text=True, bufsize=1)
        except Exception:
            self.state = "failed"
            return
        threading.Thread(target=self._read_loop, args=(self._proc,), daemon=True).start()

    def feed(self, line, stamp):
        """Handles one line of the root loop's output; returns the timestamp
        to use for the lines that follow (updated by 'T' lines)."""
        parts = line.split()
        if not parts:
            return stamp
        if parts[0] == "T" and len(parts) > 1:
            try:
                return float(parts[1])
            except ValueError:
                return time.time()  # `date` without nanosecond support
        if len(parts) < 3 or not parts[2].isdigit() or parts[0] not in ("Z", "A"):
            return stamp
        self.state = "running"
        key, count = (parts[0], parts[1]), int(parts[2])
        prev = self._prev.get(key)
        self._prev[key] = (count, stamp)
        if prev and stamp > prev[1] and count >= prev[0]:
            rate = (count - prev[0]) / (stamp - prev[1])
            with self._lock:
                if parts[0] == "Z":
                    self.watts[parts[1]] = rate / 1_000_000      # microjoules/s -> W
                elif parts[1].isdigit():
                    self.clocks[int(parts[1])] = rate / 1_000_000  # cycles/s -> MHz
        return stamp

    def _read_loop(self, proc):
        stamp = time.time()
        try:
            for line in proc.stdout:
                stamp = self.feed(line, stamp)
        except (ValueError, OSError):
            pass  # pipe closed by stop()
        code = proc.wait()
        if self.state != "stopped":
            got_data = bool(self._prev)
            self.state = "stopped" if got_data else ("denied" if code in (126, 127) else "failed")

    @property
    def active(self):
        return self.state in ("starting", "running")

    def snapshot(self):
        with self._lock:
            return dict(self.watts)

    def clock_snapshot(self):
        with self._lock:
            return dict(self.clocks)

    def stop(self):
        self.state = "stopped"
        try:
            self._proc.stdout.close()  # the root loop then dies of SIGPIPE at its next write
        except Exception:
            pass


ADMIN_HELPER = AdminHelper()
RAPL_HELPER = ADMIN_HELPER  # older name


class Collectors:
    def __init__(self):
        self.rapl_prev = {}
        self.rapl_helper = RAPL_HELPER
        self.power_status = "unknown"  # ok | helper | needs_admin | unsupported
        self.net_prev = None
        self.net_prev_time = None
        self.disk_prev = {}  # dev -> (io counters, timestamp) for speed deltas
        self.gpu_prev = {}   # per-GPU counters for rate calculations (energy, RC6 residency)
        self._nv_all = None  # (timestamp, lines) cache of one nvidia-smi call covering all GPUs
        self._nvsmi_id_ok = None  # does this nvidia-smi accept -i <pci address>?

    CPU_SYSFS = "/sys/devices/system/cpu"

    @staticmethod
    def _parse_cpu_list(text):
        """Parses sysfs lists like '0,6' or '0-1' into a list of ints."""
        out = []
        for part in (text or "").split(","):
            part = part.strip()
            if "-" in part:
                lo, _, hi = part.partition("-")
                if lo.isdigit() and hi.isdigit():
                    out.extend(range(int(lo), int(hi) + 1))
            elif part.isdigit():
                out.append(int(part))
        return out

    def _cpu_topology(self):
        """Maps logical CPU number -> (physical core index, thread index).
        psutil reports one entry per hardware thread, so on an SMT/
        Hyper-Threading CPU a 6-core chip shows 12 entries. Reading the real
        layout from sysfs lets us label them as Core N / Thread M."""
        if getattr(self, "_topo_cache", None) is not None:
            return self._topo_cache
        cores = {}
        for path in glob.glob(os.path.join(self.CPU_SYSFS, "cpu[0-9]*")):
            n = os.path.basename(path)[3:]
            if not n.isdigit():
                continue
            pkg = read_sysfs(os.path.join(path, "topology/physical_package_id"))
            core = read_sysfs(os.path.join(path, "topology/core_id"))
            sibs = self._parse_cpu_list(read_sysfs(os.path.join(path, "topology/thread_siblings_list")))
            if pkg is None or core is None or int(n) not in sibs:
                continue
            cores[int(n)] = ((pkg, core), sorted(sibs))
        keys = sorted({k for k, _ in cores.values()}, key=lambda k: (int(k[0]), int(k[1])))
        index = {k: i for i, k in enumerate(keys)}
        topo = {n: (index[k], sibs.index(n)) for n, (k, sibs) in cores.items()}
        self._topo_smt = any(t > 0 for _, t in topo.values())
        self._topo_cache = topo
        return topo

    @staticmethod
    def _cpu_sort_key(i, topo):
        return topo.get(i, (10**6 + i, 0))

    def _cpu_name(self, i, topo):
        if i not in topo:
            return f"CPU {i}"  # no topology info: honest logical-CPU label
        core, thread = topo[i]
        return f"Core {core} Thread {thread}" if self._topo_smt else f"Core {core}"

    def collect_cpu(self):
        rows = []
        if psutil is None:
            return rows
        try:
            overall = psutil.cpu_percent(interval=None)
            rows.append(("total", "Total CPU Usage", overall, "%", 0))
            loads = psutil.cpu_percent(interval=None, percpu=True)
            topo = self._cpu_topology()
            for i in sorted(range(len(loads)), key=lambda n: self._cpu_sort_key(n, topo)):
                rows.append((f"core{i}.load", f"{self._cpu_name(i, topo)} Usage", loads[i], "%", 0))
        except Exception:
            pass
        try:
            freqs = psutil.cpu_freq(percpu=True)
            if freqs:
                topo = self._cpu_topology()
                for i in sorted(range(len(freqs)), key=lambda n: self._cpu_sort_key(n, topo)):
                    rows.append((f"core{i}.freq", f"{self._cpu_name(i, topo)} Clock", freqs[i].current, "MHz", 0))
        except Exception:
            pass
        try:
            rows.extend(self._effective_clock_rows())
        except Exception:
            pass
        try:
            temps = psutil.sensors_temperatures()
            for chip in ("coretemp", "k10temp", "zenpower"):
                for t in temps.get(chip, []):
                    label = t.label or chip
                    rows.append((f"temp.{label}", label, t.current, "°C", 1))
            if not any(r[0].startswith("temp.") for r in rows):
                # Not an Intel/AMD x86 sensor: Raspberry Pi and other ARM
                # SoCs call theirs things like cpu_thermal / soc_thermal
                for chip, entries in temps.items():
                    if any(k in chip.lower() for k in ("cpu", "soc")):
                        for t in entries:
                            label = t.label or chip
                            rows.append((f"temp.{label}", label, t.current, "°C", 1))
        except Exception:
            pass
        if not any(r[0].startswith("temp.") for r in rows):
            try:
                for zone in sorted(glob.glob(f"{SYS_CLASS_THERMAL}/thermal_zone*")):
                    ztype = (read_sysfs(zone + "/type") or "").lower()
                    raw = read_sysfs(zone + "/temp")
                    if raw and raw.lstrip("-").isdigit() and any(k in ztype for k in ("x86_pkg_temp", "cpu", "soc")):
                        rows.append((f"temp.{ztype}", ztype, int(raw) / 1000, "°C", 1))
            except Exception:
                pass
        try:
            rows.extend(self._cpu_power_rows())
        except Exception:
            pass
        return rows

    def _effective_clock_rows(self):
        """Effective clock per thread (average clock actually run over the
        last second, idle time included), from the admin helper's APERF
        readings. Until the helper runs, a single hint row explains how to
        turn it on."""
        helper = self.rapl_helper
        clocks = helper.clock_snapshot() if helper.active else {}
        if not clocks:
            if helper.active:
                return [("eff_hint", "Effective Clock", "waiting for admin authentication...", "", None)]
            reason = {"denied": "authentication cancelled - click 'Admin Sensors...' to retry",
                      "failed": "could not start admin helper (is polkit/pkexec installed?)"}.get(
                          helper.state, "needs admin access - click 'Admin Sensors...' in the toolbar")
            return [("eff_hint", "Effective Clock", reason, "", None)]
        topo = self._cpu_topology()
        rows = [(f"core{i}.eff", f"{self._cpu_name(i, topo)} Effective Clock", mhz, "MHz", 0)
                for i, mhz in sorted(clocks.items(), key=lambda kv: self._cpu_sort_key(kv[0], topo))]
        rows.append(("eff_avg", "Average Effective Clock", sum(clocks.values()) / len(clocks), "MHz", 0))
        return rows

    # Pretty names for the zenpower driver's SVI2 telemetry channels
    ZEN_POWER_NAMES = {"SVI2_P_Core": "CPU Core Power", "SVI2_P_SoC": "CPU SoC Power"}

    def _cpu_power_rows(self):
        """CPU power draw, from the first sources that work without root:
        RAPL energy counters (Intel, and AMD Zen on kernel 5.8+), AMD's
        amd_energy driver, or the out-of-tree zenpower driver. If the kernel
        only lets root read them, the optional admin helper is used."""
        rows = []
        unreadable = False

        for zone in sorted(glob.glob(f"{SYS_POWERCAP}/intel-rapl:?")):
            if not os.path.exists(zone + "/energy_uj"):
                continue
            energy = read_sysfs(zone + "/energy_uj")
            if energy is None or not energy.isdigit():
                unreadable = True
                continue
            name = read_sysfs(zone + "/name") or os.path.basename(zone)
            energy, now = int(energy), time.time()
            prev = self.rapl_prev.get(zone)
            self.rapl_prev[zone] = (energy, now)
            if prev and now > prev[1] and energy >= prev[0]:
                rows.append((f"power.{name}", f"{name.title()} Power",
                             (energy - prev[0]) / 1_000_000 / (now - prev[1]), "W", 1))

        # AMD's amd_energy hwmon driver (per-socket totals only)
        for hwmon in sorted(glob.glob(f"{SYS_CLASS_HWMON}/hwmon*")):
            if read_sysfs(hwmon + "/name") != "amd_energy":
                continue
            for label_file in sorted(glob.glob(hwmon + "/energy*_label")):
                label = read_sysfs(label_file) or ""
                if not label.lower().startswith("esocket"):
                    continue
                n = os.path.basename(label_file).split("_")[0]
                energy = read_sysfs(f"{hwmon}/{n}_input")
                if not energy or not energy.isdigit():
                    continue
                energy, now = int(energy), time.time()
                prev = self.rapl_prev.get((hwmon, n))
                self.rapl_prev[(hwmon, n)] = (energy, now)
                if prev and now > prev[1] and energy >= prev[0]:
                    rows.append((f"power.{label}", f"CPU Socket {label[7:]} Power",
                                 (energy - prev[0]) / 1_000_000 / (now - prev[1]), "W", 1))

        # zenpower / zenpower3: live power straight from the Ryzen SVI2 interface
        for hwmon in sorted(glob.glob(f"{SYS_CLASS_HWMON}/hwmon*")):
            if read_sysfs(hwmon + "/name") != "zenpower":
                continue
            total = 0.0
            found = []
            for pf in sorted(glob.glob(hwmon + "/power*_input")):
                value = read_sysfs(pf)
                if not value or not value.isdigit():
                    continue
                label = read_sysfs(pf.replace("_input", "_label")) or os.path.basename(pf)
                watts = int(value) / 1_000_000
                total += watts
                found.append((f"power.zen.{label}", self.ZEN_POWER_NAMES.get(label, f"{label} Power"), watts, "W", 1))
            rows.extend(found)
            if len(found) > 1:
                rows.append(("power.zen.total", "CPU Total Power (SVI2)", total, "W", 1))

        if rows:
            self.power_status = "ok"
            return rows

        helper = self.rapl_helper
        if helper.active and (unreadable or helper.snapshot()):
            self.power_status = "helper"
            for name, watts in sorted(helper.snapshot().items()):
                rows.append((f"power.{name}", f"{name.title()} Power", watts, "W", 1))
            if not rows:
                rows.append(("power_hint", "CPU Power", "waiting for admin authentication...", "", None))
        elif unreadable:
            self.power_status = "needs_admin"
            reason = {"denied": "authentication cancelled - click 'Admin Sensors...' to retry",
                      "stopped": "admin helper stopped - click 'Admin Sensors...' to retry",
                      "failed": "could not start admin helper (is polkit/pkexec installed?)"}.get(
                          helper.state, "needs admin access - click 'Admin Sensors...' in the toolbar")
            rows.append(("power_hint", "CPU Power", reason, "", None))
        else:
            self.power_status = "unsupported"
            rows.append(("power_hint", "CPU Power",
                         "not exposed by this CPU/kernel - see Device Details > CPU > Power sensors", "", None))
        return rows

    def collect_memory(self):
        rows = []
        if psutil is None:
            return rows
        try:
            vm = psutil.virtual_memory()
            rows.append(("used_pct", "Memory Load", vm.percent, "%", 0))
            rows.append(("used", "Memory Used", vm.used / 1024**3, "GB", 2))
            rows.append(("avail", "Memory Available", vm.available / 1024**3, "GB", 2))
            rows.append(("total", "Memory Total", vm.total / 1024**3, "GB", 2))
        except Exception:
            pass
        try:
            sm = psutil.swap_memory()
            if sm.total > 0:
                rows.append(("swap_pct", "Swap Load", sm.percent, "%", 0))
                rows.append(("swap_used", "Swap Used", sm.used / 1024**3, "GB", 2))
        except Exception:
            pass
        rows.extend(self._dimm_temp_rows())
        return rows

    @staticmethod
    def _dimm_temp_rows():
        """Memory-module temperatures, from the sensor on each DIMM (DDR5's
        SPD hub via the spd5118 driver, or a DDR4 module's JC-42.4 sensor).
        Numbered by SPD address, which usually but not always follows slot order."""
        rows = []
        try:
            dimms = sorted((dimm_sensor_slot(lib), lib, path) for path, _, lib in hwmon_chips()
                           if dimm_sensor_slot(lib))
            for n, (_, lib, path) in enumerate(dimms, 1):
                raw = read_sysfs(os.path.join(path, "temp1_input"))
                if raw and raw.lstrip("-").isdigit():
                    rows.append((f"dimm.{lib}.temp", f"DIMM {n} Temperature", int(raw) / 1000, "°C", 1))
        except Exception:
            pass
        return rows

    # ---- Graphics -----------------------------------------------------------

    NVIDIA_FIELDS = ["pci.bus_id", "utilization.gpu", "utilization.memory", "memory.used",
                     "memory.total", "temperature.gpu", "power.draw", "fan.speed",
                     "clocks.sm", "clocks.mem"]

    def collect_gpu_device(self, gpu):
        """Live sensors for one graphics device (see get_gpus())."""
        path = gpu["path"]
        if gpu.get("devfreq"):
            rows = self._soc_gpu_rows(path)
        elif read_sysfs(os.path.join(path, "power", "runtime_status")) == "suspended":
            # Reading a sleeping GPU's sensors wakes it up, which would defeat
            # the power saving on hybrid-graphics laptops. Leave it alone.
            return [("state", "Status", "Suspended (power saving)", "", None),
                    ("load", "GPU Usage", 0, "%", 0),
                    ("power", "GPU Power", 0.0, "W", 1)]
        elif gpu["vendor"] == "0x10de":
            rows = self._nvidia_rows(gpu)
        elif gpu["vendor"] == "0x1002":
            rows = self._amd_rows(gpu)
        elif gpu["vendor"] == "0x8086":
            rows = self._intel_rows(gpu)
        else:
            rows = self._gpu_hwmon_rows(gpu)
        if not rows:
            rows.append(("note", "Status", "No live sensors exposed for this device", "", None))
        return rows

    def _gpu_hwmon_rows(self, gpu):
        """Temperature / power / fan / clock rows from the GPU's hwmon node.
        Used by every vendor, since amdgpu, nouveau, xe and i915 all publish
        what they have there in the same format."""
        rows = []

        def val(hwmon, name):
            v = read_sysfs(os.path.join(hwmon, name))
            return int(v) if v and v.lstrip("-").isdigit() else None

        for hwmon in sorted(glob.glob(os.path.join(gpu["path"], "hwmon", "hwmon*"))):
            for idx in (1, 2, 3):
                t = val(hwmon, f"temp{idx}_input")
                if t is None or not -50_000 < t < 150_000:
                    continue
                label = (read_sysfs(os.path.join(hwmon, f"temp{idx}_label")) or "").lower()
                if idx == 1 or label == "edge":
                    rows.append(("temp", "GPU Temperature", t / 1000, "°C", 1))
                elif label == "junction":
                    rows.append(("temp_junction", "GPU Hot Spot Temperature", t / 1000, "°C", 1))
                elif label == "mem":
                    rows.append(("temp_mem", "GPU Memory Temperature", t / 1000, "°C", 1))
                else:
                    rows.append((f"temp{idx}", f"GPU Temperature {idx}", t / 1000, "°C", 1))

            power = val(hwmon, "power1_average")
            if power is None:
                power = val(hwmon, "power1_input")  # some AMD generations only provide this one
            if power is not None and 0 <= power / 1_000_000 <= 1000:
                rows.append(("power", "GPU Power", power / 1_000_000, "W", 1))
            else:
                energy = val(hwmon, "energy1_input")  # cumulative microjoules (Intel Arc / xe)
                if energy is not None:
                    now = time.time()
                    prev = self.gpu_prev.get(("energy", gpu["addr"]))
                    self.gpu_prev[("energy", gpu["addr"])] = (energy, now)
                    if prev and now > prev[1] and energy >= prev[0]:
                        rows.append(("power", "GPU Power", (energy - prev[0]) / 1_000_000 / (now - prev[1]), "W", 1))

            fan = val(hwmon, "fan1_input")
            if fan is not None:
                rows.append(("fan", "GPU Fan Speed", fan, "RPM", 0))
            for idx, sid, label in ((1, "clk_core", "GPU Core Clock"), (2, "clk_mem", "GPU Memory Clock")):
                hz = val(hwmon, f"freq{idx}_input")
                if hz:
                    rows.append((sid, label, hz / 1_000_000, "MHz", 0))
        return rows

    def _nvidia_all(self, query, fmt_arg):
        """One nvidia-smi call covering every GPU, cached for under a second
        so a multi-GPU system doesn't spawn one process per GPU per tick."""
        if self._nv_all and time.time() - self._nv_all[0] < 0.6:
            return self._nv_all[1]
        out = run(["nvidia-smi", query, fmt_arg], timeout=3)
        lines = out.strip().splitlines() if out and out.strip() else []
        self._nv_all = (time.time(), lines)
        return lines

    def _nvidia_query(self, gpu):
        query = "--query-gpu=" + ",".join(self.NVIDIA_FIELDS)
        fmt_arg = "--format=csv,noheader,nounits"
        lines = []
        if self._nvsmi_id_ok is not False:
            # Ask about just this GPU, so other (possibly sleeping) ones aren't woken
            out = run(["nvidia-smi", "-i", gpu["addr"], query, fmt_arg], timeout=3)
            if out and out.strip():
                self._nvsmi_id_ok = True
                lines = out.strip().splitlines()
            elif self._nvsmi_id_ok is None:
                self._nvsmi_id_ok = False
        if not lines:
            everything = self._nvidia_all(query, fmt_arg)
            tail = gpu["addr"].lower()[-7:]
            lines = [l for l in everything if l.split(",")[0].strip().lower()[-7:] == tail]
            if not lines and len(everything) == 1:
                lines = everything
        for line in lines[:1]:
            parts = [p.strip() for p in line.split(",")]
            if len(parts) >= len(self.NVIDIA_FIELDS):
                return parts
        return None

    def _nvidia_rows(self, gpu):
        if not shutil.which("nvidia-smi"):
            rows = self._gpu_hwmon_rows(gpu)  # nouveau exposes a little through hwmon
            if not rows and gpu.get("driver") != "nouveau":
                rows.append(("hint", "NVIDIA tools", f"nvidia-smi not found: {install_cmd(pacman='nvidia-utils')}", "", None))
            return rows
        parts = self._nvidia_query(gpu)
        if not parts:
            return self._gpu_hwmon_rows(gpu)
        _, u_gpu, u_mem, mem_used, mem_total, temp, power, fan, clk_sm, clk_mem = parts[:10]
        return [
            ("load", "GPU Usage", _num(u_gpu), "%", 0),
            ("memload", "GPU Memory Usage", _num(u_mem), "%", 0),
            ("memused", "GPU Memory Used", _num(mem_used), "MB", 0),
            ("memtotal", "GPU Memory Total", _num(mem_total), "MB", 0),
            ("temp", "GPU Temperature", _num(temp), "°C", 1),
            ("power", "GPU Power", _num(power), "W", 1),
            ("fan", "GPU Fan Speed", _num(fan), "%", 0),  # laptops report N/A: skipped, not an error
            ("clk_core", "GPU Core Clock", _num(clk_sm), "MHz", 0),
            ("clk_mem", "GPU Memory Clock", _num(clk_mem), "MHz", 0),
        ]

    def _amd_rows(self, gpu):
        dev = gpu["path"]
        rows = []
        busy = read_sysfs(os.path.join(dev, "gpu_busy_percent"))
        if busy is not None:
            rows.append(("load", "GPU Usage", _num(busy), "%", 0))
        for sid, label, name in (("memused", "GPU Memory Used", "mem_info_vram_used"),
                                 ("memtotal", "GPU Memory Total", "mem_info_vram_total")):
            v = read_sysfs(os.path.join(dev, name))
            if v and v.isdigit():
                rows.append((sid, label, int(v) / 1024**2, "MB", 0))
        rows.extend(self._gpu_hwmon_rows(gpu))
        # Older kernels have no freq*_input: fall back to the DPM level table
        for sid, label, name in (("clk_core", "GPU Core Clock", "pp_dpm_sclk"),
                                 ("clk_mem", "GPU Memory Clock", "pp_dpm_mclk")):
            if not any(r[0] == sid for r in rows):
                current, _ = _dpm_levels(os.path.join(dev, name))
                m = re.search(r"\d+", current or "")
                if m:
                    rows.append((sid, label, int(m.group()), "MHz", 0))
        return rows

    def _intel_rows(self, gpu):
        """Intel's kernel drivers (i915 and xe) don't publish a load percentage
        to ordinary users, so we report the clock plus 'activity', worked out
        from how much of the time the GPU was NOT in its RC6 idle state."""
        rows = []
        card, dev = gpu.get("card"), gpu["path"]
        if card:
            mhz = _first_int([
                card + "/gt_act_freq_mhz", card + "/gt/gt0/rps_act_freq_mhz", dev + "/tile0/gt0/freq0/act_freq",
                card + "/gt_cur_freq_mhz", card + "/gt/gt0/rps_cur_freq_mhz", dev + "/tile0/gt0/freq0/cur_freq"])
            if mhz is not None:
                rows.append(("clk_core", "GPU Core Clock", mhz, "MHz", 0))
            idle_ms = _first_int([
                card + "/gt/gt0/rc6_residency_ms", card + "/power/rc6_residency_ms",
                dev + "/tile0/gt0/gtidle/idle_residency_ms"])
            if idle_ms is not None:
                now = time.time()
                prev = self.gpu_prev.get(("rc6", gpu["addr"]))
                self.gpu_prev[("rc6", gpu["addr"])] = (idle_ms, now)
                if prev and now > prev[1]:
                    idle_pct = max(0.0, idle_ms - prev[0]) / ((now - prev[1]) * 1000) * 100
                    rows.append(("activity", "GPU Activity (non-idle time)", min(100.0, max(0.0, 100 - idle_pct)), "%", 0))
        rows.extend(self._gpu_hwmon_rows(gpu))
        return rows

    def _soc_gpu_rows(self, path):
        rows = []
        hz = read_sysfs(os.path.join(path, "cur_freq"))
        if hz and hz.isdigit():
            rows.append(("clk_core", "GPU Core Clock", int(hz) / 1_000_000, "MHz", 0))
        m = re.match(r"\d+", read_sysfs(os.path.join(path, "load")) or "")
        if m:
            rows.append(("load", "GPU Usage", int(m.group()), "%", 0))
        return rows

    def _sensors_json(self):
        """`sensors -j` output as a dict, or None if lm-sensors isn't usable."""
        if not shutil.which("sensors"):
            return None
        out = run(["sensors", "-j"], timeout=3)
        try:
            data = json.loads(out) if out else None
        except ValueError:
            return None
        return data if isinstance(data, dict) else None

    def collect_lmsensors(self):
        """Motherboard sensors: voltages, fans, temperatures (plus power,
        current and humidity where a chip has them). lm-sensors is preferred,
        since it applies the board's sensors.conf labels and voltage scaling;
        without it the same readings come straight from sysfs. Fan duty
        cycles are added from sysfs either way, as lm-sensors doesn't show them."""
        hwmons = [h for h in hwmon_chips() if not mobo_skips_chip(h[2] or h[1])]
        data = self._sensors_json()

        chips = []  # [(chip key, [(feature, subfeature, value)], hwmon path or None)]
        if data is not None:
            by_name = {}
            for path, name, lib in hwmons:
                by_name.setdefault(name, []).append((path, lib))
            used = set()
            for chip, features in data.items():
                if not isinstance(features, dict) or mobo_skips_chip(chip):
                    continue
                feats = []
                for feat_name, feat_val in features.items():
                    if feat_name == "Adapter" or not isinstance(feat_val, dict):
                        continue
                    for sub_key, value in feat_val.items():
                        if sub_key.endswith("_input") and isinstance(value, (int, float)) \
                                and not isinstance(value, bool):
                            feats.append((feat_name, sub_key, value))
                # Find this chip's sysfs directory, for its fan duty cycles
                candidates = by_name.get(chip_prefix(chip), [])
                path = next((p for p, lib in candidates if lib == chip), None)
                if path is None and len(candidates) == 1:
                    path = candidates[0][0]
                if path in used:
                    path = None
                if path:
                    used.add(path)
                chips.append((chip, feats, path))
            for path, name, lib in hwmons:  # a chip lm-sensors didn't list but that drives fans
                if path not in used and pwm_duty(path):
                    chips.append((hwmon_key(path, name, lib), [], path))
        else:
            for path, name, lib in hwmons:
                chips.append((hwmon_key(path, name, lib), sysfs_features(path), path))

        chips = [(key, feats, pwm_duty(path) if path else {}) for key, feats, path in chips]
        chips = [c for c in chips if c[1] or c[2]]
        board = sorted((c for c in chips if BOARD_CHIP_RE.match(chip_prefix(c[0]))), key=lambda c: -len(c[1]))
        primary = board[0][0] if board else None

        rows = []
        for key, feats, duty in chips:
            # The main board chip's rows stay unlabeled; anything else is tagged
            # with where it comes from ("Temperature 1 [ACPI]")
            tag = "" if key == primary or len(chips) == 1 else f" [{chip_display_name(chip_prefix(key))}]"
            fan_names = {}
            for feat_name, sub_key, value in feats:
                m = re.fullmatch(r"([a-z]+)(\d+)", sub_key[:-len("_input")])
                kind, num = (m.group(1), int(m.group(2))) if m else (sub_key, None)
                if kind == "energy":
                    continue  # an ever-growing counter, not a live reading
                unit, dec, _ = HWMON_KINDS.get(kind, ("", 2, 1))
                label = feature_label(feat_name)
                rows.append((f"{key}.{feat_name}.{sub_key}", label + tag, value, unit, dec))
                if kind == "fan":
                    fan_names[num] = label
            for n, pct in duty.items():
                # pwmN is the output that drives fan header N on nearly every chip
                rows.append((f"{key}.pwm{n}", f"{fan_names.get(n, f'Fan {n}')} Duty" + tag, pct, "%", 0))

        if not board:
            if not hasattr(self, "_board_hint"):
                self._board_hint = board_driver_hint()
            if self._board_hint:
                rows.append(("driver_hint", "Motherboard sensor chip", self._board_hint, "", None))
        if not rows:
            if not shutil.which("sensors"):
                cmd = install_cmd(pacman="lm_sensors", apt="lm-sensors", dnf="lm_sensors")
                rows.append(("hint", "Setup needed", f"{cmd} && sudo sensors-detect", "", None))
            else:
                rows.append(("hint", "No chips detected", "run: sudo sensors-detect", "", None))
        return rows

    def _drive_activity_rows(self, dev, label, io):
        """Live read / write / total transfer speed and busy % for one drive,
        from the kernel's cumulative I/O counters (the same ones iostat
        uses). Speeds are the change since the previous sample, so the first
        sample after startup produces no rows. MB/s here is decimal
        (1 MB = 1,000,000 bytes), matching dd, drive spec sheets and
        CrystalDiskMark/HWiNFO."""
        rows = []
        cur = io.get(dev)
        if cur is None:
            return rows
        now = time.time()
        prev = self.disk_prev.get(dev)
        self.disk_prev[dev] = (cur, now)
        if not prev:
            return rows
        old, then = prev
        dt = now - then
        if dt <= 0:
            return rows
        read = max(0, cur.read_bytes - old.read_bytes) / dt / 1_000_000
        write = max(0, cur.write_bytes - old.write_bytes) / dt / 1_000_000
        rows.append((f"{dev}.read_speed", f"{label} Read Speed", read, "MB/s", 1))
        rows.append((f"{dev}.write_speed", f"{label} Write Speed", write, "MB/s", 1))
        rows.append((f"{dev}.total_speed", f"{label} Total Transfer Speed", read + write, "MB/s", 1))
        busy_now = getattr(cur, "busy_time", None)
        busy_old = getattr(old, "busy_time", None)
        if busy_now is not None and busy_old is not None:
            busy = min(100.0, max(0.0, (busy_now - busy_old) / (dt * 1000) * 100))
            rows.append((f"{dev}.activity", f"{label} Activity (busy time)", busy, "%", 0))
        return rows

    def _drivetemp(self, dev):
        """Temperature of a SATA/SAS drive from the kernel's drivetemp hwmon
        driver, matched to the drive by walking hwmon -> device -> block/<dev>."""
        for hwmon in glob.glob(f"{SYS_CLASS_HWMON}/hwmon*"):
            if read_sysfs(hwmon + "/name") != "drivetemp":
                continue
            if os.path.isdir(os.path.join(os.path.realpath(hwmon + "/device"), "block", dev)):
                t = read_sysfs(hwmon + "/temp1_input")
                if t and t.lstrip("-").isdigit():
                    return int(t) / 1000
        return None

    def collect_storage_group(self, drive_names=None):
        rows = []
        if psutil is None or not drive_names:
            return rows
        try:
            io = psutil.disk_io_counters(perdisk=True) or {}
        except Exception:
            io = {}

        mounted_devs = set()
        try:
            for part in psutil.disk_partitions(all=False):
                if part.fstype in ("squashfs", "tmpfs", "devtmpfs", "overlay"):
                    continue
                # Follow partitions, LVM, LUKS and md RAID down to the physical
                # disk, so usage shows up under the drive it really lives on.
                base_dev = next((d for d in base_disks_for_device(part.device)[:1] if d in drive_names), None)
                if base_dev:
                    mounted_devs.add(base_dev)
                    try:
                        usage = psutil.disk_usage(part.mountpoint)
                        label_name = part.mountpoint
                        tag = re.sub(r"\W+", "_", part.mountpoint) or part.device
                        rows.append((f"{tag}.pct", f"{label_name} Usage", usage.percent, "%", 0))
                        rows.append((f"{tag}.used", f"{label_name} Used", usage.used / 1024**3, "GB", 1))
                        rows.append((f"{tag}.free", f"{label_name} Free", usage.free / 1024**3, "GB", 1))
                    except Exception:
                        pass
        except Exception:
            pass

        for i, dev in enumerate(drive_names):
            label = f"Drive {i+1} ({dev})"
            if dev not in mounted_devs:
                try:
                    size_str = read_sysfs(f"{SYS_BLOCK}/{dev}/size")
                    if size_str:
                        rows.append((f"{dev}.cap", f"{label} Total Capacity", int(size_str) * 512 / 1024**3, "GB", 1))
                except Exception:
                    pass

            try:
                if dev.startswith("nvme"):
                    nvme_ctrl = re.sub(r"n\d+$", "", dev)
                    for hwmon in glob.glob(f"{SYS_CLASS_NVME}/{nvme_ctrl}/hwmon*"):
                        t = read_sysfs(os.path.join(hwmon, "temp1_input"))
                        if t is not None:
                            rows.append((f"{dev}.temp", f"{label} Temperature", int(t) / 1000, "°C", 1))
                else:
                    t = self._drivetemp(dev)
                    if t is not None:
                        rows.append((f"{dev}.temp", f"{label} Temperature", t, "°C", 1))
                    elif (read_sysfs(f"{SYS_BLOCK}/{dev}/device/vendor") or "").strip() == "ATA" \
                            and not os.path.isdir("/sys/module/drivetemp"):
                        # SATA drive, and the kernel module that exposes its
                        # temperature without root isn't loaded
                        rows.append((f"{dev}.temp_hint", f"{label} Temperature",
                                     "unavailable - run: sudo modprobe drivetemp", "", None))
            except Exception:
                pass

            try:
                rows.extend(self._drive_activity_rows(dev, label, io))
            except Exception:
                pass

        return rows

    def collect_network(self):
        rows = []
        if psutil is None:
            return rows
        try:
            counters = psutil.net_io_counters(pernic=True)
        except Exception:
            return rows
        now = time.time()
        if self.net_prev and self.net_prev_time:
            dt = now - self.net_prev_time
            if dt > 0:
                for nic, c in counters.items():
                    if nic_is_noise(nic) or nic not in self.net_prev:
                        continue
                    p = self.net_prev[nic]
                    # Megabits per second (1 Mbit = 1,000,000 bits), the networking
                    # convention used by ISPs and link speeds.
                    up = max(0, c.bytes_sent - p.bytes_sent) * 8 / dt / 1_000_000
                    down = max(0, c.bytes_recv - p.bytes_recv) * 8 / dt / 1_000_000
                    rows.append((f"{nic}.up", f"{nic} Upload", up, "Mbit/s", 2))
                    rows.append((f"{nic}.down", f"{nic} Download", down, "Mbit/s", 2))
        self.net_prev = counters
        self.net_prev_time = now
        return rows

    def collect_battery(self):
        rows = []
        if psutil is None:
            return rows
        try:
            batt = psutil.sensors_battery()
            if batt is not None:
                rows.append(("pct", "Battery Charge", batt.percent, "%", 0))
                status = "Charging" if batt.power_plugged else "Discharging"
                rows.append(("status", "Battery Status", status, "", None))
        except Exception:
            pass
        return rows


def _num(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


COLUMN_TITLES = ["Sensor", "Current", "Minimum", "Maximum", "Average"]
# --------------------------------------------------------------------------
# Theming - reads straight from Qt's live QPalette, which Plasma's platform
# theme plugin keeps in sync with your color scheme and accent color. No
# manual config-file parsing needed; this is what every native Qt/KDE app
# does. We only pick fixed warning/critical colors ourselves, since Qt's
# base QPalette doesn't carry semantic "this means trouble" colors the way
# KDE's own extended color scheme does - and we tune those two by whether
# the current theme is dark or light, so they still read clearly either way.
# --------------------------------------------------------------------------

def theme_colors(palette: "QtGui.QPalette") -> dict:
    window = palette.color(QtGui.QPalette.ColorRole.Window)
    is_dark = window.lightness() < 128
    if is_dark:
        warn, crit = QtGui.QColor("#ffb86c"), QtGui.QColor("#ff6b6b")
    else:
        warn, crit = QtGui.QColor("#a8580f"), QtGui.QColor("#c62828")
    return {
        "window": window,
        "text": palette.color(QtGui.QPalette.ColorRole.WindowText),
        "muted": palette.color(QtGui.QPalette.ColorGroup.Disabled, QtGui.QPalette.ColorRole.Text),
        "grid": palette.color(QtGui.QPalette.ColorRole.Mid),
        "accent": palette.color(QtGui.QPalette.ColorRole.Highlight),
        "warn": warn,
        "crit": crit,
    }


def monospace_font(point_size=10):
    font = QtGui.QFont("monospace")
    font.setStyleHint(QtGui.QFont.StyleHint.Monospace)
    font.setPointSize(point_size)
    return font


COLUMN_TITLES_QT = COLUMN_TITLES  # ["Sensor", "Current", "Minimum", "Maximum", "Average"]


# --------------------------------------------------------------------------
# Custom Graph Widget
# --------------------------------------------------------------------------

def fmt_ago(seconds):
    """Axis label for 'N seconds ago': -45s, -60s, -1m 15s, -2m ..."""
    seconds = int(round(seconds))
    if seconds == 0:
        return "0s"
    if seconds <= 60:
        return f"-{seconds}s"
    m, sec = divmod(seconds, 60)
    return f"-{m}m" if sec == 0 else f"-{m}m {sec:02d}s"


def fmt_dur(seconds):
    """Plain duration: 45s, 2m, 2m 30s."""
    seconds = int(round(seconds))
    m, sec = divmod(seconds, 60)
    if m == 0:
        return f"{sec}s"
    return f"{m}m" if sec == 0 else f"{m}m {sec:02d}s"


# Line colors for the 2nd, 3rd, ... sensor in a combined graph (the first
# uses the theme's accent color), one set tuned for dark themes, one for light.
SERIES_COLORS_DARK = ["#ff79c6", "#50fa7b", "#f1fa8c", "#bd93f9", "#ffb86c", "#8be9fd", "#ff5555", "#6272a4"]
SERIES_COLORS_LIGHT = ["#c2185b", "#2e7d32", "#9e7700", "#6a1b9a", "#d84315", "#00838f", "#b71c1c", "#37474f"]


def fmt_graph_value(value):
    """A value for the graph's readouts, with sensible precision for its size."""
    a = abs(value)
    if a >= 100:
        return f"{value:.0f}"
    if a >= 10:
        return f"{value:.1f}"
    return f"{value:.2f}"


def axis_decimals(span, steps=4):
    """Decimals for Y-axis labels: enough that neighbouring ticks never read
    the same, plus one more when the step itself needs it (12.5, not 12)."""
    step = span / steps
    decimals = 0 if step >= 10 else 1 if step >= 1 else 2 if step >= 0.01 else 3
    if decimals < 3 and abs(step * 10 ** decimals - round(step * 10 ** decimals)) > 1e-6:
        decimals += 1
    return decimals


def nearest_sample(samples, t):
    """The (timestamp, value) in time-ordered `samples` closest to time t."""
    if not samples:
        return None
    times = [s[0] for s in samples]
    i = bisect.bisect_left(times, t)
    best = [samples[j] for j in (i - 1, i) if 0 <= j < len(samples)]
    return min(best, key=lambda s: abs(s[0] - t))


class LiveGraph(QtWidgets.QWidget):
    # The time axis has a fixed scale: 452 px of plot width shows 60 seconds,
    # so a wider window shows more time and a narrower one less.
    #
    # The graph is also scrollable through all kept history (30 minutes):
    # mouse wheel, the scrollbar under the graph, or a horizontal wheel.
    #
    # It can plot several sensors that share a unit, each in its own color.
    # Hovering shows the exact values under the cursor; right-click picks how
    # the Y axis is scaled.
    DEFAULT_SPAN_SECONDS = 60
    DEFAULT_PLOT_WIDTH = 452
    TICK_SECONDS = 15
    PAD_TOP, PAD_BOTTOM, PAD_LEFT, PAD_RIGHT = 32, 32, 52, 16

    # True: wheel up scrolls the view left (back in time), wheel down scrolls
    # right (toward live). Set to False to flip the direction.
    WHEEL_UP_SCROLLS_LEFT = True

    view_changed = QtCore.Signal()
    settings_changed = QtCore.Signal()    # Y-axis mode or the list of sensors changed
    remove_requested = QtCore.Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.series = []  # [{"id", "label", "unit", "history"}], first one is the main sensor
        # None = live: the right edge follows the newest sample. Otherwise an
        # absolute timestamp the right edge is pinned to, so the picture
        # stays still while you look back through history.
        self.view_end = None
        self.y_mode = "auto"   # auto | zero (auto, but always including 0) | manual
        self.y_range = None    # (low, high) for manual
        self.hover_x = None
        self.setMouseTracking(True)
        self.setMinimumHeight(170)
        self.setMinimumWidth(240)

    # -- sensors -------------------------------------------------------------

    @property
    def sensor_id(self):
        return self.series[0]["id"] if self.series else None

    @property
    def label(self):
        return self.series[0]["label"] if self.series else ""

    @property
    def unit(self):
        return self.series[0]["unit"] if self.series else ""

    @property
    def history(self):
        return self.series[0]["history"] if self.series else []

    @history.setter
    def history(self, value):
        if self.series:
            self.series[0]["history"] = value

    def set_sensor(self, sensor_id, label, unit, history):
        self.series = [{"id": sensor_id, "label": label, "unit": unit, "history": history}]
        self.view_end = None
        self.update()

    def add_series(self, sensor_id, label, unit, history):
        if any(s["id"] == sensor_id for s in self.series):
            return False
        self.series.append({"id": sensor_id, "label": label, "unit": unit, "history": history})
        self.update()
        self.settings_changed.emit()
        return True

    def remove_series(self, sensor_id):
        """Removes an added sensor (never the graph's own, first one)."""
        keep = [s for i, s in enumerate(self.series) if i == 0 or s["id"] != sensor_id]
        if len(keep) != len(self.series):
            self.series = keep
            self.update()
            self.settings_changed.emit()

    def set_y_mode(self, mode, y_range=None):
        self.y_mode = mode if mode in ("auto", "zero", "manual") else "auto"
        self.y_range = tuple(y_range) if self.y_mode == "manual" and y_range else None
        if self.y_mode == "manual" and not self.y_range:
            self.y_mode = "auto"
        self.update()
        self.settings_changed.emit()

    def series_color(self, index, colors):
        if index == 0:
            return colors["accent"]
        palette = SERIES_COLORS_DARK if colors["window"].lightness() < 128 else SERIES_COLORS_LIGHT
        return QtGui.QColor(palette[(index - 1) % len(palette)])

    def changeEvent(self, event):
        # Fires when Plasma's theme changes and Qt updates our palette.
        if event.type() == QtCore.QEvent.Type.PaletteChange:
            self.update()
        super().changeEvent(event)

    # -- time window / scrolling --------------------------------------------

    def span_seconds(self):
        graph_w = max(20, self.width() - self.PAD_LEFT - self.PAD_RIGHT)
        return graph_w * self.DEFAULT_SPAN_SECONDS / self.DEFAULT_PLOT_WIDTH

    @staticmethod
    def wheel_step(span):
        """Seconds moved per wheel notch."""
        return max(5.0, span / 4)

    def _bounds(self):
        filled = [s["history"] for s in self.series if s["history"]]
        if not filled:
            return None
        return min(h[0][0] for h in filled), max(h[-1][0] for h in filled)

    def _resolve_view_end(self, t0, t_now, span):
        """Timestamp at the graph's right edge, kept within the real data."""
        if self.view_end is None:
            return t_now
        end = max(min(t_now, t0 + span), min(self.view_end, t_now))
        if end >= t_now - 1e-6:
            self.view_end = None
            return t_now
        self.view_end = end
        return end

    def scroll_info(self):
        """Scrollbar numbers in tenths of a second, or None without data."""
        bounds = self._bounds()
        if bounds is None:
            return None
        t0, t_now = bounds
        span = self.span_seconds()
        t_ref = self._resolve_view_end(t0, t_now, span)
        max_back = max(0.0, (t_now - t0) - span)
        left = min(max(0.0, (t_ref - span) - t0), max_back)
        return {
            "value": round(left * 10),
            "maximum": round(max_back * 10),
            "page": max(1, round(span * 10)),
            "step": max(1, round(self.wheel_step(span) * 10)),
        }

    def scroll_by(self, delta_seconds):
        """Moves the view; negative = toward older data, positive = toward live."""
        bounds = self._bounds()
        if bounds is None:
            return
        t0, t_now = bounds
        span = self.span_seconds()
        current = self._resolve_view_end(t0, t_now, span)
        self.view_end = current + delta_seconds
        self._resolve_view_end(t0, t_now, span)
        self.update()
        self.view_changed.emit()

    def set_left_offset(self, offset_seconds):
        """Puts the view's left edge `offset_seconds` after the oldest sample
        (used by the scrollbar). The far-right position means live."""
        bounds = self._bounds()
        if bounds is None:
            return
        t0, t_now = bounds
        span = self.span_seconds()
        max_back = max(0.0, (t_now - t0) - span)
        self.view_end = None if offset_seconds >= max_back - 0.05 else t0 + offset_seconds + span
        self.update()

    def go_live(self):
        self.view_end = None
        self.update()
        self.view_changed.emit()

    def wheelEvent(self, event):
        angle = event.angleDelta()
        delta = angle.y() or angle.x()
        if not delta:
            event.ignore()
            return
        notches = delta / 120.0
        if not self.WHEEL_UP_SCROLLS_LEFT:
            notches = -notches
        # wheel up (positive) -> scroll left -> older -> negative time delta
        self.scroll_by(-notches * self.wheel_step(self.span_seconds()))
        event.accept()

    def mouseDoubleClickEvent(self, event):
        self.go_live()
        super().mouseDoubleClickEvent(event)

    def mouseMoveEvent(self, event):
        self.hover_x = event.position().x()
        self.update()
        super().mouseMoveEvent(event)

    def leaveEvent(self, event):
        self.hover_x = None
        self.update()
        super().leaveEvent(event)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.view_changed.emit()  # span changed, so the scrollbar's page size did too

    # -- right-click menu ---------------------------------------------------

    def contextMenuEvent(self, event):
        menu = QtWidgets.QMenu(self)
        axis = menu.addMenu("Y axis")
        group = QtGui.QActionGroup(axis)
        choices = {}
        for mode, text in (("auto", "Fit to visible data"), ("zero", "Fit, always including zero"),
                           ("manual", "Fixed range...")):
            action = axis.addAction(text)
            action.setCheckable(True)
            action.setChecked(self.y_mode == mode)
            group.addAction(action)
            choices[action] = mode
        live = menu.addAction("Back to live")
        live.setEnabled(self.view_end is not None)
        removals = {}
        if len(self.series) > 1:
            remove = menu.addMenu("Remove from this graph")
            for s in self.series[1:]:
                removals[remove.addAction(s["label"])] = s["id"]
        chosen = menu.exec(event.globalPos())
        if chosen in choices:
            mode = choices[chosen]
            if mode == "manual":
                y_range = self._ask_range()
                if y_range:
                    self.set_y_mode("manual", y_range)
            else:
                self.set_y_mode(mode)
        elif chosen == live:
            self.go_live()
        elif chosen in removals:
            self.remove_requested.emit(removals[chosen])

    def _ask_range(self):
        dialog = QtWidgets.QDialog(self)
        dialog.setWindowTitle("Y axis range")
        form = QtWidgets.QFormLayout(dialog)
        lo, hi = self.y_range or self._last_range or (0.0, 100.0)
        boxes = []
        for text, value in (("Bottom", lo), ("Top", hi)):
            box = QtWidgets.QDoubleSpinBox()
            box.setRange(-1e9, 1e9)
            box.setDecimals(3)
            box.setValue(value)
            form.addRow(f"{text} ({self.unit}):", box)
            boxes.append(box)
        buttons = QtWidgets.QDialogButtonBox(
            QtWidgets.QDialogButtonBox.StandardButton.Ok | QtWidgets.QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        form.addRow(buttons)
        if dialog.exec() != QtWidgets.QDialog.DialogCode.Accepted:
            return None
        lo, hi = boxes[0].value(), boxes[1].value()
        return (min(lo, hi), max(lo, hi)) if lo != hi else None

    _last_range = None

    # -- painting -----------------------------------------------------------

    def paintEvent(self, event):
        painter = QtGui.QPainter(self)
        painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
        w, h = self.width(), self.height()
        colors = theme_colors(self.palette())

        painter.fillRect(0, 0, w, h, colors["window"])

        body_font = monospace_font(10)
        painter.setFont(body_font)
        bounds = self._bounds()

        if not self.series or bounds is None:
            painter.setPen(colors["muted"])
            painter.drawText(15, h // 2, "Double-click a numeric sensor row to plot its history...")
            painter.end()
            return

        padding_top, padding_bottom = self.PAD_TOP, self.PAD_BOTTOM
        padding_left, padding_right = self.PAD_LEFT, self.PAD_RIGHT
        graph_w = max(20, w - padding_left - padding_right)
        graph_h = max(20, h - padding_top - padding_bottom)
        right = padding_left + graph_w

        # Time axis: constant pixels-per-second, so the visible span follows
        # the window width (default size = 60 s, +60 s per extra 452 px).
        px_per_sec = self.DEFAULT_PLOT_WIDTH / self.DEFAULT_SPAN_SECONDS
        span = self.span_seconds()

        t0, t_now = bounds
        t_ref = self._resolve_view_end(t0, t_now, span)  # timestamp at the right edge
        live = self.view_end is None
        t_left = t_ref - span

        all_samples = [list(s["history"]) for s in self.series]
        visible = [[v for t, v in samples if t_left <= t <= t_ref] for samples in all_samples]
        values = [v for vis in visible for v in vis] or [all_samples[0][-1][1] if all_samples[0] else 0.0]
        if self.y_mode == "manual" and self.y_range:
            mn, mx = self.y_range
        else:
            mn, mx = min(values), max(values)
            if self.y_mode == "zero":
                mn, mx = min(mn, 0.0), max(mx, 0.0)
        if mx == mn:
            mx += 1.0
        self._last_range = (mn, mx)

        # -- header: title (or legend), visible-window statistics, span note
        metrics_body = QtGui.QFontMetrics(body_font)
        if live:
            span_text = f"showing last {span:.0f} s" if span < 120 else f"showing last {span / 60:.1f} min"
            note_color = colors["muted"]
        else:
            span_text = f"history: ends {fmt_dur(t_now - t_ref)} ago"
            note_color = colors["warn"]
        span_w = metrics_body.horizontalAdvance(span_text)
        x = 10
        if len(self.series) == 1:
            title = f"Graphing: {self.label} ({self.unit})"
            painter.setPen(colors["text"])
            painter.drawText(x, 20, title)
            x += metrics_body.horizontalAdvance(title) + 24
            if visible[0]:
                vis = visible[0]
                stats = (f"min {fmt_graph_value(min(vis))}  avg {fmt_graph_value(sum(vis) / len(vis))}"
                         f"  max {fmt_graph_value(max(vis))}")
                if x + metrics_body.horizontalAdvance(stats) + span_w + 30 < w:
                    painter.setPen(colors["muted"])
                    painter.drawText(x, 20, stats)
                    x += metrics_body.horizontalAdvance(stats) + 24
        else:
            limit = w - 10  # the legend matters more than the span note, which goes first
            for i, s in enumerate(self.series):
                vis = visible[i]
                entry = s["label"] + (f" ({fmt_graph_value(sum(vis) / len(vis))} avg)" if vis else "")
                entry_w = 14 + metrics_body.horizontalAdvance(entry)
                more_w = metrics_body.horizontalAdvance(f"+{len(self.series) - i} more") + 18
                if i > 0 and x + entry_w + (more_w if i < len(self.series) - 1 else 0) > limit:
                    painter.setPen(colors["muted"])
                    painter.drawText(x, 20, f"+{len(self.series) - i} more")
                    x += metrics_body.horizontalAdvance(f"+{len(self.series) - i} more") + 18
                    break
                painter.fillRect(QtCore.QRectF(x, 11, 9, 9), self.series_color(i, colors))
                painter.setPen(colors["text"])
                painter.drawText(x + 14, 20, entry)
                x += entry_w + 18
        if x + span_w + 10 < w:
            painter.setPen(note_color)
            painter.drawText(w - 10 - span_w, 20, span_text)

        axis_pen = QtGui.QPen(colors["muted"])
        axis_pen.setWidthF(1.0)
        painter.setPen(axis_pen)
        painter.drawLine(padding_left, padding_top, padding_left, padding_top + graph_h)
        painter.drawLine(padding_left, padding_top + graph_h, right, padding_top + graph_h)

        small_font = monospace_font(8)
        painter.setFont(small_font)
        metrics = QtGui.QFontMetrics(small_font)

        y_steps = 4
        decimals = axis_decimals(mx - mn, y_steps)
        for i in range(y_steps + 1):
            val = mn + (mx - mn) * (i / y_steps)
            y = padding_top + graph_h - (graph_h / y_steps) * i
            if 0 < i < y_steps:
                grid_pen = QtGui.QPen(colors["grid"])
                grid_pen.setWidthF(0.5)
                painter.setPen(grid_pen)
                painter.drawLine(padding_left, round(y), right, round(y))
            painter.setPen(axis_pen)
            painter.drawLine(padding_left - 4, round(y), padding_left, round(y))
            text = f"{val:.{decimals}f}"
            tw = metrics.horizontalAdvance(text)
            painter.drawText(max(1, padding_left - 8 - tw), round(y) + metrics.ascent() // 2, text)

        # X ticks every TICK_SECONDS. Live: "N seconds ago", counted back from
        # the right edge. Looking at history: fixed clock times, so the ticks
        # stay glued to the data while you scroll.
        tick = self.TICK_SECONDS
        ticks = []
        if live:
            for k in range(int(span / tick + 1e-6) + 1):
                ticks.append((right - k * tick * px_per_sec, fmt_ago(k * tick)))
        else:
            tt = -(-t_left // tick) * tick
            while tt <= t_ref + 1e-6:
                ticks.append((right - (t_ref - tt) * px_per_sec, time.strftime("%H:%M:%S", time.localtime(tt))))
                tt += tick
        for x_tick, text in ticks:
            if x_tick < padding_left - 0.5 or x_tick > right + 0.5:
                continue
            if padding_left + 1 < x_tick < right - 1:
                grid_pen = QtGui.QPen(colors["grid"])
                grid_pen.setWidthF(0.5)
                painter.setPen(grid_pen)
                painter.drawLine(round(x_tick), padding_top, round(x_tick), padding_top + graph_h)
            painter.setPen(axis_pen)
            painter.drawLine(round(x_tick), padding_top + graph_h, round(x_tick), padding_top + graph_h + 4)
            tw = metrics.horizontalAdvance(text)
            label_x = min(max(2, round(x_tick - tw / 2)), w - tw - 2)
            painter.drawText(label_x, padding_top + graph_h + 18, text)

        def to_xy(t, v):
            return (right - (t_ref - t) * px_per_sec,
                    padding_top + graph_h - ((v - mn) / (mx - mn)) * graph_h)

        # Data lines: each starts one sample before the left edge and ends one
        # sample after the right edge so it enters and leaves the plot
        # continuously; everything is clipped to the plot area. The main
        # sensor is drawn last, so it stays on top.
        painter.setClipRect(QtCore.QRectF(padding_left, padding_top - 2, graph_w, graph_h + 4))
        for index in reversed(range(len(self.series))):
            samples = all_samples[index]
            if not samples:
                continue
            start = len(samples) - 1
            for idx, (t, _) in enumerate(samples):
                if t >= t_left:
                    start = max(0, idx - 1)
                    break
            end = len(samples)
            for idx in range(start, len(samples)):
                if samples[idx][0] > t_ref:
                    end = idx + 1
                    break
            points = [QtCore.QPointF(*to_xy(t, v)) for t, v in samples[start:end]]
            color = self.series_color(index, colors)
            line_pen = QtGui.QPen(color)
            line_pen.setWidthF(1.6)
            painter.setPen(line_pen)
            if len(points) == 1:
                painter.setBrush(QtGui.QBrush(color))
                painter.drawEllipse(points[0], 2.5, 2.5)
                painter.setBrush(Qt.BrushStyle.NoBrush)
            elif points:
                path = QtGui.QPainterPath(points[0])
                for p in points[1:]:
                    path.lineTo(p)
                painter.drawPath(path)
        painter.setClipping(False)

        # Hover readout: a cursor line, a dot on each line, and the values
        if self.hover_x is not None and padding_left <= self.hover_x <= right:
            t_hover = t_ref - (right - self.hover_x) / px_per_sec
            found = []
            for index, samples in enumerate(all_samples):
                sample = nearest_sample(samples, t_hover)
                if sample and abs(sample[0] - t_hover) <= 3.0 and t_left - 1 <= sample[0] <= t_ref + 1:
                    found.append((index, sample))
            if found:
                cursor_pen = QtGui.QPen(colors["muted"])
                cursor_pen.setStyle(Qt.PenStyle.DashLine)
                painter.setPen(cursor_pen)
                painter.drawLine(QtCore.QPointF(self.hover_x, padding_top),
                                 QtCore.QPointF(self.hover_x, padding_top + graph_h))
                lines = [(time.strftime("%H:%M:%S", time.localtime(found[0][1][0])), colors["muted"])]
                for index, (t, v) in found:
                    color = self.series_color(index, colors)
                    px, py = to_xy(t, v)
                    if padding_top - 2 <= py <= padding_top + graph_h + 2:
                        painter.setPen(Qt.PenStyle.NoPen)
                        painter.setBrush(QtGui.QBrush(color))
                        painter.drawEllipse(QtCore.QPointF(px, py), 3.5, 3.5)
                        painter.setBrush(Qt.BrushStyle.NoBrush)
                    s = self.series[index]
                    text = f"{fmt_graph_value(v)} {s['unit']}".strip()
                    if len(self.series) > 1:
                        text = f"{s['label']}: {text}"
                    lines.append((text, color))
                painter.setFont(body_font)
                line_h = metrics_body.height()
                box_w = max(metrics_body.horizontalAdvance(t) for t, _ in lines) + 16
                box_h = line_h * len(lines) + 10
                bx = self.hover_x + 12
                if bx + box_w > right:
                    bx = self.hover_x - 12 - box_w
                bx = max(padding_left + 2, bx)
                by = padding_top + 4
                background = QtGui.QColor(colors["window"])
                background.setAlpha(235)
                painter.setPen(QtGui.QPen(colors["grid"]))
                painter.setBrush(QtGui.QBrush(background))
                painter.drawRoundedRect(QtCore.QRectF(bx, by, box_w, box_h), 4, 4)
                painter.setBrush(Qt.BrushStyle.NoBrush)
                for i, (text, color) in enumerate(lines):
                    painter.setPen(color)
                    painter.drawText(QtCore.QPointF(bx + 8, by + 5 + metrics_body.ascent() + i * line_h), text)
        painter.end()


def _overlaps(a, b, slack=8):
    """Do two (x, y, w, h) rectangles overlap by more than a few pixels?
    The slack lets windows that merely touch (or whose frames are a pixel or
    two off) count as neighbours rather than as being in each other's way."""
    return (a[0] + slack < b[0] + b[2] and b[0] + slack < a[0] + a[2]
            and a[1] + slack < b[1] + b[3] and b[1] + slack < a[1] + a[3])


def next_graph_position(area, slot_w, slot_h, occupied):
    """Top-left corner for a new graph window, HWiNFO style: graphs stack
    down the left edge of the screen one below the other, and when a column
    is full the next one starts to its right. The first free spot wins, so
    closing a graph leaves a gap the next one fills. `area` and every entry
    of `occupied` are (x, y, w, h) frame rectangles (title bar included).
    Returns None when no spot on the screen is free."""
    ax, ay, aw, ah = area
    cols = max(1, aw // slot_w)
    rows = max(1, ah // slot_h)
    for col in range(cols):
        for row in range(rows):
            x, y = ax + col * slot_w, ay + row * slot_h
            if not any(_overlaps((x, y, slot_w, slot_h), rect) for rect in occupied):
                return x, y
    return None


def free_screen_regions(area, main, min_width, min_height):
    """The empty parts of the screen around the main window, in the order
    graphs should fill them: first the full-height strips beside it (wider
    first), then the strips above and below it (taller first). With the main
    window snapped to the right half that's just the left half; quartered
    top-right, it's the left half and then the quarter under it. Strips
    narrower than `min_width` or shorter than `min_height` are left out.
    `area` (the usable screen), `main` (the main window's frame) and the
    results are (x, y, w, h). An empty list means nothing is free, or the
    main window isn't on this screen."""
    ax, ay, aw, ah = area
    mx, my, mw, mh = main

    def clamp(v, lo, hi):
        return max(lo, min(v, hi))

    left, right = clamp(mx, ax, ax + aw), clamp(mx + mw, ax, ax + aw)
    top, bottom = clamp(my, ay, ay + ah), clamp(my + mh, ay, ay + ah)
    if right <= left or bottom <= top:
        return []
    sides = [(ax, ay, left - ax, ah), (right, ay, ax + aw - right, ah)]
    ends = [(left, ay, right - left, top - ay), (left, bottom, right - left, ay + ah - bottom)]
    sides = sorted((r for r in sides if r[2] >= min_width), key=lambda r: -r[2])
    ends = sorted((r for r in ends if r[2] >= min_width and r[3] >= min_height), key=lambda r: -r[3])
    return sides + ends


def fitted_graph_height(avail_h, target_h, frame_h):
    """(window height, slot height) for stacked graph windows: as many rows
    of at least `target_h` (plus the `frame_h` title bar) as fit in
    `avail_h`, each stretched so together they fill the height exactly."""
    rows = max(1, avail_h // (target_h + frame_h))
    slot_h = avail_h // rows
    return slot_h - frame_h, slot_h


class GraphWindow(QtWidgets.QWidget):
    # Smallest height of a new graph window, not counting the title bar. The
    # app fits as many rows of at least this height as the screen allows and
    # stretches them to fill it exactly (six rows of 204 px on a 1440p screen).
    DEFAULT_HEIGHT = 190
    # Width used when there's no free side of the screen to fill (main window
    # maximized, or centered with only narrow strips beside it)
    FALLBACK_WIDTH = 520
    # The narrowest free strip beside the main window that's still worth filling
    MIN_COLUMN_WIDTH = 400

    changed = QtCore.Signal()  # sensors or Y-axis mode changed (worth saving)

    def __init__(self, sensor_id, label, unit, history, on_close=None):
        super().__init__()
        self.sensor_id = sensor_id
        self._on_close = on_close
        self.setWindowIcon(QtGui.QIcon.fromTheme("utilities-system-monitor"))
        self.resize(self.FALLBACK_WIDTH, self.DEFAULT_HEIGHT)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)

        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self.graph = LiveGraph()
        self.graph.set_sensor(sensor_id, label, unit, history)
        self.graph.setToolTip("Hover to read values. Right-click for Y-axis options; "
                              "double-click to return to live.")
        self.graph.settings_changed.connect(self._on_graph_settings)
        self.graph.remove_requested.connect(self.remove_series)
        layout.addWidget(self.graph, 1)

        self.scrollbar = QtWidgets.QScrollBar(Qt.Orientation.Horizontal)
        self.scrollbar.setToolTip(
            f"Scroll through the last {HISTORY_SECONDS // 60} minutes. Mouse wheel works too;\n"
            "scroll down to the end, or double-click the graph, to return to live.")
        self.scrollbar.valueChanged.connect(self._on_scrollbar)
        layout.addWidget(self.scrollbar)
        self.graph.view_changed.connect(self._sync_scrollbar)
        self._update_title()
        self._sync_scrollbar()
        # Not shown here: the caller first moves it to its place in the graph column

    # -- sensors ---------------------------------------------------------

    @property
    def unit(self):
        return self.graph.unit

    def series_ids(self):
        return [s["id"] for s in self.graph.series]

    def add_series(self, sensor_id, label, unit, history):
        if self.graph.add_series(sensor_id, label, unit, history):
            self._update_title()
            self._sync_scrollbar()

    def remove_series(self, sensor_id):
        self.graph.remove_series(sensor_id)
        self._update_title()

    def _on_graph_settings(self):
        self._update_title()
        self.changed.emit()

    def _update_title(self):
        labels = [s["label"] for s in self.graph.series]
        title = labels[0] if len(labels) == 1 else f"{labels[0]} + {len(labels) - 1} more"
        if self.windowTitle() != title:
            self.setWindowTitle(title)

    def state(self):
        """What's needed to reopen this graph next time."""
        return {"ids": self.series_ids(), "y_mode": self.graph.y_mode,
                "y_range": list(self.graph.y_range) if self.graph.y_range else None}

    # -- scrolling -------------------------------------------------------

    def _sync_scrollbar(self):
        info = self.graph.scroll_info()
        sb = self.scrollbar
        sb.blockSignals(True)
        if info is None:
            sb.setRange(0, 0)
        else:
            sb.setRange(0, info["maximum"])
            sb.setPageStep(info["page"])
            sb.setSingleStep(info["step"])
            sb.setValue(info["value"])
        sb.setEnabled(bool(info and info["maximum"] > 0))
        sb.blockSignals(False)

    def _on_scrollbar(self, value):
        self.graph.set_left_offset(value / 10.0)

    def refresh(self, store):
        """Picks up the newest data (and any renamed labels) from the SensorStore."""
        for s in self.graph.series:
            d = store.data.get(s["id"])
            if d and not d.get("is_text"):
                s["history"] = d["history"]
                s["label"] = d.get("label", s["label"])
        self._update_title()
        self.graph.update()
        self._sync_scrollbar()

    def closeEvent(self, event):
        if self._on_close:
            self._on_close(self.sensor_id)
        super().closeEvent(event)


# --------------------------------------------------------------------------
# Background data bridge (worker thread -> Qt main thread, via a signal)
# --------------------------------------------------------------------------

class DataBridge(QtCore.QObject):
    data_ready = QtCore.Signal(object)  # object: keeps category order (dict would be re-sorted by Qt)


# --------------------------------------------------------------------------
# Device details - the HWiNFO-style "what exactly IS this hardware" view.
# Each collector returns a list of groups: [(group_title, [(key, value)])].
# Everything here is read defensively; a missing tool or sysfs file just
# means that row (or group) is left out.
# --------------------------------------------------------------------------

def run_c(cmd, timeout=4):
    """Like run(), but forces the C locale so tool output is parseable."""
    try:
        result = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout,
            env={**os.environ, "LC_ALL": "C"},
        )
        if result.returncode == 0:
            return result.stdout
    except Exception:
        pass
    return None


def human_bytes(n, decimal=False):
    try:
        n = float(n)
    except (TypeError, ValueError):
        return "-"
    base = 1000.0 if decimal else 1024.0
    units = ("B", "KB", "MB", "GB", "TB", "PB") if decimal else ("B", "KiB", "MiB", "GiB", "TiB", "PiB")
    for unit in units:
        if abs(n) < base or unit == units[-1]:
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.2f} {unit}"
        n /= base


def cap_str(n):
    return f"{human_bytes(n, True)} ({human_bytes(n)})"


def _add(rows, key, value):
    if value is None:
        return
    value = str(value).strip()
    if value:
        rows.append((key, value))


def _kv_lines(text, sep=":"):
    out = {}
    for line in (text or "").splitlines():
        if sep in line:
            key, _, value = line.partition(sep)
            out[key.strip()] = value.strip()
    return out


def _dig(data, *keys):
    for key in keys:
        if not isinstance(data, dict) or key not in data:
            return None
        data = data[key]
    return data


def _meminfo():
    info = {}
    for line in (read_sysfs("/proc/meminfo") or "").splitlines():
        key, _, rest = line.partition(":")
        parts = rest.split()
        if not parts:
            continue
        try:
            value = int(parts[0])
        except ValueError:
            continue
        info[key.strip()] = value * 1024 if len(parts) > 1 and parts[1] == "kB" else value
    return info


# -- privileged (admin) data: dmidecode + SMART --------------------------------

# Fixed command string, run through /bin/sh by pkexec, so the admin prompt
# appears once and no user-writable script is ever run as root.
def priv_script(nonce):
    """The fixed command that runs as root. Its section markers carry a random
    one-off token, so nothing the tools themselves print can pass for one."""
    mark = f"@@@{nonce}:"
    return (f'echo "{mark}DMIDECODE"; dmidecode 2>/dev/null; '
            f'for d in /dev/sd? /dev/nvme?n1; do [ -e "$d" ] || continue; '
            f'echo "{mark}SMART $d"; smartctl -a -j "$d" 2>/dev/null; done; true')


def parse_dmidecode(text):
    """Turns dmidecode output into [(block_title, [(key, value)])]."""
    blocks = []
    rows = None
    expect_title = False
    for line in text.splitlines():
        if line.startswith("Handle "):
            expect_title = True
            rows = None
            continue
        if not line.strip():
            continue
        if expect_title and not line[0].isspace():
            rows = []
            blocks.append((line.strip(), rows))
            expect_title = False
            continue
        if rows is None:
            continue
        if line.startswith("\t\t"):
            if rows:
                key, value = rows[-1]
                item = line.strip()
                rows[-1] = (key, f"{value}, {item}" if value else item)
        elif line.startswith("\t"):
            key, _, value = line.strip().partition(":")
            rows.append((key.strip(), value.strip()))
    return blocks


def fetch_privileged():
    """Runs dmidecode + smartctl as root via polkit (graphical password
    prompt). Returns (data_or_None, error_message)."""
    missing = [t for t in ("dmidecode", "smartctl") if not shutil.which(t)]
    pkexec = find_pkexec()
    if not pkexec:
        return None, "pkexec (polkit) was not found, so admin-only details can't be loaded."
    nonce = secrets.token_hex(8)
    mark = f"@@@{nonce}:"
    try:
        result = subprocess.run(
            [pkexec, "/bin/sh", "-c", priv_script(nonce)],
            capture_output=True, text=True, timeout=180,
        )
    except Exception as exc:
        return None, f"Could not run pkexec: {exc}"
    if result.returncode in (126, 127):
        return None, "Authentication was cancelled or denied."

    sections = {}
    current = None
    for line in result.stdout.splitlines():
        if line.startswith(mark):
            current = line[len(mark):].strip()
            sections[current] = []
        elif current is not None:
            sections[current].append(line)

    data = {"dmi": [], "smart": {}, "missing": missing}
    if "DMIDECODE" in sections:
        data["dmi"] = parse_dmidecode("\n".join(sections["DMIDECODE"]))
    for name, lines in sections.items():
        if name.startswith("SMART "):
            try:
                data["smart"][name.split(" ", 1)[1]] = json.loads("\n".join(lines))
            except ValueError:
                pass
    return data, ""


def _priv_hint(priv, what):
    """A group telling the user how to unlock admin-only details."""
    rows = []
    if priv is None:
        _add(rows, "Not loaded", f"Click 'Load extended details...' (asks for your admin password) to read {what}.")
    elif priv.get("missing"):
        tools = " ".join(priv["missing"])
        _add(rows, "Missing tools", f"{tools} not installed: {install_cmd(pacman=tools, apt=tools, dnf=tools)}")
    return [("Extended details", rows)] if rows else []


def _dmi_blocks(priv, title):
    return [rows for t, rows in (priv or {}).get("dmi", []) if t == title]


def _pick(rows, keys):
    wanted = dict(rows)
    return [(k, wanted[k]) for k in keys if wanted.get(k) not in (None, "", "Not Specified", "Unknown")]


# -- System --------------------------------------------------------------------

CHASSIS_TYPES = {
    1: "Other", 2: "Unknown", 3: "Desktop", 4: "Low Profile Desktop", 5: "Pizza Box",
    6: "Mini Tower", 7: "Tower", 8: "Portable", 9: "Laptop", 10: "Notebook",
    11: "Handheld", 12: "Docking Station", 13: "All-in-One", 14: "Sub Notebook",
    15: "Space-saving", 16: "Lunch Box", 17: "Main Server Chassis", 23: "Rack Mount",
    24: "Sealed-case PC", 30: "Tablet", 31: "Convertible", 32: "Detachable",
    35: "Mini PC", 36: "Stick PC",
}


def system_details(priv):
    import platform
    groups = []

    os_info = {}
    for line in (read_sysfs("/etc/os-release") or "").splitlines():
        key, _, value = line.partition("=")
        os_info[key] = value.strip('"')
    rows = []
    _add(rows, "Operating system", os_info.get("PRETTY_NAME"))
    _add(rows, "Distribution ID", os_info.get("ID"))
    _add(rows, "Kernel", platform.release())
    _add(rows, "Kernel build", platform.version())
    _add(rows, "Architecture", platform.machine())
    _add(rows, "Kernel command line", read_sysfs("/proc/cmdline"))
    tainted = read_sysfs("/proc/sys/kernel/tainted")
    if tainted is not None:
        _add(rows, "Kernel tainted", "No" if tainted == "0" else f"Yes (flags: {tainted})")
    _add(rows, "Hostname", platform.node())
    secs = read_uptime_seconds()
    if secs is not None:
        secs = int(secs)
        _add(rows, "Uptime", f"{secs // 86400}d {secs % 86400 // 3600}h {secs % 3600 // 60}m")
    groups.append(("Operating system", rows))

    rows = []
    _add(rows, "Desktop", os.environ.get("XDG_CURRENT_DESKTOP"))
    _add(rows, "Session type", os.environ.get("XDG_SESSION_TYPE"))
    _add(rows, "Qt version", QtCore.qVersion())
    try:
        import PySide6
        _add(rows, "PySide6 version", PySide6.__version__)
    except Exception:
        pass
    _add(rows, "Python version", platform.python_version())
    groups.append(("Session & runtime", rows))

    rows = []
    efi = os.path.isdir("/sys/firmware/efi")
    _add(rows, "Boot mode", "UEFI" if efi else "Legacy BIOS")
    if efi:
        secure = "Unknown"
        for path in glob.glob("/sys/firmware/efi/efivars/SecureBoot-*"):
            try:
                with open(path, "rb") as f:
                    secure = "Enabled" if f.read()[-1:] == b"\x01" else "Disabled"
            except Exception:
                pass
        _add(rows, "Secure Boot", secure)
    tpms = sorted(glob.glob("/sys/class/tpm/tpm*"))
    if tpms:
        ver = read_sysfs(tpms[0] + "/tpm_version_major")
        _add(rows, "TPM", f"Present (version {ver}.x)" if ver else "Present")
    else:
        _add(rows, "TPM", "Not detected")
    groups.append(("Firmware & security", rows))

    rows = []
    for path, name, lib in hwmon_chips():
        driver_link = os.path.join(path, "device", "driver")
        driver = os.path.basename(os.path.realpath(driver_link)) if os.path.exists(driver_link) else None
        shown = chip_display_name(name)
        _add(rows, lib or name, shown + (f" (driver: {driver})" if driver and driver != name else ""))
    if not any(BOARD_CHIP_RE.match(name) for _, name, _ in hwmon_chips()):
        _add(rows, "Motherboard sensor chip", board_driver_hint() or "None loaded")
    groups.append(("Hardware monitoring chips", rows))

    smbios = {
        "System Information": ("Manufacturer", "Product Name", "Version", "Serial Number", "UUID", "SKU Number", "Family"),
        "BIOS Information": ("Vendor", "Version", "Release Date", "ROM Size", "BIOS Revision", "Firmware Revision"),
        "Base Board Information": ("Manufacturer", "Product Name", "Version", "Serial Number", "Asset Tag"),
        "Chassis Information": ("Manufacturer", "Type", "Version", "Serial Number"),
    }
    titles = {"System Information": "System", "BIOS Information": "BIOS / UEFI firmware",
              "Base Board Information": "Motherboard", "Chassis Information": "Chassis"}
    if priv and priv.get("dmi"):
        for block_title, keys in smbios.items():
            for rows_in in _dmi_blocks(priv, block_title)[:1]:
                groups.append((titles[block_title], _pick(rows_in, keys)))
    else:
        def dmi(name):
            return read_sysfs(f"/sys/class/dmi/id/{name}")
        rows = []
        _add(rows, "Manufacturer", dmi("sys_vendor"))
        _add(rows, "Product", dmi("product_name"))
        _add(rows, "Version", dmi("product_version"))
        _add(rows, "Family", dmi("product_family"))
        chassis = dmi("chassis_type")
        if chassis and chassis.isdigit():
            _add(rows, "Chassis type", CHASSIS_TYPES.get(int(chassis), chassis))
        groups.append(("System", rows))
        rows = []
        _add(rows, "Manufacturer", dmi("board_vendor"))
        _add(rows, "Model", dmi("board_name"))
        _add(rows, "Version", dmi("board_version"))
        groups.append(("Motherboard", rows))
        rows = []
        _add(rows, "Vendor", dmi("bios_vendor"))
        _add(rows, "Version", dmi("bios_version"))
        _add(rows, "Release date", dmi("bios_date"))
        _add(rows, "Release", dmi("bios_release"))
        groups.append(("BIOS / UEFI firmware", rows))
        groups.extend(_priv_hint(priv, "serial numbers, UUID and full SMBIOS data"))
    return groups


# -- CPU -----------------------------------------------------------------------

CPU_FEATURES = [
    ("SSE4.2", ("sse4_2",)), ("AVX", ("avx",)), ("AVX2", ("avx2",)),
    ("AVX-512", ("avx512f",)), ("FMA3", ("fma",)), ("AES-NI", ("aes",)),
    ("SHA extensions", ("sha_ni", "sha")), ("BMI2", ("bmi2",)), ("RDRAND", ("rdrand",)),
    ("Hardware virtualization (VT-x / AMD-V)", ("vmx", "svm")),
]


def cpu_details(priv):
    groups = []
    ls = _kv_lines(run_c(["lscpu"]))
    cpuinfo = read_sysfs("/proc/cpuinfo") or ""
    info = _kv_lines(cpuinfo.split("\n\n")[0], ":") if cpuinfo else {}

    rows = []
    _add(rows, "Model name", ls.get("Model name") or info.get("model name"))
    _add(rows, "Vendor", ls.get("Vendor ID") or info.get("vendor_id"))
    _add(rows, "Architecture", ls.get("Architecture"))
    _add(rows, "Family / Model / Stepping",
         " / ".join(v for v in (ls.get("CPU family"), ls.get("Model"), ls.get("Stepping")) if v))
    _add(rows, "Microcode", info.get("microcode"))
    _add(rows, "Sockets", ls.get("Socket(s)"))
    _add(rows, "Cores per socket", ls.get("Core(s) per socket"))
    _add(rows, "Threads per core", ls.get("Thread(s) per core"))
    _add(rows, "Logical CPUs", ls.get("CPU(s)"))
    _add(rows, "Address sizes", ls.get("Address sizes"))
    groups.append(("Processor", rows))

    rows = []
    for label, key in (("Minimum frequency", "CPU min MHz"), ("Maximum frequency", "CPU max MHz")):
        try:
            _add(rows, label, f"{float(ls[key]):.0f} MHz")
        except (KeyError, ValueError):
            pass
    if psutil:
        try:
            freq = psutil.cpu_freq()
            if freq:
                _add(rows, "Current frequency (average)", f"{freq.current:.0f} MHz")
        except Exception:
            pass
    cpufreq = "/sys/devices/system/cpu/cpu0/cpufreq/"
    _add(rows, "Scaling driver", read_sysfs(cpufreq + "scaling_driver"))
    _add(rows, "Governor", read_sysfs(cpufreq + "scaling_governor"))
    _add(rows, "Available governors", read_sysfs(cpufreq + "scaling_available_governors"))
    _add(rows, "Energy performance preference", read_sysfs(cpufreq + "energy_performance_preference"))
    for label, path in (("Intel P-state mode", "/sys/devices/system/cpu/intel_pstate/status"),
                        ("AMD P-state mode", "/sys/devices/system/cpu/amd_pstate/status")):
        _add(rows, label, read_sysfs(path))
    no_turbo = read_sysfs("/sys/devices/system/cpu/intel_pstate/no_turbo")
    boost = read_sysfs("/sys/devices/system/cpu/cpufreq/boost")
    if no_turbo is not None:
        _add(rows, "Turbo / boost", "Disabled" if no_turbo == "1" else "Enabled")
    elif boost is not None:
        _add(rows, "Turbo / boost", "Enabled" if boost == "1" else "Disabled")
    groups.append(("Frequency & power management", rows))

    rows = []
    for label, key in (("L1 data cache", "L1d cache"), ("L1 instruction cache", "L1i cache"),
                       ("L2 cache", "L2 cache"), ("L3 cache", "L3 cache")):
        _add(rows, label, ls.get(key))
    groups.append(("Cache", rows))

    flags_text = ls.get("Flags") or info.get("flags") or info.get("Features") or ""
    flags = set(flags_text.split())
    rows = []
    if flags:
        for label, names in CPU_FEATURES:
            rows.append((label, "Yes" if flags.intersection(names) else "No"))
        rows.append(("Total CPU flags", str(len(flags))))
        rows.append(("All CPU flags", " ".join(sorted(flags))))
    for key in ("Virtualization", "Hypervisor vendor", "Virtualization type"):
        _add(rows, key, ls.get(key))
    groups.append(("Features", rows))

    rows = [(k[len("Vulnerability "):], v) for k, v in ls.items() if k.startswith("Vulnerability ")]
    groups.append(("Security mitigations", rows))

    rows = []
    zones = sorted(glob.glob(f"{SYS_POWERCAP}/intel-rapl:?"))
    if zones:
        readable = read_sysfs(zones[0] + "/energy_uj") is not None
        _add(rows, "RAPL energy counters", "Present and readable" if readable
             else "Present, but only root can read them (kernel security restriction)")
    else:
        _add(rows, "RAPL energy counters", "Not present (CPU or kernel doesn't provide them)")
    chips = {read_sysfs(h + "/name") for h in glob.glob(f"{SYS_CLASS_HWMON}/hwmon*")}
    _add(rows, "amd_energy driver", "Loaded" if "amd_energy" in chips else "Not loaded (only some Zen CPUs support it)")
    _add(rows, "zenpower driver", "Loaded" if "zenpower" in chips else "Not loaded (optional out-of-tree driver for Ryzen)")
    _add(rows, "Admin helper (power / effective clocks)", {"idle": "Not started", "starting": "Waiting for authentication",
                                      "running": "Running", "denied": "Authentication cancelled",
                                      "stopped": "Stopped", "failed": "Could not start"}.get(RAPL_HELPER.state, RAPL_HELPER.state))
    groups.append(("Power sensors", rows))

    for proc in _dmi_blocks(priv, "Processor Information"):
        groups.append(("Processor (SMBIOS)", _pick(proc, (
            "Socket Designation", "Manufacturer", "Version", "Family", "Voltage",
            "External Clock", "Max Speed", "Current Speed", "Status",
            "Core Count", "Core Enabled", "Thread Count", "Part Number", "Serial Number"))))
    if priv is None:
        groups.extend(_priv_hint(priv, "socket and SMBIOS processor data"))
    return groups


# -- Memory --------------------------------------------------------------------

def memory_details(priv):
    groups = []
    mi = _meminfo()
    rows = []
    for label, key in (("Total RAM", "MemTotal"), ("Available", "MemAvailable"), ("Free", "MemFree"),
                       ("Buffers", "Buffers"), ("Page cache", "Cached"), ("Shared memory", "Shmem"),
                       ("Dirty pages", "Dirty"), ("Transparent huge pages in use", "AnonHugePages"),
                       ("Kernel slab", "Slab")):
        if key in mi:
            _add(rows, label, human_bytes(mi[key]))
    if mi.get("Hugepagesize"):
        _add(rows, "Huge page size", human_bytes(mi["Hugepagesize"]))
        _add(rows, "Huge pages reserved", mi.get("HugePages_Total"))
    thp = read_sysfs("/sys/kernel/mm/transparent_hugepage/enabled")
    if thp:
        _add(rows, "Transparent huge pages", thp)
    groups.append(("Memory usage", rows))

    rows = []
    swaps = (read_sysfs("/proc/swaps") or "").splitlines()[1:]
    for line in swaps:
        parts = line.split()
        if len(parts) >= 5:
            name, kind, size, used, prio = parts[:5]
            _add(rows, f"{name} ({kind})",
                 f"{human_bytes(int(size) * 1024)} total, {human_bytes(int(used) * 1024)} used, priority {prio}")
    if not rows:
        _add(rows, "Swap", "None configured")
    zswap = read_sysfs("/sys/module/zswap/parameters/enabled")
    if zswap:
        _add(rows, "zswap", "Enabled" if zswap in ("Y", "1") else "Disabled")
    groups.append(("Swap", rows))

    if priv and priv.get("dmi"):
        for arr in _dmi_blocks(priv, "Physical Memory Array"):
            groups.append(("Memory array", _pick(arr, (
                "Location", "Use", "Error Correction Type", "Maximum Capacity", "Number Of Devices"))))
        for dev in _dmi_blocks(priv, "Memory Device"):
            d = dict(dev)
            locator = d.get("Locator", "Slot")
            if d.get("Size", "").startswith("No Module"):
                groups.append((f"{locator} - empty", [("Status", "No module installed")]))
                continue
            title = f"{locator} - {d.get('Size', '?')} {d.get('Type', '')}".strip()
            groups.append((title, _pick(dev, (
                "Size", "Type", "Form Factor", "Speed", "Configured Memory Speed", "Manufacturer",
                "Part Number", "Serial Number", "Rank", "Bank Locator", "Data Width", "Total Width",
                "Configured Voltage", "Minimum Voltage", "Maximum Voltage"))))
    else:
        groups.extend(_priv_hint(priv, "per-DIMM details (size, speed, manufacturer, part number)"))
    return groups


# -- GPU -----------------------------------------------------------------------

PCI_VENDORS = {"0x10de": "NVIDIA", "0x1002": "AMD", "0x8086": "Intel"}


def _nvidia_query():
    if not shutil.which("nvidia-smi"):
        return {}
    fields = ["pci.bus_id", "name", "driver_version", "vbios_version", "memory.total",
              "pcie.link.gen.current", "pcie.link.gen.max", "pcie.link.width.current",
              "pcie.link.width.max", "power.limit", "power.max_limit",
              "clocks.max.graphics", "clocks.max.memory"]
    out = run_c(["nvidia-smi", "--query-gpu=" + ",".join(fields), "--format=csv,noheader,nounits"], timeout=6)
    result = {}
    for line in (out or "").splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) == len(fields):
            entry = dict(zip(fields, parts))
            result[entry["pci.bus_id"].lower()[-7:]] = entry
    return result


def _dpm_levels(path):
    """Parses amdgpu pp_dpm_* files into (current, max) strings."""
    lines = (read_sysfs(path) or "").splitlines()
    levels = [l.split(":", 1)[1].strip().rstrip("*").strip() for l in lines if ":" in l]
    current = next((l.split(":", 1)[1].strip().rstrip("*").strip() for l in lines if l.rstrip().endswith("*")), None)
    return current, (levels[-1] if levels else None)


def gpu_details(priv):
    groups = []
    nvidia = None
    for dev in sorted(glob.glob("/sys/bus/pci/devices/*")):
        cls = read_sysfs(dev + "/class") or ""
        if not cls.startswith("0x03"):
            continue
        addr = os.path.basename(dev)
        vendor = read_sysfs(dev + "/vendor") or ""
        device = read_sysfs(dev + "/device") or ""
        title = f"{PCI_VENDORS.get(vendor, 'Unknown vendor')} graphics device ({addr})"
        rows = []

        lspci = run_c(["lspci", "-nnk", "-s", addr])
        lines = (lspci or "").splitlines()
        if lines and "]: " in lines[0]:
            title = lines[0].split("]: ", 1)[1]
            _add(rows, "Device class", lines[0].split(" ", 1)[1].split(" [", 1)[0])
        for line in lines[1:]:
            line = line.strip()
            if line.startswith("Subsystem:"):
                _add(rows, "Subsystem", line.split(":", 1)[1])
            elif line.startswith("Kernel driver in use:"):
                _add(rows, "Kernel driver in use", line.split(":", 1)[1])
            elif line.startswith("Kernel modules:"):
                _add(rows, "Available kernel modules", line.split(":", 1)[1])
        _add(rows, "PCI address", addr)
        _add(rows, "PCI ID (vendor:device)", f"{vendor[2:]}:{device[2:]}")
        _add(rows, "Revision", read_sysfs(dev + "/revision"))
        if read_sysfs(dev + "/boot_vga") == "1":
            _add(rows, "Role", "Primary (boot) GPU")
        group_link = os.path.realpath(dev + "/iommu_group") if os.path.exists(dev + "/iommu_group") else None
        _add(rows, "IOMMU group", os.path.basename(group_link) if group_link else None)

        cur_speed = read_sysfs(dev + "/current_link_speed")
        cur_width = read_sysfs(dev + "/current_link_width")
        max_speed = read_sysfs(dev + "/max_link_speed")
        max_width = read_sysfs(dev + "/max_link_width")
        if cur_speed:
            _add(rows, "PCIe link (current)", f"{cur_speed} x{cur_width}")
        if max_speed:
            _add(rows, "PCIe link (maximum)", f"{max_speed} x{max_width}")
        _add(rows, "Runtime power state", read_sysfs(dev + "/power/runtime_status"))

        # AMD (amdgpu) details straight from sysfs
        for label, name in (("VRAM total", "mem_info_vram_total"), ("VRAM used", "mem_info_vram_used"),
                            ("GTT (shared system memory) total", "mem_info_gtt_total")):
            value = read_sysfs(f"{dev}/{name}")
            if value and value.isdigit():
                _add(rows, label, human_bytes(int(value)))
        _add(rows, "VBIOS version", read_sysfs(dev + "/vbios_version"))
        _add(rows, "Performance level", read_sysfs(dev + "/power_dpm_force_performance_level"))
        cur, top = _dpm_levels(dev + "/pp_dpm_sclk")
        if top:
            _add(rows, "Core clock (current / max level)", f"{cur or '?'} / {top}")
        cur, top = _dpm_levels(dev + "/pp_dpm_mclk")
        if top:
            _add(rows, "Memory clock (current / max level)", f"{cur or '?'} / {top}")
        for cap_file, label in (("power1_cap", "Power cap"), ("power1_cap_max", "Power cap (maximum)")):
            for path in glob.glob(f"{dev}/hwmon/hwmon*/{cap_file}"):
                value = read_sysfs(path)
                if value and value.isdigit():
                    _add(rows, label, f"{int(value) / 1_000_000:.0f} W")

        # DRM card: Intel frequencies, connected outputs
        for card in sorted(glob.glob("/sys/class/drm/card[0-9]")):
            if os.path.realpath(card + "/device") != os.path.realpath(dev):
                continue
            _add(rows, "DRM device", "/dev/dri/" + os.path.basename(card))
            for label, name in (("GPU frequency (current)", "gt_cur_freq_mhz"), ("GPU frequency (min)", "gt_min_freq_mhz"),
                                ("GPU frequency (max)", "gt_max_freq_mhz"), ("GPU frequency (boost)", "gt_boost_freq_mhz")):
                value = read_sysfs(f"{card}/{name}")
                if value:
                    _add(rows, label, f"{value} MHz")
            outputs = []
            for conn in sorted(glob.glob(card + "-*")):
                if read_sysfs(conn + "/status") == "connected":
                    outputs.append(os.path.basename(conn)[len(os.path.basename(card)) + 1:])
            _add(rows, "Connected outputs", ", ".join(outputs) if outputs else "None")

        if vendor == "0x10de":
            if nvidia is None:
                nvidia = _nvidia_query()
            nv = nvidia.get(addr.lower()[-7:])
            if nv:
                _add(rows, "NVIDIA driver version", nv["driver_version"])
                _add(rows, "VBIOS version", nv["vbios_version"])
                _add(rows, "VRAM total", f"{nv['memory.total']} MiB")
                _add(rows, "PCIe link (current, per driver)",
                     f"Gen {nv['pcie.link.gen.current']} x{nv['pcie.link.width.current']}")
                _add(rows, "PCIe link (maximum, per driver)",
                     f"Gen {nv['pcie.link.gen.max']} x{nv['pcie.link.width.max']}")
                _add(rows, "Power limit", f"{nv['power.limit']} W (max {nv['power.max_limit']} W)")
                _add(rows, "Max clocks (core / memory)",
                     f"{nv['clocks.max.graphics']} / {nv['clocks.max.memory']} MHz")
            elif not shutil.which("nvidia-smi"):
                _add(rows, "NVIDIA tools", f"nvidia-smi not found: {install_cmd(pacman='nvidia-utils')}")
        groups.append((title, rows))
    if not groups:
        groups.append(("Graphics", [("Status", "No PCI graphics device found")]))
    if not shutil.which("lspci"):
        groups.append(("Missing tool", [("pciutils", f"lspci not installed: {install_cmd(pacman='pciutils', apt='pciutils', dnf='pciutils')}")]))
    return groups


# -- Storage -------------------------------------------------------------------

def _smart_groups(js):
    groups = []
    rows = []
    passed = _dig(js, "smart_status", "passed")
    if passed is not None:
        _add(rows, "Overall health", "PASSED" if passed else "FAILED")
    _add(rows, "Temperature", f"{_dig(js, 'temperature', 'current')} \u00b0C" if _dig(js, "temperature", "current") is not None else None)
    hours = _dig(js, "power_on_time", "hours")
    if hours is not None:
        _add(rows, "Power-on time", f"{hours} h ({hours / 24:.0f} days)")
    _add(rows, "Power cycles", js.get("power_cycle_count"))
    _add(rows, "Form factor", _dig(js, "form_factor", "name"))
    _add(rows, "Interface speed", _dig(js, "interface_speed", "current", "string"))

    nvme = js.get("nvme_smart_health_information_log")
    if nvme:
        _add(rows, "Critical warning flags", nvme.get("critical_warning"))
        _add(rows, "Percentage used (wear)", f"{nvme['percentage_used']} %" if "percentage_used" in nvme else None)
        if "available_spare" in nvme:
            _add(rows, "Available spare", f"{nvme['available_spare']} % (threshold {nvme.get('available_spare_threshold', '?')} %)")
        if "data_units_written" in nvme:
            _add(rows, "Total data written", human_bytes(nvme["data_units_written"] * 512000, True))
        if "data_units_read" in nvme:
            _add(rows, "Total data read", human_bytes(nvme["data_units_read"] * 512000, True))
        _add(rows, "Unsafe shutdowns", nvme.get("unsafe_shutdowns"))
        _add(rows, "Media / data integrity errors", nvme.get("media_errors"))
        _add(rows, "Error log entries", nvme.get("num_err_log_entries"))
    groups.append(("SMART health", rows))

    table = _dig(js, "ata_smart_attributes", "table")
    if table:
        attr_rows = []
        for a in table:
            raw = _dig(a, "raw", "string") or _dig(a, "raw", "value")
            flag = f"  [FAILING: {a['when_failed']}]" if a.get("when_failed") not in (None, "", "-") else ""
            attr_rows.append((f"{a['id']:>3}  {a['name']}",
                              f"value {a['value']} / worst {a['worst']} / threshold {a['thresh']} / raw {raw}{flag}"))
        groups.append(("SMART attributes", attr_rows))
    return groups


def storage_details(priv):
    groups = []
    skip = ("loop", "ram", "zram", "sr", "fd", "dm-", "md")
    for blk in sorted(os.listdir("/sys/block")) if os.path.isdir("/sys/block") else []:
        if blk.startswith(skip) or re.match(r"mmcblk\d+(boot\d+|rpmb)$", blk):
            continue
        base = f"/sys/block/{blk}"
        dev_path = "/dev/" + blk
        props = {}
        for line in (run_c(["udevadm", "info", "--query=property", "--name=" + dev_path]) or "").splitlines():
            k, _, v = line.partition("=")
            props[k] = v

        nvme_ctrl = None
        m = re.match(r"(nvme\d+)n\d+", blk)
        if m:
            nvme_ctrl = f"/sys/class/nvme/{m.group(1)}"

        rows = []
        model = (read_sysfs(nvme_ctrl + "/model") if nvme_ctrl else None) or read_sysfs(base + "/device/model") \
            or props.get("ID_MODEL", "").replace("_", " ")
        _add(rows, "Model", model)
        _add(rows, "Vendor", read_sysfs(base + "/device/vendor"))
        _add(rows, "Firmware", (read_sysfs(nvme_ctrl + "/firmware_rev") if nvme_ctrl else None)
             or read_sysfs(base + "/device/rev") or props.get("ID_REVISION"))
        _add(rows, "Serial number", (read_sysfs(nvme_ctrl + "/serial") if nvme_ctrl else None)
             or props.get("ID_SERIAL_SHORT"))
        _add(rows, "WWN", props.get("ID_WWN"))

        size = safe_int(read_sysfs(base + "/size")) * 512
        _add(rows, "Capacity", cap_str(size) if size else None)
        rotational = read_sysfs(base + "/queue/rotational")
        if nvme_ctrl:
            kind = "NVMe SSD"
        elif rotational == "1":
            kind = "Hard disk (rotational)"
        elif rotational == "0":
            kind = "Solid-state drive"
        else:
            kind = None
        _add(rows, "Type", kind)
        bus = props.get("ID_BUS") or (read_sysfs(nvme_ctrl + "/transport") if nvme_ctrl else None)
        _add(rows, "Interface", bus)
        if nvme_ctrl:
            speed = read_sysfs(nvme_ctrl + "/device/current_link_speed")
            width = read_sysfs(nvme_ctrl + "/device/current_link_width")
            if speed:
                _add(rows, "PCIe link", f"{speed} x{width}")
            _add(rows, "Controller state", read_sysfs(nvme_ctrl + "/state"))
        _add(rows, "Logical / physical sector size",
             f"{read_sysfs(base + '/queue/logical_block_size')} / {read_sysfs(base + '/queue/physical_block_size')} bytes")
        sched = read_sysfs(base + "/queue/scheduler")
        _add(rows, "I/O scheduler", sched)
        _add(rows, "Removable", "Yes" if read_sysfs(base + "/removable") == "1" else "No")
        _add(rows, "Read-only", "Yes" if read_sysfs(base + "/ro") == "1" else "No")
        _add(rows, "Partition table", props.get("ID_PART_TABLE_TYPE"))
        title = f"{dev_path} - {model or 'Unknown drive'}"
        groups.append((title, rows))

        lsblk = run_c(["lsblk", "-J", "-o", "NAME,SIZE,FSTYPE,LABEL,MOUNTPOINT", dev_path])
        if lsblk:
            try:
                parts = []

                def walk(nodes, depth=0):
                    for n in nodes:
                        if depth:
                            desc = " ".join(x for x in (n.get("size"), n.get("fstype"),
                                                        f"\"{n['label']}\"" if n.get("label") else None) if x)
                            if n.get("mountpoint"):
                                desc += f" -> {n['mountpoint']}"
                            parts.append((n["name"], desc))
                        walk(n.get("children", []), depth + 1)
                walk(json.loads(lsblk).get("blockdevices", []))
                if parts:
                    groups.append((f"{dev_path} partitions", parts))
            except (ValueError, KeyError):
                pass

        smart = (priv or {}).get("smart", {}).get(dev_path)
        if smart:
            groups.extend((f"{dev_path} - {t}", r) for t, r in _smart_groups(smart))
    if priv is None or priv.get("missing"):
        groups.extend(_priv_hint(priv, "SMART health, wear and error counters"))
    return groups


# -- Network -------------------------------------------------------------------

def network_details(priv):
    groups = []
    if not os.path.isdir("/sys/class/net"):
        return groups
    addrs = psutil.net_if_addrs() if psutil else {}
    counters = psutil.net_io_counters(pernic=True) if psutil else {}
    for name in sorted(os.listdir("/sys/class/net")):
        if nic_is_noise(name):
            continue
        base = f"/sys/class/net/{name}"
        rows = []
        wireless = os.path.isdir(base + "/wireless") or os.path.isdir(base + "/phy80211")
        has_device = os.path.exists(base + "/device")
        _add(rows, "Type", "Wi-Fi" if wireless else ("Ethernet" if has_device else "Virtual / software interface"))
        _add(rows, "State", read_sysfs(base + "/operstate"))
        _add(rows, "MAC address", read_sysfs(base + "/address"))
        _add(rows, "MTU", read_sysfs(base + "/mtu"))
        speed = read_sysfs(base + "/speed")
        if speed and speed.lstrip("-").isdigit() and int(speed) > 0:
            _add(rows, "Link speed", f"{speed} Mb/s")
        _add(rows, "Duplex", read_sysfs(base + "/duplex"))
        if has_device:
            driver = os.path.realpath(base + "/device/driver") if os.path.exists(base + "/device/driver") else None
            _add(rows, "Driver", os.path.basename(driver) if driver else None)
            _add(rows, "Bus path", os.path.basename(os.path.realpath(base + "/device")))
            vendor, device = read_sysfs(base + "/device/vendor"), read_sysfs(base + "/device/device")
            if vendor and device:
                _add(rows, "Hardware ID (vendor:device)", f"{vendor[2:]}:{device[2:]}")
        for a in addrs.get(name, []):
            fam = getattr(a.family, "name", str(a.family))
            if fam == "AF_INET":
                _add(rows, "IPv4 address", f"{a.address} / {a.netmask}")
            elif fam == "AF_INET6":
                _add(rows, "IPv6 address", a.address.split("%")[0])
        c = counters.get(name)
        if c:
            _add(rows, "Received", f"{human_bytes(c.bytes_recv)} ({c.packets_recv} packets, {c.errin} errors, {c.dropin} dropped)")
            _add(rows, "Sent", f"{human_bytes(c.bytes_sent)} ({c.packets_sent} packets, {c.errout} errors, {c.dropout} dropped)")
        if wireless and shutil.which("iw") and not name.startswith("-"):
            link = _kv_lines(run_c(["iw", "dev", name, "link"]))
            for key, label in (("SSID", "Connected network"), ("freq", "Frequency (MHz)"),
                               ("signal", "Signal"), ("rx bitrate", "Receive bitrate"), ("tx bitrate", "Transmit bitrate")):
                _add(rows, label, link.get(key))
        groups.append((name, rows))
    return groups


# -- Battery -------------------------------------------------------------------

def battery_details(priv):
    groups = []
    for supply in sorted(glob.glob("/sys/class/power_supply/*")):
        if read_sysfs(supply + "/type") != "Battery":
            continue

        def val(name):
            return read_sysfs(f"{supply}/{name}")

        def num(name):
            v = val(name)
            return int(v) if v and v.lstrip("-").isdigit() else None

        rows = []
        _add(rows, "Manufacturer", val("manufacturer"))
        _add(rows, "Model", val("model_name"))
        _add(rows, "Serial number", val("serial_number"))
        _add(rows, "Chemistry", val("technology"))
        _add(rows, "Status", val("status"))
        _add(rows, "Charge level", f"{val('capacity')} %" if val("capacity") else None)
        _add(rows, "Capacity level", val("capacity_level"))
        volt_design = num("voltage_min_design") or num("voltage_now")
        design = num("energy_full_design")
        full = num("energy_full")
        if design is None and num("charge_full_design") and volt_design:
            design = num("charge_full_design") * volt_design / 1_000_000
            full = num("charge_full") * volt_design / 1_000_000 if num("charge_full") else None
        if design:
            _add(rows, "Design capacity", f"{design / 1_000_000:.2f} Wh")
        if full:
            _add(rows, "Full-charge capacity", f"{full / 1_000_000:.2f} Wh")
        if design and full:
            _add(rows, "Wear level", f"{max(0.0, 100 - full / design * 100):.1f} % (health {full / design * 100:.1f} %)")
        _add(rows, "Cycle count", val("cycle_count"))
        if num("voltage_now"):
            _add(rows, "Voltage", f"{num('voltage_now') / 1_000_000:.2f} V")
        power = num("power_now")
        if power is None and num("current_now") and num("voltage_now"):
            power = abs(num("current_now")) * num("voltage_now") / 1_000_000
        if power:
            _add(rows, "Power draw", f"{abs(power) / 1_000_000:.2f} W")
        _add(rows, "Charge start threshold", f"{val('charge_control_start_threshold')} %" if val("charge_control_start_threshold") else None)
        _add(rows, "Charge stop threshold", f"{val('charge_control_end_threshold')} %" if val("charge_control_end_threshold") else None)
        groups.append((f"Battery ({os.path.basename(supply)})", rows))
    for supply in sorted(glob.glob("/sys/class/power_supply/*")):
        if read_sysfs(supply + "/type") == "Mains":
            online = read_sysfs(supply + "/online")
            groups.append((f"AC adapter ({os.path.basename(supply)})",
                           [("Connected", "Yes" if online == "1" else "No")]))
    return groups


# -- Collect everything --------------------------------------------------------

DETAIL_TABS = [
    ("System", system_details), ("CPU", cpu_details), ("Memory", memory_details),
    ("GPU", gpu_details), ("Storage", storage_details), ("Network", network_details),
    ("Battery", battery_details),
]


def collect_all(priv):
    """Gathers every Device Details tab in parallel, giving the whole job at
    most DETAILS_TIMEOUT seconds so one unresponsive device can't hang the window."""
    results = {}

    def work(name, func):
        try:
            results[name] = [(t, r) for t, r in func(priv) if r]
        except Exception as exc:
            results[name] = [("Error", [("Could not collect", f"{type(exc).__name__}: {exc}")])]

    threads = [(name, threading.Thread(target=work, args=(name, func), daemon=True)) for name, func in DETAIL_TABS]
    for _, thread in threads:
        thread.start()
    deadline = time.time() + DETAILS_TIMEOUT
    data = {}
    for name, thread in threads:
        thread.join(max(0.0, deadline - time.time()))
        if thread.is_alive():
            data[name] = [("Not responding", [("Status", "Reading this hardware took too long. Try Refresh.")])]
        else:
            data[name] = results.get(name, [])
    return data


# Rows whose values identify a person or a specific machine
SENSITIVE_KEYS = {"serial number", "uuid", "wwn", "mac address", "ipv4 address", "ipv6 address",
                  "hostname", "connected network", "asset tag"}
_REDACTIONS = [
    (re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"), "[uuid]"),
    (re.compile(r"\b(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}\b"), "[mac]"),
    (re.compile(r"(?<=/home/)[^/\s]+|(?<=/run/media/)[^/\s]+|(?<=/media/)[^/\s]+"), "[user]"),
]


def redact_data(data):
    """A copy of the report data with serial numbers, MAC/IP addresses, the
    hostname, Wi-Fi name, UUIDs and user names in paths replaced."""
    clean = {}
    for tab, groups in data.items():
        new_groups = []
        for title, rows in groups:
            new_rows = []
            for key, value in rows:
                if key.lower() in SENSITIVE_KEYS:
                    value = "[hidden]"
                else:
                    for pattern, replacement in _REDACTIONS:
                        value = pattern.sub(replacement, value)
                new_rows.append((key, value))
            new_groups.append((title, new_rows))
        clean[tab] = new_groups
    return clean


def report_text(data, redact=False):
    if redact:
        data = redact_data(data)
    lines = ["HW Monitor - device report", time.strftime("Generated %Y-%m-%d %H:%M:%S"), ""]
    for tab, groups in data.items():
        if not groups:
            continue
        lines += [f"===== {tab} =====", ""]
        for title, rows in groups:
            lines.append(f"[{title}]")
            width = max((len(k) for k, _ in rows), default=0)
            lines += [f"  {k.ljust(width)} : {v}" for k, v in rows]
            lines.append("")
    return "\n".join(lines)


# --------------------------------------------------------------------------
# Device details window
# --------------------------------------------------------------------------

class DetailsBridge(QtCore.QObject):
    done = QtCore.Signal(object, str)  # object: keeps tab order (dict would be re-sorted by Qt)


class DeviceDetailsDialog(QtWidgets.QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Device Details")
        self.setWindowIcon(QtGui.QIcon.fromTheme("utilities-system-monitor"))
        self.resize(940, 680)

        self.priv = None
        self.data = {}
        self.busy = False
        self.wanted_tab = "System"
        self._group_items = []

        self.bridge = DetailsBridge()
        self.bridge.done.connect(self._on_done)

        layout = QtWidgets.QVBoxLayout(self)
        top = QtWidgets.QHBoxLayout()
        self.status = QtWidgets.QLabel("Collecting device information...")
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        top.addWidget(self.status, 1)
        self.priv_btn = QtWidgets.QPushButton("Load extended details...")
        self.priv_btn.setToolTip(
            "Asks for your admin password (via polkit) to read DIMM modules, serial numbers\n"
            "and SMART drive health, which Linux only exposes to root.")
        self.priv_btn.clicked.connect(lambda: self._start(want_priv=True))
        top.addWidget(self.priv_btn)
        layout.addLayout(top)

        self.tabs = QtWidgets.QTabWidget()
        layout.addWidget(self.tabs, 1)

        buttons = QtWidgets.QHBoxLayout()
        self.refresh_btn = QtWidgets.QPushButton("Refresh")
        self.refresh_btn.clicked.connect(lambda: self._start(want_priv=False))
        copy_btn = QtWidgets.QPushButton("Copy report")
        copy_btn.clicked.connect(self._copy_report)
        save_btn = QtWidgets.QPushButton("Save report...")
        save_btn.clicked.connect(self._save_report)
        close_btn = QtWidgets.QPushButton("Close")
        close_btn.clicked.connect(self.close)
        for b in (self.refresh_btn, copy_btn, save_btn):
            buttons.addWidget(b)
        buttons.addStretch(1)
        buttons.addWidget(close_btn)
        self.redact_box = QtWidgets.QCheckBox(
            "Hide serial numbers, MAC/IP addresses, hostname and user names when copying or saving a report")
        self.redact_box.setChecked(True)
        self.redact_box.setToolTip("Recommended before posting a report anywhere public")
        layout.addWidget(self.redact_box)
        layout.addLayout(buttons)

        QtWidgets.QApplication.instance().paletteChanged.connect(self._recolor)

    # -- public ------------------------------------------------------------

    def open_tab(self, name=None):
        if name:
            self.wanted_tab = name
            for i in range(self.tabs.count()):
                if self.tabs.tabText(i) == name:
                    self.tabs.setCurrentIndex(i)
        self.show()
        self.raise_()
        self.activateWindow()
        self._start(want_priv=False)

    # -- collection --------------------------------------------------------

    def _start(self, want_priv):
        if self.busy:
            return
        self.busy = True
        self.priv_btn.setEnabled(False)
        self.refresh_btn.setEnabled(False)
        self.status.setText("Waiting for admin authentication..." if want_priv else "Collecting device information...")
        threading.Thread(target=self._worker, args=(want_priv,), daemon=True).start()

    def _worker(self, want_priv):
        message = ""
        if want_priv:
            priv, err = fetch_privileged()
            if priv is not None:
                self.priv = priv
                message = "Extended details loaded."
            else:
                message = err
        self.bridge.done.emit(collect_all(self.priv), message)

    def _on_done(self, data, message):
        self.busy = False
        self.data = data
        self.priv_btn.setEnabled(True)
        self.refresh_btn.setEnabled(True)
        self.priv_btn.setText("Reload extended details..." if self.priv else "Load extended details...")
        self.status.setText(message or ("Updated " + time.strftime("%H:%M:%S")
                                        + ("" if self.priv else " - some details need admin access")))
        self._rebuild()

    # -- rendering ---------------------------------------------------------

    def _rebuild(self):
        if self.tabs.count():
            self.wanted_tab = self.tabs.tabText(self.tabs.currentIndex())
        while self.tabs.count():
            widget = self.tabs.widget(0)
            self.tabs.removeTab(0)
            widget.deleteLater()
        self._group_items = []
        for name, groups in self.data.items():
            if groups:
                self.tabs.addTab(self._make_tree(groups), name)
        for i in range(self.tabs.count()):
            if self.tabs.tabText(i) == self.wanted_tab:
                self.tabs.setCurrentIndex(i)

    def _make_tree(self, groups):
        tree = QtWidgets.QTreeWidget()
        tree.setColumnCount(2)
        tree.setHeaderLabels(["Property", "Value"])
        tree.setUniformRowHeights(True)
        tree.setAlternatingRowColors(True)
        tree.setFont(monospace_font(10))
        header = tree.header()
        header.setSectionResizeMode(0, QtWidgets.QHeaderView.ResizeMode.Interactive)
        header.setSectionResizeMode(1, QtWidgets.QHeaderView.ResizeMode.Stretch)
        tree.setColumnWidth(0, 340)
        accent = QtGui.QBrush(theme_colors(self.palette())["accent"])
        for title, rows in groups:
            group = QtWidgets.QTreeWidgetItem([title])
            font = group.font(0)
            font.setBold(True)
            group.setFont(0, font)
            group.setForeground(0, accent)
            tree.addTopLevelItem(group)
            group.setFirstColumnSpanned(True)
            self._group_items.append(group)
            for key, value in rows:
                item = QtWidgets.QTreeWidgetItem([key, value])
                item.setToolTip(1, plain_tip(value))
                group.addChild(item)
            group.setExpanded(True)
        tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        tree.customContextMenuRequested.connect(lambda pos, t=tree: self._tree_menu(t, pos))
        shortcut = QtGui.QShortcut(QtGui.QKeySequence.StandardKey.Copy, tree)
        shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        shortcut.activated.connect(lambda t=tree: self._copy_selected(t))
        return tree

    def _recolor(self, palette=None):
        accent = QtGui.QBrush(theme_colors(self.palette())["accent"])
        for group in self._group_items:
            try:
                group.setForeground(0, accent)
            except RuntimeError:
                pass  # item already deleted by a rebuild

    # -- clipboard / export ------------------------------------------------

    def _tree_menu(self, tree, pos):
        item = tree.itemAt(pos)
        if item is None or item.childCount():
            return
        menu = QtWidgets.QMenu(self)
        copy_value = menu.addAction("Copy value")
        copy_row = menu.addAction("Copy row")
        chosen = menu.exec(tree.viewport().mapToGlobal(pos))
        clipboard = QtGui.QGuiApplication.clipboard()
        if chosen == copy_value:
            clipboard.setText(item.text(1))
        elif chosen == copy_row:
            clipboard.setText(f"{item.text(0)}: {item.text(1)}")

    def _copy_selected(self, tree):
        item = tree.currentItem()
        if item is not None and not item.childCount():
            QtGui.QGuiApplication.clipboard().setText(f"{item.text(0)}: {item.text(1)}")

    def _copy_report(self):
        QtGui.QGuiApplication.clipboard().setText(report_text(self.data, redact=self.redact_box.isChecked()))
        self.status.setText("Report copied to clipboard." + (" Personal identifiers hidden." if self.redact_box.isChecked() else ""))

    def _save_report(self):
        path, _ = QtWidgets.QFileDialog.getSaveFileName(
            self, "Save device report", time.strftime("hwmonitor-report-%Y%m%d.txt"), "Text files (*.txt)")
        if path:
            try:
                with open(path, "w", encoding="utf-8") as f:
                    f.write(report_text(self.data, redact=self.redact_box.isChecked()))
                self.status.setText(f"Report saved to {path}")
            except OSError as exc:
                self.status.setText(f"Could not save report: {exc}")


# --------------------------------------------------------------------------
# "Choose Sensors" window: which rows appear in the main list, and in what order
# --------------------------------------------------------------------------

def apply_saved_order(current, saved):
    """`current` items sorted by their position in `saved`; anything not in
    `saved` (a brand-new sensor, say) keeps its relative order at the end."""
    rank = {item: i for i, item in enumerate(saved)}
    known = sorted((x for x in current if x in rank), key=rank.get)
    return known + [x for x in current if x not in rank]


class _ReorderTree(QtWidgets.QTreeWidget):
    """A tree you can rearrange by dragging: devices move among devices, and a
    sensor moves only among the other sensors of its own device (never into
    another device, and never turning into a device itself)."""

    order_changed = QtCore.Signal()

    def __init__(self):
        super().__init__()
        # ExtendedSelection: Ctrl+Click toggles extra rows into the selection
        # (Shift+Click picks a range), so Move Up / Move Down and dragging can
        # act on several sensors at once.
        self.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.ExtendedSelection)
        self.setDragEnabled(True)
        self.setAcceptDrops(True)
        self.setDropIndicatorShown(True)
        self.setDragDropMode(QtWidgets.QAbstractItemView.DragDropMode.InternalMove)
        self.setDefaultDropAction(Qt.DropAction.MoveAction)

    @staticmethod
    def drop_allowed(source, target, indicator):
        Position = QtWidgets.QAbstractItemView.DropIndicatorPosition
        between = indicator in (Position.AboveItem, Position.BelowItem)
        if source is None:
            return False
        if source.parent() is None:  # a device
            if target is None:
                return indicator == Position.OnViewport  # empty space below the list: move to the end
            return target.parent() is None and between
        return target is not None and target.parent() is source.parent() and between

    def _screen_position(self, item):
        """Sort key: where a row sits on screen (device number, then row in device)."""
        parent = item.parent()
        if parent is None:
            return (self.indexOfTopLevelItem(item), -1)
        return (self.indexOfTopLevelItem(parent), parent.indexOfChild(item))

    def dropEvent(self, event):
        source = self.currentItem()
        target = self.itemAt(event.position().toPoint())
        if not self.drop_allowed(source, target, self.dropIndicatorPosition()):
            event.ignore()
            return
        # A drag with several rows selected moves them all, so every dragged
        # row has to be allowed to travel with the current one: sensors of one
        # device, or devices among devices. A mixed selection is refused
        # rather than letting a device end up inside another device, or a
        # sensor jump across devices.
        dragged = [item for item in self.selectedItems() if item is not source]
        for item in dragged:
            if item.parent() is not source.parent():
                event.ignore()
                return
        expanded = [(item, item.isExpanded()) for item in dragged]
        source_expanded = source.isExpanded()
        # Qt moves a multi-row drag in the order the rows were *selected*, not
        # the order they appear in, so Ctrl+Clicking bottom-to-top would flip
        # the group. Re-selecting them top-to-bottom first keeps their on-screen
        # order intact when they land.
        for item in sorted(self.selectedItems(), key=self._screen_position):
            item.setSelected(False)
            item.setSelected(True)
        super().dropEvent(event)
        source.setExpanded(source_expanded)
        for item, was_expanded in expanded:
            item.setExpanded(was_expanded)
        # Keep the moved group selected so it can be dragged again immediately
        for item in dragged:
            item.setSelected(True)
        source.setSelected(True)
        self.order_changed.emit()


class SensorChooserDialog(QtWidgets.QDialog):
    """A checklist of every sensor, grouped by device, that also sets the order
    they appear in. `groups` is [(device_id, device_title, [(sensor_id, label,
    current_value_text)])] in the order currently shown, and `hidden` is the
    set of sensor ids that are currently unchecked. `defaults` is
    (device_ids, {device_id: [sensor_ids]}) in the app's natural order, used
    by the Restore default order button."""

    def __init__(self, groups, hidden, parent=None, defaults=None):
        super().__init__(parent)
        self.setWindowTitle("Choose Sensors")
        self.setWindowIcon(QtGui.QIcon.fromTheme("utilities-system-monitor"))
        self.resize(640, 720)
        self._busy = False
        self._leaves = []
        self._defaults = defaults or ([], {})

        layout = QtWidgets.QVBoxLayout(self)
        intro = QtWidgets.QLabel(
            "Check the sensors you want to see in the main list. Unchecked sensors are hidden, but "
            "are still recorded, so graphs and the summary bar keep working.\n"
            "To change the order, drag rows up or down, or select one or more rows (Ctrl+Click picks "
            "several at once) and use Move Up / Move Down. "
            "Devices can be moved among devices, and sensors within their own device.")
        intro.setWordWrap(True)
        layout.addWidget(intro)

        self.filter = QtWidgets.QLineEdit()
        self.filter.setPlaceholderText("Filter sensors (for example: temp, core, drive)...")
        self.filter.setClearButtonEnabled(True)
        self.filter.textChanged.connect(self._apply_filter)
        layout.addWidget(self.filter)

        self.tree = _ReorderTree()
        self.tree.setColumnCount(2)
        self.tree.setHeaderLabels(["Sensor", "Value now"])
        self.tree.setUniformRowHeights(True)
        self.tree.setAlternatingRowColors(True)
        header = self.tree.header()
        header.setSectionResizeMode(0, QtWidgets.QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(1, QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
        layout.addWidget(self.tree, 1)

        movable = (Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsUserCheckable
                   | Qt.ItemFlag.ItemIsSelectable | Qt.ItemFlag.ItemIsDragEnabled)
        for device_id, title, sensors in groups:
            device = QtWidgets.QTreeWidgetItem([title])
            device.setFlags(movable | Qt.ItemFlag.ItemIsDropEnabled)
            device.setData(0, Qt.ItemDataRole.UserRole, device_id)
            font = device.font(0)
            font.setBold(True)
            device.setFont(0, font)
            self.tree.addTopLevelItem(device)
            for sensor_id, label, value in sensors:
                item = QtWidgets.QTreeWidgetItem([label, value])
                item.setFlags(movable | Qt.ItemFlag.ItemNeverHasChildren)
                item.setCheckState(0, Qt.CheckState.Unchecked if sensor_id in hidden else Qt.CheckState.Checked)
                item.setData(0, Qt.ItemDataRole.UserRole, sensor_id)
                item.setTextAlignment(1, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                device.addChild(item)
                self._leaves.append(item)
            device.setExpanded(True)
            self._refresh_device(device)
        self.tree.itemChanged.connect(self._on_item_changed)
        self.tree.order_changed.connect(lambda: self._apply_filter(self.filter.text()))

        order_row = QtWidgets.QHBoxLayout()
        for text, tip, slot in (
            ("Move Up", "Move the selected rows up", lambda: self._move_selected(-1)),
            ("Move Down", "Move the selected rows down", lambda: self._move_selected(+1)),
            ("Collapse all", "Fold every device, which makes dragging devices around easier",
             lambda: self._set_expanded(False)),
            ("Expand all", "Unfold every device", lambda: self._set_expanded(True)),
            ("Restore default order", "Put devices and sensors back in the app's original order",
             self.restore_default_order),
        ):
            button = QtWidgets.QPushButton(text)
            button.setToolTip(tip)
            button.clicked.connect(slot)
            order_row.addWidget(button)
        order_row.addStretch(1)
        layout.addLayout(order_row)

        row = QtWidgets.QHBoxLayout()
        check_all = QtWidgets.QPushButton("Check all")
        check_all.setToolTip("Checks every sensor shown right now (respects the filter)")
        check_all.clicked.connect(lambda: self._set_visible(Qt.CheckState.Checked))
        uncheck_all = QtWidgets.QPushButton("Uncheck all")
        uncheck_all.setToolTip("Unchecks every sensor shown right now (respects the filter)")
        uncheck_all.clicked.connect(lambda: self._set_visible(Qt.CheckState.Unchecked))
        check_selected = QtWidgets.QPushButton("Check selected")
        check_selected.setToolTip(
            "Checks the selected rows (Ctrl+Click picks several); a selected device checks all its "
            "sensors; respects the filter")
        check_selected.clicked.connect(lambda: self._set_selected(Qt.CheckState.Checked))
        uncheck_selected = QtWidgets.QPushButton("Uncheck selected")
        uncheck_selected.setToolTip(
            "Unchecks the selected rows (Ctrl+Click picks several); a selected device unchecks all its "
            "sensors; respects the filter")
        uncheck_selected.clicked.connect(lambda: self._set_selected(Qt.CheckState.Unchecked))
        row.addWidget(check_all)
        row.addWidget(uncheck_all)
        row.addWidget(check_selected)
        row.addWidget(uncheck_selected)
        row.addStretch(1)
        buttons = QtWidgets.QDialogButtonBox(
            QtWidgets.QDialogButtonBox.StandardButton.Ok | QtWidgets.QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        row.addWidget(buttons)
        layout.addLayout(row)

    # -- check boxes -----------------------------------------------------

    def _refresh_device(self, device):
        """A device's own box mirrors its sensors: checked, unchecked, or partial."""
        states = [device.child(i).checkState(0) for i in range(device.childCount())]
        if states and all(s == Qt.CheckState.Checked for s in states):
            state = Qt.CheckState.Checked
        elif states and all(s == Qt.CheckState.Unchecked for s in states):
            state = Qt.CheckState.Unchecked
        else:
            state = Qt.CheckState.PartiallyChecked
        was, self._busy = self._busy, True
        device.setCheckState(0, state)
        self._busy = was

    def _on_item_changed(self, item, column):
        if column != 0 or self._busy:
            return
        self._busy = True
        try:
            if item.parent() is None:  # clicked a device: apply to all its sensors
                state = item.checkState(0)
                if state != Qt.CheckState.PartiallyChecked:
                    for i in range(item.childCount()):
                        item.child(i).setCheckState(0, state)
            else:
                self._refresh_device(item.parent())
        finally:
            self._busy = False

    def _set_visible(self, state):
        self._busy = True
        try:
            for item in self._leaves:
                if not item.isHidden() and not item.parent().isHidden():
                    item.setCheckState(0, state)
        finally:
            self._busy = False
        for i in range(self.tree.topLevelItemCount()):
            self._refresh_device(self.tree.topLevelItem(i))

    def _set_selected(self, state):
        """Checks or unchecks only the rows picked in the tree: Ctrl+Click puts
        several in the selection at once, and a picked device row stands for
        all of its sensors. With nothing picked there is nothing to do."""
        items = self.tree.selectedItems()
        if not items:
            return
        leaves = []
        for item in items:
            if item.parent() is None:  # a selected device means all of its sensors
                leaves.extend(item.child(i) for i in range(item.childCount()))
            else:
                leaves.append(item)
        # Respect the filter: only toggle rows that are currently visible
        leaves = [leaf for leaf in leaves if not leaf.isHidden() and not leaf.parent().isHidden()]
        self._busy = True
        try:
            for leaf in leaves:
                leaf.setCheckState(0, state)
        finally:
            self._busy = False
        for i in range(self.tree.topLevelItemCount()):
            self._refresh_device(self.tree.topLevelItem(i))

    def _apply_filter(self, text):
        text = text.strip().lower()
        for i in range(self.tree.topLevelItemCount()):
            device = self.tree.topLevelItem(i)
            device_matches = text in device.text(0).lower()
            any_shown = False
            for j in range(device.childCount()):
                child = device.child(j)
                sensor_id = (child.data(0, Qt.ItemDataRole.UserRole) or "").lower()
                shown = not text or device_matches or text in child.text(0).lower() or text in sensor_id
                child.setHidden(not shown)
                any_shown = any_shown or shown
            device.setHidden(not any_shown)
            if text:
                device.setExpanded(True)

    # -- ordering ---------------------------------------------------------

    def _set_expanded(self, expanded):
        for i in range(self.tree.topLevelItemCount()):
            self.tree.topLevelItem(i).setExpanded(expanded)

    def _move_selected(self, direction):
        """Moves every selected row one place up (-1) or down (+1) among its
        siblings, hopping over rows the filter is hiding. Ctrl+Click puts
        several rows in the selection at once; they then travel as a block.
        Sensors still only ever move within their own device and devices
        only among devices, so a selection spanning several devices (or
        mixing devices and sensors) simply moves each part on its own."""
        selected = self.tree.selectedItems()
        if not selected:
            item = self.tree.currentItem()  # nothing picked with Ctrl: fall back to the current row
            if item is None:
                return
            selected = [item]
        current = self.tree.currentItem()

        # Rows with different parents can never swap places, so each parent's
        # selected rows are moved as their own block.
        groups = {}
        for item in selected:
            groups.setdefault(item.parent(), []).append(item)

        moved = False
        for parent, items in groups.items():
            count = parent.childCount() if parent else self.tree.topLevelItemCount()

            def index_of(item):
                return parent.indexOfChild(item) if parent else self.tree.indexOfTopLevelItem(item)

            def sibling(i):
                return parent.child(i) if parent else self.tree.topLevelItem(i)

            # Walk the rows in the direction of travel, so the leading row of
            # a block moves first and the rest fall in behind it; a row whose
            # way is blocked by another selected row stays put (that row has
            # already moved, or couldn't).
            items.sort(key=index_of)
            if direction > 0:
                items.reverse()
            for item in items:
                index = index_of(item)
                target = index + direction
                while 0 <= target < count and sibling(target).isHidden():
                    target += direction
                if not 0 <= target < count:
                    continue  # already at the top / bottom
                if any(sibling(target) is other for other in items):
                    continue  # the row in the way is part of the moving block
                expanded = item.isExpanded()
                if parent:
                    parent.takeChild(index)
                    parent.insertChild(target, item)
                else:
                    self.tree.takeTopLevelItem(index)
                    self.tree.insertTopLevelItem(target, item)
                item.setExpanded(expanded)
                moved = True

        if not moved:
            return
        # Taking a row out of the tree deselects it, so pick the group again
        # to keep it ready for the next click of Move Up / Move Down.
        for item in selected:
            item.setSelected(True)
        if any(current is item for item in selected):
            self.tree.setCurrentItem(
                current, 0, QtCore.QItemSelectionModel.SelectionFlag.NoUpdate)
        self._apply_filter(self.filter.text())

    def restore_default_order(self):
        default_devices, default_sensors = self._defaults
        device_rank = {d: i for i, d in enumerate(default_devices)}
        sensor_rank = {s: i for ids in default_sensors.values() for i, s in enumerate(ids)}
        far = 10**9  # anything unknown sorts to the end, keeping its relative order
        devices = [self.tree.takeTopLevelItem(0) for _ in range(self.tree.topLevelItemCount())]
        devices.sort(key=lambda d: device_rank.get(d.data(0, Qt.ItemDataRole.UserRole), far))
        for device in devices:
            kids = device.takeChildren()
            kids.sort(key=lambda k: sensor_rank.get(k.data(0, Qt.ItemDataRole.UserRole), far))
            device.addChildren(kids)
            self.tree.addTopLevelItem(device)
            device.setExpanded(True)
        self._apply_filter(self.filter.text())

    # -- results ----------------------------------------------------------

    def listed_ids(self):
        return {item.data(0, Qt.ItemDataRole.UserRole) for item in self._leaves}

    def unchecked_ids(self):
        return {item.data(0, Qt.ItemDataRole.UserRole) for item in self._leaves
                if item.checkState(0) == Qt.CheckState.Unchecked}

    def device_order(self):
        return [self.tree.topLevelItem(i).data(0, Qt.ItemDataRole.UserRole)
                for i in range(self.tree.topLevelItemCount())]

    def sensor_order(self):
        order = {}
        for i in range(self.tree.topLevelItemCount()):
            device = self.tree.topLevelItem(i)
            order[device.data(0, Qt.ItemDataRole.UserRole)] = [
                device.child(j).data(0, Qt.ItemDataRole.UserRole) for j in range(device.childCount())]
        return order


# --------------------------------------------------------------------------
# Per-sensor customization: rename, rescale, alert thresholds
# --------------------------------------------------------------------------

def clean_custom(raw):
    """Validates the saved per-sensor customizations: {sensor id: {...}}.
    Anything malformed is dropped rather than allowed to break startup."""
    out = {}
    if not isinstance(raw, dict):
        return out
    for sid, c in raw.items():
        if not isinstance(sid, str) or not isinstance(c, dict):
            continue
        entry = {}
        if isinstance(c.get("label"), str) and c["label"].strip():
            entry["label"] = c["label"].strip()
        for key in ("mult", "add", "warn_above", "crit_above", "crit_below"):
            v = c.get(key)
            if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v):
                entry[key] = float(v)
        if entry.get("mult") == 1.0:
            entry.pop("mult")
        if entry.get("add") == 0.0:
            entry.pop("add")
        if c.get("notify") is True:
            entry["notify"] = True
        if entry:
            out[sid] = entry
    return out


def apply_custom(value, custom):
    """A raw reading with the sensor's multiplier and offset applied."""
    if not custom or isinstance(value, str):
        return value
    return value * custom.get("mult", 1.0) + custom.get("add", 0.0)


def severity_level(value, unit, custom):
    """'crit', 'warn' or None. A sensor's own thresholds win; without any,
    temperatures use 75 / 90 °C."""
    if isinstance(value, str) or isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    custom = custom or {}
    if any(k in custom for k in ("warn_above", "crit_above", "crit_below")):
        if "crit_above" in custom and value >= custom["crit_above"]:
            return "crit"
        if "crit_below" in custom and value <= custom["crit_below"]:
            return "crit"
        if "warn_above" in custom and value >= custom["warn_above"]:
            return "warn"
        return None
    if unit == "°C":
        if value >= 90:
            return "crit"
        if value >= 75:
            return "warn"
    return None


class SensorCustomizeDialog(QtWidgets.QDialog):
    """HWiNFO's 'Customize' for one sensor: its name, a multiplier and offset
    (to turn a raw chip voltage into the real rail voltage, say), and the
    levels that color it orange or red and can send a desktop notification."""

    def __init__(self, original_label, unit, custom, parent=None):
        super().__init__(parent)
        self.setWindowTitle(f"Customize - {original_label}")
        self.setWindowIcon(QtGui.QIcon.fromTheme("utilities-system-monitor"))
        self.unit = unit
        custom = dict(custom or {})
        form = QtWidgets.QFormLayout(self)

        original = QtWidgets.QLabel(original_label)
        original.setTextFormat(Qt.TextFormat.PlainText)
        form.addRow("Original name:", original)
        self.label_edit = QtWidgets.QLineEdit(custom.get("label", ""))
        self.label_edit.setPlaceholderText(original_label)
        form.addRow("Show as:", self.label_edit)

        def spin(value, decimals=4):
            box = QtWidgets.QDoubleSpinBox()
            box.setRange(-1e9, 1e9)
            box.setDecimals(decimals)
            box.setValue(value)
            return box

        self.mult = spin(custom.get("mult", 1.0))
        self.mult.setToolTip("The reading is multiplied by this, then the offset is added.\n"
                             "Example: a +12V line read through a 1:12 divider needs 12.")
        form.addRow("Multiply by:", self.mult)
        self.add = spin(custom.get("add", 0.0))
        form.addRow(f"Then add ({unit or 'units'}):", self.add)

        self.thresholds = {}
        for key, text in (("warn_above", "Orange (warning) at or above"),
                          ("crit_above", "Red (critical) at or above"),
                          ("crit_below", "Red (critical) at or below")):
            row = QtWidgets.QHBoxLayout()
            check = QtWidgets.QCheckBox()
            box = spin(custom.get(key, 0.0), 2)
            check.setChecked(key in custom)
            box.setEnabled(key in custom)
            check.toggled.connect(box.setEnabled)
            row.addWidget(check)
            row.addWidget(box, 1)
            if unit:
                row.addWidget(QtWidgets.QLabel(unit))
            form.addRow(text + ":", row)
            self.thresholds[key] = (check, box)
        hint = QtWidgets.QLabel("With no levels set, temperatures turn orange at 75 °C and red at 90 °C.")
        hint.setWordWrap(True)
        form.addRow(hint)

        self.notify = QtWidgets.QCheckBox("Send a desktop notification when it turns red")
        self.notify.setChecked(bool(custom.get("notify")))
        form.addRow(self.notify)

        buttons = QtWidgets.QDialogButtonBox(
            QtWidgets.QDialogButtonBox.StandardButton.Ok | QtWidgets.QDialogButtonBox.StandardButton.Cancel
            | QtWidgets.QDialogButtonBox.StandardButton.RestoreDefaults)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        buttons.button(QtWidgets.QDialogButtonBox.StandardButton.RestoreDefaults).clicked.connect(self._defaults)
        form.addRow(buttons)

    def _defaults(self):
        self.label_edit.clear()
        self.mult.setValue(1.0)
        self.add.setValue(0.0)
        for check, _ in self.thresholds.values():
            check.setChecked(False)
        self.notify.setChecked(False)

    def result_custom(self):
        c = {"label": self.label_edit.text(), "mult": self.mult.value(), "add": self.add.value(),
             "notify": self.notify.isChecked()}
        for key, (check, box) in self.thresholds.items():
            if check.isChecked():
                c[key] = box.value()
        return clean_custom({"x": c}).get("x", {})


# --------------------------------------------------------------------------
# Tray icons, desktop notifications
# --------------------------------------------------------------------------

def tray_value_text(value):
    """Short text for a tray icon: whole numbers, like HWiNFO's tray values."""
    if isinstance(value, str):
        return "?"
    if abs(value) < 10 and value != int(value):
        return f"{value:.1f}"
    return f"{value:.0f}"


def render_tray_icon(text, color, size=64):
    """A square icon with `text` drawn as large as it fits."""
    pixmap = QtGui.QPixmap(size, size)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QtGui.QPainter(pixmap)
    painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
    painter.setRenderHint(QtGui.QPainter.RenderHint.TextAntialiasing)
    font = QtGui.QFont()
    font.setBold(True)
    font.setStretch(QtGui.QFont.Stretch.SemiCondensed)
    font.setPixelSize(size)
    while font.pixelSize() > 8:
        if QtGui.QFontMetrics(font).horizontalAdvance(text) <= size - 2:
            break
        font.setPixelSize(font.pixelSize() - 2)
    painter.setFont(font)
    painter.setPen(color)
    painter.drawText(pixmap.rect(), Qt.AlignmentFlag.AlignCenter, text)
    painter.end()
    return QtGui.QIcon(pixmap)


def desktop_notify(title, body, tray=None):
    """Shows a desktop notification through the system tray icon if there is
    one (Plasma routes it to its notification center), else notify-send."""
    if tray is not None and tray.isVisible():
        tray.showMessage(title, body, QtWidgets.QSystemTrayIcon.MessageIcon.Warning, 8000)
        return
    tool = shutil.which("notify-send")
    if tool:
        try:
            subprocess.Popen([tool, "--app-name=HW Monitor", "--urgency=critical",
                              "--icon=utilities-system-monitor", title, html.escape(body)],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception:
            pass


# --------------------------------------------------------------------------
# On-screen overlay
# --------------------------------------------------------------------------

class OverlayWindow(QtWidgets.QWidget):
    """A small borderless, always-on-top panel with a few chosen readings,
    for keeping an eye on things while gaming. Drag it to move it;
    right-click to hide it."""

    moved = QtCore.Signal(QtCore.QPoint)
    hide_requested = QtCore.Signal()
    arrange_requested = QtCore.Signal()
    show_avg_toggled = QtCore.Signal(bool)

    def __init__(self):
        # Not a Qt.Tool window: KWin minimizes tool windows together with the
        # app's main window and hides them while the app isn't active. On X11
        # / XWayland the overlay bypasses the window manager altogether, so
        # it stays up when HW Monitor or its graphs are minimized, on every
        # virtual desktop and through "Show Desktop", and gets no taskbar
        # entry. (Native Wayland has no such option; there it's a normal
        # borderless, always-on-top window.)
        flags = (Qt.WindowType.Window | Qt.WindowType.FramelessWindowHint
                 | Qt.WindowType.WindowStaysOnTopHint | Qt.WindowType.WindowDoesNotAcceptFocus)
        if QtGui.QGuiApplication.platformName() == "xcb":
            flags |= Qt.WindowType.X11BypassWindowManagerHint
        super().__init__(None, flags)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setWindowTitle("HW Monitor overlay")
        self.rows = []  # [(label, value text, average text, 'warn' / 'crit' / None)]
        self.show_avg = True
        self._widths = None  # (labels shown, column widths): columns only grow while the labels stay the same
        self._drag = None
        self.setToolTip("Drag to move. Right-click to arrange its sensors or hide it.\n"
                        "Choose what it shows: right-click a sensor > Show in overlay.")
        self.set_rows([])

    PAD, GAP = 10, 16


    def set_show_avg(self, on):
        self.show_avg = bool(on)
        self._widths = None
        rows, self.rows = self.rows, None
        self.set_rows(rows if rows and rows[0][2] is not None else [])

    def set_rows(self, rows):
        """`rows` is [(label, current value text, average text, 'warn' / 'crit' / None)]."""
        if not rows:
            rows = [("Right-click a sensor", "> Show in overlay", None, None)]
        if rows == self.rows:
            return
        self.rows = rows
        fm = QtGui.QFontMetrics(monospace_font(10))
        averages = self.show_avg and rows[0][2] is not None
        header = ("", "now", "avg") if averages else None
        shown = rows + ([header + (None,)] if header else [])
        widths = [max(fm.horizontalAdvance(r[0]) for r in shown),
                  max(fm.horizontalAdvance(r[1]) for r in shown),
                  max(fm.horizontalAdvance(r[2] or "") for r in shown) if averages else 0]
        labels = tuple(r[0] for r in rows) + (averages,)
        if self._widths and self._widths[0] == labels:
            # Same sensors as before: let columns grow but not shrink, so the
            # panel doesn't twitch as digits come and go
            widths = [max(a, b) for a, b in zip(widths, self._widths[1])]
        self._widths = (labels, widths)
        lines = len(rows) + (1 if header else 0)
        width = self.PAD * 2 + widths[0] + self.GAP + widths[1] + ((self.GAP + widths[2]) if averages else 0)
        self.setFixedSize(width, fm.height() * lines + 14)
        self.update()

    def paintEvent(self, event):
        painter = QtGui.QPainter(self)
        painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
        # Theme colors, with everything (names, live values, averages) in the
        # theme's full-brightness text color so it all reads equally well
        colors = theme_colors(self.palette())
        background = QtGui.QColor(colors["window"])
        background.setAlpha(205)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(background)
        painter.drawRoundedRect(QtCore.QRectF(self.rect()), 6, 6)
        text = colors["text"]
        font = monospace_font(10)
        painter.setFont(font)
        fm = QtGui.QFontMetrics(font)
        y = 7 + fm.ascent()
        averages = self.show_avg and self.rows and self.rows[0][2] is not None
        right = self.width() - self.PAD
        if averages:
            # The average sits right of the live value: two right-aligned columns
            avg_right = right
            value_right = right - self._widths[1][2] - self.GAP
            painter.setPen(text)
            for word, edge in (("now", value_right), ("avg", avg_right)):
                painter.drawText(edge - fm.horizontalAdvance(word), y, word)
            y += fm.height()
        else:
            value_right = right
        for label, value, avg, level in self.rows:
            painter.setPen(text)
            painter.drawText(self.PAD, y, label)
            painter.setPen(colors["crit"] if level == "crit" else colors["warn"] if level == "warn" else text)
            painter.drawText(value_right - fm.horizontalAdvance(value), y, value)
            if averages and avg:
                painter.setPen(text)
                painter.drawText(avg_right - fm.horizontalAdvance(avg), y, avg)
            y += fm.height()
        painter.end()

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag = event.globalPosition().toPoint() - self.frameGeometry().topLeft()

    def mouseMoveEvent(self, event):
        if self._drag is not None:
            self.move(event.globalPosition().toPoint() - self._drag)

    def mouseReleaseEvent(self, event):
        if self._drag is not None:
            self._drag = None
            self.moved.emit(self.pos())

    def contextMenuEvent(self, event):
        menu = QtWidgets.QMenu(self)
        arrange = menu.addAction("Arrange sensors...")
        averages = menu.addAction("Show averages")
        averages.setCheckable(True)
        averages.setChecked(self.show_avg)
        hide = menu.addAction("Hide overlay")
        chosen = menu.exec(event.globalPos())
        if chosen == arrange:
            self.arrange_requested.emit()
        elif chosen == averages:
            self.show_avg_toggled.emit(averages.isChecked())
        elif chosen == hide:
            self.hide_requested.emit()


class OverlayOrderDialog(QtWidgets.QDialog):
    """Sets the order of the overlay's sensors (top to bottom), and removes
    sensors from it. `entries` is [(sensor id, label, value now)] in the
    current order; `on_change(order)` is called after every change so the
    overlay itself previews the new order while the dialog is open."""

    def __init__(self, entries, on_change=None, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Arrange Overlay Sensors")
        self.setWindowIcon(QtGui.QIcon.fromTheme("utilities-system-monitor"))
        self.resize(460, 420)
        self._on_change = on_change
        layout = QtWidgets.QVBoxLayout(self)
        intro = QtWidgets.QLabel(
            "Drag sensors into the order you want, or select some (Ctrl+Click picks several) and "
            "use the buttons. The overlay updates as you go. Add sensors by right-clicking them "
            "in the main list > Show in overlay.")
        intro.setWordWrap(True)
        layout.addWidget(intro)

        row = QtWidgets.QHBoxLayout()
        self.list = QtWidgets.QListWidget()
        self.list.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.ExtendedSelection)
        self.list.setDragDropMode(QtWidgets.QAbstractItemView.DragDropMode.InternalMove)
        self.list.setDefaultDropAction(Qt.DropAction.MoveAction)
        self.list.setFont(monospace_font(10))
        for sid, label, value in entries:
            text = f"{label}    {value}" if value else f"{label}    (not reporting right now)"
            item = QtWidgets.QListWidgetItem(text)
            item.setData(Qt.ItemDataRole.UserRole, sid)
            item.setToolTip(plain_tip(sid))
            self.list.addItem(item)
        self.list.model().rowsMoved.connect(lambda *_: self._changed())
        row.addWidget(self.list, 1)

        buttons = QtWidgets.QVBoxLayout()
        for text, tip, slot in (
            ("Move to Top", "Move the selected sensors to the top", lambda: self._move_to(0)),
            ("Move Up", "Move the selected sensors up one place", lambda: self._move(-1)),
            ("Move Down", "Move the selected sensors down one place", lambda: self._move(+1)),
            ("Move to Bottom", "Move the selected sensors to the bottom", lambda: self._move_to(None)),
            ("Remove", "Take the selected sensors off the overlay", self._remove),
        ):
            button = QtWidgets.QPushButton(text)
            button.setToolTip(tip)
            button.clicked.connect(slot)
            buttons.addWidget(button)
        buttons.addStretch(1)
        row.addLayout(buttons)
        layout.addLayout(row, 1)

        box = QtWidgets.QDialogButtonBox(
            QtWidgets.QDialogButtonBox.StandardButton.Ok | QtWidgets.QDialogButtonBox.StandardButton.Cancel)
        box.accepted.connect(self.accept)
        box.rejected.connect(self.reject)
        layout.addWidget(box)

    def order(self):
        return [self.list.item(i).data(Qt.ItemDataRole.UserRole) for i in range(self.list.count())]

    def _changed(self):
        if self._on_change:
            self._on_change(self.order())

    def _selected_rows(self):
        return sorted(self.list.row(item) for item in self.list.selectedItems())

    def _reselect(self, items):
        self.list.clearSelection()
        for item in items:
            item.setSelected(True)
        if items:
            self.list.setCurrentItem(items[0], QtCore.QItemSelectionModel.SelectionFlag.NoUpdate)
            self.list.scrollToItem(items[0])

    def _move(self, direction):
        """Moves each selected row one place, as a block: the leading row moves
        first, and a row blocked by another selected row stays put."""
        rows = self._selected_rows()
        if not rows:
            return
        if direction > 0:
            rows.reverse()
        moved_items = [self.list.item(r) for r in rows]
        selected = set(rows)
        changed = False
        for r in rows:
            target = r + direction
            if not 0 <= target < self.list.count() or target in selected:
                continue
            item = self.list.takeItem(r)
            self.list.insertItem(target, item)
            selected.discard(r)
            selected.add(target)
            changed = True
        self._reselect(moved_items)
        if changed:
            self._changed()

    def _move_to(self, position):
        """Moves the selected rows, in their current order, to the top (0) or bottom (None)."""
        rows = self._selected_rows()
        if not rows:
            return
        items = [self.list.takeItem(r) for r in reversed(rows)][::-1]
        insert_at = 0 if position == 0 else self.list.count()
        for offset, item in enumerate(items):
            self.list.insertItem(insert_at + offset, item)
        self._reselect(items)
        self._changed()

    def _remove(self):
        for r in reversed(self._selected_rows()):
            self.list.takeItem(r)
        self._changed()


# --------------------------------------------------------------------------
# Top processes
# --------------------------------------------------------------------------

def top_processes(limit=25):
    """[(name, pid, cpu % of the whole CPU, memory bytes)], busiest first.
    psutil keeps the Process objects between calls, so from the second call
    on, cpu_percent covers the time since the previous call."""
    if psutil is None:
        return []
    cores = psutil.cpu_count() or 1
    rows = []
    for p in psutil.process_iter(["pid", "name", "memory_info"]):
        try:
            cpu = p.cpu_percent(None) / cores
            mem = p.info["memory_info"].rss if p.info.get("memory_info") else 0
            rows.append((p.info.get("name") or "?", p.info["pid"], cpu, mem))
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue
    rows.sort(key=lambda r: (r[2], r[3]), reverse=True)
    return rows[:limit]


class _NumberItem(QtWidgets.QTableWidgetItem):
    """A table cell that sorts by its number, not its text."""

    def __init__(self, text, number):
        super().__init__(text)
        self.number = number
        self.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

    def __lt__(self, other):
        return self.number < getattr(other, "number", 0)


class TopProcessesBridge(QtCore.QObject):
    done = QtCore.Signal(object)


class TopProcessesDialog(QtWidgets.QDialog):
    REFRESH_MS = 2000

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Top Processes")
        self.setWindowIcon(QtGui.QIcon.fromTheme("utilities-system-monitor"))
        self.resize(620, 560)
        layout = QtWidgets.QVBoxLayout(self)
        note = QtWidgets.QLabel("The busiest programs right now. CPU is a share of the whole processor; "
                                "click a column header to sort.")
        note.setWordWrap(True)
        layout.addWidget(note)
        self.table = QtWidgets.QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(["Process", "PID", "CPU %", "Memory"])
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setFont(monospace_font(10))
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QtWidgets.QHeaderView.ResizeMode.Stretch)
        for col in (1, 2, 3):
            header.setSectionResizeMode(col, QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
        self.table.setSortingEnabled(True)
        self.table.sortByColumn(2, Qt.SortOrder.DescendingOrder)
        layout.addWidget(self.table, 1)
        self.bridge = TopProcessesBridge()
        self.bridge.done.connect(self._fill)
        self._busy = False
        self.timer = QtCore.QTimer(self)
        self.timer.timeout.connect(self._refresh)
        if psutil is None:
            note.setText("psutil is not installed, so process information is unavailable.")

    def showEvent(self, event):
        super().showEvent(event)
        self._refresh()
        self.timer.start(self.REFRESH_MS)

    def hideEvent(self, event):
        self.timer.stop()
        super().hideEvent(event)

    def _refresh(self):
        if self._busy or psutil is None:
            return
        self._busy = True

        def work():
            try:
                rows = top_processes()
            except Exception:
                rows = []
            self.bridge.done.emit(rows)
        threading.Thread(target=work, daemon=True).start()

    def _fill(self, rows):
        self._busy = False
        self.table.setSortingEnabled(False)
        self.table.setRowCount(len(rows))
        for r, (name, pid, cpu, mem) in enumerate(rows):
            name_item = QtWidgets.QTableWidgetItem(name)
            name_item.setToolTip(plain_tip(name))
            self.table.setItem(r, 0, name_item)
            self.table.setItem(r, 1, _NumberItem(str(pid), pid))
            self.table.setItem(r, 2, _NumberItem(f"{cpu:.1f}", cpu))
            self.table.setItem(r, 3, _NumberItem(human_bytes(mem), mem))
        self.table.setSortingEnabled(True)


# --------------------------------------------------------------------------
# CSV logging
# --------------------------------------------------------------------------

class CsvLogger:
    """Writes one row per update: date, time, then one column per sensor.
    The columns are fixed when logging starts (the sensors visible then);
    sensors that appear later aren't added, so the file stays a clean table."""

    def __init__(self, path):
        self.path = path
        self.file = open(path, "w", newline="", encoding="utf-8")
        self.writer = csv.writer(self.file)
        self.columns = None  # [sensor id]
        self.rows = 0

    def write(self, columns, values):
        """`columns` is [(sensor id, header text)] (used on the first call
        only), `values` is {sensor id: number}."""
        if self.columns is None:
            self.columns = [sid for sid, _ in columns]
            self.writer.writerow(["Date", "Time"] + [header for _, header in columns])
        now = time.localtime()
        row = [time.strftime("%Y-%m-%d", now), time.strftime("%H:%M:%S", now)]
        for sid in self.columns:
            v = values.get(sid)
            row.append("" if v is None else (f"{v:.4f}".rstrip("0").rstrip(".") if isinstance(v, float) else v))
        self.writer.writerow(row)
        self.file.flush()
        self.rows += 1

    def close(self):
        try:
            self.file.close()
        except Exception:
            pass


# --------------------------------------------------------------------------
# Qt application
# --------------------------------------------------------------------------

class HWMonitorWindow(QtWidgets.QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("HW Monitor")
        self.setWindowIcon(QtGui.QIcon.fromTheme("utilities-system-monitor"))
        self.resize(1100, 800)

        self.collectors = Collectors()
        self.hw_names = get_hardware_names()

        self.categories = [
            ("cpu", f"Processor [{self.hw_names['cpu']}]", self.collectors.collect_cpu),
            ("mem", self.hw_names["mem"], self.collectors.collect_memory),
        ]

        self.gpus = get_gpus()
        for i, gpu in enumerate(self.gpus):
            title = f"Graphics [{gpu['name']}]" if len(self.gpus) == 1 else f"Graphics {i+1} [{gpu['name']}]"
            self.categories.append((f"gpu{i}", title, lambda g=gpu: self.collectors.collect_gpu_device(g)))
        self.categories.append(("mobo", self.hw_names["mobo"], self.collectors.collect_lmsensors))

        groups = get_storage_groups()
        for i, (model_name, dev_names) in enumerate(groups):
            cat_id = f"disk_{i}"
            if len(dev_names) > 1:
                cat_title = f"Storage {i+1} [{model_name} ({len(dev_names)} Drives)]"
            else:
                cat_title = f"Storage {i+1} [{model_name}]"
            self.categories.append((cat_id, cat_title, lambda dns=dev_names: self.collectors.collect_storage_group(drive_names=dns)))

        self.categories.extend([
            ("net", self.hw_names["net"], self.collectors.collect_network),
            ("batt", "Battery", self.collectors.collect_battery),
        ])
        self._category_titles = {cid: title for cid, title, _ in self.categories}

        self.store = SensorStore()
        self.category_items = {}
        self.leaf_items = {}
        self.open_graphs = {}
        self._stuck = {}      # category id -> thread still stuck in a hung hardware read
        self._last_seen = {}  # (category, sensor) -> when it last reported, for cleaning up dead rows
        self.details_dialog = None
        self.settings = QtCore.QSettings("hwmonitor", "hwmonitor")
        self.hidden_sensors = set(self._load_setting("hidden_sensors", []))
        self.category_order = list(self._load_setting("category_order", []))
        self.sensor_order = dict(self._load_setting("sensor_order", {}))
        self._default_sensor_order = {}  # the app's natural order, for "Restore default order"
        self.sensor_custom = clean_custom(self._load_json("sensor_custom", {}))
        self.tray_sensors = list(self._load_setting("tray_sensors", []))
        self.overlay_sensors = list(self._load_setting("overlay_sensors", []))
        saved_graphs = self._load_json("open_graphs", [])
        self._saved_graphs = [g for g in saved_graphs if isinstance(g, dict)] if isinstance(saved_graphs, list) else []
        self._applies = 0         # data updates applied so far (graphs are restored on the 3rd)
        self._restoring = False
        self._alarm = {}          # sensor id -> last severity, for notifications
        self._alarm_sent = {}     # sensor id -> when the last notification went out
        self._logger = None
        self._closing = False
        self._quitting = False
        self.tray = None
        self.sensor_trays = {}
        self.top_dialog = None
        self.is_updating = False
        self.is_alive = True

        self.bridge = DataBridge()
        self.bridge.data_ready.connect(self._apply_data)

        self._build_ui()
        self._setup_tray()
        self._setup_overlay()
        self._update_uptime()
        if self.admin_autostart_action.isChecked():
            self.collectors.rapl_helper.start()

        app = QtWidgets.QApplication.instance()
        app.paletteChanged.connect(self._on_palette_changed)

        if psutil:
            psutil.cpu_percent(interval=None)
            psutil.cpu_percent(interval=None, percpu=True)

        self.tick_timer = QtCore.QTimer(self)
        self.tick_timer.timeout.connect(self._on_tick)
        self.tick_timer.start(1000)
        self._start_update_thread()

    # -- UI construction ---------------------------------------------------

    def _build_ui(self):
        central = QtWidgets.QWidget()
        root = QtWidgets.QVBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        self.setCentralWidget(central)

        toolbar = QtWidgets.QToolBar()
        toolbar.setMovable(False)
        toolbar.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
        self.addToolBar(toolbar)
        reset_action = toolbar.addAction("Reset Min/Max")
        reset_action.triggered.connect(self._on_reset_clicked)
        details_action = toolbar.addAction("Device Details...")
        details_action.setShortcut("Ctrl+I")
        details_action.setToolTip("In-depth info on every device (Ctrl+I)")
        details_action.triggered.connect(lambda: self.show_details())
        choose_action = toolbar.addAction("Choose Sensors...")
        choose_action.setToolTip("Pick which sensors appear in the list")
        choose_action.triggered.connect(self._on_choose_sensors)
        top_action = toolbar.addAction("Top Processes...")
        top_action.setToolTip("The programs using the most CPU and memory right now")
        top_action.triggered.connect(self._show_top_processes)
        self.log_action = toolbar.addAction("Start Log...")
        self.log_action.setToolTip("Record every visible sensor to a CSV file, once a second")
        self.log_action.triggered.connect(self._toggle_log)
        self.overlay_action = toolbar.addAction("Overlay")
        self.overlay_action.setCheckable(True)
        self.overlay_action.setToolTip("A small always-on-top panel with the sensors you pick\n"
                                       "(right-click a sensor > Show in overlay)")
        self.overlay_action.toggled.connect(self._on_overlay_toggled)
        self.admin_action = toolbar.addAction("Admin Sensors...")
        self.admin_action.setToolTip(
            "Asks for your admin password once (per session) to read what only root can:\n"
            "per-core effective clocks, and CPU power on systems that restrict it.")
        self.admin_action.triggered.connect(self._on_enable_power)
        self.power_action = self.admin_action  # older name

        options = QtWidgets.QToolButton()
        options.setText("Options")
        options.setPopupMode(QtWidgets.QToolButton.ToolButtonPopupMode.InstantPopup)
        options_menu = QtWidgets.QMenu(options)
        self.tray_close_action = options_menu.addAction("Keep running in the system tray when closed")
        self.tray_close_action.setCheckable(True)
        self.tray_close_action.setChecked(self._load_json("close_to_tray", False) is True)
        self.tray_close_action.toggled.connect(lambda on: self._save_json("close_to_tray", on))
        self.admin_autostart_action = options_menu.addAction("Start admin sensors when the app starts")
        self.admin_autostart_action.setToolTip("Asks for your admin password at every launch")
        self.admin_autostart_action.setCheckable(True)
        self.admin_autostart_action.setChecked(self._load_json("admin_autostart", False) is True)
        self.admin_autostart_action.toggled.connect(lambda on: self._save_json("admin_autostart", on))
        options_menu.addSeparator()
        options_menu.addAction("Arrange overlay sensors...", self._arrange_overlay)
        options.setMenu(options_menu)
        toolbar.addWidget(options)

        self.summary_bar = QtWidgets.QFrame()
        self.summary_bar.setFrameShape(QtWidgets.QFrame.Shape.StyledPanel)
        summary_layout = QtWidgets.QHBoxLayout(self.summary_bar)
        summary_layout.setContentsMargins(8, 10, 8, 10)
        root.addWidget(self.summary_bar)

        self.summary_labels = {}
        for key, title in (
            ("cpu_load", "CPU Load"), ("cpu_temp", "CPU Temp"),
            ("mem_load", "Memory"), ("gpu_load", "GPU Load"),
            ("gpu_temp", "GPU Temp"), ("uptime", "Uptime"),
        ):
            card = QtWidgets.QVBoxLayout()
            val = QtWidgets.QLabel("--")
            val.setTextFormat(Qt.TextFormat.PlainText)
            val.setAlignment(Qt.AlignmentFlag.AlignHCenter)
            val_font = monospace_font(15)
            val_font.setBold(True)
            val.setFont(val_font)
            cap = QtWidgets.QLabel(title.upper())
            cap.setTextFormat(Qt.TextFormat.PlainText)
            cap.setAlignment(Qt.AlignmentFlag.AlignHCenter)
            cap_font = cap.font()
            cap_font.setPointSize(8)
            cap.setFont(cap_font)
            card.addWidget(val)
            card.addWidget(cap)
            summary_layout.addLayout(card)
            self.summary_labels[key] = val

        self.tree = QtWidgets.QTreeWidget()
        self.tree.setColumnCount(len(COLUMN_TITLES_QT))
        self.tree.setHeaderLabels(COLUMN_TITLES_QT)
        self.tree.setUniformRowHeights(True)
        self.tree.setFont(monospace_font(10))
        # Like Dolphin's "Automatic Column Width": the Sensor column stretches
        # to soak up all spare space, so the info columns stay pinned to the
        # right edge whether the window is maximized or not. The info columns
        # are sized to fit their content (see _fit_info_columns).
        header = self.tree.header()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(0, QtWidgets.QHeaderView.ResizeMode.Stretch)
        for i in range(1, len(COLUMN_TITLES_QT)):
            header.setSectionResizeMode(i, QtWidgets.QHeaderView.ResizeMode.Fixed)
            self.tree.setColumnWidth(i, 100)
        self.tree.itemDoubleClicked.connect(self._on_item_double_clicked)
        self.tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self._on_tree_menu)
        root.addWidget(self.tree, 1)

        self.status_label = QtWidgets.QLabel("")
        self.status_label.setTextFormat(Qt.TextFormat.PlainText)
        self.status_label.setContentsMargins(8, 4, 8, 4)
        status_font = self.status_label.font()
        status_font.setPointSize(9)
        self.status_label.setFont(status_font)
        root.addWidget(self.status_label)

    # -- Interaction ---------------------------------------------------

    # -- choosing which sensors are shown ----------------------------------

    def _load_json(self, key, default):
        """A saved JSON setting as-is (the caller checks its shape), or `default`."""
        try:
            raw = self.settings.value(key, None)
            return default if raw is None else json.loads(str(raw))
        except (ValueError, TypeError):
            return default

    def _save_json(self, key, value):
        self.settings.setValue(key, json.dumps(value))
        self.settings.sync()

    def _load_setting(self, key, default):
        """Saved settings are kept as JSON text (QSettings mangles one-item
        lists). A hand-edited or damaged file must never stop the app from
        starting, so anything that isn't exactly the expected shape is dropped."""
        try:
            value = json.loads(str(self.settings.value(key, "")))
        except (ValueError, TypeError):
            return default
        if isinstance(default, list):
            return [x for x in value if isinstance(x, str)] if isinstance(value, list) else default
        if isinstance(default, dict):
            if not isinstance(value, dict):
                return default
            return {k: [x for x in v if isinstance(x, str)] for k, v in value.items()
                    if isinstance(k, str) and isinstance(v, list)}
        return default

    def _save_settings(self):
        self.settings.setValue("hidden_sensors", json.dumps(sorted(self.hidden_sensors)))
        self.settings.setValue("category_order", json.dumps(self.category_order))
        self.settings.setValue("sensor_order", json.dumps(self.sensor_order))
        self.settings.sync()

    def _sensor_groups(self):
        """Every device and sensor seen so far, in the order currently shown:
        [(device id, device title, [(sensor id, label, value)])]."""
        groups = []
        for i in range(self.tree.topLevelItemCount()):
            cat = self.tree.topLevelItem(i)
            sensors = []
            for j in range(cat.childCount()):
                item = cat.child(j)
                sensors.append((item.data(0, Qt.ItemDataRole.UserRole), item.text(0), item.text(1)))
            groups.append((cat.data(0, Qt.ItemDataRole.UserRole + 1), cat.text(0), sensors))
        return groups

    def _apply_hidden_sensors(self, hidden):
        self.hidden_sensors = set(hidden)
        for item in self.leaf_items.values():
            item.setHidden(item.data(0, Qt.ItemDataRole.UserRole) in self.hidden_sensors)
        self._refresh_category_visibility()

    def _refresh_category_visibility(self):
        """A device whose sensors are all hidden disappears from the list too."""
        for cat in self.category_items.values():
            any_shown = any(not cat.child(i).isHidden() for i in range(cat.childCount()))
            if cat.isHidden() == any_shown:
                cat.setHidden(not any_shown)

    def _reapply_hidden_flags(self):
        """Taking rows out of the tree and putting them back (to reorder them)
        forgets which were hidden, so set that again from the saved choices."""
        for item in self.leaf_items.values():
            item.setHidden(item.data(0, Qt.ItemDataRole.UserRole) in self.hidden_sensors)
        self._refresh_category_visibility()

    def _apply_order(self):
        """Puts devices and their sensors into the saved order. Does nothing
        (cheaply) when they already are, so it's fine to call every update;
        sensors that show up later are slotted in as soon as they appear."""
        changed = False
        for cat_id, cat in self.category_items.items():
            saved = self.sensor_order.get(cat_id)
            if not saved:
                continue
            current = [cat.child(i).data(0, Qt.ItemDataRole.UserRole) for i in range(cat.childCount())]
            wanted = apply_saved_order(current, saved)
            if wanted != current:
                by_id = {item.data(0, Qt.ItemDataRole.UserRole): item for item in cat.takeChildren()}
                cat.addChildren([by_id[sid] for sid in wanted])
                changed = True
        if self.category_order:
            current = [self.tree.topLevelItem(i).data(0, Qt.ItemDataRole.UserRole + 1)
                       for i in range(self.tree.topLevelItemCount())]
            wanted = apply_saved_order(current, self.category_order)
            if wanted != current:
                expanded = {cid: item.isExpanded() for cid, item in self.category_items.items()}
                by_id = {}
                while self.tree.topLevelItemCount():
                    item = self.tree.takeTopLevelItem(0)
                    by_id[item.data(0, Qt.ItemDataRole.UserRole + 1)] = item
                for cid in wanted:
                    self.tree.addTopLevelItem(by_id[cid])
                for cid, item in self.category_items.items():
                    item.setExpanded(expanded.get(cid, True))
                changed = True
        if changed:
            self._reapply_hidden_flags()

    def _on_choose_sensors(self):
        defaults = ([cid for cid, _, _ in self.categories], self._default_sensor_order)
        dialog = SensorChooserDialog(self._sensor_groups(), self.hidden_sensors, self, defaults)
        if dialog.exec() != QtWidgets.QDialog.DialogCode.Accepted:
            return
        # keep choices for things that aren't on screen right now (a drive that's
        # unplugged, a GPU that's asleep), and replace the rest
        self.hidden_sensors = (self.hidden_sensors - dialog.listed_ids()) | dialog.unchecked_ids()
        shown_devices = dialog.device_order()
        self.category_order = shown_devices + [c for c in self.category_order if c not in shown_devices]
        for cat_id, ids in dialog.sensor_order().items():
            self.sensor_order[cat_id] = ids + [s for s in self.sensor_order.get(cat_id, []) if s not in ids]
        self._apply_order()
        self._apply_hidden_sensors(self.hidden_sensors)
        self._save_settings()

    def _on_enable_power(self):
        self.collectors.rapl_helper.start()
        self.admin_action.setVisible(False)
        self.status_label.setText("Waiting for admin authentication (CPU power / effective clocks)...")

    def _on_reset_clicked(self):
        self.store.reset_minmax()
        for win in self.open_graphs.values():
            win.refresh(self.store)

    # -- graphs ----------------------------------------------------------

    def _graphed_ids(self):
        return {sid for win in self.open_graphs.values() for sid in win.series_ids()}

    def _graph_showing(self, sensor_id):
        return next((w for w in self.open_graphs.values() if sensor_id in w.series_ids()), None)

    def _on_item_double_clicked(self, item, column):
        full_id = item.data(0, Qt.ItemDataRole.UserRole)
        if full_id:
            self._open_graph(full_id)

    def _open_graph(self, full_id, extra_ids=(), state=None, geometry=None):
        """Opens (or brings forward) the graph for a sensor. `extra_ids` are
        more sensors to plot in it, `state` its saved Y-axis settings and
        `geometry` a saved frame rectangle, when reopening a remembered graph."""
        d = self.store.data.get(full_id)
        if not d or d.get("is_text"):
            return None
        existing = self._graph_showing(full_id)
        if existing is not None:
            existing.raise_()
            existing.activateWindow()
            return existing
        win = GraphWindow(full_id, d["label"], d["unit"], self.store.get_history(full_id),
                          on_close=self._on_graph_closed)
        for sid in extra_ids:
            other = self.store.data.get(sid)
            if other and not other.get("is_text") and other["unit"] == d["unit"] and not self._graph_showing(sid):
                win.add_series(sid, other["label"], other["unit"], self.store.get_history(sid))
        if state:
            win.graph.set_y_mode(state.get("y_mode", "auto"), state.get("y_range"))
        target = self._restore_geometry(win, geometry) if geometry else None
        if target is None:
            target = self._place_graph(win)
        self.open_graphs[full_id] = win
        win.changed.connect(self._save_graphs)
        win.show()
        if target:
            # Once the window manager has framed the window, check it really
            # landed where intended and nudge it if not
            QtCore.QTimer.singleShot(250, lambda w=win, t=target: self._settle_graph(w, t))
        self._save_graphs()
        return win

    def _add_to_graph(self, full_id, win):
        d = self.store.data.get(full_id)
        if d and not d.get("is_text") and win in self.open_graphs.values():
            win.add_series(full_id, d["label"], d["unit"], self.store.get_history(full_id))
            win.raise_()

    def _save_graphs(self):
        """Remembers the open graphs (sensors, Y axis, position) for next launch."""
        if self._closing or self._restoring:
            return
        entries = []
        for win in self.open_graphs.values():
            entry = win.state()
            g = win.frameGeometry()
            entry["geom"] = [g.x(), g.y(), g.width(), g.height()]
            entries.append(entry)
        self._save_json("open_graphs", entries)

    def _restore_graphs(self):
        """Reopens the graphs that were open when the app last closed, as far
        as their sensors exist (a sleeping GPU's, say, may not yet)."""
        self._restoring = True
        try:
            for entry in self._saved_graphs:
                ids = [i for i in entry.get("ids", []) if isinstance(i, str)]
                geom = entry.get("geom")
                if not (isinstance(geom, list) and len(geom) == 4 and all(isinstance(v, int) for v in geom)):
                    geom = None
                if ids:
                    y_range = entry.get("y_range")
                    if not (isinstance(y_range, list) and len(y_range) == 2
                            and all(isinstance(v, (int, float)) for v in y_range)):
                        y_range = None
                    state = {"y_mode": entry.get("y_mode") if isinstance(entry.get("y_mode"), str) else "auto",
                             "y_range": y_range}
                    self._open_graph(ids[0], ids[1:], state, geom)
        finally:
            self._restoring = False
            self._saved_graphs = []
        self._save_graphs()

    def _frame_extras(self):
        """(extra width, extra height, left border, title bar height) the
        window manager adds around a window, measured on the main window."""
        frame, inner = self.frameGeometry(), self.geometry()
        return (max(0, frame.width() - inner.width()), max(0, frame.height() - inner.height()),
                max(0, inner.x() - frame.x()), max(0, inner.y() - frame.y()))

    def _restore_geometry(self, win, geom):
        """Puts a remembered graph back where it was, if that spot is still
        on a screen. Returns the frame's target corner, or None."""
        if QtGui.QGuiApplication.platformName().startswith("wayland"):
            return None
        x, y, w, h = geom
        if QtGui.QGuiApplication.screenAt(QtCore.QPoint(x + w // 2, y + h // 2)) is None:
            return None
        extra_w, extra_h, border_left, border_top = self._frame_extras()
        win.setGeometry(x + border_left, y + border_top, max(240, w - extra_w), max(170, h - extra_h))
        return (x, y)

    @staticmethod
    def _settle_graph(win, target):
        try:
            pos = win.frameGeometry().topLeft()
            if abs(pos.x() - target[0]) > 2 or abs(pos.y() - target[1]) > 2:
                win.move(*target)  # the frame size is known now, so this places the frame
        except RuntimeError:
            pass  # closed already

    def _place_graph(self, win):
        """Sizes a new graph window and puts it below the ones already open
        (see next_graph_position). Returns where its frame's top-left corner
        should end up, or None where the app may not position its own windows:
        on native Wayland the compositor decides instead."""
        if QtGui.QGuiApplication.platformName().startswith("wayland"):
            return None
        screen = self.screen() or QtGui.QGuiApplication.primaryScreen()
        if screen is None:
            return None
        avail = screen.availableGeometry()
        screen_area = (avail.x(), avail.y(), avail.width(), avail.height())
        # The window manager adds a title bar and borders around the window,
        # so a slot is the window plus the frame (measured on the main window).
        extra_w, extra_h, border_left, border_top = self._frame_extras()

        def rect(w):
            g = w.frameGeometry()
            return (g.x(), g.y(), g.width(), g.height())

        # Graphs fill the empty parts of the screen around the main window
        # (snapped to a half or a quarter, or anywhere leaving a wide enough
        # strip), each region full width, one graph below the other, with
        # row heights stretched to fill the region exactly. With nothing free
        # (main window maximized), they stack in a narrower column on the left.
        graphs = [rect(w) for w in self.open_graphs.values() if w.isVisible()]
        occupied = graphs + ([rect(self)] if self.isVisible() else [])
        regions = free_screen_regions(screen_area, rect(self), GraphWindow.MIN_COLUMN_WIDTH,
                                      GraphWindow.DEFAULT_HEIGHT + extra_h) if self.isVisible() else []
        if regions:
            candidates = [(r, r[2]) for r in regions]        # (region, slot width)
        else:
            candidates = [(screen_area, GraphWindow.FALLBACK_WIDTH + extra_w)]
            occupied = graphs  # nowhere free: stacking over the main window is fine

        spot = None
        for region, slot_w in candidates:
            win_h, slot_h = fitted_graph_height(region[3], GraphWindow.DEFAULT_HEIGHT, extra_h)
            win_w = slot_w - extra_w
            spot = next_graph_position(region, slot_w, slot_h, occupied)
            if spot:
                break
        if spot is None:
            # Every region is full: cascade from the newest graph, sized for the first region
            region, slot_w = candidates[0]
            win_h, _ = fitted_graph_height(region[3], GraphWindow.DEFAULT_HEIGHT, extra_h)
            win_w = slot_w - extra_w
            last = graphs[-1] if graphs else region
            spot = (last[0] + 32, last[1] + 32)
        # Before its first showing a window has no frame yet, so position the
        # window's contents: the window manager then adds the title bar above
        # them and the frame's top-left lands exactly on `spot`.
        win.setGeometry(spot[0] + border_left, spot[1] + border_top, win_w, win_h)
        return spot

    # -- right-click menu on a sensor --------------------------------------

    def _on_tree_menu(self, pos):
        item = self.tree.itemAt(pos)
        if item is None:
            return
        top = item.parent() or item
        cat_id = top.data(0, Qt.ItemDataRole.UserRole + 1)
        full_id = item.data(0, Qt.ItemDataRole.UserRole) if item.parent() else None
        d = self.store.data.get(full_id) if full_id else None
        numeric = bool(d) and not d.get("is_text")
        menu = QtWidgets.QMenu(self)
        actions = {}
        if full_id:
            open_graph = menu.addAction("Open graph")
            open_graph.setEnabled(numeric)
            actions[open_graph] = lambda: self._open_graph(full_id)
            add_menu = menu.addMenu("Add to graph")
            targets = [w for w in self.open_graphs.values()
                       if numeric and w.unit == d["unit"] and full_id not in w.series_ids()]
            for win in targets:
                actions[add_menu.addAction(win.windowTitle())] = lambda w=win: self._add_to_graph(full_id, w)
            add_menu.setEnabled(bool(targets))
            if numeric and not targets:
                add_menu.setToolTip("Open a graph of another sensor with the same unit first")
            menu.addSeparator()
            customize = menu.addAction("Customize (name, scaling, alerts)...")
            actions[customize] = lambda: self._customize(full_id, item)
            in_tray = menu.addAction("Show in system tray")
            in_tray.setCheckable(True)
            in_tray.setChecked(full_id in self.tray_sensors)
            in_tray.setEnabled(numeric and self.tray is not None)
            actions[in_tray] = lambda: self._toggle_listed(self.tray_sensors, "tray_sensors", full_id)
            in_overlay = menu.addAction("Show in overlay")
            in_overlay.setCheckable(True)
            in_overlay.setChecked(full_id in self.overlay_sensors)
            actions[in_overlay] = lambda: self._toggle_overlay_sensor(full_id)
            if self.overlay_sensors:
                arrange = menu.addAction("Arrange overlay sensors...")
                actions[arrange] = self._arrange_overlay
            hide = menu.addAction("Hide this sensor")
            hide.setToolTip("Bring it back with Choose Sensors...")
            actions[hide] = lambda: self._apply_hidden_sensors(self.hidden_sensors | {full_id}) or self._save_settings()
            menu.addSeparator()
        details = menu.addAction("Device details...")
        actions[details] = lambda: self.show_details(self._tab_for_category(cat_id))
        chosen = menu.exec(self.tree.viewport().mapToGlobal(pos))
        if chosen in actions:
            actions[chosen]()

    def _toggle_listed(self, listing, key, full_id):
        if full_id in listing:
            listing.remove(full_id)
        else:
            listing.append(full_id)
        self._save_json(key, listing)
        self._update_trays()
        self._update_overlay()

    def _arrange_overlay(self):
        """Lets the overlay's sensors be put in any order (and removed),
        previewing each change on the overlay itself."""
        entries = []
        for sid in self.overlay_sensors:
            d = self.store.data.get(sid)
            entries.append((sid, d["label"] if d else sid, self.store.row(sid)[0] if d else ""))
        original = list(self.overlay_sensors)

        def preview(order):
            self.overlay_sensors[:] = order
            self._update_overlay()

        dialog = OverlayOrderDialog(entries, preview, self)
        if self.overlay_sensors and not self.overlay_action.isChecked():
            self.overlay_action.setChecked(True)  # show it, so the preview can be seen
        if dialog.exec() == QtWidgets.QDialog.DialogCode.Accepted:
            self.overlay_sensors[:] = dialog.order()
        else:
            self.overlay_sensors[:] = original
        self._save_json("overlay_sensors", self.overlay_sensors)
        self._update_overlay()

    def _toggle_overlay_sensor(self, full_id):
        self._toggle_listed(self.overlay_sensors, "overlay_sensors", full_id)
        if full_id in self.overlay_sensors and not self.overlay_action.isChecked():
            self.overlay_action.setChecked(True)

    def _customize(self, full_id, item):
        original = item.data(0, Qt.ItemDataRole.UserRole + 2) or item.text(0)
        d = self.store.data.get(full_id)
        dialog = SensorCustomizeDialog(original, d["unit"] if d else "", self.sensor_custom.get(full_id), self)
        if dialog.exec() != QtWidgets.QDialog.DialogCode.Accepted:
            return
        old, new = self.sensor_custom.get(full_id, {}), dialog.result_custom()
        if new:
            self.sensor_custom[full_id] = new
        else:
            self.sensor_custom.pop(full_id, None)
        if (old.get("mult", 1.0), old.get("add", 0.0)) != (new.get("mult", 1.0), new.get("add", 0.0)):
            self.store.data.pop(full_id, None)  # rescaled: its min/max/average start over
        item.setText(0, new.get("label") or original)
        self._alarm.pop(full_id, None)
        self._save_json("sensor_custom", self.sensor_custom)

    @staticmethod
    def _tab_for_category(cat_id):
        if not cat_id:
            return None
        if cat_id.startswith("disk_"):
            return "Storage"
        if cat_id.startswith("gpu"):
            return "GPU"
        return {"cpu": "CPU", "mem": "Memory", "mobo": "System",
                "net": "Network", "batt": "Battery"}.get(cat_id)

    def show_details(self, tab=None):
        if self.details_dialog is None:
            self.details_dialog = DeviceDetailsDialog(self)
        self.details_dialog.open_tab(tab)

    def _show_top_processes(self):
        if self.top_dialog is None:
            self.top_dialog = TopProcessesDialog(self)
        self.top_dialog.show()
        self.top_dialog.raise_()
        self.top_dialog.activateWindow()

    def _on_graph_closed(self, sensor_id):
        self.open_graphs.pop(sensor_id, None)
        self._save_graphs()

    # -- CSV logging -----------------------------------------------------

    def _toggle_log(self):
        if self._logger is not None:
            logger, self._logger = self._logger, None
            logger.close()
            self.log_action.setText("Start Log...")
            self.status_label.setText(f"Log saved: {logger.path} ({logger.rows} rows)")
            return
        path, _ = QtWidgets.QFileDialog.getSaveFileName(
            self, "Log sensors to a CSV file", time.strftime("hwmonitor-log-%Y%m%d-%H%M%S.csv"),
            "CSV files (*.csv)")
        if not path:
            return
        try:
            self._logger = CsvLogger(path)
        except OSError as exc:
            self.status_label.setText(f"Could not start the log: {exc}")
            return
        self.log_action.setText("Stop Log")

    def _log_columns(self):
        """[(sensor id, header)] for every visible numeric sensor, in list order."""
        columns = []
        for i in range(self.tree.topLevelItemCount()):
            cat = self.tree.topLevelItem(i)
            for j in range(cat.childCount()):
                item = cat.child(j)
                sid = item.data(0, Qt.ItemDataRole.UserRole)
                d = self.store.data.get(sid)
                if item.isHidden() or not d or d.get("is_text"):
                    continue
                columns.append((sid, f"{d['label']} [{d['unit']}]" if d["unit"] else d["label"]))
        return columns

    def _write_log(self):
        if self._logger is None:
            return
        columns = self._log_columns() if self._logger.columns is None else None
        values = {sid: d["cur"] for sid, d in self.store.data.items() if not d.get("is_text") and "cur" in d}
        try:
            self._logger.write(columns, values)
        except OSError as exc:
            self._logger.close()
            self._logger = None
            self.log_action.setText("Start Log...")
            self.status_label.setText(f"Logging stopped: {exc}")

    # -- system tray -----------------------------------------------------

    def _tray_menu(self):
        menu = QtWidgets.QMenu(self)
        menu.addAction("Show / hide HW Monitor", self._toggle_window)
        menu.addAction(self.overlay_action)
        menu.addSeparator()
        menu.addAction("Quit", self._quit)
        return menu

    def _setup_tray(self):
        if not QtWidgets.QSystemTrayIcon.isSystemTrayAvailable():
            return
        icon = self.windowIcon()
        if icon.isNull():
            icon = render_tray_icon("HW", theme_colors(self.palette())["accent"])
        self.tray = QtWidgets.QSystemTrayIcon(icon, self)
        self.tray.setToolTip("HW Monitor")
        self._tray_context = self._tray_menu()
        self.tray.setContextMenu(self._tray_context)
        self.tray.activated.connect(self._on_tray_activated)
        self.tray.show()

    def _on_tray_activated(self, reason):
        if reason == QtWidgets.QSystemTrayIcon.ActivationReason.Trigger:
            self._toggle_window()

    def _toggle_window(self):
        if self.isVisible() and not self.isMinimized():
            self.hide()
        else:
            self.showNormal()
            self.raise_()
            self.activateWindow()

    def _quit(self):
        self._quitting = True
        self.close()

    def _update_trays(self):
        """One tray icon per chosen sensor, showing its current value."""
        if self.tray is None:
            return
        wanted = [sid for sid in self.tray_sensors
                  if sid in self.store.data and not self.store.data[sid].get("is_text")]
        for sid in list(self.sensor_trays):
            if sid not in wanted:
                self.sensor_trays.pop(sid).hide()
        colors = theme_colors(self.palette())
        for sid in wanted:
            d = self.store.data[sid]
            icon = self.sensor_trays.get(sid)
            if icon is None:
                icon = QtWidgets.QSystemTrayIcon(self)
                icon.setContextMenu(self._tray_context)
                icon.activated.connect(self._on_tray_activated)
                self.sensor_trays[sid] = icon
            level = severity_level(d["cur"], d["unit"], self.sensor_custom.get(sid))
            color = colors["crit"] if level == "crit" else colors["warn"] if level == "warn" else colors["text"]
            key = (tray_value_text(d["cur"]), color.name())
            if icon.property("hw_key") != repr(key):
                icon.setIcon(render_tray_icon(key[0], color))
                icon.setProperty("hw_key", repr(key))
            icon.setToolTip(f"{d['label']}: {self.store.row(sid)[0]}")
            if not icon.isVisible():
                icon.show()

    # -- overlay ---------------------------------------------------------

    def _setup_overlay(self):
        self.overlay = OverlayWindow()
        self.overlay.moved.connect(lambda p: self._save_json("overlay_pos", [p.x(), p.y()]))
        self.overlay.hide_requested.connect(lambda: self.overlay_action.setChecked(False))
        self.overlay.arrange_requested.connect(self._arrange_overlay)
        self.overlay.set_show_avg(self._load_json("overlay_show_avg", True) is not False)
        self.overlay.show_avg_toggled.connect(self._on_overlay_avg_toggled)
        pos = self._load_json("overlay_pos", None)
        if isinstance(pos, list) and len(pos) == 2 and all(isinstance(v, int) for v in pos) \
                and QtGui.QGuiApplication.screenAt(QtCore.QPoint(*pos)) is not None:
            self.overlay.move(*pos)
        else:
            screen = QtGui.QGuiApplication.primaryScreen()
            if screen:
                area = screen.availableGeometry()
                self.overlay.move(area.right() - 260, area.top() + 20)
        if self._load_json("overlay_visible", False) is True:
            self.overlay_action.setChecked(True)

    def _on_overlay_avg_toggled(self, on):
        self._save_json("overlay_show_avg", on)
        self.overlay.set_show_avg(on)
        self._update_overlay()

    def _on_overlay_toggled(self, on):
        self._save_json("overlay_visible", on)
        if on:
            self._update_overlay()
            self.overlay.show()
        else:
            self.overlay.hide()

    def _update_overlay(self):
        if not getattr(self, "overlay", None):
            return
        rows = []
        for sid in self.overlay_sensors:
            d = self.store.data.get(sid)
            if not d:
                continue
            level = severity_level(d["cur"], d["unit"], self.sensor_custom.get(sid))
            cur, _, _, avg = self.store.row(sid)
            rows.append((d["label"], cur, avg, level))
        self.overlay.set_rows(rows)
        if self.overlay.isVisible():
            self.overlay.update()
            self.overlay.raise_()  # stay above windows opened since

    # -- alerts ----------------------------------------------------------

    def _check_alarm(self, full_id, label, cur_text, level, custom):
        """A desktop notification when a sensor with notifications on turns
        red. It won't repeat until the value has left the red zone, and at
        most once a minute per sensor even if it flickers around the line."""
        previous = self._alarm.get(full_id)
        self._alarm[full_id] = level
        if level != "crit" or previous == "crit" or not (custom and custom.get("notify")):
            return
        now = time.time()
        if now - self._alarm_sent.get(full_id, 0) < 60:
            return
        self._alarm_sent[full_id] = now
        limits = []
        if "crit_above" in custom:
            limits.append(f"at or above {fmt_graph_value(custom['crit_above'])}")
        if "crit_below" in custom:
            limits.append(f"at or below {fmt_graph_value(custom['crit_below'])}")
        desktop_notify(f"{label}: {cur_text}", "Critical level reached (" + " / ".join(limits) + ")"
                       if limits else "Critical level reached", self.tray)

    def _on_palette_changed(self, palette):
        # Plasma theme (or accent color) changed while we're running -
        # recolor the bits we draw or color manually; everything else is
        # native Qt widgetry and re-themes itself automatically.
        colors = theme_colors(self.palette())
        for cat_id, item in self.category_items.items():
            item.setForeground(0, QtGui.QBrush(colors["accent"]))
        for win in self.open_graphs.values():
            win.graph.update()

    # -- Data loop ---------------------------------------------------

    def _on_tick(self):
        self._update_uptime()
        self._start_update_thread()

    def _update_uptime(self):
        seconds = read_uptime_seconds()
        self.summary_labels["uptime"].setText(fmt_uptime(seconds) if seconds is not None else "--")

    def _start_update_thread(self):
        if self.is_updating:
            return
        self.is_updating = True
        thread = threading.Thread(target=self._gather_data, daemon=True)
        thread.start()

    def _gather_data(self):
        """Reads every device in parallel, each in its own thread, and waits at
        most COLLECT_TIMEOUT seconds. A device whose driver hangs (a wedged GPU,
        a dying disk) is reported as 'not responding' and left alone until it
        recovers, instead of freezing every other sensor in the app."""
        results = {}
        threads = {}

        def work(cat_id, collector):
            try:
                results[cat_id] = collector()
            except Exception:
                results[cat_id] = []

        for cat_id, _, collector in self.categories:
            old = self._stuck.get(cat_id)
            if old is not None and old.is_alive():
                continue  # still hung from an earlier round: don't pile up more threads
            self._stuck.pop(cat_id, None)
            threads[cat_id] = threading.Thread(target=work, args=(cat_id, collector), daemon=True)
            threads[cat_id].start()
        deadline = time.time() + COLLECT_TIMEOUT
        for cat_id, thread in threads.items():
            thread.join(max(0.0, deadline - time.time()))
            if thread.is_alive():
                self._stuck[cat_id] = thread

        data = {}
        for cat_id, cat_title, _ in self.categories:
            if cat_id in self._stuck:
                data[cat_id] = (cat_title, [("stuck_hint", "Status", "not responding (waiting for the hardware)", "", None)])
            elif results.get(cat_id):
                data[cat_id] = (cat_title, results[cat_id])
        self.bridge.data_ready.emit(data)

    def _apply_data(self, data):
        if not self.is_alive:
            return

        self.is_updating = False
        colors = theme_colors(self.palette())

        for cat_id, (cat_title, rows) in data.items():
            try:
                self._apply_category(cat_id, cat_title, rows, colors)
            except Exception:
                traceback.print_exc()  # one bad device must not stop the others updating
        for cat_id in self.category_items:
            if cat_id not in data:
                self._mark_missing(cat_id, set())
        for step in (self._apply_order, self._refresh_category_visibility, self._fit_info_columns,
                     lambda: self.admin_action.setVisible(not self.collectors.rapl_helper.active),
                     self._update_summary, self._update_trays, self._update_overlay, self._write_log,
                     self._update_status):
            try:
                step()
            except Exception:
                traceback.print_exc()
        for win in list(self.open_graphs.values()):
            try:
                win.refresh(self.store)
            except Exception:
                traceback.print_exc()
        self._applies += 1
        if self._applies == 3 and self._saved_graphs:
            # By the third update every sensor has reported (speeds and power
            # need two samples), so remembered graphs can be reopened
            try:
                self._restore_graphs()
            except Exception:
                traceback.print_exc()

    def _update_status(self):
        text = "Last updated " + time.strftime("%H:%M:%S")
        if self._logger is not None:
            text += f"  -  logging to {os.path.basename(self._logger.path)} ({self._logger.rows} rows)"
        self.status_label.setText(text)

    def _apply_category(self, cat_id, cat_title, rows, colors):
        cat_item = self.category_items.get(cat_id)
        is_new_category = cat_item is None
        if is_new_category:
            cat_item = QtWidgets.QTreeWidgetItem([cat_title])
            font = cat_item.font(0)
            font.setBold(True)
            cat_item.setFont(0, font)
            cat_item.setForeground(0, QtGui.QBrush(colors["accent"]))
            self.tree.addTopLevelItem(cat_item)
            cat_item.setData(0, Qt.ItemDataRole.UserRole + 1, cat_id)
            self.category_items[cat_id] = cat_item

        seen = set()
        for sid, label, value, unit, dec in rows:
            if value is None:  # sensor present but reporting nothing (e.g. "[N/A]")
                continue
            seen.add(sid)
            full_id = f"{cat_id}.{sid}"
            original_label = label
            custom = self.sensor_custom.get(full_id)
            if custom:
                value = apply_custom(value, custom)
                label = custom.get("label", label)
            self.store.update(full_id, label, value, unit, dec if dec is not None else 1)
            cur, mn, mx, avg = self.store.row(full_id)
            level = severity_level(value, unit, custom)
            color = colors["crit"] if level == "crit" else colors["warn"] if level == "warn" else colors["text"]
            self._check_alarm(full_id, label, cur, level, custom)
            key = (cat_id, sid)
            leaf_item = self.leaf_items.get(key)
            if leaf_item is None:
                leaf_item = QtWidgets.QTreeWidgetItem([label, cur, mn, mx, avg])
                for col in range(1, len(COLUMN_TITLES_QT)):
                    leaf_item.setTextAlignment(col, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                leaf_item.setData(0, Qt.ItemDataRole.UserRole, full_id)
                cat_item.addChild(leaf_item)
                self.leaf_items[key] = leaf_item
                leaf_item.setHidden(full_id in self.hidden_sensors)
                self._default_sensor_order.setdefault(cat_id, []).append(full_id)
            else:
                leaf_item.setText(0, label)
                leaf_item.setText(1, cur)
                leaf_item.setText(2, mn)
                leaf_item.setText(3, mx)
                leaf_item.setText(4, avg)
            leaf_item.setData(0, Qt.ItemDataRole.UserRole + 2, original_label)
            leaf_item.setForeground(1, QtGui.QBrush(color))
            if isinstance(value, str):
                leaf_item.setToolTip(1, plain_tip(value))  # long hint text gets elided in the column
            self._last_seen[key] = time.time()

        self._mark_missing(cat_id, seen)
        if is_new_category:
            cat_item.setExpanded(True)

    def _mark_missing(self, cat_id, seen):
        """Rows a device stopped reporting (drive unplugged, GPU asleep, ...)
        show a dash instead of freezing on their last value."""
        muted = QtGui.QBrush(theme_colors(self.palette())["muted"])
        now = time.time()
        for (c, sid), item in list(self.leaf_items.items()):
            if c != cat_id or sid in seen:
                continue
            full_id = item.data(0, Qt.ItemDataRole.UserRole)
            gone_for_good = (cat_id == "net" or cat_id.startswith("disk_")) \
                and now - self._last_seen.get((c, sid), now) > PRUNE_AFTER and full_id not in self._graphed_ids()
            if sid.endswith("hint") or gone_for_good:
                # a how-to-enable note that is no longer needed, or an unplugged
                # drive / vanished network interface: remove the row for good
                item.parent().removeChild(item)
                del self.leaf_items[(c, sid)]
                self._last_seen.pop((c, sid), None)
                if gone_for_good:
                    self.store.data.pop(full_id, None)
                    if full_id in self._default_sensor_order.get(cat_id, []):
                        self._default_sensor_order[cat_id].remove(full_id)
            elif item.text(1) != "\u2014":
                item.setText(1, "\u2014")
                item.setForeground(1, muted)

    def _fit_info_columns(self):
        """Sizes the info columns to their content, but only ever grows them
        so values changing every second don't make the columns jitter."""
        header = self.tree.header()
        for col in range(1, len(COLUMN_TITLES_QT)):
            wanted = max(self.tree.sizeHintForColumn(col), header.sectionSizeHint(col)) + 16
            wanted = min(wanted, 180)  # long one-off hint text shouldn't hog the row
            if wanted > self.tree.columnWidth(col):
                self.tree.setColumnWidth(col, wanted)

    def _severity_color(self, value, unit, colors, custom=None):
        level = severity_level(value, unit, custom)
        return colors["crit"] if level == "crit" else colors["warn"] if level == "warn" else colors["text"]

    def _find_current(self, cat_id, sid):
        item = self.leaf_items.get((cat_id, sid))
        return item.text(1) if item else None

    def _find_cpu_temp(self):
        candidates = [(sid, item) for (c, sid), item in self.leaf_items.items() if c == "cpu" and sid.startswith("temp.")]
        if not candidates:
            return None
        for sid, item in candidates:
            if "package" in sid.lower():
                return item.text(1)
        return candidates[0][1].text(1)

    def _gpu_value(self, *sensor_ids):
        """Current text of a sensor from the main GPU: the one with the most
        dedicated memory (so a discrete GPU wins over an integrated one),
        falling back to any other GPU that reports it."""
        gpu_cats = [c for c, _, _ in self.categories if c.startswith("gpu")]
        gpu_cats.sort(key=lambda c: -(self.store.data.get(f"{c}.memtotal", {}).get("cur") or 0))
        for cat in gpu_cats:
            for sid in sensor_ids:
                text = self._find_current(cat, sid)
                if text and text != "\u2014":
                    return text
        return None

    def _update_summary(self):
        self.summary_labels["cpu_load"].setText(self._find_current("cpu", "total") or "--")
        self.summary_labels["cpu_temp"].setText(self._find_cpu_temp() or "--")
        self.summary_labels["mem_load"].setText(self._find_current("mem", "used_pct") or "--")
        self.summary_labels["gpu_load"].setText(self._gpu_value("load", "activity") or "--")
        self.summary_labels["gpu_temp"].setText(self._gpu_value("temp") or "--")

    def closeEvent(self, event):
        if self.tray is not None and self.tray_close_action.isChecked() and not self._quitting:
            # Keep monitoring (tray values, overlay, log, alerts) in the background
            event.ignore()
            self.hide()
            return
        self._save_graphs()  # remember the open graphs before they're closed below
        self._closing = True
        self.is_alive = False
        self.tick_timer.stop()
        for win in list(self.open_graphs.values()):
            win.close()
        for dialog in (self.details_dialog, self.top_dialog, getattr(self, "overlay", None)):
            if dialog is not None:
                dialog.close()
        if self._logger is not None:
            self._logger.close()
        for icon in [self.tray, *self.sensor_trays.values()]:
            if icon is not None:
                icon.hide()
        self.collectors.rapl_helper.stop()
        super().closeEvent(event)
        QtWidgets.QApplication.instance().quit()


def main():
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        print("Note: HW Monitor doesn't need to run as root, and shouldn't. It asks for administrator "
              "permission only for the few features that need it.", file=sys.stderr)
    # Wayland doesn't let an app choose where its windows open, so on a
    # Wayland session the graph windows couldn't be stacked in a column.
    # Running through XWayland (still themed by Plasma as usual) allows it.
    # "xcb;wayland" falls back to native Wayland if the X11 plugin can't
    # load. An explicit QT_QPA_PLATFORM always wins, and
    # HWMONITOR_NATIVE_WAYLAND=1 keeps native Wayland (KWin then places graphs).
    if (os.environ.get("XDG_SESSION_TYPE") == "wayland" and os.environ.get("DISPLAY")
            and "QT_QPA_PLATFORM" not in os.environ
            and os.environ.get("HWMONITOR_NATIVE_WAYLAND") != "1"):
        os.environ["QT_QPA_PLATFORM"] = "xcb;wayland"
    app = QtWidgets.QApplication(sys.argv)
    app.setApplicationName("HW Monitor")
    # The app ends when the main window really closes (not when it's hidden
    # in the tray, or when the last graph window happens to close)
    app.setQuitOnLastWindowClosed(False)
    win = HWMonitorWindow()
    win.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
