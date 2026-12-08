// The chat tab: history, an open question's answers, and the input.
import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Dialogs

Column {
    id: chatView

    ListView {
        id: list
        objectName: "chatList"
        width: parent.width
        height: Math.min(contentHeight + 22, 480)
        boundsBehavior: Flickable.StopAtBounds
        topMargin: 14; bottomMargin: 8; spacing: 12; clip: true
        model: notch.messages
        // New content is followed only while the reader is at the bottom.
        // Any scroll that is not ours (wheel, trackpad, scrollbar, drag)
        // decides `follow` by where it leaves the view; rows, streamed
        // pieces, the thinking footer and cards then leave a scrolled-up
        // view where it is. Sending a message and reopening go to the end.
        property bool follow: true
        property string address: ""
        property bool placing: false
        readonly property bool atEnd: contentY + height >= originY + contentHeight - 1
        // Laid out first, so the end is where the newest row really is.
        function toEnd() { placing = true; forceLayout(); positionViewAtEnd(); placing = false; follow = true }
        function keepUp() { if (follow) toEnd() }
        onContentYChanged: if (!placing) follow = atEnd
        onVisibleChanged: if (visible) { follow = true; Qt.callLater(keepUp) }
        ScrollBar.vertical: ScrollBar {
            id: bar
            objectName: "chatScrollBar"
            policy: list.contentHeight + 22 > list.height ? ScrollBar.AlwaysOn : ScrollBar.AlwaysOff
            padding: 3
            contentItem: Rectangle { implicitWidth: 3; radius: 1.5; color: bar.pressed || bar.hovered ? Theme.soft : Theme.thumb }
        }
        footer: Item {
            width: list.width
            height: notch.phase === "thinking" ? 32 : 0
            visible: height > 0
            ThinkingDots { x: 16; y: 18; active: notch.phase === "thinking" }
        }
        onFooterItemChanged: Qt.callLater(keepUp)
        onContentHeightChanged: Qt.callLater(keepUp)
        onCountChanged: Qt.callLater(keepUp)
        onHeightChanged: Qt.callLater(keepUp)
        // The model itself, too: at the cap a row in and a row out leave
        // count and content height as they were.
        Connections {
            target: notch.messages
            function onRowsInserted() { Qt.callLater(list.keepUp) }
            function onDataChanged() { Qt.callLater(list.keepUp) }
        }
        delegate: Item {
            id: row
            required property string who
            required property string body
            required property string title
            required property var blocks
            readonly property bool mine: who === "me"
            width: list.width; height: who === "notice" ? note.height : bubble.height
            Rectangle {
                id: bubble
                visible: row.who !== "notice"
                anchors.right: row.mine ? parent.right : undefined
                anchors.left: row.mine ? undefined : parent.left
                anchors.leftMargin: 16; anchors.rightMargin: 16
                width: row.mine ? msg.width + 24 : hers.width
                height: row.mine ? msg.height + 16 : hers.height
                radius: 12; color: row.mine ? Theme.bubble : "transparent"
                NText {
                    id: msg
                    objectName: "bubbleText"
                    visible: row.mine
                    anchors.centerIn: parent
                    text: row.mine ? row.body : ""; px: 13.5
                    // Breaks inside a word too, so a long link cannot run off.
                    wrapMode: Text.Wrap
                    lineHeightMode: Text.FixedHeight; lineHeight: 20
                    width: Math.min(implicitWidth, (list.width - 32) * 0.8)
                }
                ReplyBody {
                    id: hers
                    visible: !row.mine
                    width: list.width - 32
                    parts: row.mine ? [] : row.blocks
                    onPointedAt: function (address) { list.address = address }
                }
            }
            Rectangle {
                id: note
                visible: row.who === "notice"
                x: 16; width: list.width - 32; height: noteText.height + 20
                radius: 12; color: Theme.surface
                Column {
                    id: noteText
                    x: 12; y: 10; width: parent.width - 24; spacing: 2
                    NText { width: parent.width; text: row.title; px: 13; font.weight: Font.DemiBold }
                    NText { width: parent.width; visible: !!row.body; text: row.body; color: Theme.soft; px: 12.5; wrapMode: Text.Wrap }
                }
            }
        }
    }

    // An open question: its answers, without repeating the question above.
    Item {
        objectName: "answerStrip"
        visible: !!notch.confirmCard.card_id
        width: parent.width; height: visible ? 40 : 0
        NText {
            x: 16; anchors.verticalCenter: parent.verticalCenter
            text: "Waiting for your answer"; color: Theme.dim; px: 12; wrapMode: Text.NoWrap
        }
        Row {
            anchors.right: parent.right; anchors.rightMargin: 12; anchors.verticalCenter: parent.verticalCenter
            spacing: 8
            Repeater {
                model: notch.confirmCard.answers || []
                NButton {
                    objectName: "answerButton"
                    required property var modelData
                    height: 30; implicitHeight: 30
                    text: modelData.label
                    enabled: !notch.confirmCard.sent
                    ink: enabled ? Theme.fg : Theme.dim
                    onClicked: { notch.answer(notch.confirmCard.card_id, modelData.text); list.toEnd() }
                }
            }
        }
    }

    // What is attached, as TENKA reported it.
    Item {
        objectName: "attachChip"
        visible: !!notch.attachment.state
        width: parent.width; height: visible ? chipBox.height + 6 : 0
        Rectangle {
            id: chipBox
            x: 12; y: 6; width: parent.width - 24; height: chipText.height + 14; radius: 10
            color: Theme.surface
            border.color: notch.attachment.state === "failed" ? Theme.dim : Theme.line
            Column {
                id: chipText
                x: 12; y: 7; width: parent.width - 48; spacing: 1
                NText {
                    width: parent.width; px: 12.5; font.weight: Font.DemiBold
                    wrapMode: Text.NoWrap; elide: Text.ElideMiddle
                    textFormat: Text.PlainText
                    text: (notch.attachment.state === "preparing" ? "Reading… "
                           : notch.attachment.state === "failed" ? "Not attached " : "")
                          + (notch.attachment.name || "")
                }
                NText {
                    width: parent.width; px: 11.5; color: Theme.soft
                    visible: !!notch.attachment.note
                    wrapMode: Text.Wrap; textFormat: Text.PlainText
                    text: notch.attachment.note || ""
                }
            }
            NText {
                objectName: "attachRemove"
                anchors.right: parent.right; anchors.rightMargin: 12
                anchors.verticalCenter: parent.verticalCenter
                text: "✕"; color: Theme.soft; px: 13; wrapMode: Text.NoWrap
                TapHandler { margin: 8; onTapped: notch.removeAttachment() }
            }
        }
    }

    FileDialog {
        id: attachDialog
        objectName: "attachDialog"
        title: "Attach a file"
        fileMode: FileDialog.OpenFile
        onAccepted: notch.attachFile(selectedFile.toString())
        onVisibleChanged: notch.holdOpen(objectName, visible)
    }

    Item {
        width: parent.width; height: box.height + 18
        // Where a link really goes, before it is clicked. Floats over the
        // input, taking no room of its own.
        Rectangle {
            objectName: "linkAddress"
            property string address: list.address
            visible: !!address
            z: 1
            x: 12; y: 6; width: parent.width - 24; height: 24; radius: 8
            color: Theme.raised; border.color: Theme.line
            NText {
                x: 10; width: parent.width - 20
                anchors.verticalCenter: parent.verticalCenter
                text: parent.address
                color: Theme.soft; px: 11.5
                wrapMode: Text.NoWrap; elide: Text.ElideMiddle
            }
        }
        Rectangle {
            id: box
            objectName: "chatBox"
            x: 12; y: 6; width: parent.width - 24; radius: 12
            // Grows with what is typed, to about five lines, then scrolls.
            height: Math.min(Math.max(40, entry.implicitHeight), 118)
            color: Theme.surface; border.color: Theme.line
            Rectangle {
                objectName: "attachButton"
                x: 4; anchors.bottom: parent.bottom; anchors.bottomMargin: 4
                width: 30; height: 32; color: "transparent"
                ClipIcon { anchors.centerIn: parent }
                TapHandler { enabled: !notch.locked; onTapped: attachDialog.open() }
            }
            Rectangle {
                objectName: "cropButton"
                x: 34; anchors.bottom: parent.bottom; anchors.bottomMargin: 4
                width: 30; height: 32; color: "transparent"
                CropIcon { anchors.centerIn: parent }
                TapHandler { enabled: !notch.locked; onTapped: notch.startCrop() }
            }
            Flickable {
                x: 66; width: parent.width - 144; height: parent.height
                clip: true; boundsBehavior: Flickable.StopAtBounds
                // Text that fits is never scrolled: it starts 10px low otherwise.
                onContentYChanged: if (contentHeight <= height && contentY !== 0) contentY = 0
                Component.onCompleted: Qt.callLater(function () { contentY = 0 })
                TextArea.flickable: TextArea {
                    id: entry
                    objectName: "chatEntry"
                    signal accepted()
                    background: null; color: Theme.fg
                    topPadding: 10; bottomPadding: 10
                    wrapMode: TextEdit.Wrap
                    textFormat: TextEdit.PlainText
                    font.family: Theme.face; font.pointSize: 13.5 * Theme.pt
                    font.hintingPreference: Font.PreferNoHinting
                    placeholderText: notch.phase === "listening" ? "Listening…" : "Message TENKA"
                    placeholderTextColor: Theme.dim
                    enabled: !notch.locked
                    // The window takes the keyboard only from here (bridge.wantFocus).
                    onPressed: { notch.wantFocus(true); forceActiveFocus() }
                    onActiveFocusChanged: if (!activeFocus) notch.wantFocus(false)
                    onAccepted: {
                        if (text.trim() === "") return
                        notch.sendChat(text); clear(); list.toEnd()
                    }
                    // Shift+Enter is left to the editor: it makes a new line.
                    function enter(event) {
                        if (event.modifiers & Qt.ShiftModifier) event.accepted = false
                        else accepted()
                    }
                    Keys.onReturnPressed: function(event) { enter(event) }
                    Keys.onEnterPressed: function(event) { enter(event) }
                    Keys.onEscapePressed: notch.collapse()
                }
            }
            Rectangle {
                objectName: "micButton"
                anchors.right: parent.right; anchors.rightMargin: 40
                anchors.bottom: parent.bottom; anchors.bottomMargin: 4
                width: 32; height: 32; radius: 16
                // Drawn from mic_state, what the recorder really did, not the press.
                color: notch.micOn ? Theme.cyan : "transparent"
                MicIcon { anchors.centerIn: parent; ink: notch.micOn ? Theme.bg : Theme.soft }
                TapHandler { enabled: !notch.locked; onTapped: notch.toggleMic() }
            }
            SendButton {
                objectName: "sendButton"
                anchors.right: parent.right; anchors.rightMargin: 4
                anchors.bottom: parent.bottom; anchors.bottomMargin: 4
                ready: entry.text.trim() !== ""
                // Text typed while she is busy is an answer: it can still be sent.
                stopping: !ready && ["thinking", "speaking", "working"].indexOf(notch.phase) >= 0
                onSend: entry.accepted()
            }
        }
    }
}
