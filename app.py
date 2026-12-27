from __future__ import annotations

import sys

from PySide6.QtWidgets import QApplication

from island_repacker.ui import MainWindow


def main() -> int:
    application = QApplication(sys.argv)
    application.setApplicationName("Island Days 3DS Translation Repacker")
    application.setOrganizationName("JAV CIF")
    window = MainWindow()
    window.show()
    return application.exec()


if __name__ == "__main__":
    raise SystemExit(main())
