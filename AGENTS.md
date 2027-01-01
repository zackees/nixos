# Working in this repo

This repo *is* the machine `nixos` — an AMD Ryzen 7 3700X workstation running
NixOS 26.05 with KDE Plasma 6 on Wayland. Changing a file here and applying it
changes a real computer someone uses. There is no staging environment.

The separate `dell-fsx3mn2` flake output manages the Dell VxRail server under
`hosts/dell-fsx3mn2/`; read that directory's README for server changes. Build
the server with `.#dell-fsx3mn2` and the desktop with `.#nixos`; activate each
output only on its intended machine. Desktop capture/sync scripts are not the
server deployment procedure.

Read [`README.md`](README.md) for the layout and [`RESTORE.md`](RESTORE.md) if
you are rebuilding the machine from nothing.

## Rules

**Never commit a credential.** No password hashes, no tokens, no keys, no
Wi-Fi PSKs. This is not a style preference: an earlier version of this repo
committed `/etc/shadow` hashes, and removing them required deleting the
GitHub repository outright, because a force-push leaves the objects
retrievable by SHA. `scripts/sync.sh` scans for credentials and aborts the
push; do not weaken its `PATTERN` to get a commit through. If you genuinely
need a secret in the config, use `sops-nix` or `agenix` — never a plain
`.nix` file.

**`/etc/nixos` is not used at all any more.** Since the flake migration
`nixos-rebuild --flake` builds from this checkout, and nothing writes
`/etc/nixos`. Edit `system/` here; it is the only copy. (`/etc/nixos` is
still its own local git repo from before this one existed, now purely
vestigial — ignore it, and do not "resync" it.)

**`/home/niteris/dev/nixos` is the ONLY canonical checkout for `.#nixos`.**
Never clone a second copy (e.g. `~/dev/zackees/nixos`) and switch from it —
on 2026-12-27 a switch from a 14-day-old secondary clone silently downgraded
the workstation, killed Session 2, and dropped `kitty-resurrect` token
capture (`zackees/nixos#102`). `system/downgrade-guard.nix` wraps
`nixos-rebuild` to refuse non-canonical or older-commit `switch`/`boot`/`test`
runs against `#nixos` (`--rollback` always works; intentional overrides use
`sudo -A env NIXOS_ALLOW_DOWNGRADE=1 nixos-rebuild ...`).

**A new `.nix` file is invisible until `git add`.** Flakes only see files
git tracks, so an uncommitted addition fails with an error that reads as if
the file does not exist. Modifying an already-tracked file is fine.

**A request to make a change authorizes applying, committing, and pushing it.**
Complete those steps automatically without asking for separate approval.
For system changes, verify with `nixos-rebuild build --flake .#nixos` before
activating with `sudo -A nixos-rebuild switch --flake .#nixos`. Honor an explicit
request for diagnosis only, a draft, or no activation or push.

**Host CLI updates.** Install or upgrade Soldr only with
`"$HOME/.venv/bin/pip" install --upgrade soldr`. Never install or upgrade
Soldr through uv tools. Do not run blanket `uv tool upgrade` commands on
this host. Only upgrade another uv-managed tool when explicitly requested.

**Python runs through `uv`, always.** A script this repo ships declares its
dependencies inline (PEP 723 `# /// script` block) and is launched with
`uv run --python-preference only-managed --script`, with `pkgs.uv` in the
wrapper's `runtimeInputs` -- not `pkgs.python3.withPackages`. This is the
user's standing preference, and `only-managed` keeps it on uv's CPython for
the same garbage-collection reason as the `~/.venv` trap below.
`system/tasks.nix` is the reference shape. (`calendar.nix` predates this and
still uses nixpkgs python.)

**Ask whether a new GUI application belongs on the dock.** Installing one
and pinning it are separate decisions, and both mistakes have been made here:
kdenlive and handbrake went in and sat unpinned until someone noticed they
were missing, while podman-desktop was pinned without anyone being asked.
The panel is declared in
`system/configuration.nix` and replaced wholesale, so a pin is a deliberate
edit to that list, never a side effect of adding a package. Ask, and do not
assume either way. If the answer is yes, the pin, the panel apply and the
plasmashell restart all go together -- see the panel traps below.

**Commit `home/kde/dock-pins.txt` before any panel rebuild.** The panel's
task-manager pins are built from the committed copy, so a pin changed live
and captured but left uncommitted is reverted by the next unrelated panel
apply. That is how the Hermes pin flipped back to `pyweb-view.hermes` on
2026-10-26.

**Do not restore KDE files while Plasma is running.** `plasmashell` holds its
own copy in memory and rewrites them on exit, so the restore silently does
nothing. `scripts/03-apply-home.sh` detects this and skips rather than
pretending; that behaviour is deliberate, not a bug to fix.

## Verifying a change to `system/`

Always, before committing:

    nixos-rebuild build --flake .#nixos
    echo "exit=$?"

**Check that exit code, and do not pipe the command into `tail`, `head` or
`grep` to shorten the output.** The pipeline's status is the last command's,
so a failed build reports success. Redirect to a file and read it instead:

    nixos-rebuild build --flake .#nixos \
      > /tmp/build.log 2>&1; echo "exit=$?"; tail -20 /tmp/build.log

A successful build ends with `Done. The new configuration is /nix/store/...`
and writes a `./result` symlink (gitignored). Building does not activate
anything, so it is safe to run at any time.

