from __future__ import annotations

from pathlib import Path

from app.models.task import Task, TaskStatus
from app.view.cards.draft_cards import MultiFileDraftCard
from app.view.cards.task_cards import MultiFileTaskCard
from app.view.dialogs.file_select import FileSelectDialog
from .task import TelegramTask


class TelegramDraftCard(MultiFileDraftCard):
    fileSelectDialog = FileSelectDialog
    _task: TelegramTask

    @property
    def task(self) -> TelegramTask:
        return self._task


class TelegramTaskCard(MultiFileTaskCard):
    fileSelectDialog = FileSelectDialog
    _task: TelegramTask

    @property
    def task(self) -> TelegramTask:
        return self._task

    def toDisplayName(self) -> str:
        return self._task.messageTitle or self._task.name

    def _messageContext(self, task: Task) -> str:
        messageRange = self._task.messageRange
        if not messageRange:
            return ""
        if task.files and len(task.files) > 1:
            return messageRange
        fileName = Path(task.files[0].relativePath).name if task.files else task.name
        if fileName and self.toDisplayName() != fileName:
            return f"{messageRange} | {fileName}"
        return messageRange

    def _refreshForStatus(self, task: Task) -> None:
        super()._refreshForStatus(task)
        context = self._messageContext(task)
        if not context:
            return
        if task.status == TaskStatus.RUNNING and (not task.files or len(task.files) <= 1):
            self._setStatus(context)
            return
        current = self.statusLabel.text()
        self.statusLabel.setText(f"{context} | {current}" if current else context)
