"""Library dialog: browse the notes in the output folder."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..library import detail, scan_library, source_label
from ..notes import Note


class LibraryDialog(QDialog):
    """One row per note: a meeting, an import, or a day's dictation log."""

    open_note = Signal(str)
    transcribe_requested = Signal(str)
    summarize_requested = Signal(str)
    delete_requested = Signal(str)

    def __init__(self, root: Path, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._root = Path(root)
        self._notes: list[Note] = []
        self.setWindowTitle("Library")
        self.setMinimumSize(820, 500)

        heading = QLabel("Library")
        heading.setObjectName("dialogHeading")
        self._filter = QLineEdit()
        self._filter.setPlaceholderText("Filter by title…")
        self._filter.textChanged.connect(self._apply_filter)

        self._table = QTableWidget(0, 4)
        self._table.setHorizontalHeaderLabels(["When", "Title", "Source", "Detail"])
        self._table.verticalHeader().setVisible(False)
        self._table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self._table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self._table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self._table.setAlternatingRowColors(False)
        self._table.horizontalHeader().setStretchLastSection(True)
        self._table.setColumnWidth(0, 150)
        self._table.setColumnWidth(2, 110)
        self._table.itemSelectionChanged.connect(self._update_actions)
        self._table.itemDoubleClicked.connect(lambda _item: self._open_selected())

        self._open_button = QPushButton("Open")
        self._open_button.clicked.connect(self._open_selected)
        self._transcribe_button = QPushButton("Re-transcribe")
        self._transcribe_button.clicked.connect(self._transcribe_selected)
        self._summarize_button = QPushButton("Summarize")
        self._summarize_button.clicked.connect(self._summarize_selected)
        self._reveal_button = QPushButton("Show in Finder")
        self._reveal_button.clicked.connect(self._reveal_selected)
        self._delete_button = QPushButton("Delete")
        self._delete_button.clicked.connect(self._delete_selected)
        refresh = QPushButton("Refresh")
        refresh.clicked.connect(self.reload)
        close = QPushButton("Close")
        close.clicked.connect(self.accept)

        buttons = QHBoxLayout()
        buttons.setSpacing(8)
        buttons.addWidget(self._open_button)
        buttons.addWidget(self._transcribe_button)
        buttons.addWidget(self._summarize_button)
        buttons.addWidget(self._reveal_button)
        buttons.addWidget(self._delete_button)
        buttons.addStretch(1)
        buttons.addWidget(refresh)
        buttons.addWidget(close)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 18, 18, 16)
        layout.setSpacing(12)
        layout.addWidget(heading)
        layout.addWidget(self._filter)
        layout.addWidget(self._table, 1)
        layout.addLayout(buttons)

        self.reload()

    def reload(self) -> None:
        self._notes = scan_library(self._root)
        self._table.setRowCount(len(self._notes))
        for row, note in enumerate(self._notes):
            when = note.created.strftime("%Y-%m-%d %H:%M") if note.created else "—"
            values = (when, note.title, source_label(note), detail(note))
            for column, value in enumerate(values):
                cell = QTableWidgetItem(value)
                cell.setData(Qt.ItemDataRole.UserRole, str(note.path))
                self._table.setItem(row, column, cell)
        self._apply_filter(self._filter.text())
        self._update_actions()

    def _apply_filter(self, text: str) -> None:
        needle = text.strip().lower()
        for row in range(self._table.rowCount()):
            item = self._table.item(row, 1)
            haystack = f"{item.text()} {self._table.item(row, 2).text()}".lower() if item else ""
            self._table.setRowHidden(row, bool(needle) and needle not in haystack)

    def _selected_note(self) -> Note | None:
        rows = self._table.selectionModel().selectedRows() if self._table.selectionModel() else []
        if not rows:
            return None
        return self._notes[rows[0].row()]

    def _update_actions(self) -> None:
        note = self._selected_note()
        self._open_button.setEnabled(bool(note))
        self._transcribe_button.setEnabled(bool(note and note.audio))
        self._summarize_button.setEnabled(bool(note and note.transcript.strip()))
        self._reveal_button.setEnabled(bool(note))
        self._delete_button.setEnabled(bool(note))

    def _open_selected(self) -> None:
        note = self._selected_note()
        if note is not None:
            self.open_note.emit(str(note.path))

    def _transcribe_selected(self) -> None:
        note = self._selected_note()
        if note is not None and note.audio:
            self.transcribe_requested.emit(str(note.path))

    def _summarize_selected(self) -> None:
        note = self._selected_note()
        if note is not None and note.transcript.strip():
            self.summarize_requested.emit(str(note.path))

    def _delete_selected(self) -> None:
        note = self._selected_note()
        if note is not None:
            self.delete_requested.emit(str(note.path))

    def _reveal_selected(self) -> None:
        note = self._selected_note()
        if note is None:
            return
        import subprocess
        import sys

        try:
            if sys.platform == "darwin":
                subprocess.run(["open", "-R", str(note.path)], check=False, timeout=5)
            elif sys.platform.startswith("win"):
                subprocess.run(["explorer", "/select,", str(note.path)], check=False, timeout=5)
            else:
                subprocess.run(["xdg-open", str(note.path.parent)], check=False, timeout=5)
        except (OSError, subprocess.SubprocessError):
            return
