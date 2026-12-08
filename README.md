# ubtuntu_sync

Use a Bluetooth LE device (mouse, keyboard, controller) in both Windows and
Ubuntu on a dual-boot PC without re-pairing every time you switch.

When you pair a device, the computer and the device agree on secret keys. The
device keeps only the most recent pairing for a computer, so whichever OS paired
last is the only one it will connect to. Both OSes use the same Bluetooth
adapter, so the fix is to give Ubuntu the keys Windows has. `ubtuntu_sync` reads them
straight from the Windows partition and writes them into BlueZ, Ubuntu's
Bluetooth stack. You never export or copy keys by hand.

Logitech devices (MX Master and others) also take a new Bluetooth address
each time they pair (`…:AF` → `…:B0`), so Ubuntu's entry for the device is moved
to the address Windows paired with.

## Usage

1. Pair the device in **Ubuntu**.
2. Boot Windows and pair it there too. Then choose **Restart** (not Shut down)
   and boot Ubuntu. Don't pair it in Ubuntu again.
3. In a terminal:

   ```
   ./ubtuntu_sync.py
   ```

   It asks for your sudo password, then lists every device it can sync, with a
   number and what would change for each. Type the numbers of the devices to
   sync, separated by spaces. Only those are touched. Press Enter on its own to
   cancel without changing anything.

   ```
   Windows registry: /dev/nvme0n1p4 (mounted read-only for this run, now unmounted)
     ControlSet001, last written 2026-01-15 09:30

   Devices that can be synced:
     1. MX Master 4 (C1:23:45:67:89:B0): C1:23:45:67:89:AF -> C1:23:45:67:89:B0
          - long-term key replaced with Windows' key
          - identity resolving key replaced with Windows' key
     2. Game Controller (AA:BB:CC:DD:EE:01): keys updated
          - long-term key replaced with Windows' key

   Other devices:
     Keyboard (AA:BB:CC:DD:EE:02): not paired in Ubuntu, skipped

   Which devices should be synced? Enter their numbers separated by spaces (e.g. 1 3), or press Enter to cancel: 1

   Syncing: 1. MX Master 4 (C1:23:45:67:89:B0)
   ```

   If you type something that isn't a listed number, it asks again and changes
   nothing.

4. Move or click the device. It now works in both systems.

Options:

| Option | What it does |
|---|---|
| `--dry-run` | List the devices and what would change, change nothing |
| `--device /dev/nvme0n1p4` | Use this partition as the Windows drive instead of searching |
| `--hive PATH` | Read this `SYSTEM` registry file instead of finding one |

Needs Python 3, BlueZ, util-linux and sudo, all standard on Ubuntu. No extra
packages.

## Safety

### The Windows partition is only ever read

- **If it isn't mounted** (the usual case), `ubtuntu_sync` mounts it itself, read-only,
  through a loop device (`losetup --read-only`). It checks that the kernel
  reports the loop device as read-only (`blockdev --getro`), and that the mount
  itself is read-only, before reading anything. Any write to the partition is
  then refused by the kernel, whatever the NTFS driver does. The partition is
  unmounted and the loop device removed afterwards, including when something
  fails.
- **If it is already mounted**, for example because you opened it in Files, which
  mounts read-write, every file and folder is opened with
  `O_RDONLY | O_NOATIME`. That reads data without writing anything, not even an
  access time. You don't need to open the drive in Files at all. Leaving it
  unmounted lets `ubtuntu_sync` use the stricter path above.
- The registry file is read into memory in one go, and the partition is let go
  before anything else happens.
- It refuses to continue if Windows is hibernated (Fast Startup or Hibernate),
  if the registry wasn't fully written to disk, or if the registry header
  checksum doesn't match. Any of those means the keys on disk might be out of
  date or damaged.
- The tests check that every file and folder opened on the Windows side is
  read-only without access-time updates, and that mounting goes through a
  read-only loop device.

### Changes on the Ubuntu side

- Nothing is written outside `/var/lib/bluetooth`. A guard checks every path
  before writing.
- Nothing changes until you pick devices by number, and only the devices you
  pick are changed. `--dry-run` never changes anything.
- All of `/var/lib/bluetooth` is backed up to `/root/bluetooth-backups/` first.
  The backup is checked to contain the files about to change before going on.
- The Bluetooth service is stopped, and confirmed stopped, during the edit, so
  it can't overwrite the changes. Files are written atomically, and the result
  is checked again after the service restarts.
- Only Bluetooth LE devices paired in both systems are touched. Everything else
  in the device's info file (name, services, connection settings) is kept.

### Undo

Every run prints its own undo command. It looks like this:

```
sudo systemctl stop bluetooth && sudo mv /var/lib/bluetooth /var/lib/bluetooth.before-undo-<time> \
  && sudo tar -xzf /root/bluetooth-backups/bluetooth-<time>.tgz -C / && sudo systemctl start bluetooth
```

## How devices are matched

For each Bluetooth LE device in the Windows registry, on an adapter Ubuntu also has:

- **Same address in Ubuntu:** its keys are updated. "Already in sync" if
  nothing differs.
- **Different address:** an Ubuntu entry with the same device name, a static
  random address, and an address at most 256 below Windows' is taken as the same
  device. The closest one is moved to Windows' address. Older leftovers are
  listed so you can remove them with `bluetoothctl remove`.
- **Ubuntu's address is newer than Windows':** you paired in Ubuntu last.
  `ubtuntu_sync` refuses and asks you to pair in Windows again.
- **No match:** skipped.

## What gets written

From `HKLM\SYSTEM\ControlSet00N\Services\BTHPORT\Parameters\Keys\<adapter>\<device>`
into `/var/lib/bluetooth/<adapter>/<device>/info`:

| Windows value | BlueZ |
|---|---|
| `LTK` | `[LongTermKey] Key` |
| `KeyLength` | `[LongTermKey] EncSize` |
| `EDIV` (dword) | `[LongTermKey] EDiv`, in decimal |
| `ERand` (little-endian qword) | `[LongTermKey] Rand`, in decimal |
| `IRK` | `[IdentityResolvingKey] Key` |
| `AddressType` 1 / 0 | `[General] AddressType=static` / `public` |

`EDIV` and `ERand` both 0 means the pairing used LE Secure Connections, so
`Authenticated=2`. Otherwise it was legacy pairing, so `Authenticated=0`. Any
old `[PeripheralLongTermKey]` / `[SlaveLongTermKey]` is removed. If the IRK
Ubuntu already has matches Windows' IRK either way round, it is kept as it is.
The device name comes from `BTHPORT\Parameters\Devices\<device>\Name`.

## Limitations

- Bluetooth LE only. Classic devices (most headphones and older keyboards) are
  not handled.
- If several Windows installs are found, the first one is used. Pass `--device`
  to choose.
- Pairing again in either OS gives the device new keys (and, for Logitech, a
  new address). Repeat the three steps above.

## Tests

```
python3 -m unittest discover -s tests -v
```

The tests build registry files in memory and use temporary folders in place of
`/var/lib/bluetooth`. They need no root and don't touch the system.
