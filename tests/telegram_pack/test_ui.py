from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import asyncio
import threading
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import qfluentwidgets
import qfluentwidgets._rc as qfw_rc
from PySide6.QtCore import QFile, QResource, Qt, QTimer

if not QFile.exists(":/qfluentwidgets/images/icons/ChevronRightMed_black.svg"):
    QResource.registerResource(str(qfw_rc.RCC_PATH))
from PySide6.QtWidgets import QFileDialog, QWidget
from qfluentwidgets import (
    FluentIcon,
    MessageBox,
    RangeSettingCard,
    SwitchSettingCard,
    Theme,
)

from app.config.cfg import cfg
from app.models.task import Task, TaskError, TaskFile, TaskOptions, TaskStatus
from app.services.coroutine_runner import CoroutineRunner
from app.signal import Signal
from app.view.cards.task_cards import MultiFileTaskCard, TaskCard
from app.view.components.scroll_area import ScrollArea
from app.view.components.setting_cards import LineEditSettingCard, SelectFolderSettingCard
from telegram_pack.account import TelegramAccount
from telegram_pack.cards import TelegramTaskCard
from telegram_pack.config import telegramConfig
from telegram_pack.inbox import TelegramInbox
from telegram_pack.pack import TelegramPack
from telegram_pack.page import (
    InboxBundleCard,
    TelegramChannelDialog,
    TelegramPage,
    formatBundleMeta,
    formatBundleTitle,
)
from telegram_pack.parse import groupExportedMessages
from telegram_pack.runtime import TelegramChat
from telegram_pack.setting_cards import (
    TelegramDesktopLoginDialog,
    TelegramLoginSettingCard,
    TelegramScanLoginDialog,
    toQrMatrixPixmap,
)
from telegram_pack.task import TelegramFile, TelegramTask


def sampleQrMatrix(size: int = 21) -> tuple[tuple[bool, ...], ...]:
    return tuple(
        tuple(
            False if (r < 2 or r >= size - 2 or c < 2 or c >= size - 2) else ((r + c) % 2 == 0)
            for c in range(size)
        )
        for r in range(size)
    )


def fileMessage(
    messageId: int,
    fileName: str,
    *,
    size: int = 100,
    groupedId=None,
    text: str = "",
    date: int | None = None,
) -> dict:
    return {
        "id": messageId,
        "file": fileName,
        "size": size,
        "grouped_id": groupedId,
        "date": (1700000000 + messageId) if date is None else date,
        "text": text,
        "raw": {
            "ID": messageId,
            "Media": {"Document": {"Size": size, "Attributes": [{"FileName": fileName}]}},
        },
    }


async def waitUi(predicate, timeout: float = 8.0) -> None:
    from PySide6.QtWidgets import QApplication
    for _ in range(int(timeout / 0.02)):
        QApplication.processEvents()
        if predicate():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("timed out")


class FakeUiRunner:
    def __init__(
        self,
        *,
        installed: bool = True,
        authorized: bool = False,
        chats: list[TelegramChat] | None = None,
        exportPayload: dict | None = None,
        exportHandler=None,
        isBusy: bool = False,
    ) -> None:
        self.installed = installed
        self.authorized = authorized
        self.chats = list(chats or [])
        self.exportPayload = exportPayload or {"id": "1001", "messages": []}
        self.exportHandler = exportHandler
        self._isBusy = isBusy
        self.loginCalls: list[tuple[str, str, str]] = []
        self.qrPasswords: list[str] = []
        self.logoutCalls = 0
        self.exportCalls: list[tuple[str, dict]] = []
        self.runtime = SimpleNamespace(path=lambda: "/fake/tdl.exe" if self.installed else "")

    @property
    def isBusy(self) -> bool:
        return self._isBusy

    async def probeAuth(self) -> bool:
        return self.authorized

    async def loginInteractive(self, mode: str = "qr", *, desktopPath: str = "", passcode: str = "") -> None:
        self.loginCalls.append((mode, desktopPath, passcode))
        self.authorized = True

    async def loginQrSession(self, *, onQrMatrix, onPasswordRequired, readPassword, onStatus=None) -> None:
        self.loginCalls.append(("qr", "", ""))
        onQrMatrix(sampleQrMatrix())
        await asyncio.sleep(0.03)
        onPasswordRequired()
        password = await readPassword()
        if password is None:
            raise asyncio.CancelledError
        self.qrPasswords.append(password)
        self.authorized = True

    async def logout(self) -> bool:
        self.logoutCalls += 1
        self.authorized = False
        return True

    async def listChats(self) -> list[TelegramChat]:
        return list(self.chats)

    async def exportMessages(self, chatId: str, **kwargs) -> dict:
        self.exportCalls.append((chatId, kwargs))
        if self.exportHandler is not None:
            return self.exportHandler(chatId, **kwargs)
        return self.exportPayload


