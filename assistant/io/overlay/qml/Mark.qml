// TENKA's status mark: a ring, an orbiting dot while she thinks or works,
// and a core dot whose size and colour say the rest.
import QtQuick

Item {
    id: mark
    property string phase: notch.phase
    readonly property bool still: notch.reducedMotion
    width: 16; height: 16

    Rectangle {
        id: ring
        anchors.fill: parent; radius: 8; color: "transparent"; border.width: 1.5
        border.color: mark.phase === "listening" ? Theme.cyan : Theme.faint
        SequentialAnimation on scale {
            objectName: "ringPulse"
            running: mark.phase === "listening" && !mark.still; loops: Animation.Infinite
            onRunningChanged: if (!running) ring.scale = 1
            NumberAnimation { to: 1.2; duration: 800; easing.type: Easing.InOutSine }
            NumberAnimation { to: 1.0; duration: 800; easing.type: Easing.InOutSine }
        }
    }
    Item {
        id: orbit
        anchors.fill: parent
        visible: mark.phase === "thinking" || mark.phase === "working"
        Rectangle { x: 5.5; y: -1; width: 5; height: 5; radius: 2.5; color: Theme.cyan }
        RotationAnimator on rotation {
            running: orbit.visible && !mark.still; loops: Animation.Infinite
            from: 0; to: 360; duration: 1000
        }
    }
    Rectangle {
        id: core
        readonly property real size: mark.phase === "speaking" ? 8
                                   : mark.phase === "done" ? 6
                                   : mark.phase === "attention" ? 5 : 4
        width: size; height: size; radius: size / 2
        x: mark.phase === "ready" ? 10 : (16 - size) / 2
        y: mark.phase === "ready" ? 2 : (16 - size) / 2
        visible: mark.phase !== "thinking"
        color: mark.phase === "attention" ? Theme.amber
             : (mark.phase === "working" || mark.phase === "stopped") ? Theme.soft : Theme.cyan
        SequentialAnimation on opacity {
            running: (mark.phase === "speaking" || mark.phase === "attention") && !mark.still
            loops: Animation.Infinite
            onRunningChanged: if (!running) core.opacity = 1
            NumberAnimation { to: 0.4; duration: 450 }
            NumberAnimation { to: 1.0; duration: 450 }
        }
    }
}
