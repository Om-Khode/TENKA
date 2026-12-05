// Mark, name and status line: the top of every shape.
import QtQuick

Row {
    spacing: 9
    Mark { anchors.verticalCenter: parent.verticalCenter }
    NText {
        text: "TENKA"; font.weight: Font.DemiBold; font.letterSpacing: 0.4
        anchors.verticalCenter: parent.verticalCenter
    }
    NText { text: "·"; color: Theme.faint; anchors.verticalCenter: parent.verticalCenter }
    NText {
        anchors.verticalCenter: parent.verticalCenter
        wrapMode: Text.NoWrap; elide: Text.ElideRight
        width: Math.min(implicitWidth, 200)
        color: notch.phase === "ready" ? Theme.soft : Theme.fg
        text: notch.statusText
    }
}
