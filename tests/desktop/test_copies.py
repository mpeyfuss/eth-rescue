"""The desktop workflow also runs these on Windows, whose locks work differently."""

import os
import time

import pytest

from eth_rescue.desktop.copies import OpenCopies


@pytest.fixture
def copies(tmp_path):
    copies = [OpenCopies(tmp_path / "lock") for _ in range(3)]
    yield copies
    for copy in copies:
        copy.join()


def test_an_update_needs_every_other_copy_closed(copies):
    first, second, third = copies
    assert first.join() and second.join() and third.join()

    assert not first.take_over()
    assert first.join()


def test_no_copy_joins_during_an_update(copies):
    first, second, _ = copies
    assert first.join()
    assert first.take_over()
    assert not second.join() and not second.take_over()

    assert first.join()
    assert second.join()


def test_an_unusable_lock_file_does_not_stop_a_rescue(tmp_path):
    (tmp_path / "file").touch()
    assert OpenCopies(tmp_path / "file" / "lock").join()


def test_a_copy_opened_during_an_update_knows_it_was_replaced(copies):
    updating, opened_meanwhile, _ = copies
    assert updating.take_over()
    assert not opened_meanwhile.replaced("1.2.0")

    updating.record_update("1.3.0")
    updating.join()

    assert opened_meanwhile.join()
    assert opened_meanwhile.replaced("1.2.0")
    assert not opened_meanwhile.replaced("1.3.0")


def test_an_update_that_never_finished_does_not_block_the_old_version(copies):
    updating, reopened_later, _ = copies
    updating.record_update("1.3.0")
    earlier = time.time() - 300
    os.utime(updating._replaced, (earlier, earlier))

    assert not reopened_later.replaced("1.2.0")
