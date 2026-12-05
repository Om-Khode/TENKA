// The settings tab: groups of rows from `notch.settingGroups`, then
// "All settings", which opens Studio or says how to turn it on. Every row
// comes from what TENKA sent; a new quick setting needs no change here.
import QtQuick
import QtQuick.Controls.Basic

Item {
    id: view
    readonly property real maxHeight: 520
    height: Math.min(body.implicitHeight, maxHeight)

    // A reply to "All settings" lands below the rows: bring it into view,
    // and keep it there while it is laid out, until the person scrolls.
    readonly property string note: notch.studioNote
    property bool toNote: false
    onNoteChanged: { toNote = !!note; if (toNote) Qt.callLater(showEnd) }
    function showEnd() {
        if (toNote)
            flick.contentY = Math.max(0, body.implicitHeight - flick.height)
    }

    Flickable {
        id: flick
        objectName: "settingsList"
        anchors.fill: parent
        contentWidth: width; contentHeight: body.implicitHeight
        boundsBehavior: Flickable.StopAtBounds
        clip: true
        onMovementStarted: view.toNote = false
        ScrollBar.vertical: ScrollBar {
            id: bar
            policy: body.implicitHeight > view.maxHeight ? ScrollBar.AlwaysOn : ScrollBar.AlwaysOff
            padding: 3
            contentItem: Rectangle { implicitWidth: 3; radius: 1.5; color: bar.pressed || bar.hovered ? Theme.soft : Theme.thumb }
        }

        Column {
            id: body
            onImplicitHeightChanged: if (view.toNote) Qt.callLater(view.showEnd)
            x: 14; width: view.width - 28; spacing: 14; topPadding: 14; bottomPadding: 12

            NText {
                visible: notch.settingGroups.length === 0
                width: parent.width; color: Theme.dim; px: 12.5
                text: "Waiting for TENKA to send the settings."
            }

            Repeater {
                model: notch.settingGroups
                Column {
                    id: group
                    required property var modelData
                    width: body.width; spacing: 6
                    NText {
                        x: 4; visible: !!group.modelData.title
                        text: group.modelData.title; color: Theme.dim; px: 12; font.weight: Font.DemiBold
                    }
                    Rectangle {
                        width: parent.width; height: rows.height; radius: 12; color: Theme.surface
                        Column {
                            id: rows
                            width: parent.width
                            Repeater {
                                model: group.modelData.rows
                                SettingRow {
                                    required property var modelData
                                    required property int index
                                    row: modelData
                                    first: index === 0
                                }
                            }
                        }
                    }
                }
            }

            Column {
                width: parent.width; spacing: 6
                NButton {
                    objectName: "allSettings"
                    text: "All settings ›"
                    weight: Font.Normal; fill: "transparent"; edge: "transparent"; ink: Theme.soft
                    enabled: !notch.locked
                    onClicked: notch.openSettings()
                }
                Rectangle {
                    objectName: "studioNote"
                    visible: !!notch.studioNote
                    width: parent.width; height: visible ? note.height + 20 : 0
                    radius: 12; color: Theme.surface
                    NText {
                        id: note
                        x: 12; y: 10; width: parent.width - 24
                        text: notch.studioNote; color: Theme.soft; px: 12.5
                    }
                }
            }
        }
    }
}
