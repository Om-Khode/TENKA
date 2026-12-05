// Beside the status: a wave while listening or speaking, progress while working.
import QtQuick

Item {
    readonly property bool working: notch.phase === "working" && notch.progress >= 0
    readonly property bool talking: notch.phase === "listening" || notch.phase === "speaking"
    width: working ? 32 : talking ? 18 : 0
    height: 16
    Wave {
        x: 4; anchors.verticalCenter: parent.verticalCenter
        visible: parent.talking
        ink: notch.phase === "speaking" ? Theme.cyan : Theme.soft
    }
    Rectangle {
        x: 4; width: 28; height: 3; radius: 2; color: Theme.line
        anchors.verticalCenter: parent.verticalCenter; visible: parent.working
        Rectangle { width: parent.width * Math.max(0, notch.progress) / 100; height: 3; radius: 2; color: Theme.cyan }
    }
}
