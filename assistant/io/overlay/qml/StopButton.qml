// Stop: the one control that works while TENKA acts on the desktop.
import QtQuick
import QtQuick.Controls.Basic

AbstractButton {
    id: stop
    objectName: "stopButton"
    width: 58; height: 24
    hoverEnabled: true
    focusPolicy: Qt.NoFocus
    background: Rectangle {
        radius: 12; border.color: Theme.line
        color: stop.hovered ? Qt.lighter(Theme.raised, 1.15) : Theme.raised
    }
    contentItem: Item {
        Row {
            anchors.centerIn: parent; spacing: 6
            Rectangle { width: 7; height: 7; radius: 1.5; color: Theme.fg; anchors.verticalCenter: parent.verticalCenter }
            NText { text: "Stop"; px: 12; font.weight: Font.DemiBold; wrapMode: Text.NoWrap; anchors.verticalCenter: parent.verticalCenter }
        }
    }
    onClicked: notch.stop()
}
