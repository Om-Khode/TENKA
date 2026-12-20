// A contextual card: a question with the answers it declared, or a notice.
import QtQuick

Column {
    id: view
    property var card: ({})
    readonly property bool asks: card.kind === "confirm"
    readonly property bool hidden: card.kind === "private"
    spacing: 12; bottomPadding: 14

    Column {
        width: parent.width; spacing: 3
        NText { width: parent.width; text: view.card.title || ""; px: 14; font.weight: Font.DemiBold
                maximumLineCount: 6; elide: Text.ElideRight }
        NText { width: parent.width; visible: !!view.card.body; text: view.card.body || ""; color: Theme.soft
                maximumLineCount: 6; elide: Text.ElideRight }
    }
    Row {
        anchors.right: parent.right; spacing: 8
        // Only the answers the question declared; each sends its exact text.
        Repeater {
            model: view.asks ? view.card.answers : []
            NButton {
                required property var modelData
                text: modelData.label
                enabled: !view.card.sent
                ink: enabled ? Theme.fg : Theme.dim
                onClicked: notch.answer(view.card.card_id, modelData.text)
            }
        }
        // A question about a private card of its own: that card can be read
        // before answering. Offered only while it is the card in front -- any
        // other private card (a token, recovery words) is never put on screen
        // from a question.
        NButton {
            objectName: "showPrivate"
            visible: view.asks && !!view.card.private
                     && notch.privateCard.card_id === view.card.private
            text: "See card"; fill: Theme.surface
            enabled: !notch.locked
            onClicked: notch.openPrivateCard(view.card.private)
        }
        NButton {
            visible: !view.asks && !view.hidden; text: "Dismiss"; fill: Theme.surface
            onClicked: notch.dismiss(view.card.card_id)
        }
        // A private card's secret is never drawn here: only the way to it.
        NButton {
            objectName: "openPrivate"
            visible: view.hidden; text: "Open"
            enabled: !notch.locked
            fill: Theme.cyan; ink: Theme.bg; edge: Theme.cyan
            onClicked: notch.openPrivate()
        }
        NButton {
            visible: !view.asks && !view.hidden; text: "Open chat"
            fill: Theme.cyan; ink: Theme.bg; edge: Theme.cyan
            onClicked: { notch.open(); notch.selectTab("chat") }
        }
    }
}