def buildUiPack(tmpPath: Path, runner: FakeUiRunner) -> tuple[TelegramPack, list[TelegramTask], list[int]]:
    loop = asyncio.get_running_loop()
    coroutineRunner = CoroutineRunner(loop.call_soon, loop=loop)
    pack = TelegramPack(SimpleNamespace(coroutineRunner=coroutineRunner))
    pack.runner = runner
    pack.account = TelegramAccount(coroutineRunner, runner)
    pack.config._account = pack.account
    pack.inbox = TelegramInbox(tmpPath / "telegram_inbox.json")
    pack.submit = coroutineRunner.submit

    added: list[TelegramTask] = []
    addThreads: list[int] = []

    def addTask(task: TelegramTask) -> bool:
        addThreads.append(threading.get_ident())
        added.append(task)
        return True

    async def parse(options: TaskOptions) -> TelegramTask:
        if "999" in options.url:
            raise TaskError("模拟解析失败")
        return TelegramTask(
            name=f"parsed_{options.url.rsplit('/', 1)[-1]}",
            url=options.url,
            outputFolder=options.outputFolder,
            chatId="1001",
            sourceMode="url",
        )

    pack.addTask = addTask
    pack.parse = parse
    return pack, added, addThreads


def test_setting_groups_build_cards_and_bind_runtime_folder(config, tmp_path, qtbot):
    parent = QWidget()
    qtbot.addWidget(parent)
    runner = FakeUiRunner(installed=True, authorized=True)
    account = TelegramAccount(None, runner)

    refreshes = 0
    folderChanges = 0

    class FakeRuntimeCard(QWidget):
        def refreshStatus(self) -> None:
            nonlocal refreshes
            refreshes += 1

        def _onInstallFolderChanged(self, *_args) -> None:
            nonlocal folderChanges
            folderChanges += 1

    previousAccount = telegramConfig._account
    previousFactory = telegramConfig.createRuntimeCard
    telegramConfig._account = account
    telegramConfig.createRuntimeCard = lambda _runtime, p: FakeRuntimeCard(p)
    try:
        groups = telegramConfig.settingGroups(parent)
        assert len(groups) == 1
        group = groups[0]

        folderCard = group.findChild(SelectFolderSettingCard)
        loginCard = group.findChild(TelegramLoginSettingCard)
        rangeCards = group.findChildren(RangeSettingCard)
        switchCards = group.findChildren(SwitchSettingCard)
        lineCards = group.findChildren(LineEditSettingCard)

        assert folderCard is not None
        assert loginCard is not None
        assert len(rangeCards) == 4
        assert len(switchCards) == 1
        assert len(lineCards) == 2
        assert refreshes == 1

        folderCard.pathChanged.emit(str(tmp_path / "TDL"))
        assert folderChanges == 1
    finally:
        telegramConfig._account = previousAccount
        telegramConfig.createRuntimeCard = previousFactory


async def test_login_setting_card_flows(config, qtbot):
    loop = asyncio.get_running_loop()
    coroutineRunner = CoroutineRunner(loop.call_soon, loop=loop)
    runner = FakeUiRunner(installed=False, authorized=False)
    account = TelegramAccount(coroutineRunner, runner)
    card = TelegramLoginSettingCard(account)
    qtbot.addWidget(card)
    card.show()

    assert "未安装 tdl" in card.contentLabel.text()
    assert not card.qrButton.isEnabled()
    assert not card.logoutButton.isEnabled()

    runner.installed = True
    account.refreshAuth()
    await waitUi(lambda: not account.isBusy and "未登录" in card.contentLabel.text())
    assert card.qrButton.isEnabled()

    pixmap = toQrMatrixPixmap(sampleQrMatrix(45), size=240)
    assert not pixmap.isNull()
    assert pixmap.width() == 240 and pixmap.height() == 240

    scanDialog = TelegramScanLoginDialog(account, card.window())
    qtbot.addWidget(scanDialog)
    scanDialog.show()
    await waitUi(lambda: not scanDialog.qrLabel.pixmap().isNull())

    qrRect = scanDialog.qrLabel.geometry()
    for sibling in (
        scanDialog.titleLabel,
        scanDialog.descriptionLabel,
        scanDialog.statusLabel,
        scanDialog.tipLabel,
        scanDialog.refreshButton,
    ):
        assert not qrRect.intersects(sibling.geometry()), f"QR 被 {sibling.objectName() or type(sibling).__name__} 遮挡"

    await waitUi(lambda: scanDialog.twoFaWidget.isVisible())
    assert scanDialog.qrLabel.isHidden()
    scanDialog.passwordEdit.setText("cloud-2fa-pwd")
    scanDialog.submitPasswordButton.click()
    await waitUi(lambda: account.isLoggedIn and "已登录" in card.contentLabel.text())
    assert runner.qrPasswords == ["cloud-2fa-pwd"]
    assert runner.loginCalls[-1] == ("qr", "", "")
    assert card.logoutButton.isEnabled()

    openedScan = False

    def closeQrDialog() -> None:
        nonlocal openedScan
        dialogs = [d for d in card.window().findChildren(TelegramScanLoginDialog) if d.isVisible()]
        if not dialogs:
            return
        openedScan = True
        dialogs[-1].cancelButton.click()
        openTimer.stop()

    openTimer = QTimer()
    openTimer.setInterval(20)
    openTimer.timeout.connect(closeQrDialog)
    openTimer.start()
    try:
        card.qrButton.click()
    finally:
        openTimer.stop()
    assert openedScan is True

    def submitDesktopDialog() -> None:
        dialogs = [d for d in card.window().findChildren(TelegramDesktopLoginDialog) if d.isVisible()]
        if not dialogs:
            return
        dialog = dialogs[-1]
        dialog.pathEdit.setText("D:/TelegramPortable/tdata")
        dialog.passcodeEdit.setText("local-pass")
        dialog.yesButton.click()
        timer.stop()

    timer = QTimer()
    timer.setInterval(20)
    timer.timeout.connect(submitDesktopDialog)
    timer.start()
    try:
        card.desktopButton.click()
        await waitUi(lambda: len(runner.loginCalls) == 2 and not account.isBusy)
    finally:
        timer.stop()
    assert runner.loginCalls[-1] == ("desktop", "D:/TelegramPortable/tdata", "local-pass")

    def confirmLogout() -> None:
        dialogs = [d for d in card.window().findChildren(MessageBox) if d.isVisible()]
        if not dialogs:
            return
        dialogs[-1].yesButton.click()
        logoutTimer.stop()

    logoutTimer = QTimer()
    logoutTimer.setInterval(20)
    logoutTimer.timeout.connect(confirmLogout)
    logoutTimer.start()
    try:
        card.logoutButton.click()
        await waitUi(lambda: runner.logoutCalls == 1 and not account.isLoggedIn)
    finally:
        logoutTimer.stop()
    assert not card.logoutButton.isEnabled()


