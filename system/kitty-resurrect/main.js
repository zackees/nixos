// Report where every kitty window is, and place the ones a restore creates.
// kitty itself cannot know its screen or desktop on Wayland; KWin can.
const NAME = "org.nixos.KittyResurrect";
const PATH = "/org/nixos/KittyResurrect";

// Every entry point (signal handler, D-Bus reply, top-level setup) runs
// through guard(): an exception escaping a script handler lands inside
// whatever KWin was doing when it emitted the signal -- on 2026-10-31 a
// TypeError here was followed 10 s later by a failed output configuration
// and dark screens. Log one warning per distinct reason and carry on.
const warned = new Set();
function guard(where, fn) {
    return function () {
        try {
            return fn.apply(this, arguments);
        } catch (e) {
            const reason = where + ": " + (e && e.message ? e.message : String(e));
            if (!warned.has(reason)) {
                warned.add(reason);
                console.warn("kitty-resurrect: " + reason);
            }
        }
    };
}

// KWin replaces its LogicalOutput objects whenever the outputs are
// reconfigured (monitor sleep, hotplug, a mode change), and a C++ call given
// one kept from before throws "Could not convert argument 0 ... to
// KWin::LogicalOutput*". So hold outputs by name and resolve them right
// before each call; null means the screen is gone and the call is skipped.
function outputByName(name) {
    if (!name) return null;
    return workspace.screens.find(s => s.name === name) || null;
}

function liveOutput(o) {
    return o && workspace.screens.includes(o) ? o : null;
}

function isKitty(w) {
    return w && w.normalWindow && !w.transient && String(w.resourceClass) === "kitty";
}

// Track focus before a newly restored window steals it so background placement
// under ActivationDesktopPolicy=BringToCurrentDesktop never leaves focus on an
// off-desktop window or pulls it back onto the active desktop (#104).
let activeId = workspace.activeWindow ? String(workspace.activeWindow.internalId) : "";
let previousActiveId = "";

// Declared before place() so QJSEngine emits zero use-before-declaration
// warnings on script load (#105).
const pendingTiles = new Map();

// Moves the user made, per window: the service lets only those change where a
// window belongs. Dragging to another screen always counts; dragging about on
// the same one does not, or pulling a pile of misplaced windows apart would
// make the pile permanent. Any other desktop or screen change counts unless this script just placed the window (the client acknowledges a
// configure later, so for a while after) or the monitors just changed, when
// KWin moves windows by itself.
const QUIET_MS = 3000;
const SETTLE_MS = 10000;
const gestures = {};
const quietUntil = {};
let screensChangedAt = 0;
let screensSignature = "";

function gesture(w, certain) {
    const id = String(w.internalId);
    if (!certain && Date.now() < (quietUntil[id] || 0)) return;
    gestures[id] = (gestures[id] || 0) + 1;
}

// Creation order of the windows mapped while this script runs. kitty numbers
// its OS windows in creation order too, which lets the service pair them
// exactly even when every title is the same. Windows that predate the
// script have no number and are paired by focus instead.
let added = 0;
const order = {};

// A window's KWin tile as positions from its desktop's root tile, e.g. [2]
// for the right-hand column. Only custom tiles (the Meta+T layout) count;
// a quick tile lives under a different root and its geometry covers it.
function tilePath(w) {
    const t = w.tile;
    const output = liveOutput(w.output);
    if (!t || !output || w.desktops.length !== 1) return null;
    const path = [];
    let node = t;
    while (node.parent) { path.unshift(node.positionInLayout); node = node.parent; }
    return node === workspace.rootTile(output, w.desktops[0]) ? path : null;
}

function tileAt(output, desktop, path) {
    if (!liveOutput(output)) return null;
    let node = workspace.rootTile(output, desktop);
    for (const i of path) {
        node = node && node.tiles[i];
    }
    return node || null;
}

function describe(w) {
    const g = w.frameGeometry;
    return {
        id: String(w.internalId), pid: w.pid, caption: w.caption,
        output: w.output ? w.output.name : "",
        desktops: w.desktops.map(d => d.id),
        desktopNames: w.desktops.map(d => String(d.name || "")),
        x: g.x, y: g.y, width: g.width, height: g.height,
        minimized: w.minimized, active: workspace.activeWindow === w,
        seq: order[String(w.internalId)] ?? -1,
        tile: tilePath(w),
        gestures: gestures[String(w.internalId)] || 0,
    };
}

// Only settled states: a drag reports once at the end, not per frame.
// `gone` is a window being removed, which may still be in the list.
function push(gone) {
    // A hotplug moves windows before screensChanged fires; the service has to
    // hear about the screens first to know those moves were nobody's choice.
    noteScreens();
    const live = workspace.windowList().filter(w => isKitty(w) && w !== gone);
    callDBus(NAME, PATH, NAME, "Update", JSON.stringify(live.map(describe)));
}

