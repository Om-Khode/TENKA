// The notch's colours and type, from docs/superpowers/design/TenkaNotch.dc.html.
pragma Singleton
import QtQuick

QtObject {
    readonly property color cyan: "#00D5E8"
    readonly property color amber: "#EBB85C"
    readonly property color bg: "#09090B"
    readonly property color surface: "#18181B"
    readonly property color raised: "#222228"
    readonly property color line: "#29292F"
    readonly property color fg: "#F4F4F5"
    readonly property color soft: "#A1A1AA"
    readonly property color dim: "#71717A"
    readonly property color faint: "#3F3F46"
    readonly property color thumb: "#52525B"
    readonly property color selected: "#2A2A31"
    readonly property color bubble: "#1C1C21"
    readonly property color divider: "#1E1E23"
    readonly property color track: "#2E2E35"
    // The mark's crystal: the light facet beside each of its deep colours.
    readonly property color cyanLight: "#8AF3FC"
    readonly property color amberLight: "#F5D9A1"
    readonly property color softLight: "#D4D4D8"

    // Segoe UI Variable Text, unhinted; CSS px to Qt points, fitted to the design.
    readonly property string face: Qt.fontFamilies().indexOf("Segoe UI Variable Text") >= 0
                                   ? "Segoe UI Variable Text" : "Segoe UI"
    readonly property real pt: 0.75 * 0.964
}
