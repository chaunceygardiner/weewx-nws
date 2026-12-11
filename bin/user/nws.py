#!/usr/bin/python3
# Copyright 2020-2026 by John A Kline <john@johnkline.com>
#
# This program is free software; you can redistribute it and/or
# modify it under the terms of the GNU General Public License
# as published by the Free Software Foundation; either version 2
# of the License, or (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program; if not, write to the Free Software
# Foundation, Inc., 51 Franklin Street, Fifth Floor, Boston, MA  02110-1301, USA.

"""The nws extension fetches nws one-hour and twelve-hour forecasts (and alertrs) for a station's location (as identified by lat/long].

See the README for installation and usage.
"""
import configobj
import datetime
import json
import logging
import os.path
import re
import requests
import sys
import threading
import time

from dateutil import tz
from dateutil.parser import parse

from enum import Enum
from dataclasses import dataclass
from typing import Any, Dict, Iterator, List, Optional, Tuple

import weedb
import weewx
import weewx.units
import weeutil.rsyncupload
import weeutil.logger

from weeutil.weeutil import timestamp_to_string
from weeutil.weeutil import to_bool
from weeutil.weeutil import to_float
from weeutil.weeutil import to_int
from weewx.engine import StdService
from weewx.cheetahgenerator import SearchList

# nwsicons is `user.nwsicons` under weewxd, where WEEWX_ROOT/bin is on the
# path.  Run nws.py directly -- which the README and the utilities page both
# document -- and sys.path[0] IS bin/user, so there is no `user` package and
# the flat name is the only one that resolves.
#
# Which arm wins depends on whether ANY `user` package is importable, not on
# how nws.py was started: a PYTHONPATH naming the parent of an installed
# WeeWX `user` package (docs/utilities.md tells users to export exactly that)
# makes the first arm succeed and bind the INSTALLED nwsicons.py.  That is
# right for weewxd and for --test-service; it is a trap only for a test run,
# where it would quietly exercise the installed copy instead of the repo's.
# tests/test_nwsicons.py asserts the two resolve to one module for that
# reason.
#
# This stays LOUD: a genuinely missing nwsicons.py fails both imports and the
# second ImportError propagates, and a syntax error inside it raises
# SyntaxError, which this does not catch at all.
try:
    import user.nwsicons as nwsicons
except ImportError:
    import nwsicons  # type: ignore[no-redef]

log = logging.getLogger(__name__)

WEEWX_NWS_VERSION = "6.1.4"

def reraise_if_terminate(e: BaseException) -> None:
    """weewxd stops by raising Terminate from its SIGTERM signal handler --
    inside whatever the main thread is executing at that instant.  Every
    broad exception handler on a main-thread path (NWS.__init__ runs at
    engine startup; saveForecastsToDB and its helpers run every
    END_ARCHIVE_PERIOD) must call this first and hand the exception back,
    or weewx cannot shut down.

    Asked of the class weewxd's own main loop catches, as the running
    weewxd defines it: in sys.modules['__main__'] when weewxd.py runs as a
    script, in sys.modules['weewxd'] under the console script.  (Importing
    weewxd here would run it again and make a second class.)  Not by name --
    a library's class called Terminate is not the shutdown.  Where neither
    module defines one (weectl report run) nothing can raise it, and
    nothing is re-raised."""
    for name in ('__main__', 'weewxd'):
        cls = getattr(sys.modules.get(name), 'Terminate', None)
        if isinstance(cls, type) and issubclass(cls, BaseException) and isinstance(e, cls):
            raise e

if sys.version_info < (3, 9):
    raise weewx.UnsupportedFeature(
        "weewx-nws requires Python 3.9 or later, found %s.%s" % (sys.version_info[0], sys.version_info[1]))

if weewx.__version__ < "5":
    raise weewx.UnsupportedFeature(
        "WeeWX 5 is required, found %s" % weewx.__version__)

# Schema for nws database (nws.sdb).
table = [
    ('dateTime',         'INTEGER NOT NULL'), # When forecast/alert was inserted.
    ('interval',         'INTEGER NOT NULL'), # Always 60 for one-hour,  720 for twelve-hour, 0 for alerts
    ('latitude',         'STRING NOT NULL'),  # The latitude used to request the forecast
    ('longitude',        'STRING NOT NULL'),  # The longitude used to request the forecast
    ('usUnits',          'INTEGER NOT NULL'),
    ('generatedTime',    'INTEGER NOT NULL'), # When forecast was generated (NWS updateTime)
                                              # For alerts, holds effective (issued)
    ('number',           'INTEGER NOT NULL'),
    ('name',             'STRING'),           # For alerts, holds event name (e.g., Heat Advisory)
    ('startTime',        'FLOAT'),            # For alerts, holds onset -- NULLABLE, because
                                              # NWS does not always say when an event begins
                                              # (see endTime).  Always set on a forecast.
    ('expirationTime',   'FLOAT'),            # For alerts, null for others.
    ('id',               'STRING'),           # For alerts, holds the id of the alert, null for others
    ('endTime',          'FLOAT'),            # For alerts, holds ends -- NULLABLE for the same
                                              # reason as startTime.  NWS always says when it
                                              # SPOKE (sent/effective/expires: 356 of 356 in a
                                              # national sample) and not always when the WEATHER
                                              # starts or stops (onset null in 3, ends in 23).
                                              # Those are stored as the nothing it sent, never
                                              # as a message time wearing an event's name.
                                              # Always set on a forecast.
    ('isDaytime',        'INTEGER NOT NULL'),
    ('outTemp',          'FLOAT NOT NULL'),   # Needs to be converted.  NWS temperature
                                              # missing NWS temperatureUnit, which is always "F"
    ('outTempTrend',     'STRING'),           # NWS temperatureTrend
    ('pop',              'INTEGER'),          # probabilityOfPercipitation, percent, always? null for 12-hour, alerts
    ('dewpoint',         'FLOAT'),            # In celsius from NWS, converted to F, null for 12-hour, alerts
    ('outHumidity',      'INTEGER'),          # percent, null for 12-hour, alerts
    ('windSpeed',        'FLOAT'),            # NWS windSpeed "2 to 9 mph" or "9 mph"
    ('windSpeed2',       'FLOAT'),            # 2nd speed if NWS windSpeed of "2 to 9 mph" form.
    ('windDir',          'FLOAT'),            # NWS windDirection
    ('iconUrl',          'STRING NOT NULL'),  # NWS icon
    ('shortForecast',    'STRING'),           # For alerts, holds the headline -- NULLABLE since
                                              # 6.1.3: CAP makes a headline optional.  Always set
                                              # on a forecast.
    ('detailedForecast', 'STRING'),           # For alerts, holds the description
    ('instruction',      'STRING'),           # For alerts only, holds instructions, null for others
    ('sent',             'FLOAT'),            # For alerts, holds the sent date, null for others.
    ('status',           'STRING'),           # For alerts, holds the status of the alert, null for others
    ('messageType',      'STRING'),           # For alerts, holds the category of the alert, null for others
    ('category',         'STRING'),           # For alerts, holds the severity of the alert, null for others
    ('severity',         'STRING'),           # For alerts, holds the messageType of the alert, null for others
    ('certainty',        'STRING'),           # For alerts, holds the certainty of the alert, null for others
    ('urgency',          'STRING'),           # For alerts, holds the urgency of the alert, null for others
    ('sender',           'STRING'),           # For alerts, holds the sender of the alert, null for others
    ('senderName',       'STRING'),           # For alerts, holds the senderName of the alert, null for others
    ('nwsHeadline',      'STRING'),           # For alerts, holds the NWSheadline, null for others (and sometimes null for alerts (e.g. test alerts)
    ('areaDesc',         'STRING'),           # For alerts, the areas covered, ';' separated ("Presque Isle; Alpena"), null for others
    ('response',         'STRING'),           # For alerts, CAP's recommended action (Shelter, Evacuate, Prepare, Execute,
                                              # Avoid, Monitor, Assess, AllClear, None), null for others
    ('parameters',       'STRING'),           # For alerts, NWS's whole parameters object as JSON -- VTEC, NWSheadline, and
                                              # on some storm warnings maxWindGust, maxHailSize and the like.  Kept whole
                                              # because most of what it can carry had not been seen in the feed when
                                              # this was added (6.1.2).  Null for others.
    ]

schema = {
    'table'         : table,
}

class ForecastType(Enum):
    ONE_HOUR    = 1
    TWELVE_HOUR = 2
    ALERTS      = 3

@dataclass
class Forecast:
    interval        : int # 0 for ALERTS, 60 for ONE_HOUR, 720 for TWELVE_HOUR
    latitude        : str
    longitude       : str
    usUnits         : int
    generatedTime   : int # When forecast was generated.  For alerts hold effective.
    number          : int # For alerts, numbered from 0 as parsed from the XML
    name            : Optional[str] # For alerts, holds event name (e.g., Heat Advisory)
    # Optional, and only ever None on an ALERT: NWS need not say when an event
    # begins or ends.  Always set on a forecast.  See the schema comments.
    startTime       : Optional[float]  # For alerts, holds onset
    expirationTime  : Optional[float]  # Only for alerts, null for others.
    id              : Optional[str]    # Only for alerts, null for others.
    endTime         : Optional[float]  # For alerts, holds ends
    isDaytime       : int
    outTemp         : float
    outTempTrend    : Optional[str]
    pop             : Optional[int]
    dewpoint        : Optional[float]
    outHumidity     : Optional[int]
    windSpeed       : Optional[float] # Observed occasionally missing on 1H forecasts.
    windSpeed2      : Optional[float]
    windDir         : Optional[float]
    iconUrl         : str
    shortForecast   : Optional[str] # For alerts, holds the headline (may be None)
    detailedForecast: Optional[str] # For alerts,hold the description
    instruction     : Optional[str] # For alerts only
    sent            : Optional[float] # For alerts only
    status          : Optional[str] # For alerts only
    messageType     : Optional[str] # For alerts only
    category        : Optional[str] # For alerts only
    severity        : Optional[str] # For alerts only
    certainty       : Optional[str] # For alerts only
    urgency         : Optional[str] # For alerts only
    sender          : Optional[str] # For alerts only
    senderName      : Optional[str] # For alerts only
    nwsHeadline     : Optional[str] # For alerts only
    areaDesc        : Optional[str] # For alerts only
    response        : Optional[str] # For alerts only
    parameters      : Optional[str] # For alerts only, as JSON

@dataclass
class SshConfiguration:
    enable        : bool
    remote_clients: List[str]
    remote_port   : int
    remote_user   : str
    remote_dir    : str
    compress      : bool
    log_success   : bool
    ssh_options   : List[str]
    timeout       : int

@dataclass
class Configuration:
    lock                          : threading.Lock
    alerts                        : List[Forecast]              # Controlled by lock
    signalDeleteAlerts            : bool                        # Controlled by lock
    lastModifiedAlerts            : Optional[datetime.datetime] # Controlled by lock
    twelveHourForecasts           : List[Forecast]              # Controlled by lock
    twelveHourForecastsJson       : str                         # Controlled by lock
    lastModifiedTwelveHour        : Optional[datetime.datetime] # Controlled by lock
    oneHourForecasts              : List[Forecast]              # Controlled by lock
    oneHourForecastsJson          : str                         # Controlled by lock
    lastModifiedOneHour           : Optional[datetime.datetime] # Controlled by lock
    alertsUrl                     : str                         # Immutable
    twelveHourForecastUrl         : Optional[str]               # Controlled by lock
    oneHourForecastUrl            : Optional[str]               # Controlled by lock
    hardCodedTwelveHourForecastUrl: Optional[str]               # Immutable
    hardCodedOneHourForecastUrl   : Optional[str]               # Immutable
    latitude                      : str                         # Immutable
    longitude                     : str                         # Immutable
    timeout_secs                  : int                         # Immutable
    archive_interval              : int                         # Immutable
    user_agent                    : str                         # Immutable
    poll_secs                     : int                         # Immutable
    alert_poll_secs               : int                         # Immutable
    retry_wait_secs               : int                         # Immutable
    alert_retry_wait_secs         : int                         # Immutable
    days_to_keep                  : int                         # Immutable
    read_from_dir                 : Optional[str]               # Immutable
    ssh_config                    : Optional[SshConfiguration]  # Immutable

@dataclass
class Point:
    lat : float
    long: float

@dataclass
class Side:
    point: List[Point]

