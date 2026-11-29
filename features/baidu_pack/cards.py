from __future__ import annotations

from typing import TYPE_CHECKING

from app.view.cards.draft_cards import MultiFileDraftCard
from app.view.cards.task_cards import MultiFileTaskCard
from app.view.dialogs.file_select import FileSelectDialog
from .task import BaiduFile, BaiduTask

if TYPE_CHECKING:
    from collections.abc import Callable
    from PySide6.QtWidgets import QWidget
    from app.models.task import Task
    from app.services.category_service import CategoryService
    from app.services.coroutine_runner import CoroutineRunner


class BaiduDraftCard(MultiFileDraftCard):
    fileSelectDialog = FileSelectDialog
    _task: BaiduTask

    def __init__(
        self,
        task: BaiduTask,
        categoryService: CategoryService,
        coroutineRunner: CoroutineRunner,
        probeConflict: Callable[[Task], str | None],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(task, categoryService, coroutineRunner, probeConflict, parent)
        self._isCustomName = False
        self._originalName = task.name
        self._originalFiles: list[tuple[BaiduFile, str]] = (
            [(file, file.relativePath) for file in task.files]
            if len(task.files) > 1
            else []
        )

    @property
    def task(self) -> BaiduTask:
        return self._task

    def _onNameEdited(self) -> None:
        previousName = self.task.name
        super()._onNameEdited()
        if self.task.name != previousName:
            self._isCustomName = True

    def _onSelectFilesClicked(self) -> None:
        previousSelected = set(self.task.selectedIndexes)
        if self._originalFiles:
            self.task.files = [file for file, _ in self._originalFiles]
            for file, relativePath in self._originalFiles:
                file.relativePath = relativePath
            self.task.setSelection(previousSelected)
            if not self._isCustomName:
                self.task.setName(self._originalName)

        dialog = self.fileSelectDialog(self.task, self._categoryService, self.window())
        try:
            if dialog.exec():
                self.task.setSelection(dialog.selectedIndexes())
                self.task.compactSelection(preserveName=self._isCustomName)
                self._refreshAfterSelection()
            else:
                self.task.setSelection(previousSelected)
                self.task.compactSelection(preserveName=self._isCustomName)
        finally:
            dialog.deleteLater()

    def _refreshAfterSelection(self) -> None:
        self.nameLabel.setText(self.task.name)
        self.nameEdit.setText(self.task.name)
        self._refreshFileIcon()
        self._refreshCategoryButton()
        self._refreshConflictIcon()
        self._refreshSummary()


class BaiduTaskCard(MultiFileTaskCard):
    fileSelectDialog = FileSelectDialog
    _task: BaiduTask

    @property
    def task(self) -> BaiduTask:
        return self._task
