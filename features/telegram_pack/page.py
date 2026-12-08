from __future__ import annotations

import math
import re
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtCore import QSignalBlocker, Qt, Signal as QtSignal
from PySide6.QtGui import QIntValidator
from PySide6.QtWidgets import (
    QFileDialog, QHBoxLayout, QListWidgetItem, QStackedWidget, QVBoxLayout, QWidget,
)
from qfluentwidgets import (
    BodyLabel,
    CaptionLabel,
    CheckBox,
    ComboBox,
    FluentIcon,
    LineEdit,
    ListWidget,
    MessageBoxBase,
    PlainTextEdit,
    PrimaryPushButton,
    PushButton,
    SearchLineEdit,
    SegmentedWidget,
    SimpleCardWidget,
    StrongBodyLabel,
    SubtitleLabel,
    TransparentToolButton,
)

from app.config.cfg import cfg
from app.format import toReadableSize
from app.i18n import N
from app.models.pack import PackPage
from app.models.task import TaskOptions
from app.view.components.scroll_area import ScrollArea
from .config import telegramConfig
from .parse import (
    TITLE_LIMIT,
    TelegramLink,
    parseTelegramUrl,
    toBundleDisplayName,
    toMessageRange,
)

if TYPE_CHECKING:
    from app.models.task import Task
    from .inbox import InboxBundle, InboxFile, ReconcileResult
    from .pack import TelegramPack
    from .parse import MediaBundle
    from .runtime import TelegramChat

STATUS_LABELS = {
    "new": "待下载",
    "queued": "已入队",
    "completed": "已完成",
    "skipped": "已跳过",
}

FILTER_OPTIONS = (
    ("all", "全部状态"),
    ("new", "待下载"),
    ("queued", "已入队"),
    ("completed", "已完成"),
    ("skipped", "已跳过"),
    ("deleted", "源消息已删"),
)

SORT_OPTIONS = (
    ("newest", "最新优先"),
    ("oldest", "最早优先"),
    ("size", "按大小"),
)

PAGE_SIZES = (10, 20, 50)
DEFAULT_PAGE_SIZE = 20

CHAT_TYPE_LABELS = {
    "channel": "频道",
    "group": "群组",
    "private": "私聊",
}

PREVIEW_LIMIT = 3
TOKEN_SPLIT_PATTERN = re.compile(r"\s+")


def extractTelegramLinks(text: str) -> list[TelegramLink]:
    seen: set[str] = set()
    links: list[TelegramLink] = []
    for token in TOKEN_SPLIT_PATTERN.split(text or ""):
        cleaned = token.strip("<>()[]\"',;")
        link = parseTelegramUrl(cleaned)
        if link is None or link.url in seen:
            continue
        seen.add(link.url)
        links.append(link)
    return links


def formatBundleTitle(bundle: InboxBundle) -> str:
    return toBundleDisplayName(bundle.caption, bundle.fileNames, bundle.firstMessageId)


def formatBundleTimestamp(timestamp: int) -> str:
    if timestamp <= 0:
        return ""
    return datetime.fromtimestamp(timestamp).strftime("%Y-%m-%d %H:%M")


def formatBundleMeta(bundle: InboxBundle) -> str:
    fileCount = len(bundle.fileNames) or len(bundle.messageIds)
    displaySize = bundle.totalSize if bundle.isSourceDeleted else bundle.activeTotalSize
    messageRange = toMessageRange(bundle.firstMessageId, bundle.lastMessageId)
    parts = [f"{fileCount} 个文件", toReadableSize(displaySize), messageRange]
    timeText = formatBundleTimestamp(bundle.date)
    if timeText:
        parts.append(timeText)
    if bundle.fileNames:
        preview = ", ".join(bundle.fileNames[:PREVIEW_LIMIT])
        if len(bundle.fileNames) > PREVIEW_LIMIT:
            preview += f" 等 {len(bundle.fileNames)} 项"
        parts.append(preview)
    return " | ".join(parts)


def formatBundleStatus(bundle: InboxBundle) -> str:
    if bundle.isSourceDeleted:
        return "源消息已删"
    total = bundle.totalFileCount
    if bundle.isPartialQueued or (bundle.status == "queued" and 0 < bundle.queuedCount < total):
        return f"部分入队 {bundle.queuedCount}/{total}"
    if bundle.status == "skipped" and bundle.completedCount > 0:
        return f"已跳过 (已完成 {bundle.completedCount}/{total})"
    if bundle.isPartialCompleted or (bundle.status == "completed" and 0 < bundle.completedCount < total):
        return f"部分完成 {bundle.completedCount}/{total}"
    return STATUS_LABELS.get(bundle.status, bundle.status)


def formatFileStatus(file: InboxFile) -> str:
    if file.isDeleted:
        return "源消息已删"
    return STATUS_LABELS.get(file.status, file.status)


def isBundleMatch(bundle: InboxBundle, keyword: str) -> bool:
    needle = (keyword or "").strip().lower()
    if not needle:
        return True
    haystacks = [
        bundle.bundleKey,
        bundle.caption,
        *bundle.fileNames,
        *(str(msgId) for msgId in bundle.messageIds),
    ]
    return any(needle in item.lower() for item in haystacks if item)


def matchBundleStatus(bundle: InboxBundle, statusFilter: str) -> bool:
    if statusFilter == "all":
        return True
    if statusFilter == "deleted":
        return bundle.isSourceDeleted
    if bundle.isSourceDeleted:
        return False
    return bundle.status == statusFilter


def sortInboxBundles(bundles: list[InboxBundle], sortMode: str) -> list[InboxBundle]:
    if sortMode == "oldest":
        return sorted(bundles, key=lambda bundle: (bundle.date, bundle.firstMessageId))
    if sortMode == "size":
        return sorted(
            bundles,
            key=lambda bundle: (bundle.activeTotalSize, bundle.totalSize, bundle.firstMessageId),
            reverse=True,
        )
    return sorted(bundles, key=lambda bundle: (bundle.date, bundle.firstMessageId), reverse=True)


def measureSelectedBundleSize(bundle: InboxBundle, selectedIds: set[int]) -> int:
    if not selectedIds:
        return 0
    size = sum(
        file.size for file in bundle.files if not file.isDeleted and file.messageId in selectedIds
    )
    if size > 0:
        return size
    activeIds = {file.messageId for file in bundle.activeFiles}
    if selectedIds == activeIds:
        return bundle.activeTotalSize
    return 0


