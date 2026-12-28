// Unit tests for system/launch-origin/main.js against a mock KWin scripting API.
//   node --test system/launch-origin/main.test.mjs
// Covers zackees/nixos#98: avoiding gratuitous workspace.activeWindow = null
// when moving a newly mapped window off-desktop if another visible window
// exists on the current desktop.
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

function makeWindow(overrides) {
    return {
        internalId: "{w}",
        pid: 100,
        normalWindow: true,
        transient: false,
        onAllDesktops: false,
        minimized: false,
        hidden: false,
        deleted: false,
        wantsInput: true,
        activities: ["act-1"],
        captionNormal: "win",
        ...overrides,
    };
}

function harness(resolveSourceId) {
    const d1 = { id: "d1" };
    const d2 = { id: "d2" };
    const out1 = { name: "DP-1" };
    const out2 = { name: "DP-2" };
    const currentByOut = new Map([[out1, d1], [out2, d1]]);
    const activeHistory = [];
    const ws = {
        currentActivity: "act-1",
        desktops: [d1, d2],
        windows: [],
        stackingOrder: [],
        _active: null,
        get activeWindow() { return this._active; },
        set activeWindow(w) {
            this._active = w;
            activeHistory.push(w ? String(w.internalId) : null);
        },
        windowActivated: signal(),
        windowAdded: signal(),
        windowList() { return this.windows.slice(); },
        currentDesktopForScreen(o) { return currentByOut.get(o) || d1; },
        sendClientToScreen(w, o) { w.output = o; },
    };
    const ctx = {
        workspace: ws,
        callDBus(_svc, _path, _iface, _method, _pid, _snap, cb) {
            cb(resolveSourceId);
        },
        JSON,
    };
    vm.createContext(ctx);
    return { ws, d1, d2, out1, out2, currentByOut, activeHistory, ctx };
}

test("#98: falls back to topmost visible normal window instead of null when prior is hidden", () => {
    const h = harness("{src}");
    const prior = makeWindow({ internalId: "{prior}", pid: 10, output: h.out1, desktops: [h.d1] });
    const bottom = makeWindow({ internalId: "{bottom}", pid: 11, output: h.out1, desktops: [h.d1] });
    const top = makeWindow({ internalId: "{top}", pid: 12, output: h.out1, desktops: [h.d1] });
    const src = makeWindow({ internalId: "{src}", pid: 20, output: h.out1, desktops: [h.d2] });
    const child = makeWindow({ internalId: "{child}", pid: 21, output: h.out1, desktops: [h.d1] });

    h.ws.windows = [prior, bottom, top, src];
    h.ws.stackingOrder = [bottom, top, prior, src];
    h.ws._active = prior;

    vm.runInContext(SRC, h.ctx);

    // Prior becomes minimized/hidden before the new child maps and steals focus.
    prior.minimized = true;
    h.ws.windows.push(child);
    h.ws.stackingOrder.push(child);
    h.ws._active = child;
    h.ws.windowActivated(child);
    h.ws.windowAdded(child);

    assert.deepEqual(child.desktops, [h.d2], "child moved to source desktop");
    assert.equal(h.ws.activeWindow, top, "must restore focus to topmost visible window, not null");
    assert.ok(!h.activeHistory.includes(null), `must not assign activeWindow = null (history: ${h.activeHistory})`);
});

test("#98: preserves visible prior window when it is still visible on its current desktop", () => {
    const h = harness("{src}");
    const prior = makeWindow({ internalId: "{prior}", pid: 10, output: h.out1, desktops: [h.d1] });
    const other = makeWindow({ internalId: "{other}", pid: 11, output: h.out1, desktops: [h.d1] });
    const src = makeWindow({ internalId: "{src}", pid: 20, output: h.out1, desktops: [h.d2] });
    const child = makeWindow({ internalId: "{child}", pid: 21, output: h.out1, desktops: [h.d1] });

    h.ws.windows = [prior, other, src];
    h.ws.stackingOrder = [prior, other, src];
    h.ws._active = prior;

    vm.runInContext(SRC, h.ctx);

    h.ws.windows.push(child);
    h.ws.stackingOrder.push(child);
    h.ws._active = child;
    h.ws.windowActivated(child);
    h.ws.windowAdded(child);

    assert.equal(h.ws.activeWindow, prior);
});

