// Send, or Stop while she is busy and nothing is typed.
import QtQuick

Rectangle {
    id: button
    property bool stopping: false
    property bool ready: false
    signal send()
    width: 32; height: 32; radius: 16
    color: stopping || ready ? Theme.cyan : Theme.raised
    readonly property color ink: stopping || ready ? Theme.bg : Theme.dim
    Rectangle { visible: button.stopping; anchors.centerIn: parent; width: 10; height: 10; radius: 2; color: button.ink }
    // An arrow pointing up.
    Item {
        visible: !button.stopping
        anchors.centerIn: parent; width: 14; height: 14
        Rectangle { x: 6; y: 2; width: 2; height: 11; radius: 1; color: button.ink }
        Rectangle { x: 2; y: 4; width: 7; height: 2; radius: 1; rotation: -45; color: button.ink }
        Rectangle { x: 5; y: 4; width: 7; height: 2; radius: 1; rotation: 45; color: button.ink }
    }
    TapHandler { onTapped: button.stopping ? notch.stop() : button.send() }
}
