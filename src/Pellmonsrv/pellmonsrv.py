#!/usr/bin/env python3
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

import signal, os, errno, queue, threading, shutil, re
import dbus, dbus.service
from dbus.mainloop.glib import DBusGMainLoop
from gi.repository import GLib, GObject
import logging
import logging.handlers
logger = logging.getLogger('pellMon')
import sys
import configparser
import time
from smtplib import SMTP, SMTP_SSL
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.mime.image import MIMEImage
import argparse
import pwd, grp
from Pellmonsrv.yapsy.PluginManager import PluginManager
from Pellmonsrv.plugin_categories import protocols
from Pellmonsrv import Daemon
import subprocess
import sys, traceback
import urllib.request as urllib
import json
from Pellmonsrv import __file__ as pluginpath
from .database import Database as _Database
from .database import init_keyval_storage
from .database import Keyval_storage
try:
    from version import __version__
except ImportError:
    __version__ = '_dev_'

try:
    from directories import DATADIR, CONFDIR, LOCALSTATEDIR
except ImportError:
    DATADIR = os.path.abspath(os.path.join(os.path.dirname(os.path.realpath(__file__)), '..'))
    CONFDIR = os.path.abspath(os.path.join(os.path.dirname(os.path.realpath(__file__)), '..'))
    LOCALSTATEDIR = os.path.abspath(os.path.join(os.path.dirname(os.path.realpath(__file__)), '..', '..'))

DBUSMAINLOOP = None
daemon_instance = None
conf = None

class dbus_signal_handler(logging.Handler):
    """Emit log messages as a dbus signal"""
    def __init__(self, dbus_service):
        logging.Handler.__init__(self)
        self.dbus_service = dbus_service
    def emit(self, record):
        msg = self.format(record)
        s = json.dumps([{'name':'__event__', 'value':msg}])
        self.dbus_service.changed_parameters(s)

class Database(threading.Thread, _Database):
    def __init__(self):
        threading.Thread.__init__(self)
        init_keyval_storage(conf.keyval_db)
        _Database.__init__(self)
        self.dbus_service = None
        self.values={}
        self.listeners = []
        self.protocols=[]
        self.daemon = True

        # Initialize and activate all plugins of 'Protocols' category
        global manager
        manager = PluginManager(categories_filter={ "Protocols": protocols})
        manager.setPluginPlaces(conf.plugin_dirs)
        manager.raise_on_error = conf.command == 'debug'
        # only enabled plugins may abort startup; a disabled plugin with a missing library must not
        manager.raise_only_for = set(conf.enabled_plugins)
        # disabled plugins are not imported at all (e.g. RaspberryGPIO needs RPi.GPIO, absent off-Pi)
        manager.load_only = set(conf.enabled_plugins)
        manager.collectPlugins()
        activated_plugins = []
        failed_plugins= []
        plugins = {plugin.name : plugin for plugin in manager.getPluginsOfCategory('Protocols')}
        for plugin_name in conf.enabled_plugins:
            if plugin_name in plugins:
                try:
                    plugin = plugins[plugin_name]
                    plugin.plugin_object.activate(conf.plugin_conf[plugin.name], globals(), self)
                    self.protocols.append(plugin)
                    activated_plugins.append(plugin.name)
                except Exception:
                    failed_plugins.append(plugin.name)
                    if conf.command == 'debug':
                        raise
                    else:
                        logger.exception('%s plugin error'%plugin_name)
        if activated_plugins:
            logger.info('Activated plugins: %s'%', '.join(activated_plugins))
        if failed_plugins:
            logger.info('Failed to activate plugins: %s'%', '.join(failed_plugins))
        self.start()

    def __hash__(self):
        return id(self)

    def __eq__(self, other):
        return self is other

    def run(self):
        while True:
            time.sleep(2)
            changed_params = []
            for item_name, item in self.items():
                try:
                    try:
                        value = item.get_text(item.value)
                    except AttributeError:
                        value = item.value
                    if item_name in self.values:
                        if value != self.values[item_name]:
                            changed_params.append({'name':item_name, 'value':value})
                            self.values[item_name] = value
                    else:
                        changed_params.append({'name':item_name, 'value':value})
                        self.values[item_name] = value
                except Exception as e:
                    pass
            if changed_params:
                if self.dbus_service:
                    s = json.dumps(changed_params)
                    self.dbus_service.changed_parameters(s)
                self._notify(changed_params)

    def add_change_listener(self, callback):
        """Register callback(changed_params); it runs on the Database thread and must only enqueue"""
        self.listeners.append(callback)

    def _notify(self, changed_params):
        for callback in list(self.listeners):
            try:
                callback(changed_params)
            except Exception:
                logger.exception('change listener failed')

    def snapshot(self):
        """Return a copy of the last known item values"""
        return dict(self.values)

    def terminate(self):
        for p in self.protocols:
            p.plugin_object.deactivate()
            logger.info('deactivated %s'%p.name)

_SYSTEM_IMAGE_RE = re.compile(r'system[a-z0-9_]*\.svg')

def _valid_system_image(value):
    return isinstance(value, str) and _SYSTEM_IMAGE_RE.fullmatch(value) is not None

# GUI-writable settings: key -> validator. Extension point for further settings.
ALLOWED_SETTINGS = {
    'web.system_image': _valid_system_image,
}

def _plugin_by_name(name):
    """Return the named plugin object, or None when it is not loaded"""
    protos = getattr(getattr(conf, 'database', None), 'protocols', None) or []
    for plugin in protos:
        if getattr(plugin, 'name', None) == name:
            return plugin.plugin_object
    return None

def _ha_plugin():
    """Return the HomeAssistant plugin object, or None when it is not loaded"""
    return _plugin_by_name('HomeAssistant')

def _owm_plugin():
    """Return the Openweathermap plugin object, or None when it is not loaded"""
    return _plugin_by_name('Openweathermap')

def _backup_plugin():
    """Return the Backup plugin object, or None when it is not loaded"""
    return _plugin_by_name('Backup')

