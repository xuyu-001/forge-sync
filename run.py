#!/usr/bin/python3
"""One locked entry point for inventory, Git and discussion synchronization."""
import argparse
import fcntl
import json
import os
import sys


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('inventory','sync','merge-releases'))
    parser.add_argument('--only', choices=('all','repositories','discussions'), default='all')
    parser.add_argument('--manifest', help='Release import manifest; paths are relative to its directory')
    parser.add_argument('--apply', action='store_true', help='Apply the reviewed release import (default: preview)')
    args = parser.parse_args()
    os.umask(0o077)
    import sync as core
    import bidirectional
    core.BASE.mkdir(parents=True, exist_ok=True)
    with (core.BASE/'run.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        core.account_check()
        if args.command == 'merge-releases':
            if not args.manifest:
                parser.error('merge-releases requires --manifest')
            import release_merge
            print(json.dumps(release_merge.run(args.manifest, apply=args.apply), ensure_ascii=False, indent=2))
            return 0
        if args.command == 'inventory':
            gh, gt = bidirectional.owned()
            print(json.dumps({side:[{k:r.get(k) for k in ('id','name','private','default_branch')}
                                    for r in rows] for side,rows in (('gh',gh),('gt',gt))},indent=2))
            return 0
        failed = False
        if args.only in ('all','repositories'):
            failed |= bool(bidirectional.main())
        if args.only in ('all','discussions'):
            import collaboration
            failed |= bool(collaboration.main())
        return int(failed)


if __name__ == '__main__':
    try:
        sys.exit(main())
    except BlockingIOError:
        print('A synchronization process already owns the state lock.', file=sys.stderr)
        sys.exit(75)
