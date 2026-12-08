from __future__ import annotations

import asyncio
import json
from struct import unpack
from types import SimpleNamespace

import pytest
from aiohttp import web

from app.config.cfg import cfg
from app.models.task import Task, TaskError, TaskOptions, TaskStatus
from quark_pack.client import QUARK_PC_UA, DriveEntry, QuarkClient
from quark_pack.config import quarkConfig
from quark_pack.pack import QuarkParser
from quark_pack.task import QuarkTask, buildDriveTask, cleanExpiredTempFolders
from quark_pack.transfer import CHUNK_SIZE
from tests.helpers import buildFileContent, buildRangeHandler, runStep, waitUntil
from tests.quark_pack.conftest import buildQuarkClient, buildQuarkTestClient

COOKIE = "__pus=fake-pus-value-DO-NOT-LEAK"


def dumped(task: Task) -> str:
    return json.dumps(task.toDict(), ensure_ascii=False)


def bindClient(origin) -> QuarkClient:
    cfg.set(quarkConfig.cookie, COOKIE)
    cfg.set(quarkConfig.subworkerCount, 1)
    origin.taskDoneAfter = 1
    origin.mapSavedFids = True
    return buildQuarkClient(origin, readCookie=lambda: str(quarkConfig.cookie.value or ""))


async def serveBytes(startServer, bodies: dict[str, bytes], *, failUntil: int = 0):
    state = {"hits": 0, "referers": [], "cookies": [], "userAgents": []}

    async def handler(request: web.Request) -> web.StreamResponse:
        state["hits"] += 1
        state["referers"].append(request.headers.get("Referer", ""))
        state["cookies"].append(request.headers.get("Cookie", ""))
        state["userAgents"].append(request.headers.get("User-Agent", ""))
        fid = request.path.rstrip("/").rsplit("/", 1)[-1]
        if state["hits"] <= failUntil:
            return web.Response(status=403)
        return await buildRangeHandler(bodies[fid])(request)

    served = await startServer(handler)
    return served.removesuffix("/file") + "/bytes", state


def shareFile(fid: str, name: str, size: int, token: str) -> dict:
    return {
        "fid": fid, "file_name": name, "size": size, "dir": False, "share_fid_token": token,
    }


async def parseShare(origin, url: str, folder):
    client = bindClient(origin)
    task = await QuarkParser(SimpleNamespace(client=client)).parse(
        TaskOptions(url=url, outputFolder=folder),
    )
    return task


async def test_share_parse_does_not_save_and_single_file_cleans_temp(quarkOrigin, startServer, downloadFolder):
    content = b"single-file-body" * 40
    quarkOrigin.shareLists = {"0": [shareFile("file-b", "b.txt", len(content), "tok-b")]}
    root, _state = await serveBytes(startServer, {"saved-file-b": content})
    quarkOrigin.downloadRoot = root
    cfg.set(quarkConfig.tempRetentionHours, 0)
    task = await parseShare(quarkOrigin, "https://pan.quark.cn/s/plain001", downloadFolder)
    assert not any(call["path"].endswith("/share/sharepage/save") for call in quarkOrigin.calls)
    assert task.name == "b.txt"
    assert task.sourceKind == "share"

    await runStep(task.steps[0])

    assert (downloadFolder / "b.txt").read_bytes() == content
    assert quarkOrigin.deleteBodies == [{
        "action_type": 2,
        "filelist": [f"fid-{task.tempFolderName}"],
        "exclude_fids": [],
    }]
    assert quarkOrigin.recycleRemoveBodies == [{
        "select_mode": 2,
        "record_list": [f"rec-fid-{task.tempFolderName}"],
    }]
    assert task.tempFolderFid == ""
    assert task.files[0].savedFid == ""
    assert task.status == TaskStatus.COMPLETED


async def test_share_run_writes_nested_files(quarkOrigin, startServer, downloadFolder):
    nested = b"nested-a" * 50
    rootFile = b"root-b" * 40
    quarkOrigin.shareLists = {
        "0": [
            {"fid": "dir-1", "file_name": "目录甲", "size": 0, "dir": True, "share_fid_token": "tok-dir"},
            shareFile("file-b", "b.txt", len(rootFile), "tok-b"),
        ],
        "dir-1": [shareFile("file-a", "a.txt", len(nested), "tok-a")],
    }
    root, state = await serveBytes(startServer, {
        "saved-file-a": nested,
        "saved-file-b": rootFile,
    })
    quarkOrigin.downloadRoot = root
    task = await parseShare(quarkOrigin, "https://pan.quark.cn/s/plain001?pwd=ab12", downloadFolder)
    assert [item.pdirFid for item in task.files] == ["dir-1", "0"]

    await runStep(task.steps[0])

    folder = downloadFolder / "分享标题"
    assert (folder / "目录甲" / "a.txt").read_bytes() == nested
    assert (folder / "b.txt").read_bytes() == rootFile
    assert [body["pdir_fid"] for body in quarkOrigin.saveBodies] == ["dir-1", "0"]
    assert state["referers"]
    assert all(item == "https://pan.quark.cn/" for item in state["referers"])
    assert all(COOKIE in item for item in state["cookies"])
    assert set(state["userAgents"]) == {QUARK_PC_UA}
    assert task.tempFolderFid == f"fid-{task.tempFolderName}"