def _mqtt_parse(data):
    """Parse a JSON object argument, None when it is not a JSON object"""
    try:
        parsed = json.loads(data)
    except Exception:
        return None
    return parsed if isinstance(parsed, dict) else None

class MyDBUSService(dbus.service.Object):
    """Publish an interface over the DBUS system bus"""
    def __init__(self, bus='SESSION'):
        if bus=='SESSION':
            bus=dbus.SessionBus()
        else:
            bus=dbus.SystemBus()
        bus_name = dbus.service.BusName('org.pellmon.int', bus)
        dbus.service.Object.__init__(self, bus_name, '/org/pellmon/int')

    @dbus.service.method('org.pellmon.int')
    def GetItem(self, param):
        """Get the value for a data/parameter item"""
        if param == 'pellmonsrv_version':
            return __version__
        else:
            return conf.database.get_text(param)

    @dbus.service.method('org.pellmon.int')
    def SetItem(self, param, value):
        """Get the value for a parameter/command item"""
        return conf.database.set_value(param, value)

    @dbus.service.method('org.pellmon.int', out_signature='as')
    def GetDB(self):
        """Get list of all item names"""
        return sorted(conf.database.keys())

    @dbus.service.method(dbus_interface='org.pellmon.int', in_signature='as', out_signature='aa{sv}')
    def GetFullDB(self, tags):
        """Get list of all items with matching tags"""
        def match(requiredtags, existingtags):
            for rt in requiredtags:
                if rt != '' and not rt in existingtags:
                    return False
            return True

        return sorted(
            [ { aname:atype for aname,atype in vars(v).items() if isinstance(atype, str) or isinstance(atype, list)} for k,v in conf.database.items() if hasattr(v,'tags') and match(tags, v.tags)], key=lambda i:i['name']
            )

    @dbus.service.method('org.pellmon.int',out_signature='as')
    def getMenutags(self):
        """Get a sorted list of all tags that make up the menu"""
        menutags = set()
        for itemname, item in conf.database.items():
            try:
                menutags.update(set(item.tags))
            except AttributeError as e:
                pass
        return sorted(list(menutags.difference(set(['All', 'Basic']))))

    @dbus.service.method('org.pellmon.int', in_signature='s', out_signature='s')
    def getPlugins(self, name):
        for plugin in conf.database.protocols:
            template = plugin.plugin_object.getTemplate(name)
            if template:
                return template
        return 'Template not found '+name

    @dbus.service.method('org.pellmon.int', in_signature='s', out_signature='s')
    def GetSetting(self, key):
        """Get a whitelisted GUI setting, empty string when unset"""
        if key not in ALLOWED_SETTINGS:
            logger.warning('rejected settings read for unknown key %s'%key)
            return ''
        if Keyval_storage.keyval_storage is None:
            return ''
        return Keyval_storage.keyval_storage.getval(key, '')

    @dbus.service.method('org.pellmon.int', in_signature='ss', out_signature='b')
    def SetSetting(self, key, value):
        """Store a whitelisted GUI setting after validating the value"""
        if key not in ALLOWED_SETTINGS:
            logger.warning('rejected settings write for unknown key %s'%key)
            return False
        if not ALLOWED_SETTINGS[key](value):
            logger.warning('rejected value %r for setting %s'%(value, key))
            return False
        try:
            Keyval_storage.keyval_storage.writeval(key, str(value))
        except Exception:
            logger.exception('could not store setting %s'%key)
            return False
        return True

    @dbus.service.method('org.pellmon.int', in_signature='', out_signature='s')
    def GetMqttSettings(self):
        """Get the non-secret MQTT settings as JSON, never the password"""
        plugin = _ha_plugin()
        if plugin is None:
            return json.dumps({'available': False})
        try:
            result = plugin.get_settings_dict()
            result.pop('password', None)
            return json.dumps(result)
        except Exception as e:
            logger.error('GetMqttSettings failed: %s'%type(e).__name__)
            return json.dumps({'available': False})

    @dbus.service.method('org.pellmon.int', in_signature='s', out_signature='s')
    def SetMqttSettings(self, data):
        """Validate and apply MQTT settings given as JSON, returns JSON {ok, errors}"""
        plugin = _ha_plugin()
        if plugin is None:
            return json.dumps({'ok': False, 'available': False, 'errors': {}})
        parsed = _mqtt_parse(data)
        if parsed is None:
            return json.dumps({'ok': False, 'errors': {}})
        try:
            return json.dumps(plugin.apply_settings(parsed))
        except Exception as e:
            logger.error('SetMqttSettings failed: %s'%type(e).__name__)
            return json.dumps({'ok': False, 'errors': {}})

    @dbus.service.method('org.pellmon.int', in_signature='', out_signature='s')
    def GetMqttStatus(self):
        """Get the MQTT connection status as JSON"""
        plugin = _ha_plugin()
        if plugin is None:
            return json.dumps({'available': False})
        try:
            return json.dumps(plugin.status_dict())
        except Exception as e:
            logger.error('GetMqttStatus failed: %s'%type(e).__name__)
            return json.dumps({'available': False})

    @dbus.service.method('org.pellmon.int', in_signature='s', out_signature='b')
    def StartMqttTest(self, data):
        """Start a non-blocking MQTT connection test, poll GetMqttTestResult"""
        plugin = _ha_plugin()
        if plugin is None:
            return False
        parsed = _mqtt_parse(data)
        if parsed is None:
            return False
        try:
            return bool(plugin.start_test(parsed))
        except Exception as e:
            logger.error('StartMqttTest failed: %s'%type(e).__name__)
            return False

    @dbus.service.method('org.pellmon.int', in_signature='', out_signature='s')
    def GetMqttTestResult(self):
        """Get the state of the last MQTT connection test as JSON"""
        plugin = _ha_plugin()
        if plugin is None:
            return json.dumps({'state': 'error', 'message': '', 'available': False})
        try:
            return json.dumps(plugin.test_result_dict())
        except Exception as e:
            logger.error('GetMqttTestResult failed: %s'%type(e).__name__)
            return json.dumps({'state': 'error', 'message': ''})

    @dbus.service.method('org.pellmon.int', in_signature='', out_signature='s')
    def GetOwmSettings(self):
        """Get the non-secret Openweathermap settings as JSON, never the API key"""
        plugin = _owm_plugin()
        if plugin is None:
            return json.dumps({'available': False})
        try:
            result = plugin.get_settings_dict()
            result.pop('apikey', None)
            return json.dumps(result)
        except Exception as e:
            logger.error('GetOwmSettings failed: %s'%type(e).__name__)
            return json.dumps({'available': False})

    @dbus.service.method('org.pellmon.int', in_signature='s', out_signature='s')
    def SetOwmSettings(self, data):
        """Validate and apply Openweathermap settings given as JSON, returns JSON {ok, errors}"""
        plugin = _owm_plugin()
        if plugin is None:
            return json.dumps({'ok': False, 'available': False, 'errors': {}})
        parsed = _mqtt_parse(data)
        if parsed is None:
            return json.dumps({'ok': False, 'errors': {}})
        try:
            return json.dumps(plugin.apply_settings(parsed))
        except Exception as e:
            logger.error('SetOwmSettings failed: %s'%type(e).__name__)
            return json.dumps({'ok': False, 'errors': {}})

    @dbus.service.method('org.pellmon.int', in_signature='', out_signature='s')
    def GetOwmStatus(self):
        """Get the Openweathermap fetch status as JSON"""
        plugin = _owm_plugin()
        if plugin is None:
            return json.dumps({'available': False})
        try:
            return json.dumps(plugin.status_dict())
        except Exception as e:
            logger.error('GetOwmStatus failed: %s'%type(e).__name__)
            return json.dumps({'available': False})

    @dbus.service.method('org.pellmon.int', in_signature='', out_signature='s')
    def GetBackupSettings(self):
        """Get the Backup settings as JSON"""
        plugin = _backup_plugin()
        if plugin is None:
            return json.dumps({'available': False})
        try:
            return json.dumps(plugin.get_settings_dict())
        except Exception as e:
            logger.error('GetBackupSettings failed: %s'%type(e).__name__)
            return json.dumps({'available': False})

    @dbus.service.method('org.pellmon.int', in_signature='s', out_signature='s')
    def SetBackupSettings(self, data):
        """Validate and apply Backup settings given as JSON, returns JSON {ok, errors}"""
        plugin = _backup_plugin()
        if plugin is None:
            return json.dumps({'ok': False, 'available': False, 'errors': {}})
        parsed = _mqtt_parse(data)
        if parsed is None:
            return json.dumps({'ok': False, 'errors': {}})
        try:
            return json.dumps(plugin.apply_settings(parsed))
        except Exception as e:
            logger.error('SetBackupSettings failed: %s'%type(e).__name__)
            return json.dumps({'ok': False, 'errors': {}})

    @dbus.service.method('org.pellmon.int', in_signature='', out_signature='s')
    def GetBackupStatus(self):
        """Get the Backup status (last result, next run, archives) as JSON"""
        plugin = _backup_plugin()
        if plugin is None:
            return json.dumps({'available': False})
        try:
            return json.dumps(plugin.status_dict())
        except Exception as e:
            logger.error('GetBackupStatus failed: %s'%type(e).__name__)
            return json.dumps({'available': False})

    @dbus.service.method('org.pellmon.int', in_signature='', out_signature='s')
    def StartBackup(self):
        """Start a backup now, returns JSON {ok, reason}"""
        plugin = _backup_plugin()
        if plugin is None:
            return json.dumps({'ok': False, 'available': False, 'reason': ''})
        try:
            return json.dumps(plugin.start_now())
        except Exception as e:
            logger.error('StartBackup failed: %s'%type(e).__name__)
            return json.dumps({'ok': False, 'reason': ''})

    @dbus.service.method('org.pellmon.int', in_signature='', out_signature='s')
    def TestBackupFolder(self):
        """Check that the backup folder can be written, returns JSON {ok, reason, free_bytes}"""
        plugin = _backup_plugin()
        if plugin is None:
            return json.dumps({'ok': False, 'available': False, 'reason': ''})
        try:
            return json.dumps(plugin.test_folder())
        except Exception as e:
            logger.error('TestBackupFolder failed: %s'%type(e).__name__)
            return json.dumps({'ok': False, 'reason': ''})

    @dbus.service.method('org.pellmon.int', in_signature='s', out_signature='s')
    def PreviewBackup(self, name):
        """Read the whitelisted manifest of one archive, returns JSON"""
        plugin = _backup_plugin()
        if plugin is None:
            return json.dumps({'ok': False, 'available': False, 'reason': ''})
        try:
            return json.dumps(plugin.preview_backup(str(name)))
        except Exception as e:
            logger.error('PreviewBackup failed: %s'%type(e).__name__)
            return json.dumps({'ok': False, 'reason': ''})

    @dbus.service.method('org.pellmon.int', in_signature='s', out_signature='s')
    def StartRestore(self, name):
        """Start restoring one archive in the background, returns JSON {ok, reason}"""
        plugin = _backup_plugin()
        if plugin is None:
            return json.dumps({'ok': False, 'available': False, 'reason': ''})
        try:
            return json.dumps(plugin.start_restore(str(name)))
        except Exception as e:
            logger.error('StartRestore failed: %s'%type(e).__name__)
            return json.dumps({'ok': False, 'reason': ''})

    @dbus.service.method('org.pellmon.int', in_signature='', out_signature='s')
    def AckRestoreResult(self):
        """Mark the last restore result as shown"""
        plugin = _backup_plugin()
        if plugin is None:
            return json.dumps({'ok': False, 'available': False})
        try:
            return json.dumps(plugin.ack_restore_result())
        except Exception as e:
            logger.error('AckRestoreResult failed: %s'%type(e).__name__)
            return json.dumps({'ok': False})

    #@dbus.service.signal(dbus_interface='org.pellmon.int', signature='aa{sv}')
    @dbus.service.signal(dbus_interface='org.pellmon.int', signature='s')
    def changed_parameters(self, message):
        pass

