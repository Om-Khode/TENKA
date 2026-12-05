// Text in the notch's face, sized in design pixels (`px`).
// Always plain: what TENKA, a notice or a status says is shown literally,
// never parsed as markup (no styling, no links, no images fetched by URL).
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
