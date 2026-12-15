# Workstation CPU power cap for the Threadripper 3990X (280 W stock TDP).
#
# Prevents simultaneous full-load builds across this workstation and the two
# dual-Xeon Dell servers from tripping a shared 15 A household circuit:
#   1. Enables amd_pstate=active on the next boot (ACPI CPPC is exposed by the
#      ASRockRack TRX40D8-2N2T and CONFIG_X86_AMD_PSTATE=y is built into 6.18),
#      allowing idle frequencies below 2.2 GHz and energy_performance_preference.
#   2. Disables Core Performance Boost (boost=0 -> 2.9 GHz base cap, ~30-35%
#      CPU power reduction) at boot and sets balance_power EPP when amd_pstate
#      is active.
#   3. For even better single-threaded responsiveness under the same ceiling,
#      set BIOS AMD Overclocking -> PBO -> Manual -> PPT Limit = 185 W and
#      re-enable boost once confirmed.
{ pkgs, ... }:
{
  boot.kernelParams = [ "amd_pstate=active" ];

  systemd.services.threadripper-power-cap = {
    description = "Apply Threadripper 3990X power-saving boost cap and EPP";
    wantedBy = [ "multi-user.target" ];
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
    };
    script = ''
      if [ -w /sys/devices/system/cpu/cpufreq/boost ]; then
        echo 0 > /sys/devices/system/cpu/cpufreq/boost
      fi
      for f in /sys/devices/system/cpu/cpu*/cpufreq/energy_performance_preference; do
        [ -w "$f" ] && echo balance_power > "$f" || true
      done
      echo "threadripper-power-cap: boost=$(${pkgs.coreutils}/bin/cat /sys/devices/system/cpu/cpufreq/boost 2>/dev/null || echo n/a) driver=$(${pkgs.coreutils}/bin/cat /sys/devices/system/cpu/cpu0/cpufreq/scaling_driver 2>/dev/null || echo n/a)"
    '';
  };
}
