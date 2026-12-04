"""Serial recovery of Scotteprotocol.Protocol: late port, lost and renamed port,
protocol detection, and a poll thread that survives I/O errors.

The pty tests reach the simulator through a symlink in tmp_path, the same way
the phone reaches the adapter through /dev/ttyPELLMON.
"""

import importlib.util
import os
import queue
import threading
import time
from pathlib import Path

import pytest
import serial

from Scotteprotocol import Protocol
import Scotteprotocol.protocol as protocol_module

_SIM_PATH = Path(__file__).resolve().parents[1] / "tools" / "burner_sim.py"
_spec = importlib.util.spec_from_file_location("burner_sim_reconnect", _SIM_PATH)
burner_sim = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(burner_sim)

from test_burner_sim_pty import bounded, _reset_shared_frames, needs_pty, wait_connected  # noqa: E402

try:
    import termios
except ImportError:  # Windows
    termios = None

IO_FAILURES = [
    pytest.param("serial", id="SerialException"),
    pytest.param("termios", id="termios.error",
                 marks=pytest.mark.skipif(termios is None, reason="no termios")),
]


def io_failure(kind):
    if kind == "serial":
        return serial.SerialException("device reports readiness to read but returned no data")
    return termios.error(5, "Input/output error")


@pytest.fixture(autouse=True)
def fresh_frames():
    _reset_shared_frames()
    yield
    _reset_shared_frames()


@pytest.fixture(autouse=True)
def short_intervals(monkeypatch):
    # raising=False: the first constant does not exist before the implementation
    monkeypatch.setattr(protocol_module, "REOPEN_INTERVAL", 0.2, raising=False)
    monkeypatch.setattr(protocol_module, "PROBE_INTERVAL", 0.2)


@pytest.fixture
def make_protocol():
    made = []

    def make(*args, **kwargs):
        p = bounded(Protocol, *args, **kwargs)
        made.append(p)
        return p

    yield make
    for p in made:
        stop = getattr(p, "stop", None)
        if stop is not None:
            bounded(stop, timeout=10)


@pytest.fixture
def make_sim(make_protocol):   # depends on make_protocol: sims stop first
    sims = []

    def make(**opts):
        opts.setdefault("seed", 1)
        opts.setdefault("freeze", True)
        sim = burner_sim.BurnerSim(**opts)
        sim.start()
        sims.append(sim)
        return sim

    yield make
    for sim in sims:
        sim.stop()


def point(link, target):
    """(Re)point the symlink, as the phone's serial-perms service does."""
    tmp = str(link) + ".new"
    os.symlink(target, tmp)
    os.replace(tmp, str(link))


def wait_for(predicate, what, timeout=10.0):
    deadline = time.time() + timeout
    while not predicate():
        if time.time() > deadline:
            pytest.fail("timed out waiting for %s" % what)
        time.sleep(0.02)


def read_until_ok(p, name, timeout=15.0):
    deadline = time.time() + timeout
    while True:
        try:
            return bounded(p.getItem, name)
        except IOError:
            if time.time() > deadline:
                pytest.fail("%s never became readable" % name)
            time.sleep(0.1)


def keys_for(p, version):
    return set(p.createDataBase(version))


# ------------------------------------------------------------ late and lost port

@needs_pty
def test_port_appearing_after_start_is_opened(tmp_path, make_protocol, make_sim):
    link = tmp_path / "ttyPELLMON"
    p = make_protocol(str(link), "6.34")
    assert p.is_alive()
    assert p.connection_state == "no_connection"
    sim = make_sim(chip_version=" 6.34")
    point(link, sim.slave_path)
    wait_connected(p, timeout=5.0)
    # the first read after "connected" returns a value
    assert bounded(p.getItem, "boiler_temp") == "58.2"


@needs_pty
def test_lost_port_reconnects_to_a_new_device_behind_the_same_path(tmp_path, make_protocol, make_sim):
    link = tmp_path / "ttyPELLMON"
    first = make_sim()
    first.table["Z01"][0] = 21
    point(link, first.slave_path)
    p = make_protocol(str(link), "6.34")
    wait_connected(p)
    assert bounded(p.getItem, "blower_low") == "21"

    second = make_sim()            # opened before the first closes: another pts number
    second.table["Z01"][0] = 33
    first.stop()
    with pytest.raises(IOError):
        bounded(p.getItem, "motor_time")      # frame not read yet
    assert p.connection_state == "no_connection"
    assert p.is_alive()

    point(link, second.slave_path)
    wait_connected(p, timeout=5.0)
    # nothing cached from before the loss is served
    assert bounded(p.getItem, "blower_low") == "33"


