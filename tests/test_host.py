import collections
import json
import unittest

import helpers  # noqa: F401
from helpers import FIX, NOW, TMP, FakeRun

from runwatch.config import Config
from runwatch.probes import host as H
from runwatch.probes import host_linux, host_macos, host_windows

DU = collections.namedtuple("DU", "total used free")
GB = 1024 ** 3


def mac(name):
    return (FIX / "macos" / name).read_text(encoding="utf-8")


def ctx_for(platform="darwin", active=True, cfg_text="[host]\nvolumes = /data\n", state=None, now=NOW):
    return {"cfg": Config(text=cfg_text), "now": now, "platform": platform, "runs": [], "active": active,
            "state": {} if state is None else state, "runner": FakeRun(), "which": lambda b: None}


def reading(platform="darwin", free_gb=100, total_gb=1000, load=(1, 1, 1), cores=8, extra=None, hist=None, now=NOW):
    r = {"platform": platform, "disks": {"/data": {"free_gb": free_gb, "total_gb": total_gb,
                                                    "free_pct": round(100.0 * free_gb / total_gb, 1)}},
         "load": list(load), "cores": cores, "history": hist or []}
    r.update(extra or {})
    return r


def keys(findings):
    return sorted((f["key"], f["severity"]) for f in findings)


class MacParsers(unittest.TestCase):
    def test_therm(self):
        self.assertEqual(host_macos.parse_therm(mac("therm_apple.txt")), {"speed_limit": None, "scheduler_limit": None, "warnings": []})
        hot = host_macos.parse_therm(mac("therm_intel_hot.txt"))
        self.assertEqual(hot["speed_limit"], 65)
        self.assertEqual(host_macos.parse_therm(mac("therm_apple_warn.txt"))["warnings"], ["Note: Thermal warning level has been recorded at level 2"])

    def test_batt_swap_assertions(self):
        self.assertEqual(host_macos.parse_batt(mac("batt_ac.txt")), {"present": True, "percent": 96, "on_ac": True, "state": "charging"})
        self.assertEqual(host_macos.parse_batt(mac("batt_battery.txt"))["on_ac"], False)
        self.assertEqual(host_macos.parse_batt(mac("batt_desktop.txt")), {"present": False, "on_ac": True})
        self.assertEqual(host_macos.parse_swapusage(mac("swapusage.txt")), {"total_gb": 6.0, "used_gb": 5.46})
        self.assertFalse(host_macos.parse_assertions(mac("assertions_none.txt")))

    def test_read_through_injected_runner(self):
        run = FakeRun({"sysctl -n kern.memorystatus_level": "41\n", "sysctl -n vm.swapusage": mac("swapusage.txt"),
                       "pmset -g therm": mac("therm_apple.txt"), "pmset -g batt": mac("batt_battery.txt"),
                       "pmset -g assertions": mac("assertions_none.txt")})
        ctx = ctx_for()
        ctx["runner"] = run
        ctx["which"] = lambda b: b
        r = host_macos.read(ctx)
        self.assertEqual(r["memory"]["free_pct"], 41.0)
        self.assertFalse(r["battery"]["sleep_held"])
        for argv, kw in run.calls:
            self.assertEqual(kw["timeout"], 5)

    def test_stripped_path_falls_back_to_system_paths(self):
        run = FakeRun({"/usr/sbin/sysctl -n kern.memorystatus_level": "89\n",
                       "/usr/sbin/sysctl -n vm.swapusage": mac("swapusage.txt"),
                       "/usr/bin/pmset -g therm": mac("therm_apple.txt"),
                       "/usr/bin/pmset -g batt": mac("batt_ac.txt")})
        ctx = ctx_for()
        ctx["runner"] = run
        ctx["which"] = lambda b: None  # stripped PATH: neither sysctl nor pmset on PATH
        r = host_macos.read(ctx)
        self.assertEqual(r["memory"]["free_pct"], 89.0)
        self.assertEqual(r["swap"], {"total_gb": 6.0, "used_gb": 5.46})
        self.assertEqual([c[0][0] for c in run.calls],
                         ["/usr/sbin/sysctl", "/usr/sbin/sysctl", "/usr/bin/pmset", "/usr/bin/pmset"])
        self.assertEqual(host_macos._resolve(ctx, "memory_pressure"), "/usr/bin/memory_pressure")


class LinuxReader(unittest.TestCase):
    def test_fixture_tree(self):
        r = host_linux.read({}, root=str(FIX / "linux"))
        self.assertEqual(r["memory"]["free_pct"], 13.7)
        self.assertEqual(r["swap"], {"total_gb": 8.0, "used_gb": 7.0})
        self.assertEqual(r["psi"], {"some": 12.5, "full": 1.0})
        self.assertEqual(r["thermal"]["max_temp_c"], 91.0)
        self.assertAlmostEqual(r["thermal"]["freq_frac"], 1 / 3, places=2)
        self.assertEqual(r["battery"]["present"], True)
        self.assertEqual(r["battery"]["on_ac"], False)
        self.assertEqual(r["battery"]["percent"], 64)


