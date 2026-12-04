// Browser-style history of the virtual desktops each screen has shown
// (desktops are per output here). Back returns to the previous one; Forward
// redoes a Back, or with nothing to redo steps one desktop right (no wrap).
// Any change not made by Back/Forward is a new visit and drops forward
// history. The mouse back/forward buttons reach these shortcuts through
// pkgs/step-desktop (issue #61).
const limit = 50;
const histories = new Map(); // output name -> { back: [id], forward: [id] }
const pending = new Map(); // output name -> desktop id Back/Forward is moving to

function guard(handler) {
    let warned = false;
    return (...args) => {
        try {
            handler(...args);
        } catch (error) {
            if (!warned) console.warn("desktop-history: " + error);
            warned = true;
        }
    };
}

function history(output) {
    let h = histories.get(output.name);
    if (!h) histories.set(output.name, h = { back: [], forward: [] });
    return h;
}

function desktop(id) {
    return workspace.desktops.find(candidate => candidate.id === id);
}

// Pop until an id that still names a desktop other than the current one.
function popValid(stack, current) {
    while (stack.length) {
        const target = desktop(stack.pop());
        if (target && target !== current) return target;
    }
    return null;
}

function go(output, target) {
    pending.set(output.name, target.id);
    workspace.setCurrentDesktopForScreen(target, output);
    if (workspace.currentDesktopForScreen(output) !== target) pending.delete(output.name);
}

function back() {
    const output = workspace.activeScreen;
    if (!output) return;
    const current = workspace.currentDesktopForScreen(output);
    const h = history(output);
    const target = popValid(h.back, current);
    if (!target) return;
    if (current) h.forward.push(current.id);
    go(output, target);
}

function forward() {
    const output = workspace.activeScreen;
    if (!output) return;
    const current = workspace.currentDesktopForScreen(output);
    const h = history(output);
    let target = popValid(h.forward, current);
    if (target) {
        if (current) h.back.push(current.id);
        go(output, target);
        return;
    }
    // Nothing to redo: step right. Goes through the signal like any other
    // change, so it is recorded as a fresh visit.
    const desktops = workspace.desktops;
    const next = desktops[desktops.indexOf(current) + 1];
    if (current && next) workspace.setCurrentDesktopForScreen(next, output);
}

workspace.currentDesktopChanged.connect(guard((previous, current, output) => {
    if (!output || !previous || previous === current) return;
    const expected = pending.get(output.name);
    pending.delete(output.name);
    if (expected !== undefined && current && current.id === expected) return;
    const h = history(output);
    if (h.back[h.back.length - 1] !== previous.id) h.back.push(previous.id);
    if (h.back.length > limit) h.back.splice(0, h.back.length - limit);
    h.forward.length = 0;
}));

registerShortcut("DesktopHistoryBack", "Desktop History Back", "Meta+Alt+Shift+Left", guard(back));
registerShortcut("DesktopHistoryForward", "Desktop History Forward", "Meta+Alt+Shift+Right", guard(forward));
