import os
import random

import pytest
from pydantic import BaseModel

from machinable import Execution, Interface, Scope, errors, get


def test_pending_executables(tmp_storage):
    class T(Interface):
        pass

    computed = get(T)
    computed.launch()
    fresh = get(T, {"x": 1})

    execution = Execution().add([computed, fresh])
    assert len(execution.interfaces) == 2
    pending = execution.pending_executables
    assert len(pending) == 1
    assert pending.first() is fresh


def test_interface_can_veto_meta_data(tmp_storage):
    class Quiet(Interface):
        def on_write_meta_data(self):
            return False  # e.g. a non-controller MPI rank

    quiet = get(Quiet)
    quiet.launch()
    # the run happened, but no status markers or cache flag were written
    assert not quiet.cached()
    assert not quiet.execution.is_started()


def test_execution(tmp_storage):
    # no-predicate by default
    e1 = get("machinable.execution", {"a": 1}).materialize()
    e2 = get("machinable.execution", {"a": 1}).materialize()
    assert e1 == e2
    e3 = get("machinable.execution", {"a": 2}).materialize()
    assert e1 != e3

    execution = Execution()
    assert Execution.from_model(execution.__model__).timestamp == execution.timestamp

    e = Execution()
    assert str(e) == "machinable.execution [unmaterialized]"
    assert repr(e) == "machinable.execution [unmaterialized]"

    execution = Execution().add(Interface())
    assert len(execution.interfaces) == 1
    assert execution.timestamp is None

    # add
    component = Interface({"slot": "a"})
    execution = Execution().add(component)
    assert len(execution.interfaces) == 1
    execution.dispatch()

    restored = Execution.find_by_id(execution.uuid)
    with pytest.raises(errors.MachinableError):
        restored.add(Interface())

    # host info
    run = component.execution
    assert run.host_info["python_version"].startswith("3")

    # output
    c = Interface({"slot": "b"}).materialize()
    Execution().add(c).dispatch()
    run = c.execution
    assert run.output() is None
    run.save_file("output.log", "test")
    assert run.output() == "test"

    assert run.output(incremental=True) == "test"
    run.save_file("output.log", "testt")
    assert run.output(incremental=True) == "t"
    assert run.output(incremental=True) == ""
    run.save_file("output.log", "testt more")
    assert run.output(incremental=True) == " more"

    # status (separate run-record; dispatch above already wrote finished_at)
    run = Execution().materialize()
    run.update_status("started")
    assert run.is_started()
    run.update_status("heartbeat")
    assert run.is_active()
    run.update_status("finished")
    assert run.is_finished()
    assert not run.is_incomplete()


def test_execution_dispatch(tmp_storage):
    class T(Execution):
        class Config(BaseModel):
            a: int = 1
            mode: str = "before"

        def on_before_dispatch(self):
            if self.config.mode == "before":
                raise ValueError("Prevent execution")

        def __call__(self):
            if self.config.mode == "runtime":
                raise RuntimeError("Should not execute")

    with pytest.raises(errors.ExecutionFailed):
        T().launch()

    with pytest.raises(errors.ExecutionFailed):
        T({"mode": "runtime"}).launch()

        # prevent commit for configuration errors
        valid = T()
        invalid = T({"a": []})
        execution = Execution().add([valid, invalid])
        with pytest.raises(errors.ConfigurationError):
            execution.dispatch()
        assert not valid.is_mounted()
        assert not invalid.is_mounted()


def test_execution_deferral(tmp_storage):
    with Execution().deferred() as execution:
        component = Execution.make("dummy").launch()

    assert not component.cached()
    assert not execution.is_started()
    execution.dispatch()
    assert component.execution.is_finished()
    assert component.cached()

    component = Execution.make("dummy")
    assert not component.cached()
    with Execution().deferred() as execution:
        execution.deferred(False)
        component.launch()
    assert component.cached()


