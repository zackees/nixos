# /// script
# requires-python = ">=3.12"
# dependencies = ["dbus-fast==2.44.1"]
# ///
"""After Vox activates the hovered window, select its hovered Kitty split."""

import asyncio
import os
from pathlib import Path
import subprocess
import tempfile

from dbus_fast import Message, MessageType
from dbus_fast.aio import MessageBus

# KWin's client rectangle excludes the window decorations. Use fractions
# because Kitty's framebuffer can be scaled differently on each monitor.
SCRIPT = """
const pos = workspace.cursorPos;
const w = workspace.windowAt(pos, 1)[0];
let target = "";
if (w && w === workspace.activeWindow && w.resourceClass === "kitty") {
    const r = w.clientGeometry;
    target = [w.pid, (pos.x - r.x) / r.width, (pos.y - r.y) / r.height].join(" ");
}
callDBus("@BUS@", "/focus", "org.niteris.VoxFocus", "Target", target);
"""


async def hovered_pane():
    bus = await MessageBus().connect()
    reply = asyncio.get_running_loop().create_future()

    def receive(message):
        if (message.message_type == MessageType.METHOD_CALL
                and message.interface == "org.niteris.VoxFocus"
                and message.member == "Target" and message.signature == "s"):
            if not reply.done():
                reply.set_result(message.body[0])
            return Message.new_method_return(message)

    bus.add_message_handler(receive)

    async def call(member, signature="", body=None, script_id=None):
        path = "/Scripting"
        interface = "org.kde.kwin.Scripting"
        if script_id is not None:
            path += f"/Script{script_id}"
            interface = "org.kde.kwin.Script"
        result = await asyncio.wait_for(bus.call(Message(
            destination="org.kde.KWin", path=path, interface=interface,
            member=member, signature=signature, body=body or [],
        )), timeout=1)
        if result.message_type == MessageType.ERROR:
            raise RuntimeError(result.body)
        return result.body

    try:
        with tempfile.NamedTemporaryFile(mode="w", suffix=".js", dir=os.environ["XDG_RUNTIME_DIR"]) as script:
            script.write(SCRIPT.replace("@BUS@", bus.unique_name))
            script.flush()
            name = Path(script.name).stem
            script_id, = await call("loadScript", "ss", [script.name, name])
            if script_id < 0:
                raise RuntimeError("KWin failed to load the pane lookup")
            try:
                await call("run", script_id=script_id)
                return await asyncio.wait_for(reply, timeout=1)
            finally:
                await call("unloadScript", "s", [name])
    finally:
        bus.disconnect()


if __name__ == "__main__":
    target = asyncio.run(hovered_pane())
    if target:
        pid, x, y = target.split()
        kitten = Path(__file__).with_name("select_pane.py")
        subprocess.run([
            "/run/current-system/sw/bin/kitten", "@", "--to", f"unix:@kitty-{int(pid)}",
            "kitten", str(kitten), x, y,
        ], check=True, timeout=1)
