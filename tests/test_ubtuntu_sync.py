"""Tests for ubtuntu_sync. Run from the repo root: python3 -m unittest -v

Nothing here needs root or touches the system: hives are built in memory and
BlueZ stores are temporary directories.
"""
import argparse
import contextlib
import copy
import io
import os
import struct
import sys
import tarfile
import tempfile
import unittest
from unittest import mock

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import ubtuntu_sync  # noqa: E402

ADAPTER = "00:11:22:33:44:55"
LTK = bytes(range(16))
IRK = bytes(range(16, 32))
REG_BINARY, REG_DWORD, REG_QWORD = 3, 4, 11


# --- A tiny regf writer, enough to exercise the parser --------------------------

def build_hive(root, seq=(7, 7)):
    """root = (name, {value name: (type, bytes)}, [children])"""
    buf = bytearray()

    def alloc(payload):
        off = 32 + len(buf)
        size = (4 + len(payload) + 7) & ~7
        buf.extend(struct.pack("<i", -size) + payload + bytes(size - 4 - len(payload)))
        return off

    def key(node, is_root=False):
        name, values, children = node
        child_offs = [key(c) for c in children]
        sub = (alloc(b"lf" + struct.pack("<H", len(child_offs))
                     + b"".join(struct.pack("<I4s", o, bytes(4)) for o in child_offs))
               if child_offs else 0xFFFFFFFF)
        vks = []
        for vname, (vtype, vdata) in values.items():
            nb = vname.encode("latin-1")
            if len(vdata) <= 4:
                size, doff = len(vdata) | 0x80000000, struct.unpack("<I", vdata.ljust(4, b"\0"))[0]
            else:
                size, doff = len(vdata), alloc(vdata)
            vks.append(alloc(b"vk" + struct.pack("<HIIIHH", len(nb), size, doff, vtype, 1, 0) + nb))
        vlist = alloc(b"".join(struct.pack("<I", o) for o in vks)) if vks else 0xFFFFFFFF
        nb = name.encode("latin-1")
        nk = struct.pack("<2sHQ" + "I" * 15 + "HH", b"nk", 0x20 | (0x0C if is_root else 0), 0, 0, 0,
                         len(child_offs), 0, sub, 0xFFFFFFFF, len(vks), vlist, 0xFFFFFFFF,
                         0xFFFFFFFF, 0, 0, 0, 0, 0, len(nb), 0) + nb
        return alloc(nk)

    root_off = key(root, is_root=True)
    hbin_size = (32 + len(buf) + 4095) & ~4095
    free = hbin_size - 32 - len(buf)
    body = bytes(buf) + (struct.pack("<i", free) + bytes(free - 4) if free else b"")
    hbin = b"hbin" + struct.pack("<III", 0, hbin_size, 0) + bytes(16) + body
    base = bytearray(4096)
    struct.pack_into("<4sIIQIIIIIII", base, 0, b"regf", seq[0], seq[1], 0, 1, 5, 0, 1, root_off, hbin_size, 1)
    csum = 0
    for w in struct.unpack_from("<127I", base, 0):
        csum ^= w
    struct.pack_into("<I", base, 508, 1 if csum == 0 else 0xFFFFFFFE if csum == 0xFFFFFFFF else csum)
    return bytes(base) + hbin


