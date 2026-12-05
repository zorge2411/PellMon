# -*- coding: utf-8 -*-
"""
    Copyright (C) 2013  Anders Nylund

    This program is free software: you can redistribute it and/or modify
    it under the terms of the GNU General Public License as published by
    the Free Software Foundation, either version 2 of the License, or
    (at your option) any later version.

    This program is distributed in the hope that it will be useful,
    but WITHOUT ANY WARRANTY; without even the implied warranty of
    MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
    GNU General Public License for more details.

    You should have received a copy of the GNU General Public License
    along with this program.  If not, see <http://www.gnu.org/licenses/>.
"""

from threading import Lock
from logging import getLogger 
import os
import time
import queue
import threading
import serial
from .enumerations import dataEnumerations
from .transformations import dataTransformations
logger = getLogger('pellMon')

# Number of consecutive give-ups (each is one attempt plus one retry) after
# which the burner is considered unreachable.
FAILURE_THRESHOLD = 3

# While unreachable, at most one real poll is attempted per this many seconds
# (a probe); every other read fails immediately. Without this each read of a
# stale frame would burn a full poll+retry timeout (~2 s), so the daemon's item
# loop would take minutes and the state change would reach the UI far too late.
PROBE_INTERVAL = 10.0

# Seconds between attempts to open the serial port while it is not open (not
# there yet, or lost). A replugged adapter is picked up within this time.
REOPEN_INTERVAL = 5.0

# With the port open, reopen it once no_connection has lasted this long: a safety
# net for a handle that went stale without an error. Brief silence is normal
# (median dropout in a long running installation: 23 s), so this is not shorter.
SILENCE_REOPEN_AFTER = 60.0

# With chipversion=auto the caller registers its items once, so it waits for the
# first connection attempt to finish (see wait_for_version). A silent burner takes
# about 9 s (one second per probe); this is the limit if the attempt hangs.
START_WAIT = 15.0

# Write safety: a write changes how the burner runs, so it is sent soon after it
# was requested or not at all, and it is never retried.

# A write the poll thread has not started to send within this many seconds is
# dropped. Shorter than SETITEM_WAIT, so there is time left to get the reply.
WRITE_EXPIRY = 5.0

# Longest time setItem waits for the poll thread. setItem runs on the D-Bus main
# loop, so this and QUEUE_PUT_TIMEOUT together must stay well below the D-Bus
# reply timeout (about 25 s).
SETITEM_WAIT = 10.0

# Longest time to wait for room in the command queue (only full if the poll
# thread is far behind or stuck).
QUEUE_PUT_TIMEOUT = 2.0

# Everything that means "the serial link failed"
IO_ERRORS = (serial.SerialException, OSError)
try:
    import termios
except ImportError:  # not available on Windows
    pass
else:
    # raised by flushInput on a lost device; not a subclass of OSError
    IO_ERRORS += (termios.error,)

# (checksum, frame_term_crlf, log message), in the order detection tries them
LINK_MODES = (
    (True, False, 'Connected'),
    (False, False, 'Connected with protocol checksums turned off'),
    (False, True, 'Connected with protocol checksums turned off and crlf on'),
)

CONNECTED = 'connected'
NO_CONNECTION = 'no_connection'
DEMO = 'demo'

class WriteCommand:
    """One write on its way from a caller to the poll thread.

    claim() (poll thread, just before the bytes leave) and cancel() (caller,
    giving up) exclude each other: a cancelled write is never sent. The lock is
    not held during the serial I/O, so cancel() never blocks on a stuck port."""

    def __init__(self, frame, generation):
        self.frame = frame                  # address and value, no checksum
        self.generation = generation        # link the write was requested on
        self.deadline = time.monotonic() + WRITE_EXPIRY
        self.lock = threading.Lock()
        self.cancelled = False
        self.sent = False
        self.reply = queue.Queue(1)         # answered once by the poll thread

    def claim(self, protocol):
        """Mark as sent and return True, if it may still be sent."""
        with self.lock:
            if (self.cancelled or time.monotonic() > self.deadline
                    or self.generation != protocol._generation):
                return False
            self.sent = True
            return True

    def cancel(self):
        """Stop an unsent write. Returns True if it had been sent already."""
        with self.lock:
            self.cancelled = True
            return self.sent

    def wait(self, timeout):
        """Return the reply, or None if there is none within timeout."""
        try:
            return self.reply.get(timeout=timeout)
        except queue.Empty:
            return None

