// A contextual card: a question with the answers it declared, or a notice.
import QtQuick

Column {
    id: view
    property var card: ({})
    readonly property bool asks: card.kind === "confirm"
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
        NButton {
            visible: !view.asks; text: "Dismiss"; fill: Theme.surface
            onClicked: notch.dismiss(view.card.card_id)
        }
        NButton {
            visible: !view.asks; text: "Open chat"
            fill: Theme.cyan; ink: Theme.bg; edge: Theme.cyan
            onClicked: notch.open()
        }
    }
}
