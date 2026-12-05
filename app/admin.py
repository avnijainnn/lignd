"""Grant or revoke staff access from a trusted LignD server."""
from __future__ import annotations

import argparse

from .db import dumps, get_db, iso, now


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('grant-staff', 'revoke-staff'))
    parser.add_argument('email', help='Email of the existing, verified operator')
    args = parser.parse_args()
    db = get_db()
    enabled = args.action == 'grant-staff'
    with db.tx():
        u = db.one("""SELECT u.id, u.agency_id FROM users u JOIN agencies a ON a.id=u.agency_id
                      WHERE u.email=? AND COALESCE(a.is_sandbox,0)=0""", args.email.strip().lower())
        if u is None:
            parser.error('No eligible operator has this email.')
        db.update('users', {'id': u['id']}, staff_enabled=int(enabled))
        db.insert('audit_log', agency_id=u['agency_id'], actor='server administrator', action=args.action,
                  entity='user', entity_id=str(u['id']), detail=dumps({'enabled': enabled}), at=iso(now()))
    print('Staff access granted.' if enabled else 'Staff access revoked.')


if __name__ == '__main__':
    main()
