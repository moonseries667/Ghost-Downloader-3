from __future__ import annotations

from typing import TYPE_CHECKING

from app.config.cfg import (
    ConfigItem, OptionsConfigItem, OptionsValidator, RangeConfigItem, RangeValidator,
)
from app.models.pack import PackConfig

if TYPE_CHECKING:
    from PySide6.QtWidgets import QWidget
    from app.view.components.setting_card_group import CollapsibleSettingCardGroup
    from .account import QuarkAccount

TEMP_CLEAN_MODES = ("purge", "recycle", "keep")


class QuarkConfig(PackConfig):
    _account: QuarkAccount
    cookie = ConfigItem("Quark", "Cookie", "")
    subworkerCount = RangeConfigItem("Quark", "SubworkerCount", 8, RangeValidator(1, 32))
    concurrentFiles = RangeConfigItem("Quark", "ConcurrentFiles", 3, RangeValidator(1, 8))
    tempCleanMode = OptionsConfigItem(
        "Quark", "TempCleanMode", "purge", OptionsValidator(list(TEMP_CLEAN_MODES)),
    )
    tempRetentionHours = RangeConfigItem("Quark", "TempRetentionHours", 24, RangeValidator(0, 168))

    def settingGroups(self, parent: QWidget) -> list[CollapsibleSettingCardGroup]:
        from qfluentwidgets import ComboBoxSettingCard, FluentIcon, RangeSettingCard
        from app.view.components.setting_card_group import CollapsibleSettingCardGroup
        from .setting_cards import QuarkLoginSettingCard

        group = CollapsibleSettingCardGroup(self.tr("夸克网盘"), "quark", parent)
        group.addSettingCards([
            QuarkLoginSettingCard(self._account, group),
            RangeSettingCard(self.subworkerCount, FluentIcon.CLOUD, self.tr("分片并发"),
                             self.tr("夸克单任务总并发连接数，独立于全局预分片数"), group),
            ComboBoxSettingCard(
                self.tempCleanMode,
                FluentIcon.DELETE,
                self.tr("临时目录清理方式"),
                self.tr("下载完成后或保留期满时如何处理网盘临时目录"),
                texts=[self.tr("彻底清除"), self.tr("移入回收站"), self.tr("保留临时目录")],
                parent=group,
            ),
            RangeSettingCard(
                self.tempRetentionHours,
                FluentIcon.HISTORY,
                self.tr("临时目录保留时长"),
                self.tr("保留期间同分享重下或补选文件可直接复用，0 表示完成后立即清理（小时）"),
                group,
            ),
            RangeSettingCard(self.concurrentFiles, FluentIcon.DOWNLOAD, self.tr("同时下载文件数"),
                             self.tr("同任务内并行下载的文件数量，共享总并发连接数"), group),
        ])
        return [group]


quarkConfig = QuarkConfig()
