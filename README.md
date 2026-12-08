# ubtuntu_sync

Use a Bluetooth LE device (mouse, keyboard, controller) in both Windows and
Ubuntu on a dual-boot PC without re-pairing every time you switch.

When you pair a device, the computer and the device agree on secret keys. The
device keeps only the most recent pairing for a computer, so whichever OS paired
last is the only one it will connect to. Both OSes use the same Bluetooth
adapter, so the fix is to pair in Windows last and give Ubuntu the keys Windows
has. `ubtuntu_sync` reads them straight from the Windows partition and writes
them into BlueZ, Ubuntu's Bluetooth stack. You never export or copy keys by
hand.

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
   number. For each device it shows what **will change** if you pick it, and
   what is **already correct** and will be left as is. Nothing has been changed
   at this point. Type the numbers of the devices to sync, separated by spaces.
   Only those are touched. Press Enter on its own to cancel without changing
   anything.

   ```
   Windows registry: /dev/nvme0n1p4 (mounted read-only for this run, now unmounted)
     ControlSet001, last written 2026-01-15 09:30

   Devices that can be synced (nothing has been changed yet):

     1. MX Master 4 (C1:23:45:67:89:B0)
          Will change if you pick it:
            - address: move Ubuntu's entry from C1:23:45:67:89:AF to C1:23:45:67:89:B0, the address Windows paired with
            - long-term key: replace Ubuntu's key with Windows' key
            - identity resolving key: replace Ubuntu's key with Windows' key
          Already correct, left as is:
            - address type: static
            - key settings: Authenticated 2, EncSize 16, EDiv 0, Rand 0

     2. Game Controller (AA:BB:CC:DD:EE:01)
          Will change if you pick it:
            - long-term key: replace Ubuntu's key with Windows' key
          Already correct, left as is:
            - address: AA:BB:CC:DD:EE:01, the same in both systems
            - address type: public
            - key settings: Authenticated 0, EncSize 16, EDiv 4660, Rand 1234605616436508552

     Everything else in a device's settings (name, services, connection settings) is kept.
     If a device isn't listed, it may not have been paired in both systems in the right order: Ubuntu first, then Windows.

   Other devices:
     Keyboard (AA:BB:CC:DD:EE:02): not paired in Ubuntu, skipped

   Which devices should be synced? Enter their numbers separated by spaces (e.g. 1 3), or press Enter to cancel: 1

   Syncing: 1. MX Master 4 (C1:23:45:67:89:B0)
   ```

   If you type something that isn't a listed number, it asks again and changes
   nothing.

   A device is only listed if it was paired in both systems, Ubuntu first and
   then Windows. If one is missing, pair it again in that order and rerun.

4. Move or click the device. It now works in both systems.

Options:

