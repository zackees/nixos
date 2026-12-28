{ pkgs, ... }:
let
  # KDE has no per-reminder duration setting: its popups otherwise disappear
  # when a short event ends or remain indefinitely. Patch only the daemon we
  # launch, avoiding a rebuild of every application using its calendar library.
  calendarReminders = pkgs.kdePackages.akonadi-calendar.overrideAttrs (old: {
    patches = (old.patches or [ ]) ++ [ ./patches/calendar-reminder-hour.patch ];
  });
  python = pkgs.python3.withPackages (p: [
    p.google-auth p.requests p.icalendar p.dbus-python
  ]);
  pyrighterVersion = "0.3.0";
  pyrighter = pkgs.stdenvNoCC.mkDerivation {
    pname = "pyrighter";
    version = pyrighterVersion;
    src = pkgs.fetchurl {
      url = "https://github.com/forge-ci/pyrighter/releases/download/v${pyrighterVersion}/pyrighter-${pyrighterVersion}-py3-none-any.whl";
      hash = "sha256-jN44Jig39F416a+eWrfd5QE0G2mKrWvTnBud8fN7Sn8=";
    };
    nativeBuildInputs = [ pkgs.unzip pkgs.makeWrapper ];
    unpackPhase = ''
      unzip -q $src -d unpacked
    '';
    installPhase = ''
      mkdir -p $out/lib $out/bin
      cp -r unpacked/pyrighter $out/lib/pyrighter
      makeWrapper ${pkgs.nodejs}/bin/node $out/bin/pyrighter \
        --add-flags "$out/lib/pyrighter/index.js"
    '';
    meta.mainProgram = "pyrighter";
  };
  # The calendar scripts, copied to the store only once they pass Ruff,
  # pyrighter (see calendar-py/pyproject.toml) and their tests. A lint or
  # type error therefore fails `nixos-rebuild build` instead of shipping.
  calendarPy = pkgs.runCommand "calendar-py" {
    nativeBuildInputs = [
      (pkgs.python3.withPackages (p: [
        p.google-auth p.requests p.icalendar p.dbus-python p.types-requests
      ]))
      pkgs.ruff pyrighter
    ];
    TZDIR = "${pkgs.tzdata}/share/zoneinfo";
  } ''
    cp -r ${./calendar-py} src && chmod -R u+w src && cd src
    export HOME=$TMPDIR
    ruff check --no-cache .
    ruff format --check --no-cache .
    pyrighter
    python -m unittest -v
    rm -rf __pycache__ test_*.py
    cp -r . $out
  '';
  agenda = pkgs.writeShellApplication {
    name = "calendar-agenda";
    text = ''
      exec ${python}/bin/python ${calendarPy}/calendar_agenda.py
    '';
  };
  agendaApplet = import ./plasmoid.nix { inherit pkgs; } {
    name = "calendar-agenda";
    src = ./calendar-agenda;
    substitutions."@AGENDA@" = "${agenda}/bin/calendar-agenda";
  };
in {
  home-manager.users.niteris.home.file.".local/share/plasma/plasmoids/org.niteris.calendar-agenda".source = agendaApplet;
  environment.systemPackages = with pkgs.kdePackages; [
    korganizer akonadi-calendar akonadi-calendar-tools kdepim-runtime
  ];

  # KDE's Google resource requires interactive OAuth and cannot use the service
  # account already shared with our calendar. Feed its read-only iCal resource
  # instead. The key and account settings stay outside Git and the Nix store.
  systemd.user.services.calendar-sync = {
    description = "Google Calendar events and invitation notifications";
    wantedBy = [ "graphical-session.target" ];
    partOf = [ "graphical-session.target" ];
    after = [ "graphical-session.target" ];
    unitConfig.ConditionPathExists = "%h/.config/calendar-sync/config.json";
    serviceConfig = {
      ExecStart = "${python}/bin/python ${calendarPy}/calendar_sync.py";
      Restart = "on-failure";
      RestartSec = 30;
      UMask = "0077";
    };
    path = [ pkgs.kdePackages.akonadi-calendar-tools pkgs.systemd ];
  };

  # Use KDE's existing autostart unit so only one reminder daemon owns alarms.
  systemd.user.services."app-org.kde.kalendarac@autostart" = {
    description = "KOrganizer popup reminders";
    wantedBy = [ "graphical-session.target" ];
    partOf = [ "graphical-session.target" ];
    after = [ "graphical-session.target" ];
    serviceConfig.ExecStart = "${calendarReminders}/bin/kalendarac";
    serviceConfig.Restart = "on-failure";
    serviceConfig.RestartSec = 10;
  };

  home-manager.users.niteris.programs.plasma.configFile = {
    kalendaracrc.General.Autostart = true;
    # The notification widget is on our primary panel; put its popups in the
    # upper-right corner. Also applies to other app popups.
    plasmanotifyrc.Notifications.PopupPosition = "TopRight";
  };
}
