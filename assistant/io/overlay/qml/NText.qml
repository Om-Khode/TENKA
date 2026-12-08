// Text in the notch's face, sized in design pixels (`px`).
// Plain: what a notice or a status says is shown literally, never parsed as
// markup. The one exception is her replies (ReplyBody.qml), whose rich text
// is built from escaped words by overlay/markdown.py.
import QtQuick

Text {
    property real px: 13
    textFormat: Text.PlainText
    color: Theme.fg
    font.family: Theme.face
    font.pointSize: px * Theme.pt
    font.hintingPreference: Font.PreferNoHinting
    wrapMode: Text.WordWrap
}