class NWS(StdService):
    """Fetch NWS Forecasts"""
    def __init__(self, engine, config_dict):
        super(NWS, self).__init__(engine, config_dict)
        log.info("Service version is %s." % WEEWX_NWS_VERSION)

        self.config_dict = config_dict
        self.nws_config_dict = config_dict.get('NWS', {})
        self.engine = engine

        latitude, longitude = NWS.get_lat_long(self.config_dict)
        if latitude is None or longitude is None:
            log.error("Could not determine station's latitude and longitude.")
            return

        # get the database parameters we need to function
        self.data_binding = self.nws_config_dict.get('data_binding', 'nws_binding')

        self.dbm_dict = weewx.manager.get_manager_dict(
            self.config_dict['DataBindings'],
            self.config_dict['Databases'],
            self.data_binding)

        # SQLite only, and said HERE so the failure names its cause.
        #
        # This schema declares eighteen STRING columns, and weedb emits a
        # declared type verbatim -- weedb.mysql has no create_table of its own
        # -- so on MySQL the very first CREATE TABLE is a syntax error on a
        # type MySQL does not have.  (WeeWX's own schemas never say STRING,
        # which is why nothing else trips over this.)  Without this check the
        # operator gets that raw syntax error, and because a service
        # constructor that raises takes weewxd down with it, their whole
        # station stops rather than just this extension.
        #
        # So: refuse early, say what to do, and leave weewxd running.
        driver = self.dbm_dict.get('database_dict', {}).get('driver')
        if driver != 'weedb.sqlite':
            log.error("weewx-nws needs a SQLite database, but binding '%s' uses "
                      "%s.  Point [NWS] data_binding at a SQLite database (the "
                      "installer's nws_binding/nws_sqlite entries are one).  "
                      "The extension is doing nothing until then."
                      % (self.data_binding, driver or 'an unknown driver'))
            return

        # [possibly] initialize the database
        dbmanager = engine.db_binder.get_manager(data_binding=self.data_binding, initialize=True)
        log.info("Using binding '%s' to database '%s'" % (self.data_binding, dbmanager.database_name))

        # Check that the schema matches -- column NAMES and NULLABILITY, both.
        #
        # Names alone are not enough, and that is not theoretical: 6.1 relaxed
        # NOT NULL on startTime and endTime so an alert with no onset and no
        # end can be stored as the nothing NWS sent.  That leaves the column
        # NAMES identical, so a names-only check passes an old table -- and
        # then the first such alert fails its INSERT against the old
        # constraint, once per archive period, in the log, with nothing on the
        # page to say so.  A staleness check that cannot see the change it is
        # guarding is worse than none: it reports all clear.
        #
        # NULLABILITY only, never the declared TYPE.  A declared type does not
        # survive the round trip intact -- weedb's drivers normalize what they
        # report, each in their own way -- so a type comparison would fail on
        # a database that is perfectly good.  Nullability is reported the same
        # way by every driver, and it is the half this check needs.
        # genSchemaOf yields (number, name, type, can_be_null, default,
        # is_primary).
        dbcol = NWS.schema_pairs(dbmanager)
        memcol = self.expected_schema_pairs()
        if dbcol != memcol:
            log.info('The nws database has an old schema (%s); rebuilding it.'
                     % NWS.describe_schema_mismatch(dbcol, memcol))
            dbmanager = self.rebuild_stale_database(dbmanager)
            if dbmanager is None:
                return

        rsync_spec_dict = self.nws_config_dict.get('RsyncSpec', {})

        self.cfg = Configuration(
            lock                           = threading.Lock(),
            alerts                         = [],
            signalDeleteAlerts             = False,
            lastModifiedAlerts             = None,
            twelveHourForecasts            = [],
            twelveHourForecastsJson        = '',
            lastModifiedTwelveHour         = None,
            oneHourForecasts               = [],
            oneHourForecastsJson           = '',
            lastModifiedOneHour            = None,
            twelveHourForecastUrl          = None,
            oneHourForecastUrl             = None,
            hardCodedTwelveHourForecastUrl = self.nws_config_dict.get('twelve_hour_forecast_url', None),
            hardCodedOneHourForecastUrl    = self.nws_config_dict.get('one_hour_forecast_url', None),
            alertsUrl                      = 'https://api.weather.gov/alerts/active?point=%s,%s' % (latitude, longitude),
            latitude                       = latitude,
            longitude                      = longitude,
            timeout_secs                   = to_int(self.nws_config_dict.get('timeout_secs', 10)),
            archive_interval               = to_int(config_dict['StdArchive']['archive_interval']),
            user_agent                     = self.nws_config_dict.get('User-Agent', '(<weather-site>, <contact>)'),
            poll_secs                      = to_int(self.nws_config_dict.get('poll_secs', 1800)),
            alert_poll_secs                = to_int(self.nws_config_dict.get('alert_poll_secs', 600)),
            retry_wait_secs                = to_int(self.nws_config_dict.get('retry_wait_secs', 300)),
            alert_retry_wait_secs          = to_int(self.nws_config_dict.get('alert_retry_wait_secs', 30)),
            days_to_keep                   = to_int(self.nws_config_dict.get('days_to_keep', 9)),
            read_from_dir                  = self.nws_config_dict.get('read_from_dir', None),
            ssh_config                     = SshConfiguration(
                enable                         = to_bool(rsync_spec_dict.get('enable', False)),
                remote_clients                 = rsync_spec_dict.get('remote_clients'),
                remote_port                    = to_int(rsync_spec_dict.get('remote_port')) if rsync_spec_dict.get(
                                                 'remote_port') is not None else None,
                remote_user                    = rsync_spec_dict.get('remote_user'),
                remote_dir                     = rsync_spec_dict.get('remote_dir'),
                compress                       = to_bool(rsync_spec_dict.get('compress', True)),
                log_success                    = to_bool(rsync_spec_dict.get('log_success', False)),
                ssh_options                    = rsync_spec_dict.get('ssh_options', '-o ConnectTimeout=1'),
                timeout                        = to_int(rsync_spec_dict.get('timeout', 1)),
                ),
            )
        log.info('latitude                      : %s' % self.cfg.latitude)
        log.info('longitude                     : %s' % self.cfg.longitude)
        log.info('alertsUrl                     : %s' % self.cfg.alertsUrl)
        log.info('oneHourForecastUrl            : %s' % self.cfg.oneHourForecastUrl)
        log.info('twelveHourForecastUrl         : %s' % self.cfg.twelveHourForecastUrl)
        log.info('hardCodedOneHourForecastUrl   : %s' % self.cfg.hardCodedOneHourForecastUrl)
        log.info('hardCodedTwelveHourForecastUrl: %s' % self.cfg.hardCodedTwelveHourForecastUrl)
        log.info('timeout_secs                  : %d' % self.cfg.timeout_secs)
        log.info('archive_interval              : %d' % self.cfg.archive_interval)
        log.info('user_agent                    : %s' % self.cfg.user_agent)
        log.info('poll_secs                     : %d' % self.cfg.poll_secs)
        log.info('alert_poll_secs               : %d' % self.cfg.alert_poll_secs)
        log.info('retry_wait_secs               : %d' % self.cfg.retry_wait_secs)
        log.info('alert_retry_wait_secs         : %d' % self.cfg.alert_retry_wait_secs)
        log.info('days_to_keep                  : %d' % self.cfg.days_to_keep)
        log.info('read_from_dir                 : %s' % self.cfg.read_from_dir)
        if self.cfg.ssh_config is None:
            log.info('ssh_config                    : None')
        else:
            log.info('ssh_config(')
            log.info('enable                        : %r' % self.cfg.ssh_config.enable)
            log.info('remote_clients                : %r' % self.cfg.ssh_config.remote_clients)
            log.info('remote_port                   : %r' % (self.cfg.ssh_config.remote_port if self.cfg.ssh_config.remote_port is not None else None))
            log.info('remote_user                   : %s' % self.cfg.ssh_config.remote_user)
            log.info('remote_dir                    : %s' % self.cfg.ssh_config.remote_dir)
            log.info('compress                      : %r' % self.cfg.ssh_config.compress)
            log.info('log_success                   : %r' % self.cfg.ssh_config.log_success)
            log.info('ssh_options                   : %r' % self.cfg.ssh_config.ssh_options)
            log.info('timeout                       : %i' % self.cfg.ssh_config.timeout)
            log.info(')')

        # If the machine was just rebooted, a temporary failure in name
        # resolution is likely.  As such, try three times to get
        # request urls.
        # Skip if we're reading forecasts from files.
        if self.cfg.read_from_dir is None or self.cfg.read_from_dir == '':
            # Skip if the 1H and 12H forecast URLs are hard coded.
            if self.cfg.hardCodedTwelveHourForecastUrl is None or self.cfg.hardCodedOneHourForecastUrl is None:
                for i in range(3):
                    if NWSPoller.request_urls(self.cfg):
                        break
                    if i < 2:
                        time.sleep(5)

        # Start a thread to query NWS for 1H forecasts
        nws_1h_poller: NWSPoller = NWSPoller(self.cfg, ForecastType.ONE_HOUR)
        t_1h_forecasts: threading.Thread = threading.Thread(target=nws_1h_poller.poll_nws)
        t_1h_forecasts.name = 'NWS_1h_Forecasts'
        t_1h_forecasts.daemon = True
        t_1h_forecasts.start()

        # Start a thread to query NWS for 12H forecasts
        nws_12h_poller: NWSPoller = NWSPoller(self.cfg, ForecastType.TWELVE_HOUR)
        t_12h_forecasts: threading.Thread = threading.Thread(target=nws_12h_poller.poll_nws)
        t_12h_forecasts.name = 'NWS_12h_Forecasts'
        t_12h_forecasts.daemon = True
        t_12h_forecasts.start()

        # Start a thread to query NWS for alerts
        nws_alerts_poller: NWSPoller = NWSPoller(self.cfg, ForecastType.ALERTS)
        t_alerts: threading.Thread = threading.Thread(target=nws_alerts_poller.poll_nws)
        t_alerts.name = 'NWS_Alerts'
        t_alerts.daemon = True
        t_alerts.start()

        self.bind(weewx.END_ARCHIVE_PERIOD, self.end_archive_period)

    def end_archive_period(self, _event):
        """create new archive record and save them to the database"""
        log.debug('end_archive_period: saving forecasts to DB')
        self.saveForecastsToDB(ForecastType.TWELVE_HOUR)
        self.saveForecastsToDB(ForecastType.ONE_HOUR)
        self.saveForecastsToDB(ForecastType.ALERTS)

    def saveForecastsToDB(self, forecast_type: ForecastType) -> None:
        try:
            log.debug('saveForecastsToDB(%s): start' % forecast_type)
            if forecast_type == ForecastType.ALERTS:
                # Delete expired alerts.
                self.delete_expired_alerts()
            with self.cfg.lock:
                if forecast_type == ForecastType.TWELVE_HOUR:
                    bucket = self.cfg.twelveHourForecasts
                    forecast_json = self.cfg.twelveHourForecastsJson
                    forecast_filename = 'TWELVE_HOUR'
                elif forecast_type == ForecastType.ONE_HOUR:
                    bucket = self.cfg.oneHourForecasts
                    forecast_json = self.cfg.oneHourForecastsJson
                    forecast_filename = 'ONE_HOUR'
                else:       # ForecastType.ALERTS
                    bucket = self.cfg.alerts
                if len(bucket) != 0 and (forecast_type == ForecastType.TWELVE_HOUR or forecast_type == ForecastType.ONE_HOUR) and bucket[0].generatedTime > time.time():
                    log.info('Forecast %s, generated %s, ignored because the generated time is in the future.' % (forecast_type, timestamp_to_string(bucket[0].generatedTime)))
                    return
                log.debug('saveForecastsToDB(%s): bucket: %s' % (forecast_type, bucket))
                # If we successfully downloaded zero alerts, clear alerts from database before continuing.
                if forecast_type == ForecastType.ALERTS and self.cfg.signalDeleteAlerts:
                    self.delete_all_alerts()
                    self.cfg.signalDeleteAlerts = False
                if len(bucket) != 0:
                    ts = NWS.get_archive_interval_timestamp(self.cfg.archive_interval)
                    log.debug('saveForecastsToDB(%s): bucket[0].generatedTime: %s' % (forecast_type, timestamp_to_string(bucket[0].generatedTime)))
                    # Never write the same forecast twice.  This is determined by generatedTime
                    if not self.forecast_in_db(forecast_type, bucket[0].generatedTime):
                        for record in bucket:
                            self.save_forecast(NWS.convert_to_json(record, ts))
                        log.info('Saved %d %s records.' % (len(bucket), forecast_type))
                        self.delete_old_forecasts(forecast_type);
                        # If requested, scp forecast to remote clients (don't do this for alerts, the file is writen elsewhere for alerts)
                        if forecast_type != ForecastType.ALERTS and self.cfg.ssh_config is not None and self.cfg.ssh_config.enable:
                            # Write json to temp file, then scp to clients
                            local_file = '/tmp/%s' % forecast_filename
                            with open(local_file, 'w') as outfile:
                                json.dump(forecast_json, outfile)
                            remote_file = '%s/%s' % (self.cfg.ssh_config.remote_dir, forecast_filename)
                            for remote_host in self.cfg.ssh_config.remote_clients:
                                NWS.rsync_forecast(local_file, remote_file, remote_host,
                                    self.cfg.ssh_config.remote_port, self.cfg.ssh_config.timeout,
                                    self.cfg.ssh_config.remote_user, self.cfg.ssh_config.ssh_options,
                                    self.cfg.ssh_config.compress, self.cfg.ssh_config.log_success)
                    else:
                        log.debug('Forecast %s, generated %s, already exists in the database.' % (forecast_type, timestamp_to_string(bucket[0].generatedTime)))
                    bucket.clear()
        except Exception as e:
            reraise_if_terminate(e)
            # Include a stack traceback in the log:
            # but eat this exception as we don't want to bring down weewx
            log.error('saveForedcastsToDB(%s): %s (%s)' % (forecast_type, e, type(e)))
            weeutil.logger.log_traceback(log.error, "    ****  ")

    def forecast_in_db(self, forecast_type: ForecastType, generatedTime: int) -> bool:
        try:
            dbmanager = self.engine.db_binder.get_manager(self.data_binding)
            select = "SELECT generatedTime FROM archive WHERE interval = %d AND generatedTime = %d LIMIT 1" % (
                NWS.get_interval(forecast_type), generatedTime)
            log.debug('Checking if forecast already in db: select: %s.' % select)
            return dbmanager.getSql(select) is not None
        except Exception as e:
            reraise_if_terminate(e)
            log.error('forecast_in_db(%s, %d) failed with %s (%s).' % (forecast_type, generatedTime, e, type(e)))
            weeutil.logger.log_traceback(log.error, "    ****  ")
            raise Exception('forecast_in_db(%s, %d) failed with %s (%s).' % (forecast_type, generatedTime, e, type(e)))

    @staticmethod
    def schema_pairs(dbmanager) -> List[Any]:
        """(column name, is nullable) for the table as it exists."""
        return [(row[1], row[3]) for row
                in dbmanager.connection.genSchemaOf(dbmanager.table_name)]

    def expected_schema_pairs(self) -> List[Any]:
        """(column name, is nullable) for the table this version declares."""
        return [(name, 'NOT NULL' not in spec)
                for name, spec in self.dbm_dict['schema']['table']]

    def rebuild_stale_database(self, dbmanager) -> Any:
        """Rebuild the table with this version's schema, KEEPING ITS ROWS.
        Returns the new manager, or None if it could not be done.

        The rows are a record, not a cache.  The pages here read only the
        newest forecast, but every generation is kept for days_to_keep, and
        a skin may read the older ones -- to compare the forecasts NWS made
        a day ahead with what the station then recorded, say.  Through 6.1.3
        this dropped the table, and that history with it.

        ONE TRANSACTION does all of it: create the new table beside the old,
        copy every column the two share, drop the old, rename the new into
        its place.  sqlite's DDL is transactional, so any failure on the way
        -- a full disk, a locked file, weewxd's shutdown arriving mid-copy --
        rolls back to the old table exactly as it was, rows and all, and the
        next start finds it still stale and tries again.  There is no state
        in between for a crash to leave behind.  A column the new schema adds
        starts out NULL; a row the new schema cannot hold is skipped (INSERT
        OR IGNORE) and counted in the log rather than costing every other.

        Through 6.0 this logged 'you must delete nws.sdb' and carried on doing
        nothing at all -- no polling, no saving, no tags -- so an operator who
        never read the log ran on with an extension that had quietly stopped.
        Rebuilding is the same act, done where the information is.
        """
        table = dbmanager.table_name
        fresh = '%s_new' % table
        schema = self.dbm_dict['schema']['table']
        try:
            # Read before the transaction opens: genSchemaOf runs its own
            # statement on the connection.
            old_columns = set(row[1] for row in dbmanager.connection.genSchemaOf(table))
            columns = ', '.join(name for name, _ in schema if name in old_columns)
            # weedb's create_table and drop_table live on the CURSOR, and
            # weewx's own schema surgery (Manager.add_column) reaches them
            # through a Transaction -- so this does too.
            with weedb.Transaction(dbmanager.connection) as cursor:
                # Nothing of ours leaves `fresh` behind (a failure rolls it
                # back), but a table by that name would stop every rebuild.
                cursor.drop_table(fresh)
                cursor.create_table(fresh, schema)
                before = cursor.execute('SELECT COUNT(*) FROM %s' % table).fetchone()[0]
                cursor.execute('INSERT OR IGNORE INTO %s (%s) SELECT %s FROM %s'
                               % (fresh, columns, columns, table))
                kept = cursor.execute('SELECT COUNT(*) FROM %s' % fresh).fetchone()[0]
                cursor.drop_table(table)
                cursor.execute('ALTER TABLE %s RENAME TO %s' % (fresh, table))
        except Exception as e:
            reraise_if_terminate(e)
            log.error('Could not rebuild table %s: %s (%s).  It is unchanged, rows '
                      'and all, and the rebuild will be tried again at the next '
                      'start.  If it keeps failing, delete the nws database by '
                      'hand and restart weewx.' % (table, e, type(e)))
            weeutil.logger.log_traceback(log.error, "    ****  ")
            return None
        if kept < before:
            log.error('Rebuilt %s: %d of its %d rows do not fit the current '
                      'schema and were dropped.' % (table, before - kept, before))
        # The binder caches one manager per binding, and a manager reads the
        # table when it opens -- so the cached one, opened on the old table,
        # must not go on writing.  It is replaced by one opened on the table
        # as it now is, rows and all.  manager_cache is a plain attribute of
        # DBBinder; evicting just this binding leaves every other service's
        # manager alone, which db_binder.close() would not.  Guarded because
        # a service constructor that raises takes weewxd with it
        # (StdEngine.loadServices shuts the started services down and
        # re-raises); the rebuild itself is already committed.
        try:
            stale = self.engine.db_binder.manager_cache.pop(self.data_binding, None)
            if stale is not None:
                stale.close()
            dbmanager = self.engine.db_binder.get_manager(
                data_binding=self.data_binding, initialize=True)
        except Exception as e:
            reraise_if_terminate(e)
            log.error('Rebuilt %s, keeping %d rows, but could not reopen it: %s '
                      '(%s).  Restart weewx once the cause is fixed.'
                      % (table, kept, e, type(e)))
            weeutil.logger.log_traceback(log.error, "    ****  ")
            return None
        # Did it take?  If the rebuilt table STILL does not match what we
        # declared, the disagreement is between this check and the database
        # backend, not between versions -- and without saying so, every
        # restart would silently rebuild the table for ever.  Say it once,
        # loudly, and carry on with a usable database rather than looping.
        after = NWS.schema_pairs(dbmanager)
        if after != self.expected_schema_pairs():
            log.error('Rebuilt %s but it still does not match this version: %s.  '
                      'This is a bug in weewx-nws, not in your database; the '
                      'extension will go on working, but please report it.'
                      % (table, NWS.describe_schema_mismatch(
                          after, self.expected_schema_pairs())))
            return dbmanager
        log.info('Rebuilt %s with the current schema, keeping %d rows.' % (table, kept))
        return dbmanager

    @staticmethod
    def describe_schema_mismatch(dbcol: List[Any], memcol: List[Any]) -> str:
        """What differs, in the words a user can act on.  The old message
        said only that the schema was old, which tells someone staring at a
        log nothing about whether it is their database or our bug."""
        found, expected = dict(dbcol), dict(memcol)
        diffs = []
        for name, nullable in memcol:
            if name not in found:
                diffs.append('%s is missing' % name)
            elif found[name] != nullable:
                diffs.append('%s is %s and should be %s'
                             % (name, 'NOT NULL' if not found[name] else 'nullable',
                                'nullable' if nullable else 'NOT NULL'))
        for name, _ in dbcol:
            if name not in expected:
                diffs.append('%s is not part of this version' % name)
        return ', '.join(diffs) or 'the columns are in a different order'

    def delete_expired_alerts(self) -> None:
        try:
           dbmanager = self.engine.db_binder.get_manager(self.data_binding)
           # Only delete if there are actually expired alerts in the table (to avoid confusing deletes in the log).
           now_minus_one_day = time.time() - 24.0 * 60.0 * 60.0
           try:
               select = 'SELECT COUNT(dateTime) FROM archive WHERE interval = %d and expirationTime <= %f' % (NWS.get_interval(ForecastType.ALERTS), now_minus_one_day)
               log.debug('Checking if there are any expired alerts in the archive to delete: select: %s.' % select)
               row = dbmanager.getSql(select)
           except Exception as e:
               reraise_if_terminate(e)
               log.error('delete_expired_alerts: %s failed with %s (%s).' % (select, e, type(e)))
               weeutil.logger.log_traceback(log.error, "    ****  ")
               return
           if row[0] != 0:
               delete = 'DELETE FROM archive WHERE interval = %d and expirationTime <= %f' % (NWS.get_interval(ForecastType.ALERTS), now_minus_one_day)
               log.info('Pruning ForecastType.ALERTS')
               dbmanager.getSql(delete)
        except Exception as e:
           reraise_if_terminate(e)
           log.error('delete_expired_alerts: %s failed with %s (%s).' % (delete, e, type(e)))
           weeutil.logger.log_traceback(log.error, "    ****  ")

    def delete_all_alerts(self) -> None:
        try:
           dbmanager = self.engine.db_binder.get_manager(self.data_binding)
           try:
               select = 'SELECT COUNT(dateTime) FROM archive WHERE interval = %d' % NWS.get_interval(ForecastType.ALERTS)
               log.debug('Getting count of alerts: %s.' % select)
               row = dbmanager.getSql(select)
           except Exception as e:
               reraise_if_terminate(e)
               log.error('delete_all_alerts: %s failed with %s (%s).' % (select, e, type(e)))
               weeutil.logger.log_traceback(log.error, "    ****  ")
               return
           # If there are alerts, delete them.
           if row[0] != 0:
               delete = 'DELETE FROM archive WHERE interval = %d' % NWS.get_interval(ForecastType.ALERTS)
               log.info('Deleted %d ForecastType.ALERTS' % row[0])
               dbmanager.getSql(delete)
        except Exception as e:
           reraise_if_terminate(e)
           log.error('delete_all_alerts: %s failed with %s (%s).' % (delete, e, type(e)))
           weeutil.logger.log_traceback(log.error, "    ****  ")

    def delete_old_forecasts(self, forecast_type: ForecastType) -> None:
        if forecast_type == ForecastType.ALERTS:
            return    # Alerts are not deleted here; rather they are deleted each time [possibly 0] alerts are saved to the db.
        if self.cfg.days_to_keep == 0:
            log.info('days_to_keep set to zero, the database will not be pruned.')
        else:
            try:
               n_days_ago: int = int(time.time() - self.cfg.days_to_keep * 24 * 3600)
               dbmanager = self.engine.db_binder.get_manager(self.data_binding)
               delete = "DELETE FROM archive WHERE (interval = %d AND dateTime < %d) OR latitude != %s OR longitude != %s" % (
                   NWS.get_interval(forecast_type), n_days_ago, self.cfg.latitude, self.cfg.longitude)
               log.info('Pruning %s rows older than %s.' % (forecast_type, timestamp_to_string(n_days_ago)))
               dbmanager.getSql(delete)
            except Exception as e:
               reraise_if_terminate(e)
               log.error('delete_old_forecasts(%s): %s failed with %s (%s).' % (forecast_type, delete, e, type(e)))
               weeutil.logger.log_traceback(log.error, "    ****  ")

    @staticmethod
    def get_lat_long(config_dict) -> Tuple[str, str]:
        # If specified, get lat/long, else get it from station.
        nws_config_dict = config_dict.get('NWS', {})
        latitude: str = nws_config_dict.get('latitude')
        if latitude is None:
            latitude = config_dict['Station'].get('latitude', None)
        longitude: str = nws_config_dict.get('longitude')
        if longitude is None:
            longitude = config_dict['Station'].get('longitude', None)
        return (latitude, longitude)

    @staticmethod
    def get_archive_interval_timestamp(archive_interval: int) -> int:
        now_ts = int(time.time() + 0.5)
        return int(now_ts / archive_interval) * archive_interval

    @staticmethod
    def rsync_forecast(local_file: str, remote_file: str, remote_host: str,
            remote_port: int, timeout: int, remote_user: str, ssh_options: List[str],
            compress: bool, log_success: bool) -> None:
        log.debug('rsync_forecast() start')
        rsync_upload = weeutil.rsyncupload.RsyncUpload(
            local_file,
            remote_file,
            server=remote_host,
            user=remote_user,
            port=str(remote_port) if remote_port is not None else None,
            ssh_options=ssh_options,
            compress=compress,
            delete=False,
            log_success=log_success,
            timeout=timeout)
        try:
            rsync_upload.run()
        except IOError as e:
            (cl, unused_ob, unused_tr) = sys.exc_info()
            log.error("rsync_forecast: Caught exception %s: %s" % (cl, e))

    @staticmethod
    def convert_to_json(record, ts) -> Dict[str, Any]:
        log.debug('convert_to_json: start')
        j = {}
        j['dateTime']         = ts
        j['interval']         = record.interval
        j['latitude']         = record.latitude
        j['longitude']        = record.longitude
        j['usUnits']          = record.usUnits
        j['generatedTime']    = record.generatedTime
        j['number']           = record.number
        j['name']             = record.name
        j['startTime']        = record.startTime
        j['expirationTime']   = record.expirationTime
        j['id']               = record.id
        j['endTime']          = record.endTime
        j['isDaytime']        = record.isDaytime
        j['outTemp']          = record.outTemp
        j['outTempTrend']     = record.outTempTrend
        j['pop']              = record.pop
        j['dewpoint']         = record.dewpoint
        j['outHumidity']      = record.outHumidity
        j['windSpeed']        = record.windSpeed
        j['windSpeed2']       = record.windSpeed2
        j['windDir']          = record.windDir
        j['iconUrl']          = record.iconUrl
        j['shortForecast']    = record.shortForecast
        j['detailedForecast'] = record.detailedForecast
        j['instruction']     = record.instruction
        j['sent']             = record.sent
        j['status']           = record.status
        j['messageType']      = record.messageType
        j['category']         = record.category
        j['severity']         = record.severity
        j['certainty']        = record.certainty
        j['urgency']          = record.urgency
        j['sender']           = record.sender
        j['senderName']       = record.senderName
        j['nwsHeadline']      = record.nwsHeadline
        j['areaDesc']         = record.areaDesc
        j['response']         = record.response
        j['parameters']       = record.parameters
        log.debug('convert_to_json: returning: %s' % j)
        return j

    @staticmethod
    def get_interval(forecast_type: ForecastType) -> int:
        if forecast_type == ForecastType.ONE_HOUR:
            return 60
        elif forecast_type == ForecastType.TWELVE_HOUR:
            return 720
        # ALERTS
        return 0

    @staticmethod
    def vectors_intersect(vec1: Side, vec2: Side) -> bool:
        d1: float;
        d2: float;
        a1: float;
        a2: float;
        b1: float;
        b2: float;
        c1: float;
        c2: float;

        # Convert vector 1 to a line (line 1) of infinite length.
        # We want the line in linear equation standard form: A*x + B*y + C = 0
        # See: http://en.wikipedia.org/wiki/Linear_equation

        #v1x1 is vec1.point[0].lat
        #v1x2 is vec1.point[1].lat
        #v1y1 is vec1.point[0].long
        #v1y2 is vec1.point[1].long
        #v2x1 is vec2.point[0].lat
        #v2x2 is vec2.point[1].lat
        #v2y1 is vec2.point[0].long
        #v2y2 is vec2.point[1].long


        a1 = vec1.point[1].long - vec1.point[0].long
        b1 = vec1.point[0].lat - vec1.point[1].lat
        c1 = (vec1.point[1].lat * vec1.point[0].long) - (vec1.point[0].lat * vec1.point[1].long)

        # Every point (x,y), that solves the equation above, is on the line,
        # every point that does not solve it, is not. The equation will have a
        # positive result if it is on one side of the line and a negative one
        # if is on the other side of it. We insert (x1,y1) and (x2,y2) of vector
        # 2 into the equation above.
        d1 = (a1 * vec2.point[0].lat) + (b1 * vec2.point[0].long) + c1
        d2 = (a1 * vec2.point[1].lat) + (b1 * vec2.point[1].long) + c1

        # If d1 and d2 both have the same sign, they are both on the same side
        # of our line 1 and in that case no intersection is possible. Careful,
        # 0 is a special case, that's why we don't test ">=" and "<=",
        # but "<" and ">".
        if d1 > 0 and d2 > 0:
            return False
        if d1 < 0 and d2 < 0:
            return False

        # The fact that vector 2 intersected the infinite line 1 above doesn't
        # mean it also intersects the vector 1. Vector 1 is only a subset of that
        # infinite line 1, so it may have intersected that line before the vector
        # started or after it ended. To know for sure, we have to repeat the
        # the same test the other way round. We start by calculating the
        # infinite line 2 in linear equation standard form.
        a2 = vec2.point[1].long - vec2.point[0].long
        b2 = vec2.point[0].lat - vec2.point[1].lat
        c2 = (vec2.point[1].lat * vec2.point[0].long) - (vec2.point[0].lat * vec2.point[1].long)

        # Calculate d1 and d2 again, this time using points of vector 1.
        d1 = (a2 * vec1.point[0].lat) + (b2 * vec1.point[0].long) + c2
        d2 = (a2 * vec1.point[1].lat) + (b2 * vec1.point[1].long) + c2

        # Again, if both have the same sign (and neither one is 0),
        # no intersection is possible.
        if d1 > 0 and d2 > 0:
            return False
        if d1 < 0 and d2 < 0:
            return False

        # If we get here, only two possibilities are left. Either the two
        # vectors intersect in exactly one point or they are collinear, which
        # means they intersect in any number of points from zero to infinite.
        if (a1 * b2) - (a2 * b1) == 0.0:
            return False # Arbitrarily return False here

        # If they are not collinear, they must intersect in exactly one point.
        return True

    @staticmethod
    def point_in_polygon(point: Point, polygon: List[Side]) -> bool:
        """ Determine if forecast returned is for the correct area (it could be off by (1,1) due to an NWS bug.
            Pass lat, long of location as well as the polygon sides that form the bounds of the forecast area
            Returns true if lat/long is within the polygon.
            See: https://stackoverflow.com/questions/217578/how-can-i-determine-whether-a-2d-point-is-within-a-polygon
        """
        # Find min/max lat/long.
        lat_min : Optional[float] = None
        lat_max : Optional[float] = None
        long_min: Optional[float] = None
        long_max: Optional[float] = None
        for side in polygon:
            if lat_min is None or side.point[0].lat < lat_min:
                lat_min = side.point[0].lat
            if  side.point[1].lat < lat_min:
                lat_min = side.point[1].lat
            if long_min is None or side.point[0].long < long_min:
                long_min = side.point[0].long
            if  side.point[1].long < long_min:
                long_min = side.point[1].long
            if lat_max is None or side.point[0].lat > lat_max:
                lat_max = side.point[0].lat
            if  side.point[1].lat > lat_max:
                lat_max = side.point[1].lat
            if long_max is None or side.point[0].long > long_max:
                long_max = side.point[0].long
            if  side.point[1].long > long_max:
                long_max = side.point[1].long
        assert lat_min is not None
        assert lat_max is not None
        assert long_min is not None
        assert long_max is not None

        # Quick check to eliminate candidates

        if point.lat < lat_min or point.lat > lat_max or point.long < long_min or point.long > long_max:
            return False

        # Specify a ray that includes point
        ray: Side = Side([
            Point(
                lat  = lat_min - 1,
                long = point.long),
            Point(
                lat  = point.lat,
                long = point.long)])

        # Test the ray against all sides
        intersections: int = 0
        for side in polygon:
            # Test if current side intersects with ray.
            if NWS.vectors_intersect(ray, side):
                intersections += 1
        return (intersections & 1) == 1

    @staticmethod
    def check_latlong_against_nws_polygon(latitude: float, longitude: float, coordinates: List[List[List[float]]]) -> bool:
        # Check if lat,long fall within the returned polygon.
        # Coordinates is an array of lat/long (array) pairs.

        point: Point = Point(latitude, longitude)

        # Construct the sides.
        sides: List[Side] = []
        prev_coordinate: Optional[Point] = None
        for coordinates_group in coordinates:
            for coordinate in coordinates_group:
                if prev_coordinate is None:
                    # NWS uses long/lat order
                    prev_coordinate = Point(coordinate[1], coordinate[0])
                else:
                    # NWS uses long/lat order
                    sides.append(Side([prev_coordinate, Point(coordinate[1], coordinate[0])]))
                    prev_coordinate = Point(coordinate[1], coordinate[0])

        return NWS.point_in_polygon(point, sides)

    def save_forecast(self, record) -> None:
        """save data to database"""
        dbmanager = self.engine.db_binder.get_manager(self.data_binding)
        dbmanager.addRecord(record)

    def select_forecasts(self, forecast_type: ForecastType, max_forecasts: Optional[int] = None) -> List[Dict[str, Any]]:
        # Used for testing.
        dbmanager = self.engine.db_binder.get_manager(self.data_binding)
        return NWSForecastVariables.fetch_records(dbmanager, forecast_type, self.cfg.latitude, self.cfg.longitude, max_forecasts)

