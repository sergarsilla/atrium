"""Terminal colours tuned to sit inside a libadwaita window."""

from gi.repository import Gdk

_DARK = (
    "#e6e7ef",
    "#14141a",
    [
        "#241f31", "#e01b24", "#2ec27e", "#e5a50a", "#3584e4", "#9141ac", "#2190a4", "#c0bfbc",
        "#5e5c64", "#f66151", "#57e389", "#f8e45c", "#62a0ea", "#c061cb", "#4fd2fd", "#f6f5f4",
    ],
)

_LIGHT = (
    "#20212b",
    "#fdfdff",
    [
        "#241f31", "#c01c28", "#1f8a57", "#9c6e03", "#1c71d8", "#813d9c", "#0e7b8c", "#9a9996",
        "#5e5c64", "#e01b24", "#26a269", "#b5835a", "#3584e4", "#9141ac", "#2190a4", "#3d3846",
    ],
)


def _rgba(spec: str) -> Gdk.RGBA:
    color = Gdk.RGBA()
    color.parse(spec)
    return color


def palette_for(dark: bool):
    fg, bg, colors = _DARK if dark else _LIGHT
    return _rgba(fg), _rgba(bg), [_rgba(c) for c in colors]