async def test_grouped_save_matches_name_and_size_when_listing_is_reversed(
    quarkOrigin, startServer, downloadFolder,
):
    fileA = b"A" * 300
    fileC = b"C" * 180
    fileB = b"B" * 420
    quarkOrigin.shareLists = {
        "0": [
            {"fid": "dir-1", "file_name": "目录甲", "size": 0, "dir": True, "share_fid_token": "tok-dir"},
            shareFile("file-b", "b.txt", len(fileB), "tok-b"),
        ],
        "dir-1": [
            shareFile("file-a", "a.txt", len(fileA), "tok-a"),
            shareFile("file-c", "c.txt", len(fileC), "tok-c"),
        ],
    }
    quarkOrigin.omitSaveAsFor = {"dir-1"}
    quarkOrigin.fallbackEntries = {
        "file-a": {"fid": "saved-file-a", "file_name": "a.txt", "size": len(fileA), "dir": False},
        "file-c": {"fid": "saved-file-c", "file_name": "c.txt", "size": len(fileC), "dir": False},
        "file-b": {"fid": "saved-file-b", "file_name": "b.txt", "size": len(fileB), "dir": False},
    }
    root, _state = await serveBytes(startServer, {
        "saved-file-a": fileA,
        "saved-file-c": fileC,
        "saved-file-b": fileB,
    })
    quarkOrigin.downloadRoot = root
    task = await parseShare(quarkOrigin, "https://pan.quark.cn/s/plain001", downloadFolder)

    await runStep(task.steps[0])

    folder = downloadFolder / "分享标题"
    assert (folder / "目录甲" / "a.txt").read_bytes() == fileA
    assert (folder / "目录甲" / "c.txt").read_bytes() == fileC
    assert (folder / "b.txt").read_bytes() == fileB
    nestedSave = next(body for body in quarkOrigin.saveBodies if body["pdir_fid"] == "dir-1")
    assert nestedSave["fid_list"] == ["file-a", "file-c"]


async def test_expired_link_refreshes_and_keeps_breakpoint(quarkOrigin, startServer, downloadFolder):
    content = b"resume-body" * 80
    quarkOrigin.shareLists = {"0": [shareFile("file-b", "b.txt", len(content), "tok-b")]}
    root, state = await serveBytes(startServer, {"saved-file-b": content}, failUntil=1)
    quarkOrigin.downloadRoot = root
    task = await parseShare(quarkOrigin, "https://pan.quark.cn/s/plain001", downloadFolder)

    await runStep(task.steps[0])

    assert (downloadFolder / "b.txt").read_bytes() == content
    downloads = [call for call in quarkOrigin.calls if call["path"].endswith("/file/download")]
    assert len(downloads) == 2
    assert state["hits"] == 2
    assert not (downloadFolder / "b.txt.ghd").exists()


async def test_repeated_forbidden_stops_with_task_error(quarkOrigin, startServer, downloadFolder):
    content = b"never" * 100
    quarkOrigin.shareLists = {"0": [shareFile("file-b", "b.txt", len(content), "tok-b")]}
    root, _state = await serveBytes(startServer, {"saved-file-b": content}, failUntil=99)
    quarkOrigin.downloadRoot = root
    task = await parseShare(quarkOrigin, "https://pan.quark.cn/s/plain001", downloadFolder)

    with pytest.raises(TaskError, match="失效"):
        await runStep(task.steps[0])

    downloads = [call for call in quarkOrigin.calls if call["path"].endswith("/file/download")]
    assert len(downloads) == 3
    assert (downloadFolder / "b.txt.ghd").exists()
    assert COOKIE not in dumped(task)


async def test_cookie_stays_out_of_task_record(quarkOrigin, startServer, downloadFolder):
    content = b"cookie-safe" * 40
    quarkOrigin.shareLists = {"0": [shareFile("file-b", "b.txt", len(content), "tok-b")]}
    root, _state = await serveBytes(startServer, {"saved-file-b": content})
    quarkOrigin.downloadRoot = root
    task = await parseShare(quarkOrigin, "https://pan.quark.cn/s/plain001", downloadFolder)
    assert COOKIE not in dumped(task)

    await runStep(task.steps[0])

    assert COOKIE not in dumped(task)
    restored = Task.fromDict(task.toDict())
    assert isinstance(restored, QuarkTask)
    assert restored.status == TaskStatus.COMPLETED
    assert [(item.relativePath, item.size, item.fid) for item in restored.files] == [
        ("b.txt", len(content), "file-b"),
    ]
    assert (downloadFolder / "b.txt").read_bytes() == content
    assert restored.steps[0].status == TaskStatus.COMPLETED
    assert restored.steps[0].progress == 100


async def test_pause_strips_cookie_before_record(quarkOrigin, startServer, downloadFolder):
    content = b"pause-body" * 40
    quarkOrigin.shareLists = {"0": [shareFile("file-b", "b.txt", len(content), "tok-b")]}
    started = asyncio.Event()
    release = asyncio.Event()

    async def handler(request: web.Request) -> web.StreamResponse:
        started.set()
        await release.wait()
        return await buildRangeHandler(content)(request)

    served = await startServer(handler)
    quarkOrigin.downloadRoot = served.removesuffix("/file") + "/bytes"
    task = await parseShare(quarkOrigin, "https://pan.quark.cn/s/plain001", downloadFolder)
    async def waitForSpeedLimit() -> None:
        return None

    task.setStatus(TaskStatus.RUNNING)
    running = asyncio.create_task(task.run(lambda _speed: None, waitForSpeedLimit))
    await asyncio.wait_for(started.wait(), timeout=5)
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    release.set()

    assert task.status == TaskStatus.PAUSED
    assert COOKIE not in dumped(task)
    assert "cookie" not in {key.lower() for key in task.steps[0].headers}