async def test_page_direct_links_tab_and_busy_prompt(config, tmp_path, qtbot):
    runner = FakeUiRunner(installed=True, authorized=True, isBusy=True)
    pack, added, addThreads = buildUiPack(tmp_path, runner)
    assert pack.pages() == [TelegramPage]
    assert TelegramPage.icon is FluentIcon.SEND
    assert "Telegram" in TelegramPage.title

    page = TelegramPage(pack)
    qtbot.addWidget(page)
    page.show()

    assert page.stack.currentWidget() is page.inboxTab
    page.segment.setCurrentItem("direct")
    assert page.stack.currentWidget() is page.directTab

    page.directInput.setPlainText("not-a-telegram-link")
    page.directDownloadButton.click()
    assert "未识别" in page.directStatus.text()

    gate = asyncio.Event()

    async def blockedParse(options: TaskOptions) -> TelegramTask:
        await gate.wait()
        if "999" in options.url:
            raise TaskError("模拟解析失败")
        return TelegramTask(
            name=f"parsed_{options.url.rsplit('/', 1)[-1]}",
            url=options.url,
            outputFolder=options.outputFolder,
            chatId="1001",
            sourceMode="url",
        )

    pack.parse = blockedParse

    page.directInput.setPlainText(
        "https://t.me/c/123456/10\nhttps://t.me/c/123456/10\nhttps://t.me/c/123456/999\nhttps://t.me/chan/20?single"
    )
    mainThread = threading.get_ident()
    page.directDownloadButton.click()
    assert "当前有 Telegram 任务正在执行，正在排队解析文件列表..." in page.directStatus.text()
    gate.set()
    await waitUi(lambda: page.directDownloadButton.isEnabled() and len(added) == 2)

    assert [task.url for task in added] == [
        "https://t.me/c/123456/10",
        "https://t.me/chan/20?single",
    ]
    assert addThreads == [mainThread, mainThread]
    assert "已加入 2 个任务" in page.directStatus.text()
    assert "失败 1 条" in page.directStatus.text()


async def test_page_download_folder_persistence(config, tmp_path, qtbot, monkeypatch):
    cfg.set(telegramConfig.downloadFolder, "")
    runner = FakeUiRunner(installed=True, authorized=True)
    pack, _added, _threads = buildUiPack(tmp_path, runner)

    page = TelegramPage(pack)
    qtbot.addWidget(page)
    assert page.outputFolderLabel.text() == str(Path(cfg.downloadFolder.value))

    chosen = tmp_path / "telegram_custom_dir"
    chosen.mkdir()
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *_args: str(chosen))
    page.chooseFolderButton.click()

    assert page.outputFolderLabel.text() == str(chosen)
    assert telegramConfig.downloadFolder.value == str(chosen)

    recreated = TelegramPage(pack)
    qtbot.addWidget(recreated)
    assert recreated.outputFolderLabel.text() == str(chosen)