class Protocol(threading.Thread):
    """Provides read/write functions for parameters/measurement data 
    for a bio comfort pellet burner connected through rs232"""
    
    def __init__(self, device, version_string, transport=None, start_thread=True):   
        """Initialize the protocol and database according to given version

        With a serial device the poll thread opens the port and detects the
        protocol, so construction does not wait for the burner and does not
        fail when the port is missing."""
        threading.Thread.__init__(self)
        self.dummyDevice = False
        self.checksum = True
        self.frame_term_crlf = False
        self.device = device
        self.ser = None
        # Connection state, published by the plugin as burner_connection items
        self.connection_state = CONNECTED
        self.connection_reason = ''
        self.on_connection_change = None
        self._conn_lock = threading.Lock()
        self._consecutive_failures = 0
        self._last_probe = 0.0
        # True when this object opens (and reopens) the device itself
        self._real_port = False
        self._auto_version = False
        self._version_known = False     # auto: the item list matches the chip
        self._no_version_frame = False  # auto: chip older than 4.99
        # set when the first attempt to open the port and detect has ended
        self._start_done = threading.Event()
        self._stop_event = threading.Event()
        self._generation = 0          # counts lost links; queued writes die with theirs
        self._detect_pending = False
        self._open_error = None
        self._last_open_attempt = float('-inf')
        self._silent_since = 0.0
        if transport is not None:
            self.device = device if device else repr(transport)
            self.ser = transport
            self.dataBase = self.createDataBase('6.99' if not version_string else version_string)
            self.q = queue.Queue(300)
            self.daemon = True
            if start_thread:
                self.start()
            return

        if device is None:
            # Demo mode: no serial port configured, values are simulated
            self.dummyDevice = True
            self.connection_state = DEMO
            self.connection_reason = 'no serialport is configured, values are simulated'
            self.dataBase = self.createDataBase('6.99')
            return

        self._real_port = True
        # Nothing is known about the burner until it has answered
        self.connection_state = NO_CONNECTION
        self.connection_reason = 'waiting for the burner on %s' % device
        self._auto_version = not version_string or version_string == 'auto'
        if self._auto_version:
            # item names until the burner reports its version
            self.dataBase = self.createDataBase('6.99')
        else:
            logger.info('chip version from config: %s'%version_string)
            self.dataBase = self.createDataBase(version_string)

        # message queue, used to send frame polling commands to pollThread
        self.q = queue.Queue(300)

        # Create and start poll_thread
        self.daemon = True
        self.start()

    def getDataBase(self):
        return self.dataBase  

    def wait_for_version(self):
        """Wait for the first connection attempt, at most START_WAIT seconds.

        Call before building anything from getDataBase(). Returns False only with
        chipversion=auto when the version is still unknown, so that the database
        is the 6.99 default: no port, no answer, or the attempt did not finish.
        Returns at once for a pinned version, demo mode and injected transports."""
        if not self._auto_version:
            return True
        self._start_done.wait(START_WAIT)
        return self._version_known

    def _set_connection_state(self, state, reason):
        """Change the connection state; the callback fires once per transition."""
        with self._conn_lock:
            if state == self.connection_state and reason == self.connection_reason:
                return
            changed = state != self.connection_state
            self.connection_state = state
            self.connection_reason = reason
            if changed and state == NO_CONNECTION:
                # a burner that stops answering is a lost link too, even while
                # the port stays open
                self._generation += 1
            callback = self.on_connection_change
        if not changed:
            return
        if state == NO_CONNECTION:
            self._last_probe = time.time()
            self._silent_since = time.monotonic()
            logger.warning('burner connection state: %s (%s)', state, reason)
        else:
            logger.info('burner connection state: %s (%s)', state, reason)
        if callback is not None:
            try:
                callback(state, reason)
            except Exception:
                logger.exception('connection state callback failed')

    def _probe_due(self):
        """True if a real poll may be attempted while the burner is unreachable."""
        with self._conn_lock:
            if self.connection_state != NO_CONNECTION:
                return True
            now = time.time()
            if now - self._last_probe >= PROBE_INTERVAL:
                self._last_probe = now
                return True
            return False

    def _notify_result(self, ok):
        """Feed the outcome of a real device poll into the state machine."""
        if self.dummyDevice:
            return
        if ok and self._real_port and self.ser is None:
            return      # answered before the port was lost; the link is down now
        with self._conn_lock:
            if ok:
                self._consecutive_failures = 0
                give_up = False
            else:
                self._consecutive_failures += 1
                give_up = self._consecutive_failures >= FAILURE_THRESHOLD
        if ok:
            self._set_connection_state(CONNECTED, '')
        elif give_up:
            self._set_connection_state(NO_CONNECTION, 'burner not answering on %s' % self.device)
                
    def getItem(self, param, raw=False): 
        """Read data/parameter value"""
        if self.dummyDevice:
            return '1234'
        if self._real_port and self.ser is None:
            raise IOError(0, 'no connection to the burner')
        #logger.debug('getitem')
        dataparam=self.dataBase[param]
        if hasattr(dataparam, 'frame'):
            ok=True
            # If the frame containing this data hasn't been read recently
            # or if the specific index has been written after the frame was last read
            # or if the specific index has just been written (might still give old value when read
            # so a retry should do a new poll)
            # then re-read
            writeTime = dataparam.frame.indexWriteTime[dataparam.index]
            readTime = dataparam.frame.readtime
            if time.time()-readTime > 8.0 or writeTime>readTime or time.time()-writeTime < 4.0:
                if not self._probe_due():
                    raise IOError(0, 'no connection to the burner')
                try:
                    responseQueue = queue.Queue(3)
                    try:  # Send "read parameter value" message to pollThread
                        if writeTime>readTime or time.time()-writeTime < 4.0:
                            kind = "FORCE_GET"
                        else:
                            kind = "GET"
                        self.q.put((kind, dataparam.frame, responseQueue), timeout=QUEUE_PUT_TIMEOUT)
                        try:  # and wait for a response                 
                            ok=responseQueue.get(True, 5)
                        except queue.Empty:
                            ok=False
                            logger.debug('GetItem: Response timeout')
                    except queue.Full:
                        ok=False
                        logger.info('Getitem: MessageQueue full')
                except Exception:
                    logger.exception('Getitem: Create responsequeue failed') 
                    ok=False
                # only real device polls drive the state machine
                self._notify_result(bool(ok))
            if (ok):
                if dataparam.decimals == -1: # not a number, return as is
                    return dataparam.frame.get(dataparam.index)
                else:
                    value = dataparam.frame.get(dataparam.index)
                    try:
                        return dataEnumerations[param][int(value)]
                    except (KeyError, ValueError, IndexError, TypeError):                        
                        try:
                            formatStr="{:0."+str(dataparam.decimals)+"f}"
                            data = formatStr.format( float(value) / pow(10, dataparam.decimals)  )
                            try:
                                if not raw:
                                    data = dataTransformations[param].decode(value)
                            except (KeyError, ValueError, TypeError, AttributeError):
                                pass
                            return data
                        except (ValueError, TypeError):
                            raise IOError(0, "Getitem result is not a number")
            else:
                raise IOError(0, "GetItem failed")
        else: 
            raise IOError(0, "A command can't be read") 

    def setItem(self, param, s, raw=False):
        """Write a parameter/command.

        Returns the string 'OK' on success. Never returns device reply text.
        Raises ValueError for local validation failures (not a number, out of
        range, not a setting) and IOError if the link is down, the device
        rejected the write or it did not answer. The raw device reply is only
        written to the log.

        Returns within QUEUE_PUT_TIMEOUT + SETITEM_WAIT. After an IOError the
        write is not sent later; if it was already on the wire, whether the
        burner applied it is unknown."""
        try:
            if not raw:
                s = dataTransformations[param].encode(s)
        except (KeyError, ValueError, TypeError, AttributeError):
            pass
        if self.dummyDevice:
            return 'OK'
        dataparam=self.dataBase[param]
        if not hasattr(dataparam, 'address'):
            logger.warning('setItem %s: not a setting value', param)
            raise ValueError('Not a setting value')
        try:
            value=float(s)
        except (ValueError, TypeError):
            logger.warning('setItem %s: %r is not a number', param, s)
            raise ValueError('not a number')
        if not (value >= dataparam.min and value <= dataparam.max):
            logger.warning('setItem %s: value %r out of range %s..%s', param, s, dataparam.min, dataparam.max)
            raise ValueError("Expected value "+str(dataparam.min)+".."+str(dataparam.max))
        # Read the generation before the state: a link lost in between then
        # makes the command stale. Nothing is queued while the link is down.
        generation = self._generation
        if self.ser is None or self.connection_state == NO_CONNECTION:
            logger.warning('setItem %s: not written, no connection to the burner', param)
            raise IOError(0, 'no connection to the burner')
        command = None
        try:
            if hasattr(dataparam, 'frame'):
                # Save time when this index was written
                dataparam.frame.indexWriteTime[dataparam.index] = time.time()
            if hasattr(dataparam, 'decimals'):
                decimals = dataparam.decimals
            else:
                decimals = 0
            s=("{:0>4.0f}".format(value * pow(10, decimals)))
            # Send "write parameter value" message to pollThread
            command = WriteCommand(dataparam.address + s, generation)
            self.q.put(("PUT", command, command.reply), timeout=QUEUE_PUT_TIMEOUT)
            response = command.wait(SETITEM_WAIT)
        except queue.Full:
            logger.warning('setItem %s: not written, command queue full', param)
            raise IOError(0, 'SetItem failed: command queue full')
        except Exception as e:
            if command is not None:
                command.cancel()
            logger.exception('Unexpected error in setItem: %s', e)
            raise IOError(0, 'SetItem failed')
        if response is None:
            if command.cancel():
                logger.warning('setItem %s: no reply in time, the burner may or may not have applied it', param)
            else:
                logger.warning('setItem %s: not written, the poll thread did not get to it in time', param)
            raise IOError(0, 'SetItem failed: no answer')
        # Only "no answer" says anything about connectivity; a rejection is still
        # an answer. A write that was never sent says nothing.
        if command.sent:
            self._notify_result(response != "No answer")
        if command.sent and response == self.addCheckSum('OK'):
            logger.info('Parameter %s = %s'%(param,s))
            return 'OK'
        logger.warning('setItem %s rejected or unanswered, raw reply %r', param, response)
        raise IOError(0, 'SetItem failed: device rejected write or did not answer')
            
    def createDataBase(self, version_string):
        """return a dictionary of parameters supported on version_string"""
        from .datamap import dataBaseMap 
        db={}
        for param_name in dataBaseMap:
            mappings = dataBaseMap[param_name]
            for supported_versions in mappings: 
                if version_string >= supported_versions[0] and version_string < supported_versions[1]:
                    db[param_name] = mappings[supported_versions]
        return db   

    def stop(self, timeout=3.0):
        """End the poll thread and release the serial port."""
        self._stop_event.set()
        if self.is_alive() and threading.current_thread() is not self:
            self.join(timeout)
        # normally the poll thread has done this already
        self._close_port()
        if not self.dummyDevice:
            self._fail_pending()

    def run(self):
        """Run as thread. Waits on queue self.q for frame read / parameter write commands, responds in an
        other queue received with the command.

        For a serial device this thread alone opens, closes and uses the port,
        and it must never die: nothing else would reconnect."""
        logger.debug('thred run')
        while not self._stop_event.is_set():
            try:
                if self._real_port:
                    if self.ser is None:
                        self._try_reopen()
                    elif (self.connection_state == NO_CONNECTION
                          and time.monotonic() - self._silent_since >= SILENCE_REOPEN_AFTER):
                        self._drop_port('burner silent on %s, reopening the port' % self.device)
                try:
                    commandqueue = self.q.get(timeout=1.0)
                except queue.Empty:
                    continue
                logger.debug('got command')
                self._execute(commandqueue)
            except Exception:
                logger.exception('poll thread error')
                self._stop_event.wait(1.0)
        self._start_done.set()
        self._close_port()
        self._fail_pending()

    # ------------------------------------------------------------ port handling
    def _open_port(self):
        """Return an open serial.Serial for self.device, or None."""
        # exclusive: lock the port so that no other tool can write to the burner meanwhile
        s = serial.Serial(exclusive=True, write_timeout=2)
        s.port     = self.device
        s.baudrate = 9600
        s.parity   = 'N'
        s.rtscts   = False
        s.xonxoff  = False
        s.timeout  = 1
        try:
            s.open()
        except IO_ERRORS + (ValueError,) as e:
            message = str(e)
            # log once per distinct failure, not on every retry
            if message != self._open_error:
                logger.error("Could not open serial port %s: %s", self.device, message)
                self._open_error = message
            self._set_connection_state(NO_CONNECTION,
                                       'serial port %s cannot be opened: %s' % (self.device, message))
            return None
        self._open_error = None
        logger.info('Serial port %s opened (%s)', self.device, os.path.realpath(self.device))
        return s

    def _close_port(self):
        port = self.ser
        if port is None:
            return
        if self._real_port:
            self.ser = None
        try:
            port.close()
        except IO_ERRORS:
            logger.debug('error while closing the serial port', exc_info=True)

    def _try_reopen(self):
        """Open the port if an attempt is due, then detect the protocol. Never raises."""
        now = time.monotonic()
        if now - self._last_open_attempt < REOPEN_INTERVAL:
            return
        self._last_open_attempt = now
        try:
            # nothing queued while there was no port may reach the new one
            self._fail_pending()
            port = self._open_port()
            if port is None:
                return
            # values read before the link was lost must not be served again
            self._reset_frames()
            with self._conn_lock:
                self._consecutive_failures = 0
            self.ser = port
            self._last_probe = 0.0
            self._detect(at_start=not self._start_done.is_set())
            self._silent_since = time.monotonic()
        except Exception as e:
            logger.exception('opening the serial port failed')
            self._drop_port('serial port %s cannot be used: %s' % (self.device, e))
        finally:
            self._start_done.set()

    def _drop_port(self, reason):
        """Give up the current link: close the port and fail all waiting commands."""
        self._close_port()
        with self._conn_lock:
            self._generation += 1
        self._detect_pending = False
        # state first, so a caller that wakes up sees the link as down
        self._set_connection_state(NO_CONNECTION, reason)
        self._fail_pending()

    def _fail_pending(self):
        """Answer every queued command as failed; none of them is sent."""
        while True:
            try:
                command = self.q.get_nowait()
            except queue.Empty:
                return
            command[2].put(self._failure_answer(command[0]))

    def _failure_answer(self, kind):
        # getItem takes any true value as success, so a read must answer False
        return "No answer" if kind == "PUT" else False

    def _reset_frames(self):
        """Frame objects are module level singletons: forget what they hold."""
        from . import frames
        for frame in vars(frames).values():
            if isinstance(frame, Frame):
                frame.readtime = 0.0
                frame.indexWriteTime = [0.0] * len(frame.dataDef)

    def _detect(self, at_start=False):
        """Find the checksum and CRLF settings, and with chipversion=auto the version.

        Poll thread only: talks to the port directly (using the command queue here
        would make the thread wait for itself). Returns True if the burner answered;
        otherwise the default settings are restored and detection stays pending.

        at_start is the attempt wait_for_version waits for. It takes longer, which
        no read can afford: callers of getItem only wait 5 s."""
        from .datamap import dataBaseMap
        version_param = dataBaseMap['version'][('4.99', 'zzzz')]
        # a frame that every chip version has
        common = dataBaseMap['power'][('0000', 'zzzz')].frame
        if not self._auto_version or self._no_version_frame:
            frames = (common,)
        elif at_start:
            # the version frame twice, as one reply may get lost; then see if
            # this is a chip that answers but has no version frame
            frames = (version_param.frame, version_param.frame, common)
        else:
            frames = (version_param.frame,)
        self._detect_pending = True
        version = None
        try:
            for frame in frames:
                found = self._find_link_mode(frame)
                if found is not None:
                    break
            if found is not None and self._auto_version:
                # after the common frame, ask for the version once more
                if frame is version_param.frame or self._read_frame(version_param.frame):
                    text = version_param.frame.get(version_param.index).strip()
                    if text[:1].isdigit():
                        version = text
                    self._no_version_frame = False
                elif at_start or self._no_version_frame:
                    version = '4.00'    # chips without the version frame
                    self._no_version_frame = True
                    logger.info("can't read the chip version, assuming 4.00")
        except IO_ERRORS as e:
            logger.error('Serial communication error: %s', e)
            self._drop_port('serial port %s lost: %s' % (self.device, e))
            return False
        if found is None:
            logger.info('Not connected? Check the cables')
            return False
        self._detect_pending = False
        if version is not None:
            self._use_version(version)
        logger.info(found)
        with self._conn_lock:
            self._consecutive_failures = 0
        # after the database, so nobody sees the link up with the wrong items
        self._set_connection_state(CONNECTED, '')
        return True

    def _find_link_mode(self, frame):
        """Poll frame with each of LINK_MODES. Keeps the settings that got an
        answer and returns its log message, or restores the defaults."""
        found = None
        try:
            for checksum, crlf, message in LINK_MODES:
                if self._stop_event.is_set():
                    break
                self.checksum = checksum
                self.frame_term_crlf = crlf
                if self._read_frame(frame):
                    found = message
                    break
        finally:
            # a fallback that got no answer must not stick
            if found is None:
                self.checksum = True
                self.frame_term_crlf = False
        return found

    def _read_frame(self, frame):
        """Poll frame once with the current settings, True if it parsed."""
        line = self._exchange(self._poll_string(frame), frame.getLength(self))
        return bool(line) and frame.parse(line, self)

    def _use_version(self, version):
        """chipversion=auto: build the database for the version of the chip."""
        database = self.createDataBase(version)
        # items built from the old database are not rebuilt after start-up
        if self._start_done.is_set() and set(database) != set(self.dataBase):
            logger.warning('chip version %s was read after start-up: restart PellMon '
                           'so that the item list matches it', version)
        self.dataBase = database
        self._version_known = True
        logger.info('chip version detected as: %s'%version)

    # ------------------------------------------------------------ commands
    def _poll_string(self, frame):
        sendFrame = self.addCheckSum(frame.pollFrame)
        if self.frame_term_crlf:
            sendFrame += '\r\n'
        return sendFrame

    def _exchange(self, send, length):
        """Send one command and return up to length characters of reply."""
        self.ser.flushInput()
        logger.debug('serial write '+send)
        self.ser.write(send.encode('latin-1'))
        line = self.ser.read(length).decode('latin-1')
        logger.debug('serial read '+line)
        return line

    def _execute(self, commandqueue):
        """Run one queued command. Its response queue is answered in every case."""
        kind = commandqueue[0]
        result = self._failure_answer(kind)
        try:
            if self.ser is not None:
                if kind == "PUT":
                    result = self._put(commandqueue[1])
                else:
                    result = self._get(kind, commandqueue[1])
        except IO_ERRORS as e:
            logger.error('Serial communication error: %s', e)
            # an injected transport is kept: there is nothing to reopen
            if self._real_port:
                self._drop_port('serial port %s lost: %s' % (self.device, e))
        finally:
            commandqueue[2].put(result)

    def _put(self, command):
        """Send a WriteCommand once, return the reply or "No answer"."""
        if self.frame_term_crlf:
            # These old versions don't answer a write, so it cannot be confirmed
            logger.warning('write %s refused: not supported in CRLF mode', command.frame)
            return "No answer"
        s = self.addCheckSum(command.frame)
        self.ser.flushInput()
        # decided here, after everything that can block before the bytes leave
        if not command.claim(self):
            logger.info('dropping stale write %s', command.frame)
            return "No answer"
        logger.debug('serial write'+s)
        self.ser.write(s.encode('latin-1'))
        line = self.ser.read(3 if self.checksum else 2).decode('latin-1')
        logger.debug('serial read'+line)
        if line:
            return line
        logger.info('No answer')
        return "No answer"

    def _get(self, kind, frame):
        """Poll a frame (one retry), return True if it holds fresh data."""
        if self._detect_pending:
            # the burner has not answered on this link yet
            detected = self._detect()
            # With a pinned version detection has just polled with every setting.
            # With auto a chip may lack the version frame: poll the wanted one too.
            if self.ser is None or not (detected or self._auto_version):
                return False
        # This frame could have been read recently by a previous queued read request, so check again if it's necessary to read
        if kind != "FORCE_GET" and time.time()-frame.readtime <= 8.0:
            return True
        # the same bytes are used for the first attempt and the retry
        sendFrame = self._poll_string(frame)
        for attempt in (1, 2):
            line = ""
            try:
                line = self._exchange(sendFrame, frame.getLength(self))
            except IO_ERRORS:
                raise
            except Exception:
                logger.exception('Unexpected error during serial communication')
            if line:
                logger.debug('Got answer, parsing')
                if frame.parse(line, self):
                    if self._detect_pending:
                        # auto: it answers although detection gave up, so try
                        # once more to read the version
                        self._detect()
                        self._detect_pending = False
                    return self.ser is not None
            else:
                logger.debug('Timeout')
            if attempt == 1:
                logger.debug('Retrying')
        logger.info('Timeout again, give up and return fail')
        return False

    def addCheckSum(self, s):
        if not self.checksum:
            return s
        else:
            if isinstance(s, bytes):
                s = s.decode('latin-1')
            x=0;
            logger.debug('addchecksum:')
            for c in s: x=x^ord(c)
            rs=s+chr(x)
            logger.debug(rs)
            return rs

    def checkCheckSum(self, s):
        x=0;
        if self.checksum:
            if isinstance(s, bytes):
                s = s.decode('latin-1')
            for c in s: 
                x=x^ord(c)
        return x

