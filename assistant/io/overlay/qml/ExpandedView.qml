// Expanded: header with tabs and collapse, then the tab's content.
// Tabs come from the bridge: Chat, Settings, and a private tab (Key, Token,
// Pairing) only while a private card is open.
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
                options: notch.tabs.map(function (t) { return {value: t, label: t === "private" ? notch.privateLabel : t.charAt(0).toUpperCase() + t.slice(1)} })
                current: notch.tab
                onPicked: function (value) { notch.selectTab(value) }
            }
            SpeakerButton { objectName: "speakerButton"; anchors.verticalCenter: parent.verticalCenter }
            Chevron { anchors.verticalCenter: parent.verticalCenter }
        }
    }
    Rectangle { width: parent.width; height: 1; color: Theme.divider }
    ChatView { visible: notch.tab === "chat"; width: parent.width }
    SettingsView { visible: notch.tab === "settings"; width: parent.width }
    PrivateView { visible: notch.tab === "private" }   // sets its own inset width
}
