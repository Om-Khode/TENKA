// A flat button: `fill`, `ink` and `edge` colours, `weight` of its caption.
import QtQuick
import QtQuick.Controls.Basic

AbstractButton {
    id: btn
    property color fill: Theme.raised
    property color ink: Theme.fg
    property color edge: Theme.line
    property real textPx: 12.5
    property int weight: Font.DemiBold
    property real radius: 8
    implicitHeight: 32
    implicitWidth: caption.implicitWidth + 24
    hoverEnabled: true
    focusPolicy: Qt.NoFocus
    background: Rectangle {
        radius: btn.radius
        border.color: btn.edge
        color: btn.hovered && btn.enabled && btn.fill.a ? Qt.lighter(btn.fill, 1.15) : btn.fill
    }
    contentItem: NText {
        id: caption
        text: btn.text
        color: btn.ink
        px: btn.textPx
        font.weight: btn.weight
        horizontalAlignment: Text.AlignHCenter
        verticalAlignment: Text.AlignVCenter
        wrapMode: Text.NoWrap
    }
}