**A build does not catch an `mkForce` that throws away someone else's
definition** -- that is how ext4 left the initrd and the machine stopped
booting. `scripts/mkforce-lint.sh` (also `nix flake check`, and `sync.sh`
whenever Nix files are being pushed; ~30 s of evaluation) lists every
`mkForce`/`mkOverride < 100` in this repo that discards another module's
definition, naming the file and the value lost. If the discard is the point,
end that line with `# mkforce-ok: <why>`; do not add the marker just to get
a push through.

**Boot-test before any reboot that follows a change to `boot.*`, the kernel,
`fileSystems` or `hardware-configuration.nix`:**

    scripts/verify-boot.sh            # boots ./result; exit 0 = PASS

A build and a `switch` both succeed with an initrd that cannot mount `/`,
because the running kernel already has every driver loaded -- that is how
two weeks of generations (2026-10-30..11-15) ended up unbootable. The script
boots the toplevel's own kernel, initrd and kernel-params in QEMU/KVM against
the real disk, attached read-only under a throwaway overlay, and passes at
`multi-user.target` (~40-60 s; `--skip-fsck` saves ~15-45 s). It asks for
one `sudo -A` to open the disk; qemu itself runs as you. A FAIL prints the
console lines that decided it; do not reboot on one. The system also falls
back on its own now (see "Try a new generation once" in
`system/configuration.nix`), but that costs a failed boot, a 30 s wait and
the newest generation; the VM costs a minute.

## Making a change stick

    scripts/sync.sh -m "short description"

Captures live state into the repo, scans for credentials, shows the diff,
commits and pushes. `--dry-run` stops after the diff; `-y` skips the prompt.
It refuses to run on a dirty tree, because capture overwrites tracked files
wholesale — commit or stash first.

Use `scripts/capture.sh` alone if you need to review or amend before
committing.

**Complete requested changes with a clean tree.** Apply the verified changes,
commit the implementation so the tree is clean, then run
`scripts/sync.sh -y -m "short description"` to capture live state, scan for
credentials, commit any captured changes, and push automatically. If capture
finds no changes, the script exits without pushing; run `git push origin HEAD`
to publish the implementation commit in that case. Scan the implementation
for credentials before committing it too. Do not stop at activation or leave
edits uncommitted because syncing looked like a separate task. Activation,
capture, commits, and push are all part of the requested work; none requires
another approval.

## Traps specific to this repo

**`plasma-manager` replaces panels wholesale.** The widget list in
`system/configuration.nix` is the *entire* Plasma panel. Anything you omit
disappears at next login — you cannot add one widget by adding one entry
somewhere else.

**A pinned launcher whose icon will not resolve renders as blank space, not
as an error.** Add an app, pin it, and the dock comes back with the right
number of slots and nothing drawn in the new ones -- which reads exactly like
"the launcher never got added". It did get added. The config is correct at
every layer worth checking, including plasmashell's own view of it:

    qdbus org.kde.plasmashell /PlasmaShell org.kde.PlasmaShell.evaluateScript '
      var w = panels()[0].widgets("org.kde.plasma.icontasks")[0];
      w.currentConfigGroup = ["General"]; print(w.readConfig("launchers"));'

The failure is Qt caching negative icon lookups for the life of the process.
`kbuildsycoca6` does NOT fix this -- that rebuilds the *service* cache, a
different thing, and was tried first. Restart the process instead:

    systemctl --user restart plasma-plasmashell.service

**Treat that restart as the last step of every panel apply, not as a fix for
a broken one.** The first time this appeared it looked like a consequence of
installing packages after plasmashell had started. It is not: it came back on
the very next panel rebuild, one that only reordered launchers and installed
nothing at all. Rebuilding the panel is itself what leaves the icons
unresolved, so the script below and this restart go together every time.

Recognise it by the collateral damage: already-working launchers degrade too
(Dolphin and System Settings fall back to a generic page icon), so a dock
that looks half-broken is this, not a panel that failed to apply.

Screenshot only once the shell is actually back. Capture too early and the
frame is solid black, or catches the panel mid-relayout with the icons in the
wrong place -- both look like real failures and are not.

**Panel changes apply at login, not at `nixos-rebuild switch`.**
plasma-manager only regenerates
`~/.local/share/plasma-manager/scripts/2_desktop_script_panels.sh` and leaves
an autostart entry to run it. Run that script directly to apply now. It is
gated on a hash of the generated JS kept in `last_run_desktop_script_panels`
and no-ops when the layout is unchanged; `rm` that file to force it. It works
on a live session because it drives plasmashell's own `evaluateScript` --
which is the opposite of restoring KDE files underneath a running
plasmashell, and is why that one is safe and the other is not.

**Verify the dock with a screenshot, not with grep.** Three monitors: the
2560x1440 primary is Plasma's screen 0 at 1423,99, with a 1422x800 and a
1313x738 monitor stacked to its left (as of 2026-11-17). The capture is 2x, so
it comes out 7966x3078 and the 44px dock runs along the bottom of screen 0,
starting at pixel 2846,2990. Earlier crops (`+2926+2792` on an 8046x3292
capture, `+5120+3630` on a 10240x4526 one) came from previous layouts and
now land on the wrong place, so if the monitors move, re-derive the offset from
the `screenGeometry` script under the panel `screen` trap below rather than
trusting these numbers. Widen the crop as launchers are added -- it is
currently eighteen:

    spectacle -f -b -n -o /tmp/full.png
    magick /tmp/full.png -crop 2400x88+2846+2990 +repage -resize 150% /tmp/dock.png

`grep launchers= plasma-org.kde.plasma.desktop-appletsrc` reported all nine
entries present while the dock was drawing four. Only the picture was right.