async def test_drive_task_never_saves_or_deletes(quarkOrigin, startServer, downloadFolder):
    content = b"drive-file" * 30
    root, _state = await serveBytes(startServer, {"fid-1": content})
    quarkOrigin.downloadRoot = root
    client = bindClient(quarkOrigin)
    task = buildDriveTask(
        [DriveEntry(fid="fid-1", name="note.txt", size=len(content), isDir=False)],
        downloadFolder,
    )
    task.client = client

    await runStep(task.steps[0])

    assert (downloadFolder / "note.txt").read_bytes() == content
    assert task.sourceKind == "drive"
    assert not any(call["path"].endswith("/share/sharepage/save") for call in quarkOrigin.calls)
    assert not any(call["path"].endswith("/file/delete") for call in quarkOrigin.calls)
    assert task.tempFolderFid == ""


async def test_save_pending_failure_marks_task_failed(
    quarkOrigin, downloadFolder, engine, monkeypatch,
):
    quarkOrigin.shareLists = {"0": [shareFile("file-b", "b.txt", 20, "tok-b")]}
    task = await parseShare(quarkOrigin, "https://pan.quark.cn/s/plain001", downloadFolder)
    cfg.set(quarkConfig.cookie, "")
    observed: list[bool] = []
    savePending = task.savePending

    async def spy(client):
        observed.append(task.tempFolderName in QuarkTask.activeTempFolderNames)
        await savePending(client)

    monkeypatch.setattr(task, "savePending", spy)
    engine.taskService.add(task)
    await waitUntil(lambda: task.status == TaskStatus.FAILED)

    assert task.status == TaskStatus.FAILED
    assert task.status != TaskStatus.RUNNING
    assert task.lastError is not None
    assert "登录" in str(task.lastError)
    assert observed == [True]
    assert task.tempFolderName not in QuarkTask.activeTempFolderNames


async def test_drive_tree_downloads_nested_files_without_save_or_delete(
    quarkOrigin, startServer, downloadFolder,
):
    topBody = b"top-root" * 30
    nestedBody = b"nested-a" * 40
    deepBody = b"deep-b" * 50
    quarkOrigin.drive = {
        "0": [
            {"fid": "dir-docs", "file_name": "docs", "size": 0, "dir": True},
            {"fid": "fid-top", "file_name": "top.txt", "size": len(topBody), "dir": False},
        ],
        "dir-docs": [
            {"fid": "dir-sub", "file_name": "sub", "size": 0, "dir": True},
            {"fid": "fid-nested", "file_name": "a.txt", "size": len(nestedBody), "dir": False},
        ],
        "dir-sub": [
            {"fid": "fid-deep", "file_name": "b.txt", "size": len(deepBody), "dir": False},
        ],
    }
    root, _state = await serveBytes(startServer, {
        "fid-top": topBody,
        "fid-nested": nestedBody,
        "fid-deep": deepBody,
    })
    quarkOrigin.downloadRoot = root
    client = bindClient(quarkOrigin)
    selected = await client.fetchDriveFiles("0")
    tree = await client.fetchDriveTree(selected)
    task = buildDriveTask(tree, downloadFolder, name="网盘选择")
    task.client = client

    assert task.sourceKind == "drive"
    assert task.tempFolderFid == ""
    assert {relativePath for _entry, relativePath in tree} == {
        "top.txt", "docs/a.txt", "docs/sub/b.txt",
    }

    await runStep(task.steps[0])

    folder = downloadFolder / task.name
    assert (folder / "docs" / "a.txt").read_bytes() == nestedBody
    assert (folder / "docs" / "sub" / "b.txt").read_bytes() == deepBody
    assert (folder / "top.txt").read_bytes() == topBody
    assert not any(call["path"].endswith("/share/sharepage/save") for call in quarkOrigin.calls)
    assert not any(call["path"].endswith("/file/delete") for call in quarkOrigin.calls)


async def test_clean_temp_can_be_turned_off(quarkOrigin, startServer, downloadFolder):
    content = b"keep-temp" * 40
    quarkOrigin.shareLists = {"0": [shareFile("file-b", "b.txt", len(content), "tok-b")]}
    root, _state = await serveBytes(startServer, {"saved-file-b": content})
    quarkOrigin.downloadRoot = root
    cfg.set(quarkConfig.tempCleanMode, "keep")
    cfg.set(quarkConfig.tempRetentionHours, 0)
    task = await parseShare(quarkOrigin, "https://pan.quark.cn/s/plain001", downloadFolder)

    await runStep(task.steps[0])

    assert quarkOrigin.deleteBodies == []
    assert task.tempFolderFid == f"fid-{task.tempFolderName}"
    assert task.status == TaskStatus.COMPLETED


