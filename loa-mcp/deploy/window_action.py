"""One typed X11 minimize request through the installed GDK backend."""

import sys
import gi

gi.require_version("Gdk", "3.0")
gi.require_version("GdkX11", "3.0")
from gi.repository import Gdk, GdkX11

if len(sys.argv) != 2:
    raise SystemExit("Expected one hexadecimal X11 window ID.")
window = int(sys.argv[1], 16)
display = Gdk.Display.get_default()
if display is None:
    raise SystemExit("X11 display unavailable.")
selected = GdkX11.X11Window.foreign_new_for_display(display, window)
if selected is None:
    raise SystemExit("Window no longer exists.")
selected.iconify()
display.flush()
display.sync()
