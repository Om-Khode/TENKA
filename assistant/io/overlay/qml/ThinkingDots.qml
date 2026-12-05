// Three dots that breathe in turn while TENKA thinks.
import QtQuick

Row {
    id: dots
    property bool active: true
    spacing: 4
    Repeater {
        model: 3
        Rectangle {
            id: dot
            required property int index
            width: 5; height: 5; radius: 2.5; color: Theme.dim
            opacity: notch.reducedMotion ? 0.8 : 0.4
            scale: notch.reducedMotion ? 1 : 0.8
            SequentialAnimation {
                objectName: "dotAnim"
                running: dots.active && dots.visible && !notch.reducedMotion
                onRunningChanged: if (!running) { dot.opacity = notch.reducedMotion ? 0.8 : 0.4; dot.scale = notch.reducedMotion ? 1 : 0.8 }
                PauseAnimation { duration: dot.index * 150 }
                SequentialAnimation {
                    loops: Animation.Infinite
                    ParallelAnimation {
                        NumberAnimation { target: dot; property: "opacity"; to: 1; duration: 500; easing.type: Easing.InOutSine }
                        NumberAnimation { target: dot; property: "scale"; to: 1; duration: 500; easing.type: Easing.InOutSine }
                    }
                    ParallelAnimation {
                        NumberAnimation { target: dot; property: "opacity"; to: 0.4; duration: 500; easing.type: Easing.InOutSine }
                        NumberAnimation { target: dot; property: "scale"; to: 0.8; duration: 500; easing.type: Easing.InOutSine }
                    }
                }
            }
        }
    }
}