class NWSPoller:
    def __init__(self, cfg: Configuration, forecast_type: ForecastType):
        self.cfg             = cfg
        self.forecast_type   = forecast_type
        self.poll_secs       = cfg.alert_poll_secs if forecast_type == ForecastType.ALERTS else cfg.poll_secs
        self.retry_wait_secs = cfg.alert_retry_wait_secs if forecast_type == ForecastType.ALERTS else cfg.retry_wait_secs

    def poll_nws(self) -> None:
        on_retry      : bool = False
        on_retry_count: int  = 0
        failed        : bool = False
        while True:
            try:
                if not on_retry or failed:
                    for i in range(4):
                        retry, success = NWSPoller.populate_forecast(self.cfg, self.forecast_type)
                        if success or not retry:
                            break
                        else:
                            if i < 3:
                                log.info('Retrying %s request in 5s.' % self.forecast_type)
                                time.sleep(5)
                    if success or not retry:
                        failed = False
                    else:
                        failed = True
                if failed:
                    log.error('Retrying %s request in %d s.' % (self.forecast_type, self.retry_wait_secs))
                    if on_retry_count < 3:
                        on_retry_count += 1
                        on_retry = True
                        # TODO: Perhaps back off on retries.
                        time.sleep(self.retry_wait_secs)
                    else:
                        # We've retried enough, wait until next poll period.
                        on_retry = False
                        on_retry_count = 0
                        sleep_time = NWSPoller.time_to_next_poll(self.poll_secs)
                        log.info('poll_nws(%s): Sleeping for %f seconds.' % (self.forecast_type, sleep_time))
                        time.sleep(sleep_time)
                else:
                    on_retry = False
                    on_retry_count = 0
                    sleep_time = NWSPoller.time_to_next_poll(self.poll_secs)
                    log.debug('poll_nws(%s): Sleeping for %f seconds.' % (self.forecast_type, sleep_time))
                    time.sleep(sleep_time)
            except Exception as e:
                log.error('poll_nws(%s): Encountered exception. Retrying in %d seconds. exception: %s (%s)' % (self.forecast_type, self.retry_wait_secs, e, type(e)))
                weeutil.logger.log_traceback(log.error, "    ****  ")
                time.sleep(self.cfg.retry_wait_secs)

    @staticmethod
    def populate_forecast(cfg, forecast_type: ForecastType) -> Tuple[bool, bool]: # returns retry, success booleans
        log.debug('populate_forecast(%s): start' % forecast_type)
        start_time = time.time()
        retry, j = NWSPoller.request_forecast(cfg, forecast_type)
        if j == None:
            return retry, False # Retry will be False if forecast has not been modified
        else:
            elapsed_time = time.time() - start_time
            log.debug('Queries to NWS took %f seconds' % elapsed_time)
            with cfg.lock:
                if forecast_type == ForecastType.ONE_HOUR:
                    cfg.oneHourForecasts.clear()
                    cfg.oneHourForecastsJson = j
                elif forecast_type == ForecastType.TWELVE_HOUR:
                    cfg.twelveHourForecasts.clear()
                    cfg.twelveHourForecastsJson = j
                else:
                    cfg.alerts.clear()
                try:
                    record_count: int = 0
                    generatedTime: Optional[int] = None
                    for record in NWSPoller.compose_records(j, forecast_type, cfg.latitude, cfg.longitude):
                        record_count += 1
                        generatedTime = record.generatedTime
                        log.debug('NWSPoller: poll_nws: adding %s forecast(%s) to array.' % (forecast_type, record))
                        if forecast_type == ForecastType.ONE_HOUR:
                            cfg.oneHourForecasts.append(record)
                        elif forecast_type == ForecastType.TWELVE_HOUR:
                            cfg.twelveHourForecasts.append(record)
                        else: # Alerts
                            cfg.alerts.append(record)
                except KeyError as e:
                    log.error("populate_forecast(%s): Could not compose forecast record.  Key: '%s' missing in returned forecast." % (forecast_type, e))
                    return True, False  # retry since unsuccessful
                # Signal to delete all alerts if 0 alerts were downloaded
                if forecast_type == ForecastType.ALERTS:
                    if record_count == 0:
                        cfg.signalDeleteAlerts = True
                    else:
                        cfg.signalDeleteAlerts = False
            if record_count == 0:
                log.info('Downloaded 0 %s records.' % forecast_type)
            else:
                log.info('Downloaded %d %s records generated at %s' % (record_count, forecast_type, timestamp_to_string(generatedTime)))
            # scp alerts to remote clients (skip lock as the ssh parameters are immutable)
            if forecast_type == ForecastType.ALERTS and cfg.ssh_config is not None and cfg.ssh_config.enable:
                # Write json to temp file, then scp to clients
                local_file = '/tmp/ALERTS'
                with open(local_file, 'w') as outfile:
                    json.dump(j, outfile)
                remote_file = '%s/ALERTS' % cfg.ssh_config.remote_dir
                for remote_host in cfg.ssh_config.remote_clients:
                    NWS.rsync_forecast(local_file, remote_file, remote_host,
                        cfg.ssh_config.remote_port, cfg.ssh_config.timeout,
                        cfg.ssh_config.remote_user, cfg.ssh_config.ssh_options,
                        cfg.ssh_config.compress, cfg.ssh_config.log_success)
            return False, True # no-need to retry as successful

    @staticmethod
    def time_to_next_poll(poll_secs: int) -> float:
        time_of_next_poll = int(time.time() / poll_secs) * poll_secs + poll_secs
        return time_of_next_poll - time.time()

    @staticmethod
    def log_404_and_503(caller: str, url: str, response: requests.Response) -> None:
        #{
        #    "correlationId": "ac04ca11-ce4d-464e-8cef-602497b10aa1",
        #    "title": "Data Unavailable For Requested Point",
        #    "type": "https://api.weather.gov/problems/InvalidPoint",
        #    "status": 404,
        #    "detail": "Unable to provide data for requested point -20.9512,55.3085",
        #    "instance": "https://api.weather.gov/requests/ac04ca11-ce4d-464e-8cef-602497b10aa1"
        #}
        #{
        #    "correlationId": "ba8277d6-de87-41fd-9ce5-dfb1868c1ced",
        #    "title": "Forecast Grid Expired",
        #    "type": "https://api.weather.gov/problems/ForecastGridExpired",
        #    "status": 503,
        #    "detail": "The requested forecast grid was issued 2020-06-09T11:01:35+00:00 and has expired.",
        #    "instance": "https://api.weather.gov/requests/ba8277d6-de87-41fd-9ce5-dfb1868c1ced"
        #}
        # correlation_id: 574b53f3-6f15-4a17-9008-08627ceb80f0
        # title         : Unavailable Resource
        # type          : https://api.weather.gov/problems/UnavailableWebService
        # status        : 503
        # detail        : The resource you requested is currently unavailable.  Please try again later.
        # instance      : https://api.weather.gov/requests/574b53f3-6f15-4a17-9008-08627ceb80f0
        try:
            d = response.json()
            correlation_id: str = d.get('correlationId')
            title: str = d.get('title')
            type_str: str = d.get('type')
            status: str = d.get('status')
            detail: str = d.get('detail')
            instance: str = d.get('instance')
            if title is not None:
                log.info('%s: %s, %s, %s, %s, %s, %s' % (caller, status, title, type_str, detail, instance, correlation_id))
            else:
                log.info('%s: %d error for url: %s' % (caller, response.status_code, url))
        except json.decoder.JSONDecodeError:
            # Couldn't get any further information about 404 or 503 errors.  That's OK.
            log.info('%s: %d error for url: %s.' % (caller, response.status_code, url))

    @staticmethod
    def request_urls(cfg) -> bool:
        try:
            # Need to fetch (and cache) the forecast URLs
            url = 'https://api.weather.gov/points/%s,%s' % (cfg.latitude, cfg.longitude)
            session= requests.Session()
            headers = {'User-Agent': cfg.user_agent}
            log.debug('request_urls: headers: %s' % headers)
            log.info('Downloading URLs from %s' % url)
            response: requests.Response = session.get(url=url, headers=headers, timeout=cfg.timeout_secs)
            if response.status_code == 404 or response.status_code == 503:
                NWSPoller.log_404_and_503('request_urls', url, response)
                return False
            response.raise_for_status()
            log.debug('request_urls: %s returned %r' % (url, response))
            if response:
                j: Dict[str, Any] = response.json()
                log.debug('id: %s' % j['id'])
                log.debug('type: %s' % j['type'])
                log.debug('geometry: %s' % j['geometry'])
                for k in j['properties']:
                    log.debug('properties key:  %s, value: %s' % (k, j['properties'][k]))
                with cfg.lock:
                    cfg.twelveHourForecastUrl = j['properties']['forecast']
                    cfg.oneHourForecastUrl    = j['properties']['forecastHourly']
                    log.info('request_urls: twelveHourForecastUrl: %s' % cfg.twelveHourForecastUrl)
                    log.info('request_urls: oneHourForecastUrl: %s' % cfg.oneHourForecastUrl)
                return True
            else:
                return False
        except requests.exceptions.RequestException as e:
            log.info('request_urls: Attempt to fetch from: %s failed: %s (%s).' % (url, e, type(e)))
            return False
        except Exception as e:
            reraise_if_terminate(e)
            # Unexpected exceptions need a stack track to diagnose.
            log.error('request_urls: Attempt to fetch from: %s failed: %s (%s).' % (url, e, type(e)))
            weeutil.logger.log_traceback(log.error, "    ****  ")
            return False

    @staticmethod
    def read_forecast_file(path: str, forecast_type: ForecastType) -> Tuple[bool, Optional[Dict[str, Any]]]:
        """A forecast read from a directory instead of from NWS -- fleet mode --
        checked exactly the way a reply from NWS is.

        It was not, through 6.0, and the difference grew teeth once compose
        started refusing a non-US forecast outright: populate_forecast clears
        the in-memory bucket BEFORE composing and catches only KeyError, so
        anything else raised there unwinds to poll_nws's broad handler.  One
        bad file left the bucket empty and threw a stack trace naming nothing,
        every retry_wait_secs, for as long as the file sat there.  json.loads
        has the same shape: a malformed file raises JSONDecodeError, which IS
        a ValueError.

        Returning (retry, None) is what the network path does with a rejected
        reply, and retrying is right here too -- the fetching machine rsyncs a
        replacement over this file.
        """
        log.info('Reading %s forecasts from file: %s.' % (forecast_type, path))
        try:
            with open(path) as f:
                contents: str = f.read()
            j = json.loads(contents)
        except Exception as e:
            log.info('read_forecast_file(%s): could not read %s: %s (%s).'
                     % (forecast_type, path, e, type(e)))
            return True, None
        err = NWSPoller.sanity_check_json(contents, j, forecast_type)
        if err:
            log.info('read_forecast_file(%s): sanity check failed(%s): %s.'
                     % (forecast_type, path, err))
            return True, None
        return False, j

    @staticmethod
    def request_forecast(cfg, forecast_type: ForecastType)->Tuple[bool, Optional[Dict[str, Any]]]: # retry, json
        log.debug('request_forecast(%s): start' % forecast_type)
        with cfg.lock:
            if forecast_type == ForecastType.ONE_HOUR:
                if cfg.read_from_dir is not None and os.path.exists('%s/ONE_HOUR' % cfg.read_from_dir):
                    return NWSPoller.read_forecast_file(
                        '%s/ONE_HOUR' % cfg.read_from_dir, forecast_type)
                if cfg.hardCodedOneHourForecastUrl is not None:
                    forecastUrl = cfg.hardCodedOneHourForecastUrl
                else:
                    forecastUrl = cfg.oneHourForecastUrl
            elif forecast_type == ForecastType.TWELVE_HOUR:
                if cfg.read_from_dir is not None and os.path.exists('%s/TWELVE_HOUR' % cfg.read_from_dir):
                    return NWSPoller.read_forecast_file(
                        '%s/TWELVE_HOUR' % cfg.read_from_dir, forecast_type)
                if cfg.hardCodedTwelveHourForecastUrl is not None:
                    forecastUrl = cfg.hardCodedTwelveHourForecastUrl
                else:
                    forecastUrl = cfg.twelveHourForecastUrl
            else:
                if cfg.read_from_dir is not None and os.path.exists('%s/ALERTS' % cfg.read_from_dir):
                    return NWSPoller.read_forecast_file(
                        '%s/ALERTS' % cfg.read_from_dir, forecast_type)
                forecastUrl = cfg.alertsUrl
        log.debug('request_forecast(%s): forecastUrl %s' % (forecast_type, forecastUrl))
        if forecastUrl == None:
            if not NWSPoller.request_urls(cfg):
                log.info('request_forecast(%s): skipping attempt since request_urls was unsuccessful.' % forecast_type)
                return True, None
            else:
                # We now have filled in the urls.  It must be either 1H or 12H (and not hardcoded).
                with cfg.lock:
                    if forecast_type == ForecastType.ONE_HOUR:
                        forecastUrl = cfg.oneHourForecastUrl
                    elif forecast_type == ForecastType.TWELVE_HOUR:
                        forecastUrl = cfg.twelveHourForecastUrl
        log.debug('request_forecast(%s): forecastUrl %s' % (forecast_type, forecastUrl))
        try:
            log.info('Downloading %s forecasts from %s.' % (forecast_type, forecastUrl))
            session= requests.Session()
            headers = {'User-Agent': cfg.user_agent}
            with cfg.lock:
                if forecast_type == ForecastType.ONE_HOUR:
                    lastModified = cfg.lastModifiedOneHour
                elif forecast_type == ForecastType.TWELVE_HOUR:
                    lastModified = cfg.lastModifiedTwelveHour
                else: # ALERT
                    lastModified = cfg.lastModifiedAlerts
            if lastModified is not None:
                lastModifiedStr = lastModified.strftime('%a, %d %b %Y %H:%M:%S %Z')
                headers['If-Modified-Since'] = lastModifiedStr
            log.info('%s: calling requests.Response with %r' % (forecast_type, headers))
            response: requests.Response = session.get(url=forecastUrl, headers=headers, timeout=cfg.timeout_secs)
            log.debug('response: %s' % response)
            if response.status_code == 404 or response.status_code == 503:
                NWSPoller.log_404_and_503('request_forecast(%s)' % forecast_type, forecastUrl, response)
                return True, None
            if response.status_code == 304: # 304 (Not Modified)
                log.info('%s: Skipping since not modified since %s' % (forecast_type, lastModifiedStr))
                return False, None
            response.raise_for_status()
            if response:
                j = response.json()
                log.debug('request_forecast(%s): response.headers: %r' % (forecast_type, response.headers))
                # Sanity check the json.  If bad, return True, None
                err = NWSPoller.sanity_check_json(response.text, j, forecast_type)
                if err:
                    log.info('request_forecast(%s): sanity check failed(%s): %s.' % (forecast_type, forecastUrl, err))
                    return True, None
                # One more sanity check, try parsing and composing records.
                try:
                    for record in NWSPoller.compose_records(j, forecast_type, cfg.latitude, cfg.longitude):
                        pass
                except Exception as e:
                    log.info('request_forecast(%s): json error in data from %s returnd from NWS: %s (%s).' % (forecast_type, forecastUrl, e, type(e)))
                    return True, None
                last_mod = None
                tzinfos = {'UTC': tz.gettz("UTC")}
                if 'Last-Modified' in response.headers:
                    last_mod = parse(response.headers['Last-Modified'], tzinfos=tzinfos)
                    log.debug('%s: last_mod retrieved from Last-Modified header: %s' % (forecast_type, last_mod.strftime('%a, %d %b %Y %H:%M:%S %Z')))
                elif 'properties' in j and 'updateTime' in j['properties']:
                    # Use updateTime for last-modified.
                    last_mod = parse(j['properties']['updateTime'], tzinfos=tzinfos)
                    log.debug('%s: last_mod retrieved from updateTime: %s' % (forecast_type, last_mod.strftime('%a, %d %b %Y %H:%M:%S %Z')))
                if last_mod is not None and last_mod <= datetime.datetime.now(datetime.timezone.utc):
                    with cfg.lock:
                        if forecast_type == ForecastType.ONE_HOUR:
                            cfg.lastModifiedOneHour = last_mod
                        elif forecast_type == ForecastType.TWELVE_HOUR:
                            cfg.lastModifiedTwelveHour = last_mod
                        else: # ALERT
                            cfg.lastModifiedAlerts = last_mod
                return True, j
            else:
                log.debug('returning None')
                return True, None
        except requests.exceptions.RequestException as e:
            log.error('request_forecast(%s): Attempt to fetch from: %s failed: %s (%s).' % (forecast_type, forecastUrl, e, type(e)))
            return True, None
        except json.decoder.JSONDecodeError as e:
            log.error('request_forecast(%s): Could not convert response to json: %s, error: %s (%s).' % (forecast_type, response, e, type(e)))
            return True, None
        except Exception as e:
            # Unexpected exceptions need a stack track to diagnose.
            log.error('request_forecast(%s): Attempt to fetch from: %s failed: %s (%s).' % (forecast_type, forecastUrl, e, type(e)))
            weeutil.logger.log_traceback(log.error, "    ****  ")
            return True, None

    @staticmethod
    def alert_parameters(alert: Dict[str, Any]) -> Dict[str, Any]:
        """An alert's parameters, or {} where NWS sent none, or null, or
        something that is not an object.  They are extras -- the VTEC, the
        NWSheadline banner, the references this alert replaces -- so a bad
        one is never a reason to lose the alert.  Every alert in a national
        sample of 597 (2026-12-10) carried an object."""
        parameters = alert.get('parameters')
        return parameters if isinstance(parameters, dict) else {}

    @staticmethod
    def compose_alert_records(j, latitude: str, longitude: str) -> Iterator[Forecast]:
        log.debug('compose_alert_records: len(j[features]): %d' % len(j['features']))
        alertCount = 0
        # Collect expired ids up front so that these alerts can be discarded, rather than yielded
        # to the caller.
        expired_ids = set()
        for feature in j['features']:
            try:
                alert = feature['properties']
                # Keep track of ids in expiredReferences in alert[parameters].
                # NWS sends a list of strings; a bare string is a list of one,
                # and an entry that is not text is passed over, so it cannot
                # cost the references after it.
                refs = NWSPoller.alert_parameters(alert).get('expiredReferences') or []
                if isinstance(refs, str):
                    refs = [refs]
                elif not isinstance(refs, list):
                    refs = []
                for expiredRef in refs:
                    if not isinstance(expiredRef, str):
                        log.info('compose_alert_records: an expiredReferences entry is not text (passed over): %r: %s' % (expiredRef, feature))
                        continue
                    split_text = expiredRef.split(',')
                    for segment in split_text:
                        if segment.startswith("urn:oid"):
                            expired_ids.add(segment)
            except Exception as e:
                log.info('unable to collect expired alert ids due to malformed alert (skipping): %s, %s' % (feature, e))
        # Now go through the alerts again to yield the unexpired alerts.
        for feature in j['features']:
            try:
                alert = feature['properties']
                tzinfos = {'UTC': tz.gettz("UTC")}
                if alert is None:
                    log.info('malformed alert (skipping): %s' % alert)
                    continue
                if alert['status'] == 'Exercise' or alert['status'] == 'System' or alert['status'] == 'Test' or alert['status'] == 'Draft':
                    log.info("Skipping alert with status of '%s': %s" % (alert['status'], alert))
                    continue
                if alert is None or 'effective' not in alert or 'expires' not in alert or 'onset' not in alert or 'ends' not in alert:
                    log.info('Malformed alert (skipping): %s' % alert)
                    continue
                id        = alert['id']
                parameters = NWSPoller.alert_parameters(alert)
                effective = parse(alert['effective'], tzinfos=tzinfos).timestamp()
                expires   = parse(alert['expires'], tzinfos=tzinfos).timestamp()
                # Stored as the nothing NWS sent.  Substituting a message
                # time here is what forced alert_window() to guess the
                # substitution back out again -- and what made an alert with
                # no onset impossible to store at all.
                onset     = parse(alert['onset'], tzinfos=tzinfos).timestamp() \
                    if alert['onset'] is not None else None
                ends      = parse(alert['ends'], tzinfos=tzinfos).timestamp() \
                    if alert['ends'] is not None else None
                if id in expired_ids:
                    log.info('found expired alert (skipping): %s' % id)
                elif expires <= (time.time() - 24.0 * 60.0 * 60.0):  # Don't be so quick to stop showing expired alerts.  NWS doesn't reissue them quickly enough.
                    log.info('alert is past expiration time of %s (skipping): %s' % (timestamp_to_string(expires), alert['id']))
                elif alert['status'] == 'Exercise':
                    log.info("Skipping alert with status of 'Exercise': ID: %s, Description: %s" % (alert['id'], alert['description']))
                elif alert['status'] == 'System':
                    log.info("Skipping alert with status of 'System': ID: %s, Description: %s" % (alert['id'], alert['description']))
                elif alert['status'] == 'Test':
                    log.info("Skipping alert with status of 'Test': ID: %s, Description: %s" % (alert['id'], alert['description']))
                elif alert['status'] == 'Draft':
                    log.info("Skipping alert with status of 'Draft': ID: %s, Description: %s" % (alert['id'], alert['description']))
                else:
                    record = Forecast(
                        interval         = NWS.get_interval(ForecastType.ALERTS),
                        latitude         = latitude,
                        longitude        = longitude,
                        usUnits          = weewx.US,                # Dummy
                        generatedTime    = int(effective),
                        number           = alertCount,
                        name             = alert['event'],
                        startTime        = onset,
                        expirationTime   = expires,
                        id               = id,
                        endTime          = ends,
                        isDaytime        = True,                    # Dummy
                        outTemp          = 0.0,                     # Dummy
                        outTempTrend     = '',                      # Dummy
                        pop              = None,                    # Dummy
                        dewpoint         = None,                    # Dummy
                        outHumidity      = None,                    # Dummy
                        windSpeed        = None,                    # Dummy
                        windSpeed2       = None,                    # Dummy
                        windDir          = None,                    # Dummy
                        iconUrl          = '',                      # Dummy
                        shortForecast    = alert['headline'],
                        detailedForecast = alert['description'],
                        instruction      = alert['instruction'],
                        sent             = parse(alert['sent'], tzinfos=tzinfos).timestamp(),
                        status           = alert['status'],
                        messageType      = alert['messageType'],
                        category         = alert['category'],
                        severity         = alert['severity'],
                        certainty        = alert['certainty'],
                        urgency          = alert['urgency'],
                        sender           = alert['sender'],
                        senderName       = alert['senderName'],
                        nwsHeadline      = None,
                        # Not required: every alert in the feed carries both,
                        # but a missing one is no reason to drop the alert.
                        areaDesc         = alert.get('areaDesc'),
                        response         = alert.get('response'),
                        parameters       = json.dumps(parameters),
                        )
                    if 'NWSheadline' in parameters:
                        # NWS sends a LIST of strings, and every entry is
                        # kept, in order.  Through 6.1.1 only the last
                        # survived, and an empty list raised and dropped the
                        # whole alert.  The banner is extra, never a reason
                        # to lose the alert: a bare string is a list of one
                        # (joining it would spell it out letter by letter),
                        # and anything that is not text is passed over.
                        given = parameters['NWSheadline']
                        if isinstance(given, str):
                            given = [given]
                        elif not isinstance(given, list):
                            given = []
                        headlines = [h for h in given if isinstance(h, str) and h]
                        record.nwsHeadline = ', '.join(headlines) if headlines else None
                    alertCount += 1
                    log.debug('compose_alert_records: yielding record %s' % record)
                    yield record
            except Exception as e:
                log.info('malformed alert (skipping): %s, %s' % (feature, e))

    @staticmethod
    def sanity_check_json(response_text: str, j: Dict[str, Any], forecast_type: ForecastType) -> Optional[str]:
        if forecast_type == ForecastType.ALERTS:
            return NWSPoller.sanity_check_alerts_json(response_text, j)
        else:
            return NWSPoller.sanity_check_forecast_json(response_text, j, forecast_type)

    @staticmethod
    def check_for_entry(response_text: str, d: Dict[str, Any], path: List[str], allow_none: bool) -> Tuple[Any, Optional[str]]:
        """Returns entry, None if entry exists, else None, error_msg"""
        sub_dict = d
        parent_str: str = ''
        for element in path:
            if type(sub_dict) != dict:
                return None, '%s[%s] is not a dict. response.text: %s' % (parent_str, element, response_text)
            if element not in sub_dict:
                if parent_str == '':
                    return None, '%s not found; response.text: %s' % (element, response_text)
                else:
                    return None, '%s not found in %s; response.text: %s' % (element, parent_str, response_text)
            if sub_dict[element] == None:
                if allow_none:
                    return None, None
                else:
                    return None, '%s[%s] is None. response.text: %s' % (parent_str, element, response_text)
            parent_str += '[%s]' % element
            sub_dict = sub_dict[element]
        return sub_dict, None # subdict is actually the element

    # In every check_for_*_entries below, a None that allow_none admitted
    # moves on to the NEXT path.  Through 6.1.2 it returned instead, so the
    # paths after it in the same list were never checked: a null onset
    # waved ends through unexamined.

    @staticmethod
    def check_for_date_entries(response_text: str, d: Dict[str, Any], paths: List[List[str]], allow_none: bool = False) -> Optional[str]:
        for path in paths:
            element, err = NWSPoller.check_for_entry(response_text, d, path, allow_none)
            if err:
                return err
            if element is None:
                continue
            if type(element) is not str:
                return 'Expected date string: %s:%s. response.text: %s' % (path, element, response_text)
            tzinfos = {'UTC': tz.gettz("UTC")}
            try:
                _ = parse(element, tzinfos=tzinfos).timestamp()
            except Exception as e:
                return '%s: Could not parse %s as a date: %s(%s)). response.text: %s' % (path, element, e, type(e), response_text)
        return None

    @staticmethod
    def check_for_int_entries(response_text: str, d: Dict[str, Any], paths: List[List[str]], allow_none: bool = False) -> Optional[str]:
        for path in paths:
            element, err = NWSPoller.check_for_entry(response_text, d, path, allow_none)
            if err:
                return err
            if element is None:
                continue
            if not isinstance(element, int):
                return '%s: int expected, found %s(%s). response.text: %s' % (path, element, type(element), response_text)
        return None

    @staticmethod
    def check_for_list_entries(response_text: str, d: Dict[str, Any], paths: List[List[str]], allow_none: bool = False) -> Optional[str]:
        for path in paths:
            element, err = NWSPoller.check_for_entry(response_text, d, path, allow_none)
            if err:
                return err
            if element is None:
                continue
            if not isinstance(element, list):
                return '%s: list expected, found %s(%s). response.text: %s' % (path, element, type(element), response_text)
        return None

    @staticmethod
    def check_for_str_entries(response_text: str, d: Dict[str, Any], paths: List[List[str]], allow_none: bool = False) -> Optional[str]:
        for path in paths:
            element, err = NWSPoller.check_for_entry(response_text, d, path, allow_none)
            if err:
                return err
            if element is None:
                continue
            if not isinstance(element, str):
                return '%s: str expected, found %s(%s). response.text: %s' % (path, element, type(element), response_text)
        return None

    @staticmethod
    def check_for_dict_entries(response_text: str, d: Dict[str, Any], paths: List[List[str]], allow_none: bool = False) -> Optional[str]:
        for path in paths:
            element, err = NWSPoller.check_for_entry(response_text, d, path, allow_none)
            if err:
                return err
            if element is None:
                continue
            if not isinstance(element, dict):
                return '%s: dict expected, found %s(%s). response.text: %s' % (path, element, type(element), response_text)
        return None

    # Note: there is deliberately no check_for_float_entries: json does not
    # distinguish 15 from 15.0, and NWS emits both for fractional-capable
    # fields, so a float-only check would spuriously reject whole numbers.
    # Use check_for_number_entries.

    @staticmethod
    def check_for_number_entries(response_text: str, d: Dict[str, Any], paths: List[List[str]], allow_none: bool = False) -> Optional[str]:
        for path in paths:
            element, err = NWSPoller.check_for_entry(response_text, d, path, allow_none)
            if err:
                return err
            if element is None:
                continue
            if not isinstance(element, float) and  not isinstance(element, int):
                return '%s: float or int expected, found %s(%s). response.text: %s' % (path, element, type(element), response_text)
        return None

    @staticmethod
    def check_for_bool_entries(response_text: str, d: Dict[str, Any], paths: List[List[str]], allow_none: bool = False) -> Optional[str]:
        for path in paths:
            element, err = NWSPoller.check_for_entry(response_text, d, path, allow_none)
            if err:
                return err
            if element is None:
                continue
            if not isinstance(element, bool):
                return '%s: bool expected, found %s(%s). response.text: %s' % (path, element, type(element), response_text)
        return None

    @staticmethod
    def sanity_check_alerts_json(response_text: str, j: Dict[str, Any]) -> Optional[str]:
        err = NWSPoller.check_for_list_entries(response_text, j, [['features']])
        if err:
            return err
        for feature in j['features']:
            err = NWSPoller.check_for_str_entries(response_text, feature, [['properties','status']])
            if err:
                return err
            if feature['properties']['status'] == 'Exercise' or feature['properties']['status'] == 'System' or feature['properties']['status'] == 'Test' or feature['properties']['status'] == 'Draft':
                continue
            err = NWSPoller.check_for_str_entries(response_text, feature, [
                    ['properties','id'],
                    ['properties','messageType'],
                    ['properties','category'],
                    ['properties','severity'],
                    ['properties','certainty'],
                    ['properties','urgency'],
                    ['properties','sender'],
                    ['properties','senderName'],
                    ])
            if err:
                return err
            # The TEXT.  Each must be PRESENT and any may be NULL.  NWS sends a
            # null description and instruction on some short-lived updates --
            # a Coastal Flood Advisory's "will expire at 2 PM" Update, twice
            # (2026-11-01, 2026-12-09) -- and through 6.1.2 description was in
            # the list above, so that one alert threw away the whole reply for
            # its whole life.  Headline goes with them: CAP makes it optional,
            # and a card has the event name over it and the NWSheadline
            # parameter to stand in for it.
            err = NWSPoller.check_for_str_entries(response_text, feature, [
                    ['properties','headline'],
                    ['properties','description'],
                    ['properties','instruction'],
                    ], True)
            if err:
                return err
            # The MESSAGE times.  NWS always says when it spoke, when the
            # message takes effect and when it goes stale -- 356 of 356 in a
            # national sample -- so a reply missing one is malformed.
            err = NWSPoller.check_for_date_entries(response_text, feature, [
                    ['properties','effective'],
                    ['properties','expires'],
                    ])
            if err:
                return err
            # The EVENT times.  Both must be PRESENT and either may be NULL:
            # an alert need not say when the weather starts, or when it stops.
            # Through 6.0 onset was in the list above, so one such alert threw
            # away the whole reply -- every alert for that station, until NWS
            # sent a batch without one.  In the sample that was 3 alerts of
            # 356, two of them Evacuation Immediate.
            err = NWSPoller.check_for_date_entries(response_text, feature, [
                    ['properties','onset'],
                    ['properties','ends'],
                    ], True)
            if err:
                return err
        return None

    @staticmethod
    def sanity_check_forecast_json(response_text: str, j: Dict[str, Any], forecast_type: ForecastType) -> Optional[str]:
        # compose_forecast_records dereferences j['geometry']['coordinates']
        # (the gridpoint polygon check).
        err = NWSPoller.check_for_dict_entries(response_text, j, [
                ['geometry'],
                ])
        if err:
            return err

        err = NWSPoller.check_for_list_entries(response_text, j, [
                ['geometry','coordinates'],
                ])
        if err:
            return err

        err = NWSPoller.check_for_date_entries(response_text, j, [
                ['properties','updateTime'],
                ])
        if err:
            return err

        err = NWSPoller.check_for_str_entries(response_text, j, [
                ['properties','units'],
                ])
        if err:
            return err

        # THE unit invariant for this whole extension, asserted in the one
        # place that can act on it: everything downstream -- the schema, the
        # dewpoint conversion at compose time, the ValueHelpers the tags hand
        # out -- takes the stored numbers to be US.  api.weather.gov answers
        # 'us' unless a URL asks otherwise, and a user CAN ask otherwise, by
        # pasting a gridpoint URL carrying ?units=si into
        # one_hour_forecast_url / twelve_hour_forecast_url.  Rejecting the
        # reply is right: a forecast we would silently mislabel is worse than
        # no new forecast, and the log line says exactly what to change.
        units = j['properties']['units']
        if units != 'us':
            return ('%s: Expecting US units from NWS but the reply says %r.  If a '
                    'forecast url in weewx.conf carries "?units=si", remove it.'
                    % (forecast_type, units))

        err = NWSPoller.check_for_list_entries(response_text, j, [
                ['properties','periods'],
                ])
        if err:
            return err

        unknown_icons = 0
        for period in j['properties']['periods']:

            # The following are sometimes None.  We'll have to live with it.
            # 'windSpeed'

            err = NWSPoller.check_for_str_entries(response_text, period, [
                    ['name'],
                    ['icon'],
                    ['shortForecast'],
                    ['detailedForecast'],
                    ['startTime'],
                    ['endTime'],
                    ])
            if err:
                return err

            err = NWSPoller.check_for_str_entries(response_text, period, [
                    ['temperatureTrend'],
                    ], allow_none = True)
            if err:
                return err

            # Sometimes NWS produces an unknown icon (which doesn't exist).
            # "https://api.weather.gov/icons/land/night/unknown?size=medium"
            # This USED to fail the whole reply.  That threw away an entire
            # forecast -- up to 156 periods -- over one missing glyph, and the
            # site then served the previous forecast until NWS sent a clean
            # one.  The period is kept now: it is good data apart from the
            # icon, and the report tags render such a period with an empty
            # icon box rather than a broken image (api.weather.gov answers 400
            # for that URL, so it must not be linked).  Counted here and
            # logged once for the reply, below -- never once per period, since
            # a bad reply could carry a hundred and drown out the signal.
            if 'unknown' in period['icon']:
                unknown_icons += 1

            err = NWSPoller.check_for_str_entries(response_text, period, [
                    ['windDirection'],
                    ], allow_none = True)
            if err:
                return err

            try:
                _ = datetime.datetime.fromisoformat(period['startTime']).timestamp()
            except Exception as e:
                return '%s: Cannot decode startTime: %s: %s(%s).' % (forecast_type, period['startTime'], e, type(e))

            try:
                _ = datetime.datetime.fromisoformat(period['endTime']).timestamp()
            except Exception as e:
                return '%s: Cannot decode endTime: %s: %s(%s).' % (forecast_type, period['endTime'], e, type(e))

            # windSpeed needs validation (it it is not None)
            if 'windSpeed' not in period or period['windSpeed'] is None:
                return '%s: Missing windSpeed: %s' % (forecast_type, period)
            else:
                try:
                    windSpeedStr = period['windSpeed']
                    windSpeedArray = windSpeedStr.split()
                    _ = to_int(windSpeedArray[0])
                    if len(windSpeedArray) == 2:
                        _ = None
                        windSpeedUnit = windSpeedArray[1]
                    else:
                        _ = to_int(windSpeedArray[2])
                        windSpeedUnit = windSpeedArray[3]
                    if windSpeedUnit != "mph":
                        return '%s: Expecting windspeed to be in MPH but found %s.' % (forecast_type, windSpeedUnit)
                except Exception as e:
                    return '%s: Couldn\'t decode windspeed %s: %s(%s)' % (forecast_type, windSpeedStr, e, type(e))

            err = NWSPoller.check_for_int_entries(response_text, period, [
                    ['number'],
                    ['temperature'],
                    ])
            if err:
                return err

            err = NWSPoller.check_for_bool_entries(response_text, period, [
                    ['isDaytime'],
                    ])
            if err:
                return err

            if forecast_type == ForecastType.ONE_HOUR:
                err = NWSPoller.check_for_int_entries(response_text, period, [
                        ['probabilityOfPrecipitation','value'],
                        ])
                if err:
                    return err

                err = NWSPoller.check_for_int_entries(response_text, period, [
                        ['relativeHumidity', 'value'],
                        ], allow_none = True)
                if err:
                    return err

                # Log message if relativeHumidity is missing.
                if 'relativeHumidity' not in period or period['relativeHumidity'] is None:
                    return '%s: Missing relativeHumidity: %s' % (forecast_type, period)

                err = NWSPoller.check_for_number_entries(response_text, period, [
                        ['dewpoint', 'value'],
                        ], allow_none = True)
                if err:
                    return err

                # Log message if dewpoint is missing.
                if 'dewpoint' not in period or period['dewpoint'] is None:
                    return '%s: Missing dewpoint: %s' % (forecast_type, period)

                if err:
                    return err

        if unknown_icons != 0:
            log.info('%s: %d of %d periods carry NWS\'s `unknown` icon; storing '
                     'them (they render with an empty icon box).'
                     % (forecast_type, unknown_icons, len(j['properties']['periods'])))

        return None

    @staticmethod
    def compose_records(j, forecast_type: ForecastType, latitude: str, longitude: str) -> Iterator[Forecast]:
        if forecast_type == ForecastType.ALERTS:
            yield from NWSPoller.compose_alert_records(j, latitude, longitude)
        else:
            yield from NWSPoller.compose_forecast_records(j, forecast_type, latitude, longitude)

    @staticmethod
    def compose_forecast_records(j, forecast_type: ForecastType, latitude: str, longitude: str) -> Iterator[Forecast]:

        if not NWS.check_latlong_against_nws_polygon(float(latitude), float(longitude), j['geometry']['coordinates']):
            log.warning("Lat/Long %s/%s does not fall within bounds of forecast's polygon (due to NWS Bug)." % (latitude, longitude))

        # 2020-05-18T22:02:26+00:00
        log.debug('compose_forecast_records(%s): updateTime: %s' % (forecast_type, j['properties']['updateTime']))
        tzinfos = {'UTC': tz.gettz("UTC")}
        updateTime = parse(j['properties']['updateTime'], tzinfos=tzinfos).timestamp()
        log.debug('compose_forecast_records(%s): updateTime: %s' % (forecast_type, timestamp_to_string(updateTime)))

        # Always US, and checked HERE rather than trusted, because the
        # sanity check is not the only way in: --insert-forecast composes a
        # saved json file straight into a database without it.  One unit
        # system in this database, one place that says so, and no branch to
        # get out of step with it.  The polling path rejects such a reply
        # earlier and more politely; this is the backstop for every other
        # caller.
        if j['properties']['units'] != 'us':
            raise ValueError(
                'Expecting US units from NWS but this forecast says %r; refusing to '
                'compose records that would be stored as US.'
                % j['properties']['units'])
        units = weewx.US

        for period in j['properties']['periods']:
            windSpeedStr = period['windSpeed']
            if windSpeedStr is None:
                windSpeed = None
                windSpeed2 = None
            else:
                windSpeedArray = windSpeedStr.split()
                windSpeed = to_int(windSpeedArray[0])
                if len(windSpeedArray) == 2:
                    windSpeed2 = None
                    windSpeedUnit = windSpeedArray[1]
                else:
                    windSpeed2 = to_int(windSpeedArray[2])
                    windSpeedUnit = windSpeedArray[3]
                if windSpeedUnit != "mph":
                    log.info('compose_forecast_records(%s): expecting windspeed to be in MPH but found %s, please file an issue on github.' % (forecast_type, windSpeedUnit))
            record = Forecast(
                interval         = NWS.get_interval(forecast_type),
                latitude         = latitude,
                longitude        = longitude,
                usUnits          = units,
                generatedTime    = int(updateTime),
                number           = period['number'],
                name             = period['name'],
                startTime        = datetime.datetime.fromisoformat(period['startTime']).timestamp(),
                expirationTime   = None,
                id               = None,
                endTime          = datetime.datetime.fromisoformat(period['endTime']).timestamp(),
                isDaytime        = period['isDaytime'],
                outTemp          = to_float(period['temperature']),
                outTempTrend     = period['temperatureTrend'],
                pop              = period['probabilityOfPrecipitation']['value'],
                dewpoint         = round(period['dewpoint']['value'] * 9.0 / 5.0 + 32.0) if forecast_type == ForecastType.ONE_HOUR and 'dewpoint' in period and period['dewpoint'] is not None else None,
                outHumidity      = period['relativeHumidity']['value'] if forecast_type == ForecastType.ONE_HOUR and 'relativeHumidity' in period and period['relativeHumidity'] is not None else None,
                windSpeed        = windSpeed,
                windSpeed2       = windSpeed2,
                windDir          = NWSPoller.translate_wind_dir(period['windDirection']),
                iconUrl          = period['icon'],
                shortForecast    = period['shortForecast'],
                detailedForecast = period['detailedForecast'],
                instruction      = None,
                sent             = None,
                status           = None,
                messageType      = None,
                category         = None,
                severity         = None,
                certainty        = None,
                urgency          = None,
                sender           = None,
                senderName       = None,
                nwsHeadline      = None,
                areaDesc         = None,
                response         = None,
                parameters       = None)
            # Work around NWS breakage.  Until NWS patches the problem, iconUrl might not be a full URL.
            if not record.iconUrl.startswith('http'):
                # Only do this workaround if the icons is not the missing icon.
                # This is because missing will be a relative url.
                if 'missing' not in record.iconUrl:
                    record.iconUrl = 'https://api.weather.gov/' + record.iconUrl
            yield record

    @staticmethod
    def translate_wind_dir(wdir_str) -> Optional[float]:
        if wdir_str == 'N':
            return 0.0
        elif wdir_str == 'NNE':
            return 22.5
        elif wdir_str == 'NE':
            return 45.0
        elif wdir_str == 'ENE':
            return 67.5
        elif wdir_str == 'E':
            return 90.0
        elif wdir_str == 'ESE':
            return 112.5
        elif wdir_str == 'SE':
            return 135.0
        elif wdir_str == 'SSE':
            return 157.5
        elif wdir_str == 'S':
            return 180.0
        elif wdir_str == 'SSW':
            return 202.5
        elif wdir_str == 'SW':
            return 225
        elif wdir_str == 'WSW':
            return 247.5
        elif wdir_str == 'W':
            return 270
        elif wdir_str == 'WNW':
            return 292.5
        elif wdir_str == 'NW':
            return 315
        elif wdir_str == 'NNW':
            return 337.5
        else:
            return None

