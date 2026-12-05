"""Write safety of Scotteprotocol.Protocol.

A write that the burner did not confirm is never reported as successful, the
caller never hangs, and a write that was requested while the link was down, or
that its caller gave up on, is never sent later. All writes here go to an
injected transport or to the simulator.
"""

import importlib.util
import queue
import threading
import time
from pathlib import Path

import pytest
import serial

from Scotteprotocol import Protocol
from Scotteprotocol import frames
import Scotteprotocol.protocol as protocol_module

_SIM_PATH = Path(__file__).resolve().parents[1] / "tools" / "burner_sim.py"
_spec = importlib.util.spec_from_file_location("burner_sim_write_safety", _SIM_PATH)
burner_sim = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(burner_sim)

from test_burner_sim_pty import _reset_shared_frames, needs_pty, wait_connected  # noqa: E402
from test_scotte_reconnect import make_protocol, make_sim, point, read_until_ok, wait_for  # noqa: E402,F401

WRITE = ("boiler_temp_set", "65")
WRITE_BYTES = burner_sim.add_checksum("B010065").encode("latin-1")


@pytest.fixture(autouse=True)
def fresh_frames():
    _reset_shared_frames()
    yield
    _reset_shared_frames()


@pytest.fixture(autouse=True)
def short_intervals(monkeypatch):
    monkeypatch.setattr(protocol_module, "REOPEN_INTERVAL", 0.2)
    monkeypatch.setattr(protocol_module, "PROBE_INTERVAL", 0.2)


@pytest.fixture
def timing(monkeypatch):
    """Shorten the write bounds. raising=False so a missing constant shows up as
    wrong behaviour, not as a fixture error."""
    def set_timing(**values):
        for name, value in values.items():
            monkeypatch.setattr(protocol_module, name, value, raising=False)
    return set_timing


# calls run on daemon threads: a caller that hangs fails the test and does not
# keep the test process alive

class Call:
    def __init__(self, fn, *args):
        self.result = None
        self.error = None
        self.started = time.monotonic()
        self.elapsed = None
        self.thread = threading.Thread(target=self._run, args=(fn,) + args, daemon=True)
        self.thread.start()

    def _run(self, fn, *args):
        try:
            self.result = fn(*args)
        except Exception as e:
            self.error = e
        self.elapsed = time.monotonic() - self.started

    def finish(self, timeout=5.0):
        self.thread.join(timeout)
        if self.thread.is_alive():
            pytest.fail("call did not return within %s s (hang)" % timeout)
        return self


def assert_write_fails(p, match="SetItem failed", timeout=5.0):
    call = Call(p.setItem, *WRITE).finish(timeout)
    assert isinstance(call.error, IOError), (call.result, call.error)
    assert match in str(call.error)
    return call


class Gate:
    def __init__(self):
        self.entered = threading.Event()
        self.release = threading.Event()


class Transport:
    """Injected transport answered by the simulator. One operation can be made
    to block or to fail, once."""

    def __init__(self):
        self.sim = burner_sim.BurnerSim(seed=1, freeze=True)
        self.writes = []          # every write that was attempted
        self.reply = b""
        self.gates = {}
        self.all_gates = []
        self.failures = {}

    def block(self, operation):
        gate = self.gates[operation] = Gate()
        self.all_gates.append(gate)
        return gate

    def _hook(self, operation):
        gate = self.gates.pop(operation, None)
        if gate is not None:
            gate.entered.set()
            gate.release.wait(15)
        error = self.failures.pop(operation, None)
        if error is not None:
            raise error

    def flushInput(self):
        self._hook("flush")
        self.reply = b""

    def write(self, data):
        self.writes.append(bytes(data))
        self._hook("write")
        self.reply = self.sim.handle_command(bytes(data)) or b""
        return len(data)

    def read(self, n=1):
        self._hook("read")
        data, self.reply = self.reply[:n], self.reply[n:]
        return data

    def close(self):
        pass

    def setting_writes(self):
        return [w for w in self.writes if not w.startswith(b"Z")]


@pytest.fixture
def injected(make_protocol):   # depends on make_protocol: gates open before stop
    transports = []

    def make(start_thread=True):
        transport = Transport()
        transports.append(transport)
        p = make_protocol(None, "6.99", transport=transport, start_thread=start_thread)
        return transport, p

    yield make
    for transport in transports:
        for gate in transport.all_gates:
            gate.release.set()


def occupy_poll_thread(transport, p):
    """Make the poll thread hang inside a read."""
    gate = transport.block("read")
    p.q.put(("FORCE_GET", frames.FrameZ00, queue.Queue(3)))
    assert gate.entered.wait(5)
    return gate


def drain(p):
    """Return when the poll thread has dealt with everything queued so far."""
    answers = queue.Queue(3)
    p.q.put(("FORCE_GET", frames.FrameZ01, answers))
    assert answers.get(True, 10) is True