class Poller(threading.Thread):
    def __init__(self, ev, period):
        threading.Thread.__init__(self)
        self.ev = ev
        self.period = period
        self.daemon = True
        self.running = True
        self.start()
        self.timesync_wait = 0

    def stop(self):
        self.running = False
        self.ev.set()

    def run(self):
        """Poll data defined in conf.pollData and update the RRD database with the responses"""
        logger.debug('handlerTread started by signal handler')
        global conf
        if not conf.polling:
            return
        while getattr(self, 'running', True):
            try:
                itemlist=[]
                self.ev.wait()
                if not getattr(self, 'running', True):
                    break
                lastupdate = {}
                
                for data in conf.pollData:
                    value = 'U'
                    try:
                        # 'special cases' handled here, name starting with underscore are not polled from the protocol 
                        if data['name'][0] == '_':
                            if data['name'] == '_logtick':
                                value = str(conf.tickcounter)
                            else:
                                value = 'U'
                        else:
                            try:
                                value = conf.database[data['name']].value
                                try:
                                    if 'COUNTER'  in data['ds_type'] or 'DERIVE' in data['ds_type']:
                                        value = str(int(value))
                                    else:
                                        value = str(float(value))
                                except ValueError:
                                    # write 'undefined' if data is not numeric
                                    logger.info('invalid value for %s: %s'%(data['name'], value))
                                    value = 'U'
                            except KeyError:
                                # write 'undefined' to noexistent data points
                                value = 'U'
                            # when a counter is updated with a smaller value than the previous one, rrd thinks the counter has wrapped
                            # either at 32 or 64 bits, which leads to a huge spike in the counter if it really didn't
                            # To prevent this we write an undefined value before an update that is less than the previous
                            if 'COUNTER' in data['ds_type']:
                                try:
                                    if int(value) < int(conf.lastupdate[data['name']]):
                                        value = 'U'
                                except:
                                    pass
                    except IOError:
                        #logger.info('IOError: %s,  Trying Z01...'%str(e))
