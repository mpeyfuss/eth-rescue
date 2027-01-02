"""The desktop workflow also runs these on Windows, whose locks work differently."""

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