@needs_pty
def test_silent_port_is_reopened_as_a_safety_net(make_protocol, make_sim, monkeypatch):
    monkeypatch.setattr(protocol_module, "SILENCE_REOPEN_AFTER", 0.5, raising=False)
    sim = make_sim()
    p = make_protocol(sim.slave_path, "6.34")
    wait_connected(p)
    sim.drop_rate = 1.0
    for name in ["blower_low", "motor_time", "blower_mid"]:
        with pytest.raises(IOError):
            bounded(p.getItem, name)
    assert p.connection_state == "no_connection"
    generation = p._generation   # the loss is counted, the reopen is still to come
    wait_for(lambda: p._generation > generation, "the silent port to be reopened")
    sim.drop_rate = 0.0
    assert read_until_ok(p, "blower_low") == "20"
    assert p.connection_state == "connected"


@needs_pty
def test_held_port_is_locked_against_other_openers(make_protocol, make_sim):
    sim = make_sim()
    p = make_protocol(sim.slave_path, "6.34")
    wait_connected(p)
    with pytest.raises(serial.SerialException):
        serial.Serial(sim.slave_path, exclusive=True)


# ------------------------------------------------------------ protocol detection

@needs_pty
def test_burner_silent_at_start_does_not_keep_fallback_flags(make_protocol, make_sim):
    sim = make_sim(drop_rate=1.0)
    p = make_protocol(sim.slave_path, "6.34")
    # the sim sees two of the three probes: the 7 byte one is discarded as partial
    wait_for(lambda: len(sim.received_commands) >= 2, "detection probes")
    time.sleep(1.5)                      # let the last probe time out
    assert p.connection_state == "no_connection"
    sim.drop_rate = 0.0
    assert read_until_ok(p, "boiler_temp") == "58.2"
    assert p.checksum is True
    assert p.frame_term_crlf is False
    assert p.connection_state == "connected"


@needs_pty
@pytest.mark.parametrize("checksum,crlf", [(False, False), (False, True)])
def test_chip_without_checksum_is_detected(make_protocol, make_sim, checksum, crlf):
    sim = make_sim(checksum=checksum, crlf=crlf)
    p = make_protocol(sim.slave_path, "6.34")
    wait_connected(p)
    assert p.checksum is checksum
    assert p.frame_term_crlf is crlf
    assert bounded(p.getItem, "boiler_temp") == "58.2"


@needs_pty
def test_auto_version_rebuilds_the_database_when_the_burner_answers(tmp_path, make_protocol, make_sim):
    link = tmp_path / "ttyPELLMON"
    p = make_protocol(str(link), "auto")
    assert set(p.getDataBase()) == keys_for(p, "6.99")
    assert keys_for(p, "6.34") != keys_for(p, "6.99")
    sim = make_sim(chip_version=" 6.34")
    point(link, sim.slave_path)
    wait_connected(p)
    assert set(p.getDataBase()) == keys_for(p, "6.34")
    assert p.checksum is True
    assert p.frame_term_crlf is False


@needs_pty
def test_auto_version_without_an_answer_stays_6_99(make_protocol, make_sim):
    sim = make_sim(drop_rate=1.0, chip_version=" 6.34")
    p = make_protocol(sim.slave_path, "auto")
    # the sim sees two of the three probes: the 7 byte one is discarded as partial
    wait_for(lambda: len(sim.received_commands) >= 2, "detection probes")
    time.sleep(1.5)
    assert set(p.getDataBase()) == keys_for(p, "6.99")
    assert p.connection_state == "no_connection"


def test_pinned_version_builds_its_database_without_a_port(tmp_path, make_protocol):
    p = make_protocol(str(tmp_path / "never"), "6.34")
    assert set(p.getDataBase()) == keys_for(p, "6.34")


# ------------------------------------------------------------ I/O errors

class SimTransport:
    """Injected transport answered by the simulator, with a one-shot failure."""

    def __init__(self):
        self.sim = burner_sim.BurnerSim(seed=1, freeze=True)
        self.reply = b""
        self.fail_flush = None

    def flushInput(self):
        if self.fail_flush is not None:
            error, self.fail_flush = self.fail_flush, None
            raise error
        self.reply = b""

    def write(self, data):
        self.reply = self.sim.handle_command(bytes(data)) or b""
        return len(data)

    def read(self, n=1):
        data, self.reply = self.reply[:n], self.reply[n:]
        return data

    def close(self):
        pass


