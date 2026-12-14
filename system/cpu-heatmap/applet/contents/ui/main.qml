import QtCore
import QtQuick
import QtQuick.Layouts
import org.kde.plasma.plasma5support as Plasma5Support
import org.kde.plasma.plasmoid

PlasmoidItem {
    id: root
    preferredRepresentation: fullRepresentation
    toolTipMainText: "CPU cores"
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
        implicitWidth: 48
        implicitHeight: 40
        Layout.minimumWidth: 48
        Layout.preferredWidth: 48
        Layout.maximumWidth: 48
        onClicked: launcher.connectSource(
            "/run/current-system/sw/bin/kioclient exec /run/current-system/sw/share/applications/com.tmog.taskmanager.desktop")

        Image {
            id: heatmap
            anchors.centerIn: parent
            width: Math.min(40, parent.height)
            height: width
            asynchronous: true
            cache: false
            retainWhileLoading: true
            smooth: false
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
