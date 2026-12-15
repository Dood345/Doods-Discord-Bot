from utils.offline import is_offline, wait_while_offline


def test_no_switch_file_means_online(tmp_path):
    path = str(tmp_path / "offline")
    assert not is_offline(path)
    assert wait_while_offline(path, sleep=lambda s: None) is False


def test_waits_until_the_file_is_removed(tmp_path):
    switch = tmp_path / "offline"
    switch.write_text("")
    naps, started = [], []

    def sleep(seconds):
        naps.append(seconds)
        if len(naps) == 3:
            switch.unlink()

    assert wait_while_offline(str(switch), poll=7, sleep=sleep, on_start=lambda: started.append(1)) is True
    assert naps == [7, 7, 7]
    assert started == [1]  # the deploy's ready marker is written once, before waiting