# ---------------------------------------------------------------------------
# The vocabulary the $nwsforecast reporting tags below are built on.  These
# are NWS and CAP semantics -- how the feed names its periods, how its alert
# products are ranked and punctuated -- rather than any one skin's taste, so
# they live here where every skin gets the same answer.

# NWS's own severity ranking, most serious first.  An unrecognized value
# sorts last rather than raising: CAP permits values we have not seen.
ALERT_SEVERITY_RANK: Dict[str, int] = {
    'Extreme': 0, 'Severe': 1, 'Moderate': 2, 'Minor': 3, 'Unknown': 4}

# The words nice_caps() must not touch.  NWS shouts its headlines, and
# str.title() over shouted text gives "11 Am Pdt" and "Nws".
ALERT_UPRIGHT_WORDS = frozenset([
    'AM', 'PM', 'PDT', 'PST', 'EDT', 'EST', 'CDT', 'CST', 'MDT', 'MST',
    'AKDT', 'AKST', 'HST', 'UTC', 'NWS', 'MPH', 'AQI', 'UV', 'II', 'III',
    'N', 'S', 'E', 'W', 'NE', 'NW', 'SE', 'SW', 'NNE', 'NNW', 'SSE',
    'SSW', 'ENE', 'ESE', 'WNW', 'WSW'])