class WindowsReader(unittest.TestCase):
    D = json.loads((FIX / "windows" / "ctypes.json").read_text())

    def test_injected_ctypes(self):
        times = iter([tuple(self.D["times0"]), tuple(self.D["times1"])])
        ctx = ctx_for("win32")
        r = host_windows.read(ctx, mem=lambda: self.D["mem"], power=lambda: self.D["power_desktop"],
                              times=lambda: next(times), sleep=lambda s: None)
        self.assertEqual(r["memory"]["free_pct"], 12.5)
        self.assertEqual(r["swap"], {"total_gb": 8.0, "used_gb": 6.0})
        self.assertEqual(r["battery"], {"present": False, "on_ac": True})
        self.assertEqual(r["thermal"], {"unsupported": True})
        self.assertEqual(r["cpu_busy_pct"], 90.0)
        self.assertEqual(ctx["state"]["win_cpu_times"], self.D["times1"])

    def test_battery_and_busy_from_previous_tick(self):
        b = host_windows.battery_from(self.D["power_battery"])
        self.assertEqual(b, {"present": True, "on_ac": False, "percent": 15, "state": "discharging"})
        ctx = ctx_for("win32", state={"win_cpu_times": self.D["times0"]})
        r = host_windows.read(ctx, mem=lambda: self.D["mem"], power=lambda: self.D["power_battery"],
                              times=lambda: tuple(self.D["times1"]), sleep=lambda s: self.fail("no sleep with a previous sample"))
        self.assertEqual(r["cpu_busy_pct"], 90.0)
        self.assertIn(("host.battery", "crit"), keys(H.judge({**r, "platform": "win32", "disks": {}, "history": []}, ctx)))


class DiskJudge(unittest.TestCase):
    def test_gb_lines_below_at_above(self):
        c = lambda: ctx_for(cfg_text="[host]\nvolumes=/data\ndisk_warn_pct = 0\ndisk_crit_pct = 0\n")  # noqa: E731
        self.assertEqual(keys(H.judge(reading(free_gb=14.9), c())), [("host.disk:/data", "crit")])
        self.assertEqual(keys(H.judge(reading(free_gb=15), c())), [("host.disk:/data", "warn")])
        self.assertEqual(keys(H.judge(reading(free_gb=24.9), c())), [("host.disk:/data", "warn")])
        self.assertEqual(keys(H.judge(reading(free_gb=25), c())), [])

    def j(self, free_gb, total_gb):
        return keys(H.judge(reading(free_gb=free_gb, total_gb=total_gb), ctx_for()))

    def test_gb_low_only_does_not_fire(self):
        # 1000 GB disk: 14.9 GB free is 1.49%, under both CRIT lines; a 100 GB disk at 14.9 GB is 14.9%, % not low.
        self.assertEqual(self.j(14.9, 100), [])
        self.assertEqual(self.j(24.9, 200), [])     # 12.45%: GB low, % not

    def test_percent_low_only_does_not_fire(self):
        # 1.8 TB disk with 40 GB free: 2.2%, under both % lines, but over both GB lines.
        self.assertEqual(self.j(40, 1800), [])
        self.assertEqual(self.j(25, 1800), [])      # at the WARN GB line: not under it

    def test_both_low_below_at_above(self):
        self.assertEqual(self.j(24.9, 1800), [("host.disk:/data", "warn")])  # the owner's Mac today: WARN, not CRIT
        self.assertEqual(self.j(15, 1800), [("host.disk:/data", "warn")])    # at the CRIT GB line
        self.assertEqual(self.j(14.9, 1800), [("host.disk:/data", "crit")])
        self.assertEqual(self.j(9.9, 100), [("host.disk:/data", "warn")])    # 9.9 GB and 9.9%: WARN both, CRIT % not
        self.assertEqual(self.j(4.9, 100), [("host.disk:/data", "crit")])    # 4.9 GB and 4.9%
        self.assertEqual(self.j(5, 100), [("host.disk:/data", "warn")])      # at the CRIT % line
        self.assertEqual(self.j(10, 100), [])                                # at the WARN % line
        f = H.judge(reading(free_gb=14.9, total_gb=1800), ctx_for())[0]
        self.assertIn("under the 15 GB and 5% lines", f["sentence"])
        self.assertIn("both", f["facts"]["rule"])

    def test_a_line_at_zero_is_not_used(self):
        cfg = "[host]\nvolumes=/data\ndisk_crit_gb = 0\ndisk_warn_gb = 0\n"
        self.assertEqual(keys(H.judge(reading(free_gb=40, total_gb=1000), ctx_for(cfg_text=cfg))), [("host.disk:/data", "crit")])
        cfg = "[host]\nvolumes=/data\ndisk_crit_gb = 0\ndisk_warn_gb = 0\ndisk_crit_pct = 0\ndisk_warn_pct = 0\n"
        self.assertEqual(keys(H.judge(reading(free_gb=1, total_gb=1000), ctx_for(cfg_text=cfg))), [])

    def test_trend(self):
        hist = [{"ts": NOW - 30 * 60, "disks": {"/data": 40.0}}, {"ts": NOW, "disks": {"/data": 30.0}}]
        self.assertEqual(keys(H.judge(reading(free_gb=30, total_gb=300, hist=hist), ctx_for())), [("host.disk_trend:/data", "warn")])
        hist = [{"ts": NOW - 30 * 60, "disks": {"/data": 31.0}}, {"ts": NOW, "disks": {"/data": 30.0}}]
        self.assertEqual(keys(H.judge(reading(free_gb=30, total_gb=300, hist=hist), ctx_for())), [])
        # On a 1.8 TB disk CRIT needs under 15 GB (5% is 90 GB): a fall to 15 GB is what the trend watches.
        hist = [{"ts": NOW - 30 * 60, "disks": {"/data": 40.0}}, {"ts": NOW, "disks": {"/data": 30.0}}]
        f = H.judge(reading(free_gb=30, total_gb=1800, hist=hist), ctx_for())
        self.assertEqual(keys(f), [("host.disk_trend:/data", "warn")])
        self.assertIn("under the 15 GB and 5% lines in 45 min", f[0]["sentence"])

    def test_read_dedupes_and_keeps_history(self):
        state = {}
        ctx = ctx_for(state=state)
        r = H.read_host(ctx, os_read=lambda c: {}, disk_usage=lambda v: DU(1000 * GB, 900 * GB, 100 * GB),
                        loadavg=lambda: (1.0, 2.0, 3.0), cpu_count=lambda: 4)
        self.assertEqual(r["disks"]["/data"]["free_gb"], 100.0)
        self.assertEqual(r["load"], [1.0, 2.0, 3.0])
        self.assertEqual(len(state["host_hist"]), 1)
        ctx2 = ctx_for(state=state, now=NOW + 40 * 60)
        H.read_host(ctx2, os_read=lambda c: {}, disk_usage=lambda v: DU(1000 * GB, 900 * GB, 100 * GB), loadavg=lambda: (1, 1, 1), cpu_count=lambda: 4)
        self.assertEqual(len(state["host_hist"]), 1)  # older than 35 min dropped


