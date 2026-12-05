// Contextual: what was just said, or a card that needs a look.
import QtQuick

Column {
    id: activity
    readonly property bool hasCard: !!notch.card.card_id
    width: 360

    Item {
        width: parent.width; height: 40
        Head { x: 12; anchors.verticalCenter: parent.verticalCenter }
        Indicator { anchors.right: parent.right; anchors.rightMargin: 14; anchors.verticalCenter: parent.verticalCenter }
        TapHandler { onTapped: notch.open() }
    }
    Column {
        visible: !activity.hasCard
        x: 16; width: parent.width - 32; spacing: 4; bottomPadding: 16
        NText {
            width: parent.width; px: 15
            maximumLineCount: 8; elide: Text.ElideRight
            color: notch.phase === "thinking" && !notch.replyText ? Theme.dim : Theme.fg
            text: notch.replyText || notch.transcript || "Listening…"
        }
        NText {
            visible: notch.phase === "thinking" && !notch.replyText && !!notch.detail
            width: parent.width; text: notch.detail; color: Theme.dim; px: 12
        }
    }
    CardView {
        visible: activity.hasCard
        x: 16; width: parent.width - 32
        card: notch.card
    }
}
