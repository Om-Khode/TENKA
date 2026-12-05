// Collapse: an upward chevron.
import QtQuick
import QtQuick.Controls.Basic

AbstractButton {
    id: chev
    width: 28; height: 28; hoverEnabled: true
    focusPolicy: Qt.NoFocus
    background: Rectangle { radius: 8; color: chev.hovered ? Theme.raised : "transparent" }
    contentItem: Item {
        Rectangle { x: 8; y: 13.5; width: 7.5; height: 1.2; radius: 0.6; color: Theme.soft; rotation: -45; antialiasing: true }
        Rectangle { x: 12.5; y: 13.5; width: 7.5; height: 1.2; radius: 0.6; color: Theme.soft; rotation: 45; antialiasing: true }
    }
    onClicked: notch.collapse()
}