async def test_revive_resaves_the_newly_selected_file(quarkOrigin, startServer, downloadFolder):
    first = b"first" * 80
    second = b"second" * 70
    quarkOrigin.shareLists = {"0": [
        shareFile("file-b", "b.txt", len(first), "tok-b"),
        shareFile("file-a", "a.txt", len(second), "tok-a"),
    ]}
    root, _state = await serveBytes(startServer, {
        "saved-file-b": first,
        "saved-file-a": second,
    })
    quarkOrigin.downloadRoot = root
    cfg.set(quarkConfig.tempRetentionHours, 0)
    task = await parseShare(quarkOrigin, "https://pan.quark.cn/s/plain001", downloadFolder)
    task.setSelection([0])

    await runStep(task.steps[0])

    assert task.status == TaskStatus.COMPLETED
    assert quarkOrigin.deleteBodies
    assert task.tempFolderFid == ""
    folder = downloadFolder / "分享标题"
    assert (folder / "b.txt").read_bytes() == first
    assert not (folder / "a.txt").exists()

    quarkOrigin.deleteBodies.clear()
    quarkOrigin.saveBodies.clear()
    task.setSelection([0, 1])
    await runStep(task.steps[0])

    assert (folder / "a.txt").read_bytes() == second
    assert quarkOrigin.saveBodies[-1]["fid_list"] == ["file-a"]
    assert task.tempFolderFid == ""
    assert quarkOrigin.deleteBodies


async def test_run_asks_for_login_before_save(quarkOrigin, downloadFolder):
    quarkOrigin.shareLists = {"0": [shareFile("file-b", "b.txt", 20, "tok-b")]}
    task = await parseShare(quarkOrigin, "https://pan.quark.cn/s/plain001", downloadFolder)
    cfg.set(quarkConfig.cookie, "")

    with pytest.raises(TaskError, match="请先在设置中登录夸克账号"):
        await runStep(task.steps[0])

    assert not any(call["path"].endswith("/share/sharepage/save") for call in quarkOrigin.calls)


async def test_expired_stoken_is_refreshed_once(quarkOrigin, startServer, downloadFolder):
    content = b"token-refresh" * 20
    quarkOrigin.shareLists = {"0": [shareFile("file-b", "b.txt", len(content), "tok-b")]}
    quarkOrigin.failSaves = 1
    root, _state = await serveBytes(startServer, {"saved-file-b": content})
    quarkOrigin.downloadRoot = root
    task = await parseShare(quarkOrigin, "https://pan.quark.cn/s/plain001", downloadFolder)

    await runStep(task.steps[0])

    tokenCalls = [call for call in quarkOrigin.calls if call["path"].endswith("/share/sharepage/token")]
    assert len(tokenCalls) == 2
    assert len(quarkOrigin.saveBodies) == 1
    assert (downloadFolder / "b.txt").read_bytes() == content


async def test_refresh_link_uses_pc_user_agent_and_drive_query(quarkOrigin, downloadFolder):
    client = bindClient(quarkOrigin)
    task = buildDriveTask(
        [DriveEntry(fid="fid-1", name="note.txt", size=12, isDir=False)], downloadFolder,
    )
    task.client = client

    await task.steps[0].refreshLink()

    step = task.steps[0]
    assert step.userAgent == QUARK_PC_UA
    assert step.headers["cookie"] == task.client.currentCookie()
    download = next(call for call in quarkOrigin.calls if call["path"].endswith("/file/download"))
    assert download["userAgent"] == QUARK_PC_UA
    assert download["query"]["uc_param_str"] == ""
    assert COOKIE in download["cookie"]


async def test_run_without_client_creates_client_and_keeps_cookie_out_of_record(
    quarkOrigin, startServer, downloadFolder, monkeypatch,
):
    content = b"revived" * 30
    root, _state = await serveBytes(startServer, {"fid-1": content})
    quarkOrigin.downloadRoot = root
    cfg.set(quarkConfig.cookie, COOKIE)
    cfg.set(quarkConfig.subworkerCount, 1)
    monkeypatch.setattr("quark_pack.task.QuarkClient", lambda: buildQuarkClient(quarkOrigin))
    task = buildDriveTask(
        [DriveEntry(fid="fid-1", name="note.txt", size=len(content), isDir=False)],
        downloadFolder,
    )
    assert task.client is None

    await runStep(task.steps[0])

    assert isinstance(task.client, QuarkClient)
    assert (downloadFolder / "note.txt").read_bytes() == content
    assert COOKIE not in dumped(task)


async def test_qr_requests_do_not_send_saved_cookie(quarkOrigin):
    cfg.set(quarkConfig.cookie, COOKIE)
    client = QuarkClient(
        clientFactory=buildQuarkTestClient,
        readCookie=lambda: str(quarkConfig.cookie.value or ""),
        driveBase=quarkOrigin.driveBase,
        panBase=quarkOrigin.panBase,
        authBase=quarkOrigin.authBase,
    )
    token = await client.fetchQrToken()
    await client.pollQr(token)
    await client.exchangeQrTicket("fake-service-ticket")
    qrCalls = [
        call for call in quarkOrigin.calls
        if "Qrcode" in call["path"] or call["path"].endswith("/account/info")
    ]
    assert len(qrCalls) == 3
    assert all(call["cookie"] == "" for call in qrCalls)
    assert COOKIE not in json.dumps(qrCalls)


async def test_capacity_limit_skips_retry_and_cleans_empty_temp_folder(quarkOrigin, downloadFolder):
    quarkOrigin.shareLists = {"0": [shareFile("file-b", "b.txt", 256, "tok-b")]}
    quarkOrigin.saveError = (400, {"code": 32003, "message": "capacity limit[{0}]"})
    task = await parseShare(quarkOrigin, "https://pan.quark.cn/s/plain001", downloadFolder)

    with pytest.raises(TaskError, match="空间不足") as caught:
        await runStep(task.steps[0])

    assert "capacity limit" not in str(caught.value).lower()
    tokenCalls = [call for call in quarkOrigin.calls if call["path"].endswith("/share/sharepage/token")]
    saveCalls = [call for call in quarkOrigin.calls if call["path"].endswith("/share/sharepage/save")]
    assert len(tokenCalls) == 1
    assert len(saveCalls) == 1
    assert quarkOrigin.deleteBodies == [{
        "action_type": 2,
        "filelist": [f"fid-{task.tempFolderName}"],
        "exclude_fids": [],
    }]
    assert quarkOrigin.recycleRemoveBodies == [{
        "select_mode": 2,
        "record_list": [f"rec-fid-{task.tempFolderName}"],
    }]
    assert task.tempFolderFid == ""
    assert task.files[0].savedFid == ""


