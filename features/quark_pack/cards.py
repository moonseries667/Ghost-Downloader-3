from __future__ import annotations

from typing import TYPE_CHECKING

from app.view.cards.draft_cards import MultiFileDraftCard
from app.view.cards.task_cards import MultiFileTaskCard
from app.view.dialogs.file_select import FileSelectDialog
from .task import QuarkFile, QuarkTask

if TYPE_CHECKING:
    from collections.abc import Callable
    from PySide6.QtWidgets import QWidget
    from app.models.task import Task
    from app.services.category_service import CategoryService
    from app.services.coroutine_runner import CoroutineRunner


class QuarkDraftCard(MultiFileDraftCard):
    fileSelectDialog = FileSelectDialog
    _task: QuarkTask

    def __init__(
        self,
        task: QuarkTask,
        categoryService: CategoryService,
        coroutineRunner: CoroutineRunner,
        probeConflict: Callable[[Task], str | None],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(task, categoryService, coroutineRunner, probeConflict, parent)
        self._isCustomName = False
        self._originalName = task.name
        if task.files and len(task.files) > 1:
            self._originalFiles: list[tuple[QuarkFile, str]] = [
                (file, file.relativePath) for file in task.files
            ]
            self._originalSteps = list(task.steps)
        else:
            self._originalFiles = []
            self._originalSteps = []

    @property
    def task(self) -> QuarkTask:
        return self._task

    def _onNameEdited(self) -> None:
        before = self._task.name
        super()._onNameEdited()
        if self._task.name != before:
            self._isCustomName = True

    def _restoreOriginal(self, selectedIndexes: set[int]) -> None:
        if not self._originalFiles:
            return
        self._task.files = [file for file, _ in self._originalFiles]
        for file, relativePath in self._originalFiles:
            file.relativePath = relativePath
        self._task.steps = list(self._originalSteps)
        self._task.setSelection(selectedIndexes)
        if not self._isCustomName:
            self._task.setName(self._originalName)

    def _refreshTaskDisplay(self) -> None:
        self.nameLabel.setText(self._task.name)
        self.nameEdit.setText(self._task.name)
        self._refreshFileIcon()
        self._refreshCategoryButton()
        self._refreshConflictIcon()
        self._refreshSummary()

    def _onSelectFilesClicked(self) -> None:
        previousSelected = set(self._task.selectedIndexes)
        self._restoreOriginal(previousSelected)
        dialog = self.fileSelectDialog(self._task, self._categoryService, self.window())
        accepted = False
        try:
            accepted = bool(dialog.exec())
            if accepted:
                self._task.setSelection(dialog.selectedIndexes())
                self._task.compactSelection(preserveName=self._isCustomName)
                self._refreshTaskDisplay()
        finally:
            if not accepted:
                self._task.setSelection(previousSelected)
                self._task.compactSelection(preserveName=self._isCustomName)
            dialog.deleteLater()


class QuarkTaskCard(MultiFileTaskCard):
    fileSelectDialog = FileSelectDialog
    _task: QuarkTask

    @property
    def task(self) -> QuarkTask:
        return self._task
