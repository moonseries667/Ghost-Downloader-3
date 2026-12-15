from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import re
import threading

import pytest

from app.config.cfg import cfg
from app.models.task import Task, TaskError, TaskStatus, TaskStep
from tests.conftest import FakeSeedingTask, FakeStep
from tests.helpers import waitUntil


def buildTask(outcome: str = "hang", name: str = "a.zip", *, isPausable: bool = True) -> Task:
    return Task(
        name=name,
        url=f"http://test/{name}",
        packId="test",
        steps=[FakeStep(stepIndex=0, outcome=outcome, isPausable=isPausable)],
    )


@dataclass(kw_only=True, eq=False)
class GroupedTask(Task):
    group: str = ""
    limit: int = 0

    @property
    def concurrencyGroup(self) -> str:
        return self.group

    @property
    def concurrencyLimit(self) -> int:
        return self.limit


def buildGroupedTask(group: str, limit: int, outcome: str = "hang", *, isPausable: bool = True) -> GroupedTask:
    return GroupedTask(
        name="a.zip",
        url="http://test/a.zip",
        packId="test",
        steps=[FakeStep(stepIndex=0, outcome=outcome, isPausable=isPausable)],
        group=group,
        limit=limit,
    )




async def test_add_without_start_is_paused(engine):
    task = buildTask("complete")

    engine.taskService.add(task, autoStart=False)

    assert task.status == TaskStatus.PAUSED
    assert engine.taskService.waitingOrder() == []
    engine.taskService.start(task)
    await waitUntil(lambda: task.status == TaskStatus.COMPLETED)


def test_add_same_task_twice_keeps_one(engine):
    added = []
    engine.taskService.taskAdded.connect(added.append)
    task = buildTask()

    engine.taskService.add(task, autoStart=False)
    engine.taskService.add(task, autoStart=False)

    assert added == [task]
    assert engine.taskService.tasks == [task]


def test_add_into_blocked_folder_fails_with_reason(engine, blockedFolder):
    task = buildTask()
    task.setOptions({"outputFolder": blockedFolder})

    with pytest.raises(TaskError, match=re.escape(str(blockedFolder))):
        engine.taskService.add(task)

    assert engine.taskService.tasks == []


async def test_start_all_skips_finished_tasks(engine):
    paused, waiting, failed, finished = (buildTask(), buildTask(), buildTask("fail"), buildTask("complete"))
    engine.taskService.add(paused)
    engine.taskService.pause(paused)
    engine.taskService.add(waiting, autoStart=False)
    engine.taskService.add(failed)
    engine.taskService.add(finished)
    await waitUntil(lambda: failed.status == TaskStatus.FAILED)
    await waitUntil(lambda: finished.status == TaskStatus.COMPLETED)
    failed.steps[0].outcome = "hang"

    engine.taskService.startAll()

    await waitUntil(lambda: engine.taskService.runningCount() == 3)
    assert finished.status == TaskStatus.COMPLETED


async def test_start_runs_at_most_set_number(engine):
    cfg.set(cfg.maxTaskNum, 2)
    tasks = [buildTask() for _ in range(3)]

    for task in tasks:
        engine.taskService.add(task)

    await waitUntil(lambda: [task.status for task in tasks] ==
                    [TaskStatus.RUNNING, TaskStatus.RUNNING, TaskStatus.WAITING])


async def test_run_next_waiting_after_one_finishes(engine):
    cfg.set(cfg.maxTaskNum, 1)
    first, second = buildTask("complete"), buildTask()

    engine.taskService.add(first)
    engine.taskService.add(second)

    await waitUntil(lambda: second.status == TaskStatus.RUNNING)
    assert first.status == TaskStatus.COMPLETED


async def test_run_announces_all_finished(engine):
    announced = []
    engine.taskService.tasksAllCompleted.connect(lambda: announced.append(True))
    tasks = [buildTask("complete") for _ in range(2)]

    for task in tasks:
        engine.taskService.add(task)

    await waitUntil(lambda: announced == [True])
    assert [task.status for task in tasks] == [TaskStatus.COMPLETED, TaskStatus.COMPLETED]


async def test_move_to_front_runs_next(engine):
    cfg.set(cfg.maxTaskNum, 1)
    running, second, third = buildTask(), buildTask(), buildTask()
    for task in (running, second, third):
        engine.taskService.add(task)
    await waitUntil(lambda: running.status == TaskStatus.RUNNING)

    engine.taskService.moveToFront([third.taskId])
    engine.taskService.pause(running)

    await waitUntil(lambda: third.status == TaskStatus.RUNNING)
    assert second.status == TaskStatus.WAITING


async def test_move_running_to_front_changes_nothing(engine):
    changed = []
    engine.taskService.queueChanged.connect(lambda: changed.append(True))
    tasks = [buildTask(), buildTask()]
    for task in tasks:
        engine.taskService.add(task)
    await waitUntil(lambda: engine.taskService.runningCount() == 2)

    engine.taskService.moveToFront([task.taskId for task in tasks])

    assert changed == []