async def test_page_bind_sync_filter_skip_and_enqueue_inbox(config, tmp_path, qtbot):
    chats = [
        TelegramChat(chatId="2002", type="group", title="闲聊群", username=""),
        TelegramChat(chatId="1001", type="channel", title="我的私人收件箱", username=""),
    ]
    payload = {
        "id": 1001,
        "messages": [
            fileMessage(10, "video_a.mp4", size=300, groupedId=77, text="精选相册"),
            fileMessage(11, "audio_b.mp3", size=200, groupedId=77),
            fileMessage(15, "solo.mkv", size=500, text="单独电影"),
        ],
    }
    runner = FakeUiRunner(installed=True, authorized=True, chats=chats, exportPayload=payload)
    pack, added, _threads = buildUiPack(tmp_path, runner)
    pack.account.refreshAuth()
    await waitUi(lambda: pack.account.isLoggedIn)

    page = TelegramPage(pack)
    qtbot.addWidget(page)
    page.show()

    assert page.loginHint.isHidden()
    assert not page.syncButton.isEnabled()

    def chooseChannel() -> None:
        dialogs = [d for d in page.window().findChildren(TelegramChannelDialog) if d.isVisible()]
        if not dialogs:
            return
        dialog = dialogs[-1]
        assert "我的私人收件箱" in dialog.chatList.item(0).text()
        dialog.chatList.setCurrentRow(0)
        dialog.yesButton.click()
        bindTimer.stop()

    bindTimer = QTimer()
    bindTimer.setInterval(20)
    bindTimer.timeout.connect(chooseChannel)
    bindTimer.start()
    try:
        page.bindChannelButton.click()
        await waitUi(lambda: pack.inbox.chatId == "1001")
    finally:
        bindTimer.stop()

    assert "我的私人收件箱" in page.channelLabel.text()
    assert page.syncButton.isEnabled()

    page.syncButton.click()
    await waitUi(lambda: len(page.findChildren(InboxBundleCard)) == 2)
    assert "新增 2 组" in page.inboxStatus.text()
    assert "#15" in page.watermarkLabel.text()

    cards = page.findChildren(InboxBundleCard)
    assert all(card.checkBox.checkState() == Qt.CheckState.Unchecked for card in cards)
    assert "已选 0 组 / 0 个文件" in page.inboxSummaryLabel.text()

    page.setSearchText("精选相册")
    cards = page.findChildren(InboxBundleCard)
    assert [card.bundle.bundleKey for card in cards] == ["1001:g:77"]

    page.setSearchText("")
    cards = page.findChildren(InboxBundleCard)
    soloCard = next(card for card in cards if card.bundle.bundleKey == "1001:m:15")
    soloCard.skipButton.click()
    await waitUi(lambda: pack.inbox.bundleByKey("1001:m:15").status == "skipped")

    page.filterCombo.setCurrentIndex(4)
    skippedCards = page.findChildren(InboxBundleCard)
    assert [card.bundle.bundleKey for card in skippedCards] == ["1001:m:15"]

    skippedCards[0].skipButton.click()
    await waitUi(lambda: pack.inbox.bundleByKey("1001:m:15").status == "new")

    page.filterCombo.setCurrentIndex(0)
    page.downloadAllPendingButton.click()
    await waitUi(lambda: len(added) == 2)
    assert all(bundle.status == "queued" for bundle in pack.inbox.bundles)
    groupTask = next(task for task in added if task.bundleKey == "1001:g:77")
    assert [file.size for file in groupTask.files] == [300, 200]


async def test_page_pagination_sorting_and_cross_page_selection(config, tmp_path, qtbot):
    messages = [
        fileMessage(i, f"file_{i:02d}.mp4", size=i * 100, date=1700000000 + i * 60)
        for i in range(1, 26)
    ]
    runner = FakeUiRunner(installed=True, authorized=True, exportPayload={"id": 1001, "messages": messages})
    pack, added, _threads = buildUiPack(tmp_path, runner)
    pack.bindInboxChannel("1001", "分页测试频道")
    pack.applyInboxSync(groupExportedMessages(runner.exportPayload), 0)

    page = TelegramPage(pack)
    qtbot.addWidget(page)
    page.show()

    # 默认每页 20 条，最新优先（25..6）
    cardsPage1 = page.findChildren(InboxBundleCard)
    assert len(cardsPage1) == 20
    assert cardsPage1[0].bundle.firstMessageId == 25
    assert cardsPage1[-1].bundle.firstMessageId == 6
    assert "第 1 / 2 页（共 25 条）" in page.pageInfoLabel.text()
    assert not page.prevPageButton.isEnabled()
    assert page.nextPageButton.isEnabled()

    # 第 1 页勾选第 1 条（#25）
    cardsPage1[0].checkBox.click()
    assert "已选 1 组 / 1 个文件" in page.inboxSummaryLabel.text()

    # 翻到第 2 页（5..1），勾选 #5
    page.nextPageButton.click()
    cardsPage2 = page.findChildren(InboxBundleCard)
    assert [card.bundle.firstMessageId for card in cardsPage2] == [5, 4, 3, 2, 1]
    assert "第 2 / 2 页" in page.pageInfoLabel.text()
    assert page.prevPageButton.isEnabled()
    assert not page.nextPageButton.isEnabled()

    cardsPage2[0].checkBox.click()
    assert "已选 2 组 / 2 个文件" in page.inboxSummaryLabel.text()

    # 跳回第 1 页仍保留勾选
    page.pageJumpEdit.setText("1")
    page.pageJumpButton.click()
    cardsBack1 = page.findChildren(InboxBundleCard)
    assert cardsBack1[0].bundle.firstMessageId == 25
    assert cardsBack1[0].checkBox.checkState() == Qt.CheckState.Checked
    assert "已选 2 组 / 2 个文件" in page.inboxSummaryLabel.text()

    # 切换每页条数为 10 -> 重置第 1 页；排序切到最早优先 -> 第 1 条为 #1
    page.pageSizeCombo.setCurrentIndex(0)
    assert len(page.findChildren(InboxBundleCard)) == 10
    assert "第 1 / 3 页" in page.pageInfoLabel.text()

    page.sortCombo.setCurrentIndex(1)
    assert page.findChildren(InboxBundleCard)[0].bundle.firstMessageId == 1

    # 切到按大小排序 -> 最大为 #25
    page.sortCombo.setCurrentIndex(2)
    assert page.findChildren(InboxBundleCard)[0].bundle.firstMessageId == 25

    # 全选当前页待下载仅选当前页 10 条（原跨页 #5 保留，合计 11 条）
    page.selectPendingButton.click()
    assert "已选 11 组 / 11 个文件" in page.inboxSummaryLabel.text()

    page.clearSelectButton.click()
    assert "已选 0 组 / 0 个文件" in page.inboxSummaryLabel.text()

    # 跨页勾选 #25 与 #5 后点 "下载已选"
    page.findChildren(InboxBundleCard)[0].checkBox.click()
    page.pageJumpEdit.setText("3")
    page.pageJumpButton.click()
    page.findChildren(InboxBundleCard)[0].checkBox.click()
    assert "已选 2 组 / 2 个文件" in page.inboxSummaryLabel.text()

    page.downloadSelectedButton.click()
    await waitUi(lambda: len(added) == 2)
    assert {task.bundleKey for task in added} == {"1001:m:25", "1001:m:5"}
    assert "已选 0 组 / 0 个文件" in page.inboxSummaryLabel.text()

    # 删减到第 3 页消失时自动夹紧到末页
    for msgId in (5, 4, 3, 2, 1):
        pack.removeInboxBundle(f"1001:m:{msgId}")
    assert "第 2 / 2 页（共 20 条）" in page.pageInfoLabel.text()


