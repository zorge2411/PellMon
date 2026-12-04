"""chipversion = auto at start-up: the ScotteCom plugin registers its items once,
at activation, so activation waits (bounded) for the version of a burner that
answers. Without an answer, start-up still finishes and the 6.99 list is used.
"""

import logging
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from Scotteprotocol import Protocol
import Scotteprotocol.protocol as protocol_module
from Pellmonsrv.database import Database
from Pellmonsrv.plugins.scottecom.scottecom import scottecom

from test_burner_sim_pty import bounded, _reset_shared_frames, burner_sim, needs_pty, wait_connected
from test_scotte_reconnect import point, wait_for

plugin_module = sys.modules["Pellmonsrv.plugins.scottecom.scottecom"]

STATE_ITEMS = {"burner_connection", "burner_connection_reason"}


class OldChipSim(burner_sim.BurnerSim):
    """A chip older than 4.99: it has no version frame."""

    def render_frame(self, frame_id):
        if frame_id == "Z04":
            return self._finish("E1")[:-2] if self.crlf else self._finish("E1")
        return super().render_frame(frame_id)


class LostFirstReplySim(burner_sim.BurnerSim):
    """The first reply is lost on the line."""

    lost = False

    def _deliver(self, resp):
        if resp is not None and not self.lost:
            self.lost = True
            return
        super()._deliver(resp)


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    _reset_shared_frames()
    monkeypatch.setattr(protocol_module, "REOPEN_INTERVAL", 0.2)
    monkeypatch.setattr(protocol_module, "PROBE_INTERVAL", 0.2)

    class NoTimer:
        """The plugin's periodic polls would add traffic of their own."""

        def __init__(self, *args, **kwargs):
            pass

        def setDaemon(self, daemon):
            pass

        def start(self):
            pass

    monkeypatch.setattr(plugin_module, "threading", SimpleNamespace(Timer=NoTimer))
    yield
    _reset_shared_frames()


@pytest.fixture
def activate():
    plugins = []

    def make(serialport, chipversion="auto"):
        db = Database()
        plugin = scottecom()
        plugins.append(plugin)
        bounded(plugin.activate, {"serialport": serialport, "chipversion": chipversion}, {}, db)
        return plugin, db

    yield make
    for plugin in plugins:
        if plugin.protocol is not None:
            bounded(plugin.protocol.stop, timeout=15)


@pytest.fixture
def make_sim(activate):   # depends on activate: sims stop first
    sims = []

    def make(cls=burner_sim.BurnerSim, **opts):
        opts.setdefault("seed", 1)
        opts.setdefault("freeze", True)
        sim = cls(**opts)
        sim.start()
        sims.append(sim)
        return sim

    yield make
    for sim in sims:
        sim.stop()


def registered(db):
    return set(db.keys()) - STATE_ITEMS


def items_for(version):
    return set(Protocol(None, "6.99").createDataBase(version))


def timed(fn, *args):
    start = time.monotonic()
    result = fn(*args)
    return result, time.monotonic() - start


# ------------------------------------------------------------ burner answers

def test_the_versions_used_here_have_different_item_lists():
    assert len({frozenset(items_for(v)) for v in ("4.00", "6.34", "6.99")}) == 3


@needs_pty
@pytest.mark.parametrize("opts", [
    pytest.param({}, id="checksum"),
    pytest.param({"delay": 0.5}, id="slow"),
    pytest.param({"checksum": False}, id="no checksum"),
    pytest.param({"checksum": False, "crlf": True}, id="crlf"),
])
def test_auto_registers_the_items_of_the_detected_version(activate, make_sim, opts):
    sim = make_sim(chip_version=" 6.34", **opts)
    plugin, db = activate(sim.slave_path)
    assert registered(db) == items_for("6.34")
    assert plugin.allparameters is plugin.protocol.getDataBase()
    assert db.get_value("burner_connection") == "connected"


@needs_pty
def test_auto_survives_one_lost_reply_at_start(activate, make_sim):
    sim = make_sim(LostFirstReplySim, chip_version=" 6.34")
    plugin, db = activate(sim.slave_path)
    assert sim.lost
    assert registered(db) == items_for("6.34")
    assert plugin.protocol.checksum is True


