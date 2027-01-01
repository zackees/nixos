# Talos Bar is centered at the top and moves aside for Plasma's desktop controls.
# The cross-platform Python/Qt bar docks on the primary screen through
# layer-shell and starts automatically with the graphical session.
#
# Packaged by the talos-bar flake itself, not run through uv like the other
# Python here: it needs nixpkgs' PySide6/Qt and layer-shell-qt, and the PyPI
# PySide6 wheel does not load on NixOS.
{ pkgs, inputs, ... }:

let
  talos-bar = inputs.talos-bar.packages.${pkgs.stdenv.hostPlatform.system}.talos-bar;
  talos-searchd = inputs.talos-bar.packages.${pkgs.stdenv.hostPlatform.system}.talos-searchd;
  # Sticky obligations (talos-hq/talos-bar#64): one VTODO .ics per tax or
  # compliance deadline, in a git clone of the private zackees/obligations.
  # The bar's "Due" chip reads it; so does deadlines-notify below.
  deadlinesRepo = "/home/niteris/dev/obligations";
in
{
  environment.systemPackages = [ talos-bar ];

  # Started with the Plasma session; Wayland env comes from the session's
  # systemd import. Restart=always, not on-failure: on 2026-10-30 the bar
  # exited 0 fifteen seconds into login (cause unconfirmed; likely Qt quitting
  # once its layer-shell surface went away as the session settled), and
  # on-failure left the top edge empty all day. StartLimit still stops a tight crash loop.
  systemd.user.services.talos-bar = {
    description = "talos-bar desktop bar";
    wantedBy = [ "graphical-session.target" ];
    partOf = [ "graphical-session.target" ];
    after = [ "graphical-session.target" ];
    # Glue shells out like a desktop app would: tasks_cli runs git (with
    # gh's credential helper), the agenda opens KOrganizer via kioclient.
    path = [ "/run/current-system/sw" ];
    environment.TALOS_BAR_ALIGN = "center";
    # Default screen until one is picked from the bar's right-click menu
    # (saved in ~/.local/state/talos-bar/screen): the 4K, by connector name,
    # because Qt reports a side monitor as primary.
    environment.TALOS_BAR_SCREEN = "HDMI-A-1";
    environment.DEADLINES_REPO = deadlinesRepo;
    # Start with AI on a deadline: clud with its usual launch defaults. Arguments
    # after -- go to the agent, so the deadline's prompt opens an interactive session.
    environment.TALOS_BAR_AGENT_CMD = "clud --";
    serviceConfig = {
      ExecStart = "${talos-bar}/bin/talos-bar";
      Restart = "always";
      RestartSec = 3;
    };
  };

  # Meta+Space search (talos-bar docs/SEARCH.md): the daemon owns the hotkey
  # (XDG GlobalShortcuts portal through kernal-api), the app catalog and
  # launching; talos-bar draws the popup it asks for. Bound under the
  # `token_talos_search` kglobalaccel component, which KRunner no longer holds.
  systemd.user.services.talos-searchd = {
    description = "talos-bar search daemon (Meta+Space)";
    wantedBy = [ "graphical-session.target" ];
    partOf = [ "graphical-session.target" ];
    after = [ "graphical-session.target" ];
    # Launched apps inherit this PATH, as from any desktop launcher.
    path = [ "/run/current-system/sw" ];
    serviceConfig = {
      # go/ links open in a new Brave window, as the KRunner go-runner did.
      ExecStart = "${talos-searchd}/bin/talos-searchd --hotkey Meta+Space --browser chromium-cdp.desktop";
      Restart = "always";
      RestartSec = 3;
    };
  };
  # Deadline reminders run on their own timer, NOT inside the bar: the bar
  # exited silently on 2026-10-30 and left the top edge empty all day, and a
  # tax deadline cannot depend on it being up. `notify` is idempotent and
  # remembers what it already sent (~/.local/state/talos-deadlines), so a
  # 5-minute tick costs one directory read. Missed ticks are irrelevant: each
  # run recomputes every stage from the due dates.
  systemd.user.services.deadlines-notify = {
    description = "Desktop reminders for sticky obligations (talos-bar#64)";
    path = [ "/run/current-system/sw" ];
    environment.DEADLINES_REPO = deadlinesRepo;
    serviceConfig = {
      Type = "oneshot";
      ExecStart = "${talos-bar}/bin/talos-deadlines notify";
    };
  };
  systemd.user.timers.deadlines-notify = {
    wantedBy = [ "timers.target" ];
    timerConfig = {
      OnStartupSec = "1min";
      OnUnitActiveSec = "5min";
    };
  };

  # Pull and push the store, as tasks-sync does for ~/dev/tasks. Every edit
  # already committed locally; this only publishes it. git's https push
  # authenticates through gh's credential helper, found on the system PATH.
  systemd.user.services.deadlines-sync = {
    description = "Sync ~/dev/obligations with github.com/zackees/obligations";
    path = [ "/run/current-system/sw" ];
    environment.DEADLINES_REPO = deadlinesRepo;
    serviceConfig = {
      Type = "oneshot";
      ExecStart = "${talos-bar}/bin/talos-deadlines sync";
    };
  };
  systemd.user.timers.deadlines-sync = {
    wantedBy = [ "timers.target" ];
    timerConfig = {
      OnCalendar = "hourly";
      Persistent = true;
    };
  };

  # KDE keeps a binding it has stored over the trigger the portal requests, so
  # pin Meta+Space here too (lands at the next login, like every shortcut).
  home-manager.users.niteris.programs.plasma.shortcuts.token_talos_search."talos-search" = "Meta+Space";
}