def test_execution_context(tmp_storage):
    with Execution() as execution:
        e1 = Execution.make("dummy")
        e1.launch()
        assert e1.execution == execution
        assert not e1.execution.is_started()
        e2 = Execution.make("dummy", {"a": 2})
        e2.launch()
        assert len(execution.interfaces) == 2
        assert e2.execution == execution
        assert not e2.execution.is_started()
    assert e1.execution.is_finished()
    assert e2.execution.is_finished()

    with Execution() as execution:
        e1 = Execution.make("dummy")
        e1.launch()
        e2 = Execution.make("dummy", {"a": 3})
        e2.launch()
        assert e1.execution == execution
        assert e2.execution == execution
        assert not e1.execution.is_started()
        assert not e2.execution.is_started()
    assert e1.execution.is_finished()
    assert e2.execution.is_finished()


def test_execution_resources(tmp_storage):
    component = Interface()
    execution = Execution()
    assert execution.computed_resources(component) == {}

    class T(Execution):
        def on_compute_default_resources(self, _):
            return {"1": 2}

    execution = T()
    assert execution.computed_resources(component) == {"1": 2}
    execution = T(resources={"test": "me"})
    assert execution.__model__.resources["test"] == "me"
    assert execution.computed_resources(component) == {"1": 2, "test": "me"}
    execution = T(resources={"3": 4})
    assert execution.computed_resources(component) == {"1": 2, "3": 4}
    execution = T(resources={"3": 4, "_inherit_defaults": False})
    assert execution.computed_resources(component) == {"3": 4}
    execution = T(resources={"3": 4, "#1": None})
    assert execution.computed_resources(component) == {"3": 4}

    with Execution(resources={"test": 1, "a": True}) as execution:
        component = Execution.make("dummy", {"a": 1})
        component.cached(False)
        component.launch()
    assert component.execution.computed_resources()["test"] == 1

    with Execution(resources={"a": 3}) as execution:
        component.launch()
        assert component.execution.computed_resources()["a"] is True

        e2 = Execution.make("dummy", {"a": 2})
        e2.launch()
    assert e2.execution.computed_resources()["a"] == 3


def test_computed_resources_not_shared_across_interfaces(tmp_storage):
    class T(Execution):
        def on_compute_default_resources(self, interface):
            return {"who": interface.id}

    a = Interface.make("dummy", {"a": 1}).materialize()
    b = Interface.make("dummy", {"a": 2}).materialize()
    assert a.id != b.id

    runner = T()
    assert runner.computed_resources(a) == {"who": a.id}
    assert runner.computed_resources(b) == {"who": b.id}

    runner = T().materialize()
    assert runner.computed_resources(a) == {"who": a.id}
    assert runner.computed_resources(b) == {"who": b.id}


def test_interrupted_execution(tmp_storage):
    component = Execution.make("interface.interrupted_lifecycle")
    try:
        component.launch()
    except errors.ExecutionFailed:
        pass

    assert component.execution.is_started()
    assert not component.execution.is_finished()

    try:
        component.launch()
    except errors.ExecutionFailed:
        pass

    component.launch()
    assert component.execution.is_finished()


