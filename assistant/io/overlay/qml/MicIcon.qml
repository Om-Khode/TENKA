// A microphone: capsule, cradle, stem and foot.
import QtQuick

Item {
    id: icon
    property color ink: Theme.soft
    width: 14; height: 18
    Rectangle { x: 4; y: 0; width: 6; height: 11; radius: 3; color: icon.ink }
    // The cradle is the lower half of a ring.
    Item {
        x: 1; y: 7; width: 12; height: 7; clip: true
        Rectangle { y: -5; width: 12; height: 12; radius: 6; color: "transparent"; border.width: 1.5; border.color: icon.ink }
    }
    Rectangle { x: 6.25; y: 14; width: 1.5; height: 3; color: icon.ink }
    Rectangle { x: 4; y: 16.5; width: 6; height: 1.5; radius: 0.75; color: icon.ink }
}