**A panel rebuild wipes the desktop MOUSE BINDINGS too.** Same file: the
back/forward-button desktop stepping lives in `[ActionPlugins][0]` of
`appletsrc`, written by `3_desktop_script_desktop_step_buttons.sh`. After
running the panel script by hand, run that one too, then restart
plasmashell -- it is `runAlways`, so no `last_run` file to remove. Pinning
Slack silently lost the bindings once.

**A panel rebuild wipes the DESKTOP too.** The generated
`2_desktop_script_panels.sh` opens by deleting
`plasma-org.kde.plasma.desktop-appletsrc` outright (upstream's guard against
that file growing without bound), and that file holds the desktop
containments as well as the panels. So anything placed on the desktop by hand
-- a launcher icon, a widget -- disappears at the next panel apply, with no
backup and nothing in the output to say so. It has already cost one icon here.
Declare desktop widgets in `programs.plasma.desktop.widgets` instead; that
list is wholesale like `panels` is, and it re-adds them after every rebuild.

Files in `~/Desktop` are unaffected -- this only eats *widgets*.

**What a GUI edit survives, and what it does not.** When someone says "my
Plasma settings don't stick", check this split before you go looking for a
culprit:

- *Virtual desktops* (add, remove, rename, reorder) survive everything.
  KWin writes `kwinrc [Desktops]` at the moment of the edit, not on exit, so
  a KWin crash loses nothing. plasma-manager's activation (`write_config`, no
  `resetFiles`, not immutable) touches only `kwinrc [Windows]`. Checked on
  2026-10-24: a scratch desktop made over D-Bus was on disk at once, and
  survived a re-run of the activation's `plasma-config` script. Keep
  `kwin.virtualDesktops` unset, or this stops being true.
- *Anything stored in `plasma-org.kde.plasma.desktop-appletsrc`* is reverted
  at the next panel rebuild: the quicklaunch dock, the Dev/Media launcher
  groups, icon widgets, a launcher's icon, desktop widgets. Right-click
  task-manager pins are the one exception, because `capture.sh` copies them
  into `home/kde/dock-pins.txt`. A rebuild happens whenever the generated
  panel JS changes, so it is a later, unrelated panel edit that reverts the
  GUI change, which makes it hard to connect the two. To keep one of these
  edits, put it in `system/configuration.nix`.
- *Which window was on which desktop* is not saved anywhere. Wayland has no
  session restore, so after a KWin crash every window comes back on whatever
  desktop it lands on. That is not a config problem.

**plasma-manager's panel `opacity` option does nothing on Plasma 6.6.6.** It
emits `panel.opacity = "..."` and plasmashell ignores it: the getter keeps
saying `adaptive`, no `panelOpacity` is written, and setting it by hand on a
live panel changes nothing either -- while `panel.hiding` in the same script
works, so the bridge itself is fine. The setting is real
(`[PlasmaViews][Panel <id>] panelOpacity` in `plasmashellrc`, 0 adaptive /
1 opaque / 2 translucent), it just has to be written directly, and the id is
regenerated on every panel rebuild -- see the `panel-opacity` startup script
in `system/configuration.nix` for the shape that survives that.

**A panel with no `screen` set moves house on its own.** Both panels in
`system/configuration.nix` now carry `screen = 0`, and that is load-bearing:
an unset screen is an unspecified one, not "the primary". plasma-manager
emits no `lastScreen` and plasmashell places the panel wherever it likes, so
every panel rebuild re-rolls it. Adding one launcher to the dock was enough
to move BOTH panels off the primary 4K onto the small top-left monitor.

The index is Plasma's own numbering, not a connector name, so System Settings
rearranging the monitors can renumber it. Read the current mapping back with:

    qdbus org.kde.plasmashell /PlasmaShell org.kde.PlasmaShell.evaluateScript '
      for (var i = 0; i < screenCount; i++) {
        var g = screenGeometry(i); print(i + ": " + g.x + "," + g.y); }
      var p = panels();
      for (var j = 0; j < p.length; j++) print(j + " -> " + p[j].screen);'

**A `shortcuts.kwin` change is not live until KWin restarts, and do not try
to hurry it.** plasma-manager writes `kglobalshortcutsrc` at activation, but
on this Wayland session the global-shortcut daemon lives *inside*
`kwin_wayland` (libKGlobalAccelD is loaded into it), and it holds the old
bindings in memory. `systemctl --user restart plasma-kglobalaccel.service`
does nothing useful -- the unit goes inactive and KWin keeps answering -- and
poking `org.kde.kglobalaccel` over D-Bus to force a reload is what crashed
KWin on 2026-09-03: `dbus: type invalid 0 not a basic type`, SIGABRT in
`operator>>(QDBusArgument, QSet<QKeySequence>)`, the whole compositor down
for a second. KWin's crash-restart happened to reread the file, which is the
only reason the new keys then worked. Read the live state with

    qdbus --literal org.kde.kglobalaccel /component/kwin \
      org.kde.kglobalaccel.Component.allShortcutInfos

and if it disagrees with the file, tell the user the keys land at next
login (or a deliberate KWin restart) and leave it there.

**"GPU Recovery Action: Reboot" does not mean you have to reboot.** A CUDA
fault can wedge the driver so that every new process gets `failed to
initialize CUDA: unknown error` while `nvidia-smi` keeps working perfectly --
nvidia-smi uses NVML, not CUDA, so it is not the test. The kernel log names
the real event:

    NVRM: Xid 31 ... MMU Fault: ENGINE CE2_PBDMA0 ...
    NVRM: nvGpuOpsReportFatalError: uvm encountered global fatal error 0x60,
          requiring os reboot to recover.
    NVRM: Xid 154, GPU recovery action changed from None to Node Reboot Required