def test_rerepeated_execution(tmp_storage):
    class NoScope(Scope):
        def __call__(self) -> dict:
            return {"random": random.randint(0, 99999)}

    with Execution() as execution1, NoScope():
        c1 = get("count").launch()
        assert c1.count == 0
    assert c1.execution.is_finished()
    assert c1.count == 1

    with execution1:
        c1.launch()
    assert c1.count == 1

    with execution1:
        with NoScope():
            c2 = get("count")
        with pytest.raises(errors.MachinableError):
            c2.launch()
    assert c2.count == 0
    assert not c2.is_materialized()

    with pytest.raises(errors.ExecutionFailed):
        with Execution() as execution2:
            with NoScope():
                done = get("count").launch()
            with NoScope():
                failed = get("fail").launch()
    assert done.execution.is_finished()
    assert not done.execution.is_resumed()
    assert not failed.execution.is_finished()

    failed.save_file("repaired", "yes")
    with execution2:
        done.launch()
        failed.launch()
    assert failed.execution.is_finished()
    assert failed.execution.is_resumed()
    assert len(execution2.interfaces) == 2

    try:
        os.remove(failed.local_directory("repaired"))
    except OSError:
        pass
    failed.cached(False)

    with pytest.raises(errors.ExecutionFailed):
        with Execution() as execution2:
            with NoScope():
                done = get("count").launch()
            with NoScope():
                failed = get("fail").launch()
    failed.save_file("repaired", "yes")
    with Execution() as execution3:
        failed.launch()
    assert failed.execution.is_finished()
    assert len(execution2.interfaces) == 2
    assert len(execution3.interfaces) == 1

    with Execution() as execution4:
        done.launch()
    assert done.count == 1
    assert not execution4.is_materialized()
    with Execution() as execution5:
        done.launch()
        with NoScope():
            done2 = get("count").launch()
    assert done.count == 1
    assert done2.count == 1
    assert len(execution5.interfaces) == 2


def test_execution_from_index(tmp_storage):
    c = get("exec", resources={"a": 1}).materialize()
    cp = Execution.find_by_id(c.uuid, fetch=False)
    assert c.seed == c.seed
    assert c.__model__.resources == cp.__model__.resources
    assert cp.__model__.resources["a"] == 1


def test_heartbeat_window_is_relaxable(monkeypatch):
    from machinable.execution import DEFAULT_HEARTBEAT_WINDOW, heartbeat_window

    assert heartbeat_window() == DEFAULT_HEARTBEAT_WINDOW

    monkeypatch.setenv("MACHINABLE_HEARTBEAT_WINDOW", "300")
    assert heartbeat_window() == 300.0

    for invalid in ("", "soon", "0", "-1"):
        monkeypatch.setenv("MACHINABLE_HEARTBEAT_WINDOW", invalid)
        assert heartbeat_window() == DEFAULT_HEARTBEAT_WINDOW


def test_heartbeat_freshness_edges():
    import arrow

    from machinable.execution import ExecutionStatus, heartbeat_is_fresh

    now = arrow.now()
    assert heartbeat_is_fresh(now.shift(seconds=-89), 90)
    assert not heartbeat_is_fresh(now.shift(seconds=-91), 90)
    assert not heartbeat_is_fresh(None, 90)

    assert not heartbeat_is_fresh(now.shift(days=-1, seconds=-1), 90)

    assert heartbeat_is_fresh(now.shift(seconds=30), 90)

    status = ExecutionStatus(
        started_at=now.shift(days=-1), heartbeat_at=now.shift(days=-1)
    )
    assert not status.is_active
    assert status.is_incomplete


def test_a_live_runs_expected_finish():
    import arrow

    from machinable.execution import ExecutionStatus

    started = arrow.get("2026-01-01T12:00:00+00:00")
    progress = {"fraction": 0.25, "at": "2026-01-01T12:10:00+00:00"}
    status = ExecutionStatus(started_at=started, progress=progress)
    assert status.expected_finish == arrow.get("2026-01-01T12:40:00+00:00")
    # a resumed run's fraction does not count from started_at
    resumed = ExecutionStatus(
        started_at=started, resumed_at=started.shift(minutes=5), progress=progress
    )
    assert resumed.expected_finish is None
    for unusable in (None, {"fraction": 0, "at": progress["at"]}, {"fraction": 0.5}):
        assert (
            ExecutionStatus(started_at=started, progress=unusable).expected_finish
            is None
        )


def test_a_records_run_state(tmp_storage):
    import arrow

    class Job(Interface):
        def __call__(self):
            pass

    record = get(Job)
    assert record.run_state() == "not_started" and record.run_status() is None
    record.materialize()
    assert record.run_state() == "not_started"
    record.launch()
    assert record.run_state() == "finished"
    record.cached(False)
    assert record.run_state() == "finished"
    assert record.run_status(arrow.now()).state == "finished"


