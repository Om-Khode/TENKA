// A paperclip: two nested loops.
import QtQuick

Item {
    id: icon
    property color ink: Theme.soft
    width: 14; height: 18
    rotation: 35
    Rectangle { x: 3; y: 0; width: 9; height: 17; radius: 4.5; color: "transparent"; border.width: 1.5; border.color: icon.ink }
    Rectangle { x: 5.5; y: 4; width: 4; height: 10; radius: 2; color: "transparent"; border.width: 1.5; border.color: icon.ink }
}