@pytest.mark.parametrize("kind", IO_FAILURES)
def test_io_error_during_write_does_not_kill_the_poll_thread(make_protocol, kind):
    transport = SimTransport()
    p = make_protocol(None, "6.99", transport=transport)
    transport.fail_flush = io_failure(kind)
    with pytest.raises(IOError):
        bounded(p.setItem, "boiler_temp_set", "65", timeout=5)
    assert p.is_alive()
    assert p.ser is transport              # nothing to reopen
    assert bounded(p.getItem, "boiler_temp", timeout=5) == "58.2"


def test_injected_transport_is_never_opened_or_replaced(make_protocol, monkeypatch):
    opened = []
    monkeypatch.setattr(serial.Serial, "open", lambda self: opened.append(self))
    transport = SimTransport()
    p = make_protocol(None, "6.99", transport=transport)
    transport.fail_flush = serial.SerialException("gone")
    with pytest.raises(IOError):
        bounded(p.getItem, "boiler_temp", timeout=5)
    time.sleep(0.5)
    # other tests may have left poll threads retrying their own ports
    assert [s for s in opened if s.port in (None, p.device)] == []
    assert p.ser is transport


@needs_pty
@pytest.mark.parametrize("kind", IO_FAILURES)
def test_io_error_on_a_real_port_never_serves_data(make_protocol, make_sim, monkeypatch, kind):
    sim = make_sim()
    p = make_protocol(sim.slave_path, "6.34")
    wait_connected(p)
    monkeypatch.setattr(protocol_module, "REOPEN_INTERVAL", 60.0, raising=False)
    error = io_failure(kind)

    def broken_read(n=1):
        raise error

    p.ser.read = broken_read
    with pytest.raises(IOError):
        bounded(p.getItem, "blower_low")
    assert p.is_alive()
    assert p.ser is None
    assert p.connection_state == "no_connection"
    # also the frame read during detection, which is still fresh, is not served
    with pytest.raises(IOError, match="no connection to the burner"):
        bounded(p.getItem, "boiler_temp")
    assert p.connection_state == "no_connection"


@needs_pty
def test_commands_queued_when_the_port_drops_all_fail(make_protocol, make_sim, monkeypatch):
    sim = make_sim()
    p = make_protocol(sim.slave_path, "6.34")
    wait_connected(p)
    monkeypatch.setattr(protocol_module, "REOPEN_INTERVAL", 60.0, raising=False)
    in_read, release = threading.Event(), threading.Event()

    def blocked_read(n=1):
        in_read.set()
        release.wait(10)
        raise serial.SerialException("unplugged")

    p.ser.read = blocked_read
    outcomes = {}

    def call(key, fn, *args):
        try:
            outcomes[key] = fn(*args)
        except Exception as e:
            outcomes[key] = e

    def run(key, fn, *args):
        t = threading.Thread(target=call, args=(key, fn) + args, daemon=True)
        t.start()
        return t

    threads = [run("first", p.getItem, "blower_low")]
    assert in_read.wait(5)
    threads.append(run("queued_get", p.getItem, "blower_mid"))
    threads.append(run("queued_put", p.setItem, "boiler_temp_set", "65"))
    wait_for(lambda: p.q.qsize() == 2, "both commands to be queued")
    sent = len(sim.received_commands)
    release.set()
    for t in threads:
        t.join(10)
        assert not t.is_alive(), "caller still waiting"
    for key in ("first", "queued_get", "queued_put"):
        assert isinstance(outcomes[key], IOError), (key, outcomes[key])
    assert p.connection_state == "no_connection"
    assert len(sim.received_commands) == sent      # the write was never sent


def test_unexpected_error_does_not_kill_the_poll_thread(make_protocol):
    transport = SimTransport()
    p = make_protocol(None, "6.99", transport=transport)

    class BrokenFrame:
        pollFrame = None                   # addCheckSum raises TypeError
        readtime = 0.0

    answers = queue.Queue(3)
    p.q.put(("FORCE_GET", BrokenFrame(), answers))
    assert answers.get(True, 5) is False
    assert p.is_alive()
    assert bounded(p.getItem, "boiler_temp", timeout=5) == "58.2"


@needs_pty
def test_stop_ends_the_thread_and_releases_the_port(make_protocol, make_sim):
    sim = make_sim()
    p = make_protocol(sim.slave_path, "6.34")
    wait_connected(p)
    bounded(p.stop, timeout=5)
    assert not p.is_alive()
    serial.Serial(sim.slave_path, exclusive=True).close()
    with pytest.raises(IOError, match="no connection to the burner"):
        bounded(p.getItem, "boiler_temp")