async def test_card_expand_tristate_partial_download_and_deleted_source(config, tmp_path, qtbot):
    ts = 1700001200
    expectedTime = datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")
    payload = {
        "id": 1001,
        "messages": [
            fileMessage(10, "part1_done.mp4", size=100, groupedId=88, text="多文件相册", date=ts),
            fileMessage(11, "part2_todo.mp4", size=200, groupedId=88, date=ts),
            fileMessage(12, "part3_todo.mp4", size=300, groupedId=88, date=ts),
            fileMessage(20, "all_gone.mkv", size=400, text="即将被删源", date=ts),
        ],
    }
    runner = FakeUiRunner(installed=True, authorized=True, exportPayload=payload)
    pack, added, _threads = buildUiPack(tmp_path, runner)
    pack.bindInboxChannel("1001", "媒体组测试")
    pack.applyInboxSync(groupExportedMessages(payload), 0)
    pack.markBundleCompleted("1001:g:88", [10])
    pack.inbox.markFilesStatus("1001:m:20", [20], "completed")
    pack.inbox.bundleByKey("1001:m:20").files[0].isDeleted = True
    pack.inbox.save()

    page = TelegramPage(pack)
    qtbot.addWidget(page)
    page.show()

    cards = {card.bundle.bundleKey: card for card in page.findChildren(InboxBundleCard)}
    albumCard = cards["1001:g:88"]
    deletedCard = cards["1001:m:20"]

    assert expectedTime in albumCard.metaLabel.text()
    assert albumCard.statusLabel.text() == "部分完成 1/3"
    assert deletedCard.statusLabel.text() == "源消息已删"
    assert not deletedCard.checkBox.isEnabled()
    assert not deletedCard.downloadButton.isEnabled()

    # 部分完成组跳过 -> 显示 "已跳过 (已完成 1/3)" 且按钮变为 "恢复待下载"，点击恢复保留已完成文件
    albumCard.skipButton.click()
    await waitUi(lambda: pack.inbox.bundleByKey("1001:g:88").status == "skipped")
    skippedAlbum = next(
        c for c in page.findChildren(InboxBundleCard) if c.bundle.bundleKey == "1001:g:88"
    )
    assert skippedAlbum.statusLabel.text() == "已跳过 (已完成 1/3)"
    assert skippedAlbum.skipButton.text() == "恢复待下载"
    skippedAlbum.skipButton.click()
    await waitUi(lambda: pack.inbox.bundleByKey("1001:g:88").status == "new")
    assert [f.status for f in pack.inbox.bundleByKey("1001:g:88").files] == ["completed", "new", "new"]

    # 筛选 "源消息已删"
    page.filterCombo.setCurrentIndex(5)
    assert [c.bundle.bundleKey for c in page.findChildren(InboxBundleCard)] == ["1001:m:20"]
    page.filterCombo.setCurrentIndex(0)

    cards = {card.bundle.bundleKey: card for card in page.findChildren(InboxBundleCard)}
    albumCard = cards["1001:g:88"]
    assert albumCard.fileListWidget.isHidden()

    # 展开左侧按钮并检查单文件状态展示
    albumCard.toggleButton.click()
    assert not albumCard.fileListWidget.isHidden()
    assert albumCard.fileStatusLabels[10].text() == "已完成"
    assert albumCard.fileStatusLabels[11].text() == "待下载"

    # 勾选单个子文件 -> 组复选框变为 PartiallyChecked
    albumCard.fileCheckBoxes[11].click()
    assert albumCard.checkBox.checkState() == Qt.CheckState.PartiallyChecked
    assert "已选 1 组 / 1 个文件" in page.inboxSummaryLabel.text()

    # 组复选框点击从 PartiallyChecked -> 全选；再点 -> 全不选
    albumCard.checkBox.click()
    assert albumCard.checkBox.checkState() == Qt.CheckState.Checked
    assert "已选 1 组 / 3 个文件" in page.inboxSummaryLabel.text()
    albumCard.checkBox.click()
    assert albumCard.checkBox.checkState() == Qt.CheckState.Unchecked

    # 仅选 [11] 后点单卡 "下载" -> 只下载 messageId 11，且展开状态仍保持
    albumCard.fileCheckBoxes[11].click()
    albumCard.downloadButton.click()
    await waitUi(lambda: len(added) == 1)
    assert [file.messageId for file in added[0].files] == [11]

    reloadedAlbum = next(
        c for c in page.findChildren(InboxBundleCard) if c.bundle.bundleKey == "1001:g:88"
    )
    assert not reloadedAlbum.fileListWidget.isHidden()
    assert reloadedAlbum.statusLabel.text() == "部分入队 1/3"
    assert reloadedAlbum.fileStatusLabels[11].text() == "已入队"

    # 单卡 "移出" 按钮
    reloadedDeleted = next(
        c for c in page.findChildren(InboxBundleCard) if c.bundle.bundleKey == "1001:m:20"
    )
    reloadedDeleted.removeButton.click()
    assert pack.inbox.bundleByKey("1001:m:20") is None