function hasPlacement(p) {
    if (!p) return false;
    return Boolean(
        p.output ||
        (Array.isArray(p.desktops) && p.desktops.length) ||
        (Array.isArray(p.desktopNames) && p.desktopNames.length) ||
        p.desktopName ||
        p.createDesktopName
    );
}

function findDesktopByName(name) {
    const needle = String(name || "").trim().toLowerCase();
    if (!needle) return null;
    return workspace.desktops.find(d => String(d.name || "").trim().toLowerCase() === needle) || null;
}

function resolveDesktops(p) {
    if (Array.isArray(p.desktops) && p.desktops.length) {
        const byId = workspace.desktops.filter(d => p.desktops.includes(d.id));
        if (byId.length) return byId;
    }
    const wantedNames = [];
    if (Array.isArray(p.desktopNames)) wantedNames.push(...p.desktopNames);
    if (p.desktopName) wantedNames.push(p.desktopName);
    if (wantedNames.length) {
        const matched = [];
        for (const n of wantedNames) {
            const d = findDesktopByName(n);
            if (d && !matched.includes(d)) matched.push(d);
        }
        if (matched.length) return matched;
    }
    if (p.createDesktopName) {
        const existing = findDesktopByName(p.createDesktopName);
        if (existing) return [existing];
        if (typeof workspace.createDesktop === "function") {
            const created = workspace.createDesktop(workspace.desktops.length, String(p.createDesktopName));
            if (created) return [created];
            const after = findDesktopByName(p.createDesktopName);
            if (after) return [after];
        }
    }
    return [];
}

function restorePriorFocus(w, priorId) {
    if (workspace.activeWindow !== w) return;
    const prior = priorId ? workspace.windowList().find(x => String(x.internalId) === priorId) : null;
    const priorOutput = prior ? liveOutput(prior.output) : null;
    const visible = prior && prior !== w && !prior.minimized &&
        (prior.onAllDesktops || (priorOutput && prior.desktops.includes(workspace.currentDesktopForScreen(priorOutput)))) &&
        (!prior.activities || !prior.activities.length || prior.activities.includes(workspace.currentActivity));
    workspace.activeWindow = visible ? prior : null;
}

function place(w, p, priorFocusId) {
    quietUntil[String(w.internalId)] = Date.now() + QUIET_MS;
    const output = outputByName(p.output);
    const targetOutput = output || liveOutput(w.output);
    const desktops = resolveDesktops(p);
    const background = desktops.length > 0 && targetOutput &&
        !desktops.includes(workspace.currentDesktopForScreen(targetOutput));
    if (background || (output && w.output !== output)) {
        restorePriorFocus(w, priorFocusId);
    }
    if (output && w.output !== output) workspace.sendClientToScreen(w, output);
    if (desktops.length) w.desktops = desktops;
    // Only when the saved rectangle still lands on that screen; after a
    // monitor change KWin's own placement beats a window off in the void.
    if (output && typeof p.x === "number" && typeof p.y === "number" &&
        typeof p.width === "number" && typeof p.height === "number") {
        const s = output.geometry;
        // Hanging off an edge is fine, as long as enough of the title bar stays
        // on the screen to grab.
        const shown = Math.min(p.x + p.width, s.x + s.width) - Math.max(p.x, s.x);
        if (shown >= Math.min(100, p.width) && p.y >= s.y && p.y < s.y + s.height)
            w.frameGeometry = {x: p.x, y: p.y, width: p.width, height: p.height};
    }
    // Last: managing a tile sets the geometry itself. It only takes on the
    // desktop the screen is showing -- on any other one manage() silently
    // does nothing (verified on 6.7.4) -- so a window restored to a desktop
    // in the background is tiled the first time that desktop comes up.
    if (output && desktops.length === 1 && p.tile) {
        pendingTiles.set(w, {output: output.name, desktop: desktops[0], path: p.tile});
        applyPendingTiles();
    }
    if (p.minimized) w.minimized = true;
}

function applyPendingTiles() {
    for (const [w, t] of pendingTiles) {
        if (!workspace.windowList().includes(w)) { pendingTiles.delete(w); continue; }
        const output = outputByName(t.output);
        if (!output) { pendingTiles.delete(w); continue; }
        if (workspace.currentDesktopForScreen(output) !== t.desktop) continue;
        const tile = tileAt(output, t.desktop, t.path);
        if (tile) tile.manage(w);
        pendingTiles.delete(w);
    }
}
workspace.currentDesktopChanged.connect(guard("currentDesktopChanged", applyPendingTiles));

