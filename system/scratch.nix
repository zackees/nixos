# A disposable NVMe drive for agents' builds, away from the disk the
# terminals use.
#
# Agents' test suites and builds wrote 2.7 TB to the root disk in the day
# before 2026-12-31 and filled it to 99%. Builds opt in by pointing
# CARGO_TARGET_DIR and TMPDIR at a directory under /scratch/work.
#
# ~/.clud/tmp is deliberately NOT bind-mounted here. link(2) fails with EXDEV
# across mounts, even between two bind mounts of one filesystem, so tools that
# hardlink from a cache in $HOME (uv, rustup, soldr) would copy instead. Move
# the caches and their consumers together, under one mount, or not at all.
#
# The filesystem has no journal (mkfs.ext4 -O ^has_journal): nothing here has
# to survive a crash, and without one a test's fsync cannot hold up anybody
# else's. `nofail`, so a dead scratch drive costs the speed-up, not the boot.
{ ... }:

{
  fileSystems."/scratch" = {
    device = "/dev/disk/by-uuid/a32ae84f-b9e7-47ca-b657-71ffb6dc5e42";
    fsType = "ext4";
    options = [ "noatime" "nofail" "x-systemd.device-timeout=10s" ];
  };

  # Weekly was too rare: 2.7 TB a day rewrites the whole root drive long
  # before the next trim, and an SSD with no known-free blocks stalls writes.
  services.fstrim = {
    enable = true;
    interval = "*-*-* 04:30:00";
  };
}
