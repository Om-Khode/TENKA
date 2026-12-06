// Four bars that move while TENKA listens or speaks.
import QtQuick

Row {
    id: wave
    property color ink: Theme.soft
    spacing: 2; height: 12
    Repeater {
        model: [450, 350, 550, 400]
        Rectangle {
            required property int modelData
            width: 2; radius: 1; color: wave.ink; height: notch.reducedMotion ? 8 : 5
            anchors.verticalCenter: parent.verticalCenter
            SequentialAnimation on height {
                running: wave.visible && !notch.reducedMotion; loops: Animation.Infinite
                NumberAnimation { to: 12; duration: modelData }
                NumberAnimation { to: 3; duration: modelData }
            }
        }
    }
}
