// Expanded: header with tabs and collapse, then the tab's content.
// Tabs come from the bridge: Chat now; Settings (Task 8) and the recovery
// Key (Task 7) join it there.
import QtQuick

Column {
    id: expanded
    width: 440

    Item {
        width: parent.width; height: 48
        Head { x: 14; anchors.verticalCenter: parent.verticalCenter }
        Row {
            anchors.right: parent.right; anchors.rightMargin: 10; anchors.verticalCenter: parent.verticalCenter
            spacing: 9
            Segmented {
                anchors.verticalCenter: parent.verticalCenter
                options: notch.tabs.map(function (t) { return {value: t, label: t.charAt(0).toUpperCase() + t.slice(1)} })
                current: notch.tab
                onPicked: function (value) { notch.selectTab(value) }
            }
            Chevron { anchors.verticalCenter: parent.verticalCenter }
        }
    }
    Rectangle { width: parent.width; height: 1; color: Theme.divider }
    ChatView { visible: notch.tab === "chat"; width: parent.width }
}