async def test_partial_multi_folder_capacity_failure_resumes_only_remaining(
    quarkOrigin, startServer, downloadFolder,
):
    nested = b"nested-a" * 30
    rootFile = b"root-b" * 40
    quarkOrigin.shareLists = {
        "0": [
            {"fid": "dir-1", "file_name": "目录甲", "size": 0, "dir": True, "share_fid_token": "tok-dir"},
            shareFile("file-b", "b.txt", len(rootFile), "tok-b"),
        ],
        "dir-1": [shareFile("file-a", "a.txt", len(nested), "tok-a")],
    }
    root, _state = await serveBytes(startServer, {
        "saved-file-a": nested,
        "saved-file-b": rootFile,
    })
    quarkOrigin.downloadRoot = root
    quarkOrigin.saveErrorByPdir = {"0": (400, {"code": 32003, "message": "capacity limit[{0}]"})}
    cfg.set(quarkConfig.tempRetentionHours, 0)
    task = await parseShare(quarkOrigin, "https://pan.quark.cn/s/plain001", downloadFolder)

    with pytest.raises(TaskError, match="空间不足"):
        await runStep(task.steps[0])

    assert [body["pdir_fid"] for body in quarkOrigin.saveBodies] == ["dir-1"]
    assert quarkOrigin.deleteBodies == []
    assert task.tempFolderFid == f"fid-{task.tempFolderName}"
    assert task.files[0].savedFid == "saved-file-a"
    assert task.files[1].savedFid == ""

    quarkOrigin.saveErrorByPdir.clear()
    quarkOrigin.saveBodies.clear()
    await runStep(task.steps[0])

    assert [body["pdir_fid"] for body in quarkOrigin.saveBodies] == ["0"]
    assert quarkOrigin.saveBodies[0]["fid_list"] == ["file-b"]
    folder = downloadFolder / "分享标题"
    assert (folder / "目录甲" / "a.txt").read_bytes() == nested
    assert (folder / "b.txt").read_bytes() == rootFile
    assert task.tempFolderFid == ""
    assert quarkOrigin.deleteBodies


async def test_single_top_folder_share_unwraps_double_folder_and_title(
    quarkOrigin, startServer, downloadFolder,
):
    bodyA = b"folder-a" * 30
    bodyB = b"folder-sub-b" * 25
    quarkOrigin.shareLists = {
        "0": [{"fid": "dir-root", "file_name": "豆区", "size": 0, "dir": True, "share_fid_token": "tok-root"}],
        "dir-root": [
            shareFile("file-a", "a.mp4", len(bodyA), "tok-a"),
            {"fid": "dir-sub", "file_name": "子目录", "size": 0, "dir": True, "share_fid_token": "tok-sub"},
        ],
        "dir-sub": [shareFile("file-b", "b.mp4", len(bodyB), "tok-b")],
    }
    root, _state = await serveBytes(startServer, {
        "saved-file-a": bodyA,
        "saved-file-b": bodyB,
    })
    quarkOrigin.downloadRoot = root
    task = await parseShare(quarkOrigin, "https://pan.quark.cn/s/plain001", downloadFolder)

    assert task.name == "豆区"
    assert [file.relativePath for file in task.files] == ["a.mp4", "子目录/b.mp4"]

    await runStep(task.steps[0])

    assert (downloadFolder / "豆区" / "a.mp4").read_bytes() == bodyA
    assert (downloadFolder / "豆区" / "子目录" / "b.mp4").read_bytes() == bodyB
    assert not (downloadFolder / "豆区" / "豆区").exists()
    assert not (downloadFolder / "分享标题").exists()


async def test_single_folder_single_file_share_unwraps_to_direct_file(
    quarkOrigin, startServer, downloadFolder,
):
    content = b"single-nested" * 30
    quarkOrigin.shareLists = {
        "0": [{"fid": "dir-root", "file_name": "豆区", "size": 0, "dir": True, "share_fid_token": "tok-root"}],
        "dir-root": [shareFile("file-a", "a.mp4", len(content), "tok-a")],
    }
    root, _state = await serveBytes(startServer, {"saved-file-a": content})
    quarkOrigin.downloadRoot = root
    task = await parseShare(quarkOrigin, "https://pan.quark.cn/s/plain001", downloadFolder)

    assert task.name == "a.mp4"
    assert [file.relativePath for file in task.files] == ["a.mp4"]
    assert task.isOutputFolder is False

    await runStep(task.steps[0])

    assert (downloadFolder / "a.mp4").read_bytes() == content
    assert not (downloadFolder / "豆区").exists()
    assert not (downloadFolder / "分享标题").exists()


