// Unit test for main.js against a mock KWin scripting API.
//   node --test system/kitty-resurrect/main.test.mjs
// The mock rejects any argument that is not one of the *current* outputs the
// way KWin's C++ bridge does ("Could not convert argument 0 ... to
// KWin::LogicalOutput*"). After an output reconfiguration KWin hands scripts
// new LogicalOutput objects, so a wrapper kept from before is no longer one.
// (Named .mjs so configuration.nix's `*.js` copy does not install it.)
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import vm from "node:vm";

const SRC = readFileSync(new URL("./main.js", import.meta.url), "utf8");

function signal() {
    const hs = [];
    const s = (...a) => hs.forEach(h => h(...a));
    s.connect = h => hs.push(h);
    return s;
}

function harness(customPlacement) {
    const desktops = [{ id: "d1", name: "Main" }, { id: "d2", name: "Clud" }];
    const mkOutputs = () => [{ name: "DP-1", geometry: { x: 0, y: 0, width: 2560, height: 1440 } }];
    const managed = [];
    const warnings = [];
    const dbus = [];
    const dbusPayloads = [];
    const createdDesktops = [];
    const ws = {
        screens: mkOutputs(),
        desktops,
        current: "d1",
        windows: [],
        activeWindow: null,
        currentDesktopChanged: signal(),
        windowAdded: signal(),
        windowRemoved: signal(),
        windowActivated: signal(),
        windowList() { return this.windows.slice(); },
        createDesktop(pos, name) {
            const d = { id: `created-${desktops.length + 1}`, name };
            desktops.splice(pos, 0, d);
            createdDesktops.push(d);
            return d;
        },
        checkOutput(o, fn) {
            if (!this.screens.includes(o))
                throw new TypeError(`Passing incompatible arguments to C++ function (${fn})`);
        },
        currentDesktopForScreen(o) {
            this.checkOutput(o, "currentDesktopForScreen");
            return desktops.find(d => d.id === this.current);
        },
        rootTile(o, d) {
            this.checkOutput(o, "rootTile");
            const leaf = { tiles: [], manage: w => managed.push(w), parent: null };
            return { tiles: [leaf, leaf, leaf], parent: null, desktop: d };
        },
        sendClientToScreen(w, o) { this.checkOutput(o, "sendClientToScreen"); w.output = o; },
    };
    const kitty = {
        normalWindow: true, transient: false, resourceClass: "kitty",
        internalId: "{w1}", pid: 1, caption: "kitty-resurrect:abc",
        output: ws.screens[0], desktops: [desktops[0]], minimized: false, tile: null,
        frameGeometry: { x: 0, y: 0, width: 10, height: 10 },
        interactiveMoveResizeFinished: signal(), outputChanged: signal(),
        desktopsChanged: signal(), minimizedChanged: signal(), tileChanged: signal(),
        captionChanged: signal(),
    };
    const placement = customPlacement !== undefined
        ? customPlacement
        : { output: "DP-1", desktops: ["d2"], tile: [1],
            x: 5, y: 5, width: 100, height: 100, minimized: false };
    const ctx = {
        workspace: ws,
        console: { log() {}, warn: (...a) => warnings.push(a.join(" ")) },
        print: (...a) => warnings.push(a.join(" ")),
        callDBus(...a) {
            dbus.push(a[3]);
            dbusPayloads.push(a);
            const cb = a[a.length - 1];
            if (a[3] === "Claim" && typeof cb === "function") cb(JSON.stringify(placement));
        },
        JSON,
    };
    vm.createContext(ctx);
    return { ws, kitty, ctx, managed, warnings, dbus, dbusPayloads, desktops, createdDesktops, mkOutputs };
}

test("pending tile survives an output reconfiguration (main.js:85 TypeError)", () => {
    const h = harness();
    vm.runInContext(SRC, h.ctx);
    // A restored window lands on d2 while d1 is showing: its tile is deferred.
    h.ws.windows.push(h.kitty);
    h.ws.windowAdded(h.kitty);
    assert.equal(h.managed.length, 0, "tile must wait for its desktop");
    // Monitors sleep and wake: KWin replaces every LogicalOutput object.
    h.ws.screens = h.mkOutputs();
    h.ws.current = "d2";
    assert.doesNotThrow(() => h.ws.currentDesktopChanged());
    assert.deepEqual(h.managed, [h.kitty], "tile applied on the re-resolved output");
});

test("pending tile for a vanished output is dropped without a C++ call", () => {
    const h = harness();
    vm.runInContext(SRC, h.ctx);
    h.ws.windows.push(h.kitty);
    h.ws.windowAdded(h.kitty);
    h.ws.screens = [];
    h.ws.current = "d2";
    assert.doesNotThrow(() => h.ws.currentDesktopChanged());
    assert.equal(h.managed.length, 0);
});

