// A segmented control: `options` is a list of {value, label}; `picked` fires
// with the value. Used for the tabs; Task 8's choice rows reuse it with
// `track: Theme.bg`, `weight: Font.Normal`, `idleInk: Theme.dim`.
import QtQuick

Rectangle {
    id: seg
    property var options: []
    property string current: ""
    property color track: Theme.surface
    property color idleInk: Theme.soft
    property int weight: Font.DemiBold
    property real itemHeight: 26
    property real itemPad: 20
    signal picked(string value)

    width: row.width + 4; height: itemHeight + 4; radius: 8; color: track
    Row {
        id: row
        x: 2; y: 2; spacing: 2
        Repeater {
            model: seg.options
            NButton {
                id: choice
                required property var modelData
                height: seg.itemHeight; implicitHeight: seg.itemHeight
                textPx: 12; weight: seg.weight
                implicitWidth: sizer.implicitWidth + seg.itemPad
                text: modelData.label
                fill: seg.current === modelData.value ? Theme.selected : "transparent"
                edge: "transparent"
                ink: seg.current === modelData.value ? Theme.fg : seg.idleInk
                onClicked: seg.picked(modelData.value)
                NText { id: sizer; visible: false; text: choice.text; px: 12; font.weight: seg.weight }
            }
        }
    }
}
