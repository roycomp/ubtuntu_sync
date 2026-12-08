#!/usr/bin/python3 -I
"""ubtuntu_sync: copy Bluetooth LE pairing keys from Windows into Ubuntu (dual boot).

Workflow: pair the device in Ubuntu, then in Windows, Restart into Ubuntu, then run

    ./ubtuntu_sync.py             list the devices, pick which to sync by number, apply
    ./ubtuntu_sync.py --dry-run   only list the devices and what would change
    ./ubtuntu_sync.py --restore   put back one of the backups made before each change

The Windows partition is only ever read; see README.md for how that is enforced.
"""
import argparse
import contextlib
import json
import os
import re
import shutil
import stat
import struct
import subprocess
import sys
import tarfile
import tempfile
import time
import zlib

BLUEZ = "/var/lib/bluetooth"
BACKUP_DIR = "/var/backups/ubtuntu_sync"
OLD_BACKUP_DIRS = ("/root/bluetooth-backups",)  # used by earlier versions; still offered by --restore
HIVE_PATH = ("Windows", "System32", "config", "SYSTEM")
MAX_GAP = 256  # how far a device's address may move between pairings and still match
MAC_RE = re.compile(r"([0-9A-F]{2}:){5}[0-9A-F]{2}")
NOT_LISTED_NOTE = ("If a device isn't listed, it may not have been paired in both systems in the right "
                   "order: Ubuntu first, then Windows.")
HEX12_RE = re.compile(r"[0-9a-fA-F]{12}")

# Every file and directory on the Windows partition is opened with exactly these
# flags: read-only, and without updating access times (which would be a write).
WINDOWS_OPEN_FLAGS = os.O_RDONLY | os.O_NOATIME | os.O_CLOEXEC


class SyncError(Exception):
    """A problem that stops the run."""


def run(cmd, check=True):
    r = subprocess.run(cmd, capture_output=True, text=True)
    if check and r.returncode != 0:
        raise SyncError(f"{' '.join(cmd)} failed: {r.stderr.strip()}")
    return r


def printable(s):
    return "".join(c if c.isprintable() else "?" for c in s)


# --- Reading the Windows partition (read-only) ---------------------------------

def _open_windows(path, directory=False):
    return os.open(path, WINDOWS_OPEN_FLAGS | (os.O_DIRECTORY if directory else 0))


