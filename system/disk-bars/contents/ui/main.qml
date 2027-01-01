import QtQuick
import QtQuick.Layouts
import org.kde.kirigami as Kirigami
import org.kde.plasma.plasma5support as Plasma5Support
import org.kde.plasma.plasmoid

PlasmoidItem {
    id: root
    preferredRepresentation: fullRepresentation
    toolTipMainText: "Disk usage"
    toolTipSubText: details

    property real mainFraction: 0
    property real allFraction: 0
    property int diskCount: 0
    property string details: "Reading disks…"

    // df's definition: space reserved for root counts as neither used nor
    // free, so 100% means nothing more can be written.
    function fraction(used, avail) {
        return used + avail > 0 ? used / (used + avail) : 0;
    }

    function gb(bytes) {
        return Math.round(bytes / 1e9) + " GB";
    }

    // Every mounted filesystem on one physical disk, each counted once.
    function filesystems(device, found) {
        const mounts = (device.mountpoints || []).filter(m => m && m.startsWith("/"));
        if (mounts.length > 0 && device.fsused !== null && device.fsavail !== null) {
            found.push({ used: Number(device.fsused), avail: Number(device.fsavail), root: mounts.includes("/"), mount: mounts[0] });
        }
        (device.children || []).forEach(child => filesystems(child, found));
        return found;
    }

    function update(json) {
        let used = 0, avail = 0, count = 0;
        const lines = [];
        for (const disk of JSON.parse(json).blockdevices) {
            if (disk.type !== "disk") {
                continue;
            }
            const found = filesystems(disk, []);
            if (found.length === 0) {
                continue;
            }
            count += 1;
            for (const fs of found) {
                used += fs.used;
                avail += fs.avail;
                if (fs.root) {
                    mainFraction = fraction(fs.used, fs.avail);
                }
                lines.push((fs.root ? "Main (/)" : fs.mount) + ": "
                    + Math.round(fraction(fs.used, fs.avail) * 100) + "% used, " + gb(fs.avail) + " free");
            }
        }
        diskCount = count;
        allFraction = fraction(used, avail);
        details = lines.join("\n") + "\nAll " + count + (count === 1 ? " disk: " : " disks: ")
            + Math.round(allFraction * 100) + "% used, " + gb(avail) + " free";
    }

    Plasma5Support.DataSource {
        engine: "executable"
        interval: 10000
        connectedSources: ["@LSBLK@ --json --bytes --output NAME,TYPE,MOUNTPOINTS,FSUSED,FSAVAIL"]
        onNewData: function(sourceName, data) {
            if (data["exit code"] === 0) {
                root.update(data["stdout"]);
            }
        }
    }

    component Bar: Rectangle {
        id: bar
        required property real fraction
        required property color fill
        required property string label
        radius: height / 2
        color: Qt.alpha(Kirigami.Theme.textColor, 0.15)

        Rectangle {
            width: Math.max(parent.height, parent.width * Math.min(1, bar.fraction))
            height: parent.height
            radius: parent.radius
            color: bar.fill
            visible: bar.fraction > 0
        }
        Text {
            anchors.centerIn: parent
            text: bar.label
            color: "white"
            style: Text.Outline
            styleColor: "#b0000000"
            font.bold: true
            font.pixelSize: Math.round(bar.height * 0.72)
        }
    }

    fullRepresentation: Item {
        implicitWidth: 92
        implicitHeight: 40
        Layout.minimumWidth: 92
        Layout.preferredWidth: 92
        Layout.maximumWidth: 92

        ColumnLayout {
            anchors.centerIn: parent
            width: parent.width - 4
            height: Math.min(36, parent.height - 4)
            spacing: 4

            Bar {
                Layout.fillWidth: true
                Layout.fillHeight: true
                fraction: root.mainFraction
                fill: "#e9783d"
                label: "Main"
            }
            Bar {
                Layout.fillWidth: true
                Layout.fillHeight: true
                fraction: root.allFraction
                fill: "#3daee9"
                label: root.diskCount + (root.diskCount === 1 ? " disk" : " disks")
            }
        }
    }
}
