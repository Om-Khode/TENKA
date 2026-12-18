"""Web Intelligence: questions about what one watched browser tab loaded.

The add-on records a tab, read-only, when the person asks it to, and answers
over its own loopback socket (`io/api/webintel_ws.py`). This package is
TENKA's side of those questions.

`session` reads the add-on and turns its replies into checked values. Every
string in them came from a web page or its server, so nothing here treats one
as anything but text to show the person.
"""
