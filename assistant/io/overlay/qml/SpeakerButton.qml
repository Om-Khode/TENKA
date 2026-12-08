// Mute her voice. Drawn from the stored setting, not from the press.
import QtQuick

Item {
    id: button
    readonly property bool muted: {
        notch.valueRevision
        return notch.settingValue("tts_muted") === true
    }
    readonly property color ink: muted ? Theme.dim : Theme.soft
    width: 24; height: 24
    // Speaker: a box and a cone.
    Rectangle { x: 3; y: 9; width: 4; height: 6; color: button.ink }
    Item {
        x: 6; y: 5; width: 6; height: 14; clip: true
        Rectangle { x: 2; y: 2; width: 10; height: 10; rotation: 45; color: button.ink }
    }
    // Sound waves, or a cross when muted.
    Rectangle { visible: !button.muted; x: 15; y: 9; width: 1.5; height: 6; radius: 0.75; color: button.ink }
    Rectangle { visible: !button.muted; x: 18.5; y: 6.5; width: 1.5; height: 11; radius: 0.75; color: button.ink }
    Rectangle { visible: button.muted; x: 14; y: 11.25; width: 8; height: 1.5; rotation: 45; color: button.ink }
    Rectangle { visible: button.muted; x: 14; y: 11.25; width: 8; height: 1.5; rotation: -45; color: button.ink }
    TapHandler {
        enabled: !notch.locked
        onTapped: notch.setValue("tts_muted", !button.muted)
    }
}
