"""Command-line admin tasks.

  python manage.py add-user someone@darbpay.com --name "Someone" --role admin
  python manage.py add-user sdr.lead@darbpay.com --role viewer --dashboards sdr
  python manage.py list-users
  python manage.py disable-user someone@darbpay.com    (keeps the record, blocks access)
  python manage.py remove-user someone@darbpay.com
  python manage.py pull --full        (one pull now, without starting the web app)
"""
import argparse
import getpass
import sys

import auth
from dashboards import DASHBOARDS


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("add-user", help="Create or update a user")
    a.add_argument("email")
    a.add_argument("--name", default="")
    a.add_argument("--role", choices=["admin", "viewer"], default="viewer")
    a.add_argument("--dashboards", default="", help="Comma-separated: " + ",".join(DASHBOARDS))
    a.add_argument("--no-password", action="store_true", help="For header (SSO) sign-in, where no password is used")
    sub.add_parser("list-users")
    d = sub.add_parser("disable-user", help="Block someone without deleting them")
    d.add_argument("email")
    r = sub.add_parser("remove-user", help="Delete someone")
    r.add_argument("email")
    p = sub.add_parser("pull", help="Run one pull from HubSpot now")
    p.add_argument("--full", action="store_true")
    args = ap.parse_args()

    if args.cmd == "add-user":
        dashes = [d for d in args.dashboards.split(",") if d in DASHBOARDS]
        pw = None
        if not args.no_password:
            pw = getpass.getpass("Password (12+ characters): ")
            if pw != getpass.getpass("Repeat it: "):
                sys.exit("The passwords don’t match.")
        auth.save(args.email, args.name, args.role, dashes, password=pw)
        auth.audit("cli", "save_user", f"{auth.norm(args.email)} role={args.role} dashboards={','.join(dashes)}")
        print(f"Saved {auth.norm(args.email)}.")
    elif args.cmd == "list-users":
        for email, u in sorted(auth.all_users().items()):
            dash = "all" if u.get("role") == "admin" else ",".join(u.get("dashboards", [])) or "none"
            print(f"{email:40} {u.get('role'):7} {dash:12} {'active' if u.get('active', True) else 'disabled'}")
    elif args.cmd in ("disable-user", "remove-user"):
        users = auth.all_users()
        email = auth.norm(args.email)
        u = users.get(email)
        if not u:
            sys.exit(f"No user {email}.")
        if u.get("role") == "admin" and auth.admins_left(email) == 0:
            sys.exit("Keep at least one active admin.")
        if args.cmd == "remove-user":
            auth.delete(email)
            auth.audit("cli", "delete_user", email)
            print(f"Removed {email}.")
        else:
            auth.save(email, u.get("name"), u.get("role", "viewer"), u.get("dashboards", []), active=False)
            auth.audit("cli", "disable_user", email)
            print(f"Disabled {email}.")
    elif args.cmd == "pull":
        from sync import Store
        s = Store()
        s.start(full=args.full)
        s.thread.join()
        print(s.status())


if __name__ == "__main__":
    main()