test("an exception in a handler is logged once, never thrown into KWin", () => {
    const h = harness();
    vm.runInContext(SRC, h.ctx);
    h.ws.windowList = () => { throw new Error("boom"); };
    assert.doesNotThrow(() => h.ws.currentDesktopChanged());
    assert.doesNotThrow(() => h.ws.windowActivated(h.kitty));
    assert.ok(h.warnings.some(w => /kitty-resurrect.*boom/.test(w)), h.warnings.join("\n"));
});

test("outputs are reported to the service, and again when they change", () => {
    const h = harness();
    h.ws.screensChanged = signal();
    vm.runInContext(SRC, h.ctx);
    const before = h.dbus.filter(m => m === "Outputs").length;
    assert.ok(before >= 1, "reported at startup: " + h.dbus.join(","));
    h.ws.screens = h.mkOutputs();
    h.ws.screensChanged();
    assert.equal(h.dbus.filter(m => m === "Outputs").length, before + 1);
});

test("a workspace that throws everywhere cannot push an exception into KWin", () => {
    const h = harness();
    h.ws.screensChanged = signal();
    vm.runInContext(SRC, h.ctx);
    h.ws.windows.push(h.kitty);
    for (const k of ["windowList", "currentDesktopForScreen", "rootTile", "sendClientToScreen"])
        h.ws[k] = () => { throw new TypeError("Passing incompatible arguments to C++ function"); };
    Object.defineProperty(h.ws, "screens", { get() { throw new TypeError("gone"); } });
    for (const s of ["currentDesktopChanged", "screensChanged", "windowActivated", "windowRemoved", "windowAdded"])
        assert.doesNotThrow(() => h.ws[s](h.kitty), s);
    for (const s of ["outputChanged", "desktopsChanged", "tileChanged", "captionChanged"])
        assert.doesNotThrow(() => h.kitty[s](), s);
});

test("startup without screensChanged (older KWin) does not throw", () => {
    const h = harness();
    assert.doesNotThrow(() => vm.runInContext(SRC, h.ctx));
});

test("pendingTiles is declared before its first reference in source (#105)", () => {
    const decl = SRC.indexOf("const pendingTiles");
    const use = SRC.indexOf("pendingTiles.set");
    assert.ok(decl >= 0 && use >= 0, "pendingTiles must exist");
    assert.ok(decl < use, `const pendingTiles (${decl}) must precede pendingTiles.set (${use})`);
});

test("desktop-only placement works without p.output (#103)", () => {
    const h = harness({ desktops: ["d2"] });
    vm.runInContext(SRC, h.ctx);
    h.ws.windows.push(h.kitty);
    h.ws.windowAdded(h.kitty);
    assert.deepEqual(Array.from(h.kitty.desktops, d => d.id), ["d2"]);
});

test("stale desktop UUID falls back to desktopNames case-insensitively (#104)", () => {
    const h = harness({ desktops: ["stale-uuid"], desktopNames: ["clud"] });
    vm.runInContext(SRC, h.ctx);
    h.ws.windows.push(h.kitty);
    h.ws.windowAdded(h.kitty);
    assert.deepEqual(Array.from(h.kitty.desktops, d => d.id), ["d2"]);
});

test("unmatched createDesktopName creates a dedicated virtual desktop and places window there (#104)", () => {
    const h = harness({ createDesktopName: "brand-new-repo" });
    vm.runInContext(SRC, h.ctx);
    h.ws.windows.push(h.kitty);
    h.ws.windowAdded(h.kitty);
    assert.equal(h.createdDesktops.length, 1);
    assert.equal(h.createdDesktops[0].name, "brand-new-repo");
    assert.deepEqual(Array.from(h.kitty.desktops, d => d.name), ["brand-new-repo"]);
});

test("describe reports desktopNames alongside desktop IDs (#104)", () => {
    const h = harness();
    vm.runInContext(SRC, h.ctx);
    h.ws.windows.push(h.kitty);
    h.ws.windowAdded(h.kitty);
    const updateCalls = h.dbusPayloads.filter(a => a[3] === "Update");
    assert.ok(updateCalls.length >= 1);
    const lastPayload = JSON.parse(updateCalls[updateCalls.length - 1][4]);
    assert.deepEqual(lastPayload[0].desktopNames, ["Clud"]);
});