class MemoryJudge(unittest.TestCase):
    def j(self, free=None, swap=None, psi=None, hist=None, platform="darwin", cfg_text="[host]\nvolumes = /data\n"):
        extra = {}
        if free is not None:
            extra["memory"] = {"free_pct": free, "source": "test"}
        if swap:
            extra["swap"] = swap
        if psi:
            extra["psi"] = psi
        return keys(H.judge(reading(platform=platform, extra=extra, hist=hist), ctx_for(platform=platform, cfg_text=cfg_text)))

    def test_memory_lines(self):
        self.assertEqual(self.j(14.9), [("host.memory", "crit")])
        self.assertEqual(self.j(15), [("host.memory", "warn")])
        self.assertEqual(self.j(19.9), [("host.memory", "warn")])
        self.assertEqual(self.j(20), [])

    def test_swap(self):
        # Linux and Windows keep fixed-swap percent threshold
        for plat in ("linux", "win32"):
            self.assertEqual(self.j(swap={"total_gb": 6.0, "used_gb": 4.9}, platform=plat), [("host.swap", "warn")])
            self.assertEqual(self.j(swap={"total_gb": 6.0, "used_gb": 4.8}, platform=plat), [])
        # macOS dynamic_pager: healthy Macs routinely have >80% of allocated swap chunks used
        self.assertEqual(self.j(free=90, swap={"total_gb": 4.0, "used_gb": 3.3}, platform="darwin"), [])
        self.assertEqual(self.j(free=41, swap={"total_gb": 6.0, "used_gb": 5.46}, platform="darwin"), [])
        # macOS warns when absolute swap reaches swap_used_warn_gb (default 6 GB)
        self.assertEqual(self.j(free=50, swap={"total_gb": 8.0, "used_gb": 6.0}, platform="darwin"), [("host.swap", "warn")])
        self.assertEqual(self.j(free=50, swap={"total_gb": 8.0, "used_gb": 6.5}, platform="darwin",
                                cfg_text="[host]\nvolumes = /data\nswap_used_warn_gb = 10\n"), [])
        # macOS also warns when high swap % coincides with low free memory (< mem_free_warn)
        self.assertEqual(self.j(free=18, swap={"total_gb": 4.0, "used_gb": 3.5}, platform="darwin"),
                         [("host.memory", "warn"), ("host.swap", "warn")])
        # swap_rise_gb stays intact on macOS
        hist = [{"ts": NOW - 14 * 60, "disks": {}, "swap_used": 1.0}, {"ts": NOW, "disks": {}, "swap_used": 3.0}]
        self.assertEqual(self.j(swap={"total_gb": 8.0, "used_gb": 3.0}, hist=hist, platform="darwin"), [("host.swap_rise", "warn")])

    def test_psi(self):
        self.assertEqual(self.j(psi={"some": 10.5, "full": 0}), [("host.memory_pressure", "warn")])
        self.assertEqual(self.j(psi={"some": 10.0, "full": 0}), [])
        self.assertEqual(self.j(psi={"some": 30, "full": 5.5}), [("host.memory_pressure", "crit")])