Both the driver message and `nvidia-smi -q | grep "GPU Recovery Action"` ask
for a reboot. On this machine they were wrong: the fatal state lived in
`nvidia_uvm`'s software state, and reloading that one module cleared it with
no reboot and without disturbing the display --

    sudo modprobe -r nvidia_uvm && sudo modprobe nvidia_uvm

`nvidia_uvm` can come out while `nvidia_drm` and `nvidia_modeset` stay
loaded, because nothing but CUDA holds it: check `lsmod | grep nvidia_uvm`
shows refcount 0 first. Verified end to end -- voxtype went from CPU
fallback back to `whisper_backend_init_gpu: using CUDA0 backend` and a 0.19s
transcription. Note that `nvidia-smi` STILL reported "Reboot" afterwards
with CUDA demonstrably working, so that flag is sticky and is not evidence
either way. Try the module reload before taking the machine down.

What put the GPU in that state is worth knowing too: an idle S3 suspend and
immediate resume, the same round trip the powerdevil block in
`system/configuration.nix` now exists to prevent. The GL context loss it
causes is the *visible* half (blank kitty, plasmashell respawn); this UVM
fault is the quieter half, and it only shows up the next time something asks
for CUDA. If both appear on the same evening, suspect one cause.

This now heals itself for voxtype: `voxtype-heal.service` runs when voxtype
fails, reloads `nvidia_uvm` through the root `nvidia-uvm-reload.service`
(polkit lets this user start that one unit without a password, and it
refuses while anything holds the module), and posts a notification
otherwise. A "voxtype failed" notification is the signal; read
`journalctl --user -u voxtype-heal`.

**PipeWire's "acquired realtime priority" log line proves nothing.** Audio
dropping out under load meant PipeWire had lost real-time scheduling, for two
separate reasons, both now fixed in `system/configuration.nix` next to
`security.rtkit`. rtkit's canary watchdog demoted every RT thread under a
saturated build and nothing re-requested it. And a PipeWire *restart* routes
its request to xdg-desktop-portal, which rejects host processes, while
module-rt never reads the reply. Judge it by the thread, not the log:
`ps -L -o cls,rtprio,comm -p $(pgrep -x pipewire)` should show `data-loop.0`
as RR/FF. Note too that the NVMe runs the `none` I/O scheduler, so any
`IOWeight` (bosn.slice, hermes-gateway) is inert; only CPUWeight takes effect.

**An app launched by an agent runs at nice 19, and so does everything it
opens.** Agent sessions run at nice 19 -- `desktop-priority-guard` renices
every process under a `clud`/`claude`/`codex` to 19, because the harness
stopped doing it itself and by 2026-11-19 every session ran at 0, leaving
Zoom waiting on CPU a fifth of the time (read `cpu.pressure` in its
app-Zoom@ cgroup to check). Nice is inherited, and
`DefaultLimitNICE=0` stops anything in the session lowering it again -- so a
browser an agent opened, and a Zoom meeting clicked in that browser, ran the
whole call at 19 with its video threads losing to every build (2026-11-02).
A `systemd-run --scope` does not help: a scope keeps the caller's nice and
cgroup. Launch GUI apps as a transient *service* (`systemd-run --user
--unit=app-<name>@$$.service`), which the user manager starts fresh; the
zoom wrapper and `kitty-open-url` do this. CPU contention lives at three
levels and each needs its own answer: nice inside a cgroup, `CPUWeight`
between sibling cgroups, and `system.slice` (Docker containers, nix-daemon)
against `user.slice` at the top -- containers default to `bosn.slice`
(`CPUWeight=idle`) and nix-daemon is idle-scheduled for that reason. Low
nice and low weight were not enough on their own: with ~150 runnable build
threads every one still gets a slice on each CPU before a click is served,
so Zoom's Start button stopped responding. `desktop-priority-guard`
(`system/priority-guard/`) therefore puts build tools (by process name, any
user) and the user's nice >= 10 work into SCHED_BATCH at nice 19 every 3 s
(not SCHED_IDLE since 2026-11-22: an idle-class compiler can get no CPU for
seconds, which zccache's stall watchdog in soldr 0.9.45 read as a hang and
SIGKILLed; a batch thread always gets some CPU), and renices
Zoom to -10, logging a WARNING when a Zoom outside app-Zoom@ needed it --
a warning means a new launch path got past the wrapper. A build daemon it does not know runs
at normal priority: add its process name to `BUILD_TOOLS`.

Two cgroup facts undo all of that if forgotten. A `CPUWeight` on an
`app-<name>@` *service* ranks it only against siblings inside the
per-app `app-app\x2d<name>.slice` systemd creates for template instances,
so give the weight to that slice (`systemd.user.slices`), as Zoom's now
is. And SCHED_IDLE on every task in a cgroup leaves the cgroup itself at
full weight; only `cpu.idle=1` makes the group yield, which is why the
guard sets it on each agent's `kitty-*.scope`. Measure Zoom with
`/proc/<tid>/schedstat` (run vs wait ns), not with `ps` nice values: on
2026-11-19 every nice value was right and the render thread still waited
for a CPU 40% of the time.