def read_file_ro(path, limit=None):
    """Return (bytes, mtime) of a regular file, read without changing it."""
    fd = _open_windows(path)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise SyncError(f"{path} is not a regular file")
        chunks, total = [], 0
        while limit is None or total < limit:
            chunk = os.read(fd, 1 << 20 if limit is None else min(1 << 20, limit - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        return b"".join(chunks), st.st_mtime
    finally:
        os.close(fd)


def list_dir_ro(path):
    fd = _open_windows(path, directory=True)
    try:
        return os.listdir(fd)
    finally:
        os.close(fd)


def find_ci(root, parts):
    """The file below root whose path matches parts case-insensitively, or None."""
    exact = os.path.join(root, *parts)
    if os.path.isfile(exact):
        return exact
    path = root
    for part in parts:
        try:
            entry = next((e for e in list_dir_ro(path) if e.lower() == part.lower()), None)
        except OSError:
            return None
        if entry is None:
            return None
        path = os.path.join(path, entry)
    return path if os.path.isfile(path) else None


def check_not_hibernated(root):
    """Refuse a hibernated Windows: its on-disk registry would be out of date."""
    hiberfil = find_ci(root, ("hiberfil.sys",))
    if hiberfil:
        head, _ = read_file_ro(hiberfil, limit=4)
        if head.lower() == b"hibr":
            raise SyncError("Windows is hibernated (Fast Startup or Hibernate). "
                            "Boot Windows, choose Restart (not Shut down), then run this again.")


def ntfs_partitions():
    out = run(["lsblk", "-J", "-o", "PATH,FSTYPE,MOUNTPOINTS"]).stdout

    def walk(nodes):
        for n in nodes:
            yield n
            yield from walk(n.get("children") or [])

    return [(n["path"], [m for m in (n.get("mountpoints") or []) if m])
            for n in walk(json.loads(out)["blockdevices"]) if n.get("fstype") == "ntfs"]


def mount_options(mountpoint):
    return run(["findmnt", "-n", "-o", "OPTIONS", "--mountpoint", mountpoint]).stdout.strip().split(",")


@contextlib.contextmanager
def readonly_mount(dev):
    """Mount dev through a read-only loop device: the kernel rejects every write
    to it, whatever the filesystem driver tries. Yields the mount point, or None
    if dev can't be mounted."""
    loop = run(["losetup", "--read-only", "--find", "--show", dev]).stdout.strip()
    try:
        if run(["blockdev", "--getro", loop]).stdout.strip() != "1":
            raise SyncError(f"{loop} did not come up read-only; refusing to mount {dev}")
        mnt = tempfile.mkdtemp(prefix="ubtuntu-sync-windows-")
        try:
            mounted = (run(["mount", "-t", "ntfs3", "-o", "ro,noatime", loop, mnt], check=False).returncode == 0
                       or run(["mount", "-o", "ro,noatime", loop, mnt], check=False).returncode == 0)
            if not mounted:
                yield None
                return
            try:
                if "ro" not in mount_options(mnt):
                    raise SyncError(f"{dev} did not mount read-only; refusing to read it")
                yield mnt
            finally:
                run(["umount", mnt], check=False)
        finally:
            with contextlib.suppress(OSError):
                os.rmdir(mnt)
    finally:
        run(["losetup", "--detach", loop], check=False)


def load_hive(hive=None, device=None):
    """Return (hive bytes, where it came from, mtime). Only reads Windows."""
    if hive:
        data, mtime = read_file_ro(hive)
        return data, hive, mtime
    parts = ntfs_partitions()
    if device:
        parts = [p for p in parts if p[0] == device]
        if not parts:
            raise SyncError(f"{device} is not an NTFS partition")
    for _dev, mounts in parts:
        for mp in mounts:
            f = find_ci(mp, HIVE_PATH)
            if f:
                check_not_hibernated(mp)
                data, mtime = read_file_ro(f)
                mode = "read-only" if "ro" in mount_options(mp) else "read-write"
                return data, f"{f} (already mounted {mode}; only read)", mtime
    for dev, mounts in parts:
        if mounts:
            continue
        with readonly_mount(dev) as mnt:
            if mnt is None:
                continue
            f = find_ci(mnt, HIVE_PATH)
            if f:
                check_not_hibernated(mnt)
                data, mtime = read_file_ro(f)
                return data, f"{dev} (mounted read-only for this run, now unmounted)", mtime
    raise SyncError("Couldn't find the Windows partition. Pass --device /dev/... "
                    "or --hive /path/to/Windows/System32/config/SYSTEM")


# --- Windows registry hive (regf) parser ----------------------------------------

class Hive:
    def __init__(self, data):
        if len(data) < 4096 + 32 or data[:4] != b"regf":
            raise SyncError("not a Windows registry hive")
        csum = 0
        for word in struct.unpack_from("<127I", data, 0):
            csum ^= word
        csum = 1 if csum == 0 else 0xFFFFFFFE if csum == 0xFFFFFFFF else csum
        if csum != struct.unpack_from("<I", data, 508)[0]:
            raise SyncError("the Windows registry header is damaged (checksum mismatch)")
        major, _minor, ftype, fformat = struct.unpack_from("<IIII", data, 20)
        if (major, ftype, fformat) != (1, 0, 1) or data[4096:4100] != b"hbin":
            raise SyncError("unsupported Windows registry format")
        self.d = data
        self.seq1, self.seq2 = struct.unpack_from("<II", data, 4)
        self.root = Key(self, struct.unpack_from("<I", data, 36)[0])

    def cell(self, off):
        pos = 4096 + off
        if off % 8 or pos + 4 > len(self.d):
            raise SyncError(f"registry cell offset {off:#x} out of range")
        size = abs(struct.unpack_from("<i", self.d, pos)[0])
        if size < 8 or pos + size > len(self.d):
            raise SyncError(f"registry cell at {off:#x} has a bad size")
        return pos + 4, size - 4


class Key:
    def __init__(self, hive, off):
        p, length = hive.cell(off)
        d = hive.d
        if d[p:p + 2] != b"nk" or length < 76:
            raise SyncError(f"bad registry key at {off:#x}")
        self.h = hive
        flags, = struct.unpack_from("<H", d, p + 2)
        self.n_sub, = struct.unpack_from("<I", d, p + 20)
        self.sub_list, = struct.unpack_from("<I", d, p + 28)
        self.n_val, = struct.unpack_from("<I", d, p + 36)
        self.val_list, = struct.unpack_from("<I", d, p + 40)
        nlen, = struct.unpack_from("<H", d, p + 72)
        raw = d[p + 76:p + 76 + nlen]
        self.name = raw.decode("latin-1") if flags & 0x20 else raw.decode("utf-16-le")

    def _offsets(self, off, depth=0):
        if depth > 2:
            raise SyncError("registry subkey index nested too deeply")
        p, _ = self.h.cell(off)
        d = self.h.d
        sig = d[p:p + 2]
        n, = struct.unpack_from("<H", d, p + 2)
        if sig in (b"lf", b"lh"):
            return [struct.unpack_from("<I", d, p + 4 + 8 * i)[0] for i in range(n)]
        if sig == b"li":
            return [struct.unpack_from("<I", d, p + 4 + 4 * i)[0] for i in range(n)]
        if sig == b"ri":
            out = []
            for i in range(n):
                out += self._offsets(struct.unpack_from("<I", d, p + 4 + 4 * i)[0], depth + 1)
            return out
        raise SyncError(f"unknown registry subkey list {sig!r}")

    def subkeys(self):
        return [Key(self.h, o) for o in self._offsets(self.sub_list)] if self.n_sub else []

    def get(self, *path):
        k = self
        for name in path:
            k = next((s for s in k.subkeys() if s.name.lower() == name.lower()), None)
            if k is None:
                return None
        return k

    def values(self):
        """{name: bytes}"""
        out = {}
        if not self.n_val:
            return out
        d = self.h.d
        p, _ = self.h.cell(self.val_list)
        for i in range(self.n_val):
            q, _ = self.h.cell(struct.unpack_from("<I", d, p + 4 * i)[0])
            if d[q:q + 2] != b"vk":
                raise SyncError("bad registry value")
            nlen, size, doff, _typ, flags = struct.unpack_from("<HIIIH", d, q + 2)
            raw = d[q + 20:q + 20 + nlen]
            name = raw.decode("latin-1") if flags & 1 else raw.decode("utf-16-le")
            if size & 0x80000000:
                data = d[q + 8:q + 8 + min(size & 0x7FFFFFFF, 4)]
            elif size == 0:
                data = b""
            elif size > 16344:
                continue  # big-data values never hold Bluetooth keys
            else:
                dp, dlen = self.h.cell(doff)
                if size > dlen:
                    raise SyncError("registry value larger than its cell")
                data = d[dp:dp + size]
            out[name] = data
        return out


def mac(hex12):
    return ":".join(hex12[i:i + 2] for i in range(0, 12, 2)).upper()


def read_windows(data):
    """Return ({adapter MAC: [LE device dict]}, control set name)."""
    try:
        return _read_windows(data)
    except SyncError:
        raise
    except (struct.error, ValueError, IndexError, KeyError, AttributeError) as e:
        raise SyncError(f"couldn't read the Windows registry ({e})") from e


def _read_windows(data):
    h = Hive(data)
    if h.seq1 != h.seq2:
        raise SyncError("Windows didn't finish writing its registry (hibernation, Fast Startup or a "
                        "hard power-off). Boot Windows, choose Restart, then run this again.")
    select = h.root.get("Select")
    current = select.values().get("Current") if select else None
    if current is None or len(current) != 4:
        raise SyncError("the Windows registry has no current control set")
    cs = f"ControlSet{struct.unpack('<I', current)[0]:03d}"
    params = h.root.get(cs, "Services", "BTHPORT", "Parameters")
    keys = params.get("Keys") if params else None
    if keys is None:
        raise SyncError("no Bluetooth pairings in the Windows registry")
    names = {}
    devices_key = params.get("Devices")
    for k in devices_key.subkeys() if devices_key else []:
        n = k.values().get("Name")
        if n:
            names[k.name.lower()] = printable(n.split(b"\0")[0].decode("utf-8", "replace").strip())

    def num(v, name, default=0):
        return int.from_bytes(v[name], "little") if name in v else default

    adapters = {}
    for a in keys.subkeys():
        if not HEX12_RE.fullmatch(a.name):
            continue
        devs = []
        for d in a.subkeys():
            v = d.values()
            if not HEX12_RE.fullmatch(d.name) or len(v.get("LTK", b"")) != 16:
                continue
            devs.append({
                "addr": mac(d.name),
                "name": names.get(d.name.lower(), ""),
                "ltk": v["LTK"].hex().upper(),
                "irk": v["IRK"].hex().upper() if len(v.get("IRK", b"")) == 16 else None,
                "ediv": num(v, "EDIV"),
                "rand": num(v, "ERand"),
                "enc_size": num(v, "KeyLength", 16),
                "addr_type": "static" if num(v, "AddressType") == 1 else "public",
            })
        adapters[mac(a.name)] = devs
    return adapters, cs


# --- BlueZ side (the only place anything is written) ---------------------------

def guard(path, root):
    """Refuse to write anywhere but inside the BlueZ storage root."""
    real, base = os.path.realpath(path), os.path.realpath(root)
    if not real.startswith(base + os.sep):
        raise SyncError(f"refusing to write outside {root}: {path}")
    return path


class Info:
    """A BlueZ device info file, edited line by line to keep everything else as is."""

    def __init__(self, path):
        self.path = path
        with open(path, encoding="utf-8", newline="") as f:
            raw = f.read()
        lines = raw.splitlines()
        self.original = raw
        self.changes = []  # what apply_windows changes, in plain words
        self.same = []  # what was already right
        if "\r" in raw:
            self.changes.append("tidy the file: remove Windows (CRLF) line endings")
        if any(l != l.rstrip() for l in lines):
            self.changes.append("tidy the file: remove spaces at the ends of lines")
        self.sections = [[None, []]]
        for line in (l.rstrip() for l in lines):
            m = re.fullmatch(r"\[(.+)\]", line)
            if m:
                self.sections.append([m.group(1), []])
            else:
                self.sections[-1][1].append(line)

    def find(self, name):
        return next((s for s in self.sections if s[0] == name), None)

    @staticmethod
    def get(sec, key):
        for line in sec[1] if sec else []:
            if line.startswith(key + "="):
                return line[len(key) + 1:]
        return None

    @staticmethod
    def put(sec, key, val):
        body = sec[1]
        for i, line in enumerate(body):
            if line.startswith(key + "="):
                body[i] = f"{key}={val}"
                return
        j = len(body)
        while j and body[j - 1] == "":
            j -= 1
        body.insert(j, f"{key}={val}")

    def add_section(self, name):
        prev = self.sections[-1]
        if (prev[0] is not None or prev[1]) and (not prev[1] or prev[1][-1] != ""):
            prev[1].append("")
        sec = [name, []]
        self.sections.append(sec)
        return sec

    def name(self):
        return (self.get(self.find("General"), "Name") or "").strip()

    def render(self):
        out = []
        for name, body in self.sections:
            if name is not None:
                out.append(f"[{name}]")
            out.extend(body)
        while out and out[-1] == "":
            out.pop()
        return "\n".join(out) + "\n"

    def apply_windows(self, w):
        """Bring the file in line with Windows' pairing. Every check records
        either what it changes (self.changes) or what was already right
        (self.same)."""
        change, same = self.changes.append, self.same.append
        gen = self.find("General")
        if gen is None:
            raise SyncError(f"{self.path} has no [General] section")
        old_type = self.get(gen, "AddressType")
        if old_type == w["addr_type"]:
            same(f"address type: {old_type}")
        else:
            change(f"address type: {old_type or 'not set'} -> {w['addr_type']}")
            self.put(gen, "AddressType", w["addr_type"])

        # The long-term key encrypts every connection. Windows' key goes in
        # [LongTermKey], the section used when Ubuntu connects to the device.
        secure = w["ediv"] == 0 and w["rand"] == 0  # LE Secure Connections
        ltk = self.find("LongTermKey")
        old_auth = self.get(ltk, "Authenticated")
        auth = old_auth if old_auth in (("2", "3") if secure else ("0", "1")) else ("2" if secure else "0")
        settings = [("Authenticated", auth), ("EncSize", str(w["enc_size"])),
                    ("EDiv", str(w["ediv"])), ("Rand", str(w["rand"]))]
        others = {name: (self.get(self.find(name), "Key") or "").upper()
                  for name in ("PeripheralLongTermKey", "SlaveLongTermKey") if self.find(name)}
        if ltk is None:
            where = next((name for name, key in others.items() if key == w["ltk"]), None)
            what = (f"copy Windows' key, which is already in [{where}], into a new [LongTermKey] section"
                    if where else "add Windows' key in a new [LongTermKey] section")
            change(f"long-term key: {what} ({', '.join(f'{k} {v}' for k, v in settings)})")
            ltk = self.add_section("LongTermKey")
            self.put(ltk, "Key", w["ltk"])
            for key, val in settings:
                self.put(ltk, key, val)
        else:
            if (self.get(ltk, "Key") or "").upper() == w["ltk"]:
                same("long-term key: Windows' key")
            else:
                change("long-term key: replace Ubuntu's key with Windows' key")
                self.put(ltk, "Key", w["ltk"])
            right = []
            for key, val in settings:
                old = self.get(ltk, key)
                if old == val:
                    right.append(f"{key} {val}")
                else:
                    change(f"{key}: {old if old is not None else 'not set'} -> {val}")
                    self.put(ltk, key, val)
            if right:
                same("key settings: " + ", ".join(right))
        for name, key in others.items():
            holds = "a copy of Windows' key" if key == w["ltk"] else "Ubuntu's own key"
            alias = "older name for [PeripheralLongTermKey]; " if name == "SlaveLongTermKey" else ""
            change(f"remove [{name}] ({alias}it holds {holds})")
            self.sections.remove(self.find(name))

        irk = self.find("IdentityResolvingKey")
        old = (self.get(irk, "Key") or "").upper()
        if w["irk"] is None:
            if irk:
                change("identity resolving key: remove it (Windows has none for this device)")
                self.sections.remove(irk)
        elif old in (w["irk"], bytes.fromhex(w["irk"])[::-1].hex().upper()):
            same("identity resolving key: matches Windows'")  # devices may reuse it across pairings
        else:
            change("identity resolving key: " + ("replace Ubuntu's key with Windows' key" if irk
                                                 else "add Windows' key"))
            irk = irk or self.add_section("IdentityResolvingKey")
            self.put(irk, "Key", w["irk"])

    def write(self, root):
        tmp = guard(self.path + ".new", root)
        guard(self.path, root)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(self.render())
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.path)


def addr_int(a):
    return int(a.replace(":", ""), 16)


def plan(root, windows):
    """Work out what to change. Reads only; returns (actions, messages)."""
    actions, messages = [], []
    for adapter, wdevs in windows.items():
        adir = os.path.join(root, adapter)
        if not os.path.isdir(adir):
            continue
        bdevs = {}
        for e in sorted(os.listdir(adir)):
            if MAC_RE.fullmatch(e) and os.path.isfile(os.path.join(adir, e, "info")):
                with contextlib.suppress(OSError, UnicodeDecodeError):
                    bdevs[e] = Info(os.path.join(adir, e, "info"))
        waddrs = {w["addr"] for w in wdevs}
        claimed = set()
        for w in sorted(wdevs, key=lambda w: addr_int(w["addr"]), reverse=True):
            label = f"{w['name'] or 'unnamed device'} ({w['addr']})"
            same_name = []
            if w["name"]:
                for b, info in bdevs.items():
                    if (b not in waddrs and b not in claimed
                            and info.get(info.find("General"), "AddressType") == "static"
                            and info.name().lower() == w["name"].lower()
                            and 0 < abs(addr_int(w["addr"]) - addr_int(b)) <= MAX_GAP):
                        same_name.append((addr_int(w["addr"]) - addr_int(b), b))
            newer = [b for gap, b in same_name if gap < 0]
            older = sorted(c for c in same_name if c[0] > 0)
            if newer:
                messages.append(f"{label}: Ubuntu's pairing ({max(newer)}) is newer than Windows'. "
                                "Pair it in Windows again, then rerun this.")
                continue
            if w["addr"] in bdevs:
                src = w["addr"]
            elif older:
                src = older[0][1]
            else:
                messages.append(f"{label}: not paired in Ubuntu, skipped")
                continue
            if src != w["addr"] and os.path.lexists(os.path.join(adir, w["addr"])):
                messages.append(f"{label}: {os.path.join(adir, w['addr'])} exists but has no info file; skipped")
                continue
            claimed.add(src)
            info = bdevs[src]
            info.apply_windows(w)
            if src == w["addr"]:
                info.same.insert(0, f"address: {src}, the same in both systems")
            else:
                info.changes.insert(0, f"address: move Ubuntu's entry from {src} to {w['addr']}, "
                                       "the address Windows paired with")
            if not info.changes:
                messages.append(f"{label}: already in sync, nothing to change")
                continue
            actions.append({"root": root, "adir": adir, "src": src, "dst": w["addr"], "label": label,
                            "changes": info.changes, "same": info.same, "win": w,
                            "stale": [b for _, b in older if b != src]})
    return actions, messages


def apply(action):
    root, adir, src, dst, w = (action[k] for k in ("root", "adir", "src", "dst", "win"))
    src_dir, dst_dir = guard(os.path.join(adir, src), root), guard(os.path.join(adir, dst), root)
    if not os.path.isfile(os.path.join(src_dir, "info")):
        raise SyncError(f"{src_dir}/info disappeared")
    if src != dst and os.path.lexists(dst_dir):
        raise SyncError(f"{dst_dir} appeared meanwhile; not overwriting it")

    info = Info(os.path.join(src_dir, "info"))  # re-read now that bluetoothd is stopped
    info.apply_windows(w)
    info.write(root)
    if src != dst:
        os.rename(src_dir, dst_dir)
        cache_src = guard(os.path.join(adir, "cache", src), root)
        cache_dst = guard(os.path.join(adir, "cache", dst), root)
        if os.path.exists(cache_src) and not os.path.lexists(cache_dst):
            os.rename(cache_src, cache_dst)
    if os.geteuid() == 0:
        os.chown(dst_dir, 0, 0)
        os.chown(os.path.join(dst_dir, "info"), 0, 0)
    os.chmod(dst_dir, 0o700)
    os.chmod(os.path.join(dst_dir, "info"), 0o600)
    verify(action)


def verify(action):
    path = os.path.join(action["adir"], action["dst"], "info")
    info = Info(path)
    if (info.get(info.find("LongTermKey"), "Key") or "").upper() != action["win"]["ltk"]:
        raise SyncError(f"{path} doesn't hold Windows' key after writing it")


# --- Backups ---------------------------------------------------------------------

ARC_ROOT = "var/lib/bluetooth"  # where the files sit inside a backup
BACKUP_NAME_RE = re.compile(r"bluetooth-(\d{8})-(\d{6})(?:-([a-z0-9-]+))?\.tgz")
MAX_BACKUP_BYTES = 64 << 20  # far more than any real Bluetooth store


def snapshot(root):
    """{relative path: file bytes, or None for a folder} for everything under root."""
    entries = {"": None}
    for dirpath, dirnames, filenames in os.walk(root):
        rel = os.path.relpath(dirpath, root)
        prefix = "" if rel == "." else rel + "/"
        for name in dirnames + filenames:
            path = os.path.join(dirpath, name)
            if os.path.islink(path) or not (os.path.isdir(path) or os.path.isfile(path)):
                raise SyncError(f"{path} isn't a plain file or folder; not touching {root}")
            if os.path.isdir(path):
                entries[prefix + name] = None
            else:
                with open(path, "rb") as f:
                    entries[prefix + name] = f.read()
    return entries


def read_backup(path):
    """Read a backup into {relative path: bytes, or None for a folder}. Refuses
    anything that isn't a plain copy of /var/lib/bluetooth: no paths outside it,
    no links, devices or other special files."""
    entries, total = {"": None}, 0
    try:
        with tarfile.open(path, "r:gz") as t:
            for m in t:
                name = m.name.rstrip("/")
                if name != ARC_ROOT and not name.startswith(ARC_ROOT + "/"):
                    raise SyncError(f"{path} holds {name!r}, which is outside {ARC_ROOT}; not using it")
                rel = name[len(ARC_ROOT) + 1:]
                parts = rel.split("/") if rel else []
                if any(p in ("", ".", "..") for p in parts):
                    raise SyncError(f"{path} holds an unsafe path {name!r}; not using it")
                if not (m.isdir() or (m.isfile() and rel)):
                    raise SyncError(f"{path} holds {name!r}, which isn't a plain file or folder; not using it")
                for i in range(1, len(parts)):
                    entries.setdefault("/".join(parts[:i]), None)
                if m.isdir():
                    entries[rel] = None
                else:
                    total += m.size
                    if total > MAX_BACKUP_BYTES:
                        raise SyncError(f"{path} is far larger than a Bluetooth backup; not using it")
                    entries[rel] = t.extractfile(m).read()
    except (tarfile.TarError, OSError, EOFError, zlib.error) as e:
        raise SyncError(f"{path} isn't a readable backup ({e})") from e
    for rel in entries:
        if rel and entries.get(rel.rpartition("/")[0], b"") is not None:
            raise SyncError(f"{path} uses {rel.rpartition('/')[0]!r} as both a file and a folder; not using it")
    return entries


def make_backup(root, reason):
    """Back up the whole Bluetooth store into BACKUP_DIR and check the copy
    matches every file exactly. Call it with bluetoothd stopped, so nothing
    changes underneath."""
    os.makedirs(BACKUP_DIR, mode=0o700, exist_ok=True)
    os.chmod(BACKUP_DIR, 0o700)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    for n in range(1, 100):
        suffix = "" if n == 1 else f"-{n}"
        path = os.path.join(BACKUP_DIR, f"bluetooth-{stamp}-{reason}{suffix}.tgz")
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
            break
        except FileExistsError:
            continue
    else:
        raise SyncError(f"couldn't pick a new backup name in {BACKUP_DIR}")
    with os.fdopen(fd, "wb") as f:
        with tarfile.open(fileobj=f, mode="w:gz") as t:
            t.add(root, arcname=ARC_ROOT)
        f.flush()
        os.fsync(f.fileno())
    if read_backup(path) != snapshot(root):
        raise SyncError(f"the backup {path} doesn't match {root}; nothing was changed")
    return path


def list_backups():
    """Backups in BACKUP_DIR and the old location, newest first."""
    found = []
    for folder in (BACKUP_DIR, *OLD_BACKUP_DIRS):
        try:
            names = os.listdir(folder)
        except FileNotFoundError:
            continue
        for name in names:
            path = os.path.join(folder, name)
            if BACKUP_NAME_RE.fullmatch(name) and os.path.isfile(path) and not os.path.islink(path):
                found.append(path)
    return sorted(found, key=lambda p: BACKUP_NAME_RE.fullmatch(os.path.basename(p)).group(1, 2) + (p,),
                  reverse=True)


def describe_backup(path):
    m = BACKUP_NAME_RE.fullmatch(os.path.basename(path))
    if not m:
        return path
    day, clock, reason = m.groups()
    why = "made before a restore" if (reason or "").startswith("before-restore") else "made before a sync"
    where = "" if os.path.dirname(path) == BACKUP_DIR else f", in the old location {os.path.dirname(path)}"
    return f"{day[:4]}-{day[4:6]}-{day[6:]} {clock[:2]}:{clock[2:4]}:{clock[4:]}, {why}{where}"


def devices_in(entries):
    """{(adapter, address): "Name (address)"} for the devices in a snapshot."""
    out = {}
    for rel, data in entries.items():
        parts = rel.split("/")
        if (len(parts) == 3 and parts[2] == "info" and data is not None
                and MAC_RE.fullmatch(parts[0]) and MAC_RE.fullmatch(parts[1])):
            m = re.search(rb"^Name=(.*)$", data, re.M)
            name = printable(m.group(1).decode("utf-8", "replace").strip()) if m else "unnamed device"
            out[(parts[0], parts[1])] = f"{name} ({parts[1]})"
    return out


def compare(current, backup):
    """What restoring backup over current would do, device by device."""
    cur, bak = devices_in(current), devices_in(backup)

    def under(entries, folder):
        return {k: v for k, v in entries.items() if k == folder or k.startswith(folder + "/")}

    differs = {k for k in set(cur) & set(bak) if under(current, "/".join(k)) != under(backup, "/".join(k))}
    folders = ["/".join(k) for k in set(cur) | set(bak)]
    missing = object()
    other = [k for k in set(current) | set(backup)
             if not any(k == f or k.startswith(f + "/") for f in folders)
             and current.get(k, missing) != backup.get(k, missing)]
    return {"put_back": [bak[k] for k in sorted(set(bak) - set(cur))],
            "remove": [cur[k] for k in sorted(set(cur) - set(bak))],
            "changed": [bak[k] for k in sorted(differs)],
            "same": len(set(cur) & set(bak)) - len(differs),
            "other": len(other)}


def replace_store(entries):
    """Swap the Bluetooth store for a fresh copy of entries, in one rename.
    Call it with bluetoothd stopped."""
    tmp = tempfile.mkdtemp(prefix=".ubtuntu_sync-restore-", dir=os.path.dirname(BLUEZ))
    try:
        new = os.path.join(tmp, "new")
        try:
            for rel in sorted(entries):  # a folder sorts before everything inside it
                dest = os.path.join(new, rel) if rel else new
                if entries[rel] is None:
                    os.mkdir(dest, 0o700)
                    os.chmod(dest, 0o700)
                else:
                    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
                    with os.fdopen(os.open(dest, flags, 0o600), "wb") as f:
                        f.write(entries[rel])
                        f.flush()
                        os.fsync(f.fileno())
        except OSError as e:
            raise SyncError(f"couldn't write the restored copy ({e}); nothing was changed") from e
        if snapshot(new) != entries:
            raise SyncError("the restored copy doesn't match the backup; nothing was changed")
        old = os.path.join(tmp, "old")
        try:
            os.rename(BLUEZ, old)
        except OSError as e:
            raise SyncError(f"couldn't move the current settings aside ({e}); nothing was changed") from e
        try:
            os.rename(new, BLUEZ)
        except OSError as e:
            os.rename(old, BLUEZ)
            raise SyncError(f"couldn't put the restored settings in place ({e}); the current settings "
                            "were kept") from e
    finally:
        if os.path.isdir(BLUEZ):
            shutil.rmtree(tmp)  # the unused copy, or the replaced settings (saved in the backup made first)
        else:
            print(f"\n{BLUEZ} is missing; the previous settings are in {tmp}/old", file=sys.stderr)


# --- Bluetooth service -------------------------------------------------------------

def bluetoothd_running():
    return run(["pgrep", "-x", "bluetoothd"], check=False).returncode == 0


@contextlib.contextmanager
def bluetooth_stopped():
    """Stop the Bluetooth service for the duration, so it can't overwrite the
    edits, and restart it afterwards even if something fails."""
    run(["systemctl", "stop", "bluetooth"])
    try:
        for _ in range(40):
            if not bluetoothd_running():
                break
            time.sleep(0.25)
        else:
            raise SyncError("bluetoothd did not stop; nothing was changed")
        yield
        if bluetoothd_running():
            print("Note: something started bluetoothd during the edit; restarting it so it loads the changes.")
    finally:
        run(["systemctl", "restart", "bluetooth"], check=False)


# --- Asking the user ---------------------------------------------------------------

def parse_selection(text, count):
    """Turn "1 3" into [0, 2]. An empty answer picks nothing; anything that
    isn't one of the listed numbers raises ValueError."""
    picked = []
    for token in text.replace(",", " ").split():
        if not re.fullmatch(r"[0-9]+", token) or not 1 <= int(token) <= count:
            choices = "1" if count == 1 else f"a number from 1 to {count}"
            raise ValueError(f"{token!r} isn't {choices}")
        if int(token) - 1 not in picked:
            picked.append(int(token) - 1)
    return sorted(picked)


def choose(actions, ask=None):
    """Ask which of the numbered devices to sync. Returns the chosen actions."""
    ask = ask or input
    while True:
        try:
            text = ask("\nWhich devices should be synced? Enter their numbers separated by spaces "
                       "(e.g. 1 3), or press Enter to cancel: ")
        except (EOFError, KeyboardInterrupt):
            print()
            return []
        try:
            return [actions[i] for i in parse_selection(text, len(actions))]
        except ValueError as e:
            print(f"  {e}. Nothing was changed; try again.")


def choose_one(count, prompt, ask=None):
    """Ask for exactly one of the numbers 1..count. Returns its index, or None to cancel."""
    ask = ask or input
    while True:
        try:
            text = ask(prompt)
        except (EOFError, KeyboardInterrupt):
            print()
            return None
        try:
            picked = parse_selection(text, count)
        except ValueError as e:
            print(f"  {e}. Nothing was changed; try again.")
            continue
        if len(picked) > 1:
            print("  Pick just one number. Nothing was changed; try again.")
            continue
        return picked[0] if picked else None


def confirm(prompt, ask=None):
    ask = ask or input
    try:
        return ask(prompt).strip().lower() in ("y", "yes")
    except (EOFError, KeyboardInterrupt):
        print()
        return False


def script_path():
    return os.path.abspath(__file__)


# --- Main ------------------------------------------------------------------------

def sync(args):
    if not os.path.isdir(BLUEZ):
        raise SyncError(f"{BLUEZ} not found; is BlueZ installed?")
    data, where, mtime = load_hive(args.hive, args.device)  # Windows is done with after this line
    windows, cs = read_windows(data)
    print(f"Windows registry: {where}")
    print(f"  {cs}, last written {time.strftime('%Y-%m-%d %H:%M', time.localtime(mtime))}")

    actions, messages = plan(BLUEZ, windows)
    if actions:
        print("\nDevices that can be synced (nothing has been changed yet):")
        for number, a in enumerate(actions, 1):
            print(f"\n  {number}. {a['label']}")
            print("       Will change if you pick it:")
            for c in a["changes"]:
                print(f"         - {c}")
            if a["same"]:
                print("       Already correct, left as is:")
                for s in a["same"]:
                    print(f"         - {s}")
        print("\n  Everything else in a device's settings (name, services, connection settings) is kept.")
        print(f"  {NOT_LISTED_NOTE}")
    if messages:
        print("\nOther devices:" if actions else "")
        for m in messages:
            print(f"  {m}")
    if not actions:
        print(f"\nNothing to sync. {NOT_LISTED_NOTE}")
        return
    if args.dry_run:
        print("\nDry run: nothing changed.")
        return
    if not sys.stdin.isatty():
        raise SyncError("run this in a terminal to choose which devices to sync")
    selected = choose(actions)
    if not selected:
        print("Nothing changed.")
        return
    print("\nSyncing: " + ", ".join(f"{actions.index(a) + 1}. {a['label']}" for a in selected))

    with bluetooth_stopped():
        backup = make_backup(BLUEZ, "before-sync")
        undo = f"{script_path()} --restore {backup}"
        print(f"\nBackup of the settings before this sync: {backup}")
        try:
            for a in selected:
                apply(a)
        except BaseException:
            print(f"\nStopped part-way. To put back the settings from before this run:\n  {undo}", file=sys.stderr)
            raise
    time.sleep(2)

    print()
    for a in selected:
        try:
            verify(a)  # still holds Windows' key after bluetoothd started
        except SyncError as e:
            raise SyncError(f"{e}\nTo put back the settings from before this run:\n  {undo}") from e
        out = run(["bluetoothctl", "info", a["dst"]], check=False).stdout
        state = ", ".join(l.strip() for l in out.splitlines() if re.match(r"\s+(Paired|Bonded|Connected):", l))
        print(f"  {a['label']}: {state or 'not loaded - check journalctl -u bluetooth'}")
        if a["stale"]:
            print("      older Ubuntu pairings of this device can be removed: "
                  + ", ".join(f"bluetoothctl remove {s}" for s in a["stale"]))
    print("\nDone. Move or click the device to wake it up.")
    print(f"To undo: {undo}")


def restore(args):
    if not os.path.isdir(BLUEZ):
        raise SyncError(f"{BLUEZ} not found; is BlueZ installed?")
    if args.restore:
        path = os.path.abspath(args.restore)
    else:
        backups = list_backups()
        if not backups:
            raise SyncError(f"no backups found in {BACKUP_DIR}")
        print("Backups of Ubuntu's Bluetooth settings, newest first:\n")
        for number, p in enumerate(backups, 1):
            print(f"  {number}. {describe_backup(p)}")
            print(f"     {p}")
        if not sys.stdin.isatty():
            raise SyncError("run this in a terminal to choose a backup, or give its path: --restore PATH")
        index = choose_one(len(backups), "\nWhich backup should be restored? Enter its number, "
                                         "or press Enter to cancel: ")
        if index is None:
            print("Nothing changed.")
            return
        path = backups[index]

    entries = read_backup(path)
    current = snapshot(BLUEZ)
    print(f"\nBackup: {path}")
    if describe_backup(path) != path:
        print(f"  {describe_backup(path)}")
    if entries == current:
        print("\nThis backup matches the current settings exactly; nothing to restore.")
        return
    diff = compare(current, entries)
    print("\nRestoring it will (nothing has been changed yet):")
    for title, items in (("Put back, not in Ubuntu now", diff["put_back"]),
                         ("Remove, not in the backup", diff["remove"]),
                         ("Change back to the backup's settings", diff["changed"])):
        if items:
            print(f"  {title}:")
            for item in items:
                print(f"    - {item}")
    if diff["other"]:
        print(f"  Other Bluetooth files that differ (caches, adapter settings): {diff['other']}")
    if diff["same"]:
        print(f"  Left as is, the same in both: {diff['same']} device{'' if diff['same'] == 1 else 's'}")
    print("\nThe current settings are backed up first, so this can be undone with --restore too.")
    if args.dry_run:
        print("\nDry run: nothing changed.")
        return
    if not sys.stdin.isatty():
        raise SyncError("run this in a terminal to confirm the restore")
    if not confirm("\nRestore this backup? [y/N] "):
        print("Nothing changed.")
        return

    with bluetooth_stopped():
        before = make_backup(BLUEZ, "before-restore")
        print(f"\nBackup of the settings before this restore: {before}")
        replace_store(entries)
    time.sleep(2)
    print("\nDone. Ubuntu's Bluetooth settings now match the backup.")
    print(f"To undo: {script_path()} --restore {before}")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry-run", action="store_true", help="show what would change, change nothing")
    ap.add_argument("--restore", nargs="?", const="", metavar="BACKUP",
                    help="put back a backup of Ubuntu's Bluetooth settings: pick one from a list, or give its path")
    src = ap.add_mutually_exclusive_group()
    src.add_argument("--device", help="the Windows partition, e.g. /dev/nvme0n1p4 (default: find it)")
    src.add_argument("--hive", help="path to a Windows SYSTEM hive file (default: find it)")
    args = ap.parse_args(argv)
    if args.restore is not None and (args.device or args.hive):
        ap.error("--restore doesn't read Windows, so it can't be combined with --device or --hive")

    if os.geteuid() != 0:
        os.execvp("sudo", ["sudo", sys.executable, "-I", os.path.abspath(__file__)] + sys.argv[1:])
    try:
        restore(args) if args.restore is not None else sync(args)
    except SyncError as e:
        sys.exit(f"\nStopped: {e}")


if __name__ == "__main__":
    main()