def test_heartbeat_survives_a_write_slower_than_the_interval(tmp_storage, monkeypatch):
    import threading
    import time

    from machinable import execution as execution_module

    monkeypatch.setattr(execution_module, "HEARTBEAT_INTERVAL", 0.05)

    beats = []
    thread_errors = []
    original = Execution.update_status

    def slow_update_status(self, status="heartbeat", timestamp=None):
        if status == "heartbeat":
            beats.append(time.monotonic())
            time.sleep(0.15)  # three times the interval
        return original(self, status=status, timestamp=timestamp)

    monkeypatch.setattr(Execution, "update_status", slow_update_status)
    monkeypatch.setattr(
        threading, "excepthook", lambda args: thread_errors.append(args.exc_value)
    )

    class Slow(Interface):
        def __call__(self):
            time.sleep(1.0)

    Slow().launch()

    # no beat ever collided with its successor ...
    assert thread_errors == []
    # ... so the run kept beating for its whole second, rather than falling
    # silent after the first overlap
    assert len(beats) >= 4, beats
    assert beats[-1] - beats[0] > 0.5


def test_failed_run_writes_failure_marker(tmp_storage):
    import arrow

    from machinable.execution import FAILURE_FILE

    class Boom(Interface):
        def __call__(self):
            if not self.load_file("repaired", False):
                raise ValueError("loss is nan")

    boom = get(Boom)
    with pytest.raises(errors.ExecutionFailed):
        boom.launch()

    run = boom.execution
    failure = run.failure()
    assert failure["reason"] == "error"
    assert failure["message"] == "ValueError: loss is nan"
    assert arrow.get(failure["at"]) == run.failed_at()
    assert os.path.isfile(run.local_directory(FAILURE_FILE))

    # failed at once, though its last heartbeat is still fresh
    status = run.status_snapshot()
    assert status.is_failed and run.is_failed()
    assert not status.is_active and not run.is_active()
    assert not status.is_live and not status.is_pending
    assert status.is_incomplete and not status.is_finished

    # a failed run stays resumable: the next launch continues it in place
    boom.save_file("repaired", True)
    boom.launch()
    assert boom.execution.uuid == run.uuid
    assert run.is_finished() and run.is_resumed()
    assert not run.is_failed() and not run.status_snapshot().is_failed
    # the superseded failure stays on record
    assert run.failure()["message"] == "ValueError: loss is nan"


def test_failure_after_resume_is_current_again(tmp_storage):
    class Twice(Interface):
        def __call__(self):
            raise RuntimeError(f"attempt {self.load_file('n', 0)}")

    twice = get(Twice)
    with pytest.raises(errors.ExecutionFailed):
        twice.launch()
    first = twice.execution.failed_at()
    twice.save_file("n", 1)
    with pytest.raises(errors.ExecutionFailed):
        twice.launch()
    run = twice.execution
    assert run.is_resumed() and run.is_failed()
    assert run.failed_at() >= first
    assert run.failure()["message"] == "RuntimeError: attempt 1"


def test_mark_failed_by_an_execution(tmp_storage):
    class Done(Interface):
        pass

    done = get(Done).launch()
    run = done.execution
    with pytest.raises(ValueError):
        run.mark_failed("exploded")
    # a scheduler-learned reason, as an execution writes it from outside the payload
    run.mark_failed("timeout", "DUE TO TIME LIMIT")
    assert run.failure()["reason"] == "timeout"
    # a finish wins over a failure
    assert run.is_finished() and not run.is_failed()


def test_failure_reasons():
    from machinable.execution import failure_message, failure_reason

    assert failure_reason(ValueError("x")) == "error"
    assert failure_reason(errors.ExecutionInterrupted()) == "cancelled"
    assert failure_reason(KeyboardInterrupt()) == "cancelled"
    assert failure_reason(MemoryError()) == "out_of_memory"
    assert failure_message(ValueError("bad\nworse")) == "ValueError: bad\nworse"
    assert failure_message(KeyError("k")) == "KeyError: 'k'"


