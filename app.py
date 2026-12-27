from __future__ import annotations

import sys

from PySide6.QtWidgets import QApplication

from island_repacker.i18n import saved_choice, set_language


def main() -> int:
    application = QApplication(sys.argv)
    application.setApplicationName("Island Days 3DS Translation Repacker")
    application.setOrganizationName("JAV CIF")
    set_language(saved_choice())

    from island_repacker.ui import MainWindow

    window = MainWindow()
    for argument in sys.argv[1:]:
        if argument.startswith("--project="):
            window.open_project_file(argument.split("=", 1)[1])
    window.show()
    return application.exec()


if __name__ == "__main__":
    raise SystemExit(main())
