// One screen dimmed while an area is chosen. Escape or right click cancels.
import QtQuick
import QtQuick.Window

Window {
    id: sel
    required property var target
    title: "TENKA Selection"
    flags: Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool
    color: "transparent"
    screen: target
    x: target.virtualX; y: target.virtualY
    width: target.width; height: target.height
    visible: true
    onVisibleChanged: if (visible) { notch.selectorShown(sel); requestActivate() }
    Component.onCompleted: { notch.selectorShown(sel); requestActivate() }

    property point from: Qt.point(0, 0)
    property rect area: Qt.rect(0, 0, 0, 0)

    Item {
        anchors.fill: parent
        focus: true
        Keys.onEscapePressed: notch.cancelCrop()

        Rectangle { anchors.fill: parent; color: "#66000000" }
        Rectangle {
            visible: sel.area.width !== 0 && sel.area.height !== 0
            x: Math.min(sel.area.x, sel.area.x + sel.area.width)
            y: Math.min(sel.area.y, sel.area.y + sel.area.height)
            width: Math.abs(sel.area.width); height: Math.abs(sel.area.height)
            color: "#22ffffff"; border.color: Theme.cyan; border.width: 1
        }
        NText {
            anchors.horizontalCenter: parent.horizontalCenter; y: 40
            text: "Drag over the area to ask about. Esc cancels."; px: 14
            wrapMode: Text.NoWrap
        }
        MouseArea {
            anchors.fill: parent
            acceptedButtons: Qt.LeftButton | Qt.RightButton
            cursorShape: Qt.CrossCursor
            onPressed: function (mouse) {
                if (mouse.button === Qt.RightButton) { notch.cancelCrop(); return }
                sel.from = Qt.point(mouse.x, mouse.y)
                sel.area = Qt.rect(mouse.x, mouse.y, 0, 0)
            }
            onPositionChanged: function (mouse) {
                if (pressed) sel.area = Qt.rect(sel.from.x, sel.from.y, mouse.x - sel.from.x, mouse.y - sel.from.y)
            }
            onReleased: function (mouse) {
                if (mouse.button !== Qt.LeftButton) return
                notch.cropped(sel.target.virtualX, sel.target.virtualY, sel.target.devicePixelRatio,
                              sel.target.width, sel.target.height,
                              Math.round(sel.from.x), Math.round(sel.from.y),
                              Math.round(mouse.x - sel.from.x), Math.round(mouse.y - sel.from.y))
            }
        }
    }
}
