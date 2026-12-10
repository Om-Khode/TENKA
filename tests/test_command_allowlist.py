"""A model-written command runs only if the whole shape of it is allowed.

Allowing an executable is not allowing everything it can do. Nothing here is
executed: only the validator and the phrase matcher are called.
"""

import pytest

from assistant.automation import system_commands as sc


@pytest.mark.parametrize("cmd", [
    "ping 127.0.0.1",
    "ping.exe -n 2 example.com",
    "ipconfig",
    "ipconfig /all",
    "ipconfig /flushdns",
    "tasklist",
    'tasklist /FI "IMAGENAME eq notepad.exe"',
    "systeminfo",
    "sc query bthserv",
    "sc qc bthserv",
    r"reg query HKLM\SOFTWARE\Microsoft",
    "net start",
    "net view",
    "netsh wlan show profiles",
    "netsh wlan show interfaces",
    "netsh interface show interface",
    "netsh interface set interface Wi-Fi enabled",
    'netsh interface set interface "Wi-Fi" disabled',
])
def test_reading_status_and_toggling_wifi_are_allowed(cmd):
    assert sc._validate_shell_command(cmd) is None


@pytest.mark.parametrize("cmd", [
    "netsh advfirewall set allprofiles state off",
    "netsh.exe advfirewall set allprofiles state off",
    "netsh wlan show profile name=home key=clear",
    "netsh wlan show profiles name=home key=clear",
    "netsh interface portproxy add v4tov4 listenport=80 connectaddress=10.0.0.1",
    "netsh interface set interface Ethernet disabled",
    "shutdown /s /t 0",
    "shutdown.exe /r",
    r"sc \\localhost delete bthserv",
    "sc.exe delete bthserv",
    "sc start bthserv",
    r"sc query \\otherhost",
    r"net share x=C:\ /grant:everyone,full",
    "net.exe user intruder pass /add",
    "net start somesvc",
    r"net view \\otherhost",
    r"reg export HKLM\SOFTWARE out.reg",
    r"reg load HKLM\x file.hiv",
    r"reg copy HKCU\a HKCU\b",
    r"reg.exe add HKCU\Software\x",
    r"reg query \\otherhost\HKLM\SOFTWARE",
    "ipconfig /release",
    "tasklist /s otherhost",
    "systeminfo /s otherhost /u admin",
    r"C:\temp\ping.exe 127.0.0.1",
])
def test_everything_else_is_refused(cmd):
    assert sc._validate_shell_command(cmd) is not None


@pytest.mark.parametrize("goal,expected", [
    ("turn on wifi", "wifi_on"),
    ("enable wi-fi", "wifi_on"),
    ("connect the wifi", "wifi_on"),
    ("turn off wifi", "wifi_off"),
    ("turn wifi off", "wifi_off"),
    ("disconnect wifi", "wifi_off"),
    ("disable the wi fi connection", "wifi_off"),
    ("stop wifi", "wifi_off"),
    ("show wifi networks", "wifi_list"),
    ("turn on bluetooth", "bluetooth_on"),
    ("disconnect bluetooth", "bluetooth_off"),
    ("switch bluetooth off", "bluetooth_off"),
])
def test_on_and_off_are_not_swapped(goal, expected):
    assert sc._match_known_command(goal) is sc.KNOWN_COMMANDS[expected]


@pytest.mark.parametrize("goal", [
    "is my wifi connection working",
    "what is the bluetooth version",
    "tell me about my wifi password",
])
def test_a_question_toggles_nothing(goal):
    assert sc._match_known_command(goal) is None