**Zoom's sandbox hides the GPU's config files, and it fails silently.**
nixpkgs runs Zoom in a bwrap FHS sandbox whose `/etc` is a tmpfs: no
`/etc/egl` (NVIDIA EGL then has no Wayland platform and glvnd falls back to
llvmpipe, software rendering) and no `/etc/OpenCL/vendors` (blur,
backgrounds and denoise run on the CPU). The zoom wrapper points
`__EGL_EXTERNAL_PLATFORM_CONFIG_DIRS` and `OCL_ICD_VENDORS` at
`/run/opengl-driver`, which the sandbox does see. Native Wayland on NVIDIA
then rendered the camera self-view black while the capture was fine, so the
wrapper also forces `xwayland=true` (desktop GL via GLX, still the GPU).
Test a change inside the sandbox itself: copy Zoom's bwrap script and swap
its `container-init "$@"` for `eglinfo -B -p wayland` or `clinfo -l`. There
is no NVENC to enable -- Zoom's Linux client encodes in software with its
own codec. Zoom rewrites `zoomus.conf` on exit, so a setting that must hold
is set by the wrapper before each start, not edited once.

**kitty's windows come back after a crash -- `system/kitty-resurrect/`.**
kitty saves each OS window as a session every 5 s (loaded from
`home/kitty/tab_bar.py`), a KWin script reports each kitty window's screen,
desktop, geometry and tile, and the `kitty-resurrect` user service restores
the newest state whose kitty process is dead when KWin (re)starts. Run
`kitty-resurrect` to trigger one by hand. Three traps found while building it:
kitty's `/tmp` and an agent's sandboxed scratchpad are not the same
directory, so debug output from code running *inside* kitty has to go
somewhere like `~/.local/state`. `cmd_at_shell_startup` in kitty's
serialized sessions is sometimes a string and sometimes an argv list. And
`Tile.manage()` silently does nothing for a window on a desktop the screen
is not showing, which is why the script defers tiling to the first visit. And
anything our code does inside kitty runs on its MAIN thread, the one that
draws every terminal: one blocking call there is a freeze in every window
(2026-10-25: a per-pane `/proc` scan, 1.3 s every 5 s under a build; image
paste ran wl-paste and magick there for seconds). So kitty-side code never
touches the disk, `/proc` or a subprocess: it asks `kitty-worker`
(`system/kitty-worker/`, a uv-run user service) over a datagram socket and
uses the reply on a later tick -- `client.offline()` answers kitty's own
`/proc` lookups from that reply. `kitty-worker.nix` lists every kitty-side
module and its build runs `check_kitty_side.py` over them, failing on any
blocking call not marked `# io-ok: <why>`; add new kitty-side modules to that
list. Measure the main thread with
`py-spy record --nonblocking --pid <kitty>`. No sudo needed:
`system/ptrace.nix` sets ptrace_scope 0 and installs a py-spy new enough
for kitty's Python 3.14. To load a changed
`kitty_snapshot.py` into a running kitty, `touch` the dotfiles
`tab_bar.py` and send kitty SIGUSR1: kitty skips re-importing an unchanged
`tab_bar.py`, so a bare SIGUSR1 leaves the old timers running.
After changing any of this Python, run `scripts/pyrighter-kitty.sh` (0 errors).
It cannot see cost: running-process's health probe was correctly typed and ran
128 hashing threads inside kitty every 2 s (2027-01-01), which stalled the main
thread for up to 0.2 s at a time. So after changing what kitty loads, also check
that `ps -L -o pcpu,comm -p <kitty>` shows no busy thread you did not expect.

**`placement-<pid>.json` is where a terminal belongs, not where it was seen.**
On 2026-12-31 one boot placed none of its 16 restored terminals; they piled up
on one desktop, the pile was recorded, and every later boot restored the pile.
So `pl.reconcile()` changes a window's place only when the user moved it or it
already sits there. Anything else (lost claim, missing monitor, hotplug) is
*held*: the record stands and the service keeps sending the window home
(`held_windows` in `kitty-resurrect status`). `journal.json` carries a restore
across a shutdown that interrupts it. To put open terminals back where a saved
session had them: `kitty-resurrect arrange
~/.local/state/kitty-resurrect/retired/kitty-<pid>.json`. Two causes worth
remembering. KWin's `loadScript` returns the script *count* as the id, so after
any unload `/Scripting/Script<id>.run()` can start a different script while
`isScriptLoaded` says yes about yours: call `/Scripting start()` and have the
script report in. And a connector name is not a monitor (the GPU swap made
HDMI-A-1 into DP-4), nor is the EDID (both side monitors send the same one):
`pl.match_output()` uses EDID, position and size together. A test rig that
starts kitty with `--single-instance` needs its own `--instance-group`: the
socket is keyed by user only, and a nested session opens its windows in the
user's real kitty.

**Every Plasma widget goes through `system/plasmoid.nix`.** QML is parsed
only when plasmashell instantiates it -- for a popup, the first time it is
opened -- so broken QML builds, switches and restarts cleanly and fails in
front of the user. `mkPlasmoid` runs qmllint against the real Qt, Kirigami
and Plasma types and fails the build instead; it caught "Type SidePopup
unavailable" (a `Connections` placed as a `PlasmaCore.Dialog` child, whose
default property only takes an Item). Do not build a plasmoid with a bare
`runCommand`/`cp`, and do not silence a lint category other than
`unqualified` to get one through.

**Boatswain's buttons are a JSON file, not a GUI-only setting.** The Stream
Deck's whole configuration is `~/.local/share/<serial>.json`, editable by hand.
Boatswain rewrites it on save and on quit, so it must be stopped first --
the same trap as plasmashell and `appletsrc`. Do not try to automate its GTK
UI with `ydotool`; that was attempted and is a dead end on this multi-monitor
fractional-scaling setup.