def test_progress_is_written_beside_the_status_markers(tmp_storage, monkeypatch):
    import arrow

    from machinable import execution as execution_module
    from machinable.execution import PROGRESS_FILE

    monkeypatch.setattr(execution_module, "PROGRESS_INTERVAL", 3600.0)

    class Steps(Interface):
        def __call__(self):
            self.progress(0.0, "train")
            # same stage within the interval: dropped
            self.progress(0.5, "train")
            assert self.execution.load_progress()["fraction"] == 0.0
            # a new stage is written at once
            self.progress(None, "eval")
            assert self.execution.load_progress() == {
                "fraction": None,
                "stage": "eval",
                "at": self.execution.load_progress()["at"],
            }
            # completing a stage is written at once
            self.progress(1.0, "eval")
            status = self.execution.status_snapshot()
            assert status.progress["fraction"] == 1.0
            assert status.is_active

    steps = get(Steps).launch()
    run = steps.execution
    progress = run.load_progress()
    assert progress["fraction"] == 1.0 and progress["stage"] == "eval"
    arrow.get(progress["at"])
    assert os.path.isfile(run.local_directory(PROGRESS_FILE))
    # it stays after the run; the state is the markers'
    assert run.is_finished() and run.status_snapshot().progress == progress


def test_progress_outside_a_run_and_bad_values(tmp_storage):
    class Reports(Interface):
        def __call__(self):
            with pytest.raises(ValueError):
                self.progress(1.5)
            with pytest.raises(TypeError):
                self.progress(True)
            with pytest.raises(TypeError):
                self.progress(0.5, stage=3)

    reports = get(Reports)
    # nothing outside a run
    reports.progress(0.5, "idle")
    reports.launch()
    assert reports.execution.load_progress() is None


def test_progress_dropped_for_a_rank_without_metadata(tmp_storage):
    class Quiet(Interface):
        def on_write_meta_data(self):
            return False

        def __call__(self):
            self.progress(0.5, "work")

    quiet = get(Quiet)
    quiet.launch()
    assert quiet.execution.load_progress() is None


def test_a_held_back_report_is_written_at_the_end(tmp_storage, monkeypatch):
    from machinable import execution as execution_module

    monkeypatch.setattr(execution_module, "PROGRESS_INTERVAL", 3600.0)

    class Quick(Interface):
        def __call__(self):
            self.progress(0.1, "train")
            self.progress(0.7, "train")  # held back by the interval

    class Broken(Interface):
        def __call__(self):
            self.progress(0.1, "train")
            self.progress(0.6, "train")
            raise ValueError("diverged")

    quick = get(Quick).launch()
    assert quick.execution.load_progress()["fraction"] == 0.7
    broken = get(Broken)
    with pytest.raises(errors.ExecutionFailed):
        broken.launch()
    assert broken.execution.load_progress()["fraction"] == 0.6
    assert broken.execution.is_failed()


def test_a_payload_continued_index_free_sees_its_own_run(tmp_storage, tmp_path):
    from machinable import Index

    class Resumable(Interface):
        def __call__(self):
            seen = {
                "uuid": self.execution.uuid,
                "resumed": self.execution.is_resumed(),
            }
            self.save_file("seen.json", seen)
            if not seen["resumed"] and not os.environ.get("RESUMABLE_PASS"):
                raise RuntimeError("cut off")

    interface = get(Resumable)
    with pytest.raises(errors.ExecutionFailed):
        interface.launch()
    run = interface.executions[0]
    assert interface.load_file("seen.json") == {"uuid": run.uuid, "resumed": False}

    # as a job on a cluster continues it: from the directories, with an index
    # that knows neither record
    interface_dir, run_dir = interface.local_directory(), run.local_directory()
    with Index({"database": str(tmp_path / "empty.sqlite")}):
        far = Interface.from_directory(interface_dir)
        Execution.from_directory(run_dir).continue_run(far)
    assert interface.load_file("seen.json") == {
        "uuid": run.uuid,
        "resumed": True,
    }
