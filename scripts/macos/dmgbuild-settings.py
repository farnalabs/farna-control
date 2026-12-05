import os

app = defines["app"]
background = defines["background"]
volume_name = defines.get("volume_name", "Farna Control")

format = "UDZO"
files = [app]
symlinks = {"Applications": "/Applications"}
background = background
icon_locations = {os.path.basename(app): (220, 260), "Applications": (700, 260)}
window_rect = ((120, 120), (800, 500))
icon_size = 128
default_view = "icon-view"
show_status_bar = False
show_tab_view = False
show_toolbar = False
show_pathbar = False
show_sidebar = False
arrange_by = "none"
