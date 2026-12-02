import os
import re

import pytest

from marker.scripts.web_tasks import (
    TaskManager,
    TaskStore,
    _task_elapsed_seconds,
)

pytestmark = pytest.mark.cpu


class FakeEngine:
    def __init__(self):
        self.calls = []
        self.fail_on = None

    def convert_page(
        self,
        filepath,
        total_pages,
        n,
        opts,
        images_folder,
        display_image_path=None,
        display_image_url=None,
    ):
        self.calls.append(n)
        if self.fail_on == n:
            raise RuntimeError("simulated page failure")
        os.makedirs(images_folder, exist_ok=True)
        image_name = f"page_{n}.jpg"
        with open(os.path.join(images_folder, image_name), "wb") as f:
            f.write(b"image")
        if display_image_path:
            os.makedirs(os.path.dirname(display_image_path), exist_ok=True)
            with open(display_image_path, "wb") as f:
                f.write(b"display")
        return {
            "page": n + 1,
            "page_index": n,
            "w": 100,
            "h": 100,
            "img": display_image_url or "data:image/jpeg;base64,AA==",
            "source": "surya",
            "mode_used": opts.get("mode", "auto"),
            "blocks": [],
            "lines": [],
            "markdown": f"# Page {n + 1}\n\n![](images/{image_name})",
            "preview_html": f"<p>Page {n + 1}</p>",
            "html": "",
            "chunks": [],
            "json": {},
            "images_count": 1,
            "timings": {"total_ms": 1},
        }


def _make_manager(tmp_path, monkeypatch):
    store = TaskStore(str(tmp_path / "history" / "tasks.sqlite3"))
    manager = TaskManager(
        FakeEngine(),
        store=store,
        input_dir=str(tmp_path / "inputs"),
        output_dir=str(tmp_path / "outputs"),
        history_dir=str(tmp_path / "history"),
    )
    monkeypatch.setattr(
        TaskManager, "_count_pages", staticmethod(lambda *args: 3)
    )
    return manager


def _create_task(manager, filename="测试.pdf"):
    return manager.create_task(
        b"%PDF-1.4 test",
        filename,
        {
            "mode": "vllm",
            "dpi": 300,
            "max_pages": 1000,
            "page_range": "0-2",
        },
    )


def test_task_names_inputs_and_outputs_are_unique(tmp_path, monkeypatch):
    manager = _make_manager(tmp_path, monkeypatch)
    task1 = _create_task(manager)
    task2 = _create_task(manager)

    assert re.fullmatch(r"\d{17}_测试\.pdf", task1["task_name"])
    assert re.fullmatch(r"测试_\d{17}\.pdf", os.path.basename(task1["input_path"]))
    assert task1["task_name"] != task2["task_name"]
    assert task1["output_dir"] != task2["output_dir"]
    assert task1["input_path"] != task2["input_path"]
    assert os.path.isfile(task1["input_path"])


def test_single_worker_queue_positions(tmp_path, monkeypatch):
    manager = _make_manager(tmp_path, monkeypatch)
    task1 = _create_task(manager)
    task2 = _create_task(manager)

    queued = {t["id"]: t for t in manager.list_tasks()}
    assert queued[task1["id"]]["queue_position"] == 1
    assert queued[task2["id"]]["queue_position"] == 2

    claimed = manager.store.claim_next_queued()
    assert claimed["id"] == task1["id"]
    assert manager.store.claim_next_queued() is None

    running = manager.get_task(task1["id"])
    waiting = manager.get_task(task2["id"])
    assert running["status"] == "running"
    assert running["queue_position"] == 0
    assert waiting["status"] == "queued"
    assert waiting["queue_position"] == 1


def test_resume_skips_completed_pages(tmp_path, monkeypatch):
    manager = _make_manager(tmp_path, monkeypatch)
    task = _create_task(manager)
    manager.engine.fail_on = 1

    claimed = manager.store.claim_next_queued()
    with pytest.raises(RuntimeError):
        manager._process_task(claimed)
    manager.store.fail_task(task["id"], "boom")

    failed = manager.get_task(task["id"])
    assert failed["status"] == "failed"
    assert failed["completed_pages"] == [0]

    manager.engine.fail_on = None
    manager.store.retry_task(task["id"])
    claimed = manager.store.claim_next_queued()
    assert manager._process_task(claimed)

    completed = manager.get_task(task["id"])
    assert completed["status"] == "completed"
    assert completed["completed_pages"] == [0, 1, 2]
    assert manager.engine.calls.count(0) == 1

    window = manager.page_window(task["id"], page=1, page_size=2)
    assert window["total_pages"] == 2
    assert window["items"][0]["completed"]
    assert window["items"][0]["result"]["page"] == 1

    markdown_path = os.path.join(
        completed["output_dir"], completed["markdown_name"]
    )
    with open(markdown_path, "r", encoding="utf-8") as f:
        assert "Page 1" in f.read()

    page_files = os.listdir(
        os.path.join(manager.history_dir, "pages", task["id"])
    )
    assert "0000.json" in page_files
    assert "0001.jpg" in page_files


def test_recover_running_task_requeues_it(tmp_path, monkeypatch):
    manager = _make_manager(tmp_path, monkeypatch)
    task = _create_task(manager)
    claimed = manager.store.claim_next_queued()
    assert claimed["status"] == "running"

    assert manager.store.recover_running() == 1
    recovered = manager.get_task(task["id"])
    assert recovered["status"] == "queued"
    assert recovered["current_page"] is None