async def test_compact_selection_for_multi_top_level_share(quarkOrigin, startServer, downloadFolder):
    bodyA = b"a" * 100
    bodyB = b"b" * 200
    bodyC = b"c" * 30
    bodyRoot = b"r" * 40
    quarkOrigin.shareLists = {
        "0": [
            {"fid": "dir-docs", "file_name": "docs", "size": 0, "dir": True, "share_fid_token": "tok-docs"},
            shareFile("file-root", "root.txt", len(bodyRoot), "tok-root"),
        ],
        "dir-docs": [
            shareFile("file-a", "a.mp4", len(bodyA), "tok-a"),
            {"fid": "dir-sub", "file_name": "sub", "size": 0, "dir": True, "share_fid_token": "tok-sub"},
        ],
        "dir-sub": [
            shareFile("file-b", "b.mp4", len(bodyB), "tok-b"),
            shareFile("file-c", "c.srt", len(bodyC), "tok-c"),
        ],
    }

    taskSingle = await parseShare(quarkOrigin, "https://pan.quark.cn/s/plain001", downloadFolder)
    taskSingle.setSelection([1])
    assert taskSingle.compactSelection() is True
    assert taskSingle.name == "b.mp4"
    assert [(f.index, f.relativePath) for f in taskSingle.files] == [(1, "b.mp4")]
    assert [step.fileIndex for step in taskSingle.steps] == [1]
    assert taskSingle.fileSize == len(bodyB)
    assert taskSingle.toFilePath(1) == downloadFolder / "b.mp4"

    taskFolder = await parseShare(quarkOrigin, "https://pan.quark.cn/s/plain001", downloadFolder)
    taskFolder.setSelection([0, 1, 2])
    assert taskFolder.compactSelection() is True
    assert taskFolder.name == "docs"
    assert [(f.index, f.relativePath) for f in taskFolder.files] == [
        (0, "a.mp4"), (1, "sub/b.mp4"), (2, "sub/c.srt"),
    ]
    assert [step.fileIndex for step in taskFolder.steps] == [0, 1, 2]
    assert taskFolder.fileSize == len(bodyA) + len(bodyB) + len(bodyC)
    assert taskFolder.toFilePath(1) == downloadFolder / "docs" / "sub" / "b.mp4"

    taskDeep = await parseShare(quarkOrigin, "https://pan.quark.cn/s/plain001", downloadFolder)
    taskDeep.setSelection([1, 2])
    assert taskDeep.compactSelection() is True
    assert taskDeep.name == "sub"
    assert [(f.index, f.relativePath) for f in taskDeep.files] == [(1, "b.mp4"), (2, "c.srt")]
    assert [step.fileIndex for step in taskDeep.steps] == [1, 2]
    assert taskDeep.fileSize == len(bodyB) + len(bodyC)
    assert taskDeep.toFilePath(2) == downloadFolder / "sub" / "c.srt"

    taskMixed = await parseShare(quarkOrigin, "https://pan.quark.cn/s/plain001", downloadFolder)
    taskMixed.setSelection([0, 3])
    assert taskMixed.compactSelection() is False
    assert taskMixed.name == "分享标题"
    assert [f.relativePath for f in taskMixed.files] == ["docs/a.mp4", "docs/sub/b.mp4", "docs/sub/c.srt", "root.txt"]
    assert [step.fileIndex for step in taskMixed.steps] == [0, 1, 2, 3]

    root, _state = await serveBytes(startServer, {"saved-file-b": bodyB})
    quarkOrigin.downloadRoot = root
    taskSingle.client = bindClient(quarkOrigin)
    await runStep(taskSingle.steps[0])
    assert (downloadFolder / "b.mp4").read_bytes() == bodyB


async def test_exact_8mib_chunk_queue_and_ghd_resume(quarkOrigin, startServer, downloadFolder):
    content = buildFileContent(CHUNK_SIZE * 2 + 256 * 1024)
    ranges: list[str] = []
    chunk0Done = asyncio.Event()
    gate = asyncio.Event()

    async def handler(request: web.Request) -> web.StreamResponse:
        rangeHeader = request.headers.get("Range", "")
        ranges.append(rangeHeader)
        if rangeHeader.startswith(f"bytes={CHUNK_SIZE}-"):
            chunk0Done.set()
            await gate.wait()
        return await buildRangeHandler(content)(request)

    served = await startServer(handler)
    quarkOrigin.downloadRoot = served.removesuffix("/file") + "/bytes"
    client = bindClient(quarkOrigin)
    cfg.set(quarkConfig.subworkerCount, 1)
    task = buildDriveTask(
        [DriveEntry(fid="fid-big", name="big.bin", size=len(content), isDir=False)],
        downloadFolder,
    )
    task.client = client
    task.setStatus(TaskStatus.RUNNING)

    running = asyncio.create_task(task.run(lambda _s: None, lambda: asyncio.sleep(0)))
    await asyncio.wait_for(chunk0Done.wait(), timeout=5)
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    gate.set()

    assert ranges[:2] == [f"bytes=0-{CHUNK_SIZE - 1}", f"bytes={CHUNK_SIZE}-{CHUNK_SIZE * 2 - 1}"]
    recordPath = downloadFolder / "big.bin.ghd"
    assert recordPath.exists()
    raw = recordPath.read_bytes()
    records = [unpack("<QQQ", raw[i:i + 24]) for i in range(0, len(raw), 24)]
    assert records == [(0, CHUNK_SIZE, len(content) - 1)]

    ranges.clear()
    await runStep(task.steps[0])

    assert ranges == [
        f"bytes={CHUNK_SIZE}-{CHUNK_SIZE * 2 - 1}",
        f"bytes={CHUNK_SIZE * 2}-{len(content) - 1}",
    ]
    assert (downloadFolder / "big.bin").read_bytes() == content
    assert not recordPath.exists()