async def test_page_sync_reconcile_older_and_clear_finished(config, tmp_path, qtbot):
    syncStep = 0

    def handleExport(chatId: str, **kwargs) -> dict:
        nonlocal syncStep
        if "minMsgId" in kwargs and "maxMsgId" in kwargs and kwargs["maxMsgId"] > 0:
            if kwargs["minMsgId"] <= 15 <= kwargs["maxMsgId"]:
                return {"id": 1001, "messages": [fileMessage(15, "older.mp4", size=80)]}
            return {"id": 1001, "messages": []}
        syncStep += 1
        if syncStep == 1:
            return {
                "id": 1001,
                "messages": [
                    fileMessage(100, "a.mp4", size=100, groupedId=900),
                    fileMessage(101, "b.mp4", size=200, groupedId=900),
                    fileMessage(105, "gone_new.mp4", size=50),
                ],
            }
        return {
            "id": 1001,
            "messages": [
                fileMessage(101, "b.mp4", size=200, groupedId=900),
                fileMessage(102, "c.mp4", size=300, groupedId=900),
                fileMessage(110, "brand_new.mp4", size=400),
            ],
        }

    runner = FakeUiRunner(installed=True, authorized=True, exportHandler=handleExport)
    pack, _added, _threads = buildUiPack(tmp_path, runner)
    pack.bindInboxChannel("1001", "对账频道")

    page = TelegramPage(pack)
    qtbot.addWidget(page)
    page.show()

    # 首次同步
    page.syncButton.click()
    await waitUi(lambda: len(pack.inbox.bundles) == 2)
    assert "新增 2 组" in page.inboxStatus.text()

    # 将 100 标为 completed，同时勾选 100、101 和 105
    pack.markBundleCompleted("1001:g:900", [100])
    cards = {c.bundle.bundleKey: c for c in page.findChildren(InboxBundleCard)}
    cards["1001:g:900"].toggleButton.click()
    cards["1001:g:900"].fileCheckBoxes[100].click()
    cards["1001:g:900"].fileCheckBoxes[101].click()
    cards["1001:m:105"].checkBox.click()
    assert "已选 2 组 / 3 个文件" in page.inboxSummaryLabel.text()

    # 再次同步：105 被移除、100 被标为源消息已删、102 追加更新、110 新增，且自动裁剪已删源/不存在的选集
    page.syncButton.click()
    await waitUi(lambda: pack.inbox.bundleByKey("1001:m:110") is not None)
    statusText = page.inboxStatus.text()
    assert "新增 1 组" in statusText
    assert "更新 1 组" in statusText
    assert "移除 1 组" in statusText
    assert "标为源消息已删 1 项" in statusText
    assert "已选 1 组 / 1 个文件" in page.inboxSummaryLabel.text()

    albumCard = next(
        c for c in page.findChildren(InboxBundleCard) if c.bundle.bundleKey == "1001:g:900"
    )
    assert not albumCard.fileCheckBoxes[100].isEnabled()
    assert albumCard.fileStatusLabels[100].text() == "源消息已删"
    assert albumCard.fileCheckBoxes[101].isChecked()

    # 加载更早消息
    page.loadOlderButton.click()
    await waitUi(lambda: pack.inbox.bundleByKey("1001:m:15") is not None)
    assert "已加载 1 条更早媒体组" in page.inboxStatus.text()

    # 一键清理已完成/已删源
    pack.markBundleCompleted("1001:m:15", [15])
    page.clearFinishedButton.click()
    assert pack.inbox.bundleByKey("1001:m:15") is None
    assert "已清理 1 条" in page.inboxStatus.text()