test("#98: leaves activeWindow null only when desktop is genuinely empty (never activates hidden/off-desktop)", () => {
    const h = harness("{src}");
    const prior = makeWindow({ internalId: "{prior}", pid: 10, output: h.out1, desktops: [h.d1], minimized: true });
    const hiddenWin = makeWindow({ internalId: "{hidden}", pid: 11, output: h.out1, desktops: [h.d1], hidden: true });
    const noInput = makeWindow({ internalId: "{noinput}", pid: 12, output: h.out1, desktops: [h.d1], wantsInput: false });
    const src = makeWindow({ internalId: "{src}", pid: 20, output: h.out1, desktops: [h.d2] });
    const child = makeWindow({ internalId: "{child}", pid: 21, output: h.out1, desktops: [h.d1] });

    h.ws.windows = [prior, hiddenWin, noInput, src];
    h.ws.stackingOrder = [prior, hiddenWin, noInput, src];
    h.ws._active = prior;

    vm.runInContext(SRC, h.ctx);

    h.ws.windows.push(child);
    h.ws.stackingOrder.push(child);
    h.ws._active = child;
    h.ws.windowActivated(child);
    h.ws.windowAdded(child);

    assert.equal(h.ws.activeWindow, null);
    assert.deepEqual(child.desktops, [h.d2]);
});

test("#98: re-queries current desktop inside async Resolve callback so a desktop switch does not jump back", () => {
    const d1 = { id: "d1" };
    const d2 = { id: "d2" };
    const d3 = { id: "d3" };
    const out1 = { name: "DP-1" };
    const currentByOut = new Map([[out1, d1]]);
    let pendingCb = null;
    const ws = {
        currentActivity: "act-1",
        desktops: [d1, d2, d3],
        windows: [],
        stackingOrder: [],
        _active: null,
        get activeWindow() { return this._active; },
        set activeWindow(w) { this._active = w; },
        windowActivated: signal(),
        windowAdded: signal(),
        windowList() { return this.windows.slice(); },
        currentDesktopForScreen(o) { return currentByOut.get(o) || null; },
        sendClientToScreen(w, o) { w.output = o; },
    };
    const ctx = {
        workspace: ws,
        callDBus(_svc, _path, _iface, _method, _pid, _snap, cb) {
            pendingCb = () => cb("{src}");
        },
        JSON,
    };
    vm.createContext(ctx);

    const prior = makeWindow({ internalId: "{prior}", pid: 10, output: out1, desktops: [d1], minimized: true });
    const oldDeskWin = makeWindow({ internalId: "{old}", pid: 11, output: out1, desktops: [d1] });
    const newDeskWin = makeWindow({ internalId: "{new}", pid: 12, output: out1, desktops: [d3] });
    const src = makeWindow({ internalId: "{src}", pid: 20, output: out1, desktops: [d2] });
    const child = makeWindow({ internalId: "{child}", pid: 21, output: out1, desktops: [d1] });

    ws.windows = [prior, oldDeskWin, newDeskWin, src];
    ws.stackingOrder = [oldDeskWin, newDeskWin, prior, src];
    ws._active = prior;

    vm.runInContext(SRC, ctx);

    ws.windows.push(child);
    ws.stackingOrder.push(child);
    ws._active = child;
    ws.windowActivated(child);
    ws.windowAdded(child);

    // User switches out1 from d1 to d3 while Resolve is in flight.
    currentByOut.set(out1, d3);
    assert.ok(pendingCb);
    pendingCb();

    assert.equal(ws.activeWindow, newDeskWin, "must pick visible window on live desktop d3, not stale d1");
});
