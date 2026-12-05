"""Read private LignD appointment evidence with Python 3's standard library."""
from __future__ import annotations

import argparse
import json
import os
import sys
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


class RefuseRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def positive(value):
    number = int(value)
    if not 0 < number < 2 ** 63:
        raise argparse.ArgumentTypeError('Enter a positive ID or count.')
    return number


def parser():
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest='command', required=True)
    sub.add_parser('clients', help='List the client authorized by the configured token')
    setup = sub.add_parser('check-setup', help='Read the selected client’s connection and test milestones')
    setup.add_argument('--client', required=True, type=positive)
    setup.add_argument('--probe', action='store_true', help='Run fresh read-only connection diagnostics')
    audit = sub.add_parser('audit', help='List appointment outcomes and status counts')
    audit.add_argument('--client', required=True, type=positive)
    audit.add_argument('--days', type=positive, default=30)
    audit.add_argument('--limit', type=positive, default=25)
    audit.add_argument('--before-id', type=positive)
    for command, desc in (('explain', 'Read the evidence behind a finding'), ('recheck', 'Record a fresh read for a finding')):
        cmd = sub.add_parser(command, help=desc)
        cmd.add_argument('--client', required=True, type=positive)
        cmd.add_argument('finding_id', type=positive)
    return p


def endpoint(args):
    path = '/api/v1/assurance/clients'
    if args.command == 'clients':
        return 'GET', path
    path += f'/{args.client}'
    if args.command == 'check-setup':
        return ('POST' if args.probe else 'GET'), path + '/setup'
    if args.command == 'audit':
        params = {'days': args.days, 'limit': args.limit}
        if args.before_id:
            params['before_id'] = args.before_id
        return 'GET', path + '/appointments?' + urlencode(params)
    return ('POST' if args.command == 'recheck' else 'GET'), path + f'/findings/{args.finding_id}'


def call(method, path):
    token = os.environ.get('LIGND_ASSURANCE_TOKEN', '').strip()
    origin = os.environ.get('LIGND_ASSURANCE_URL', '').strip().rstrip('/')
    url = urlsplit(origin)
    loopback = url.hostname in ('localhost', '127.0.0.1', '::1')
    if not token.startswith('lga_') or len(token) > 128 or not token[4:].isascii() or not token[4:].replace('-', '').replace('_', '').isalnum():
        raise ValueError('Configure the private skill token in LIGND_ASSURANCE_TOKEN.')
    if (not url.hostname or url.username or url.password or url.path or url.query or url.fragment
            or (url.scheme != 'https' and not (url.scheme == 'http' and loopback))):
        raise ValueError('Set LIGND_ASSURANCE_URL to the app’s HTTPS origin or a local test origin.')
    # Bypass system proxies for the local fixture server. Refuse redirects with credentials.
    handlers = [RefuseRedirects(), ProxyHandler({})] if loopback else [RefuseRedirects()]
    request = Request(origin + path, data=b'' if method == 'POST' else None, method=method,
                      headers={'Authorization': 'Bearer ' + token, 'Accept': 'application/json'})
    with build_opener(*handlers).open(request, timeout=45) as response:
        return json.load(response)


def main():
    args = parser().parse_args()
    try:
        print(json.dumps(call(*endpoint(args)), ensure_ascii=False, indent=2))
    except HTTPError as e:
        code = e.code
        if 300 <= code < 400:
            message = 'The configured origin returned a redirect. Use the final LignD origin.'
        else:
            try:
                message = json.loads(e.read(4096)).get('error') or 'The LignD request failed.'
            except (ValueError, AttributeError):
                message = 'The LignD request failed.'
        print(json.dumps({'error': message, 'status': code}), file=sys.stderr)
        return 1
    except (URLError, TimeoutError, OSError):
        print(json.dumps({'error': 'Could not connect to the configured LignD app.'}), file=sys.stderr)
        return 1
    except ValueError as e:
        print(json.dumps({'error': str(e)}), file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
