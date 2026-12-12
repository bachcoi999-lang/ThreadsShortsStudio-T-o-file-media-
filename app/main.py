from __future__ import annotations

import sys

from PySide6.QtGui import QColor, QFont, QPalette
from PySide6.QtWidgets import QApplication

from app.ui.main_window import MainWindow


def build_light_palette() -> QPalette:
    palette = QPalette()
    palette.setColor(QPalette.ColorRole.Window, QColor("#F5F6F8"))
    palette.setColor(QPalette.ColorRole.WindowText, QColor("#1F2328"))
    palette.setColor(QPalette.ColorRole.Base, QColor("#FFFFFF"))
    palette.setColor(QPalette.ColorRole.AlternateBase, QColor("#F3F4F6"))
    palette.setColor(QPalette.ColorRole.Text, QColor("#1F2328"))
    palette.setColor(QPalette.ColorRole.Button, QColor("#FFFFFF"))
    palette.setColor(QPalette.ColorRole.ButtonText, QColor("#1F2328"))
    palette.setColor(QPalette.ColorRole.ToolTipBase, QColor("#FFFFFF"))
    palette.setColor(QPalette.ColorRole.ToolTipText, QColor("#1F2328"))
    palette.setColor(QPalette.ColorRole.PlaceholderText, QColor("#8A9099"))
    palette.setColor(QPalette.ColorRole.Highlight, QColor("#2F6FEB"))
    palette.setColor(QPalette.ColorRole.HighlightedText, QColor("#FFFFFF"))
    palette.setColor(QPalette.ColorRole.Link, QColor("#2F6FEB"))
    disabled = QColor("#A0A6AF")
    for role in (
        QPalette.ColorRole.Text,
        QPalette.ColorRole.ButtonText,
        QPalette.ColorRole.WindowText,
    ):
        palette.setColor(QPalette.ColorGroup.Disabled, role, disabled)
    return palette


def main() -> int:
    app = QApplication(sys.argv)
    app.setApplicationName("Threads Shorts Studio")
    app.setStyle("Fusion")
    app.setPalette(build_light_palette())
    app.setFont(QFont("Segoe UI", 10))

    window = MainWindow()
    window.show()
    window.start_rvc_if_enabled()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