async def test_multi_file_concurrent_prefetch_and_shared_budget(quarkOrigin, startServer, downloadFolder):
    size = CHUNK_SIZE + 1024
    bodies = {f"fid-{i}": buildFileContent(size) for i in range(4)}
    active = 0
    maxActive = 0
    activeFids: set[str] = set()
    maxActiveFids = 0

    async def handler(request: web.Request) -> web.StreamResponse:
        nonlocal active, maxActive, maxActiveFids
        fid = request.path.rstrip("/").rsplit("/", 1)[-1]
        active += 1
        activeFids.add(fid)
        maxActive = max(maxActive, active)
        maxActiveFids = max(maxActiveFids, len(activeFids))
        try:
            await asyncio.sleep(0.03)
            return await buildRangeHandler(bodies[fid])(request)
        finally:
            active -= 1
            activeFids.discard(fid)

    served = await startServer(handler)
    quarkOrigin.downloadRoot = served.removesuffix("/file") + "/bytes"
    client = bindClient(quarkOrigin)
    cfg.set(quarkConfig.subworkerCount, 4)
    cfg.set(quarkConfig.concurrentFiles, 3)

    task = buildDriveTask(
        [DriveEntry(fid=f"fid-{i}", name=f"f{i}.bin", size=size, isDir=False) for i in range(4)],
        downloadFolder,
        name="batch",
    )
    task.client = client

    await runStep(task.steps[0])

    downloadCalls = [c for c in quarkOrigin.calls if c["path"].endswith("/file/download")]
    assert len(downloadCalls) == 1
    assert downloadCalls[0]["body"]["fids"] == ["fid-0", "fid-1", "fid-2", "fid-3"]
    assert maxActive <= 4
    assert maxActiveFids >= 2
    for i in range(4):
        assert (downloadFolder / "batch" / f"f{i}.bin").read_bytes() == bodies[f"fid-{i}"]


async def test_concurrent_workers_share_single_refresh_on_403(quarkOrigin, startServer, downloadFolder):
    content = buildFileContent(CHUNK_SIZE + 1024)
    firstWave = 0
    bothHit = asyncio.Event()

    async def handler(request: web.Request) -> web.StreamResponse:
        nonlocal firstWave
        if request.query.get("ver", "1") == "1":
            firstWave += 1
            if firstWave == 2:
                bothHit.set()
            await asyncio.wait_for(bothHit.wait(), timeout=5)
            return web.Response(status=403)
        return await buildRangeHandler(content)(request)

    served = await startServer(handler)
    urlBase = served.removesuffix("/file") + "/bytes"
    version = {"n": 0}
    client = bindClient(quarkOrigin)
    cfg.set(quarkConfig.subworkerCount, 2)

    originalFetch = client.fetchDownloadUrls

    async def versionedFetch(fids: list[str]):
        version["n"] += 1
        links = await originalFetch(fids)
        return {
            fid: type(link)(fid=link.fid, url=f"{urlBase}/{fid}?ver={version['n']}")
            for fid, link in links.items()
        }

    client.fetchDownloadUrls = versionedFetch  # type: ignore[method-assign]
    task = buildDriveTask(
        [DriveEntry(fid="fid-1", name="shared.bin", size=len(content), isDir=False)],
        downloadFolder,
    )
    task.client = client

    await runStep(task.steps[0])

    assert version["n"] == 2
    assert (downloadFolder / "shared.bin").read_bytes() == content


async def test_zero_byte_and_http_200_fallback(quarkOrigin, startServer, downloadFolder):
    body = b"no-range-payload" * 30

    async def handler(_request: web.Request) -> web.Response:
        return web.Response(
            status=200,
            body=body,
            headers={"Content-Length": str(len(body))},
        )

    served = await startServer(handler)
    quarkOrigin.downloadRoot = served.removesuffix("/file") + "/bytes"
    client = bindClient(quarkOrigin)
    cfg.set(quarkConfig.subworkerCount, 2)

    task = buildDriveTask(
        [
            DriveEntry(fid="fid-empty", name="empty.txt", size=0, isDir=False),
            DriveEntry(fid="fid-full", name="full.bin", size=len(body), isDir=False),
        ],
        downloadFolder,
        name="misc",
    )
    task.client = client

    await runStep(task.steps[0])

    assert (downloadFolder / "misc" / "empty.txt").read_bytes() == b""
    assert (downloadFolder / "misc" / "full.bin").read_bytes() == body
    assert task.status == TaskStatus.COMPLETED


async def test_clean_temp_recycle_mode_keeps_recycle_entry(quarkOrigin, startServer, downloadFolder):
    content = b"recycle-body" * 20
    quarkOrigin.shareLists = {"0": [shareFile("file-b", "b.txt", len(content), "tok-b")]}
    root, _state = await serveBytes(startServer, {"saved-file-b": content})
    quarkOrigin.downloadRoot = root
    cfg.set(quarkConfig.tempCleanMode, "recycle")
    cfg.set(quarkConfig.tempRetentionHours, 0)
    task = await parseShare(quarkOrigin, "https://pan.quark.cn/s/plain001", downloadFolder)

    await runStep(task.steps[0])

    assert quarkOrigin.deleteBodies == [{
        "action_type": 2,
        "filelist": [f"fid-{task.tempFolderName}"],
        "exclude_fids": [],
    }]
    assert quarkOrigin.recycleRemoveBodies == []
    assert task.tempFolderFid == ""


