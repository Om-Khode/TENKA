// One of her replies: formatted text, and code boxes that can be copied.
// The rich text here is built by overlay/markdown.py, which escapes everything
// the reply said, emits no images and links only web addresses. Nothing else
// in the notch parses markup.
import QtQuick
import QtQuick.Controls.Basic

Column {
    id: reply
    property var parts: []
    spacing: 8

    Repeater {
        model: reply.parts
        delegate: Column {
            id: part
            required property var modelData
            readonly property bool isCode: modelData.kind === "code"
            width: reply.width
            spacing: 3

            NText {
                id: rich
                objectName: "replyText"
                visible: !part.isCode
                width: parent.width
                textFormat: Text.RichText
                wrapMode: Text.Wrap
                px: 13.5
                text: part.isCode ? "" : part.modelData.html
                onLinkActivated: function (link) { notch.openLink(link) }
                HoverHandler { enabled: !!rich.hoveredLink; cursorShape: Qt.PointingHandCursor }
            }
            // Where a link really goes, before it is clicked.
            NText {
                visible: !part.isCode && !!rich.hoveredLink
                width: parent.width
                text: rich.hoveredLink
                color: Theme.dim; px: 11.5
                wrapMode: Text.NoWrap; elide: Text.ElideMiddle
            }

            Rectangle {
                visible: part.isCode
                width: parent.width
                height: visible ? head.height + scroll.height + 8 + (masked.visible ? 18 : 0) : 0
                radius: 8; color: Theme.surface; border.color: Theme.line
                Item {
                    id: head
                    width: parent.width; height: 26
                    NText {
                        x: 10; anchors.verticalCenter: parent.verticalCenter
                        text: part.isCode ? part.modelData.lang : ""
                        color: Theme.dim; px: 11.5
                    }
                    NText {
                        id: copy
                        objectName: "copyButton"
                        property bool done: false
                        anchors.right: parent.right; anchors.rightMargin: 10
                        anchors.verticalCenter: parent.verticalCenter
                        text: done ? "Copied" : "Copy"
                        color: done ? Theme.cyan : Theme.soft; px: 11.5
                        TapHandler {
                            enabled: !notch.locked
                            margin: 6
                            onTapped: { notch.copyText(part.modelData.code); copy.done = true; reset.restart() }
                        }
                        Timer { id: reset; interval: 1500; onTriggered: copy.done = false }
                    }
                }
                // Copy would hand over the placeholder: say so.
                NText {
                    id: masked
                    objectName: "maskedNote"
                    visible: part.isCode && part.modelData.code.indexOf("[REDACTED]") >= 0
                    x: 10; y: head.height + scroll.height + 3
                    text: "Something that looked like a secret is hidden here."
                    color: Theme.amber; px: 11.5
                }
                Flickable {
                    id: scroll
                    x: 10; y: head.height
                    width: parent.width - 20; height: code.implicitHeight + 4
                    contentWidth: code.implicitWidth; contentHeight: height
                    flickableDirection: Flickable.HorizontalFlick
                    boundsBehavior: Flickable.StopAtBounds
                    clip: true
                    ScrollBar.horizontal: ScrollBar {
                        policy: scroll.contentWidth > scroll.width ? ScrollBar.AsNeeded : ScrollBar.AlwaysOff
                    }
                    NText {
                        id: code
                        objectName: "codeText"
                        text: part.isCode ? part.modelData.code : ""
                        font.family: "Consolas"; px: 12.5
                        wrapMode: Text.NoWrap
                    }
                }
            }
        }
    }
}