def test_cancel_queued_retry_and_delete(tmp_path, monkeypatch):
    manager = _make_manager(tmp_path, monkeypatch)
    task = _create_task(manager)

    cancelled = manager.cancel_task(task["id"])
    assert cancelled["status"] == "cancelled"
    assert manager.store.claim_next_queued() is None

    manager.retry_task(task["id"])
    claimed = manager.store.claim_next_queued()
    assert claimed["status"] == "running"
    assert manager._process_task(claimed)
    assert manager.get_task(task["id"])["status"] == "completed"

    input_path = task["input_path"]
    output_dir = task["output_dir"]
    page_dir = os.path.join(manager.history_dir, "pages", task["id"])
    assert os.path.exists(input_path)
    assert os.path.isdir(output_dir)
    assert os.path.isdir(page_dir)

    assert manager.delete_task(task["id"])
    assert not os.path.exists(input_path)
    assert not os.path.exists(output_dir)
    assert not os.path.exists(page_dir)
    assert manager.list_tasks() == []


def test_cancel_running_task(tmp_path, monkeypatch):
    manager = _make_manager(tmp_path, monkeypatch)
    task = _create_task(manager)
    claimed = manager.store.claim_next_queued()

    cancelling = manager.cancel_task(task["id"])
    assert cancelling["status"] == "cancelling"
    assert manager._process_task(claimed)

    cancelled = manager.get_task(task["id"])
    assert cancelled["status"] == "cancelled"
    assert cancelled["completed_pages"] == []
    assert manager.engine.calls == []


def test_reorder_queued_tasks(tmp_path, monkeypatch):
    manager = _make_manager(tmp_path, monkeypatch)
    task1 = _create_task(manager)
    task2 = _create_task(manager)
    task3 = _create_task(manager)

    manager.reorder_queued([task3["id"], task1["id"], task2["id"]])
    queued_order = [
        t["id"] for t in manager.list_tasks() if t["status"] == "queued"
    ]
    assert queued_order == [task3["id"], task1["id"], task2["id"]]

    claimed = manager.store.claim_next_queued()
    assert claimed["id"] == task3["id"]


def test_completed_tasks_sort_to_end_and_elapsed(tmp_path, monkeypatch):
    manager = _make_manager(tmp_path, monkeypatch)
    first = _create_task(manager)
    claimed = manager.store.claim_next_queued()
    assert manager._process_task(claimed)
    queued = _create_task(manager)

    tasks = manager.list_tasks()
    assert tasks[0]["id"] == queued["id"]
    assert tasks[-1]["id"] == first["id"]
    assert tasks[-1]["status"] == "completed"

    assert _task_elapsed_seconds(
        {
            "started_at": "2026-01-01T00:00:00+00:00",
            "finished_at": "2026-01-01T00:01:05+00:00",
        }
    ) == 65.0


def test_update_options_only_for_unstarted_queued_tasks(tmp_path, monkeypatch):
    manager = _make_manager(tmp_path, monkeypatch)
    task = _create_task(manager)

    updated = manager.update_task_options(
        task["id"],
        {
            "mode": "fast",
            "dpi": 200,
            "max_pages": 2,
            "page_range": "1-2",
            "force_ocr": True,
            "use_llm": False,
            "strip_existing_ocr": False,
            "keep_headers_footers": True,
        },
    )
    assert updated["options"]["mode"] == "fast"
    assert updated["options"]["dpi"] == 200
    assert updated["options"]["force_ocr"] is True
    assert updated["options"]["keep_headers_footers"] is True
    assert updated["selected_pages"] == [1, 2]
    assert updated["total_selected"] == 2

    claimed = manager.store.claim_next_queued()
    with pytest.raises(ValueError):
        manager.update_task_options(task["id"], {"mode": "vllm"})

    assert manager._process_task(claimed)
    assert manager.engine.calls == [1, 2]
    with pytest.raises(ValueError):
        manager.update_task_options(task["id"], {"mode": "vllm"})


def test_bulk_delete_tasks_rejects_running_and_cleans_files(
    tmp_path, monkeypatch
):
    manager = _make_manager(tmp_path, monkeypatch)
    task1 = _create_task(manager)
    task2 = _create_task(manager)
    task3 = _create_task(manager)

    claimed = manager.store.claim_next_queued()
    assert claimed["id"] == task1["id"]
    assert manager._process_task(claimed)
    claimed = manager.store.claim_next_queued()
    assert claimed["id"] == task2["id"]

    with pytest.raises(ValueError, match="终止"):
        manager.delete_tasks([task1["id"], task2["id"]])
    assert manager.get_task(task1["id"])["status"] == "completed"
    assert manager.get_task(task2["id"])["status"] == "running"

    with pytest.raises(ValueError, match="不存在"):
        manager.delete_tasks([task1["id"], "missing-task"])
    assert len(manager.list_tasks()) == 3

    assert manager.cancel_task(task2["id"])["status"] == "cancelling"
    assert manager._process_task(claimed)
    assert manager.get_task(task2["id"])["status"] == "cancelled"

    result = manager.delete_tasks([task1["id"], task2["id"], task3["id"]])
    assert result["success"] is True
    assert result["deleted_ids"] == [
        task1["id"],
        task2["id"],
        task3["id"],
    ]
    assert manager.list_tasks() == []
    for task in (task1, task2, task3):
        assert not os.path.exists(task["input_path"])
        assert not os.path.exists(task["output_dir"])
        assert not os.path.exists(
            os.path.join(manager.history_dir, "pages", task["id"])
        )
