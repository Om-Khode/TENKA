// Text in the notch's face, sized in design pixels (`px`).
import QtQuick

Text {
    property real px: 13
    color: Theme.fg
    font.family: Theme.face
    font.pointSize: px * Theme.pt
    font.hintingPreference: Font.PreferNoHinting
    wrapMode: Text.WordWrap
}