async def test_start_paused_and_waiting_move_to_front_with_waiting_signal(engine):
    cfg.set(cfg.maxTaskNum, 1)
    running, queued, paused = buildTask(), buildTask(), buildTask()
    waitingEvents = []
    queueEvents = []
    engine.taskService.taskWaiting.connect(waitingEvents.append)
    engine.taskService.queueChanged.connect(lambda: queueEvents.append(True))

    engine.taskService.add(running)
    await waitUntil(lambda: running.status == TaskStatus.RUNNING)
    engine.taskService.add(queued)
    engine.taskService.add(paused, autoStart=False)

    assert queued.status == TaskStatus.WAITING
    assert waitingEvents == [queued]
    assert len(queueEvents) == 1

    engine.taskService.start(paused)
    assert paused.status == TaskStatus.WAITING
    assert engine.taskService.waitingOrder() == [paused.taskId, queued.taskId]
    assert waitingEvents == [queued, paused]
    assert len(queueEvents) == 2

    engine.taskService.start(queued)
    assert engine.taskService.waitingOrder() == [queued.taskId, paused.taskId]
    assert waitingEvents == [queued, paused, queued]
    assert len(queueEvents) == 3


async def test_start_now_preempts_last_pausable_task_and_requeues_victim(engine):
    cfg.set(cfg.maxTaskNum, 2)
    first, second, target, older = buildTask(), buildTask(), buildTask(), buildTask()
    waitingEvents = []
    engine.taskService.taskWaiting.connect(waitingEvents.append)

    engine.taskService.add(first)
    engine.taskService.add(second)
    await waitUntil(lambda: engine.taskService.runningCount() == 2)
    engine.taskService.add(older)
    engine.taskService.add(target, autoStart=False)

    engine.taskService.startNow(target)

    await waitUntil(lambda: target.status == TaskStatus.RUNNING)
    assert first.status == TaskStatus.RUNNING
    assert second.status == TaskStatus.WAITING
    assert engine.taskService.waitingOrder() == [second.taskId, older.taskId]
    assert second in waitingEvents


async def test_start_now_preempts_same_group_and_degrades_when_unpausable(engine):
    cfg.set(cfg.maxTaskNum, 4)
    g1Running = buildGroupedTask("tg", 1)
    otherRunning = buildTask()
    g1Target = buildGroupedTask("tg", 1)

    engine.taskService.add(g1Running)
    engine.taskService.add(otherRunning)
    await waitUntil(lambda: engine.taskService.runningCount() == 2)
    engine.taskService.add(g1Target, autoStart=False)

    engine.taskService.startNow(g1Target)

    await waitUntil(lambda: g1Target.status == TaskStatus.RUNNING)
    assert otherRunning.status == TaskStatus.RUNNING
    assert g1Running.status == TaskStatus.WAITING
    assert engine.taskService.waitingOrder() == [g1Running.taskId]

    unpausableGroup = buildGroupedTask("locked", 1, isPausable=False)
    blockedTarget = buildGroupedTask("locked", 1)
    engine.taskService.add(unpausableGroup)
    await waitUntil(lambda: unpausableGroup.status == TaskStatus.RUNNING)
    engine.taskService.add(blockedTarget, autoStart=False)

    engine.taskService.startNow(blockedTarget)

    assert unpausableGroup.status == TaskStatus.RUNNING
    assert blockedTarget.status == TaskStatus.WAITING
    assert engine.taskService.waitingOrder()[0] == blockedTarget.taskId


async def test_group_limit_does_not_block_other_groups_in_queue(engine):
    cfg.set(cfg.maxTaskNum, 3)
    tg1 = buildGroupedTask("tg", 1)
    tg2 = buildGroupedTask("tg", 1)
    httpTask = buildTask()

    engine.taskService.add(tg1)
    await waitUntil(lambda: tg1.status == TaskStatus.RUNNING)
    engine.taskService.add(tg2)
    engine.taskService.add(httpTask)

    await waitUntil(lambda: httpTask.status == TaskStatus.RUNNING)
    assert tg1.status == TaskStatus.RUNNING
    assert tg2.status == TaskStatus.WAITING
    assert engine.taskService.waitingOrder() == [tg2.taskId]


async def test_rebalance_enforces_global_and_group_limits(engine):
    cfg.set(cfg.maxTaskNum, 3)
    unpausable = buildTask(isPausable=False)
    tg1 = buildGroupedTask("tg", 2)
    tg2 = buildGroupedTask("tg", 2)
    waitingOther = buildTask()

    engine.taskService.add(unpausable)
    engine.taskService.add(tg1)
    engine.taskService.add(tg2)
    await waitUntil(lambda: engine.taskService.runningCount() == 3)
    engine.taskService.add(waitingOther)

    tg1.limit = 1
    tg2.limit = 1
    engine.taskService.rebalance()

    await waitUntil(lambda: waitingOther.status == TaskStatus.RUNNING)
    assert unpausable.status == TaskStatus.RUNNING
    assert tg1.status == TaskStatus.RUNNING
    assert tg2.status == TaskStatus.WAITING
    assert engine.taskService.waitingOrder() == [tg2.taskId]

    cfg.set(cfg.maxTaskNum, 2)
    await waitUntil(lambda: waitingOther.status == TaskStatus.WAITING)
    assert unpausable.status == TaskStatus.RUNNING
    assert tg1.status == TaskStatus.RUNNING
    assert engine.taskService.waitingOrder() == [waitingOther.taskId, tg2.taskId]