function watch(w) {
    w.interactiveMoveResizeFinished.connect(guard("moved", function () { push(); }));
    w.desktopsChanged.connect(guard("desktopsChanged", function () { gesture(w, false); push(); }));
    w.outputChanged.connect(guard("outputChanged", function () {
        noteScreens();
        if (w.move || Date.now() - screensChangedAt > SETTLE_MS) gesture(w, Boolean(w.move));
        push();
    }));
    for (const signal of [w.minimizedChanged, w.tileChanged])
        signal.connect(guard("window signal", function () { push(); }));
}

guard("startup", function () { workspace.windowList().filter(isKitty).forEach(watch); })();

// A restored window carries a unique tag as its title for its first moments
// (kitty_snapshot.py sets it from the pane's kitty_resurrect var). The tag,
// not launch order, says which saved place is this window's: order broke as
// soon as one launch was slow, and every later window took its neighbour's.
const TAG = "kitty-resurrect:";
const claimed = new Set();

function claim(w) {
    const tag = String(w.caption);
    if (!tag.startsWith(TAG) || claimed.has(tag)) return;
    claimed.add(tag);
    const id = String(w.internalId);
    quietUntil[id] = Date.now() + QUIET_MS;
    const priorFocus = activeId === id ? previousActiveId : activeId;
    callDBus(NAME, PATH, NAME, "Claim", id, tag, guard("Claim reply", function (placement) {
        const p = placement ? JSON.parse(placement) : null;
        // Minimized only by the second pass: a hidden kitty does not draw, and
        // KWin holds the move until it does.
        if (hasPlacement(p)) place(w, Object.assign({}, p, {minimized: false}), priorFocus);
        // kitty's first configure lands after this and resets the size and
        // position; the service's Delay is the only timer a KWin script has.
        callDBus(NAME, PATH, NAME, "Delay", 800, guard("Delay reply", function () {
            try {
                if (hasPlacement(p) && workspace.windowList().includes(w)) place(w, p, priorFocus);
            } finally {
                // Always release the service's wait, even if placing failed.
                callDBus(NAME, PATH, NAME, "Placed", tag);
            }
            push();
        }));
    }));
}

function watchCaption(w) {
    w.captionChanged.connect(guard("captionChanged", function () { claim(w); }));
    claim(w);
}

guard("startup", function () { workspace.windowList().filter(isKitty).forEach(watchCaption); })();

workspace.windowAdded.connect(guard("windowAdded", function (w) {
    if (!isKitty(w)) return;
    order[String(w.internalId)] = ++added;
    watch(w);
    watchCaption(w);
    push();
}));
workspace.windowRemoved.connect(guard("windowRemoved", function (w) {
    if (!isKitty(w)) return;
    push(w);
    for (const table of [order, gestures, quietUntil]) delete table[String(w.internalId)];
}));
workspace.windowActivated.connect(guard("windowActivated", function (w) {
    const id = w ? String(w.internalId) : "";
    if (id !== activeId) {
        previousActiveId = activeId;
        activeId = id;
    }
    if (isKitty(w)) push();
}));
guard("startup", push)();

// The service restores only while the outputs look healthy and settled
// (safeguards.outputs_unhealthy); this is what it judges them by.
function screensNow() {
    return JSON.stringify(workspace.screens.map(s => ({
        name: String(s.name),
        make: String(s.manufacturer || ""), model: String(s.model || ""), serial: String(s.serialNumber || ""),
        x: s.geometry.x, y: s.geometry.y, width: s.geometry.width, height: s.geometry.height,
    })));
}
function reportOutputs() {
    const now = screensNow();
    // The first report is this script starting, not a hotplug.
    if (screensSignature && now !== screensSignature) screensChangedAt = Date.now();
    screensSignature = now;
    callDBus(NAME, PATH, NAME, "Outputs", now);
}
function noteScreens() {
    if (screensNow() !== screensSignature) reportOutputs();
}
guard("startup", function () {
    if (workspace.screensChanged)
        workspace.screensChanged.connect(guard("screensChanged", reportOutputs));
    reportOutputs();
})();

// Nothing can call into a KWin script, so it asks: the service answers when it
// has windows to put back (a restore KWin missed, a monitor that returned), or
// with an empty list every few seconds. Being asked at all is also how the
// service knows this script runs, which KWin's isScriptLoaded does not say.
function pollOrders() {
    callDBus(NAME, PATH, NAME, "Orders", guard("Orders reply", function (reply) {
        try {
            for (const o of JSON.parse(reply || "[]")) {
                const w = workspace.windowList().find(x => String(x.internalId) === o.id);
                if (isKitty(w) && hasPlacement(o.place)) guard("order", place)(w, o.place, activeId);
            }
        } finally {
            pollOrders();
        }
    }));
}
guard("startup", pollOrders)();
