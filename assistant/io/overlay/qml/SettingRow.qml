// One quick setting, drawn from its row alone (bridge.settings_groups):
// label, hint, a control chosen by `row.control`, and the line under it
// (not saved, or applies after a restart). Knows no setting by name.
// The value and the note are read by key, re-read on `valueRevision`.
import QtQuick
import QtQuick.Controls.Basic

Item {
    id: setting
    property var row: ({})
    property bool first: false
    objectName: "settingRow"
    // A delegate being torn down can see `row` go undefined first.
    readonly property var spec: row || ({})
    readonly property string key: spec.key || ""
    readonly property var value: (notch.valueRevision, notch.settingValue(key))
    readonly property var note: (notch.valueRevision, notch.settingNote(key))
    // A wide control (a choice with many or long names) goes under the text.
    readonly property bool stacked: controlWidth > width * 0.6
    readonly property real textWidth: stacked ? width - 24 : width - 36 - controlWidth

    width: parent ? parent.width : 0
    readonly property real controlWidth: control.item ? control.item.width : 0
    readonly property real controlHeight: control.item ? control.item.height : 0
    // Text and control side by side, or the control under the text.
    readonly property real bodyHeight: stacked ? text.height + 10 + controlHeight
                                               : Math.max(text.height, controlHeight)
    height: bodyHeight + 24

    Rectangle { visible: !setting.first; width: parent.width; height: 1; color: Theme.raised }

    Column {
        id: text
        x: 12; y: 12
        width: setting.textWidth
        spacing: 2
        NText { width: parent.width; text: setting.spec.label || ""; px: 13 }
        NText { width: parent.width; visible: !!setting.spec.hint; text: setting.spec.hint || ""; color: Theme.dim; px: 11.5 }
        NText {
            objectName: "settingNote"
            width: parent.width; visible: !!setting.note.text; text: setting.note.text || ""; px: 11.5
            color: setting.note.kind === "error" ? Theme.amber : Theme.soft
        }
    }

    Loader {
        id: control
        x: setting.stacked ? 12 : setting.width - 12 - setting.controlWidth
        y: 12 + (setting.stacked ? text.height + 10 : (setting.bodyHeight - setting.controlHeight) / 2)
        sourceComponent: setting.spec.control === "toggle" ? toggle
                       : setting.spec.control === "slider" ? slider
                       : setting.spec.control === "choice" ? choice : null
    }

    Component {
        id: toggle
        Toggle {
            objectName: "settingToggle"
            enabled: !notch.locked
            on: setting.value === true
            onFlipped: function (to) { notch.setValue(setting.key, to) }
        }
    }

    Component {
        id: slider
        Row {
            spacing: 10
            Slider {
                id: s
                objectName: "settingSlider"
                width: 120; height: 20
                anchors.verticalCenter: parent.verticalCenter
                enabled: !notch.locked
                focusPolicy: Qt.NoFocus
                from: Number(setting.spec.minimum); to: Number(setting.spec.maximum)
                stepSize: Number(setting.spec.step) || 0
                snapMode: Slider.SnapAlways
                // The bridge's value, except while a finger is on it.
                Binding on value { when: !s.pressed; value: Number(setting.value); restoreMode: Binding.RestoreNone }
                onMoved: notch.setValue(setting.key, Number(value.toFixed(4)))
                background: Rectangle {
                    y: s.height / 2 - 2; width: s.width; height: 4; radius: 2; color: Theme.track
                    Rectangle { width: s.visualPosition * parent.width; height: 4; radius: 2; color: Theme.cyan }
                }
                handle: Rectangle {
                    x: s.visualPosition * (s.width - 14); y: s.height / 2 - 7
                    width: 14; height: 14; radius: 7; color: Theme.cyan
                }
            }
            NText {
                anchors.verticalCenter: parent.verticalCenter
                width: 34; wrapMode: Text.NoWrap; color: Theme.soft
                text: Number(s.value).toFixed(2).replace(/0$/, "")
            }
        }
    }

    Component {
        id: choice
        Segmented {
            objectName: "settingChoice"
            enabled: !notch.locked
            options: setting.spec.choices || []
            current: String(setting.value)
            track: Theme.bg; weight: Font.Normal; idleInk: Theme.dim
            itemHeight: 24; itemPad: 18
            onPicked: function (value) { notch.setValue(setting.key, value) }
        }
    }
}
