from collections import namedtuple
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit
import json
import sqlite3

from .flow import Desk
from .model import Conflict, ContractError, Missing, encoded, mapping


Route = namedtuple('Route', 'description handler')


def registry(desk):
    get = {'/healthz':Route('Active service version', desk.status),
           '/activity':Route('Operator journal',desk.activity),
           '/quota-balances':Route('同代际车队配额已派余额',desk.quota_balances)}
    post = {
        '/releases':Route('Publish catalog',desk.catalog.promote),
        '/rollback':Route('Restore edition',desk.catalog.restore),
        '/holds':Route('Change live restrictions',desk.catalog.hold),
        '/find-charge':Route('货运单车泊位补能',desk.find),
        '/fleet-quota':Route('车队配额裁决：余额/改派/降档/拒单',desk.quota),
        '/allocate':Route('车队配额分配（/fleet-quota 别名）',desk.quota),
        '/funnel':Route('Aggregate follow-up windows',desk.funnel),
        '/outcomes':Route('Accept observation',desk.receipts.record_outcome),
    }
    if False:
        post['/citation'] = Route('Resolve current extract', desk.citation)
    get['/routes'] = Route('Service entry points', lambda: {
        'GET':{path:route.description for path,route in get.items()},
        'POST':{path:route.description for path,route in post.items()},
    })
    return {'GET':get,'POST':post}


class ParseError(ContractError):
    pass


def parse(raw):
    def prohibited(value):
        raise ParseError('NON_FINITE_JSON')

    def object_pairs(pairs):
        data = dict(pairs)
        if len(data) != len(pairs):
            raise ParseError('DUPLICATE_JSON_KEY')
        return data
    try:
        parsed = json.loads(raw, parse_constant=prohibited, object_pairs_hook=object_pairs)
    except (UnicodeError, json.JSONDecodeError, RecursionError):
        raise ParseError('INVALID_JSON') from None
    return mapping(parsed, 'request')


class Rejected(Exception):
    def __init__(self, status, reason):
        super().__init__(reason)
        self.status = status


class Gateway(BaseHTTPRequestHandler):
    def setup(self):
        BaseHTTPRequestHandler.setup(self)
        self.request.settimeout(6)

    def log_request(self, code='-', size='-'):
        return

    def reply(self, status, result):
        view = encoded(result).encode('utf-8')
        self.send_response(status)
        for key,value in [('Content-Length',str(len(view))),('Cache-Control','no-store'),('Content-Type','application/json; charset=utf-8')]:
            self.send_header(key,value)
        self.end_headers()
        self.wfile.write(view)

    def payload(self):
        if self.headers.get_content_type() != 'application/json':
            raise Rejected(415,'JSON_REQUIRED')
        provided = self.headers.get_all('Content-Length', [])
        if len(provided) != 1 or self.headers.get('Transfer-Encoding'):
            raise Rejected(411,'CONTENT_LENGTH_REQUIRED')
        count = provided[0]
        if len(count)>8 or not count.isascii() or not count.isdecimal():
            raise Rejected(400,'BAD_CONTENT_LENGTH')
        if not 0 < int(count) <= 2*1024*1024:
            raise Rejected(413,'INVALID_REQUEST_SIZE')
        read = self.rfile.read(int(count))
        if len(read)!=int(count):
            raise Rejected(400,'INCOMPLETE_BODY')
        return parse(read)

    def dispatch(self, writing):
        source = self.server.registry['POST' if writing else 'GET']
        selected = source.get(urlsplit(self.path).path)
        if selected is None:
            self.reply(404,{'error':'UNKNOWN_ROUTE'})
            return
        issue_map = ((Rejected,None),(ParseError,400),(Conflict,409),(Missing,404),(ValueError,422),
                     (TimeoutError,408),(sqlite3.OperationalError,503))
        try:
            result = selected.handler(self.payload()) if writing else selected.handler()
        except tuple(kind for kind,_ in issue_map) as error:
            code = next(status for kind,status in issue_map if isinstance(error,kind))
            code = error.status if isinstance(error,Rejected) else code
            label = HTTPStatus(code).phrase.upper().replace(' ','_') if code in (408,503) else str(error)
            self.reply(code,{'error':label})
        else:
            self.reply(200,result)

    def do_GET(self):
        self.dispatch(False)

    def do_POST(self):
        self.dispatch(True)


class Server(ThreadingHTTPServer):
    def __init__(self, binding, data):
        self.registry = registry(Desk(data))
        super().__init__(binding, Gateway)