@dataclass(kw_only=True)
class SlowCancelStep(TaskStep):
    isStarted: threading.Event = field(default_factory=threading.Event, init=False, repr=False)
    cleanupGate: asyncio.Event = field(default_factory=asyncio.Event, init=False, repr=False)
    isCleanedUp: bool = False

    async def run(self, reportSpeed, waitForSpeedLimit):
        self.isStarted.set()
        try:
            await asyncio.Event().wait()
        finally:
            await self.cleanupGate.wait()
            self.isCleanedUp = True


async def test_cancelling_window_respects_global_and_group_limits(engine):
    cfg.set(cfg.maxTaskNum, 1)
    firstStep = SlowCancelStep(stepIndex=0)
    first = Task(name="first.zip", url="http://test/first.zip", packId="test", steps=[firstStep])
    second = buildTask(name="second.zip")

    engine.taskService.add(first)
    await waitUntil(firstStep.isStarted.is_set)
    engine.taskService.add(second)

    engine.taskService.pause(first)
    await asyncio.sleep(0.05)

    assert not firstStep.isCleanedUp
    assert second.status == TaskStatus.WAITING
    assert engine.taskService.runningCount() == 0

    engine.coroutineRunner._loop.call_soon_threadsafe(firstStep.cleanupGate.set)
    await waitUntil(lambda: second.status == TaskStatus.RUNNING)
    assert firstStep.isCleanedUp
    assert engine.taskService.runningCount() == 1

    engine.taskService.pause(second)
    await waitUntil(lambda: engine.taskService.runningCount() == 0)

    cfg.set(cfg.maxTaskNum, 3)
    tg1Step = SlowCancelStep(stepIndex=0)
    tg1 = GroupedTask(name="tg1.zip", url="http://test/tg1.zip", packId="test",
                      steps=[tg1Step], group="tg", limit=1)
    tg2 = buildGroupedTask("tg", 1)
    other = buildTask(name="other.zip")

    engine.taskService.add(tg1)
    await waitUntil(tg1Step.isStarted.is_set)
    engine.taskService.add(tg2)

    engine.taskService.startNow(tg2)
    engine.taskService.add(other)
    await waitUntil(lambda: other.status == TaskStatus.RUNNING)

    assert not tg1Step.isCleanedUp
    assert tg2.status == TaskStatus.WAITING

    engine.coroutineRunner._loop.call_soon_threadsafe(tg1Step.cleanupGate.set)
    await waitUntil(lambda: tg2.status == TaskStatus.RUNNING)
    assert tg1Step.isCleanedUp
    assert tg1.status == TaskStatus.WAITING


async def test_pause_and_delete_last_running_announces_not_running(engine):
    states = []
    engine.taskService.runningChanged.connect(states.append)
    task = buildTask()

    engine.taskService.add(task)
    await waitUntil(lambda: task.status == TaskStatus.RUNNING)
    engine.taskService.pause(task)
    engine.taskService.start(task)
    await waitUntil(lambda: task.status == TaskStatus.RUNNING)
    engine.taskService.delete(task, shouldDeleteFiles=False)

    assert states == [True, False, True, False]


async def test_pause_with_waiting_task_keeps_running(engine):
    cfg.set(cfg.maxTaskNum, 1)
    states = []
    engine.taskService.runningChanged.connect(states.append)
    first, second = buildTask(), buildTask()
    engine.taskService.add(first)
    engine.taskService.add(second)
    await waitUntil(lambda: first.status == TaskStatus.RUNNING)

    engine.taskService.pause(first)

    await waitUntil(lambda: second.status == TaskStatus.RUNNING)
    assert states and all(states)


@pytest.mark.parametrize("outcome", ["complete", "fail"])
async def test_run_announces_not_running_before_all_completed(engine, outcome):
    events = []
    engine.taskService.runningChanged.connect(lambda isRunning: events.append(("running", isRunning)))
    engine.taskService.tasksAllCompleted.connect(lambda: events.append(("allCompleted",)))

    engine.taskService.add(buildTask(outcome))

    await waitUntil(lambda: ("allCompleted",) in events)
    assert events == [("running", True), ("running", False), ("allCompleted",)]


async def test_seeding_does_not_announce_running(engine):
    states = []
    engine.taskService.runningChanged.connect(states.append)
    task = FakeSeedingTask(name="seed.zip", url="http://test/seed.zip", packId="test",
                           steps=[FakeStep(stepIndex=0, outcome="complete")])

    engine.taskService.add(task)
    await waitUntil(lambda: task.isSeeding)
    engine.taskService.stopSeeding(task)
    engine.taskService.startSeeding(task)
    await waitUntil(lambda: task.isSeeding)

    assert states == [True, False]
