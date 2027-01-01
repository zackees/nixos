# Agent scratch on its own NVMe, away from the disk the terminals use.
#
# Agents' test suites and builds wrote 2.7 TB to the root disk in the day
# before 2026-12-31, much of it fsync-heavy temp files, and the disk was 99%
# full. Everything that saved a file (shells, transcripts, sqlite) shared one
# ext4 journal and one drive with them. `~/.clud/tmp` is the TMPDIR clud gives
# every agent session, so moving that one directory moves the bulk of it.
#
# The filesystem has no journal (mkfs.ext4 -O ^has_journal): nothing here has
# to survive a crash, and without one a test's fsync cannot hold up anybody
# else's. `nofail`, so a dead scratch drive costs the speed-up, not the boot.
{ pkgs, ... }:

let
  tmp = "/home/niteris/.clud/tmp";
  old = "/home/niteris/.clud/tmp.pre-scratch";

  takeover = pkgs.writeShellApplication {
    name = "clud-tmp-on-scratch";
    runtimeInputs = [ pkgs.coreutils pkgs.util-linux pkgs.procps ];
    text = builtins.readFile ./scratch/takeover.sh;
  };
in
{
  fileSystems."/scratch" = {
    device = "/dev/disk/by-uuid/a32ae84f-b9e7-47ca-b657-71ffb6dc5e42";
    fsType = "ext4";
    options = [ "noatime" "nofail" "x-systemd.device-timeout=10s" ];
  };

  # Bind-mounted by a service, not by `fileSystems`: a `switch` would mount
  # that at once, hiding the scratch of every running session under it. The
  # script does nothing while an agent is running, so it acts at boot only,
  # and it runs before logins are allowed, so no session can start too early.
  systemd.services.clud-tmp-on-scratch = {
    description = "Put agent scratch (~/.clud/tmp) on the /scratch drive";
    wantedBy = [ "multi-user.target" ];
    wants = [ "scratch.mount" ];
    after = [ "scratch.mount" "local-fs.target" ];
    before = [ "systemd-user-sessions.service" "user@1000.service" ];
    unitConfig.ConditionPathIsMountPoint = "/scratch";
    restartIfChanged = false;
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
      ExecStart = "${takeover}/bin/clud-tmp-on-scratch ${tmp} ${old} /scratch/clud-tmp niteris";
    };
  };

  # What the takeover set aside is outside clud's own sweep, so age it out.
  systemd.tmpfiles.rules = [ "e ${old} - - - mM:7d" ];

  # Weekly was too rare: 2.7 TB a day rewrites the whole root drive long
  # before the next trim, and an SSD with no known-free blocks stalls writes.
  services.fstrim = {
    enable = true;
    interval = "*-*-* 04:30:00";
  };
}