def written(sim):
    return [c for c in sim.received_commands if not c.startswith(b"Z")]


# ------------------------------------------------------------------ bounds

def test_write_bounds():
    assert protocol_module.WRITE_EXPIRY == 5.0
    assert protocol_module.SETITEM_WAIT == 10.0
    assert protocol_module.QUEUE_PUT_TIMEOUT == 2.0
    assert protocol_module.WRITE_EXPIRY < protocol_module.SETITEM_WAIT
    # setItem runs on the D-Bus main loop; the default reply timeout is 25 s
    assert protocol_module.QUEUE_PUT_TIMEOUT + protocol_module.SETITEM_WAIT < 20


# ------------------------------------------------------------ link is down

def test_write_while_no_connection_is_refused_and_not_queued(injected):
    transport, p = injected(start_thread=False)
    p._set_connection_state("no_connection", "test")
    call = assert_write_fails(p, match="no connection to the burner", timeout=2)
    assert call.elapsed < 0.5
    assert p.q.qsize() == 0
    assert transport.writes == []


def test_write_without_a_port_is_refused_and_not_queued(injected):
    transport, p = injected(start_thread=False)
    p.ser = None
    assert_write_fails(p, match="no connection to the burner", timeout=2)
    assert p.q.qsize() == 0


def test_validation_still_comes_first_while_down(injected):
    transport, p = injected(start_thread=False)
    p._set_connection_state("no_connection", "test")
    with pytest.raises(ValueError):
        p.setItem("boiler_temp_set", "100000")
    assert p.q.qsize() == 0


# ------------------------------------------------------ queued, never sent

def test_blocked_poll_thread_setitem_returns_and_the_write_is_never_sent(injected, timing):
    # only the cancel protects here: the command does not expire in time
    timing(SETITEM_WAIT=0.5, WRITE_EXPIRY=60.0)
    transport, p = injected()
    gate = occupy_poll_thread(transport, p)
    call = assert_write_fails(p)
    assert call.elapsed < 1.5
    gate.release.set()
    drain(p)
    assert transport.setting_writes() == []


def test_expired_write_is_never_sent(injected, timing):
    timing(SETITEM_WAIT=10.0, WRITE_EXPIRY=0.2)
    transport, p = injected()
    gate = occupy_poll_thread(transport, p)
    call = Call(p.setItem, *WRITE)
    wait_for(lambda: p.q.qsize() == 1, "the write to be queued")
    time.sleep(0.5)                       # past the deadline, caller still waits
    gate.release.set()
    call.finish()
    assert isinstance(call.error, IOError), (call.result, call.error)
    drain(p)
    assert transport.setting_writes() == []


def test_write_queued_before_a_lost_link_is_never_sent(injected):
    """The burner goes silent and answers again while the write waits."""
    transport, p = injected()
    gate = occupy_poll_thread(transport, p)
    call = Call(p.setItem, *WRITE)
    wait_for(lambda: p.q.qsize() == 1, "the write to be queued")
    p._set_connection_state("no_connection", "burner not answering")
    p._set_connection_state("connected", "")
    gate.release.set()
    call.finish()
    assert isinstance(call.error, IOError), (call.result, call.error)
    drain(p)
    assert transport.setting_writes() == []


def test_write_with_an_old_link_generation_is_never_sent(injected):
    transport, p = injected()
    gate = occupy_poll_thread(transport, p)
    call = Call(p.setItem, *WRITE)
    wait_for(lambda: p.q.qsize() == 1, "the write to be queued")
    p._generation += 1                    # what dropping the port does
    gate.release.set()
    call.finish()
    assert isinstance(call.error, IOError), (call.result, call.error)
    drain(p)
    assert transport.setting_writes() == []


def test_caller_gives_up_while_the_input_flush_hangs(injected, timing):
    """The decision to send is taken after everything that can block."""
    timing(SETITEM_WAIT=0.5, WRITE_EXPIRY=60.0)
    transport, p = injected()
    gate = transport.block("flush")
    call = assert_write_fails(p)
    assert call.elapsed < 1.5
    assert gate.entered.is_set()
    gate.release.set()
    drain(p)
    assert transport.setting_writes() == []


def test_setitem_returns_while_the_serial_write_itself_hangs(injected, timing):
    timing(SETITEM_WAIT=0.5, WRITE_EXPIRY=60.0)
    transport, p = injected()
    gate = transport.block("write")
    call = assert_write_fails(p)
    assert call.elapsed < 1.5
    gate.release.set()
    drain(p)
    assert transport.setting_writes() == [WRITE_BYTES]     # once, no retry


# ------------------------------------------------------------ full queue

def test_full_queue_does_not_block_setitem(injected, timing):
    timing(QUEUE_PUT_TIMEOUT=0.2)
    transport, p = injected(start_thread=False)
    p.q = queue.Queue(1)
    p.q.put(("GET", frames.FrameZ00, queue.Queue(3)))
    call = assert_write_fails(p, timeout=3)
    assert call.elapsed < 1.5
    assert p.q.qsize() == 1


