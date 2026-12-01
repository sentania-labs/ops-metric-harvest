"""Vendored Lattice QSS and palette, applied together with Fusion."""
import json
from pathlib import Path
from PySide6.QtGui import QColor, QPalette

ASSETS = Path(__file__).parent / "assets"


def apply_theme(app, theme="light"):
    app.setStyle("Fusion")
    palette = QPalette()
    colors = json.loads((ASSETS / "lattice-palette.json").read_text())[theme]
    for group, roles in colors.items():
        for name, color in roles.items():
            role = getattr(QPalette.ColorRole, name, None)
            if role is not None:
                palette.setColor(getattr(QPalette.ColorGroup, group), role, QColor(color))
    app.setPalette(palette)
    filename = "lattice.qss" if theme == "light" else "lattice-dark.qss"
    # Give native checkbox indicators a visible outline on the Lattice surface.
    indicators = """
    QLabel[heading="true"] { font-size: 16px; font-weight: 600; }
    QPushButton[status="warn"] { %s }
    QCheckBox::indicator { width: 14px; height: 14px; border: 1px solid palette(mid); border-radius: 2px; background: palette(base); }
    QCheckBox::indicator:checked { background: palette(highlight); border-color: palette(highlight); }
    """
    amber = "background: #fdf3d8; color: #8a6100; border: 1px solid #8a6100;" if theme == "light" else \
            "background: #3a2e0b; color: #f0c04a; border: 1px solid #f0c04a;"
    app.setStyleSheet((ASSETS / filename).read_text() + indicators % amber)
