// A crop frame: two overlapping corners.
import QtQuick

Item {
    id: icon
    property color ink: Theme.soft
    width: 16; height: 16
    Rectangle { x: 3; y: 0; width: 1.5; height: 13; color: icon.ink }
    Rectangle { x: 3; y: 11.5; width: 13; height: 1.5; color: icon.ink }
    Rectangle { x: 0; y: 3; width: 13; height: 1.5; color: icon.ink }
    Rectangle { x: 11.5; y: 3; width: 1.5; height: 13; color: icon.ink }
}
