"""
    Multihome DynDNS - Benachrichtigung per Webhook (optional)

    Meldet Zustandswechsel als JSON-POST an eine frei wählbare Adresse, z.B. ein
    Monitoring, Node-RED, ntfy/Gotify-Bridge oder eine eigene API:

        gateway.status        Gateway-Status laut dpinger hat sich geändert (down, loss, delay, wieder online)
        address.changed       öffentliche Adresse eines Eintrags hat sich geändert
        failover.switched     Failover-Name zeigt auf ein anderes Mitglied
        failover.unavailable  kein Mitglied verfügbar
        update.failed         Update beim Anbieter fehlgeschlagen
        update.blocked        Adresse blockiert (privat, CGNAT, Routing-Konflikt)
        update.recovered      Eintrag wieder in Ordnung
        webhook.test          Testmeldung aus der GUI

    Jede Meldung kommt einmal pro Wechsel (Vergleich mit dem gespeicherten Stand),
    egal ob der Lauf vom Cron oder von einem Gateway-Alarm ausgelöst wurde.

    Body (Schema 1):
        {"source": "os-multihome-ddns", "version": "...", "schema": 1, "host": "...",
         "time": <unix>, "event": "...", "severity": "info|notice|warning|error",
         "message": "...", "data": {...}}
    Header: Content-Type: application/json, X-Multihome-Event: <event>,
            Authorization: Bearer <token> (wenn gesetzt),
            X-Signature-256: sha256=<HMAC-SHA256 des Bodys mit dem Signatur-Schlüssel> (wenn gesetzt)

    Fehler beim Senden werden nur protokolliert - sie halten nie einen Lauf auf.

    BSD 2-Clause License
"""
import hashlib
import hmac
import json
import socket
import ssl
import time
import urllib.error
import urllib.request

VERSION = '2.4.0'
SCHEMA = 1
CATEGORY = {
    'gateway.status': 'gateway',
    'address.changed': 'address',
    'failover.switched': 'failover',
    'failover.unavailable': 'failover',
    'update.failed': 'update',
    'update.blocked': 'update',
    'update.recovered': 'update',
}


class Notifier:
    def __init__(self, cfg, log):
        self.cfg = cfg.get('webhook') or {}
        self.log = log
        self.timeout = cfg.get('timeout', 10)
        self.sent = []

    @property
    def enabled(self):
        return bool(self.cfg.get('enabled') and self.cfg.get('url'))

    def wants(self, event):
        if not self.enabled:
            return False
        category = CATEGORY.get(event)
        return category is None or category in self.cfg.get('events', [])

    def payload(self, event, severity, message, data):
        return {
            'source': 'os-multihome-ddns', 'version': VERSION, 'schema': SCHEMA, 'host': socket.gethostname(),
            'time': int(time.time()), 'event': event, 'severity': severity, 'message': message, 'data': data,
        }

    def send(self, event, severity, message, data, force=False):
        """ Sendet, wenn eingeschaltet und das Ereignis gewählt ist. Liefert (ok, fehler). """
        if not (force and self.enabled) and not self.wants(event):
            return False, 'nicht eingeschaltet' if not self.enabled else 'Ereignis nicht gewählt'
        body = json.dumps(self.payload(event, severity, message, data), sort_keys=True).encode('utf-8')
        headers = {'Content-Type': 'application/json', 'User-Agent': 'os-multihome-ddns/%s' % VERSION, 'X-Multihome-Event': event}
        if self.cfg.get('token'):
            headers['Authorization'] = 'Bearer %s' % self.cfg['token']
        if self.cfg.get('secret'):
            headers['X-Signature-256'] = 'sha256=' + hmac.new(self.cfg['secret'].encode('utf-8'), body, hashlib.sha256).hexdigest()
        context = None
        if self.cfg['url'].startswith('https://') and not self.cfg.get('verify_tls', True):
            context = ssl.create_default_context()
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE
        request = urllib.request.Request(self.cfg['url'], data=body, headers=headers, method='POST')
        try:
            with urllib.request.urlopen(request, timeout=self.timeout, context=context) as response:
                status = response.status
        except urllib.error.HTTPError as exc:
            detail = exc.read(300).decode('utf-8', 'replace').strip()
            self.log.warning('Webhook %s: HTTP %s %s' % (event, exc.code, detail))
            return False, 'HTTP %s %s' % (exc.code, detail)
        except (urllib.error.URLError, OSError, ValueError) as exc:
            reason = getattr(exc, 'reason', exc)
            self.log.warning('Webhook %s: nicht zugestellt (%s)' % (event, reason))
            return False, str(reason)
        self.sent.append(event)
        self.log.info('Webhook %s gesendet (HTTP %s): %s' % (event, status, message))
        return True, None


def gateway_message(name, status, gw):
    if status in ('', 'none', 'online'):
        return 'notice', 'Gateway %s wieder online' % name
    if 'down' in status:
        return 'error', 'Gateway %s offline' % name
    return 'warning', 'Gateway %s: %s (Verlust %s, Latenz %s)' % (name, status, gw.get('loss') or '-', gw.get('delay') or '-')


def watch_gateways(notifier, state, gateways):
    """ Gateway-Status mit dem letzten Stand vergleichen; beim ersten Lauf nur merken. """
    known = state.setdefault('notify', {}).setdefault('gateways', {})
    first = not known
    for name, gw in sorted(gateways.items()):
        if gw.get('disabled'):
            continue
        status = (gw.get('status') or 'none').lower()
        previous = known.get(name)
        known[name] = status
        if first or previous is None or previous == status:
            continue
        severity, message = gateway_message(name, status, gw)
        notifier.send('gateway.status', severity, message, {
            'gateway': name, 'status': status, 'previous': previous, 'interface': gw.get('interface'),
            'loss': gw.get('loss'), 'delay': gw.get('delay'), 'monitor': gw.get('monitor') or None,
        })
    for name in list(known):
        if name not in gateways:
            del known[name]