async def test_retention_window_reuses_same_share_without_resave(quarkOrigin, startServer, downloadFolder):
    first = b"first-part" * 40
    second = b"second-part" * 35
    quarkOrigin.shareLists = {"0": [
        shareFile("file-b", "b.txt", len(first), "tok-b"),
        shareFile("file-a", "a.txt", len(second), "tok-a"),
    ]}
    quarkOrigin.fallbackEntries = {
        "file-b": {"fid": "saved-file-b", "file_name": "b.txt", "size": len(first), "dir": False},
        "file-a": {"fid": "saved-file-a", "file_name": "a.txt", "size": len(second), "dir": False},
    }
    root, _state = await serveBytes(startServer, {
        "saved-file-b": first,
        "saved-file-a": second,
    })
    quarkOrigin.downloadRoot = root
    cfg.set(quarkConfig.tempCleanMode, "purge")
    cfg.set(quarkConfig.tempRetentionHours, 24)

    task1 = await parseShare(quarkOrigin, "https://pan.quark.cn/s/plain001", downloadFolder)
    task1.setSelection([0])
    await runStep(task1.steps[0])

    assert task1.status == TaskStatus.COMPLETED
    assert quarkOrigin.deleteBodies == []
    assert task1.tempFolderFid == "fid-s_plain001"

    # 二次勾选补下：b.txt 直接复用，只转存 a.txt
    quarkOrigin.saveBodies.clear()
    task2 = await parseShare(quarkOrigin, "https://pan.quark.cn/s/plain001", downloadFolder / "second")
    await runStep(task2.steps[0])
    assert [fid for body in quarkOrigin.saveBodies for fid in body["fid_list"]] == ["file-a"]
    assert (downloadFolder / "second" / "分享标题" / "b.txt").read_bytes() == first
    assert (downloadFolder / "second" / "分享标题" / "a.txt").read_bytes() == second

    # 窗口期内全量重下：0 次转存
    quarkOrigin.saveBodies.clear()
    task3 = await parseShare(quarkOrigin, "https://pan.quark.cn/s/plain001", downloadFolder / "third")
    await runStep(task3.steps[0])
    assert quarkOrigin.saveBodies == []
    assert (downloadFolder / "third" / "分享标题" / "b.txt").read_bytes() == first
    assert (downloadFolder / "third" / "分享标题" / "a.txt").read_bytes() == second


async def test_clean_expired_temp_folders_respects_age_and_active_refs(quarkOrigin):
    now = 1_700_100_000.0
    quarkOrigin.drive["0"] = [{"fid": "tmp-root", "file_name": "_ghd_tmp", "size": 0, "dir": True}]
    quarkOrigin.drive["tmp-root"] = [
        {"fid": "exp-idle", "file_name": "s_expired1", "size": 0, "dir": True, "updated_at": int(now - 25 * 3600)},
        {"fid": "exp-active", "file_name": "s_active01", "size": 0, "dir": True, "updated_at": int(now - 30 * 3600)},
        {"fid": "fresh-idle", "file_name": "s_fresh001", "size": 0, "dir": True, "updated_at": int(now - 2 * 3600)},
        {"fid": "no-ts", "file_name": "s_nots0001", "size": 0, "dir": True},
    ]
    client = bindClient(quarkOrigin)

    QuarkTask.acquireTempFolder("s_active01")
    try:
        assert await cleanExpiredTempFolders(client, mode="keep", retentionHours=24, now=now) == []
        assert await cleanExpiredTempFolders(client, mode="purge", retentionHours=0, now=now) == []
        cleaned = await cleanExpiredTempFolders(client, mode="purge", retentionHours=24, now=now)
    finally:
        QuarkTask.releaseTempFolder("s_active01")

    assert cleaned == ["exp-idle"]
    assert quarkOrigin.deleteBodies == [{"action_type": 2, "filelist": ["exp-idle"], "exclude_fids": []}]
    assert quarkOrigin.recycleRemoveBodies == [{"select_mode": 2, "record_list": ["rec-exp-idle"]}]


async def test_concurrent_reference_counting_protects_shared_temp_folder(quarkOrigin, downloadFolder):
    client = bindClient(quarkOrigin)
    cfg.set(quarkConfig.tempCleanMode, "purge")
    cfg.set(quarkConfig.tempRetentionHours, 0)
    task1 = QuarkTask(
        name="t1", url="https://pan.quark.cn/s/plain001", outputFolder=downloadFolder,
        pwdId="plain001", tempFolderFid="fid-s_plain001",
    )
    task2 = QuarkTask(
        name="t2", url="https://pan.quark.cn/s/plain001", outputFolder=downloadFolder,
        pwdId="plain001", tempFolderFid="fid-s_plain001",
    )
    task1.setStatus(TaskStatus.COMPLETED)
    task2.setStatus(TaskStatus.COMPLETED)

    QuarkTask.acquireTempFolder(task1.tempFolderName)
    QuarkTask.acquireTempFolder(task2.tempFolderName)
    try:
        await task1.cleanTemp(client)
        assert quarkOrigin.deleteBodies == []
        assert task1.tempFolderFid == "fid-s_plain001"
    finally:
        QuarkTask.releaseTempFolder(task1.tempFolderName)

    try:
        await task2.cleanTemp(client)
        assert quarkOrigin.deleteBodies == [{"action_type": 2, "filelist": ["fid-s_plain001"], "exclude_fids": []}]
        assert task2.tempFolderFid == ""
    finally:
        QuarkTask.releaseTempFolder(task2.tempFolderName)
