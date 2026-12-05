// Collapsed: status at a glance, and Stop while TENKA is busy.
import QtQuick

Item {
    id: pill
    readonly property bool showStop: notch.locked
                                     || ["thinking", "working", "speaking"].indexOf(notch.phase) >= 0
    // Where the Stop button sits, in this item's coordinates. While locked
    // the main window takes no clicks, and a small window of its own is put
    // exactly here (Notch.qml).
    readonly property rect stopRect: Qt.rect(stopSlot.x, stopSlot.y, stopSlot.width, stopSlot.height)

    width: showStop ? stopSlot.x + stopSlot.width + 6 : pillRow.width + 26
    height: 36

    TapHandler { enabled: !notch.locked; onTapped: notch.open() }
    Row {
        id: pillRow
        x: 11; anchors.verticalCenter: parent.verticalCenter; spacing: 6
        Head {}
        Indicator {}
    }
    Item {
        id: stopSlot
        visible: pill.showStop
        x: pillRow.x + pillRow.width + 10; y: (pill.height - height) / 2
        width: 58; height: 24
        StopButton { visible: !notch.locked }
    }
}