test("background restore restores prior activeWindow instead of leaving restored window focused (#104)", () => {
    const h = harness({ output: "DP-1", desktops: ["d2"] });
    const other = {
        normalWindow: true, transient: false, resourceClass: "brave",
        internalId: "{other}", pid: 99, caption: "Browser",
        output: h.ws.screens[0], desktops: [h.desktops[0]], minimized: false,
        onAllDesktops: false, activities: [],
    };
    h.ws.windows.push(other);
    h.ws.activeWindow = other;
    vm.runInContext(SRC, h.ctx);
    h.ws.windowActivated(other);
    // Restored kitty spawns on d1 and temporarily takes focus before Claim places it on d2.
    h.ws.windows.push(h.kitty);
    h.ws.activeWindow = h.kitty;
    h.ws.windowActivated(h.kitty);
    h.ws.windowAdded(h.kitty);
    assert.deepEqual(Array.from(h.kitty.desktops, d => d.id), ["d2"]);
    assert.equal(h.ws.activeWindow, other, "focus must return to visible prior window");
});

const updates = h => h.dbusPayloads.filter(a => a[3] === "Update").map(a => JSON.parse(a[4]));
const gesturesOf = h => updates(h).at(-1)[0].gestures;

test("only the user's own moves count as gestures", () => {
    const h = harness();
    let now = 1e6;
    h.ctx.Date = { now: () => now };
    vm.runInContext(SRC, h.ctx);
    h.ws.windows.push(h.kitty);
    h.ws.windowAdded(h.kitty);
    h.kitty.desktopsChanged();          // our own placement, acknowledged late
    h.kitty.outputChanged();
    h.kitty.interactiveMoveResizeFinished();   // pulled aside on the same screen
    assert.equal(gesturesOf(h), 0);
    now += 60000;
    h.ws.screens = [{ name: "DP-9", geometry: { x: 0, y: 0, width: 800, height: 600 } }];
    h.kitty.outputChanged();            // hotplug: moved before screensChanged
    assert.equal(gesturesOf(h), 0);
    now += 60000;
    h.kitty.desktopsChanged();          // sent to another desktop
    assert.equal(gesturesOf(h), 1);
    h.kitty.outputChanged();            // sent to another screen
    assert.equal(gesturesOf(h), 2);
});

test("screens reach the service before the moves a hotplug caused", () => {
    const h = harness();
    vm.runInContext(SRC, h.ctx);
    h.ws.windows.push(h.kitty);
    h.ws.windowAdded(h.kitty);
    h.dbus.length = 0;
    h.ws.screens = [{ name: "DP-9", geometry: { x: 0, y: 0, width: 800, height: 600 } }];
    h.kitty.outputChanged();
    assert.ok(h.dbus.indexOf("Outputs") >= 0 && h.dbus.indexOf("Outputs") < h.dbus.indexOf("Update"), h.dbus.join());
});

test("orders place the named window and the script asks again", () => {
    const h = harness({});
    vm.runInContext(SRC, h.ctx);
    h.ws.windows.push(h.kitty);
    h.ws.windowAdded(h.kitty);
    const polls = () => h.dbusPayloads.filter(a => a[3] === "Orders");
    assert.equal(polls().length, 1);
    polls()[0].at(-1)(JSON.stringify([{ id: "{w1}", place: { desktops: ["d2"] } }, { id: "gone", place: { desktops: ["d2"] } }]));
    assert.deepEqual(Array.from(h.kitty.desktops, d => d.id), ["d2"]);
    assert.equal(polls().length, 2);
    polls()[1].at(-1)("not json");
    assert.equal(polls().length, 3, "a bad answer must not end the polling");
});

test("a window hanging off its screen's edge keeps its rectangle, one in the void does not", () => {
    for (const [x, kept] of [[-400, true], [-780, false], [2500, false], [2400, true]]) {
        const h = harness({ output: "DP-1", desktops: ["d1"], x, y: 50, width: 800, height: 600 });
        vm.runInContext(SRC, h.ctx);
        h.ws.windows.push(h.kitty);
        h.ws.windowAdded(h.kitty);
        assert.equal(h.kitty.frameGeometry.x === x, kept, `x=${x}`);
    }
});

test("a restored window is minimized only after it was placed", () => {
    const h = harness({ output: "DP-1", desktops: ["d2"], minimized: true });
    vm.runInContext(SRC, h.ctx);
    h.ws.windows.push(h.kitty);
    h.ws.windowAdded(h.kitty);
    assert.deepEqual(Array.from(h.kitty.desktops, d => d.id), ["d2"]);
    assert.equal(h.kitty.minimized, false);
    h.dbusPayloads.find(a => a[3] === "Delay").at(-1)();
    assert.equal(h.kitty.minimized, true);
});