# A CAP description's section headers, which arrive in three shapes: the
# common "* WHAT...", the colon form "* HEADER: text", and the tropical
# products' "* LOCATIONS AFFECTED" alone on its line with the content
# following as "- " sub-bullets.  Measured over an unfiltered national
# snapshot of api.weather.gov/alerts/active: 403 of the first, 32 of the
# second, and 874 sub-bullet lines.  Parsing is BY LINE and takes all three.
#
# The label set is NOT fixed -- the live feed also produces TIMING, WINDS,
# RELATIVE HUMIDITY, AFFECTED AREA, CHANGES and OUTFLOW WINDS -- so nothing
# here enumerates them.
ALERT_STAR_RE = re.compile(
    r"^\s*\*\s*([A-Z][A-Z0-9 ./&'-]{1,40}?)(?:\.\.\.|:\s+|\s+-\s+|\s*$)(.*)$")
ALERT_SUB_RE = re.compile(r'^\s*-\s+(\S.*)$')

# The same label shape WITHOUT the leading asterisk.  The severe-thunderstorm
# and flash-flood products write HAZARD..., SOURCE... and IMPACT... bare, and
# they are the three most useful lines in the alert: measured over an
# unfiltered national snapshot, 34 of 371 active alerts carry them, 102 labels
# in all, and no other bare label occurs.
#
# CONTENT AFTER THE ELLIPSIS IS REQUIRED, and that guard is the whole
# difference between this working and mangling the feed.  A starred label may
# be empty -- "* LOCATIONS AFFECTED" on its own line is legitimate, because
# the asterisk is itself the signal.  Bare, an empty tail is far more likely
# to be the END OF A WRAPPED SENTENCE: the same snapshot has a Red Flag
# Warning whose headline wraps onto a line reading "NEVADA...", which without
# this guard becomes a section heading in the middle of a sentence.  With it,
# all 102 real labels are kept and both false positives go.
ALERT_BARE_RE = re.compile(r"^([A-Z][A-Z0-9 ./&'-]{1,40}?)\.\.\.(\S.*)$")

# A starred line whose label is NOT a shouted header.  These are bullets, not
# sections: the warning products list their facts this way --
#
#     * Severe Thunderstorm Warning for...
#     * Until 730 PM EDT.
#     * At 651 PM EDT, a severe thunderstorm was located over Chatham...
#
# Before this they fell through to prose and the asterisk reached the page as
# raw punctuation.  Measured over an unfiltered national snapshot of 388
# active alerts, 38 carry such lines and 156 lines in all, led by Severe
# Thunderstorm Warning and Flash Flood Warning -- the most common warnings in
# the country, so this is among the most visible things on an alerts page.
#
# ALERT_STAR_RE is tried FIRST and still wins: "* WHAT...", "* CHANGES...None."
# and "* LOCATIONS AFFECTED" are headers because their label is all-caps.  The
# case split is the feed's own, not one we impose.
ALERT_STARRED_BULLET_RE = re.compile(r'^\s*\*\s+(\S.*)$')