class Frame:
    """Handle parsing of response strings to the different frame formats, and 
    provide thread safe get data function"""
    
    def __init__(self, dd, frame):
        self.mutex=Lock()
        self.dataDef=dd 
        self.pollFrame=frame
        self.readtime=0.0
        self.indexWriteTime = [0.0]*len(self.dataDef)
        self.frameLength=0
        for i in self.dataDef:
            self.frameLength += i
    
    def getLength(self, protocol):
        if protocol.checksum:
            return self.frameLength+1
        else:
            if protocol.frame_term_crlf:
                return self.frameLength + 2
            else:
                return self.frameLength

    def parse(self, s, protocol):
        logger.debug('Check checksum in parse '+s)
        if protocol.checkCheckSum(s):
            logger.debug('Parse: checksum error on response message: ' + s)
            return False
        logger.debug('Checksum OK')
        if s==protocol.addCheckSum('E1'):
            logger.debug('Parse: response message = E1, data does not exist')    
            return False
        if s==protocol.addCheckSum('E0'):
            logger.debug('Parse: response message = E0, checksum fail')  
            return False                        
        index=0
        if self.getLength(protocol) == len(s):
            logger.debug('Correct length')
            with self.mutex:
                self.data=[]
                self.readtime=time.time()
                logger.debug("reset readtime")
                for i in self.dataDef:
                    index2=index+i
                    self.data.append(s[index:index2])
                    index=index2
            logger.debug('Return True from parser')
            return True
        else:
            logger.debug("Parse: wrong length "+str(len(s))+', expected '+str(self.getLength(protocol)))
            return False
        
    def get(self, index):
        with self.mutex:
            data=self.data[index]
        return data
    

