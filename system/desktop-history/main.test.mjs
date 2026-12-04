import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { runInNewContext } from "node:vm";

const source = readFileSync(new URL("./contents/code/main.js", import.meta.url), "utf8");

function signal() {
    const callbacks = [];
    return {
        connect(callback) { callbacks.push(callback); },
        emit(...args) { callbacks.forEach(callback => callback(...args)); },
    };
}

function fixture() {
    const d = [1, 2, 3, 4, 5].map(n => ({ id: "d" + n }));
    const main = { name: "HDMI-A-1", current: d[0] };
    const side = { name: "DP-1", current: d[0] };
    const workspace = {
        desktops: d, activeScreen: main, currentDesktopChanged: signal(),
        currentDesktopForScreen(output) { return output.current; },
        setCurrentDesktopForScreen(current, output) {
            const previous = output.current;
            if (previous === current) return;
            output.current = current;
            this.currentDesktopChanged.emit(previous, current, output);
        },
    };
    const shortcuts = new Map();
    runInNewContext(source, {
        workspace, console,
        registerShortcut(id, _description, _key, callback) { shortcuts.set(id, callback); },
    });
    return {
        d, main, side, workspace,
        jump(n, output = main) { workspace.setCurrentDesktopForScreen(d[n - 1], output); },
        back: shortcuts.get("DesktopHistoryBack"),
        forward: shortcuts.get("DesktopHistoryForward"),
        at(output = main) { return Number(output.current.id.slice(1)); },
    };
}

test("back returns to the previously visited desktop, not the one to the left", () => {
    const f = fixture();
    f.jump(5); f.jump(2);
    f.back();
    assert.equal(f.at(), 5);
    f.back();
    assert.equal(f.at(), 1);
    f.back(); // no more history: stays
    assert.equal(f.at(), 1);
});

test("forward redoes back steps, then steps right when history runs out", () => {
    const f = fixture();
    f.jump(4); f.jump(2);
    f.back(); f.back();
    assert.equal(f.at(), 1);
    f.forward(); assert.equal(f.at(), 4);
    f.forward(); assert.equal(f.at(), 2);
    f.forward(); assert.equal(f.at(), 3); // nothing to redo: step right
    f.forward(); assert.equal(f.at(), 4);
    f.forward(); f.forward(); assert.equal(f.at(), 5);
    f.forward(); assert.equal(f.at(), 5); // no wrap
    f.back(); assert.equal(f.at(), 4); // the right-steps are history too
});

test("a new visit drops forward history", () => {
    const f = fixture();
    f.jump(3); f.jump(5);
    f.back(); assert.equal(f.at(), 3);
    f.jump(1);
    f.forward(); assert.equal(f.at(), 2); // not 5: forward history was cleared
});

test("each screen keeps its own history", () => {
    const f = fixture();
    f.jump(3); f.jump(4, f.side);
    f.back(); assert.equal(f.at(), 1);
    assert.equal(f.at(f.side), 4);
    f.workspace.activeScreen = f.side;
    f.back(); assert.equal(f.at(f.side), 1);
});

test("removed desktops are skipped", () => {
    const f = fixture();
    f.jump(3); f.jump(5);
    f.workspace.desktops = f.d.filter(x => x.id !== "d3");
    f.back(); assert.equal(f.at(), 1);
});