def test_full_queue_does_not_block_getitem(injected, timing):
    timing(QUEUE_PUT_TIMEOUT=0.2)
    transport, p = injected(start_thread=False)
    p.q = queue.Queue(1)
    p.q.put(("GET", frames.FrameZ00, queue.Queue(3)))
    call = Call(p.getItem, "boiler_temp").finish(3)
    assert isinstance(call.error, IOError), (call.result, call.error)


# ------------------------------------------------------------ failed writes

@pytest.mark.parametrize("operation", ["write", "read"])
def test_serial_error_on_a_write_keeps_polling(injected, operation):
    transport, p = injected()
    transport.failures[operation] = serial.SerialException("gone")
    assert_write_fails(p)
    assert p.is_alive()
    assert Call(p.getItem, "boiler_temp").finish().result == "58.2"
    assert transport.setting_writes() == [WRITE_BYTES]     # once, no retry


def test_crlf_mode_write_is_refused_and_not_sent(injected):
    transport, p = injected()
    p.frame_term_crlf = True
    for _ in range(protocol_module.FAILURE_THRESHOLD + 1):
        assert_write_fails(p)
    assert transport.writes == []
    # a write that was never sent says nothing about the burner
    assert p.connection_state == "connected"


# ------------------------------------------------------------ simulator

@needs_pty
def test_normal_write_returns_ok(make_protocol, make_sim):
    sim = make_sim()
    p = make_protocol(sim.slave_path, "6.99")
    wait_connected(p)
    assert Call(p.setItem, *WRITE).finish().result == "OK"
    assert written(sim) == [WRITE_BYTES]
    assert sim.table["Z00"][10] == 65


@needs_pty
def test_silent_burner_write_fails_and_polling_continues(make_protocol, make_sim):
    sim = make_sim()
    p = make_protocol(sim.slave_path, "6.99")
    wait_connected(p)
    sim.drop_rate = 1.0
    call = assert_write_fails(p, timeout=protocol_module.SETITEM_WAIT)
    assert call.elapsed < 5
    sim.drop_rate = 0.0
    assert read_until_ok(p, "boiler_temp_min") == "30"
    assert written(sim) == [WRITE_BYTES]                   # once, no retry


@needs_pty
def test_write_while_the_burner_is_silent_is_not_applied_later(make_protocol, make_sim):
    sim = make_sim()
    p = make_protocol(sim.slave_path, "6.99")
    wait_connected(p)
    sim.drop_rate = 1.0
    for name in ["blower_low", "motor_time", "blower_mid"]:
        assert isinstance(Call(p.getItem, name).finish(10).error, IOError)
    assert p.connection_state == "no_connection"
    assert_write_fails(p, match="no connection to the burner", timeout=2)
    sim.drop_rate = 0.0
    assert read_until_ok(p, "boiler_temp_min") == "30"
    assert p.connection_state == "connected"
    assert written(sim) == []
    assert sim.table["Z00"][10] == 60


@needs_pty
def test_write_while_the_port_is_gone_is_not_applied_later(tmp_path, make_protocol, make_sim):
    link = tmp_path / "ttyPELLMON"
    first = make_sim()
    point(link, first.slave_path)
    p = make_protocol(str(link), "6.99")
    wait_connected(p)

    second = make_sim()            # opened before the first closes: another pts number
    first.stop()
    assert isinstance(Call(p.getItem, "motor_time").finish(10).error, IOError)
    assert p.connection_state == "no_connection"
    assert_write_fails(p, match="no connection to the burner", timeout=2)
    assert p.q.qsize() == 0

    point(link, second.slave_path)
    wait_connected(p, timeout=5.0)
    assert read_until_ok(p, "boiler_temp_min") == "30"
    time.sleep(0.5)
    assert written(first) == []
    assert written(second) == []
    assert second.table["Z00"][10] == 60


@needs_pty
def test_write_that_discovers_a_lost_port_is_not_replayed(tmp_path, make_protocol, make_sim):
    link = tmp_path / "ttyPELLMON"
    first = make_sim()
    point(link, first.slave_path)
    p = make_protocol(str(link), "6.99")
    wait_connected(p)

    second = make_sim()
    first.stop()                   # nothing has noticed yet
    assert_write_fails(p)
    point(link, second.slave_path)
    read_until_ok(p, "boiler_temp_min")
    assert p.connection_state == "connected"
    time.sleep(0.5)
    assert written(second) == []


@needs_pty
def test_crlf_chip_write_is_refused(make_protocol, make_sim):
    sim = make_sim(checksum=False, crlf=True)
    p = make_protocol(sim.slave_path, "6.99")
    wait_connected(p)
    assert p.frame_term_crlf is True
    assert_write_fails(p)
    time.sleep(0.5)
    assert written(sim) == []
    assert sim.table["Z00"][10] == 60
