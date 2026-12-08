# Native loop association query (Source22)

`JUDGE_NATIVE_LOOP_QUERY` defaults to `false`. This is an unqualified,
opt-in qualification path, not a production activation. Both this setting
and `JUDGE_NATIVE_TASKFS_KERNEL_PROBES=true` are required. With either flag
off, the existing canonical `losetup` association query remains in use.

Only the repeated association lookup in `taskfs_identity.verify_live`
changes. Canonical allocation, recovery, detach and final close continue
to use the unchanged `taskfs.py` engine. UUID, saved loop device, backing
device/inode/path, mount ID/device, root, writable mount policy, geometry,
namespace and shared-memory checks remain in their existing paths. This
does not change CPU placement, case parallelism, memory reservations or
participant CPU/TLE measurement.

## Read-only child and protocol

The existing image-built trusted `zoj-taskfs-flush` child gains only
`--loop-associations <backing-major> <backing-minor> <backing-inode>`.
The numeric backing-FD flush mode and the normal `--umount-shm` mode retain
their existing function bodies and ABI. The child exposes no synthetic
backend, ABI-debug or device-decoding command. Test-only C translation
units intercept device syscalls or provide an in-memory backend.

The child enumerates the complete visible global loop inventory twice,
including unbound devices. For every loop it checks the sysfs and block
node identities, `LOOP_GET_STATUS64`, the full sysfs `loop/backing_file`,
and then a second status/identity observation. The 64-byte `lo_file_name`
field does not supply the backing path. Device numbers use the Linux
`huge_encode_dev`/`new_decode_dev` wire format rather than a guessed
major/minor shift. Matching always uses the exact backing device and
inode, and reports every observed matching loop. The existing canonical
path policy then validates the returned full path.

A duplicate observed in either complete sweep fails immediately. Unknown
devices, inaccessible inventory, missing nodes, non-ENXIO ioctl failures,
partial reads, identity changes, unmatched unbound observations and global
churn fail closed. An ENXIO loop is unbound only when both ioctl results
agree and its sysfs `loop` directory is absent; a missing `backing_file`
inside an existing directory does not establish absence. There is no
retry, cache or CLI fallback that can conceal a duplicate or mismatch.
Even unrelated loop churn may therefore reject an otherwise healthy case;
availability under concurrent real workloads is not qualified.

Inventory is bounded to 1,024 devices and paths to 4,095 payload bytes.
The child has fixed bounded tables, touches only observed rows, and has a
compile-time upper bound below 16 MiB for its JSON output. Parent output
uses temporary files, accepts at most 16 MiB stdout and 64 KiB stderr,
rejects any stderr, duplicate/unknown JSON keys, contradictory counters,
partial records and nonzero child status. It passes a maximum 15-second
remaining deadline to `subprocess.run`, which kills and reaps its exact
child on timeout. Temporary output FDs close on all parent exits. This
does not promise a hard real-time bound for uninterruptible kernel work
or a stalled filesystem read during helper identity verification.

## Image and qualification boundary

Use the unchanged `runtime-build/install-taskfs-flush.py` program to
rebuild the helper from the new C source. An old installed binary or old
source/binary receipt is rejected; a source-only application update is
insufficient. Existing helper source/binary receipt checks and source
hashing remain in the runtime fingerprint. The new flag also enters the
fingerprint, so off/on configurations differ even within one image.

Source22 local tests compile the C code, verify UAPI layout/decoding,
execute synthetic inventory and syscall-intercepted paths, exercise
global duplicates/churn/errors and FD accounting, and test protocol,
deadline/reaping, flag gating and inherited identity policy. They do not
query real loop devices. Existing canonical setup/recovery/close and the
installer program remain unchanged. No measured speedup, kernel
refcount proof, real inventory compatibility, or TLE qualification follows
from these local tests.

The recorded Node12 TaskFS guest is **6.8.0-151-generic x86_64**. The PVE
host's 6.17.13-2-pve kernel pertains to QEMU CPU affinity, not this ioctl
path. The source review uses upstream Linux v6.8 only:

- [loop status and full backing path](https://github.com/torvalds/linux/blob/v6.8/drivers/block/loop.c)
- [loop UAPI](https://github.com/torvalds/linux/blob/v6.8/include/uapi/linux/loop.h)
- [device-number encoding](https://github.com/torvalds/linux/blob/v6.8/include/linux/kdev_t.h)

The exact Ubuntu vendor patches and installed guest binary equivalence
have not been verified. Before any production activation, qualify the
new helper image/receipt and runtime fingerprint, then compare canonical
and read-only global observations under controlled real device churn,
check descriptor/refcount cleanup and cancellation, and measure the
unchanged real trial. Keep the flag off until those independent gates
pass; do not weaken global checks to obtain a pass.
