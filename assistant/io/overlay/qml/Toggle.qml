// An on/off switch. Not checkable: it draws `on` and asks to change it
// (`flipped`), so what it shows is always what the bridge says.
import QtQuick
import QtQuick.Controls.Basic

AbstractButton {
    id: tog
    property bool on: false
    signal flipped(bool to)
    width: 34; height: 20
    hoverEnabled: true
    focusPolicy: Qt.NoFocus
    opacity: enabled ? 1 : 0.5
    background: Rectangle {
        radius: 10; color: tog.on ? Theme.cyan : Theme.track
        Rectangle {
            y: 2; x: tog.on ? 16 : 2; width: 16; height: 16; radius: 8
            color: tog.on ? Theme.bg : Theme.soft
            Behavior on x { enabled: !notch.reducedMotion; NumberAnimation { duration: 200 } }
        }
    }
    onClicked: flipped(!on)
}