def windows_hive(current=1, seq=(7, 7)):
    mouse = ("c123456789b0", {
        "LTK": (REG_BINARY, LTK), "KeyLength": (REG_DWORD, struct.pack("<I", 16)),
        "ERand": (REG_QWORD, bytes(8)), "EDIV": (REG_DWORD, bytes(4)), "IRK": (REG_BINARY, IRK),
        "Address": (REG_QWORD, bytes.fromhex("b089674523c10000")),
        "AddressType": (REG_DWORD, struct.pack("<I", 1)),
    }, [])
    pad = ("aabbccddee01", {
        "LTK": (REG_BINARY, bytes(16)), "KeyLength": (REG_DWORD, struct.pack("<I", 16)),
        "ERand": (REG_QWORD, struct.pack("<Q", 0x1122334455667788)), "EDIV": (REG_DWORD, struct.pack("<I", 0x1234)),
        "AddressType": (REG_DWORD, bytes(4)),
    }, [])
    adapter = ("001122334455", {"CentralIRK": (REG_BINARY, bytes(16)),
                                "aabbccddee02": (REG_BINARY, bytes(16))}, [mouse, pad])
    devices = ("Devices", {}, [("c123456789b0", {"Name": (REG_BINARY, b"MX Master 4\0")}, []),
                               ("aabbccddee01", {"Name": (REG_BINARY, b"Game\x1b[31m Pad\0")}, [])])
    bthport = ("BTHPORT", {}, [("Parameters", {}, [("Keys", {}, [adapter]), devices])])
    decoy = ("Services", {}, [("BTHPORT", {}, [("Parameters", {}, [("Keys", {}, [])])])])
    return build_hive(("ROOT", {}, [
        ("Select", {"Current": (REG_DWORD, struct.pack("<I", current))}, []),
        (f"ControlSet00{current}", {}, [("Services", {}, [bthport])]),
        (f"ControlSet00{current + 1}", {}, [decoy]),
    ]), seq)


MX_INFO = """[General]
Name=MX Master 4
AddressType=static
SupportedTechnologies=LE;
Trusted=true

[IdentityResolvingKey]
Key=11111111111111111111111111111111

[LongTermKey]
Key=22222222222222222222222222222222
Authenticated=2
EncSize=16
EDiv=0
Rand=0

[ConnectionParameters]
MinInterval=6
"""
OTHER_INFO = ("[General]\nName=Some Keyboard\nAddressType=static\n\n[LongTermKey]\n"
              "Key=33333333333333333333333333333333\nAuthenticated=2\nEncSize=16\nEDiv=0\nRand=0\n")


class Store:
    """A temporary BlueZ storage root."""

    def __init__(self, devices):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        self.adir = os.path.join(self.root, ADAPTER)
        os.makedirs(os.path.join(self.adir, "cache"))
        for addr, text in devices.items():
            os.makedirs(os.path.join(self.adir, addr))
            with open(os.path.join(self.adir, addr, "info"), "w", newline="") as f:
                f.write(text)
            with open(os.path.join(self.adir, "cache", addr), "w") as f:
                f.write("[General]\nName=x\n")

    def read(self, addr):
        with open(os.path.join(self.adir, addr, "info"), newline="") as f:
            return f.read()

    def entries(self):
        return sorted(e for e in os.listdir(self.adir) if e != "cache")


class StoreCase(unittest.TestCase):
    def store(self, devices):
        s = Store(devices)
        self.addCleanup(s.tmp.cleanup)
        return s


class HiveTests(unittest.TestCase):
    def test_reads_le_devices_and_names(self):
        adapters, cs = ubtuntu_sync.read_windows(windows_hive())
        self.assertEqual(cs, "ControlSet001")
        devs = {d["addr"]: d for d in adapters[ADAPTER]}
        mouse = devs["C1:23:45:67:89:B0"]
        self.assertEqual(mouse["name"], "MX Master 4")
        self.assertEqual(mouse["ltk"], LTK.hex().upper())
        self.assertEqual(mouse["irk"], IRK.hex().upper())
        self.assertEqual((mouse["ediv"], mouse["rand"], mouse["enc_size"], mouse["addr_type"]),
                         (0, 0, 16, "static"))
        pad = devs["AA:BB:CC:DD:EE:01"]
        self.assertEqual((pad["ediv"], pad["rand"], pad["irk"], pad["addr_type"]),
                         (0x1234, 0x1122334455667788, None, "public"))
        self.assertNotIn("\x1b", pad["name"])  # terminal escapes from the registry are neutralised

    def test_follows_current_control_set(self):
        adapters, cs = ubtuntu_sync.read_windows(windows_hive(current=2))
        self.assertEqual(cs, "ControlSet002")
        self.assertEqual(len(adapters[ADAPTER]), 2)

    def test_refuses_dirty_hive(self):
        with self.assertRaisesRegex(ubtuntu_sync.SyncError, "didn't finish writing"):
            ubtuntu_sync.read_windows(windows_hive(seq=(8, 7)))

    def test_refuses_bad_checksum(self):
        data = bytearray(windows_hive())
        data[100] ^= 0xFF
        with self.assertRaisesRegex(ubtuntu_sync.SyncError, "checksum"):
            ubtuntu_sync.read_windows(bytes(data))

    def test_refuses_garbage(self):
        for data in (b"", b"regf" + bytes(5000), bytes(10000)):
            with self.assertRaises(ubtuntu_sync.SyncError):
                ubtuntu_sync.read_windows(data)

    def test_truncated_hive_is_an_error_not_a_crash(self):
        with self.assertRaises(ubtuntu_sync.SyncError):
            ubtuntu_sync.read_windows(windows_hive()[:4200])