class ThermalLoadBattery(unittest.TestCase):
    def test_mac_thermal(self):
        th = lambda t: keys(H.judge(reading(extra={"thermal": host_macos.parse_therm(mac(t))}), ctx_for()))  # noqa: E731
        self.assertEqual(th("therm_apple.txt"), [])
        self.assertEqual(th("therm_intel_hot.txt"), [("host.thermal", "crit")])
        self.assertEqual(th("therm_apple_warn.txt"), [("host.thermal", "warn")])
        self.assertEqual(keys(H.judge(reading(extra={"thermal": {"speed_limit": 70, "warnings": []}}), ctx_for())), [("host.thermal", "warn")])

    def test_linux_temp(self):
        t = lambda c: keys(H.judge(reading("linux", extra={"thermal": {"max_temp_c": c}}), ctx_for("linux")))  # noqa: E731
        self.assertEqual(t(89.9), [])
        self.assertEqual(t(90), [("host.thermal", "warn")])
        self.assertEqual(t(95), [("host.thermal", "crit")])

    def test_load(self):
        self.assertEqual(keys(H.judge(reading(load=(40, 33, 10), cores=8), ctx_for())), [("host.load", "crit")])
        self.assertEqual(keys(H.judge(reading(load=(30, 32, 10), cores=8), ctx_for())), [])  # at the crit line, under 10 min of warn
        self.assertEqual(keys(H.judge(reading(load=(20, 17, 17), cores=8), ctx_for())), [("host.load", "warn")])
        hist = [{"ts": NOW - 10 * 60 + i * 60, "disks": {}, "load5": 17} for i in range(11)]
        self.assertEqual(keys(H.judge(reading(load=(20, 17, 9), cores=8, hist=hist), ctx_for())), [("host.load", "warn")])
        self.assertEqual(keys(H.judge(reading(load=(300, 260, 200), cores=16), ctx_for(cfg_text="[host]\nvolumes=/data\nload_crit = 250\n"))), [("host.load", "crit")])

    def test_battery(self):
        on_batt = {"battery": {"present": True, "on_ac": False, "percent": 50, "sleep_held": False}}
        self.assertEqual(keys(H.judge(reading(extra=on_batt), ctx_for())), [("host.battery", "warn"), ("host.sleep", "info")])
        self.assertEqual(keys(H.judge(reading(extra=on_batt), ctx_for(active=False))), [])
        low = {"battery": {"present": True, "on_ac": False, "percent": 19}}
        self.assertEqual(keys(H.judge(reading(extra=low), ctx_for(active=False))), [("host.battery", "crit")])
        self.assertEqual(keys(H.judge(reading(extra={"battery": {"present": True, "on_ac": True, "percent": 5}}), ctx_for())), [])

    def test_windows_cpu_sustained(self):
        hist = [{"ts": NOW - 10 * 60 + i * 60, "disks": {}, "busy": 95} for i in range(11)]
        r = reading("win32", extra={"cpu_busy_pct": 95}, hist=hist)
        r.pop("load")
        self.assertEqual(keys(H.judge(r, ctx_for("win32"))), [("host.cpu", "warn")])

    def test_summary(self):
        s = H.summary(reading(extra={"memory": {"free_pct": 41}, "swap": {"total_gb": 6, "used_gb": 4.6},
                                     "thermal": {"warnings": [], "speed_limit": None},
                                     "battery": {"present": True, "on_ac": True, "percent": 96}}), ctx_for())
        self.assertEqual(s[0][1], "disk 100 GB free on /data · memory 41% free, swap 4.6 of 6 GB · no thermal limit · load 1.0 (8 cores) · on AC 96%")

    def test_pid_alive(self):
        import os
        self.assertTrue(H.pid_alive(os.getpid()))
        self.assertFalse(H.pid_alive(0))
        self.assertFalse(H.pid_alive("x"))


if __name__ == "__main__":
    unittest.main()