def test_multi_file_task_card_shows_completed_count_while_running(qtbot, tmp_path):
    class CategoryServiceStub:
        categoriesChanged = Signal()

        @staticmethod
        def categoryById(_cid):
            return None

    taskService = SimpleNamespace(checksumProgress=lambda _task: None)
    featureService = SimpleNamespace()
    categoryService = CategoryServiceStub()

    tgTask = TelegramTask(
        name="多文件测试组",
        url="https://t.me/chan/10",
        outputFolder=tmp_path,
        files=[
            TelegramFile(index=0, relativePath="a.mp4", size=100, selected=True, messageId=10),
            TelegramFile(index=1, relativePath="b.mp4", size=100, selected=True, messageId=11),
            TelegramFile(index=2, relativePath="c.mp4", size=100, selected=False, messageId=12),
        ],
        fileSize=200,
    )
    card = TelegramTaskCard(tgTask, taskService, featureService, categoryService)
    qtbot.addWidget(card)
    card.show()

    card.refresh(force=True)
    assert card.statusLabel.text() == "2/3 个文件"

    tgTask.status = TaskStatus.RUNNING
    card.refresh()
    assert not card.statusLabel.isHidden()
    assert card.statusLabel.text() == "0/2 个文件"

    tgTask.files[0].completed = True
    card.refresh()
    assert card.statusLabel.text() == "1/2 个文件"

    tgTask.status = TaskStatus.PAUSED
    card.refresh()
    assert not card.statusLabel.isHidden()
    assert card.statusLabel.text() == "任务已经暂停 (1/2 个文件)"

    Path(tgTask.outputPath).mkdir(parents=True, exist_ok=True)
    tgTask.status = TaskStatus.COMPLETED
    card.refresh()
    assert card.statusLabel.text() == "2/3 个文件"

    # 单文件任务卡片在 RUNNING 时保持原有隐藏 statusLabel 行为
    singleTask = Task(
        name="single.zip",
        url="https://example.com/single.zip",
        packId="http",
        outputFolder=tmp_path,
        fileSize=1024,
        status=TaskStatus.RUNNING,
    )
    singleCard = TaskCard(singleTask, taskService, featureService, categoryService)
    qtbot.addWidget(singleCard)
    singleCard.show()
    singleCard.refresh(force=True)
    assert singleCard.statusLabel.isHidden()
    assert isinstance(card, MultiFileTaskCard)


async def test_page_supports_dark_and_light_transparent_containers(config, tmp_path, qtbot):
    runner = FakeUiRunner(installed=True, authorized=True)
    pack, _added, _threads = buildUiPack(tmp_path, runner)
    bundles = groupExportedMessages({
        "id": 1001,
        "messages": [fileMessage(10, "clip.mp4", size=128, text="测试卡片")],
    })
    pack.bindInboxChannel("1001", "我的频道")
    pack.applyInboxSync(bundles, 0)

    page = TelegramPage(pack)
    qtbot.addWidget(page)
    page.show()

    try:
        for theme in (Theme.DARK, Theme.LIGHT):
            qfluentwidgets.setTheme(theme)
            scrolls = page.findChildren(ScrollArea)
            assert scrolls
            for scroll in scrolls:
                assert "transparent" in scroll.styleSheet().lower()
                assert "transparent" in scroll.viewport().styleSheet().lower()
            assert "transparent" in page.inboxList.styleSheet().lower()
            assert page.inboxHeaderCard.isVisible()
            assert len(page.findChildren(InboxBundleCard)) == 1
            page.segment.setCurrentItem("direct")
            assert page.directCard.isVisible()
            page.segment.setCurrentItem("inbox")
    finally:
        qfluentwidgets.setTheme(Theme.AUTO)


