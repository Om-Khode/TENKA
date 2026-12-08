// The notch window. A fixed transparent window; only `shell`, the visible
// shape, takes clicks (the host masks the rest). Everything it shows comes
// from `notch` (bridge.py); everything it does goes back through it.
import QtQuick
import QtQuick.Window
import QtQml.Models

Window {
    id: win
    width: 560; height: 680
    color: "transparent"
    title: "TENKA"
    flags: Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool | Qt.WindowDoesNotAcceptFocus

    // For the host: the visible shape and the Stop button, in window coordinates.
    property rect shellRect: Qt.rect(shell.x, shell.y, shell.width, shell.height)
    property rect stopRect: Qt.rect(shell.x + content.x + pill.stopRect.x,
                                    shell.y + content.y + pill.stopRect.y,
                                    pill.stopRect.width, pill.stopRect.height)
    property bool dragging: false
    // Auto-hide: an idle, empty notch is a thin handle at the screen's top
    // edge; pointing at it shows the pill (notch.peek). With auto-hide on the
    // shape sits on the edge, so the pointer moves from handle to pill
    // without leaving it.
    readonly property bool tucked: !notch.shown && !dragging
    // A drag moves the window under the pointer; hover may not follow it.
    onDraggingChanged: if (!dragging) notch.peek(hover.hovered)

    Rectangle {
        id: shell
        objectName: "shell"
        x: notch.place === "left" ? 16 : notch.place === "right" ? win.width - width - 16 : (win.width - width) / 2
        y: notch.autohide ? 0 : 10
        width: win.tucked ? 72 : content.width
        height: win.tucked ? 5 : content.height
        radius: win.tucked ? 2.5 : notch.mode === "pill" ? 18 : 20
        color: win.tucked ? Theme.thumb : Theme.bg
        border.color: win.tucked ? "transparent" : Theme.line
        clip: true

        HoverHandler {
            id: hover
            objectName: "notchHover"
            enabled: notch.autohide
            onHoveredChanged: notch.peek(hovered)
        }
        Behavior on width { enabled: !notch.reducedMotion; NumberAnimation { duration: 420; easing.type: Easing.OutCubic } }
        Behavior on height { enabled: !notch.reducedMotion; NumberAnimation { duration: 420; easing.type: Easing.OutCubic } }

        // The whole shape takes a file, the closed pill too: pressing on the
        // file elsewhere has already collapsed an open chat.
        DropArea {
            id: drop
            objectName: "fileDrop"
            anchors.fill: parent
            enabled: !notch.locked
            keys: ["text/uri-list"]
            onEntered: notch.open()
            onDropped: function (event) {
                if (event.urls.length) notch.attachFile(event.urls[0].toString())
                event.accept()
            }
        }
        Rectangle {
            anchors.fill: parent; z: 5; radius: parent.radius
            visible: drop.containsDrag
            color: "transparent"; border.width: 2; border.color: Theme.cyan
        }

        DragHandler {
            target: null
            enabled: !notch.locked
            onActiveChanged: if (active) win.beginDrag()
        }

        Item {
            id: content
            visible: !win.tucked
            anchors.horizontalCenter: parent.horizontalCenter
            width: notch.mode === "pill" ? pill.width : notch.mode === "activity" ? 360 : 440
            height: notch.mode === "pill" ? 36 : notch.mode === "activity" ? activity.height : expanded.height

            PillView { id: pill; visible: notch.mode === "pill" }
            ActivityView { id: activity; visible: notch.mode === "activity" }
            ExpandedView { id: expanded; visible: notch.mode === "expanded" }
        }
    }

    // A drag ends when the window has not moved for a moment -- including a
    // drag that never moved it, so `dragging` cannot outlive the gesture and
    // claim a later programmatic move. Only a real move is saved, as the
    // window position that centres the shell where it was let go.
    // A press that has not moved yet is waited for up to `idleTicks` ticks.
    property point dragFrom: Qt.point(0, 0)
    property int idleTicks: 0
    function beginDrag() {
        dragging = true
        dragFrom = Qt.point(x, y)
        idleTicks = 0
        settle.restart()
        startSystemMove()
    }
    Timer {
        id: settle
        interval: 300
        onTriggered: {
            var moved = win.x !== win.dragFrom.x || win.y !== win.dragFrom.y
            if (!moved && ++win.idleTicks < 10) { restart(); return }
            win.dragging = false
            if (moved)
                notch.dragged(Math.round(win.x + shell.x + shell.width / 2 - win.width / 2), win.y)
        }
    }
    onXChanged: if (dragging) settle.restart()
    onYChanged: if (dragging) settle.restart()

    Instantiator {
        model: notch.cropping ? Qt.application.screens : 0
        delegate: Selector {
            required property var modelData
            target: modelData
            transientParent: null
        }
    }

    // While locked this window takes no clicks at all; Stop gets a window of
    // its own, exactly over its slot in the pill.
    Window {
        id: stopWin
        objectName: "stopWindow"
        transientParent: null
        flags: Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool | Qt.WindowDoesNotAcceptFocus
        color: "transparent"
        title: "TENKA Stop"
        visible: notch.locked && notch.mode === "pill" && win.visible && notch.shown
        x: win.x + win.stopRect.x
        y: win.y + win.stopRect.y
        width: Math.max(1, win.stopRect.width)
        height: Math.max(1, win.stopRect.height)
        StopButton { anchors.fill: parent }
    }
}