Stopping it is fiddlier than it looks: `pkill -x boatswain` matches nothing
(the wrapper makes the process name `.boatswain-wrap`), `pkill -f
boatswain-wrapped` kills your own shell, and a second launch of a
single-instance GApplication silently hands off and exits.

The file format, the desktop-id rules that make a button bind or silently not,
and the upstream sources that define them are in
[`.claude/skills/streamdeck/SKILL.md`](.claude/skills/streamdeck/SKILL.md).
Add to that skill whenever you learn something there worth not rediscovering.

**`plasma-manager` is pinned to `trunk`, not a release.** Its tarball
`sha256` in the `let` block keeps builds reproducible, but bumping it can
bring API changes. Bump `url` and `sha256` together.

**`home/kde/` is captured, not generated.** Those files have no declarative
source; KDE rewrites them at runtime. They go stale whenever a setting
changes in System Settings. `scripts/capture.sh` is the only thing that
refreshes them.

**`scripts/capture.sh` contains a heredoc.** If you edit it by piping a
heredoc from your shell, pick a delimiter it does not already use. A
collision terminates your heredoc early and leaks the rest into the shell,
where redirects like `> system/configuration.nix` still execute and truncate
real files. This has happened; it cost a restore from the last commit.

**`hardware-configuration.nix` is committed with real UUIDs**, and
`scripts/01-partition.sh` recreates those UUIDs, so the two match without
regeneration. Do not regenerate it on a whim. Installing onto different
hardware needs `scripts/02-install.sh --regen-hardware`.

**`boot.initrd.availableKernelModules` is `lib.mkForce`d, so it is the
whole stage-1 driver list.** It exists to keep a dying USB disk's probe out
of the initrd, but mkForce *replaces* NixOS's generated list rather than
adding to it, and the first version silently dropped `ext4`. Nothing
noticed for two weeks: the build passes, `switch` passes (the running kernel
already has ext4 loaded), and only the next boot fails -- fsck succeeds,
`/sysroot` will not mount, emergency shell, and *no journal*, because the
journal is on the disk that did not mount. Rolling back did not help, since
every generation of those two weeks shared the one initrd. That wedged the
machine 2026-11-13 to 11-16. An assertion beside the list now fails the
build if any stage-1 filesystem's driver is missing; if you add a module
the initrd needs (a new root fs, LUKS, a RAID or HBA driver), it has to be
named in that list too. To check an initrd by hand, its compressed
archive follows an uncompressed microcode cpio, so plain `cpio -t` only
shows `AuthenticAMD.bin`: skip to the zstd magic (`28 b5 2f fd`) first.

**A rescue run as root leaves root-owned files in `$HOME`.** The 2026-11-16
repair committed from a root shell and ran the Hermes gateway as root, which
left `.git/index` and refs here, and every `gateway.lock` under
`~/dev/hermes`, owned by root. Hermes then crash-looped on
`foreign_stale_lock`, and the next commit here would have failed. After any
recovery done as root, run `find ~ -xdev -user root -newermt <date>` and
`chown` what turns up.

**`docs/hardware.md` is generated** by `scripts/gen-hardware-doc.sh`. Edit
that script, not the output. It deliberately carries no timestamp, so the
file only changes when the hardware does.

**NixOS calls the system bashrc `/etc/bashrc`, and kitty looks for
`/etc/bash.bashrc`.** kitty injects its shell integration by starting `bash
--posix`, which skips bash's compiled-in `SYS_BASHRC`; it then sources a
system bashrc back by hand, but its list is Debian's `/etc/bash.bashrc` and
Void's `/etc/bash/bashrc`. Neither exists here, so nothing matched and a kitty
shell got *none* of NixOS's interactive setup -- no starship prompt, no
`environment.shellAliases`, no zoxide `cd`, no direnv, no completion. Just
`bash-5.3$`.

`home/bash/bashrc` sources `/etc/bashrc` explicitly to close this, and must
keep doing so. The symptom misreads badly in both directions: it looks like
starship or the aliases are broken system-wide, when in fact everything in
`configuration.nix` is correct and only kitty cannot see it. Konsole hides the
whole thing, because it runs a *login* shell and `/etc/profile` pulls
`/etc/bashrc` in -- so "works in Konsole, broken in kitty" is the signature.
Test a change to either file in a *newly opened* kitty window; the shells
already running kept whatever they started with.

**`pip` belongs to `~/.venv`, and that venv must not be built on
`pkgs.python3`.** nixpkgs' python ships PEP 668's `EXTERNALLY-MANAGED`, so
`pip install` refuses rather than writing to the immutable `/nix/store`. The
answer is the user venv that `systemd.user.services.user-python-venv` builds
and that `environment.sessionVariables.PATH` puts ahead of the system python
-- not `--break-system-packages`, which scatters packages into
`~/.local/lib/pythonX.Y/site-packages`, a directory on `sys.path` for *every*
interpreter here and silently orphaned the day nixpkgs moves 3.13 to 3.14.

Build it on the uv-managed CPython under `~/.local/share/uv/python`, never on
`pkgs.python3`. A venv records its interpreter's absolute path in
`pyvenv.cfg`; on the store python that path is a `/nix/store` entry which the
next `nix-collect-garbage` deletes, and the venv then dies with "no such file
or directory" for an interpreter that worked yesterday. Same reasoning sets
`PIPX_DEFAULT_PYTHON`: pipx builds each app its own venv, and those rot the
same way. The interpreter version is pinned once as `userPythonVersion` in
the `let` block because it appears in all three places.