| Option | What it does |
|---|---|
| `--dry-run` | List the devices and what would change, change nothing. Also works with `--restore` |
| `--device /dev/nvme0n1p4` | Use this partition as the Windows drive instead of searching |
| `--hive PATH` | Read this `SYSTEM` registry file instead of finding one |
| `--restore` | Put back one of the backups made before each change, picked from a list. See [Backups and restoring](#backups-and-restoring) |
| `--restore PATH` | Put back this backup file |

Needs Python 3, BlueZ, util-linux and sudo, all standard on Ubuntu. No extra
packages.

## Reading the device list

| Term | Meaning |
|---|---|
| long-term key | The secret key the computer and device agreed on when pairing. It encrypts every connection. |
| identity resolving key | Lets the computer recognise a device that hides its address by changing it. Kept if Ubuntu's matches Windows' either way round, since devices may reuse it. |
| Authenticated | What kind of key it is: `0` older pairing method, `1` older method with a PIN check, `2` newer method (Secure Connections) without a PIN, `3` newer method with a PIN. Mice and most controllers use `2`. |
| EncSize | The key's size in bytes. `16` (128 bits) is the maximum. |
| EDiv, Rand | Numbers the older pairing method uses to pick which key to use. Always `0` with the newer method. |
| `[PeripheralLongTermKey]`, `[SlaveLongTermKey]` | Sections where Ubuntu can keep a key from its own pairing ("Slave" is the older name for the same thing). The list says whether they hold Ubuntu's own key or a copy of Windows'. They are removed so only Windows' key is left. |
| address type | `static`: a random address the device picked itself (Logitech style). `public`: a fixed address from the manufacturer. |

If a removed section is described as holding **Ubuntu's own key**, Ubuntu and
Windows have different keys for that device. That is expected right after you
pair Ubuntu first and then Windows. If you didn't just pair it in Windows, the
device may have paired with Ubuntu again since your last sync, and syncing
would replace a working key with an out-of-date one.

## Safety

### The Windows partition is only ever read

- **If it isn't mounted** (the usual case), `ubtuntu_sync` mounts it itself,
  read-only, through a loop device (`losetup --read-only`). It checks that the
  kernel reports the loop device as read-only (`blockdev --getro`), and that the
  mount itself is read-only, before reading anything. Any write to the
  partition is then refused by the kernel, whatever the NTFS driver does. The
  partition is unmounted and the loop device removed afterwards, including when
  something fails.
- **If it is already mounted**, for example because you opened it in Files,
  which mounts read-write, every file and folder is opened with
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
- The Bluetooth service is stopped, and confirmed stopped, during the edit, so
  it can't overwrite the changes. It is restarted afterwards, even if something
  fails.
- All of `/var/lib/bluetooth` is backed up first, with the service stopped, and
  the backup is checked to match it file for file before anything changes.
- Files are written atomically, and the result is checked again after the
  service restarts.
- Only Bluetooth LE devices paired in both systems are touched. Everything else
  in the device's info file (name, services, connection settings) is kept.

## Backups and restoring

Before every sync or restore, all of `/var/lib/bluetooth` is saved to
`/var/backups/ubtuntu_sync/`, named by date and time and what came next, e.g.
`bluetooth-20260115-093012-before-sync.tgz`. `/var/backups` is where Debian and
Ubuntu keep system backups. Each backup holds the pairing keys for every device
Ubuntu has paired, so the folder and files are readable by root only, like
`/var/lib/bluetooth` itself. Nothing deletes them automatically. They are a few
kilobytes each; remove old ones with `sudo rm` when you no longer need them.

Every run ends with its own undo command:

```
/home/you/ubtuntu_sync/ubtuntu_sync.py --restore /var/backups/ubtuntu_sync/bluetooth-20260115-093012-before-sync.tgz
```

To choose a backup from a list instead:

```
./ubtuntu_sync.py --restore
```

```
Backups of Ubuntu's Bluetooth settings, newest first:

  1. 2026-01-15 09:30:12, made before a sync
     /var/backups/ubtuntu_sync/bluetooth-20260115-093012-before-sync.tgz
  2. 2026-01-10 18:02:44, made before a sync
     /var/backups/ubtuntu_sync/bluetooth-20260110-180244-before-sync.tgz

Which backup should be restored? Enter its number, or press Enter to cancel: 1

Backup: /var/backups/ubtuntu_sync/bluetooth-20260115-093012-before-sync.tgz
  2026-01-15 09:30:12, made before a sync

Restoring it will (nothing has been changed yet):
  Put back, not in Ubuntu now:
    - MX Master 4 (C1:23:45:67:89:AF)
  Remove, not in the backup:
    - MX Master 4 (C1:23:45:67:89:B0)
  Other Bluetooth files that differ (caches, adapter settings): 2
  Left as is, the same in both: 1 device

The current settings are backed up first, so this can be undone with --restore too.

Restore this backup? [y/N]
```

A restore puts back the whole of `/var/lib/bluetooth` as it was in the backup.
That includes devices paired or removed since then.

- Only backups that are plain copies of `/var/lib/bluetooth` are accepted.
  Anything with a path outside it, a link, or a special file is refused before
  anything changes.
- The current settings are backed up first, so a restore can be undone with
  `--restore` as well.
- The restored copy is written next to `/var/lib/bluetooth` and checked. With
  the Bluetooth service stopped, it then replaces the folder in one rename, so a
  failure leaves the current settings as they were.
- Backups from earlier versions of this tool, in `/root/bluetooth-backups/`, are
  listed too. Any other backup of `/var/lib/bluetooth` made with
  `tar -czf FILE -C / var/lib/bluetooth` can be restored with `--restore FILE`.

## How devices are matched

For each Bluetooth LE device in the Windows registry, on an adapter Ubuntu also
has:

- **Same address in Ubuntu:** listed, and its keys are updated if you pick it.
  Shown under "Other devices" as "already in sync, nothing to change" instead
  if nothing differs.
- **Different address:** an Ubuntu entry with the same device name, a static
  random address, and an address at most 256 below Windows' is taken as the same
  device. It is listed, and if you pick it, the closest one is moved to Windows'
  address. Older leftovers are reported afterwards so you can remove them with
  `bluetoothctl remove`.
- **Ubuntu's address is newer than Windows':** you paired in Ubuntu last. Not
  listed; you are asked to pair in Windows again.
- **No match:** not listed. It is shown under "Other devices" as not paired in
  Ubuntu.

Only devices from the first two cases that need changes get a number.
Everything else appears under "Other devices" with the reason, so you can see
why a device can't be synced.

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

- **Keys only go from Windows to Ubuntu.** Copying the other way would mean
  writing to the Windows partition, which this tool never does. So the order
  matters: Ubuntu first, Windows last.
- **For devices that keep the same address, it can't tell which system paired
  last.** Only devices whose address changes with each pairing (Logitech) show
  the order, and for those a newer Ubuntu pairing is refused. Most other
  devices have one fixed address, so their keys look the same either way. Only
  pick such a device if you paired it in Windows last. Otherwise Ubuntu's
  working keys are replaced with out-of-date ones. `--restore` gets them back.
- **Bluetooth LE only.** Classic devices (most headphones and older keyboards)
  are not handled. A device that can do both, and was paired over classic
  Bluetooth in Ubuntu but over LE in Windows, isn't recognised as such; don't
  pick it.
- **One Windows install.** If several are found, the first one is used. Pass
  `--device` to choose.
- **Re-pairing means syncing again.** Pairing again in either OS gives the
  device new keys (and, for Logitech, a new address). Repeat the steps under
  Usage.

## Tests

```
python3 -m unittest discover -s tests -v
```

The tests build registry files in memory and use temporary folders in place of
`/var/lib/bluetooth`. They need no root and don't touch the system.
