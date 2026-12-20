// The private tab: one secret shown once (a recovery key, a device token, a
// pairing code), a hidden input asking for one, or text only the person may
// read (pieces of a page waiting for a yes). Exists only while such a card is
// open. Everything is plain text; every action goes through the bridge, which
// refuses all of them while TENKA is acting.
//
// The window is a fixed height, so a card of any length must fit in it: what
// the card shows scrolls, and its input, message and buttons stay pinned
// below, always in reach. A yes is asked about what is on a card, so all of
// it has to be readable.
import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Dialogs

Item {
    id: view
    readonly property var card: notch.privateCard
    readonly property bool asking: card.type === "ask_secret"
    readonly property var words: card.words || []
    readonly property var qr: card.qr || []
    // The window is 680 tall; the shell sits up to 10 below its top, under a
    // 49 header. The same cap as the settings list.
    readonly property real maxHeight: 520
    readonly property real inset: 14
    width: parent.width
    height: Math.min(shown.implicitHeight, Math.max(0, maxHeight - footer.height))
            + footer.height

    // Nothing typed or picked for one card is kept for the next, and no
    // dialog stays open once TENKA starts acting.
    readonly property string cardId: card.card_id || ""
    readonly property bool locked: notch.locked
    function forget() { hidden.clear(); saveDialog.close(); openDialog.close() }
    onCardIdChanged: forget()
    onLockedChanged: if (locked) forget()
    // New content starts at its top: a new card, or the same card shown
    // again with new text.
    readonly property string content: [cardId, card.title || "", card.note || "",
                                       card.body || "", qr.length].join("\u0000")
    onContentChanged: flick.contentY = 0

    // ─── What the card shows: scrolls when longer than the window allows ──
    Flickable {
        id: flick
        objectName: "privateScroll"
        width: parent.width; height: parent.height - footer.height
        contentWidth: width; contentHeight: shown.implicitHeight
        boundsBehavior: Flickable.StopAtBounds
        clip: true
        ScrollBar.vertical: ScrollBar {
            id: bar
            policy: shown.implicitHeight > flick.height + 0.5 ? ScrollBar.AlwaysOn : ScrollBar.AlwaysOff
            padding: 3
            contentItem: Rectangle { implicitWidth: 3; radius: 1.5; color: bar.pressed || bar.hovered ? Theme.soft : Theme.thumb }
        }

        Column {
            id: shown
            x: view.inset; width: view.width - 2 * view.inset
            spacing: 12; topPadding: 14; bottomPadding: 12

            Column {
                width: parent.width; spacing: 3
                NText { width: parent.width; text: view.card.title || ""; px: 14; font.weight: Font.DemiBold }
                NText { width: parent.width; visible: !!view.card.note; text: view.card.note || ""; color: Theme.soft; px: 12.5 }
            }

            // A recovery key: its words, numbered.
            Rectangle {
                objectName: "keyWords"
                visible: view.words.length > 0
                width: parent.width; height: visible ? wordGrid.height + 12 : 0; radius: 12; color: Theme.surface
                Grid {
                    id: wordGrid
                    x: 6; y: 6; columns: 3; spacing: 4
                    Repeater {
                        model: view.words
                        Row {
                            required property int index
                            required property string modelData
                            width: (shown.width - 20) / 3; height: 30; spacing: 8; leftPadding: 8
                            NText { text: index + 1; color: Theme.thumb; px: 10.5; width: 14; wrapMode: Text.NoWrap; anchors.verticalCenter: parent.verticalCenter }
                            NText { text: modelData; font.family: "Consolas"; px: 12.5; wrapMode: Text.NoWrap; anchors.verticalCenter: parent.verticalCenter }
                        }
                    }
                }
            }

            // Any other secret, or text for the person only: in a fixed-width face.
            Rectangle {
                objectName: "secretBody"
                visible: !view.asking && view.words.length === 0 && !!view.card.body
                width: parent.width; height: visible ? bodyText.height + 20 : 0; radius: 12; color: Theme.surface
                NText {
                    id: bodyText
                    objectName: "secretBodyText"
                    x: 12; y: 10; width: parent.width - 24
                    text: view.card.body || ""; font.family: "Consolas"; px: 13
                    wrapMode: Text.WrapAnywhere
                }
            }

            // A code to scan.
            Rectangle {
                objectName: "qrCode"
                visible: view.qr.length > 0
                readonly property real cell: view.qr.length > 0 ? Math.max(2, Math.floor(200 / view.qr.length)) : 0
                anchors.horizontalCenter: parent.horizontalCenter
                width: visible ? cell * view.qr.length : 0; height: width
                color: "white"
                Canvas {
                    id: qrCanvas
                    anchors.fill: parent
                    renderStrategy: Canvas.Immediate
                    onPaint: {
                        var ctx = getContext("2d")
                        ctx.fillStyle = "white"
                        ctx.fillRect(0, 0, width, height)
                        ctx.fillStyle = "black"
                        var rows = view.qr, c = parent.cell
                        for (var y = 0; y < rows.length; y++)
                            for (var x = 0; x < rows[y].length; x++)
                                if (rows[y].charAt(x) === "1")
                                    ctx.fillRect(x * c, y * c, c, c)
                    }
                }
            }
        }
    }
    onQrChanged: qrCanvas.requestPaint()

    // ─── Pinned below: the input, what happened, the buttons ──────────────
    Column {
        id: footer
        x: view.inset; y: flick.height; width: view.width - 2 * view.inset
        spacing: 12; bottomPadding: 14

        // A hidden input, for a secret TENKA is asking for.
        Rectangle {
            visible: view.asking
            width: parent.width; height: visible ? 40 : 0; radius: 12
            color: Theme.surface; border.color: Theme.line
            TextField {
                id: hidden
                objectName: "secretEntry"
                x: 6; width: parent.width - 12; height: parent.height
                background: null; color: Theme.fg
                echoMode: TextInput.Password
                font.family: Theme.face; font.pointSize: 13.5 * Theme.pt
                placeholderText: "Your 12 words"
                placeholderTextColor: Theme.dim
                enabled: !notch.locked
                onPressed: { notch.wantFocus(true); forceActiveFocus() }
                onActiveFocusChanged: if (!activeFocus) notch.wantFocus(false)
                onAccepted: { notch.submitSecret(view.card.card_id, text); clear() }
                Keys.onEscapePressed: { clear(); notch.collapse() }
            }
        }

        NText {
            objectName: "privateMessage"
            visible: !!view.card.message
            width: parent.width; text: view.card.message || ""; color: Theme.soft; px: 12
        }

        Row {
            visible: view.asking
            anchors.right: parent.right; spacing: 8
            NButton {
                objectName: "loadFile"
                text: "Load recovery file…"; enabled: !notch.locked
                onClicked: { openDialog.cardId = view.card.card_id; openDialog.open() }
            }
            NButton {
                objectName: "submitSecret"
                text: "Send"; enabled: !notch.locked && hidden.text.length > 0
                fill: enabled ? Theme.cyan : Theme.surface; ink: enabled ? Theme.bg : Theme.thumb
                edge: enabled ? Theme.cyan : Theme.raised
                onClicked: { notch.submitSecret(view.card.card_id, hidden.text); hidden.clear() }
            }
        }

        Row {
            visible: !view.asking
            width: parent.width; spacing: 8
            readonly property int count: (view.card.canSave ? 1 : 0) + (view.card.canCopy ? 1 : 0) + 1
            readonly property real each: (width - 8 * (count - 1)) / count
            NButton {
                objectName: "saveFile"
                visible: !!view.card.canSave
                width: parent.each; height: 34
                text: view.card.saved ? "Saved" : "Save file…"
                ink: view.card.saved ? Theme.cyan : Theme.fg
                enabled: !notch.locked
                onClicked: { saveDialog.cardId = view.card.card_id; saveDialog.open() }
            }
            NButton {
                objectName: "copySecret"
                visible: !!view.card.canCopy
                width: parent.each; height: 34
                text: view.card.copied ? "Copied" : "Copy"
                ink: view.card.copied ? Theme.cyan : Theme.fg
                enabled: !notch.locked
                onClicked: notch.copySecret(view.card.card_id)
            }
            NButton {
                objectName: "finishSecret"
                width: parent.each; height: 34
                text: view.card.doneLabel || "Done"
                enabled: !notch.locked && !!view.card.canDone
                fill: enabled ? Theme.cyan : Theme.surface; ink: enabled ? Theme.bg : Theme.thumb
                edge: enabled ? Theme.cyan : Theme.raised
                onClicked: notch.finish(view.card.card_id)
            }
        }
    }

    FileDialog {
        id: saveDialog
        objectName: "saveDialog"
        title: "Save recovery key"
        fileMode: FileDialog.SaveFile
        defaultSuffix: "txt"
        nameFilters: ["Text files (*.txt)"]
        property string cardId: ""
        onAccepted: notch.saveTo(cardId, selectedFile.toString())
        // A press in the dialog is outside the notch: it must not collapse it.
        onVisibleChanged: notch.holdOpen(objectName, visible)
    }
    FileDialog {
        id: openDialog
        objectName: "openDialog"
        title: "Load recovery file"
        fileMode: FileDialog.OpenFile
        nameFilters: ["Text files (*.txt)", "All files (*)"]
        property string cardId: ""
        onAccepted: notch.loadFrom(cardId, selectedFile.toString())
        onVisibleChanged: notch.holdOpen(objectName, visible)
    }
}