class WindowsReadOnlyTests(unittest.TestCase):
    """Everything on the Windows side must be opened read-only, without atime updates."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        cfg = os.path.join(self.tmp.name, "WINDOWS", "system32", "Config")
        os.makedirs(cfg)
        with open(os.path.join(cfg, "SYSTEM"), "wb") as f:
            f.write(windows_hive())

    def tearDown(self):
        self.tmp.cleanup()

    def test_every_open_is_read_only_noatime(self):
        calls = []
        real_open = os.open

        def spy(path, flags, *a, **kw):
            calls.append((path, flags))
            return real_open(path, flags, *a, **kw)

        with mock.patch.object(ubtuntu_sync.os, "open", spy), \
                mock.patch.object(ubtuntu_sync, "mount_options", return_value=["rw"]), \
                mock.patch.object(ubtuntu_sync, "ntfs_partitions", return_value=[("/dev/x", [self.tmp.name])]):
            data, where, _ = ubtuntu_sync.load_hive()
        self.assertIn("only read", where)
        self.assertEqual(data, windows_hive())
        self.assertTrue(calls)
        for path, flags in calls:
            self.assertEqual(flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND), 0, path)
            self.assertTrue(flags & os.O_NOATIME, path)

    def test_case_insensitive_lookup(self):
        self.assertTrue(ubtuntu_sync.find_ci(self.tmp.name, ubtuntu_sync.HIVE_PATH).endswith("SYSTEM"))
        self.assertIsNone(ubtuntu_sync.find_ci(self.tmp.name, ("Windows", "nope")))

    def test_refuses_hibernated_windows(self):
        with open(os.path.join(self.tmp.name, "hiberfil.sys"), "wb") as f:
            f.write(b"HIBR" + bytes(100))
        with self.assertRaisesRegex(ubtuntu_sync.SyncError, "hibernated"):
            ubtuntu_sync.check_not_hibernated(self.tmp.name)
        with open(os.path.join(self.tmp.name, "hiberfil.sys"), "wb") as f:
            f.write(bytes(104))
        ubtuntu_sync.check_not_hibernated(self.tmp.name)


class MountTests(unittest.TestCase):
    def fake_run(self, getro="1", mount_rc=0, options="ro,noatime"):
        log = []

        def run(cmd, check=True):
            log.append(cmd)
            out, rc = "", 0
            if cmd[0] == "losetup" and "--show" in cmd:
                out = "/dev/loop9\n"
            elif cmd[0] == "blockdev":
                out = getro + "\n"
            elif cmd[0] == "mount":
                rc = mount_rc
            elif cmd[0] == "findmnt":
                out = options + "\n"
            return mock.Mock(returncode=rc, stdout=out, stderr="")
        return log, run

    def test_uses_read_only_loop_and_cleans_up(self):
        log, run = self.fake_run()
        with mock.patch.object(ubtuntu_sync, "run", run):
            with self.assertRaises(RuntimeError):
                with ubtuntu_sync.readonly_mount("/dev/nvme0n1p4") as mnt:
                    self.assertTrue(os.path.isdir(mnt))
                    raise RuntimeError("boom")
        self.assertEqual(log[0], ["losetup", "--read-only", "--find", "--show", "/dev/nvme0n1p4"])
        mounts = [c for c in log if c[0] == "mount"]
        self.assertTrue(all("ro,noatime" in c and "/dev/loop9" in c for c in mounts))
        self.assertNotIn("/dev/nvme0n1p4", [arg for c in mounts for arg in c])
        self.assertEqual(log[-2][0], "umount")
        self.assertEqual(log[-1], ["losetup", "--detach", "/dev/loop9"])
        self.assertFalse(os.path.exists(mnt))

    def test_refuses_writable_loop(self):
        log, run = self.fake_run(getro="0")
        with mock.patch.object(ubtuntu_sync, "run", run):
            with self.assertRaisesRegex(ubtuntu_sync.SyncError, "read-only"):
                with ubtuntu_sync.readonly_mount("/dev/x"):
                    self.fail("should not get here")
        self.assertFalse(any(c[0] == "mount" for c in log))
        self.assertEqual(log[-1][:2], ["losetup", "--detach"])

    def test_refuses_mount_that_is_not_read_only(self):
        log, run = self.fake_run(options="rw,relatime")
        with mock.patch.object(ubtuntu_sync, "run", run):
            with self.assertRaisesRegex(ubtuntu_sync.SyncError, "read-only"):
                with ubtuntu_sync.readonly_mount("/dev/x"):
                    self.fail("should not get here")
        self.assertEqual(log[-2][0], "umount")

    def test_unmountable_partition_yields_none(self):
        log, run = self.fake_run(mount_rc=32)
        with mock.patch.object(ubtuntu_sync, "run", run):
            with ubtuntu_sync.readonly_mount("/dev/x") as mnt:
                self.assertIsNone(mnt)
        self.assertEqual(log[-1][:2], ["losetup", "--detach"])


class PlanTests(StoreCase):
    def setUp(self):
        self.win, _ = ubtuntu_sync.read_windows(windows_hive())

    def plan(self, store, win=None):
        return ubtuntu_sync.plan(store.root, win or self.win)

    def test_first_sync_moves_and_rekeys(self):
        s = self.store({"C1:23:45:67:89:AF": MX_INFO, "C1:23:45:67:89:AE": OTHER_INFO})
        actions, messages = self.plan(s)
        self.assertEqual([(a["src"], a["dst"]) for a in actions], [("C1:23:45:67:89:AF", "C1:23:45:67:89:B0")])
        self.assertTrue(any("not paired in Ubuntu" in m for m in messages))
        ubtuntu_sync.apply(actions[0])
        self.assertEqual(s.entries(), ["C1:23:45:67:89:AE", "C1:23:45:67:89:B0"])
        self.assertIn("C1:23:45:67:89:B0", os.listdir(os.path.join(s.adir, "cache")))
        info = s.read("C1:23:45:67:89:B0")
        self.assertIn(f"[LongTermKey]\nKey={LTK.hex().upper()}\nAuthenticated=2\nEncSize=16\nEDiv=0\nRand=0\n", info)
        self.assertIn(f"[IdentityResolvingKey]\nKey={IRK.hex().upper()}\n", info)
        self.assertIn("[ConnectionParameters]\nMinInterval=6\n", info)
        self.assertEqual(s.read("C1:23:45:67:89:AE"), OTHER_INFO)
        st = os.stat(os.path.join(s.adir, "C1:23:45:67:89:B0", "info"))
        self.assertEqual(st.st_mode & 0o777, 0o600)
        # running again finds nothing to do
        actions, messages = self.plan(s)
        self.assertEqual(actions, [])
        self.assertTrue(any("already in sync" in m for m in messages))

    def test_keeps_reused_irk_in_either_byte_order(self):
        for irk in (IRK, IRK[::-1]):
            s = self.store({"C1:23:45:67:89:AF": MX_INFO.replace("1" * 32, irk.hex().upper())})
            (action,), _ = self.plan(s)
            self.assertIn("identity resolving key: matches Windows'", action["same"])
            self.assertFalse(any(c.startswith("identity resolving key") for c in action["changes"]))
            ubtuntu_sync.apply(action)
            self.assertIn(f"Key={irk.hex().upper()}", s.read("C1:23:45:67:89:B0"))

    def changes_and_same(self, info_text, addr="C1:23:45:67:89:B0"):
        s = self.store({addr: info_text})
        actions, messages = self.plan(s)
        mine = [a for a in actions if a["dst"] == addr]
        return (mine[0]["changes"], mine[0]["same"]) if mine else (messages, None)

    def test_reports_ubuntus_own_layout_clearly(self):
        # How Ubuntu itself stores a Secure Connections key after pairing
        native = MX_INFO.replace("[LongTermKey]", "[PeripheralLongTermKey]") + \
            "\n[SlaveLongTermKey]\nKey=22222222222222222222222222222222\nAuthenticated=2\nEncSize=16\nEDiv=0\nRand=0\n"
        native = native.replace("1" * 32, IRK.hex().upper())
        changes, same = self.changes_and_same(native)
        self.assertEqual(changes, [
            "long-term key: add Windows' key in a new [LongTermKey] section "
            "(Authenticated 2, EncSize 16, EDiv 0, Rand 0)",
            "remove [PeripheralLongTermKey] (it holds Ubuntu's own key)",
            "remove [SlaveLongTermKey] (older name for [PeripheralLongTermKey]; it holds Ubuntu's own key)",
        ])
        self.assertEqual(same, ["address: C1:23:45:67:89:B0, the same in both systems",
                                "address type: static", "identity resolving key: matches Windows'"])

    def test_says_when_windows_key_is_already_there(self):
        native = MX_INFO.replace("[LongTermKey]", "[PeripheralLongTermKey]").replace("2" * 32, LTK.hex().upper())
        changes, _ = self.changes_and_same(native)
        self.assertIn("copy Windows' key, which is already in [PeripheralLongTermKey]", changes[0])
        self.assertIn("remove [PeripheralLongTermKey] (it holds a copy of Windows' key)", changes)

    def test_lists_only_what_differs(self):
        nearly = MX_INFO.replace("2" * 32, LTK.hex().upper()).replace("1" * 32, IRK.hex().upper())
        changes, same = self.changes_and_same(nearly.replace("EDiv=0", "EDiv=5"))
        self.assertEqual(changes, ["EDiv: 5 -> 0"])
        self.assertIn("long-term key: Windows' key", same)
        self.assertIn("key settings: Authenticated 2, EncSize 16, Rand 0", same)

    def test_in_sync_regardless_of_blank_lines(self):
        synced = MX_INFO.replace("2" * 32, LTK.hex().upper()).replace("1" * 32, IRK.hex().upper())
        messages, same = self.changes_and_same(synced + "\n\n")
        self.assertIsNone(same)
        self.assertTrue(any("MX Master 4" in m and "already in sync, nothing to change" in m for m in messages))

    def test_ubuntu_paired_last_is_refused(self):
        s = self.store({"C1:23:45:67:89:B0": MX_INFO, "C1:23:45:67:89:B1": MX_INFO})
        actions, messages = self.plan(s)
        self.assertEqual(actions, [])
        self.assertTrue(any("newer than Windows'" in m for m in messages))

    def test_repair_cycle_picks_newest_ubuntu_entry(self):
        win = copy.deepcopy(self.win)
        next(d for d in win[ADAPTER] if d["name"] == "MX Master 4")["addr"] = "C1:23:45:67:89:B2"
        s = self.store({"C1:23:45:67:89:B0": MX_INFO, "C1:23:45:67:89:B1": MX_INFO})
        (action,), _ = self.plan(s, win)
        self.assertEqual((action["src"], action["dst"], action["stale"]),
                         ("C1:23:45:67:89:B1", "C1:23:45:67:89:B2", ["C1:23:45:67:89:B0"]))

    def test_other_names_and_far_addresses_are_left_alone(self):
        far = "C1:23:45:67:78:00"
        s = self.store({"C1:23:45:67:89:AF": OTHER_INFO, far: MX_INFO})
        actions, _ = self.plan(s)
        self.assertEqual(actions, [])

    def test_unknown_adapter_is_ignored(self):
        s = self.store({"C1:23:45:67:89:AF": MX_INFO})
        win = {"AA:BB:CC:DD:EE:FF": self.win[ADAPTER]}
        self.assertEqual(self.plan(s, win), ([], []))

    def test_legacy_pairing_and_crlf(self):
        win = copy.deepcopy(self.win)
        mouse = next(d for d in win[ADAPTER] if d["name"] == "MX Master 4")
        mouse.update(ediv=1234, rand=5678, irk=None)
        legacy = ("[General]\r\nName=MX Master 4\r\nAddressType=static  \r\n\r\n[PeripheralLongTermKey]\r\n"
                  "Key=AAAA\r\nAuthenticated=0\r\nEncSize=16\r\nEDiv=1\r\nRand=2\r\n\r\n"
                  "[IdentityResolvingKey]\r\nKey=FFFF\r\n")
        s = self.store({"C1:23:45:67:89:AF": legacy})
        (action,), _ = self.plan(s, win)
        ubtuntu_sync.apply(action)
        info = s.read("C1:23:45:67:89:B0")
        self.assertNotIn("\r", info)
        self.assertNotIn("PeripheralLongTermKey", info)
        self.assertNotIn("IdentityResolvingKey", info)
        self.assertIn("Authenticated=0\nEncSize=16\nEDiv=1234\nRand=5678", info)

    def test_apply_refuses_if_target_appeared(self):
        s = self.store({"C1:23:45:67:89:AF": MX_INFO})
        (action,), _ = self.plan(s)
        os.makedirs(os.path.join(s.adir, "C1:23:45:67:89:B0"))
        with self.assertRaisesRegex(ubtuntu_sync.SyncError, "appeared"):
            ubtuntu_sync.apply(action)
        self.assertEqual(s.read("C1:23:45:67:89:AF"), MX_INFO)

    def test_writes_outside_the_store_are_refused(self):
        s = self.store({})
        for path in ("/mnt/windows/x", os.path.join(s.root, "..", "x"), s.root):
            with self.assertRaises(ubtuntu_sync.SyncError):
                ubtuntu_sync.guard(path, s.root)
        ubtuntu_sync.guard(os.path.join(s.adir, "x"), s.root)


class BackupTests(StoreCase):
    def test_backup_contains_the_files_about_to_change(self):
        s = self.store({"C1:23:45:67:89:AF": MX_INFO})
        win, _ = ubtuntu_sync.read_windows(windows_hive())
        actions, _ = ubtuntu_sync.plan(s.root, win)
        with tempfile.TemporaryDirectory() as backups, mock.patch.object(ubtuntu_sync, "BACKUP_DIR", backups):
            path = ubtuntu_sync.make_backup(s.root, actions)
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
            with tarfile.open(path) as t:
                member = t.extractfile(f"var/lib/bluetooth/{ADAPTER}/C1:23:45:67:89:AF/info")
                self.assertEqual(member.read().decode(), MX_INFO)


PAD_INFO = ("[General]\nName=Game Pad\nAddressType=public\nSupportedTechnologies=LE;\n\n[LongTermKey]\n"
            "Key=44444444444444444444444444444444\nAuthenticated=0\nEncSize=16\nEDiv=5\nRand=6\n")


class SelectionTests(StoreCase):
    def test_parse_selection(self):
        parse = ubtuntu_sync.parse_selection
        self.assertEqual(parse("1 3", 3), [0, 2])
        self.assertEqual(parse("  3 1 3 ", 3), [0, 2])
        self.assertEqual(parse("1,2", 2), [0, 1])
        self.assertEqual(parse("", 3), [])
        for bad in ("0", "4", "x", "1.5", "-1", "²", "1 two"):
            with self.assertRaises(ValueError, msg=bad):
                parse(bad, 3)

    def test_asks_again_after_bad_input(self):
        answers = iter(["7", "one", "2"])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            picked = ubtuntu_sync.choose(["a", "b", "c"], ask=lambda _: next(answers))
        self.assertEqual(picked, ["b"])
        self.assertEqual(out.getvalue().count("try again"), 2)

    def test_enter_ctrl_d_and_ctrl_c_cancel(self):
        for answer in ("", EOFError(), KeyboardInterrupt()):
            ask = mock.Mock(side_effect=[answer])
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(ubtuntu_sync.choose(["a"], ask=ask), [])

    def run_sync(self, store, answers, dry_run=False):
        run = mock.Mock(return_value=mock.Mock(returncode=1, stdout="", stderr=""))  # pgrep: not running
        out = io.StringIO()
        with tempfile.TemporaryDirectory() as backups, \
                mock.patch.multiple(ubtuntu_sync, BLUEZ=store.root, BACKUP_DIR=backups, run=run,
                                    load_hive=mock.Mock(return_value=(windows_hive(), "test hive", 0))), \
                mock.patch.object(ubtuntu_sync.time, "sleep"), \
                mock.patch.object(ubtuntu_sync.sys, "stdin", mock.Mock(isatty=lambda: True)), \
                mock.patch("builtins.input", side_effect=answers) as ask, \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            ubtuntu_sync.sync(argparse.Namespace(dry_run=dry_run, hive=None, device=None))
            backups_made = os.listdir(backups)
        return out.getvalue(), ask, run, backups_made

    def test_only_the_chosen_device_is_synced(self):
        s = self.store({"C1:23:45:67:89:AF": MX_INFO, "AA:BB:CC:DD:EE:01": PAD_INFO})
        out, _, _, backups = self.run_sync(s, ["2"])
        self.assertIn("  1. MX Master 4 (C1:23:45:67:89:B0)\n"
                      "       Will change if you pick it:\n"
                      "         - address: move Ubuntu's entry from C1:23:45:67:89:AF to C1:23:45:67:89:B0, "
                      "the address Windows paired with\n", out)
        self.assertIn("       Already correct, left as is:\n         - address type: static\n", out)
        self.assertIn("  2. Game", out)
        self.assertIn(ubtuntu_sync.NOT_LISTED_NOTE, out)
        self.assertLess(out.index("  2. Game"), out.index(ubtuntu_sync.NOT_LISTED_NOTE))
        self.assertIn("Syncing: 2. Game", out)
        self.assertEqual(len(backups), 1)
        self.assertIn("Key=" + "0" * 32, s.read("AA:BB:CC:DD:EE:01"))  # chosen: now has Windows' key
        self.assertEqual(s.read("C1:23:45:67:89:AF"), MX_INFO)  # not chosen: untouched and not moved
        self.assertNotIn("C1:23:45:67:89:B0", s.entries())

    def test_both_chosen(self):
        s = self.store({"C1:23:45:67:89:AF": MX_INFO, "AA:BB:CC:DD:EE:01": PAD_INFO})
        self.run_sync(s, ["2 1"])
        self.assertEqual(s.entries(), ["AA:BB:CC:DD:EE:01", "C1:23:45:67:89:B0"])
        self.assertIn("Key=" + "0" * 32, s.read("AA:BB:CC:DD:EE:01"))

    def test_empty_answer_changes_nothing(self):
        s = self.store({"C1:23:45:67:89:AF": MX_INFO, "AA:BB:CC:DD:EE:01": PAD_INFO})
        out, _, run, backups = self.run_sync(s, [""])
        self.assertIn("Nothing changed.", out)
        self.assertEqual(backups, [])
        self.assertFalse(any("systemctl" in c.args[0] for c in run.call_args_list))
        self.assertEqual((s.read("C1:23:45:67:89:AF"), s.read("AA:BB:CC:DD:EE:01")), (MX_INFO, PAD_INFO))

    def test_nothing_to_sync_explains_why(self):
        s = self.store({})  # paired in Windows only
        out, ask, _, backups = self.run_sync(s, AssertionError("should not ask"))
        ask.assert_not_called()
        self.assertIn(f"Nothing to sync. {ubtuntu_sync.NOT_LISTED_NOTE}", out)
        self.assertIn("not paired in Ubuntu", out)
        self.assertEqual(backups, [])

    def test_dry_run_lists_numbers_without_asking(self):
        s = self.store({"C1:23:45:67:89:AF": MX_INFO, "AA:BB:CC:DD:EE:01": PAD_INFO})
        out, ask, _, backups = self.run_sync(s, AssertionError("should not ask"), dry_run=True)
        ask.assert_not_called()
        self.assertIn("  2. Game", out)
        self.assertIn("Dry run: nothing changed.", out)
        self.assertEqual(backups, [])
        self.assertEqual((s.read("C1:23:45:67:89:AF"), s.read("AA:BB:CC:DD:EE:01")), (MX_INFO, PAD_INFO))


if __name__ == "__main__":
    unittest.main()
