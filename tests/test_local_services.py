import os

from scripts.local_services import pid_running


def test_pid_running_detects_live_and_missing_processes():
    assert pid_running(os.getpid()) is True
    assert pid_running(2_147_483_647) is False
