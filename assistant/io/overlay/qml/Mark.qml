// TENKA's status mark: an open ring with a crystal shard in its gap. The ring
// turns cyan and breathes while she listens; the crystal orbits while she
// thinks or works, pulses while she speaks, and turns amber when she asks.
// Every animation runs only while its phase needs it, and none with reduced
// motion: then each phase is a still pose.
import QtQuick
import QtQuick.Shapes

Item {
    id: mark
    objectName: "mark"
    property string phase: notch.phase
    readonly property bool still: notch.reducedMotion
    // `visible` is the effective one: a mark in a hidden view animates nothing.
    readonly property bool moving: visible && !still
    readonly property bool orbiting: phase === "thinking" || phase === "working"
    width: 16; height: 16

    // ─── Geometry (16px box, fitted to the design sheet) ────────────────────
    // Angles in degrees, 0 at three o'clock, clockwise. The gap sits between
    // the two ends of the arc; the crystal's centre sits on the ring at 45.
    readonly property real radius: 7.2          // the ring's centre line
    readonly property real gapStart: -82        // where the arc ends, at the top
    readonly property real gapEnd: -7           // where it starts, at the right
    readonly property real crystalAngle: -45
    readonly property real crystalLength: 6.1   // along the ring's radius
    readonly property real crystalWidth: 3.6

    Shape {
        id: ring
        objectName: "markRing"
        anchors.fill: parent
        antialiasing: true
        preferredRendererType: Shape.CurveRenderer
        ShapePath {
            strokeWidth: 1.5
            strokeColor: mark.phase === "listening" ? Theme.cyan
                       : mark.orbiting ? Theme.faint : Theme.fg
            fillColor: "transparent"
            capStyle: ShapePath.RoundCap
            PathAngleArc {
                centerX: 8; centerY: 8
                radiusX: mark.radius; radiusY: mark.radius
                startAngle: mark.gapEnd
                sweepAngle: 360 - (mark.gapEnd - mark.gapStart)
            }
        }
        SequentialAnimation on scale {
            objectName: "ringPulse"
            running: mark.phase === "listening" && mark.moving; loops: Animation.Infinite
            onRunningChanged: if (!running) ring.scale = 1
            NumberAnimation { to: 1.2; duration: 800; easing.type: Easing.InOutSine }
            NumberAnimation { to: 1.0; duration: 800; easing.type: Easing.InOutSine }
        }
    }

    // The crystal's layer: the whole box, so turning it carries the crystal
    // round the ring about the centre.
    Item {
        id: orbit
        objectName: "markOrbit"
        anchors.fill: parent
        RotationAnimator on rotation {
            objectName: "orbitSpin"
            running: mark.orbiting && mark.moving; loops: Animation.Infinite
            from: 0; to: 360; duration: 1000
            onRunningChanged: if (!running) orbit.rotation = 0
        }

        Item {
            id: crystal
            objectName: "markCrystal"
            readonly property real cx: 8 + mark.radius * Math.cos(mark.crystalAngle * Math.PI / 180)
            readonly property real cy: 8 + mark.radius * Math.sin(mark.crystalAngle * Math.PI / 180)
            // Light upper-left facet, deeper lower-right one.
            readonly property color light: mark.phase === "attention" ? Theme.amberLight
                                         : mark.phase === "stopped" ? Theme.softLight : Theme.cyanLight
            readonly property color deep: mark.phase === "attention" ? Theme.amber
                                        : mark.phase === "stopped" ? Theme.soft : Theme.cyan
            width: mark.crystalWidth; height: mark.crystalLength
            x: cx - width / 2; y: cy - height / 2
            rotation: mark.crystalAngle + 90         // long axis along the radius
            scale: mark.phase === "done" ? 1.25 : 1

            Shape {
                id: shard
                objectName: "markShard"
                anchors.fill: parent
                antialiasing: true
                preferredRendererType: Shape.CurveRenderer
                // The whole shard in the deep colour, the light facet over it:
                // two abutting antialiased halves would leave a seam.
                ShapePath {
                    strokeColor: "transparent"
                    fillColor: crystal.deep
                    startX: crystal.width / 2; startY: 0
                    PathLine { x: crystal.width; y: crystal.height / 2 }
                    PathLine { x: crystal.width / 2; y: crystal.height }
                    PathLine { x: 0; y: crystal.height / 2 }
                    PathLine { x: crystal.width / 2; y: 0 }
                }
                ShapePath {
                    strokeColor: "transparent"
                    fillColor: crystal.light
                    startX: crystal.width / 2; startY: 0
                    PathLine { x: crystal.width / 2; y: crystal.height }
                    PathLine { x: 0; y: crystal.height / 2 }
                    PathLine { x: crystal.width / 2; y: 0 }
                }
                SequentialAnimation {
                    objectName: "speakPulse"
                    running: mark.phase === "speaking" && mark.moving; loops: Animation.Infinite
                    onRunningChanged: if (!running) { shard.scale = 1; shard.opacity = 1 }
                    ParallelAnimation {
                        NumberAnimation { target: shard; property: "scale"; to: 1.2; duration: 450; easing.type: Easing.InOutSine }
                        NumberAnimation { target: shard; property: "opacity"; to: 0.55; duration: 450; easing.type: Easing.InOutSine }
                    }
                    ParallelAnimation {
                        NumberAnimation { target: shard; property: "scale"; to: 1; duration: 450; easing.type: Easing.InOutSine }
                        NumberAnimation { target: shard; property: "opacity"; to: 1; duration: 450; easing.type: Easing.InOutSine }
                    }
                }
                SequentialAnimation on opacity {
                    objectName: "attentionPulse"
                    running: mark.phase === "attention" && mark.moving; loops: Animation.Infinite
                    onRunningChanged: if (!running) shard.opacity = 1
                    NumberAnimation { to: 0.4; duration: 450 }
                    NumberAnimation { to: 1.0; duration: 450 }
                }
            }
        }
    }
}