@needs_pty
@pytest.mark.parametrize("checksum,crlf", [(True, False), (False, False), (False, True)])
def test_auto_chip_without_version_frame_is_4_00(activate, make_sim, checksum, crlf):
    sim = make_sim(OldChipSim, checksum=checksum, crlf=crlf)
    plugin, db = activate(sim.slave_path)
    assert registered(db) == items_for("4.00")
    assert db.get_value("burner_connection") == "connected"
    assert (plugin.protocol.checksum, plugin.protocol.frame_term_crlf) == (checksum, crlf)
    assert bounded(plugin.protocol.getItem, "boiler_temp") == "58.2"


@needs_pty
def test_auto_old_chip_without_checksum_reconnects(tmp_path, activate, make_sim):
    link = tmp_path / "ttyPELLMON"
    first = make_sim(OldChipSim, checksum=False)
    point(link, first.slave_path)
    plugin, db = activate(str(link))
    second = make_sim(OldChipSim, checksum=False)
    first.stop()
    with pytest.raises(IOError):
        bounded(plugin.protocol.getItem, "motor_time")
    point(link, second.slave_path)
    wait_connected(plugin.protocol)
    assert plugin.protocol.checksum is False
    assert set(plugin.protocol.getDataBase()) == items_for("4.00")


# ------------------------------------------------------------ no answer, no port

@needs_pty
def test_auto_silent_burner_does_not_block_start_up(activate, make_sim, caplog):
    sim = make_sim(chip_version=" 6.34", drop_rate=1.0)
    with caplog.at_level(logging.WARNING, logger="pellMon"):
        (plugin, db), elapsed = timed(activate, sim.slave_path)
        assert elapsed < protocol_module.START_WAIT + 2
        assert registered(db) == items_for("6.99")
        assert db.get_value("burner_connection") == "no_connection"
        assert "items for chip version 6.99" in caplog.text

        # it answers later: it connects, and the log says the item list is old
        sim.drop_rate = 0.0
        deadline = time.time() + 20
        while plugin.protocol.connection_state != "connected":
            assert time.time() < deadline, "never connected"
            try:
                bounded(plugin.protocol.getItem, "boiler_temp")
            except IOError:
                time.sleep(0.1)
        wait_for(lambda: set(plugin.protocol.getDataBase()) == items_for("6.34"),
                 "the database for the detected version")
        assert plugin.protocol.checksum is True
        assert plugin.protocol.frame_term_crlf is False
        assert "restart PellMon" in caplog.text


@needs_pty
def test_auto_without_a_port_starts_at_once_and_connects_later(tmp_path, activate, make_sim):
    link = tmp_path / "ttyPELLMON"
    (plugin, db), elapsed = timed(activate, str(link))
    assert elapsed < 2
    assert registered(db) == items_for("6.99")
    sim = make_sim(chip_version=" 6.34")
    point(link, sim.slave_path)
    wait_connected(plugin.protocol, timeout=5.0)
    assert set(plugin.protocol.getDataBase()) == items_for("6.34")


def test_auto_start_wait_is_bounded_when_the_poll_thread_is_stuck(activate, monkeypatch):
    release = threading.Event()

    def stuck_open(self):
        release.wait(20)
        return None

    monkeypatch.setattr(Protocol, "_open_port", stuck_open)
    monkeypatch.setattr(protocol_module, "START_WAIT", 0.5, raising=False)
    try:
        (plugin, db), elapsed = timed(activate, "/dev/stuck_burner")
        assert 0.4 < elapsed < 3
        assert registered(db) == items_for("6.99")
    finally:
        release.set()


# ------------------------------------------------------------ pinned version

@needs_pty
def test_pinned_version_does_not_wait_for_the_burner(activate, make_sim):
    sim = make_sim(drop_rate=1.0)
    (plugin, db), elapsed = timed(activate, sim.slave_path, "6.34")
    assert elapsed < 1
    assert registered(db) == items_for("6.34")