**A binary wheel that installs fine can still fail to import.** numpy, pillow
and torch link against `libstdc++` and friends, which exist at no standard
path here; they resolve only because `programs.nix-ld.enable` is on. Without
it `pip install` reports success and the *import* is what breaks, so nix-ld
and the venv are one setting in two places. Test a change to either with an
actual `import`, not with a successful install.

**A Rust binary built here can link fine and still not find its libraries.**
Nix's ld wrapper writes a RUNPATH for each store `-L`, which is why C links
against a library just work. rustc does not go through it: it links with its
bundled rust-lld (`readelf -p .comment` says `Linker: LLD`), so a cargo build
against openssl produced a binary with no RUNPATH that failed to start, and
`ldd` reported `libssl.so.3 => not found` -- the failure bosn's wheel build
hit. The fix is the `-rpath` that `withDevLibraries` bakes into the system gcc
and clang wrappers, which reaches whatever linker the cc wrapper calls. Do not
"fix" it with a global `LD_LIBRARY_PATH`; the `devLibraryEnv` comment in
`system/configuration.nix` says why. Judge a built binary by
`readelf -d <bin> | grep RUNPATH`, not by whether the build succeeded.

**A package in `systemPackages` whose own test suite fails takes the whole
rebuild down.** `pipx` 1.8.0 on the 26.05 channel fails seven assertions in
`tests/test_package_specifier.py` -- `packaging` >= 24 normalises `black@ url`
to `black @ url` and the tests still expect the old spelling. That is
cosmetic and upstream, but it fails `system-path`, and the error names
`system-path` rather than the package, which reads like a config mistake. The
fix is a narrow `overridePythonAttrs` adding the one file to
`disabledTestPaths`; verify such an override with `nix-build` on the package
alone before rebuilding the system, because the feedback loop is far shorter.

**`uv` is declared in `scripts/03-apply-home.sh`, not in
`configuration.nix`, and that is deliberate.** The pinned nixpkgs' uv lags
while `clud` tracks PyPI, so the restore installs uv into the
*user nix profile* instead, from a fully-spelled nixpkgs-unstable URL.
Writing that as `nixpkgs#uv` would now resolve through the system flake
registry to this repo's *locked* nixpkgs and install the very version being
avoided — the same trap as below, sprung by a different mechanism. Adding `uv` to `environment.systemPackages` looks
like tidying an undeclared dependency and is not: it puts uv on PATH, which
satisfies that script's guard, so `nix profile add nixpkgs#uv` is skipped and
a restored machine silently ends up on the older channel uv. This has been
done once already. The guard now tests `~/.nix-profile/bin/uv` rather than
`command -v uv` so that a future PATH entry cannot defeat it again.

To update that uv, rerun the script's remove + add, or do the same by hand.
Never `nix profile upgrade uv`: upgrade re-resolves through the registry
and downgrades to the pinned uv (it took 0.12.5 to 0.11.21 on 2026-10-22).

`systemd.user.services.user-python-venv` needs no `systemPackages` entry
either -- `path = [ pkgs.uv ]` pulls the derivation in by store path. That is
also what makes the venv provision correctly at the very first login of a
restored machine, which happens after the reboot in RESTORE.md step 4 and
*before* `03-apply-home.sh` is run by hand in step 5.

**`nixpkgs#foo` means the *pinned* nixpkgs now, not unstable.** The flake
sets a system registry entry (`/etc/nix/registry.json`) mapping the bare
`nixpkgs` id to the revision in `flake.lock`, and points `NIX_PATH` at it.
That is the point — `nix shell nixpkgs#jq` and `<nixpkgs>` finally agree with
what the system was built from, which a channel could never guarantee. But it
silently changes what an ad-hoc `nix shell`/`nix run`/`nix profile add` gives
you, from whatever unstable served that minute to a fixed, older set. When
you genuinely want newer than the pin, spell the source out in full rather
than relying on the id; `scripts/03-apply-home.sh` does this for `uv`.

It also costs ~197 MiB per system generation, because the nixpkgs source has
to be in the closure for that to work. That is not new disk use so much as
moved: it used to sit in root's channel profile instead, outside any
generation and impossible to roll back with one.

## Hermes Agent

Hermes Agent -- the Telegram gateway and the local dashboard -- is declared in
`system/configuration.nix` as two `systemd.user.services`: `hermes-gateway`
and `hermes-dashboard`. The second bot (the `assistant` profile) has no unit
of its own: upstream multiplexes every profile through the one host gateway,
and a per-profile `gateway run` now exits 78 -- so a missing
`hermes-gateway-assistant` is correct, not a failure.