class NWSForecastVariables(SearchList):
    def __init__(self, generator):
        SearchList.__init__(self, generator)

        self.formatter = generator.formatter
        self.converter = generator.converter

        nws_dict = generator.config_dict.get('NWS', {})
        self.binding = nws_dict.get('data_binding', 'nws_binding')

        self.latitude, self.longitude = NWS.get_lat_long(generator.config_dict)

    def get_extension_list(self, timespan, db_lookup) -> List[Dict[str, 'NWSForecastVariables']]:
        return [{'nwsforecast': self}]

    @property
    def icon_sprite(self) -> str:
        """The <symbol> definitions every $nwsforecast.icon() refers to.
        Emit this ONCE per page; a <use> with no symbol to point at draws
        nothing.  See bin/user/nwsicons.py for the id and class contracts."""
        return nwsicons.sprite()

    def icon(self, icon_url: Optional[str], cls: str = 'wxi') -> str:
        """A period's icon URL as ready-to-drop markup: an <svg><use> naming
        the drawn symbol, an <img> at NWS's own image for a condition this
        release has no symbol for (which is logged, once per weewxd run), or an
        empty box for a period NWS itself has no icon for."""
        return nwsicons.icon(icon_url, cls)

    def icon_name(self, icon_url: Optional[str]) -> Tuple[str, bool, bool]:
        """(condition, is_night, known) parsed out of a period's icon URL --
        for a skin that would rather draw its own icon than re-implement the
        parsing.  Handles the ',NN' chance suffix and the 'sct/fog' composite
        (the first condition wins; the period's own text carries the 'then')."""
        return nwsicons.icon_name(icon_url)

    def one_hour_forecasts(self, max_forecasts:Optional[int]=None) -> List[Dict[str, Any]]:
        return self.forecasts(ForecastType.ONE_HOUR, max_forecasts)

    def twelve_hour_forecasts(self, max_forecasts:Optional[int]=None) -> List[Dict[str, Any]]:
        return self.forecasts(ForecastType.TWELVE_HOUR, max_forecasts)

    def alerts(self) -> List[Dict[str, Any]]:
        """Returns the latest alert records."""
        raw_rows = self.getLatestForecastRows(ForecastType.ALERTS)

        rows = []
        for raw_row in raw_rows:
            row = {}
            row['latitude']    = raw_row['latitude']
            row['longitude']   = raw_row['longitude']
            # Times, so the converter has nothing to do -- but see _wrap():
            # the FORMATTER is this report's, which is what makes an alert's
            # instants print the way the rest of the report's times print.
            row['effective']   = self._wrap(raw_row['generatedTime'], 'dateTime')
            row['onset']       = self._wrap(raw_row['startTime'], 'dateTime')
            row['expires']     = self._wrap(raw_row['expirationTime'], 'dateTime')
            row['id']          = raw_row['id']
            row['ends']        = self._wrap(raw_row['endTime'], 'dateTime')
            row['event']       = raw_row['name']
            row['headline']    = raw_row['shortForecast']
            row['description'] = raw_row['detailedForecast']
            row['instructions'] = raw_row['instruction']
            row['sent']        = self._wrap(raw_row['sent'], 'dateTime')
            row['status']      = raw_row['status']
            row['messageType'] = raw_row['messageType']
            row['category']    = raw_row['category']
            row['severity']    = raw_row['severity']
            row['certainty']   = raw_row['certainty']
            row['urgency']     = raw_row['urgency']
            row['sender']      = raw_row['sender']
            row['senderName']  = raw_row['senderName']
            row['nwsHeadline'] = raw_row['nwsHeadline']
            row['areaDesc']    = raw_row['areaDesc']
            row['response']    = raw_row['response']
            # NWS's parameters object, parsed: a dict of lists, empty when
            # none was stored -- a row written before 6.1.2 has none.
            try:
                row['parameters'] = json.loads(raw_row['parameters']) if raw_row['parameters'] else {}
            except ValueError:
                row['parameters'] = {}
            rows.append(row)
        return rows

    def alert_count(self) -> int:
        return len(self.getLatestForecastRows(ForecastType.ALERTS))

    # ---- shaping the forecast feed for a report -------------------------
    #
    # These take the ValueHelper-wrapped records THIS class returns --
    # one_hour_forecasts(), twelve_hour_forecasts() -- not raw database rows.
    # They index p['startTime'].raw and p['outTemp'].raw, so a caller handing
    # them rows straight out of the database gets an AttributeError.

    @staticmethod
    def days(periods: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Twelve-hour periods grouped by the CALENDAR DAY each one starts in.

        Not by walking day/night pairs: at 05:35 the feed leads with
        "Overnight" (01:00-06:00) followed by "Tuesday" (06:00-18:00), and a
        pair-walk gives Overnight a row of its own -- so one date appears on
        two consecutive rows and the leading one gets labeled "Tonight" at
        dawn.  Grouping by start date is also how NWS itself reads: "Tuesday
        Night" starts on Tuesday and belongs to Tuesday, though it ends on
        Wednesday.

        No slicing happens here.  How many rows to draw is a judgment about
        the page, not a fact about the feed, so the caller takes [0:7] or
        whatever suits it.  Note the last date the feed reaches often holds
        only a night, with no high to show -- a caller that draws every date
        it is given should expect `day` and `hi` to be None on that row.
        """
        by_date: Dict[Any, List[Dict[str, Any]]] = {}
        for p in periods:
            when = p['startTime'].raw
            # Skipped, not grouped under a guessed date, and skipped for the
            # same reason hour_days() and points() skip: a period with no
            # start cannot be placed on a day at all, and this runs from a
            # Cheetah #set, which #errorCatcher Echo does NOT catch -- so
            # letting fromtimestamp(None) raise would take the whole page
            # down rather than losing one row.
            if when is None:
                continue
            by_date.setdefault(datetime.datetime.fromtimestamp(when).date(), []).append(p)
        today = datetime.datetime.now().date()
        out: List[Dict[str, Any]] = []
        for d in sorted(by_date):
            group = sorted(by_date[d], key=lambda p: p['startTime'].raw)
            day = None
            nights = []
            for p in group:
                if p['isDaytime']:
                    if day is None:
                        day = p
                else:
                    nights.append(p)
            highs = [day['outTemp'].raw] if day is not None else []
            # Filtered for the same reason points() and week_range() filter:
            # one absent temperature makes min() raise, and a report tag
            # called from a Cheetah #set directive raises THROUGH
            # #errorCatcher Echo -- the page would not render at all.
            lows = [p['outTemp'].raw for p in nights if p['outTemp'].raw is not None]
            out.append({
                'date': d,
                'label': 'Today' if d == today else d.strftime('%A'),
                'datestr': d.strftime('%b %-d'),
                'group': group,
                'day': day,
                'nights': nights,
                'hi': highs[0] if highs else None,
                'lo': min(lows) if lows else None,
            })
        return out

    @staticmethod
    def hour_days(records: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """One-hour records grouped by the calendar day each hour starts in.

        Calendar days, not a rolling 24-hour window, for the same reason
        days() groups by date: a window puts one date under two headings.

        Grouping only -- the plain numbers a chart needs are points(), called
        separately on a day's `rows`.  Chart geometry does not belong in a
        grouping function.
        """
        by_date: Dict[Any, List[Dict[str, Any]]] = {}
        for r in records:
            when = r['startTime'].raw
            if when is None:
                continue
            by_date.setdefault(
                datetime.datetime.fromtimestamp(when).date(), []).append(r)
        today = datetime.datetime.now().date()
        out: List[Dict[str, Any]] = []
        for d in sorted(by_date):
            rows = sorted(by_date[d], key=lambda r: r['startTime'].raw)
            out.append({
                'date': d,
                'key': d.strftime('%Y-%m-%d'),
                'label': 'Today' if d == today else d.strftime('%a'),
                'datestr': d.strftime('%b %-d'),
                'rows': rows,
            })
        return out

    @staticmethod
    def points(records: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Hourly records as the plain numbers a chart does arithmetic on.

        Unwrapping the ValueHelpers ONCE here keeps `.raw` out of templates
        and gives chart code one shape to expect.  An hour with no time or no
        temperature cannot be plotted at all, so it is DROPPED rather than
        left to break min()/max(); dew point and chance of rain are allowed
        to be absent and every consumer must guard them.
        """
        out: List[Dict[str, Any]] = []
        for r in records:
            when = r['startTime'].raw
            temp = r['outTemp'].raw
            if when is None or temp is None:
                continue
            out.append({
                'startTime': int(when),
                'outTemp': temp,
                'dewpoint': r['dewpoint'].raw,
                'pop': r['pop'].raw,
                'isDaytime': bool(r['isDaytime']),
            })
        return out

    @staticmethod
    def week_range(days: List[Dict[str, Any]]) -> Tuple[float, float]:
        """(min, max) temperature across every period in the given days(),
        so each day's bar can be positioned against one shared scale.

        Hands back (0.0, 1.0) when there is nothing to measure.  That is a
        placeholder, not a range: a caller must not caption it as one.
        """
        vals = [p['outTemp'].raw for d in days for p in d['group']
                if p['outTemp'].raw is not None]
        if not vals:
            return 0.0, 1.0
        return min(vals), max(vals)

    @staticmethod
    def line_label(period: Dict[str, Any]) -> str:
        """NWS's own period name, kept only where it says something the row
        does not.  On the Tuesday row "Tuesday Night" is just "Night";
        "Overnight" is not, so it stays."""
        if period['isDaytime']:
            return 'Day'
        name = period['name'] or ''
        if name.endswith('Night') or name == 'Tonight':
            return 'Night'
        return name or 'Night'

    # ---- alert semantics ------------------------------------------------

    @staticmethod
    def nice_caps(text: Optional[str]) -> str:
        """Title case that survives NWS's acronyms.  NWS shouts its
        headlines, and str.title() over shouted text gives "11 Am Pdt"."""
        return ' '.join(
            w if w.strip(".,;:()").upper() in ALERT_UPRIGHT_WORDS else w.title()
            for w in (text or '').split())

    @classmethod
    def parse_description(cls, desc: Optional[str]) -> List[Dict[str, Any]]:
        """A CAP description as [{'label', 'paragraphs', 'bullets'}, ...]; an
        empty label is unlabeled prose, which is what three quarters of real
        alerts are entirely.

        Dicts rather than a 3-tuple deliberately: this is a public tag, and a
        fixed-width tuple could never gain a field without breaking every
        caller.  The live feed keeps producing shapes nobody predicted -- the
        three separator forms, the tropical products' sub-bullets -- so three
        fields is not safely the final answer.

        A starred line is a HEADER when its label is shouted ("* WHAT...",
        "* LOCATIONS AFFECTED") and a BULLET otherwise ("* Until 730 PM EDT.").
        That split is the feed's own convention rather than one imposed here.

        In this feed a single newline is ALWAYS teletype soft wrapping and a
        blank line is ALWAYS a paragraph break, so text is always reflowed;
        the only judgment left is the measure, which is a stylesheet's job.
        """
        if not desc:
            return []
        blocks: List[List[Any]] = []      # each: [label, [para, ...], [bullet, ...]]

        def cur() -> List[Any]:
            if not blocks:
                blocks.append(['', [], []])
            return blocks[-1]

        mode = 'para'
        for raw in desc.split('\n'):
            line = raw.rstrip()
            if not line.strip():
                mode = 'break'
                continue
            m = ALERT_STAR_RE.match(line)
            if m:
                head = m.group(2).strip()
                blocks.append([cls.nice_caps(m.group(1).strip()),
                               [head] if head else [], []])
                mode = 'para'
                continue
            m = ALERT_BARE_RE.match(line)
            if m:
                blocks.append([cls.nice_caps(m.group(1).strip()),
                               [m.group(2).strip()], []])
                mode = 'para'
                continue
            m = ALERT_SUB_RE.match(line) or ALERT_STARRED_BULLET_RE.match(line)
            if m:
                cur()[2].append(m.group(1).strip())
                mode = 'bullet'
                continue
            block = cur()
            if mode == 'bullet' and block[2]:
                block[2][-1] += ' ' + line.strip()
            elif mode == 'break' or not block[1]:
                block[1].append(line.strip())
                mode = 'para'
            else:
                block[1][-1] += ' ' + line.strip()

        def unbanner(text: str) -> str:
            """The tropical statements banner a line with double asterisks --
            "**Tropical Storm Edouard Made Landfall**" -- and the banner can
            wrap, so the closing pair lands on the next source line and only
            meets the opening one after reflow.  Stripped here, once the
            paragraph is whole, rather than per line where it is invisible."""
            if len(text) > 4 and text.startswith('**') and text.endswith('**'):
                return text[2:-2].strip()
            return text

        out: List[Dict[str, Any]] = []
        for label, paras, bullets in blocks:
            paras = [unbanner(' '.join(p.split())) for p in paras if p.strip()]
            bullets = [' '.join(b.split()) for b in bullets if b.strip()]
            if paras or bullets:
                out.append({'label': label, 'paragraphs': paras, 'bullets': bullets})
        return out

    @staticmethod
    def alert_window(alert: Dict[str, Any]) -> Tuple[Optional[float], Optional[float], bool]:
        """(onset, finish, open_ended) in epoch seconds.

        EITHER EVENT TIME MAY BE ABSENT, and each falls back to the message
        time that answers the same question.  NWS says when it SPOKE on every
        alert -- effective and expires -- and does not always say when the
        WEATHER starts or stops.  So:

          onset  absent -> `effective`, which is CAP's own reading: an alert
                 that does not say when the event begins is in effect from the
                 moment the message is.
          finish absent -> `expires`, and `open_ended` says so, because about
                 one alert in ten has no end and a caller drawing a progress
                 bar must not divide by a span that does not exist.

        The fallbacks live HERE, not in the database, which stores the nothing
        NWS sent.  This is the function whose job is to reckon the window, so
        it is the place that resolves an absence; storing a message time under
        an event time's name is what 6.0 did, and it cost alert_window() a
        guess (open-ended INFERRED from `ends` equalling `expires`, with a
        false positive on an alert that genuinely ends when its message does).

        Getting the onset fallback wrong is not cosmetic: without it
        is_active() is false for every alert that has no onset, so
        alert_state() files an Evacuation Immediate that is in effect RIGHT
        NOW under `upcoming`.  Two of the three null-onset alerts in a
        national sample were exactly that.
        """
        onset = alert['onset'].raw
        effective = alert['effective'].raw
        expires = alert['expires'].raw
        ends = alert['ends'].raw
        open_ended = ends is None
        return (onset if onset is not None else effective,
                expires if open_ended else ends,
                open_ended)

    @classmethod
    def is_active(cls, alert: Dict[str, Any], now: Optional[float] = None) -> bool:
        """Whether the alert is in effect at `now` (default: this instant).

        `now` is a parameter so a caller sorting or rendering a batch can
        pass ONE instant to every call -- otherwise a card can change status
        part way through a sort and the order stops being a total order.
        """
        now = datetime.datetime.now().timestamp() if now is None else now
        onset, finish, _open = cls.alert_window(alert)
        return (onset is not None and onset <= now
                and (finish is None or now <= finish))

    @classmethod
    def alert_state(cls, alert: Dict[str, Any],
                    now: Optional[float] = None) -> str:
        """'active', 'upcoming' or 'ended' -- total and mutually exclusive.

        THE MIDDLE RULE IS THE ONE THAT MATTERS, and it is stated here so that
        every consumer, in any language, gets it the same way:

          active    is_active() is true.
          ended     `finish` is present and now is past it, WHATEVER THE
                    ONSET SAYS.
          upcoming  everything else.

        Spelling `ended` as "started but not active" is the obvious way and it
        is WRONG.  NWS does not always give an onset, and an alert with no
        onset whose window has already closed is ended -- but `started` is
        false for it, so that spelling files it as upcoming.  Two skins wrote
        this classification independently and both got it wrong, from opposite
        directions; that is why it is a tag rather than each skin's business.

        `now` is a parameter for the same reason it is on is_active(): a
        caller classifying a batch passes ONE instant, so an alert cannot
        change category part way through the walk.
        """
        now = datetime.datetime.now().timestamp() if now is None else now
        if cls.is_active(alert, now):
            return 'active'
        _onset, finish, _open = cls.alert_window(alert)
        if finish is not None and now > finish:
            return 'ended'
        return 'upcoming'

    @classmethod
    def ordered(cls, alerts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """In effect first, then most serious first -- the order a reader
        needs, which is not the order the feed arrives in.  One `now` for the
        whole sort; see is_active()."""
        now = datetime.datetime.now().timestamp()
        return sorted(alerts, key=lambda a: (
            0 if cls.is_active(a, now) else 1,
            ALERT_SEVERITY_RANK.get(a['severity'], 9),
            # The same instant alert_window() reports, so the order a reader
            # sees agrees with the window each card draws.  An alert with no
            # onset began when its message took effect; ranking it at `now`
            # instead would float it to the wrong end of its severity group.
            cls.alert_window(a)[0] if a['onset'].raw is None else a['onset'].raw))

    def _wrap(self, value: Any, obs: str) -> weewx.units.ValueHelper:
        """One stored value as a ValueHelper in THIS REPORT's units.

        The stored value is always in US units, and that is enforced rather
        than assumed: sanity_check_forecast_json rejects any reply whose
        properties.units is not 'us' (nws.py never sends a units parameter --
        it uses the gridpoint URLs NWS's /points endpoint hands back -- so a
        non-US reply means a user pasted ?units=si into a forecast url).
        Dewpoint, the one field NWS sends in Celsius even in a US reply, is
        converted at parse.  So US is the SOURCE.

        The report's converter is what makes it the TARGET, and passing it
        here is the whole of it, because a ValueHelper converts ONCE, when it
        is constructed, and never again.  Built without one -- as these were
        through 6.0 -- the helper holds degree_F for life: a skin set to
        metric got Fahrenheit out of .raw, and .format() did not save it
        either, since that formats whatever unit the helper is holding and
        labels it degF.  That is why the bug did not look like a units bug
        from inside a skin, and why the fix is not to stop reading .raw.

        The formatter goes in for the same reason: it carries this report's
        own [Units] formats and labels, so a time prints the way the rest of
        the report's times print.
        """
        group = weewx.units.obs_group_dict[obs]
        return weewx.units.ValueHelper(
            (value, weewx.units.USUnits[group], group),
            formatter=self.generator.formatter,
            converter=self.generator.converter)

    def forecasts(self, forecast_type: ForecastType, max_forecasts:Optional[int]=None) -> List[Dict[str, Any]]:
        """Returns the latest forecast records of the given type."""
        rows = self.getLatestForecastRows(forecast_type, max_forecasts)
        for row in rows:
            row['dateTime'] = self._wrap(row['dateTime'], 'dateTime')
            row['generatedTime'] = self._wrap(row['generatedTime'], 'dateTime')
            row['startTime'] = self._wrap(row['startTime'], 'dateTime')
            # Left as None rather than wrapped when absent: skins test the
            # SLOT (`if row['windSpeed2'] is not None`), not the value inside
            # it, so wrapping an absent one would change what they see.
            if row['expirationTime'] is not None:
                row['expirationTime'] = self._wrap(row['expirationTime'], 'dateTime')
            row['endTime'] = self._wrap(row['endTime'], 'dateTime')
            row['outTemp'] = self._wrap(row['outTemp'], 'outTemp')
            row['pop'] = self._wrap(row['pop'], 'pop')
            row['dewpoint'] = self._wrap(row['dewpoint'], 'dewpoint')
            row['outHumidity'] = self._wrap(row['outHumidity'], 'outHumidity')
            row['windSpeed'] = self._wrap(row['windSpeed'], 'windSpeed')
            if row['windSpeed2'] is not None:
                row['windSpeed2'] = self._wrap(row['windSpeed2'], 'windSpeed')
            row['windDir'] = self._wrap(row['windDir'], 'windDir')
            if row['sent'] is not None:
                row['sent'] = self._wrap(row['sent'], 'dateTime')
        return rows

    def getLatestForecastRows(self, forecast_type: ForecastType, max_forecasts: Optional[int]=None) -> List[Dict[str, Any]]:
        """get the latest forecast of the specified type"""
        try:
            dict = weewx.manager.get_manager_dict(self.generator.config_dict['DataBindings'],
                                                  self.generator.config_dict['Databases'],self.binding)
            with weewx.manager.open_manager(dict) as dbm:
                return NWSForecastVariables.fetch_records(dbm, forecast_type, self.latitude, self.longitude, max_forecasts)
        except Exception as e:
            log.error('getLatestForecastRows: %s (%s)' % (e, type(e)))
            weeutil.logger.log_traceback(log.error, "    ****  ")
            return []

    @staticmethod
    def fetch_records(dbm: weewx.manager.Manager, forecast_type: ForecastType, latitude, longitude, max_forecasts: Optional[int] = None) -> List[Dict[str, Any]]:
        for i in range(3):
            try:
                return NWSForecastVariables.fetch_records_internal(dbm, forecast_type, latitude, longitude, max_forecasts)
            except Exception as e:
                # Datbase locked exception has been observed.  If first try, print info and sleep 1s.
                if i < 2:
                    log.info('fetch_records failed with %s (%s), retrying.' % (e, type(e)))
                    time.sleep(1)
                else:
                    log.error('Fetch records failed with %s (%s).' % (e, type(e)))
                    weeutil.logger.log_traceback(log.error, "    ****  ")
        return []

    @staticmethod
    def fetch_records_internal(dbm: weewx.manager.Manager, forecast_type: ForecastType, latitude, longitude, max_forecasts: Optional[int] = None) -> List[Dict[str, Any]]:
        # Fetch last records inserted for this forecast_type
        # This is tricky.  Sometimes, servers return older forecasts (i.e., generated at a time older than the latest generated).
        # As such, we'd like to select only the records that match MAX(generatedTime).  Alas, if we do that, when multiple alerts are
        # in effect, only the effective alert with the latest generated time will be shown.  As such:
        # for forecasts:
        #     select where generatedTime = MAX(generatedTime)
        #     order by start time
        # for alerts:
        #     select where dateTime = MAX(dateTime)
        #     order by issued date (generatedTime in db, effective to the user)
        if forecast_type == ForecastType.ALERTS:
            time_select_phrase = "dateTime = (SELECT MAX(dateTime)"
            order_by_clause = "ORDER BY generatedTime desc"
        else:
            time_select_phrase = "generatedTime = (SELECT MAX(generatedTime)"
            order_by_clause = "ORDER BY startTime"
        select = "SELECT dateTime, interval, latitude, longitude, usUnits, generatedTime, number, name, startTime, expirationTime, id, endTime, isDaytime, outTemp, outTempTrend, pop, dewpoint, outHumidity, windSpeed, windSpeed2, windDir, iconUrl, shortForecast, detailedForecast, instruction, sent, status, messageType, category, severity, certainty, urgency, sender, senderName, nwsHeadline, areaDesc, response, parameters FROM archive WHERE %s FROM archive WHERE interval = %d AND latitude = %s AND longitude = %s) AND interval = %d AND latitude = %s AND longitude = %s %s" % (time_select_phrase, NWS.get_interval(forecast_type), latitude, longitude, NWS.get_interval(forecast_type), latitude, longitude, order_by_clause)
        records = []
        forecast_count = 0
        for row in dbm.genSql(select):
            EXP_TIME = 9
            END_TIME = 11
            # Only include if the record hasn't expired and, for alerts,
            # expiration_time has not been hit, and max_forecasts hasn't been
            # exceeded.  Don't be so strict with expiration time: NWS likes to
            # have alerts expire without issuing new ones in time.
            #
            # endTime is NULL for an alert NWS gave no end for, and its
            # message expiry is then the only bound there is -- which is what
            # this used to fake by storing expires in endTime at compose time.
            # A forecast always has an endTime, so this falls through to it.
            finish = row[END_TIME] if row[END_TIME] is not None else row[EXP_TIME]
            if finish is not None and time.time() < finish and (row[EXP_TIME] is None or row[EXP_TIME] > (time.time() - 24.0 * 60.0 * 60.0)) and (max_forecasts is None or forecast_count < max_forecasts):
                forecast_count += 1
                record = {}

                record['dateTime'] = row[0]
                record['interval'] = row[1]
                record['latitude'] = row[2]
                record['longitude'] = row[3]
                record['usUnits'] = row[4]
                record['generatedTime'] = row[5]
                record['number'] = row[6]
                record['name'] = row[7]
                record['startTime'] = row[8]
                record['expirationTime'] = row[9]
                record['id'] = row[10]
                record['endTime'] = row[11]
                record['isDaytime'] = row[12]
                record['outTemp'] = row[13]
                record['outTempTrend'] = row[14]
                record['pop'] = row[15]
                record['dewpoint'] = row[16]
                record['outHumidity'] = row[17]
                record['windSpeed'] = row[18]
                record['windSpeed2'] = row[19]
                record['windDir'] = row[20]
                record['iconUrl'] = row[21]
                record['shortForecast'] = row[22]
                record['detailedForecast'] = row[23]
                record['instruction'] = row[24]
                record['sent'] = row[25]
                record['status'] = row[26]
                record['messageType'] = row[27]
                record['category'] = row[28]
                record['severity'] = row[29]
                record['certainty'] = row[30]
                record['urgency'] = row[31]
                record['sender'] = row[32]
                record['senderName'] = row[33]
                record['nwsHeadline'] = row[34]
                record['areaDesc'] = row[35]
                record['response'] = row[36]
                record['parameters'] = row[37]

                records.append(record)
        return records

if __name__ == '__main__':
    usage = """%prog [options] [--help]"""

    weeutil.logger.setup('nws', {})

    def main():
        import optparse

        parser = optparse.OptionParser(usage=usage)
        parser.add_option('--binding', dest="binding", metavar="BINDING",
                          default='nws_binding',
                          help="The data binding to use. Default is 'nws_binding'.")
        parser.add_option('--test-point-in-polygon', dest='testpointinpolygon', action='store_true',
                          help='Test the point in polygon function.')
        parser.add_option('--test-requester', dest='testreq', action='store_true',
                          help='Test the forecast requester.  Requires specify --type, --latitude, --longitude.')
        parser.add_option('--test-parse-all-alerts', dest='testparseallalerts', action='store_true',
                          help='Test by feteching and parsing all NWS active alerts. [--print-records=True|False] (defaults to False).')
        parser.add_option('--type', dest='ty',
                          help='ALERTS|TWELVE_HOUR|ONE_HOUR')
        parser.add_option('--nws-database', dest='db',
                          help='Location of nws.sdb file (only works with sqlite3).')
        parser.add_option('--insert-forecast', dest='manually_insert_forecast', action='store_true',
                          help='Manually insert a forecast from a file.  Requires --nws-database, --type, --filename, --latitude, --longitude and --archive-interval')
        parser.add_option('--test-service', dest='testserv', action='store_true',
                          help='Test the NWS service.  Requires --latitude and --longitude.')
        parser.add_option('--test-multiple-gridpoints', dest='testmultigrid', action='store_true',
                          help='Test requesting 12H and 1H forecasts from multiple gridpoints.')
        parser.add_option('--check-grid', dest='checkgrid', action='store_true',
                          help='Check that NWS returns the correct gridpoint for --latitude/--longitude; if not, print the weewx.conf lines that hard code the correct gridpoint.')
        parser.add_option('--latitude', type='float', dest='lat',
                          help='The latitude of the station.')
        parser.add_option('--longitude', type='float', dest='long',
                          help='The longitude of the station.')
        parser.add_option('--archive_interval', type='int', dest='arcint',
                          default=300,
                          help='The archive interval.')
        parser.add_option('--view-criterion', dest='view_criterion',
                          help='ALL|LATEST|SUMMARY')
        parser.add_option('--view-forecasts', dest='view', action='store_true',
                          help='View forecast records.  Must specify --nws-database, --type and --view-criterion.')
        parser.add_option('--filename', type='str', dest='fname',
                          help='The filename from which to read the forecast.')
        parser.add_option('--print-records', dest='print_records',
                          default=False, action = 'store_true',
                          help='Print forecasts/alerts.')
        (options, args) = parser.parse_args()

        weeutil.logger.setup('nws', {})

        if options.manually_insert_forecast:
            if not options.ty:
                parser.error('--insert-forecast requires --type argument')
            forecast_type = decode_forecast_type(options.ty)
            if forecast_type == None:
                parser.error('--type must be one of: ALERTS|TWELVE_HOUR|ONE_HOUR')
            assert forecast_type is not None
            if not options.fname:
                parser.error('--insert-forecast requires --filename argument')
            if not options.db:
                parser.error('--insert-forecast requires --nws-database argument')
            if not options.lat or not options.long:
                parser.error('--test-service requires --latitude and --longitude arguments')
            manually_insert_forecast(forecast_type, options.fname, options.db, options.lat, options.long, options.arcint)

        if options.testpointinpolygon:
            test_point_in_polygon()

        if options.testreq:
            if not options.ty:
                parser.error('--test-requester requires --type ALERTS|TWELVE_HOUR|ONE_HOUR')
            forecast_type = decode_forecast_type(options.ty)
            if forecast_type == None:
                parser.error('--type must be one of: ALERTS|TWELVE_HOUR|ONE_HOUR')
            assert forecast_type is not None
            if not options.lat or not options.long:
                parser.error('--test-requestor requires --latitude and --longitude arguments')
            test_requester(forecast_type, options.lat, options.long)

        if options.testparseallalerts:
            test_parse_all_alerts(options.print_records)

        if options.testserv:
            if not options.lat or not options.long:
                parser.error('--test-service requires --latitude and --longitude arguments')
            test_service(options.lat, options.long, options.binding)

        if options.testmultigrid:
            test_forecast_requests_from_multiple_gridpoints()

        if options.checkgrid:
            if not options.lat or not options.long:
                parser.error('--check-grid requires --latitude and --longitude arguments')
            check_grid(options.lat, options.long)

        if options.view:
            if not options.db:
                parser.error('--view-forecasts requires --nws-database argument')
            if not options.view_criterion:
                parser.error('--view-forecasts requires --view-critereon argument')
            if not options.ty:
                parser.error('--view-forecasts requires --type argument')

            forecast_type = decode_forecast_type(options.ty)
            if forecast_type == None:
                parser.error('--type must be one of: ALERTS|TWELVE_HOUR|ONE_HOUR')
            assert forecast_type is not None

            criterion = decode_criterion(options.view_criterion)
            if criterion == None:
                parser.error('--vew-criterion must be one of: ALL|LATEST|SUMMARY')
            assert criterion is not None

            view_sqlite_database(options.db, forecast_type, criterion)

    def decode_forecast_type(ty: str) -> Optional[ForecastType]:
        if ty.upper() == 'ALERTS':
            return ForecastType.ALERTS
        elif ty.upper() == 'TWELVE_HOUR':
            return ForecastType.TWELVE_HOUR
        elif ty.upper() == 'ONE_HOUR':
            return ForecastType.ONE_HOUR
        else:
            return None

    class Criterion(Enum):
        ALL     = 1
        LATEST  = 2
        SUMMARY = 3

    def decode_criterion(cr: str) -> Optional[Criterion]:
        if cr.upper() == 'ALL':
            return Criterion.ALL
        elif cr.upper() == 'LATEST':
            return Criterion.LATEST
        elif cr.upper() == 'SUMMARY':
            return Criterion.SUMMARY
        else:
            return None

    def manually_insert_forecast(forecast_type: ForecastType, fname: str, dbfile: str, latitude: float, longitude: float, arcint) -> None:
        f = open(fname)
        contents: str = f.read()
        j = json.loads(contents)
        try:
            import sqlite3
        except:
            print('Could not import sqlite3.')
            return
        ts = NWS.get_archive_interval_timestamp(arcint)
        conn = sqlite3.connect(dbfile)
        # Check to see if forecast already in DB
        tzinfos = {'UTC': tz.gettz("UTC")}
        generatedTime = int(parse(j['properties']['updateTime'], tzinfos=tzinfos).timestamp())
        if (forecast_type == ForecastType.TWELVE_HOUR or forecast_type == ForecastType.ONE_HOUR) and generatedTime > time.time():
            print('%s forecast generated at %s is in the future!  Skipping insert.' % (forecast_type, timestamp_to_string(generatedTime)))
            return
        select = "SELECT COUNT(*) FROM archive WHERE interval = %d AND generatedTime = %d LIMIT 1" % (
            NWS.get_interval(forecast_type), generatedTime)
        existing_count: int = 0
        for row in conn.execute(select):
            existing_count = row[0]
        if existing_count > 0:
            print('%s forecast generated at %s is already in the database.  Skipping insert.' % (forecast_type, timestamp_to_string(generatedTime)))
            return
        cursor = conn.cursor()
        count: int = 0
        for record in NWSPoller.compose_records(j, forecast_type, str(latitude), str(longitude)):
            json_record = NWS.convert_to_json(record, ts)
            insert_statement = compose_insert_statement(json_record)
            cursor.execute(insert_statement)
            count += 1
        conn.commit()
        cursor.close()
        print('Inserted %d %s forecasts generated at %s.' % (count, forecast_type, timestamp_to_string(generatedTime)))

    def compose_insert_statement(json_record) -> str:
        # We need ordering so columns matches values
        columns = []
        values = []
        for key in json_record:
            if json_record[key] is not None:
                columns.append(key)
                # String values need quotes
                string_columns = ['latitude', 'longitude', 'name', 'outTempTrend', 'iconUrl', 'shortForecast', 'detailedForecast' ]
                if key in string_columns:
                    values.append('"%s"' % json_record[key])
                else:
                    values.append(str(json_record[key]))
        return 'INSERT INTO archive (%s) VALUES(%s)' % (','.join(columns), ','.join(values))

    def test_requester(forecast_type: ForecastType, lat: float, long: float) -> None:
        cfg = Configuration(
            lock                  = threading.Lock(),
            alerts                = [],
            signalDeleteAlerts    = False,
            lastModifiedAlerts    = None,
            twelveHourForecasts   = [],
            twelveHourForecastsJson = '',
            lastModifiedTwelveHour = None,
            oneHourForecasts      = [],
            oneHourForecastsJson  = '',
            lastModifiedOneHour   = None,
            alertsUrl             = 'https://api.weather.gov/alerts/active?point=%f,%f' % (lat, long),
            twelveHourForecastUrl = None,
            oneHourForecastUrl    = None,
            hardCodedTwelveHourForecastUrl = None,
            hardCodedOneHourForecastUrl = None,
            latitude              = str(lat),
            longitude             = str(long),
            timeout_secs          = 5,
            archive_interval      = 300,
            user_agent            = '(weewx-nws test run, weewx-nws-developer)',
            poll_secs             = 1800,
            alert_poll_secs       = 600,
            retry_wait_secs       = 300,
            alert_retry_wait_secs = 30,
            days_to_keep          = 90,
            read_from_dir         = None,
            ssh_config            = None,
            )

        _, j = NWSPoller.request_forecast(cfg, forecast_type)
        if j is not None:
            count: int = 0
            for forecast in NWSPoller.compose_records(j, forecast_type, cfg.latitude, cfg.longitude):
                count += 1
                pretty_print_forecast(forecast)
                print('------------------------')
            print('%d %s printed.' % (count, forecast_type))
        else:
            print('request_forecast returned None.')

    def test_parse_all_alerts(print_records: bool) -> None:
        cfg = Configuration(
            lock                  = threading.Lock(),
            alerts                = [],
            signalDeleteAlerts    = False,
            lastModifiedAlerts    = None,
            twelveHourForecasts   = [],
            twelveHourForecastsJson = '',
            lastModifiedTwelveHour = None,
            oneHourForecasts      = [],
            oneHourForecastsJson  = '',
            lastModifiedOneHour   = None,
            alertsUrl             = 'https://api.weather.gov/alerts/active',
            twelveHourForecastUrl = None,
            oneHourForecastUrl    = None,
            hardCodedTwelveHourForecastUrl = None,
            hardCodedOneHourForecastUrl = None,
            latitude              = 'dummy',
            longitude             = 'dummy',
            timeout_secs          = 5,
            archive_interval      = 300,
            user_agent            = '(weewx-nws test run, weewx-nws-developer)',
            poll_secs             = 1800,
            alert_poll_secs       = 600,
            retry_wait_secs       = 300,
            alert_retry_wait_secs = 30,
            days_to_keep          = 90,
            read_from_dir         = None,
            ssh_config            = None,
            )

        _, j = NWSPoller.request_forecast(cfg, ForecastType.ALERTS)
        if j is not None:
            err = NWSPoller.sanity_check_alerts_json(str(j), j)
            if err:
                print('Sanity check failed on NWS response: %s', err)
            alert_count: int = 0
            for alert in  NWSPoller.compose_records(j, ForecastType.ALERTS, cfg.latitude, cfg.longitude):
                alert_count += 1
                if print_records:
                    pretty_print_forecast(alert)
                    print('------------------------')
                else:
                    pass
            print('Parsed %d alerts.' % alert_count)
        else:
            print('request_forecast returned None.')

    def test_forecast_requests_from_multiple_gridpoints() -> None:
        lat_long_tuples = [
                ('40.2204'  , '-74.0121'  , 'Asbury Park, NJ'  ),
                ('33.7488'  , '-84.3877'  , 'Atlanta, GA'      ),
                ('39.2904'  , '-76.6122'  , 'Baltimore, MD'    ),
                ('44.8016'  , '-68.7712'  , 'Bangor, ME'       ),
                ('43.6150'  , '-116.2023' , 'Boise, ID'        ),
                ('42.3601'  , '-71.0589'  , 'Boston, MA'       ),
                ('32.7833'  , '-79.9320'  , 'Charleston, SC'   ),
                ('35.2271'  , '-80.8431'  , 'Charlotte, NC'    ),
                ('41.8781'  , '-87.6298'  , 'Chicago, IL'      ),
                ('39.9612'  , '-82.9988'  , 'Colombus, OH'     ),
                ('43.2081'  , '-71.5376'  , 'Concord, NH'      ),
                ('32.7767'  , '-96.7970'  , 'Dallas, TX'       ),
                ('39.770'   , '-104.870'  , 'Denver, CO'       ),
                ('41.5868'  , '-93.6250'  , 'Des Moines, IA'   ),
                ('42.380'   , '-83.100'   , 'Detroit, MI'      ),
                ('46.8772'  , '-96.7898'  , 'Fargo, ND'        ),
                ('44.513332', '-88.015831', 'Green Bay, WI'    ),
                ('41.7658'  , '-72.6734'  , 'Hartford, CT'     ),
                ('46.5891'  , '-112.0391' , 'Helena, MT'       ),
                ('21.3099'  , '-157.8581' , 'Honolulu, HI'     ),
                ('34.7304'  , '-86.5861'  , 'Huntsville, AL'   ),
                ('29.740700', '-95.463600', 'Houston, TX'      ),
                ('39.780'   , '-86.150'   , 'Indianapolis, IN' ),
                ('32.2988'  , '-90.1848'  , 'Jackson, MS'      ),
                ('58.3005'  , '-134.4201' , 'Juneau, AK'       ),
                ('39.120'   , '-94.550'   , 'Kansas City, MO'  ),
                ('40.0379'  , '-76.3055'  , 'Lancaster, PA'    ),
                ('34.7445'  , '-92.2880'  , 'Little Rock, AR'  ),
                ('34.0549'  , '-118.2426' , 'Los Angeles, CA'  ),
                ('36.1716'  , '-115.1391' , 'Las Vegas, NV'    ),
                ('38.2527'  , '-85.7585'  , 'Louisville, KY'   ),
                ('25.780'   , '-80.210'   , 'Miami, FL'        ),
                ('44.960'   , '-93.270'   , 'Minneapolis, MN'  ),
                ('30.070'   , '-89.930'   , 'New Orleans, LA'  ),
                ('40.7128'  , '-74.0060'  , 'New York, NY'     ),
                ('35.4676'  , '-97.5164'  , 'Oklahoma City, OK'),
                ('41.260'   , '-96.010'   , 'Omaha, NE'        ),
                ('37.4419'  , '-122.1430' , 'Palo Alto, CA'    ),
                ('40.010'   , '-75.130'   , 'Philadelphia, PA' ),
                ('33.4484'  , '-112.0740' , 'Phoenix, AR'      ),
                ('40.440'   , '-79.980'   , 'Pittsburgh, PA'   ),
                ('45.5152'  , '-122.6784' , 'Portland, OR'     ),
                ('41.8240'  , '-71.4128'  , 'Providence, RI'   ),
                ('29.460'   , '-98.510'   , 'San Antonio. TX'  ),
                ('32.810'   , '-117.140'  , 'San Diego, CA'    ),
                ('37.770'   , '-122.450'  , 'San Francisco, CA'),
                ('35.6870'  , '-105.9378' , 'Santa Fe, NM'     ),
                ('47.620'   , '-122.350'  , 'Seattle, WA'      ),
                ('39.0473'  , '-95.6752'  , 'Topeka, KA'       ),
                ('39.7447'  , '-75.5484'  , 'Wilmington, DE'   ),
                ]

        for lat_long in lat_long_tuples:
            print('%s: Lat. %s, Long. %s' % (lat_long[2], lat_long[0], lat_long[1]))
            cfg = Configuration(
            lock                  = threading.Lock(),
            alerts                = [],
            signalDeleteAlerts    = False,
            lastModifiedAlerts    = None,
            twelveHourForecasts   = [],
            twelveHourForecastsJson = '',
            lastModifiedTwelveHour = None,
            oneHourForecasts      = [],
            oneHourForecastsJson  = '',
            lastModifiedOneHour   = None,
            alertsUrl             = 'https://api.weather.gov/alerts/active?point=%s,%s' % (lat_long[0], lat_long[1]),
            twelveHourForecastUrl = None,
            oneHourForecastUrl    = None,
            hardCodedTwelveHourForecastUrl = None,
            hardCodedOneHourForecastUrl = None,
            latitude              = lat_long[0],
            longitude             = lat_long[1],
            timeout_secs          = 5,
            archive_interval      = 300,
            user_agent            = '(weewx-nws test run, weewx-nws-developer)',
            poll_secs             = 1800,
            alert_poll_secs       = 600,
            retry_wait_secs       = 300,
            alert_retry_wait_secs = 30,
            days_to_keep          = 90,
            read_from_dir         = None,
            ssh_config            = None,
            )

            print('    Fetching URLs:')
            if not NWSPoller.request_urls(cfg):
                print('        request_urls failed for cfg: %s' % cfg)
                sys.exit(1)
            print('        TWELVE_HOUR URL: %s' % cfg.twelveHourForecastUrl)
            print('        ONE_HOUR    URL: %s' % cfg.oneHourForecastUrl)
            print('        ALERTS      URL: %s' % cfg.alertsUrl)

            print('    Requesting TWELVE_HOUR forecasts...')
            _, j = NWSPoller.request_forecast(cfg, ForecastType.TWELVE_HOUR)
            if j is not None:
                err = NWSPoller.sanity_check_json(str(j), j, ForecastType.TWELVE_HOUR)
                if err:
                    print('        TWELVE_HOUR Sanity check failed: %s', err)
                    sys.exit(1)
                else:
                    print('        Fetched %d TWELVE_HOUR forecasts.' % len(j['properties']['periods']))
            else:
                print('        request_forecast(TWELVE_HOUR) returned None.')

            print('    Requesting ONE_HOUR forecasts...')
            _, j = NWSPoller.request_forecast(cfg, ForecastType.ONE_HOUR)
            if j is not None:
                err = NWSPoller.sanity_check_json(str(j), j, ForecastType.ONE_HOUR)
                if err:
                    print('ONE_HOUR Sanity check failed: %s', err)
                    sys.exit(1)
                else:
                    print('        Fetched %d ONE_HOUR forecasts.' % len(j['properties']['periods']))
            else:
                print('        request_forecast(ONE_HOUR) returned None.')

            print('    Requesting ALERTS...')
            _, j = NWSPoller.request_forecast(cfg, ForecastType.ALERTS)
            if j is not None:
                err = NWSPoller.sanity_check_json(str(j), j, ForecastType.ALERTS)
                if err:
                    print('        ALERTS Sanity check failed: %s', err)
                    sys.exit(1)
                else:
                    print('        Fetched %d ALERTS.' % len(j['features']))
            else:
                print('        request_forecast(ALERTS) returned None.')


    def check_grid(lat: float, long: float) -> None:
        """Check that NWS's /points endpoint maps lat/long to a gridpoint whose
           polygon actually contains lat/long (it has been observed off by (1,1),
           see the README).  If it doesn't, search the neighboring gridpoints and
           print the weewx.conf lines that hard code the correct one."""
        session = requests.Session()
        headers = {'User-Agent': '(weewx-nws test run, weewx-nws-developer)'}

        def grid_contains_point(office: str, x: int, y: int) -> bool:
            url = 'https://api.weather.gov/gridpoints/%s/%d,%d/forecast' % (office, x, y)
            # A unique Feature-Flags value busts NWS's cache, and 500s are common
            # on gridpoint requests -- retry a couple of times.
            hdrs = dict(headers)
            hdrs['Feature-Flags'] = '%f' % time.time()
            for _ in range(3):
                response = session.get(url=url, headers=hdrs, timeout=5)
                if response.status_code != 500:
                    break
                time.sleep(2)
            response.raise_for_status()
            return NWS.check_latlong_against_nws_polygon(lat, long, response.json()['geometry']['coordinates'])

        url = 'https://api.weather.gov/points/%f,%f' % (lat, long)
        response = session.get(url=url, headers=headers, timeout=5)
        response.raise_for_status()
        forecast_url = response.json()['properties']['forecast']
        # forecast_url is of the form https://api.weather.gov/gridpoints/MTR/92,88/forecast
        segments = forecast_url.split('/gridpoints/')[1].split('/')
        office = segments[0]
        x, y = [int(value) for value in segments[1].split(',')]

        if grid_contains_point(office, x, y):
            print('nws computed the correct grid(%d, %d) for lat/long %f/%f' % (x, y, lat, long))
            return
        print('nws computed the incorrect grid(%d, %d) for lat/long %f/%f' % (x, y, lat, long))
        print()
        for dx, dy in [(1, 1), (1, 0), (0, 1), (0, -1), (-1, 0), (-1, -1)]:
            try:
                inside = grid_contains_point(office, x + dx, y + dy)
            except Exception:
                inside = False
            if inside:
                print('Add the following two lines to the [NWS] section in weewx.conf:')
                print('    twelve_hour_forecast_url = "https://api.weather.gov/gridpoints/%s/%d,%d/forecast"' % (office, x + dx, y + dy))
                print('    one_hour_forecast_url = "https://api.weather.gov/gridpoints/%s/%d,%d/forecast/hourly"' % (office, x + dx, y + dy))
                return
        print('Could not find correct grid to use.  Try running again.')

    def test_point_in_polygon() -> None:
        point = Point(
            lat  = 37.4315,
            long = -122.1109)

        polygon_91_87: List[Side] = [
            Side([
                Point(
                    lat = 37.441464000000003,
                    long  = -122.13802870000001),
                Point(
                    lat = 37.419633300000001,
                    long  = -122.13245160000001)]),

            Side([
                Point(
                    lat = 37.419633300000001,
                    long  = -122.13245160000001),
                Point(
                    lat = 37.42407,
                    long  = -122.10489700000001)]),

            Side([
                Point(
                    lat = 37.42407,
                    long  = -122.10489700000001),
                Point(
                    lat = 37.4459011,
                    long  = -122.11046870000001)]),

            Side([
                Point(
                    lat = 37.4459011,
                    long  = -122.11046870000001),
                Point(
                    lat = 37.441464000000003,
                    long  = -122.13802870000001)])
            ]

        polygon_92_88: List[Side] = [
            Side([
                Point(
                    lat = 37.467745899999997,
                    long  = -122.1160977),
                Point(
                    lat = 37.4459011,
                    long  = -122.1105197)]),

            Side([
                Point(
                    lat = 37.4459011,
                    long  = -122.1105197),
                Point(
                    lat = 37.450318099999997,
                    long  = -122.0830553)]),

            Side([
                Point(
                    lat = 37.450318099999997,
                    long  = -122.0830553),
                Point(
                    lat = 37.472163299999998,
                    long  = -122.088628)]),

            Side([
                Point(
                    lat = 37.472163299999998,
                    long  = -122.088628),
                Point(
                    lat = 37.467745899999997,
                    long  = -122.1160977)])
            ]

        assert NWS.point_in_polygon(point, polygon_91_87) == True
        assert NWS.point_in_polygon(point, polygon_92_88) == False
        print('Test completed.')

    def test_service(lat: float, long: float, binding: str) -> None:
        from weewx.engine import StdEngine
        from tempfile import NamedTemporaryFile

        with NamedTemporaryFile() as temp_file:
            config = configobj.ConfigObj({
                'Station': {
                    'station_type': 'Simulator',
                    'altitude' : [0, 'foot'],
                    'latitude' : lat,
                    'longitude': long},
                'Simulator': {
                    'driver': 'weewx.drivers.simulator',
                    'mode': 'simulator'},
                'StdArchive': {
                    'archive_interval': 300},
                'NWS': {
                    'data_binding': binding},
                'DataBindings': {
                    binding: {
                        'database': 'nws_sqlite',
                        'manager': 'weewx.manager.Manager',
                        'table_name': 'archive',
                        'schema': 'user.nws.schema'}},
                'Databases': {
                    'nws_sqlite': {
                        'database_name': temp_file.name,
                        'database_type': 'SQLite'}},
                'Engine': {
                    'Services': {
                        'data_services': 'user.nws.NWS'}},
                'DatabaseTypes': {
                    'SQLite': {
                        'driver': 'weedb.sqlite'}}})
            engine = StdEngine(config)
            nws = NWS(engine, config)

            _, rc = NWSPoller.populate_forecast(nws.cfg, ForecastType.TWELVE_HOUR)
            if rc:
                nws.saveForecastsToDB(ForecastType.TWELVE_HOUR)
            _, rc = NWSPoller.populate_forecast(nws.cfg, ForecastType.ONE_HOUR)
            if rc:
                nws.saveForecastsToDB(ForecastType.ONE_HOUR)
            _, rc = NWSPoller.populate_forecast(nws.cfg, ForecastType.ALERTS)
            if rc:
                nws.saveForecastsToDB(ForecastType.ALERTS)

            for record in nws.select_forecasts(ForecastType.TWELVE_HOUR):
                pretty_print_record(record, ForecastType.TWELVE_HOUR)
                print('------------------------')
            for record in nws.select_forecasts(ForecastType.ONE_HOUR):
                pretty_print_record(record, ForecastType.ONE_HOUR)
                print('------------------------')
            for record in nws.select_forecasts(ForecastType.ALERTS):
                pretty_print_record(record, ForecastType.ALERTS)
                print('------------------------')

    def view_sqlite_database(dbfile: str, forecast_type: ForecastType, criterion: Criterion) -> None:
        try:
            import sqlite3
        except:
            print('Could not import sqlite3.')
            return
        conn = sqlite3.connect(dbfile)
        if criterion == Criterion.ALL or criterion == Criterion.LATEST:
            print_sqlite_records(conn, dbfile, forecast_type, criterion)
        else:   # SUMMMARY
            print_sqlite_summary(conn, dbfile, forecast_type)

    def print_sqlite_records(conn, dbfile: str, forecast_type: ForecastType, criterion: Criterion) -> None:
        if criterion == Criterion.ALL:
            select = "SELECT dateTime, interval, latitude, longitude, usUnits, generatedTime, number, name, startTime, expirationTime, id, endTime, isDaytime, outTemp, outTempTrend, pop, dewpoint, outHumidity, windSpeed, windSpeed2, windDir, iconUrl, shortForecast, detailedForecast, instruction, sent, status, messageType, category, severity, certainty, urgency, sender, senderName, nwsHeadline, areaDesc, response, parameters FROM archive WHERE interval = %d ORDER BY generatedTime, number" % NWS.get_interval(forecast_type)
        elif criterion == Criterion.LATEST:
            select = "SELECT dateTime, interval, latitude, longitude, usUnits, generatedTime, number, name, startTime, expirationTime, id, endTime, isDaytime, outTemp, outTempTrend, pop, dewpoint, outHumidity, windSpeed, windSpeed2, windDir, iconUrl, shortForecast, detailedForecast, instruction, sent, status, messageType, category, severity, certainty, urgency, sender, senderName, nwsHeadline, areaDesc, response, parameters FROM archive WHERE interval = %d AND generatedTime = (SELECT MAX(generatedTime) FROM archive WHERE interval = %d) ORDER BY number" % (NWS.get_interval(forecast_type), NWS.get_interval(forecast_type))

        for row in conn.execute(select):
            record = {}
            record['dateTime'] = row[0]
            record['interval'] = row[1]
            record['latitude'] = row[2]
            record['longitude'] = row[3]
            record['usUnits'] = row[4]
            record['generatedTime'] = row[5]
            record['number'] = row[6]
            record['name'] = row[7]
            record['startTime'] = row[8]
            record['expirationTime'] = row[9]
            record['id'] = row[10]
            record['endTime'] = row[11]
            record['isDaytime'] = row[12]
            record['outTemp'] = row[13]
            record['outTempTrend'] = row[14]
            record['pop'] = row[15]
            record['dewpoint'] = row[16]
            record['outHumidity'] = row[17]
            record['windSpeed'] = row[18]
            record['windSpeed2'] = row[19]
            record['windDir'] = row[20]
            record['iconUrl'] = row[21]
            record['shortForecast'] = row[22]
            record['detailedForecast'] = row[23]
            record['instruction'] = row[24]
            record['sent'] = row[25]
            record['status'] = row[26]
            record['messageType'] = row[27]
            record['category'] = row[28]
            record['severity'] = row[29]
            record['certainty'] = row[30]
            record['urgency'] = row[31]
            record['sender'] = row[32]
            record['senderName'] = row[33]
            record['nwsHeadline'] = row[34]
            record['areaDesc'] = row[35]
            record['response'] = row[36]
            record['parameters'] = row[37]
            pretty_print_record(record, forecast_type)
            print('------------------------')

    def print_sqlite_summary(conn, dbfile: str, forecast_type: ForecastType) -> None:
        select = "SELECT dateTime, MAX(generatedTime), MIN(startTime), MAX(endTime) FROM archive WHERE interval = %d GROUP BY dateTime ORDER BY generatedTime" % NWS.get_interval(forecast_type)

        # 2020-05-28 14:00:00 PDT (1590699600)
        print('%s %s %s %s' % ('Inserted'.ljust(36), 'Generated'.ljust(36), 'Start'.ljust(36), 'End'))
        for row in conn.execute(select):
            print('%s %s %s %s' % (timestamp_to_string(row[0]), timestamp_to_string(row[1]), timestamp_to_string(row[2]), timestamp_to_string(row[3])))

    def pretty_print_forecast(forecast) -> None:
        print('interval        : %d' % forecast.interval)
        print('latitude        : %s' % forecast.latitude)
        print('longitude       : %s' % forecast.longitude)
        print('usUnits         : %d' % forecast.usUnits)
        print('generatedTime   : %s' % timestamp_to_string(forecast.generatedTime))
        print('number          : %d' % forecast.number)
        print('name            : %s' % forecast.name)
        print('startTime       : %s' % timestamp_to_string(forecast.startTime))
        if forecast.expirationTime is not None:
            print('expirationTime  : %s' % timestamp_to_string(forecast.expirationTime))
        if forecast.id is not None:
            print('id              : %s' % forecast.id)
        print('endTime         : %s' % timestamp_to_string(forecast.endTime))
        print('isDaytime       : %d' % forecast.isDaytime)
        print('outTemp         : %f' % forecast.outTemp)
        print('outTempTrend    : %s' % forecast.outTempTrend)
        print('pop             : %s' % forecast.pop if forecast.pop is not None else 'None')
        print('dewpoint        : %s' % forecast.dewpoint if forecast.dewpoint is not None else 'None')
        print('outHumidity     : %s' % forecast.outHumidity if forecast.outHumidity is not None else 'None')
        print('windSpeed       : %s' % forecast.windSpeed if forecast.windSpeed is not None else 'None')
        print('windSpeed2      : %s' % forecast.windSpeed2 if forecast.windSpeed2 is not None else 'None')
        print('windDir         : %s' % forecast.windDir if forecast.windDir is not None else 'None')
        print('iconUrl         : %s' % forecast.iconUrl)
        print('shortForecast   : %s' % forecast.shortForecast)
        print('detailedForecast: %s' % forecast.detailedForecast)
        if forecast.instruction is not None:
            print('instruction     : %s' % forecast.instruction)
        if forecast.sent is not None:
            print('sent            : %s' % timestamp_to_string(forecast.sent))
        if forecast.status is not None:
            print('status          : %s' % forecast.status)
        if forecast.messageType is not None:
            print('messasgeType    : %s' % forecast.messageType)
        if forecast.category is not None:
            print('category        : %s' % forecast.category)
        if forecast.severity is not None:
            print('severity        : %s' % forecast.severity)
        if forecast.certainty is not None:
            print('certainty       : %s' % forecast.certainty)
        if forecast.urgency is not None:
            print('urgency         : %s' % forecast.urgency)
        if forecast.sender is not None:
            print('sender          : %s' % forecast.sender)
        if forecast.senderName is not None:
            print('senderName      : %s' % forecast.senderName)
        if forecast.nwsHeadline is not None:
            print('nwsHeadline     : %s' % forecast.nwsHeadline)

    def pretty_print_record(record, forecast_type) -> None:
        if forecast_type == ForecastType.ONE_HOUR or forecast_type == ForecastType.TWELVE_HOUR:
            print('dateTime        : %s' % timestamp_to_string(record['dateTime']))
            print('interval        : %d' % record['interval'])
            print('latitude        : %s' % record['latitude'])
            print('longitude       : %s' % record['longitude'])
            print('usUnits         : %d' % record['usUnits'])
            print('generatedTime   : %s' % timestamp_to_string(record['generatedTime']))
            print('number          : %d' % record['number'])
            print('name            : %s' % record['name'])
            print('startTime       : %s' % timestamp_to_string(record['startTime']))
            if record['expirationTime'] is not None:
                print('expirationTime  : %s' % timestamp_to_string(record['expirationTime']))
            if record['id'] is not None:
                print('id              : %s' % record['id'])
            print('endTime         : %s' % timestamp_to_string(record['endTime']))
            print('isDaytime       : %d' % record['isDaytime'])
            print('outTemp         : %f' % record['outTemp'])
            print('outTempTrend    : %s' % record['outTempTrend'])
            print('pop             : %s' % record['pop'] if record['pop'] is not None else 'None')
            print('dewpoint        : %s' % record['dewpoint'] if record['dewpoint'] is not None else 'None')
            print('outHumidity     : %s' % record['outHumidity'] if record['outHumidity'] is not None else 'None')
            print('windSpeed       : %f' % record['windSpeed'] if record['windSpeed'] is not None else 'None')
            print('windSpeed2      : %s' % record['windSpeed2'] if record['windSpeed2'] is not None else 'None')
            print('windDir         : %s' % record['windDir'] if record['windDir'] is not None else 'None')
            print('iconUrl         : %s' % record['iconUrl'])
            print('shortForecast   : %s' % record['shortForecast'])
            print('detailedForecast: %s' % record['detailedForecast'])
            if record['instruction'] is not None:
                print('instruction     : %s' % record['instruction'])
            if record['sent'] is not None:
                print('sent            : %s' % timestamp_to_string(record['sent']))
            if record['status'] is not None:
                print('status          : %s' % record['status'])
            if record['messageType'] is not None:
                print('messageType     : %s' % record['messageType'])
            if record['category'] is not None:
                print('category        : %s' % record['category'])
            if record['severity'] is not None:
                print('severity        : %s' % record['severity'])
            if record['certainty'] is not None:
                print('certainty       : %s' % record['certainty'])
            if record['urgency'] is not None:
                print('urgency         : %s' % record['urgency'])
            if record['sender'] is not None:
                print('sender          : %s' % record['sender'])
            if record['senderName'] is not None:
                print('senderName      : %s' % record['senderName'])
            if record['nwsHeadline'] is not None:
                print('nwsHeadline     : %s' % record['nwsHeadline'])
        else: # ForecastType.ALERTS
            print('dateTime        : %s' % timestamp_to_string(record['dateTime']))
            print('Headline        : %s' % record['shortForecast'])
            print('Issued          : %s' % timestamp_to_string(record['generatedTime']))
            print('Onset           : %s' % timestamp_to_string(record['startTime']))
            print('Ends            : %s' % timestamp_to_string(record['endTime']))
            if record['status'] is not None:
                print('Status          : %s' % record['status'])
            if record['severity'] is not None:
                print('Severity        : %s' % record['severity'])
            if record['certainty'] is not None:
                print('certainty       : %s' % record['certainty'])
            print('Description     : %s' % record['detailedForecast'])
            if record['instruction'] is not None:
                print('Instructions    : %s' % record['instruction'])
            if record['id'] is not None:
                print('ID              : %s' % record['id'])
            print('Event           : %s' % record['name'])
            if record['expirationTime'] is not None:
                print('Expires         : %s' % timestamp_to_string(record['expirationTime']))
            if record['sent'] is not None:
                print('Sent            : %s' % timestamp_to_string(record['sent']))
            if record['messageType'] is not None:
                print('Message         : %s' % record['messageType'])
            if record['category'] is not None:
                print('Category        : %s' % record['category'])
            if record['areaDesc'] is not None:
                print('Areas           : %s' % record['areaDesc'])
            if record['response'] is not None:
                print('Response        : %s' % record['response'])
            if record['parameters'] is not None:
                print('Parameters      : %s' % record['parameters'])
            if record['urgency'] is not None:
                print('Urgency         : %s' % record['urgency'])
            if record['sender'] is not None:
                print('Sender          : %s' % record['sender'])
            if record['senderName'] is not None:
                print('Sender Name     : %s' % record['senderName'])
            if record['nwsHeadline'] is not None:
                print('NWS Headline    : %s' % record['nwsHeadline'])

    main()
