import QtCore
import QtQuick
import QtQuick.Layouts
import org.kde.plasma.plasma5support as Plasma5Support
import org.kde.plasma.plasmoid

PlasmoidItem {
    id: root
    preferredRepresentation: fullRepresentation
    toolTipMainText: "CPU usage and cores"
    toolTipSubText: "Dark → cyan → amber → red as load rises. Click to open Task Manager."

    Plasma5Support.DataSource {
        id: launcher
        engine: "executable"
        connectedSources: []
        onNewData: function(sourceName, data) {
            disconnectSource(sourceName)
        }
    }

    fullRepresentation: MouseArea {
        implicitWidth: 88
        implicitHeight: 40
        Layout.minimumWidth: 88
        Layout.preferredWidth: 88
        Layout.maximumWidth: 88
        onClicked: launcher.connectSource(
            "/run/current-system/sw/bin/kioclient exec /run/current-system/sw/share/applications/com.tmog.taskmanager.desktop")

        Image {
            id: heatmap
            anchors.centerIn: parent
            height: Math.min(40, parent.height)
            width: height * 2
            asynchronous: true
            cache: false
            retainWhileLoading: true
            smooth: true
            property double revision: Date.now()
            source: StandardPaths.writableLocation(StandardPaths.RuntimeLocation)
                + "/cpu-heatmap/frame.png?" + revision

            Timer {
                interval: 1000
                repeat: true
                running: heatmap.visible
                onTriggered: heatmap.revision = Date.now()
            }
        }
    }
}