#                        import traceback
#                        traceback.print_exc()
                        try:
                            # Strange fix for stange problem with some scotte burners
                            conf.database['oxygen_regulation'].value
                        except Exception as e:
                            # no traceback: this repeats for every data item while the
                            # burner is unreachable, and the log is not rotated
                            logger.warning('error in retry for %s: %s'%(data['name'], e))
                    except Exception:
                        logger.exception('error polling %s'%data['name'])
                        
                    itemlist.append(value)
                    lastupdate[data['name']] = value
                s=':'.join(itemlist)

                if int(time.time()) > conf.lastupdate_time+1 or self.timesync_wait > 10:
                    if self.timesync_wait == 11:
                        logger.info('gave up waiting for timesync, continuing')
                        self.timesync_wait = 99
                    RRD_command = ['/usr/bin/rrdtool', 'update', conf.db, "%u:"%(int(time.time()))+s]
                    with restore_lock:
                        for attempt in range(3):
                            cmd = subprocess.Popen(RRD_command, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                            out, err = cmd.communicate()
                            # rrdtool update uses a non-blocking lock, so it fails while a graph/fetch has the file open
                            if cmd.returncode and b'could not lock' in err:
                                time.sleep(0.5)
                            else:
                                break
                        if not cmd.returncode:
                            conf.lastupdate = lastupdate
                        else:
                            logger.info('rrdtool update %s failed with, %s, %s'%(RRD_command[3], out.decode('utf-8', errors='replace').rstrip('\n'), err.decode('utf-8', errors='replace').rstrip('\n')))
                else:
                    self.timesync_wait += 1
                    
            except Exception:
                logger.exception('error in polling')
            time.sleep(1)
            self.ev.clear()


def read_lastupdate(db_path):
    """Return (lastupdate_time, {ds_name: value}) parsed from `rrdtool lastupdate`"""
    s = subprocess.check_output(['rrdtool', 'lastupdate', db_path])
    l = s.decode('utf-8', errors='replace').split('\n')
    if len(l) < 3:
        return int(time.time()), {}
    items = l[0].split()
    values = l[2].split()
    if not values:
        return int(time.time()), {}
    try:
        lastupdate_time = int(values[0].strip(':'))
    except ValueError:
        lastupdate_time = int(time.time())
    values = values[1::]
    return lastupdate_time, dict(zip(items, values))

def handle_settings_changed(item, oldvalue, newvalue, itemtype):
    """ Called by the protocols when they detect that a setting has changed """
    if itemtype == 'parameter':
        logline = """Parameter '%s' changed from '%s' to '%s'"""%(item, oldvalue, newvalue)
        logger.info(logline)
        conf.tickcounter=int(time.time())
        if conf.email and 'parameter' in conf.emailconditions:
            sendmail(logline)
    if itemtype == 'mode':
        logline = """'%s' changed from '%s' to '%s'"""%(item, oldvalue, newvalue)
        logger.info(logline)
        conf.tickcounter=int(time.time())
        if conf.email and 'mode' in conf.emailconditions:
            sendmail(logline)
    if itemtype == 'alarm':
        logline = """'%s' state went from '%s' to '%s'"""%(item, oldvalue, newvalue)
        logger.info(logline)
        conf.tickcounter=int(time.time())
        if conf.email and 'alarm' in conf.emailconditions:
            sendmail(logline)

_copy_lock = threading.Lock()
# Held by the Backup plugin while it swaps in a restored RRD/settings DB; the Poller update
# and copy_db take it so nothing writes the files mid-swap.
restore_lock = threading.Lock()

def copy_db(direction='store'):
    """Copy db to nvdb or nvdb to db depending on direction, returns True if copied"""
    if direction=='store' and getattr(conf, 'restore_done', False):
        logger.info('RRD sync skipped: a restore replaced the database, the server restarts with it')
        return False
    if not _copy_lock.acquire(False):
        logger.debug('copy already in progress, skipping')
        return False
    try:
        if direction=='store':
            src, dst = conf.db, conf.nvdb
        else:
            src, dst = conf.nvdb, conf.db
        with restore_lock:
            shutil.copy(src, dst)
        if direction=='store':
            logger.debug('copied %s to %s'%(src, dst))
        else:
            logger.info('copied %s to %s'%(src, dst))
        return True
    except Exception:
        logger.exception('copy %s to %s failed'%(src, dst))
        return False
    finally:
        _copy_lock.release()

def db_copy_thread():
    """Run periodically at db_store_interval to call copy_db""" 
    try:
        copy_db('store')
    except Exception:
        logger.exception('unexpected error in db_copy_thread')
    ht = threading.Timer(conf.db_store_interval, db_copy_thread)
    ht.setDaemon(True)
    ht.start()

def sigterm_handler(signum, frame=None):
    """Handles SIGTERM and SIGINT, initiating graceful shutdown"""
    logger.info('Signal %d received, initiating graceful shutdown...', signum)
    # Flush RRD database if using non-volatile storage copy
    if conf and getattr(conf, 'polling', False) and getattr(conf, 'nvdb', None) != getattr(conf, 'db', None):
        try:
            if copy_db('store'):
                logger.info('RRD database synced to %s', conf.nvdb)
        except Exception:
            logger.exception('Error saving RRD database during shutdown')
    # Stop poller thread
    try:
        target_daemon = globals().get('daemon_instance')
        if target_daemon and hasattr(target_daemon, 'poller') and target_daemon.poller:
            target_daemon.poller.stop()
    except Exception:
        pass
    # Quit GLib main loop to allow run() to terminate
    try:
        if DBUSMAINLOOP is not None:
            DBUSMAINLOOP.quit()
    except Exception:
        pass
    # Clean up pidfile
    try:
        target_daemon = globals().get('daemon_instance')
        if target_daemon:
            target_daemon.delpid()
    except Exception:
        pass
    

def sendmail(msg, wait=2, followup=True):
    ht = threading.Timer(wait, sendmail_thread, args=(msg, followup))
    ht.start()

def sendmail_thread(msg, followup):
    try:
        username = conf.emailusername 
        password = conf.emailpassword

        # Create message container.
        msgRoot = MIMEMultipart('related')
        msgRoot['Subject'] = conf.emailsubject
        msgRoot['From'] = conf.emailfromaddress
        msgRoot['To'] = conf.emailtoaddress

        if conf.email_graph and conf.port:
            graphlines = '&lines='+conf.email_graphlines if conf.email_graphlines else ''
            if conf.email_followup and not followup:
                align = 'center'
                timespan = conf.email_followup*2
            else:
                align = 'right'
                timespan = conf.email_timespan
                
            fd = urllib.urlopen("http://localhost:%s%s/graph?width=%u&height=%u&timespan=%u&legends=yes&bgcolor=ffffff%s&align=%s"%(conf.port, conf.webroot, conf.email_width, conf.email_height, timespan, graphlines, align))
            img = fd.read()

            msgImg = MIMEImage(img, 'png')
            msgImg.add_header('Content-ID', '<image1>')
            msgImg.add_header('Content-Disposition', 'inline', filename='graph.png')
            imagehtml = '<img src="cid:image1">'
        else:
            imagehtml = ''
            msgImg = None

        if conf.email_mode == 'html':
            # Create the body of the message.
            html = """\
            <p>%s<br/>
            %s
            </p>
            """%(msg,imagehtml)
            message = MIMEText(html, 'html')
        else:
            message = MIMEText(msg)
        msgRoot.attach(message)
        if msgImg:
            msgRoot.attach(msgImg)

        if conf.emailauth == 'TLS':
            mailserver = SMTP(conf.emailserver)
            mailserver.starttls()
        else: 
            mailserver = SMTP_SSL(conf.emailserver)

        mailserver.login(conf.emailusername, conf.emailpassword)
        mailserver.sendmail(msgRoot['From'], msgRoot['To'].split(","), msgRoot.as_string())
        mailserver.quit()
        logger.info('status email sent')
    except Exception as e:
        logger.info('error trying to send email')
        logger.info(str(e))
    if followup and conf.email_followup:
        sendmail('Pellmon status followup', conf.email_followup, False)

class MyDaemon(Daemon):
    """ Run after double fork with start, or directly with debug argument"""
    def sigterm_handler(self, signum, frame=None):
        logger.info('Signal %d received, initiating graceful shutdown...', signum)
        # Flush RRD database if using non-volatile storage copy
        if conf and getattr(conf, 'polling', False) and getattr(conf, 'nvdb', None) != getattr(conf, 'db', None):
            try:
                if copy_db('store'):
                    logger.info('RRD database synced to %s', conf.nvdb)
            except Exception:
                logger.exception('Error saving RRD database during shutdown')
        # Stop poller thread
        try:
            if hasattr(self, 'poller') and self.poller:
                self.poller.stop()
        except Exception:
            pass
        # Quit GLib main loop to allow run() to terminate
        try:
            if DBUSMAINLOOP is not None:
                DBUSMAINLOOP.quit()
        except Exception:
            pass
        # Clean up pidfile
        try:
            self.delpid()
        except Exception:
            pass

    def run(self):
        def periodic_signal_handler(signum, frame):
            """Periodic signal handler. Start pollThread to do the work"""
            self.pollevent.set()

        def sigterm_handler(signum, frame):
            logger.info('Signal %d received, initiating graceful shutdown...', signum)
            # Flush RRD database if using non-volatile storage copy
            if conf.polling and conf.nvdb != conf.db:
                try:
                    if copy_db('store'):
                        logger.info('RRD database synced to %s', conf.nvdb)
                except Exception:
                    logger.exception('Error saving RRD database during shutdown')
            # Stop poller thread
            try:
                if hasattr(self, 'poller') and self.poller:
                    self.poller.stop()
            except Exception:
                pass
            # Quit GLib main loop to allow run() to terminate
            try:
                if DBUSMAINLOOP is not None:
                    DBUSMAINLOOP.quit()
            except Exception:
                pass
            # Clean up pidfile
            try:
                self.delpid()
            except Exception:
                pass

        self.sigterm_handler = sigterm_handler
        global logger, DBUSMAINLOOP, daemon_instance
        daemon_instance = self
        logger = logging.getLogger('pellMon')
        logger.info('starting PellMon')
        logger.info('Looking for plugins in %s', ', '.join(conf.plugin_dirs))

        # Load all plugins of 'protocol' category.
        conf.database = Database()
        try:
            if conf.USER:
                drop_privileges(conf.USER, conf.GROUP)
        except:
            pass

        # DBUS needs the GObject main loop, this way it seems to work...
        # GObject.threads_init() is not needed in newer PyGObject versions
        dbus.mainloop.glib.threads_init()    
        DBUSMAINLOOP = GLib.MainLoop()
        DBusGMainLoop(set_as_default=True)
        conf.myservice = MyDBUSService(conf.dbus)
        conf.database.dbus_service = conf.myservice
        
        # Add a handler that signals log messages over dbus
        dh = dbus_signal_handler(conf.myservice)
        formatter = logging.Formatter('%(asctime)s - %(levelname)s - %(message)s')
        dh.setFormatter(formatter)
        logger.addHandler(dh)

        # Create RRD database if does not exist
        if conf.polling:
            if not os.path.exists(conf.nvdb):
                try:
                    subprocess.run(conf.RrdCreateCommand, check=True)
                    logger.info('Created rrd database: '+conf.RrdCreateString)
                except Exception:
                    logger.exception('failed to create rrd database: %s'%conf.RrdCreateString)

            # If nvdb is different from db, copy nvdb to db
            if conf.nvdb != conf.db:
                copy_db('restore')
                # Create and start db_copy_thread to store db at regular interval
                ht = threading.Timer(conf.db_store_interval, db_copy_thread)
                ht.setDaemon(True)
                ht.start()

            # Get the latest values for all data sources in the database
            conf.lastupdate_time, conf.lastupdate = read_lastupdate(conf.db)

        # Create SIGTERM signal handler
        signal.signal(signal.SIGTERM, sigterm_handler)
        signal.signal(signal.SIGINT, sigterm_handler)
        self.pollevent = threading.Event()
        self.poller = Poller(self.pollevent, conf.poll_interval)

        # Create poll_interval periodic signal handler
        signal.signal(signal.SIGALRM, periodic_signal_handler)
        logger.debug('created signalhandler')
        signal.setitimer(signal.ITIMER_REAL, 2, conf.poll_interval)
        logger.debug('started timer')
        # Execute glib main loop to serve DBUS connections
        DBUSMAINLOOP.run()

        # glib main loop has quit, this should not happen
        logger.info("ending, what??")
        
# plugins that are loaded even when missing from [enabled_plugins]
ALWAYS_LOADED_PLUGINS = ('HomeAssistant', 'Openweathermap', 'Backup')

class config:
    """Contains global configuration, parsed from the .conf file"""
    def __init__(self, filename):

        self.enabled_plugins = []
        self.plugin_conf={}
        self.polling=False
        self.email=False
        self.port = None
        self.unreadable_conffiles = []

        global logger
        logger = logging.getLogger('pellMon')

        # remembered for the Backup plugin (it archives them)
        self.conf_file = filename
        self.config_dir = None

        # Load the configuration file
        # no interpolation: config values contain '%' (e.g. DS:%s:DERIVE:%u:0:U)
        parser = configparser.ConfigParser(interpolation=None)
        parser.optionxform=str
        try:
            parser.read(filename)
        except:
            sys.stderr.write('config file %s unreadable\n'%filename)

        try:
            config_dir = parser.get('conf', 'config_dir')
            self.config_dir = config_dir
            for root, dirs, files in os.walk(config_dir):
                for name in files:
                    if os.path.splitext(name)[1] == '.conf':
                        f = os.path.join(root, name)
                        try:
                            parser.read(f)
                        except:
                            self.unreadable_conffiles.append(f)
                            sys.stderr.write('config file %s unreadable\n'%f)
        except configparser.NoOptionError:
            pass
        except configparser.MissingSectionHeaderError:
            sys.stderr.write('section header [Conf] not found in %s\n'%f)
        except:
            sys.stderr.write('error reading config file\n')

        self.polling=True

        # create logger
        # default to INFO: DEBUG logs every serial frame, which fills the log and wears an SD card
        loglevels = {'info':logging.INFO, 'debug':logging.DEBUG}
        logger.setLevel(logging.INFO)
        try:
            loglevel = parser.get('conf', 'loglevel')
        except (configparser.NoSectionError, configparser.NoOptionError):
            loglevel = None
        if loglevel is not None:
            if loglevel.lower() in loglevels:
                logger.setLevel(loglevels[loglevel.lower()])
            else:
                logger.warning('invalid loglevel %r in [conf], using info (valid values: info, debug)'%loglevel)
        # create file handler for logger
        try:
            self.logfile = parser.get('conf', 'logfile')
            try:
                logdir = os.path.dirname(self.logfile)
                mkdir_p(logdir)
            except Exception as e:
                logger.warning('could not create log directory for %s: %s'%(self.logfile, e))
            fh = logging.handlers.WatchedFileHandler(self.logfile)
        except Exception as e:
            logger.warning('could not open logfile %s: %s, logging to stderr'%(getattr(self, 'logfile', '?'), e))
            fh = logging.StreamHandler()

        # create formatter and add it to the handlers
        formatter = logging.Formatter('%(asctime)s - %(levelname)s - %(message)s')
        fh.setFormatter(formatter)
        # add the handlers to the logger
        logger.addHandler(fh)
        if self.unreadable_conffiles:
            logger.info('Unreadable config files: %s'%', '.join(self.unreadable_conffiles))
        try:
            # Get the enabled plugins list
            plugins = parser.items("enabled_plugins")
            for key, plugin_name in plugins:
                self.enabled_plugins.append(plugin_name)
                self.plugin_conf[plugin_name] = {}
                try:
                    plugin_conf = parser.items('plugin_%s'%plugin_name)
                    for key, value in plugin_conf:
                        self.plugin_conf[plugin_name][key] = value
                except:
                    # No plugin config found
                    pass
        except configparser.NoSectionError:
            pass
        # HomeAssistant, Openweathermap and Backup are always loaded: they stay idle until
        # enabled on the web page, and older installs have an enabled_plugins.conf
        # that predates them
        for plugin_name in ALWAYS_LOADED_PLUGINS:
            if plugin_name not in self.enabled_plugins:
                self.enabled_plugins.append(plugin_name)
                self.plugin_conf[plugin_name] = {}
                try:
                    for key, value in parser.items('plugin_%s'%plugin_name):
                        self.plugin_conf[plugin_name][key] = value
                except configparser.NoSectionError:
                    pass

        try:
            # Data to write to the rrd
            pollvalues = parser.items("pollvalues")
        except configparser.NoSectionError:
            pass

        try:
            # rrd database datasource names
            rrd_ds_names = parser.items("rrd_ds_names")
        except configparser.NoSectionError:
            pass

        try:
            # Optional rrd data type definitions
            rrd_ds_types = parser.items("rrd_ds_types")
        except configparser.NoSectionError:
            pass

        # Make a list of data to poll, in the order they appear in the rrd database
        self.pollData = []
        ds_types = {}
        pollItems = {}
        self.item_to_ds_name = {}
        try:
            for key, value in pollvalues:
                pollItems[key] = value
            for key, value in rrd_ds_names:
                ds_types[key] = "DS:%s:GAUGE:%u:U:U"

            for key, value in rrd_ds_types:
                if key in ds_types:
                    ds_types[key] = value
                else:
                    logger.info('error in [rrd_ds_types]: %s missing from [rrd_ds_names]'%key)
                    raise KeyError

            for key, value in rrd_ds_names:
                try:
                    self.pollData.append({'key':key, 'name':pollItems[key], 'ds_name':value, 'ds_type':ds_types[key]})
                except KeyError:
                    self.pollData.append({'key':key, 'name':'_undefined', 'ds_name':value, 'ds_type':'DS:%s:GAUGE:%u:U:U'})
                    logger.debug('error in [pollvalues]: %s missing, written as undefined'%key)

            for d in self.pollData:
                self.item_to_ds_name[d['name']] = d['ds_name']
        except:
            logger.info('invalid database definition, data polling not possible')
            self.polling = False

        # The RRD database
        try:
            self.db = parser.get('conf', 'database')
        except:
            self.db = '/tmp/pellmon_rrd_database.db'

        # The persistent RRD database
        try:
            self.nvdb = parser.get('conf', 'persistent_db') 
        except:
            if self.polling:
                self.nvdb = self.db
        try:
            self.db_store_interval = int(parser.get('conf', 'db_store_interval'))
        except:
            self.db_store_interval = 3600

        try: 
            self.poll_interval = int(parser.get('conf', 'pollinterval'))
        except:
            logger.info('Invalid poll_interval setting, using 10s')
            self.poll_interval = 10

        logger.debug('Polling is %s'%('on' if self.polling else 'off'))

        if self.polling:
            # Build a command string to create the rrd database
            self.RrdCreateCommand = ['rrdtool', 'create', self.nvdb, '--step', '%u'%self.poll_interval]
            for item in self.pollData:
                self.RrdCreateCommand.append(item['ds_type'] % (item['ds_name'], self.poll_interval*4))
            self.RrdCreateCommand += ["RRA:AVERAGE:0.1:1:20000",
                                      "RRA:AVERAGE:0.1:10:20000",
                                      "RRA:AVERAGE:0.1:100:20000",
                                      "RRA:AVERAGE:0.1:1000:20000"]
            # Human readable form, for log output
            self.RrdCreateString = ' '.join(self.RrdCreateCommand)

        # dict to hold known recent values of db items
        self.dbvalues = {} 

        # count every parameter and mode change so rrd can draw a tick mark when that happens
        self.tickcounter = int(time.time())
        
        try:
            self.emailusername = parser.get('email', 'username')
            self.emailpassword = parser.get('email', 'password')
            self.emailfromaddress = parser.get('email', 'from')
            self.emailtoaddress = parser.get('email', 'to')
            self.emailsubject = parser.get('email', 'subject')
            self.emailserver = parser.get('email', 'server')
            self.emailconditions = parser.get('email', 'conditions')
            self.email=True
        except:
            self.email=False
        try:
            self.emailauth = parser.get('email', 'auth')
        except:
            self.emailauth = 'TLS'

        try:
            self.port = parser.get('conf', 'port')
        except:
            self.port = None
        try:
            self.webroot = parser.get('conf', 'webroot')
        except:
            self.webroot = ""
        if self.webroot[-1:] == '/':
            self.webroot = self.webroot[:-1]
        if len(self.webroot)>=1 and self.webroot[0] != '/':
            self.webroot='/'+self.webroot
        try:
            self.email_mode = parser.get('email', 'mode')
        except:
            self.email_mode = 'text'
        try:
            graphsize = parser.get('email', 'graphsize')
            self.email_width = int(graphsize.split('x')[0])
            self.email_height = int(graphsize.split('x')[1])
            self.email_graph = True
        except:
            self.email_graph = False
        try:
            self.email_timespan = int(parser.get('email', 'graphtimespan'))
        except:
            self.email_timespan = 3600
        try:
            graphlines = parser.get('email', 'graphlines').split(',')
            self.email_graphlines = ','.join([line['name'] for line in self.pollData if line['key'] in graphlines])
        except:
            self.email_graphlines = None
        try:
            self.email_followup = int(parser.get('email', 'followup'))
        except:
            self.email_followup = None

        try:
            self.keyval_db = parser.get('conf', 'settings_db')
        except:
            try:
                self.keyval_db = os.path.join(os.path.dirname(self.db), 'pellmon_settings.db')
            except (AttributeError, TypeError):
                self.keyval_db = '/tmp/pellmon_settings.db'
            try:
                mkdir_p(os.path.dirname(self.keyval_db))
            except OSError as e:
                logger.warning('could not create settings directory %s: %s'%(os.path.dirname(self.keyval_db), e))

        self.plugin_dirs = []
        try:
            plugin_dirs = parser.get('plugin_settings', 'plugin_dirs').split('\n')
            self.plugin_dirs += [p.lstrip(' \t').rstrip(' \t') for p in plugin_dirs if p]
        except (configparser.NoSectionError, configparser.NoOptionError) as e:
            logger.debug('no plugin_dirs setting: %s'%str(e))
            pass
        except Exception:
            logger.exception('invalid setting for plugin_dirs')

def getgroups(user):
    gids = [g.gr_gid for g in grp.getgrall() if user in g.gr_mem]
    gid = pwd.getpwnam(user).pw_gid
    gids.append(grp.getgrgid(gid).gr_gid)
    return gids
    
def drop_privileges(uid_name='nobody', gid_name='nogroup'):
    if os.getuid() != 0:
        # We're not root so don't do anything
        return

    # Get the uid/gid from the name
    running_uid = pwd.getpwnam(uid_name).pw_uid
    running_gid = grp.getgrnam(gid_name).gr_gid

    #Set the new uid/gid
    os.setgid(running_gid)
    try:
        # Set supplementary group privileges
        gids = getgroups(uid_name)
        os.setgroups(gids)
    except:
        # Can live without it for testing purposes
        pass
    os.setuid(running_uid)

    # Set umask
    old_umask = os.umask(0o033)

def mkdir_p(path):
    try:
        os.makedirs(path)
    except OSError as exc: # Python >2.5
        if exc.errno == errno.EEXIST and os.path.isdir(path):
            pass
        else: raise

def check_data_dirs(conf):
    """Verify data folders are usable. Exit 1 if PELLMON_REQUIRE_DATADIR=1, else warn."""
    dirs = []
    for path in (conf.db, conf.keyval_db, getattr(conf, 'logfile', None)):
        if path:
            d = os.path.dirname(path)
            if d and d not in dirs:
                dirs.append(d)
    problems = []
    for d in dirs:
        try:
            mkdir_p(d)
        except OSError as e:
            problems.append('%s (%s)'%(d, e))
            continue
        if not os.access(d, os.W_OK | os.X_OK):
            problems.append(d)
    for f in (conf.db, conf.keyval_db):
        if os.path.exists(f) and not os.access(f, os.R_OK | os.W_OK):
            problems.append(f)
    if not problems:
        return True
    uid = os.getuid() if hasattr(os, 'getuid') else 'unknown'
    msg = ('pellmonsrv: data directory %s is not writable by uid %s. In Docker run "docker compose up" '
           'so pellmon-init can fix ownership, or run "chown -R 999:999 $PELLMON_DATA_DIR" on the host.'
           %(', '.join(problems), uid))
    if os.environ.get('PELLMON_REQUIRE_DATADIR') == '1':
        logger.error(msg)
        sys.stderr.write(msg + '\n')
        sys.exit(1)
    logger.warning(msg)
    sys.stderr.write(msg + '\n')
    return False

#########################################################################################



def run():
    daemon = MyDaemon()
    commands = {
        'start':daemon.start,
        'stop':daemon.stop,
        'restart':daemon.restart,
        'debug':daemon.run}

    parser = argparse.ArgumentParser(prog='pellmonsrv')
    parser.add_argument('command', choices=commands, help="With debug argument pellmonsrv won't daemonize")
    parser.add_argument('-P', '--PIDFILE', default='/tmp/pellmonsrv.pid', help='Full path to pidfile')
    parser.add_argument('-U', '--USER', help='Run as USER')
    parser.add_argument('-G', '--GROUP', default='nogroup', help='Run as GROUP')
    parser.add_argument('-C', '--CONFIG', default=None, help='Full path to config file')
    parser.add_argument('-D', '--DBUS', default='SESSION', choices=['SESSION', 'SYSTEM'], help='which bus to use, SESSION is default')
    parser.add_argument('-p', '--PLUGINDIR', default='-', help='Full path to plugin directory')
    parser.add_argument('-O', '--OLDPLUGINDIR', default='-', help='Transfer settings from the old plugin directory if exists')
    parser.add_argument('-V', '--version', action='version', version='%(prog)s version '+__version__)
    args = parser.parse_args()
    if args.PLUGINDIR == '-':
        args.PLUGINDIR = os.path.join(os.path.dirname(pluginpath), 'plugins')

    if args.CONFIG is not None:
        config_file = args.CONFIG
    else:
        config_file = os.path.join(CONFDIR, 'pellmon.conf')
    # Init global configuration from the conf file
    global conf
    conf = config(config_file)
    conf.dbus = args.DBUS
    conf.plugin_dirs.append(args.PLUGINDIR)
    conf.old_plugin_dir = args.OLDPLUGINDIR
    #conf.datadir = DATADIR
    #conf.plugin_datadir = os.path.join(DATADIR, 'plugins')

    if args.USER:
        conf.USER = args.USER
    if args.GROUP:
        conf.GROUP = args.GROUP

    check_data_dirs(conf)

    if conf.polling:
        dbfile = conf.db
        dbdir = os.path.dirname(dbfile)
        mkdir_p(dbdir)
        logdir = os.path.dirname(conf.logfile)
        if args.USER:
            uid = pwd.getpwnam(args.USER).pw_uid
            gid = grp.getgrnam(args.GROUP).gr_gid
            os.chown(logdir, uid, gid)
            if os.path.isfile(conf.logfile):
                os.chown(conf.logfile, uid, gid)
            os.chown(dbdir, uid, gid)
            if os.path.isfile(dbfile):
                os.chown(dbfile, uid, gid)
            if os.path.isfile(conf.keyval_db):
                os.chown(conf.keyval_db, uid, gid)

    # must be be set before calling daemon.start
    daemon.pidfile = args.PIDFILE

    conf.command = args.command

    commands[args.command]()

if __name__ == "__main__":
    run()