**Live `hermes-slim` checkout wiring (zackees/nixos#66, #81, #84).** Both user
units and the desktop launcher run directly from the live checkout at
`/home/niteris/dev/talos-hq/hermes-slim` (`.venv-desktop/bin/python`,
`PYTHONPATH=/home/niteris/dev/talos-hq/hermes-slim`, and
`apps/desktop/scripts/linux-source-launch.mjs`) so Desktop, Gateway, and
Dashboard always share one commit SHA:

- **Single desktop launcher:** `hermes-launcher.desktop` is the only Hermes
  `.desktop` entry in `/run/current-system/sw/share/applications/`.
  `hermesDesktop` is kept in `let` only to supply the 1024×1024 icon (exposed
  to Plasma via `hermesIcon`) and is deliberately omitted from
  `environment.systemPackages` so no stale Nix `sw/bin/hermes-desktop` or
  competing `com.nousresearch.hermes.desktop` exists.
- **Mutable user config (no `HERMES_MANAGED=nixos`):** Neither
  `hermes-gateway.service` nor `hermes-dashboard.service` exports
  `HERMES_MANAGED=nixos`, because that flag activates Hermes's full
  declarative-config write-lock (rejecting UI/API edits to `config.yaml`,
  `.env`, MCP servers, and plugins with HTTP 409) while
  `/home/niteris/dev/hermes/{config.yaml,.env}` stay user-owned and mutable.
  `talos-hq/hermes-slim#252` detects `/etc/systemd/user/hermes-gateway.service`
  natively as an external systemd owner unit without write-locking config.
- **`HERMES_HOME=/home/niteris/dev/hermes`:** Exported system-wide via
  `environment.sessionVariables` (as well as in both units and
  `hermes-launcher.desktop`), so interactive shells, CLI commands, and GUI apps
  all use `/home/niteris/dev/hermes` (and `profiles/assistant` for the second
  bot) rather than `~/.hermes`. State stays owned by `niteris` with
  `config.yaml`, `.env`, sessions, memories, skills, and cron untouched.
- **Dashboard & `go/hermes` proxy:** `hermes-dashboard.service` listens on
  `127.0.0.1:9119`, and `services.nginx.virtualHosts."go"` proxies `go/hermes`
  to `http://127.0.0.1:9119`.

**User units shadow system ones, silently.** NixOS writes these into
`/etc/systemd/user/`, but systemd searches `~/.config/systemd/user/` first --
and `hermes gateway install` had already written hand-made copies there. Those
win, so the NixOS unit looks like it did nothing. One-time migration, after the
first switch that includes this:

```bash
rm ~/.config/systemd/user/hermes-{gateway,dashboard}.service
systemctl --user daemon-reload
systemctl --user restart hermes-gateway hermes-dashboard
```

Then confirm it is the NixOS unit, not the old one:

```bash
systemctl --user show -p FragmentPath hermes-gateway   # expect /etc/systemd/user/...
```

**The drop-in directories shadow it too, and they are easy to miss.** The same
`hermes gateway install` also left
`~/.config/systemd/user/hermes-gateway.service.d/10-path.conf` and later
hand-written drop-ins (`20-openrouter.conf`,
`30-no-restart-on-already-serving.conf`,
`35-no-force-restart-on-already-serving.conf`, `90-hermes-slim.conf`). A
drop-in is applied *after* the unit, so stale drop-ins silently replaced the
declared PATH and inverted `hermes-slim`'s exit-75 restart contract (parking
`hermes-gateway.service` dead in `failed` state on reloads/restarts; see
zackees/nixos#81). Everything those drop-ins carried — `EnvironmentFile`,
`hermes-slim` `ExecStart`/`PYTHONPATH`,
`RestartForceExitStatus=75`, `SuccessExitStatus=75`,
`RestartPreventExitStatus=78`, `ExecStop` running `gateway.systemd_stop_mark`,
and `restartIfChanged = false` — is now declared in `system/configuration.nix`
for both `hermes-gateway` and `hermes-dashboard`. Do not add
`~/.config/systemd/user/hermes-*.service` units or
`~/.config/systemd/user/hermes-*.service.d/*.conf` drop-ins back; verify the
built closure (units, launcher, `HERMES_HOME`, `go/hermes` nginx proxy, and
live user-unit shadowing) with:

```bash
scripts/test-hermes-units.py --root ./result --check-live-dropins
```

The declared `path` list is the whole PATH, so when adding anything the agent
shells out to, add it there too.

**Updating Hermes:** The live gateway, dashboard, and desktop app run directly
from `/home/niteris/dev/talos-hq/hermes-slim`; restart the user units
explicitly (`systemctl --user restart hermes-gateway hermes-dashboard`) after
updating that checkout, since `restartIfChanged = false` keeps unrelated NixOS
rebuilds from interrupting live turns. To update the pinned Nix `hermesPkg`
CLI and icon fallback, bump `hermes-agent` in `flake.nix` and rebuild. Do not
run `hermes update` or `hermes gateway install`: they install competing nix
profile binaries or shadowing `~/.config/systemd/user/` units.

## sudo on this machine

One successful authentication unlocks sudo for every session, machine-wide,
for 15 minutes (`timestamp_type=global`). Interactive shells alias `sudo` to
`sudo -A`, which draws a graphical KDE dialog — so in a session with no
terminal, a `sudo` call may be waiting on a dialog the user has to see rather
than hanging. Drop the ticket with `sudo -k`.

**An agent can authenticate itself — use `sudo -A` explicitly.** The alias
only exists in interactive shells, so a tool-invoked shell gets plain `sudo`,
which needs a tty it does not have and fails with "a password is required".
Spelling out `-A` draws the same KDE dialog for the user to answer, and it
works from a non-interactive shell because the environment already carries
everything ksshaskpass needs:

    SUDO_ASKPASS=.../ksshaskpass    WAYLAND_DISPLAY=wayland-0
    DISPLAY=:0                      XDG_RUNTIME_DIR=/run/user/1000

Verified with `sudo -A id` → `uid=0(root)`. Wrap it in `timeout` — if nobody
is at the screen the dialog waits forever, and an un-timed call hangs the
whole tool invocation rather than failing. The 15-minute global ticket then
covers subsequent plain `sudo` calls, which is why an agent usually only
needs to trigger one dialog per burst of work.

Use sudo within the requested scope. The authorization above covers applying
requested changes; it does not authorize unrelated changes or writing to
`/etc/nixos`.

## Commits

Explain *why*, not what — the diff shows what. Note anything a future reader
would otherwise have to rediscover: a workaround, a pinned hash, a
counter-intuitive constraint. Existing history is the style reference.