class InboxBundleCard(SimpleCardWidget):
    downloadRequested = QtSignal(str)
    skipToggled = QtSignal(str, str)
    removeRequested = QtSignal(str)
    selectionChanged = QtSignal(str, object)
    expandChanged = QtSignal(str, bool)

    def __init__(
        self,
        bundle: InboxBundle,
        selectedMessageIds: set[int] | None = None,
        isExpanded: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.bundle = bundle
        self._selectableIds = {file.messageId for file in bundle.activeFiles}
        self._selectedIds = set(selectedMessageIds or ()) & self._selectableIds
        self._isExpanded = bool(isExpanded)
        self.fileCheckBoxes: dict[int, CheckBox] = {}
        self.fileStatusLabels: dict[int, CaptionLabel] = {}
        self._fileRows: list[tuple[CheckBox, BodyLabel, CaptionLabel, CaptionLabel]] = []
        self._initWidget()
        self._initLayout()
        self._bind()

    def _initWidget(self) -> None:
        self.setObjectName(f"bundle-{self.bundle.bundleKey}")
        self.toggleButton = TransparentToolButton(
            FluentIcon.CHEVRON_DOWN_MED if self._isExpanded else FluentIcon.CHEVRON_RIGHT_MED,
            self,
        )
        self.toggleButton.setObjectName(f"toggle-{self.bundle.bundleKey}")
        self.toggleButton.setFixedSize(28, 28)
        self.toggleButton.setEnabled(bool(self.bundle.files))

        self.checkBox = CheckBox(self)
        self.checkBox.setObjectName(f"check-{self.bundle.bundleKey}")
        self.checkBox.setTristate(True)
        self.checkBox.setEnabled(not self.bundle.isSourceDeleted and bool(self._selectableIds))

        self.titleLabel = BodyLabel(formatBundleTitle(self.bundle), self)
        self.titleLabel.setWordWrap(True)

        self.metaLabel = CaptionLabel(formatBundleMeta(self.bundle), self)
        self.metaLabel.setWordWrap(True)

        self.statusLabel = CaptionLabel(self.tr(formatBundleStatus(self.bundle)), self)
        self.statusLabel.setObjectName(f"status-{self.bundle.bundleKey}")
        self.statusLabel.setMinimumWidth(88)
        self.statusLabel.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

        self.downloadButton = PushButton(FluentIcon.DOWNLOAD, self.tr("下载"), self)
        self.downloadButton.setObjectName(f"download-{self.bundle.bundleKey}")
        self.downloadButton.setEnabled(not self.bundle.isSourceDeleted)

        skipText = self.tr("恢复待下载") if self.bundle.status == "skipped" else self.tr("跳过")
        self.skipButton = PushButton(skipText, self)
        self.skipButton.setObjectName(f"skip-{self.bundle.bundleKey}")
        hasSkippable = any(
            not file.isDeleted and file.status in ("new", "skipped")
            for file in self.bundle.files
        )
        self.skipButton.setEnabled(not self.bundle.isSourceDeleted and hasSkippable)

        self.removeButton = PushButton(self.tr("移出"), self)
        self.removeButton.setObjectName(f"remove-{self.bundle.bundleKey}")

        self.fileListWidget = QWidget(self)
        self.fileListWidget.setObjectName(f"files-{self.bundle.bundleKey}")
        self.fileListWidget.setVisible(self._isExpanded)

        for file in self.bundle.files:
            fileCheck = CheckBox(self.fileListWidget)
            fileCheck.setObjectName(f"fileCheck-{self.bundle.bundleKey}-{file.messageId}")
            fileCheck.setEnabled(not file.isDeleted)

            fileNameLabel = BodyLabel(file.fileName, self.fileListWidget)
            fileNameLabel.setWordWrap(True)

            fileSizeLabel = CaptionLabel(toReadableSize(file.size), self.fileListWidget)
            fileSizeLabel.setMinimumWidth(72)
            fileSizeLabel.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

            fileStatusLabel = CaptionLabel(self.tr(formatFileStatus(file)), self.fileListWidget)
            fileStatusLabel.setObjectName(f"fileStatus-{self.bundle.bundleKey}-{file.messageId}")
            fileStatusLabel.setMinimumWidth(76)
            fileStatusLabel.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

            self.fileCheckBoxes[file.messageId] = fileCheck
            self.fileStatusLabels[file.messageId] = fileStatusLabel
            self._fileRows.append((fileCheck, fileNameLabel, fileSizeLabel, fileStatusLabel))

        self._syncCheckStates()

    def _initLayout(self) -> None:
        textLayout = QVBoxLayout()
        textLayout.setContentsMargins(0, 0, 0, 0)
        textLayout.setSpacing(2)
        textLayout.addWidget(self.titleLabel)
        textLayout.addWidget(self.metaLabel)

        headerLayout = QHBoxLayout()
        headerLayout.setContentsMargins(0, 0, 0, 0)
        headerLayout.setSpacing(10)
        headerLayout.addWidget(self.toggleButton)
        headerLayout.addWidget(self.checkBox)
        headerLayout.addLayout(textLayout, 1)
        headerLayout.addWidget(self.statusLabel)
        headerLayout.addWidget(self.downloadButton)
        headerLayout.addWidget(self.skipButton)
        headerLayout.addWidget(self.removeButton)

        fileListLayout = QVBoxLayout(self.fileListWidget)
        fileListLayout.setContentsMargins(38, 4, 0, 0)
        fileListLayout.setSpacing(4)
        for fileCheck, fileNameLabel, fileSizeLabel, fileStatusLabel in self._fileRows:
            rowLayout = QHBoxLayout()
            rowLayout.setContentsMargins(0, 2, 0, 2)
            rowLayout.setSpacing(8)
            rowLayout.addWidget(fileCheck)
            rowLayout.addWidget(fileNameLabel, 1)
            rowLayout.addWidget(fileSizeLabel)
            rowLayout.addWidget(fileStatusLabel)
            fileListLayout.addLayout(rowLayout)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(6)
        layout.addLayout(headerLayout)
        layout.addWidget(self.fileListWidget)

    def _bind(self) -> None:
        self.toggleButton.clicked.connect(self._onToggleClicked)
        self.checkBox.stateChanged.connect(self._onGroupCheckChanged)
        for messageId, fileCheck in self.fileCheckBoxes.items():
            fileCheck.stateChanged.connect(
                lambda state, mid=messageId: self._onFileCheckChanged(mid, state)
            )
        self.downloadButton.clicked.connect(lambda: self.downloadRequested.emit(self.bundle.bundleKey))
        self.skipButton.clicked.connect(self._onSkipClicked)
        self.removeButton.clicked.connect(lambda: self.removeRequested.emit(self.bundle.bundleKey))

    def isExpanded(self) -> bool:
        return self._isExpanded

    def setExpanded(self, isExpanded: bool) -> None:
        self._isExpanded = bool(isExpanded)
        self.fileListWidget.setVisible(self._isExpanded)
        self.toggleButton.setIcon(
            FluentIcon.CHEVRON_DOWN_MED if self._isExpanded else FluentIcon.CHEVRON_RIGHT_MED
        )

    def selectedMessageIds(self) -> set[int]:
        return set(self._selectedIds)

    def setSelectedMessageIds(self, messageIds: set[int]) -> None:
        self._selectedIds = set(messageIds) & self._selectableIds
        self._syncCheckStates()

    def _syncCheckStates(self) -> None:
        for messageId, fileCheck in self.fileCheckBoxes.items():
            with QSignalBlocker(fileCheck):
                fileCheck.setChecked(messageId in self._selectedIds)
        if not self._selectableIds or not self._selectedIds:
            state = Qt.CheckState.Unchecked
        elif self._selectedIds == self._selectableIds:
            state = Qt.CheckState.Checked
        else:
            state = Qt.CheckState.PartiallyChecked
        with QSignalBlocker(self.checkBox):
            self.checkBox.setCheckState(state)

    def _onToggleClicked(self) -> None:
        self.setExpanded(not self._isExpanded)
        self.expandChanged.emit(self.bundle.bundleKey, self._isExpanded)

    def _onGroupCheckChanged(self, state: int) -> None:
        if state == Qt.CheckState.Unchecked.value:
            self._selectedIds.clear()
        else:
            # 用户点击 Unchecked 三态框时 Qt 会先切到 PartiallyChecked，直接视为全选可下载文件
            self._selectedIds = set(self._selectableIds)
        self._syncCheckStates()
        self.selectionChanged.emit(self.bundle.bundleKey, set(self._selectedIds))

    def _onFileCheckChanged(self, messageId: int, state: int) -> None:
        if messageId not in self._selectableIds:
            return
        if state == Qt.CheckState.Checked.value:
            self._selectedIds.add(messageId)
        else:
            self._selectedIds.discard(messageId)
        self._syncCheckStates()
        self.selectionChanged.emit(self.bundle.bundleKey, set(self._selectedIds))

    def _onSkipClicked(self) -> None:
        nextStatus = "new" if self.bundle.status == "skipped" else "skipped"
        self.skipToggled.emit(self.bundle.bundleKey, nextStatus)


class TelegramChannelDialog(MessageBoxBase):
    def __init__(
        self,
        chats: list[TelegramChat],
        currentChatId: str = "",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._chats = sorted(
            chats,
            key=lambda chat: (0 if chat.type.lower() == "channel" else 1, (chat.title or chat.chatId).casefold()),
        )
        self._currentChatId = str(currentChatId or "").strip()
        self._initWidget()
        self._initLayout()
        self._bind()
        self._populateChats("")

    def _initWidget(self) -> None:
        self.widget.setMinimumWidth(480)
        self.yesButton.setText(self.tr("绑定频道"))
        self.cancelButton.setText(self.tr("取消"))

        self.titleLabel = SubtitleLabel(self.tr("选择个人私密频道"), self.widget)
        self.descriptionLabel = CaptionLabel(
            self.tr("优先展示频道列表；也可直接在下方手动填写频道 ID 或用户名"),
            self.widget,
        )
        self.descriptionLabel.setWordWrap(True)

        self.searchEdit = SearchLineEdit(self.widget)
        self.searchEdit.setObjectName("channelSearchEdit")
        self.searchEdit.setPlaceholderText(self.tr("搜索频道名称、用户名或 ID"))

        self.chatList = ListWidget(self.widget)
        self.chatList.setObjectName("channelListWidget")
        self.chatList.setMinimumHeight(200)

        self.manualIdEdit = LineEdit(self.widget)
        self.manualIdEdit.setObjectName("manualChannelIdEdit")
        self.manualIdEdit.setPlaceholderText(self.tr("频道 ID 或 @username"))
        self.manualIdEdit.setText(self._currentChatId)

        self.manualTitleEdit = LineEdit(self.widget)
        self.manualTitleEdit.setObjectName("manualChannelTitleEdit")
        self.manualTitleEdit.setPlaceholderText(self.tr("显示名称（可选）"))

    def _initLayout(self) -> None:
        manualRow = QHBoxLayout()
        manualRow.setSpacing(8)
        manualRow.addWidget(self.manualIdEdit, 1)
        manualRow.addWidget(self.manualTitleEdit, 1)

        self.viewLayout.addWidget(self.titleLabel)
        self.viewLayout.addWidget(self.descriptionLabel)
        self.viewLayout.addWidget(self.searchEdit)
        self.viewLayout.addWidget(self.chatList)
        self.viewLayout.addLayout(manualRow)

    def _bind(self) -> None:
        self.searchEdit.textChanged.connect(self._populateChats)
        self.chatList.currentItemChanged.connect(self._onCurrentItemChanged)
        self.chatList.itemDoubleClicked.connect(lambda *_: self.accept())

    def _populateChats(self, keyword: str) -> None:
        needle = (keyword or "").strip().lower()
        self.chatList.clear()
        matchedCurrent = None
        for chat in self._chats:
            title = chat.title or chat.username or chat.chatId
            fields = (title, chat.chatId, chat.username, chat.type)
            if needle and not any(needle in value.lower() for value in fields if value):
                continue
            typeLabel = CHAT_TYPE_LABELS.get(chat.type.lower(), chat.type or "对话")
            usernamePart = f" @{chat.username}" if chat.username else ""
            item = QListWidgetItem(f"[{typeLabel}] {title}{usernamePart} ({chat.chatId})")
            item.setData(Qt.ItemDataRole.UserRole, (chat.chatId, title))
            self.chatList.addItem(item)
            if chat.chatId == self._currentChatId:
                matchedCurrent = item
        if matchedCurrent is not None:
            self.chatList.setCurrentItem(matchedCurrent)

    def _onCurrentItemChanged(self, current: QListWidgetItem | None, _previous=None) -> None:
        if current is None:
            return
        data = current.data(Qt.ItemDataRole.UserRole)
        if not data:
            return
        chatId, title = data
        self.manualIdEdit.setText(str(chatId))
        self.manualTitleEdit.setText(str(title))

    def selectedChat(self) -> tuple[str, str]:
        chatId = self.manualIdEdit.text().strip()
        title = self.manualTitleEdit.text().strip()
        if not chatId:
            current = self.chatList.currentItem()
            if current is not None:
                data = current.data(Qt.ItemDataRole.UserRole)
                if data:
                    return str(data[0]), str(data[1] or data[0])
        return chatId, title or chatId


class TelegramPage(PackPage, QWidget):
    icon = FluentIcon.SEND
    title = N("PackPage", "Telegram")
    searchPlaceholder = "搜索收件箱消息或文件名"

    def __init__(self, pack: TelegramPack, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._pack = pack
        savedFolder = str(telegramConfig.downloadFolder.value or "").strip()
        self._folder = Path(savedFolder) if savedFolder else Path(cfg.downloadFolder.value)
        self._searchText = ""
        self._statusFilter = "all"
        self._sortMode = "newest"
        self._currentPage = 1
        self._pageSize = DEFAULT_PAGE_SIZE
        self._totalPages = 1
        self._selectedFiles: dict[str, set[int]] = {}
        self._expandedKeys: set[str] = set()
        self._cards: list[InboxBundleCard] = []
        self._emptyLabel: CaptionLabel | None = None
        self._directLinks: list[TelegramLink] = []
        self._directSucceeded = 0
        self._directFailed = 0
        self._isDirectBusy = False
        self._isSyncBusy = False
        self._isChatListBusy = False
        self._isBatchEnqueuing = False
        self._syncGeneration = 0

        self._initWidget()
        self._initLayout()
        self._bind()
        self._onAccountStateChanged()
        self._reloadInbox()

    def _initWidget(self) -> None:
        self.segment = SegmentedWidget(self)
        self.segment.setObjectName("telegramSegment")
        self.segment.addItem("inbox", self.tr("频道收件箱"))
        self.segment.addItem("direct", self.tr("链接直下"))

        self.outputFolderLabel = CaptionLabel(str(self._folder), self)
        self.outputFolderLabel.setObjectName("outputFolderLabel")
        self.outputFolderLabel.setToolTip(str(self._folder))
        self.chooseFolderButton = PushButton(FluentIcon.FOLDER, self.tr("选择目录"), self)
        self.chooseFolderButton.setObjectName("chooseFolderButton")

        self.stack = QStackedWidget(self)
        self.stack.setObjectName("telegramStack")

        self.inboxTab = QWidget(self.stack)
        self.inboxTab.setObjectName("inboxTab")
        self._initInboxTab()

        self.directTab = QWidget(self.stack)
        self.directTab.setObjectName("directTab")
        self._initDirectTab()

        for container in (self.stack, self.inboxTab, self.directTab):
            container.setStyleSheet(f"QWidget#{container.objectName()}{{background: transparent;}}")

    def _initInboxTab(self) -> None:
        self.inboxHeaderCard = SimpleCardWidget(self.inboxTab)
        self.inboxHeaderCard.setObjectName("inboxHeaderCard")
        self.inboxTitleLabel = StrongBodyLabel(self.tr("个人频道收件箱"), self.inboxHeaderCard)
        self.channelLabel = BodyLabel("", self.inboxHeaderCard)
        self.channelLabel.setObjectName("channelLabel")
        self.watermarkLabel = CaptionLabel("", self.inboxHeaderCard)
        self.watermarkLabel.setObjectName("watermarkLabel")

        self.bindChannelButton = PushButton(FluentIcon.SETTING, self.tr("绑定频道"), self.inboxHeaderCard)
        self.bindChannelButton.setObjectName("bindChannelButton")
        self.syncButton = PrimaryPushButton(FluentIcon.SYNC, self.tr("同步"), self.inboxHeaderCard)
        self.syncButton.setObjectName("syncButton")
        self.loadOlderButton = PushButton(FluentIcon.HISTORY, self.tr("加载更早消息"), self.inboxHeaderCard)
        self.loadOlderButton.setObjectName("loadOlderButton")
        self.clearFinishedButton = PushButton(
            FluentIcon.BROOM, self.tr("清理已完成/已删源"), self.inboxHeaderCard,
        )
        self.clearFinishedButton.setObjectName("clearFinishedButton")

        self.filterCombo = ComboBox(self.inboxHeaderCard)
        self.filterCombo.setObjectName("filterCombo")
        for key, label in FILTER_OPTIONS:
            self.filterCombo.addItem(self.tr(label), userData=key)

        self.sortCombo = ComboBox(self.inboxHeaderCard)
        self.sortCombo.setObjectName("sortCombo")
        for key, label in SORT_OPTIONS:
            self.sortCombo.addItem(self.tr(label), userData=key)

        self.selectPendingButton = PushButton(self.tr("全选当前页待下载"), self.inboxHeaderCard)
        self.selectPendingButton.setObjectName("selectPendingButton")
        self.clearSelectButton = PushButton(self.tr("取消选择"), self.inboxHeaderCard)
        self.clearSelectButton.setObjectName("clearSelectButton")
        self.downloadSelectedButton = PrimaryPushButton(
            FluentIcon.DOWNLOAD, self.tr("下载已选"), self.inboxHeaderCard,
        )
        self.downloadSelectedButton.setObjectName("downloadSelectedButton")
        self.downloadAllPendingButton = PushButton(
            FluentIcon.PLAY, self.tr("一键下载待下载"), self.inboxHeaderCard,
        )
        self.downloadAllPendingButton.setObjectName("downloadAllPendingButton")

        self.inboxSummaryLabel = CaptionLabel("", self.inboxHeaderCard)
        self.inboxSummaryLabel.setObjectName("inboxSummaryLabel")
        self.inboxStatus = CaptionLabel("", self.inboxHeaderCard)
        self.inboxStatus.setObjectName("inboxStatus")
        self.inboxStatus.setWordWrap(True)
        self.loginHint = CaptionLabel(
            self.tr("请先在设置页 -> Telegram 完成扫码登录（支持 2FA）"),
            self.inboxHeaderCard,
        )
        self.loginHint.setObjectName("loginHint")

        self.inboxList = QWidget()
        self.inboxList.setObjectName("inboxList")
        self.inboxList.setStyleSheet("QWidget#inboxList{background: transparent;}")

        self.inboxScroll = ScrollArea(self.inboxTab)
        self.inboxScroll.setObjectName("inboxScroll")
        self.inboxScroll.setWidgetResizable(True)
        self.inboxScroll.enableTransparentBackground()
        self.inboxScroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        self.prevPageButton = PushButton(FluentIcon.PAGE_LEFT, self.tr("上一页"), self.inboxTab)
        self.prevPageButton.setObjectName("prevPageButton")
        self.pageInfoLabel = CaptionLabel("", self.inboxTab)
        self.pageInfoLabel.setObjectName("pageInfoLabel")
        self.nextPageButton = PushButton(FluentIcon.PAGE_RIGHT, self.tr("下一页"), self.inboxTab)
        self.nextPageButton.setObjectName("nextPageButton")

        self.pageJumpEdit = LineEdit(self.inboxTab)
        self.pageJumpEdit.setObjectName("pageJumpEdit")
        self.pageJumpEdit.setPlaceholderText(self.tr("页码"))
        self.pageJumpEdit.setFixedWidth(68)
        self.pageJumpEdit.setValidator(QIntValidator(1, 999999, self.pageJumpEdit))

        self.pageJumpButton = PushButton(self.tr("跳转"), self.inboxTab)
        self.pageJumpButton.setObjectName("pageJumpButton")

        self.pageSizeCombo = ComboBox(self.inboxTab)
        self.pageSizeCombo.setObjectName("pageSizeCombo")
        for size in PAGE_SIZES:
            self.pageSizeCombo.addItem(self.tr("{size} 条/页").format(size=size), userData=size)
        self.pageSizeCombo.setCurrentIndex(PAGE_SIZES.index(DEFAULT_PAGE_SIZE))

    def _initDirectTab(self) -> None:
        self.directCard = SimpleCardWidget(self.directTab)
        self.directCard.setObjectName("directCard")
        self.directTitleLabel = StrongBodyLabel(self.tr("链接直下"), self.directCard)
        self.directHintLabel = CaptionLabel(
            self.tr("粘贴单条或多条 t.me/... 消息链接，支持受保护频道、媒体组与 ?single"),
            self.directCard,
        )
        self.directHintLabel.setWordWrap(True)

        self.directInput = PlainTextEdit(self.directCard)
        self.directInput.setObjectName("directInput")
        self.directInput.setPlaceholderText(
            self.tr("粘贴单条或多条 t.me/... 消息链接（支持受保护禁止转发频道、媒体组与 ?single）")
        )
        self.directInput.setMinimumHeight(140)

        self.directDownloadButton = PrimaryPushButton(
            FluentIcon.DOWNLOAD, self.tr("解析并下载"), self.directCard,
        )
        self.directDownloadButton.setObjectName("directDownloadButton")
        self.directStatus = CaptionLabel("", self.directCard)
        self.directStatus.setObjectName("directStatus")
        self.directStatus.setWordWrap(True)

    def _initLayout(self) -> None:
        topBar = QHBoxLayout()
        topBar.setSpacing(8)
        topBar.addWidget(self.segment)
        topBar.addStretch(1)
        topBar.addWidget(self.outputFolderLabel)
        topBar.addWidget(self.chooseFolderButton)

        channelRow = QHBoxLayout()
        channelRow.setSpacing(8)
        channelRow.addWidget(self.inboxTitleLabel)
        channelRow.addWidget(self.channelLabel, 1)
        channelRow.addWidget(self.watermarkLabel)
        channelRow.addWidget(self.bindChannelButton)
        channelRow.addWidget(self.syncButton)
        channelRow.addWidget(self.loadOlderButton)
        channelRow.addWidget(self.clearFinishedButton)

        batchRow = QHBoxLayout()
        batchRow.setSpacing(8)
        batchRow.addWidget(self.filterCombo)
        batchRow.addWidget(self.sortCombo)
        batchRow.addWidget(self.selectPendingButton)
        batchRow.addWidget(self.clearSelectButton)
        batchRow.addStretch(1)
        batchRow.addWidget(self.downloadSelectedButton)
        batchRow.addWidget(self.downloadAllPendingButton)

        inboxHeaderLayout = QVBoxLayout(self.inboxHeaderCard)
        inboxHeaderLayout.setContentsMargins(16, 12, 16, 12)
        inboxHeaderLayout.setSpacing(8)
        inboxHeaderLayout.addLayout(channelRow)
        inboxHeaderLayout.addLayout(batchRow)
        inboxHeaderLayout.addWidget(self.inboxSummaryLabel)
        inboxHeaderLayout.addWidget(self.inboxStatus)
        inboxHeaderLayout.addWidget(self.loginHint)

        self.inboxLayout = QVBoxLayout(self.inboxList)
        self.inboxLayout.setContentsMargins(0, 0, 0, 0)
        self.inboxLayout.setSpacing(8)
        self.inboxLayout.addStretch(1)
        self.inboxScroll.setWidget(self.inboxList)

        paginationRow = QHBoxLayout()
        paginationRow.setSpacing(8)
        paginationRow.addWidget(self.prevPageButton)
        paginationRow.addWidget(self.pageInfoLabel)
        paginationRow.addWidget(self.nextPageButton)
        paginationRow.addStretch(1)
        paginationRow.addWidget(self.pageJumpEdit)
        paginationRow.addWidget(self.pageJumpButton)
        paginationRow.addWidget(self.pageSizeCombo)

        inboxTabLayout = QVBoxLayout(self.inboxTab)
        inboxTabLayout.setContentsMargins(0, 0, 0, 0)
        inboxTabLayout.setSpacing(10)
        inboxTabLayout.addWidget(self.inboxHeaderCard)
        inboxTabLayout.addWidget(self.inboxScroll, 1)
        inboxTabLayout.addLayout(paginationRow)

        directActions = QHBoxLayout()
        directActions.setSpacing(8)
        directActions.addWidget(self.directDownloadButton)
        directActions.addWidget(self.directStatus, 1)

        directLayout = QVBoxLayout(self.directCard)
        directLayout.setContentsMargins(16, 14, 16, 14)
        directLayout.setSpacing(10)
        directLayout.addWidget(self.directTitleLabel)
        directLayout.addWidget(self.directHintLabel)
        directLayout.addWidget(self.directInput, 1)
        directLayout.addLayout(directActions)

        directTabLayout = QVBoxLayout(self.directTab)
        directTabLayout.setContentsMargins(0, 0, 0, 0)
        directTabLayout.setSpacing(10)
        directTabLayout.addWidget(self.directCard)
        directTabLayout.addStretch(1)

        self.stack.addWidget(self.inboxTab)
        self.stack.addWidget(self.directTab)
        self.stack.setCurrentWidget(self.inboxTab)
        self.segment.setCurrentItem("inbox")

        rootLayout = QVBoxLayout(self)
        rootLayout.setContentsMargins(20, 16, 20, 16)
        rootLayout.setSpacing(10)
        rootLayout.addLayout(topBar)
        rootLayout.addWidget(self.stack, 1)

    def _bind(self) -> None:
        self.segment.currentItemChanged.connect(self._onTabChanged)
        self.chooseFolderButton.clicked.connect(self._onChooseFolder)
        self.directDownloadButton.clicked.connect(self._onDirectDownload)
        self.bindChannelButton.clicked.connect(self._onBindChannelClicked)
        self.syncButton.clicked.connect(self._onSyncClicked)
        self.loadOlderButton.clicked.connect(self._onLoadOlderClicked)
        self.clearFinishedButton.clicked.connect(self._onClearFinishedClicked)
        self.filterCombo.currentIndexChanged.connect(self._onFilterChanged)
        self.sortCombo.currentIndexChanged.connect(self._onSortChanged)
        self.selectPendingButton.clicked.connect(self._onSelectPending)
        self.clearSelectButton.clicked.connect(self._onClearSelection)
        self.downloadSelectedButton.clicked.connect(self._onDownloadSelected)
        self.downloadAllPendingButton.clicked.connect(self._onDownloadAllPending)
        self.prevPageButton.clicked.connect(self._onPrevPageClicked)
        self.nextPageButton.clicked.connect(self._onNextPageClicked)
        self.pageJumpButton.clicked.connect(self._onJumpPage)
        self.pageJumpEdit.returnPressed.connect(self._onJumpPage)
        self.pageSizeCombo.currentIndexChanged.connect(self._onPageSizeChanged)
        self._pack.account.stateChanged.connect(self._onAccountStateChanged, owner=self)
        self._pack.inboxChanged.connect(self._onInboxChanged, owner=self)

    def setSearchText(self, text: str) -> None:
        self._searchText = (text or "").strip().lower()
        self._currentPage = 1
        self._renderInboxPage()

    def _onTabChanged(self, routeKey: str) -> None:
        self.stack.setCurrentWidget(self.directTab if routeKey == "direct" else self.inboxTab)

    def _onChooseFolder(self) -> None:
        selected = QFileDialog.getExistingDirectory(
            self.window(),
            self.tr("选择下载目录"),
            str(self._folder),
        )
        if selected:
            self._folder = Path(selected)
            cfg.set(telegramConfig.downloadFolder, str(self._folder))
            self.outputFolderLabel.setText(str(self._folder))
            self.outputFolderLabel.setToolTip(str(self._folder))

    def _onDirectDownload(self) -> None:
        if self._isDirectBusy:
            return
        links = extractTelegramLinks(self.directInput.toPlainText())
        if not links:
            self.directStatus.setText(self.tr("未识别到有效的 Telegram 消息链接"))
            return
        self._directLinks = list(links)
        self._directSucceeded = 0
        self._directFailed = 0
        self._isDirectBusy = True
        self.directDownloadButton.setEnabled(False)
        if self._pack.runner.isBusy:
            self.directStatus.setText(
                self.tr("当前有 Telegram 任务正在执行，正在排队解析文件列表...")
            )
        else:
            self.directStatus.setText(
                self.tr("正在解析 {count} 条链接...").format(count=len(links))
            )
        self._runNextDirectLink()

    def _runNextDirectLink(self) -> None:
        if not self._directLinks:
            self._isDirectBusy = False
            self.directDownloadButton.setEnabled(True)
            if self._directFailed:
                self.directStatus.setText(
                    self.tr("已加入 {ok} 个任务，失败 {fail} 条").format(
                        ok=self._directSucceeded, fail=self._directFailed,
                    )
                )
            else:
                self.directStatus.setText(
                    self.tr("已加入 {ok} 个下载任务").format(ok=self._directSucceeded)
                )
            return
        link = self._directLinks.pop(0)
        options = TaskOptions(url=link.url, outputFolder=self._folder)
        self._pack.submit(
            self._pack.parse(options),
            done=self._onDirectParsed,
            failed=self._onDirectFailed,
            owner=self,
        )

    def _onDirectParsed(self, task: Task) -> None:
        if self._pack.addTask(task) is not False:
            self._directSucceeded += 1
        else:
            self._directFailed += 1
        self._runNextDirectLink()

    def _onDirectFailed(self, _error: Exception) -> None:
        self._directFailed += 1
        self._runNextDirectLink()

    def _onBindChannelClicked(self) -> None:
        if self._isChatListBusy:
            return
        if not self._pack.account.isInstalled:
            self.inboxStatus.setText(self.tr("未安装 tdl，请先在设置页安装 Telegram 下载器"))
            return
        self._isChatListBusy = True
        self.bindChannelButton.setEnabled(False)
        busyTip = (
            self.tr("当前有 Telegram 任务正在执行，正在排队获取频道列表...")
            if self._pack.runner.isBusy
            else self.tr("正在获取频道列表...")
        )
        self.inboxStatus.setText(busyTip)
        self._pack.submit(
            self._pack.runner.listChats(),
            done=self._onChatsLoaded,
            failed=self._onChatsFailed,
            owner=self,
        )

    def _onChatsLoaded(self, chats: list[TelegramChat]) -> None:
        self._isChatListBusy = False
        self.bindChannelButton.setEnabled(True)
        self.inboxStatus.setText("")
        self._openChannelDialog(chats)

    def _onChatsFailed(self, error: Exception) -> None:
        from .account import readProxy, toSafeErrorText
        self._isChatListBusy = False
        self.bindChannelButton.setEnabled(True)
        detail = toSafeErrorText(error, proxyUrl=readProxy(self._pack.runner))
        self.inboxStatus.setText(self.tr("拉取频道列表失败：{detail}").format(detail=detail))

    def _openChannelDialog(self, chats: list[TelegramChat]) -> None:
        dialog = TelegramChannelDialog(chats, self._pack.inbox.chatId, self.window())
        try:
            isConfirmed = dialog.exec()
            chatId, title = dialog.selectedChat()
        finally:
            dialog.deleteLater()
        if not isConfirmed or not chatId:
            return
        self._syncGeneration += 1
        self._isSyncBusy = False
        self._currentPage = 1
        self._selectedFiles.clear()
        self._expandedKeys.clear()
        self._pack.bindInboxChannel(chatId, title)
        self.inboxStatus.setText(self.tr("已绑定频道：{title}").format(title=title))

    def _onSyncClicked(self) -> None:
        if self._isSyncBusy:
            return
        chatId = self._pack.inbox.chatId
        if not chatId:
            self.inboxStatus.setText(self.tr("请先绑定个人频道"))
            return
        self._syncGeneration += 1
        generation = self._syncGeneration
        self._isSyncBusy = True
        self._updateActionStates()
        if self._pack.runner.isBusy:
            self.inboxStatus.setText(self.tr("当前有 Telegram 任务正在执行，正在排队同步频道消息..."))
        else:
            self.inboxStatus.setText(self.tr("正在同步频道消息..."))
        self._pack.submit(
            self._pack.fetchInboxSync(chatId),
            done=lambda payload, gen=generation, cid=chatId: self._onSyncDone(gen, cid, payload),
            failed=lambda error, gen=generation: self._onSyncFailed(gen, error),
            owner=self,
        )

    def _onSyncDone(
        self,
        generation: int,
        chatId: str,
        payload: tuple[list[MediaBundle], int],
    ) -> None:
        if generation != self._syncGeneration or chatId != self._pack.inbox.chatId:
            return
        self._isSyncBusy = False
        bundles, rangeStart = payload
        result = self._pack.applyInboxSync(bundles, rangeStart)
        self._updateActionStates()
        self.inboxStatus.setText(self._formatSyncResult(result))

    def _onSyncFailed(self, generation: int, error: Exception) -> None:
        from .account import readProxy, toSafeErrorText
        if generation != self._syncGeneration:
            return
        self._isSyncBusy = False
        self._updateActionStates()
        detail = toSafeErrorText(error, proxyUrl=readProxy(self._pack.runner))
        self.inboxStatus.setText(self.tr("同步失败：{detail}").format(detail=detail))

    def _formatSyncResult(self, result: ReconcileResult) -> str:
        parts: list[str] = []
        if result.addedCount:
            parts.append(self.tr("新增 {count} 组").format(count=result.addedCount))
        if result.updatedCount:
            parts.append(self.tr("更新 {count} 组").format(count=result.updatedCount))
        if result.removedCount:
            parts.append(self.tr("移除 {count} 组").format(count=result.removedCount))
        elif result.removedFileCount:
            parts.append(self.tr("移除 {count} 个已删文件").format(count=result.removedFileCount))
        if result.markedDeletedCount:
            parts.append(self.tr("标为源消息已删 {count} 项").format(count=result.markedDeletedCount))
        if parts:
            return self.tr("已同步：") + "，".join(parts)
        return self.tr("已同步，暂无变化")

    def _onLoadOlderClicked(self) -> None:
        if self._isSyncBusy:
            return
        chatId = self._pack.inbox.chatId
        if not chatId:
            self.inboxStatus.setText(self.tr("请先绑定个人频道"))
            return
        beforeMsgId = self._pack.inbox.oldestMsgId
        if beforeMsgId <= 1:
            self.inboxStatus.setText(self.tr("没有更早的媒体消息了"))
            return
        self._syncGeneration += 1
        generation = self._syncGeneration
        self._isSyncBusy = True
        self._updateActionStates()
        if self._pack.runner.isBusy:
            self.inboxStatus.setText(self.tr("当前有 Telegram 任务正在执行，正在排队加载更早消息..."))
        else:
            self.inboxStatus.setText(self.tr("正在加载更早消息..."))
        self._pack.submit(
            self._pack.fetchOlderInbox(chatId, beforeMsgId=beforeMsgId),
            done=lambda bundles, gen=generation, cid=chatId: self._onOlderDone(gen, cid, bundles),
            failed=lambda error, gen=generation: self._onOlderFailed(gen, error),
            owner=self,
        )

    def _onOlderDone(self, generation: int, chatId: str, bundles: list[MediaBundle]) -> None:
        if generation != self._syncGeneration or chatId != self._pack.inbox.chatId:
            return
        self._isSyncBusy = False
        added = self._pack.applyOlderInbox(bundles)
        self._updateActionStates()
        if added:
            self.inboxStatus.setText(self.tr("已加载 {count} 条更早媒体组").format(count=len(added)))
        else:
            self.inboxStatus.setText(self.tr("没有更早的媒体消息了"))

    def _onOlderFailed(self, generation: int, error: Exception) -> None:
        from .account import readProxy, toSafeErrorText
        if generation != self._syncGeneration:
            return
        self._isSyncBusy = False
        self._updateActionStates()
        detail = toSafeErrorText(error, proxyUrl=readProxy(self._pack.runner))
        self.inboxStatus.setText(self.tr("加载更早消息失败：{detail}").format(detail=detail))

    def _onClearFinishedClicked(self) -> None:
        removed = self._pack.clearFinishedInboxBundles()
        if removed > 0:
            self.inboxStatus.setText(
                self.tr("已清理 {count} 条已完成或源已删记录").format(count=removed)
            )
        else:
            self.inboxStatus.setText(self.tr("没有可清理的已完成或源已删记录"))

    def _onFilterChanged(self, index: int) -> None:
        if 0 <= index < len(FILTER_OPTIONS):
            self._statusFilter = FILTER_OPTIONS[index][0]
        else:
            self._statusFilter = "all"
        self._currentPage = 1
        self._renderInboxPage()

    def _onSortChanged(self, index: int) -> None:
        if 0 <= index < len(SORT_OPTIONS):
            self._sortMode = SORT_OPTIONS[index][0]
        else:
            self._sortMode = "newest"
        self._currentPage = 1
        self._renderInboxPage()

    def _onPageSizeChanged(self, index: int) -> None:
        if 0 <= index < len(PAGE_SIZES):
            self._pageSize = PAGE_SIZES[index]
        else:
            self._pageSize = DEFAULT_PAGE_SIZE
        self._currentPage = 1
        self._renderInboxPage()

    def _onPrevPageClicked(self) -> None:
        if self._currentPage > 1:
            self._currentPage -= 1
            self._renderInboxPage()

    def _onNextPageClicked(self) -> None:
        if self._currentPage < self._totalPages:
            self._currentPage += 1
            self._renderInboxPage()

    def _onJumpPage(self) -> None:
        text = self.pageJumpEdit.text().strip()
        if not text:
            return
        try:
            target = int(text)
        except ValueError:
            return
        target = max(1, min(target, self._totalPages))
        self.pageJumpEdit.clear()
        if target != self._currentPage:
            self._currentPage = target
            self._renderInboxPage()

    def _onSelectPending(self) -> None:
        for card in self._cards:
            pendingIds = {file.messageId for file in card.bundle.pendingFiles}
            if not pendingIds:
                continue
            selected = self._selectedFiles.setdefault(card.bundle.bundleKey, set())
            selected |= pendingIds
            card.setSelectedMessageIds(selected)
        self._updateSummary()

    def _onClearSelection(self) -> None:
        self._selectedFiles.clear()
        for card in self._cards:
            card.setSelectedMessageIds(set())
        self._updateSummary()

    def _onCardSelectionChanged(self, bundleKey: str, selectedIds: set[int]) -> None:
        if selectedIds:
            self._selectedFiles[bundleKey] = set(selectedIds)
        else:
            self._selectedFiles.pop(bundleKey, None)
        self._updateSummary()

    def _onCardExpandChanged(self, bundleKey: str, isExpanded: bool) -> None:
        if isExpanded:
            self._expandedKeys.add(bundleKey)
        else:
            self._expandedKeys.discard(bundleKey)

    def _onDownloadBundle(self, bundleKey: str) -> None:
        selectedIds = sorted(self._selectedFiles.get(bundleKey, set()))
        targetIds = selectedIds if selectedIds else None
        task = self._pack.enqueueInboxBundle(bundleKey, self._folder, targetIds)
        if task is not None:
            if selectedIds:
                self._selectedFiles.pop(bundleKey, None)
                self._refreshCardSelection(bundleKey)
                self._updateSummary()
            self.inboxStatus.setText(self.tr("已加入下载队列：{name}").format(name=task.name))

    def _onSkipToggled(self, bundleKey: str, status: str) -> None:
        self._pack.setInboxBundleStatus(bundleKey, status)

    def _onRemoveBundle(self, bundleKey: str) -> None:
        if self._pack.removeInboxBundle(bundleKey):
            self.inboxStatus.setText(self.tr("已从收件箱移出该记录"))

    def _onDownloadSelected(self) -> None:
        items = [
            (bundle.bundleKey, sorted(self._selectedFiles[bundle.bundleKey]))
            for bundle in self._pack.inbox.bundles
            if self._selectedFiles.get(bundle.bundleKey)
        ]
        self._enqueueBatch(items)

    def _onDownloadAllPending(self) -> None:
        items = [
            (bundle.bundleKey, [file.messageId for file in bundle.pendingFiles])
            for bundle in self._pack.inbox.pendingBundles()
            if not bundle.isSourceDeleted
        ]
        self._enqueueBatch(items)

    def _enqueueBatch(self, items: list[tuple[str, list[int]]]) -> None:
        if not items:
            self.inboxStatus.setText(self.tr("没有可入队的媒体组"))
            return
        added = 0
        self._isBatchEnqueuing = True
        try:
            for bundleKey, msgIds in items:
                if self._pack.enqueueInboxBundle(bundleKey, self._folder, msgIds) is not None:
                    added += 1
                    remaining = self._selectedFiles.get(bundleKey)
                    if remaining:
                        remaining -= set(msgIds)
                        if not remaining:
                            self._selectedFiles.pop(bundleKey, None)
        finally:
            self._isBatchEnqueuing = False
        self._reloadInbox()
        self.inboxStatus.setText(self.tr("已加入 {count} 个下载任务").format(count=added))

    def _onAccountStateChanged(self) -> None:
        isLoggedIn = self._pack.account.isLoggedIn
        self.loginHint.setVisible(not isLoggedIn)
        self._updateActionStates()

    def _onInboxChanged(self) -> None:
        if not self._isBatchEnqueuing:
            self._reloadInbox()

    def _reloadInbox(self) -> None:
        inbox = self._pack.inbox
        self._pruneSelectionAndExpanded()
        if inbox.chatId:
            display = f"{inbox.title} ({inbox.chatId})" if inbox.title else inbox.chatId
            self.channelLabel.setText(display)
        else:
            self.channelLabel.setText(self.tr("尚未绑定个人频道"))
        self.watermarkLabel.setText(
            self.tr("已同步至消息 #{msgId}").format(msgId=inbox.lastMsgId)
            if inbox.lastMsgId > 0
            else self.tr("尚未同步")
        )
        self._renderInboxPage()
        self._updateActionStates()

    def _pruneSelectionAndExpanded(self) -> None:
        bundlesByKey = {bundle.bundleKey: bundle for bundle in self._pack.inbox.bundles}
        nextSelected: dict[str, set[int]] = {}
        for key, msgIds in self._selectedFiles.items():
            bundle = bundlesByKey.get(key)
            if bundle is None:
                continue
            validIds = {file.messageId for file in bundle.activeFiles}
            kept = set(msgIds) & validIds
            if kept:
                nextSelected[key] = kept
        self._selectedFiles = nextSelected
        self._expandedKeys &= set(bundlesByKey)

    def _renderInboxPage(self) -> None:
        self._clearCards()
        allBundles = self._pack.inbox.bundles
        filtered = [
            bundle
            for bundle in allBundles
            if matchBundleStatus(bundle, self._statusFilter)
            and isBundleMatch(bundle, self._searchText)
        ]
        ordered = sortInboxBundles(filtered, self._sortMode)
        totalItems = len(ordered)
        self._totalPages = max(1, math.ceil(totalItems / self._pageSize))
        self._currentPage = max(1, min(self._currentPage, self._totalPages))

        start = (self._currentPage - 1) * self._pageSize
        pageBundles = ordered[start : start + self._pageSize]

        if not pageBundles:
            if not allBundles:
                emptyText = (
                    self.tr('还没有同步到的媒体消息，可点击"同步"')
                    if self._pack.inbox.chatId
                    else self.tr('请先点击"绑定频道"选择你的个人私密频道')
                )
            else:
                emptyText = self.tr("当前筛选条件下没有匹配的媒体消息")
            self._emptyLabel = CaptionLabel(emptyText, self.inboxList)
            self._emptyLabel.setObjectName("inboxEmptyLabel")
            self.inboxLayout.insertWidget(0, self._emptyLabel)
        else:
            for index, bundle in enumerate(pageBundles):
                card = InboxBundleCard(
                    bundle,
                    selectedMessageIds=self._selectedFiles.get(bundle.bundleKey),
                    isExpanded=bundle.bundleKey in self._expandedKeys,
                    parent=self.inboxList,
                )
                card.downloadRequested.connect(self._onDownloadBundle)
                card.skipToggled.connect(self._onSkipToggled)
                card.removeRequested.connect(self._onRemoveBundle)
                card.selectionChanged.connect(self._onCardSelectionChanged)
                card.expandChanged.connect(self._onCardExpandChanged)
                self.inboxLayout.insertWidget(index, card)
                self._cards.append(card)

        self.pageInfoLabel.setText(
            self.tr("第 {page} / {total} 页（共 {count} 条）").format(
                page=self._currentPage, total=self._totalPages, count=totalItems,
            )
        )
        self.prevPageButton.setEnabled(self._currentPage > 1)
        self.nextPageButton.setEnabled(self._currentPage < self._totalPages)
        canJump = self._totalPages > 1
        self.pageJumpEdit.setEnabled(canJump)
        self.pageJumpButton.setEnabled(canJump)
        self.inboxScroll.verticalScrollBar().setValue(0)
        self._updateSummary()

    def _clearCards(self) -> None:
        for card in self._cards:
            self.inboxLayout.removeWidget(card)
            card.setParent(None)
            card.deleteLater()
        self._cards.clear()
        if self._emptyLabel is not None:
            self.inboxLayout.removeWidget(self._emptyLabel)
            self._emptyLabel.setParent(None)
            self._emptyLabel.deleteLater()
            self._emptyLabel = None

    def _refreshCardSelection(self, bundleKey: str) -> None:
        selected = self._selectedFiles.get(bundleKey, set())
        for card in self._cards:
            if card.bundle.bundleKey == bundleKey:
                card.setSelectedMessageIds(selected)
                break

    def _updateSummary(self) -> None:
        bundles = self._pack.inbox.bundles
        bundlesByKey = {bundle.bundleKey: bundle for bundle in bundles}
        pending = sum(1 for bundle in bundles if not bundle.isSourceDeleted and bundle.status == "new")
        queued = sum(1 for bundle in bundles if not bundle.isSourceDeleted and bundle.status == "queued")
        completed = sum(1 for bundle in bundles if not bundle.isSourceDeleted and bundle.status == "completed")

        selectedGroups = 0
        selectedFiles = 0
        selectedSize = 0
        for key, msgIds in self._selectedFiles.items():
            bundle = bundlesByKey.get(key)
            if bundle is None or not msgIds:
                continue
            selectedGroups += 1
            selectedFiles += len(msgIds)
            selectedSize += measureSelectedBundleSize(bundle, msgIds)

        self.inboxSummaryLabel.setText(
            self.tr(
                "共 {total} 组（待下载 {pending} / 已入队 {queued} / 已完成 {completed}），"
                "已选 {selectedGroups} 组 / {selectedFiles} 个文件，大小 {size}"
            ).format(
                total=len(bundles),
                pending=pending,
                queued=queued,
                completed=completed,
                selectedGroups=selectedGroups,
                selectedFiles=selectedFiles,
                size=toReadableSize(selectedSize),
            )
        )
        self.downloadSelectedButton.setEnabled(selectedFiles > 0)
        hasPendingFiles = any(not bundle.isSourceDeleted and bool(bundle.pendingFiles) for bundle in bundles)
        self.downloadAllPendingButton.setEnabled(hasPendingFiles)

    def _updateActionStates(self) -> None:
        hasChannel = bool(self._pack.inbox.chatId)
        self.syncButton.setEnabled(hasChannel and not self._isSyncBusy)
        self.loadOlderButton.setEnabled(
            hasChannel and not self._isSyncBusy and self._pack.inbox.oldestMsgId > 1
        )
        self.clearFinishedButton.setEnabled(bool(self._pack.inbox.bundles) and not self._isSyncBusy)
        self.bindChannelButton.setEnabled(not self._isChatListBusy)
