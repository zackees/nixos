{ config, pkgs, lib, ... }:
# /bin and /usr/bin as ordinary symlinks to the system's programs.
#
# A script or test fixture that hard-codes `/bin/true`, `/bin/sleep`,
# `/bin/echo` or `#!/usr/bin/python3` fails on stock NixOS, where /bin holds
# only `sh` and /usr/bin only `env`. (Found via soldr's test suite: four tests
# fail on this machine and nowhere else, which reads as a real defect.)
#
# This used to be services.envfs, a FUSE filesystem over both directories that
# resolves a name from the caller's PATH. Every `/bin/sh` and `/usr/bin/env`
# on the machine, builds included, then goes through one small userspace
# daemon. When that backs up, execve blocks, and a program that is starting a
# child blocks with it: on 2027-01-01 the Claude main thread, which also reads
# the keyboard, sat in kernel_clone for up to 81 s in 27 terminals at once,
# its child waiting in execve on the FUSE reply. Symlinks are resolved by the
# kernel alone. Do not bring envfs back.
#
# What is lost: a name that is only on a user's PATH (~/.nix-profile, a dev
# shell) no longer appears here. Put it in environment.systemPackages if
# something hard-codes it.
let
  # The list comes from the system path, so it cannot go stale. Targets go
  # through /run/current-system and only change when a name comes or goes.
  links = pkgs.runCommand "fhs-bin" { } ''
    mkdir -p $out
    for f in ${config.system.path}/bin/*; do
      name=''${f##*/}
      ln -s "/run/current-system/sw/bin/$name" "$out/$name"
    done
    ln -sfn ${config.environment.binsh} $out/sh
    ln -sfn ${config.environment.usrbinenv} $out/env
  '';
in {
  # Both write the single link that `links` already has, and both would fail
  # during the switch that removes envfs, whose mount is read-only.
  system.activationScripts.binsh = lib.mkForce "";      # mkforce-ok: /bin/sh is in fhsBin
  system.activationScripts.usrbinenv = lib.mkForce "";  # mkforce-ok: /usr/bin/env is in fhsBin

  system.activationScripts.fhsBin = lib.stringAfter [ "stdio" ] ''
    # rsync replaces a symlink by rename, so /bin/sh never goes missing.
    fhs_root=
    if mountpoint -q /usr/bin; then
      # Something (envfs, in an older generation) is mounted on top: fill the
      # real directories below it, ready for when it is unmounted.
      fhs_root=/run/fhs-bin-root
      mkdir -p $fhs_root
      mount --bind / $fhs_root
    fi
    for d in $fhs_root/bin $fhs_root/usr/bin; do
      mkdir -p $d
      chmod 0755 $d
      ${pkgs.rsync}/bin/rsync -rl --delete ${links}/ $d/
    done
    if [ -n "$fhs_root" ]; then
      umount $fhs_root
      rmdir $fhs_root
    fi
  '';
}