def test_telegram_task_card_message_title_and_range_across_statuses(qtbot, tmp_path):
    class CategoryServiceStub:
        categoriesChanged = Signal()

        @staticmethod
        def categoryById(_cid):
            return None

    taskService = SimpleNamespace(checksumProgress=lambda _task: None)
    featureService = SimpleNamespace()
    categoryService = CategoryServiceStub()

    # 1. 单文件且有自定义消息标题（与文件名不同）
    singleTask = TelegramTask(
        name="video.mp4",
        url="https://t.me/chan/123",
        outputFolder=tmp_path,
        messageTitle="今天分享一个精彩视频",
        messageRange="#123",
        files=[TelegramFile(index=0, relativePath="video.mp4", size=100, selected=True, messageId=123)],
        fileSize=100,
    )
    singleCard = TelegramTaskCard(singleTask, taskService, featureService, categoryService)
    qtbot.addWidget(singleCard)
    singleCard.show()

    assert singleCard.toDisplayName() == "今天分享一个精彩视频"
    assert singleCard.nameLabel.text() == "今天分享一个精彩视频"

    singleCard.refresh(force=True)
    assert singleCard.statusLabel.text() == "#123 | video.mp4 | 任务正在等待"

    singleTask.status = TaskStatus.RUNNING
    singleCard.refresh()
    assert not singleCard.statusLabel.isHidden()
    assert singleCard.statusLabel.text() == "#123 | video.mp4"

    singleTask.status = TaskStatus.PAUSED
    singleCard.refresh()
    assert singleCard.statusLabel.text() == "#123 | video.mp4 | 任务已经暂停"

    singleTask.steps[0].setError(TaskError("网络异常"))
    singleTask.status = TaskStatus.FAILED
    singleCard.refresh()
    assert singleCard.statusLabel.text().startswith("#123 | video.mp4 | ")
    assert "网络异常" in singleCard.statusLabel.text()

    singleTask.steps[0].error = None
    singleTask.status = TaskStatus.COMPLETED
    singleCard.refresh()
    assert singleCard.statusLabel.text() == "#123 | video.mp4 | 文件缺失"

    Path(singleTask.outputPath).write_bytes(b"ok")
    singleCard.refresh(force=True)
    assert singleCard.statusLabel.text().startswith("#123 | video.mp4 | ")
    assert "文件缺失" not in singleCard.statusLabel.text()

    # 2. 单文件无正文时标题等于文件名，只展示消息号避免重复
    plainSingleTask = TelegramTask(
        name="clip.mp4",
        url="https://t.me/chan/124",
        outputFolder=tmp_path,
        messageTitle="clip.mp4",
        messageRange="#124",
        files=[TelegramFile(index=0, relativePath="clip.mp4", size=100, selected=True, messageId=124)],
        fileSize=100,
    )
    plainSingleTask.status = TaskStatus.RUNNING
    plainSingleCard = TelegramTaskCard(plainSingleTask, taskService, featureService, categoryService)
    qtbot.addWidget(plainSingleCard)
    plainSingleCard.refresh(force=True)
    assert plainSingleCard.statusLabel.text() == "#124"

    # 3. 多文件任务保留并衔接文件进度与消息范围
    multiTask = TelegramTask(
        name="tg_chan_125",
        url="https://t.me/chan/125",
        outputFolder=tmp_path,
        messageTitle="精选媒体合集",
        messageRange="#125~#128",
        files=[
            TelegramFile(index=0, relativePath="a.mp4", size=100, selected=True, messageId=125),
            TelegramFile(index=1, relativePath="b.mp4", size=100, selected=True, messageId=126),
            TelegramFile(index=2, relativePath="c.mp4", size=100, selected=False, messageId=128),
        ],
        fileSize=200,
    )
    multiCard = TelegramTaskCard(multiTask, taskService, featureService, categoryService)
    qtbot.addWidget(multiCard)
    multiCard.refresh(force=True)
    assert multiCard.toDisplayName() == "精选媒体合集"
    assert multiCard.statusLabel.text() == "#125~#128 | 2/3 个文件"

    multiTask.status = TaskStatus.RUNNING
    multiTask.files[0].completed = True
    multiCard.refresh()
    assert multiCard.statusLabel.text() == "#125~#128 | 1/2 个文件"

    multiTask.status = TaskStatus.PAUSED
    multiCard.refresh()
    assert multiCard.statusLabel.text() == "#125~#128 | 任务已经暂停 (1/2 个文件)"

    multiTask.steps[0].setError(TaskError("部分失败"))
    multiTask.status = TaskStatus.FAILED
    multiCard.refresh()
    assert "#125~#128 | " in multiCard.statusLabel.text()
    assert "部分失败" in multiCard.statusLabel.text()

    Path(multiTask.outputPath).mkdir(parents=True, exist_ok=True)
    multiTask.steps[0].error = None
    multiTask.status = TaskStatus.COMPLETED
    multiCard.refresh()
    assert multiCard.statusLabel.text() == "#125~#128 | 2/3 个文件"

    # 4. 历史老任务无 messageTitle 时平滑回退 task.name
    legacyTask = TelegramTask(name="legacy_clip.mp4", url="https://t.me/chan/999", outputFolder=tmp_path)
    legacyCard = TelegramTaskCard(legacyTask, taskService, featureService, categoryService)
    qtbot.addWidget(legacyCard)
    assert legacyCard.toDisplayName() == "legacy_clip.mp4"


def test_page_bundle_format_helpers_reuse_parse():
    bundles = groupExportedMessages({
        "id": 1001,
        "messages": [
            fileMessage(10, "a.mp4", size=100, groupedId=77, text="  第一行标题\n第二行"),
            fileMessage(12, "b.mp4", size=200, groupedId=77),
        ],
    })
    inbox = TelegramInbox()
    added = inbox.mergeBundles(bundles)
    assert formatBundleTitle(added[0]) == "第一行标题"
    assert "#10~#12" in formatBundleMeta(added[0])
