"""
Restrict a tracker programme to the org units that actually hold data.

Sandbox 1 had the Hypertension & Diabetes programme assigned to every org unit
on the instance - all 61,327, across 38 states - while enrolments existed in
exactly two: Kano (32,357) and Ogun (32,332). A tracker programme assigned
everywhere makes every facility in the country a legitimate place to register
a patient, which is wrong for a sandbox meant to mirror a two-state programme,
and it hides mistakes: a run aimed at the wrong state succeeds quietly.

By default this finds the regions that hold enrolments and keeps those,
dropping the rest. Pass --keep to name them yourself instead.

    python restrict_program_org_units.py --instance nigeria
    python restrict_program_org_units.py --instance nigeria --confirm APPLY
    python restrict_program_org_units.py --instance egypt --keep aBc123XyZ99
    python restrict_program_org_units.py --instance nigeria \
        --restore program-ou-backup-20261202-115837.json --confirm APPLY

The guard that makes this safe to run: before writing, it counts enrolments
inside the org units being kept and enrolments on the whole instance. If the
two disagree, something with data is outside the cut and it stops without
writing. Counting rather than listing, because proving a negative across tens
of thousands of enrolments by paging through them is not practical.

The current assignment is always saved first, and --restore feeds such a file
back, so the change is reversible.
"""

import argparse
import json
import sys
from datetime import datetime

from logzero import logger

from dhis2_env import credentials
import htn_instances
import requests

CONFIRM_PHRASE = 'APPLY'
REGION_LEVEL = 2

# This rewrites metadata on a programme. Keep it off the instances that serve
# real patients.
REFUSE_PREFIXES = {'NIGERIA_NCD', 'EGYPT_PROD'}


def count_enrollments(session, base, program, org_units=None):
    params = {'program': program, 'fields': 'enrollment',
              'page': 1, 'pageSize': 1, 'totalPages': 'true'}
    if org_units:
        params['orgUnits'] = ','.join(org_units)
        params['orgUnitMode'] = 'DESCENDANTS'
    else:
        params['ouMode'] = 'ACCESSIBLE'
    r = session.get('%s/api/tracker/enrollments' % base, params=params, timeout=900)
    if r.status_code != 200:
        return None
    return ((r.json() or {}).get('pager') or {}).get('total')


def regions_with_data(session, base, program, level):
    """The level-N org units that hold at least one enrolment."""
    regions = session.get('%s/api/organisationUnits' % base, params={
        'filter': 'level:eq:%d' % level, 'fields': 'id,name', 'paging': 'false',
    }, timeout=300).json()['organisationUnits']
    logger.info('  scanning %d org unit(s) at level %d' % (len(regions), level))
    keep = []
    for region in regions:
        total = count_enrollments(session, base, program, [region['id']])
        if total is None:
            logger.error('    %s: count failed, stopping' % region['name'])
            sys.exit(1)
        if total:
            logger.info('    %-30s %s enrolment(s)' % (region['name'][:30], total))
            keep.append(region)
    return keep


def save_backup(path, program, name, org_units):
    with open(path, 'w', encoding='utf-8') as f:
        json.dump({'program': program, 'name': name,
                   'savedAt': datetime.now().isoformat(timespec='seconds'),
                   'organisationUnits': [{'id': o['id']} for o in org_units]},
                  f, indent=2)


def patch_org_units(session, base, program, org_unit_ids):
    """JSON Patch, not a whole-object PUT.

    A PUT round-trips every field of the programme and can silently drop one
    this script never understood.
    """
    payload = [{'op': 'replace', 'path': '/organisationUnits',
                'value': [{'id': uid} for uid in org_unit_ids]}]
    return session.patch('%s/api/programs/%s' % (base, program),
                         headers={'Content-Type': 'application/json-patch+json'},
                         data=json.dumps(payload), timeout=900)


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--instance', required=True,
                        help='Instance key from htn_instances, e.g. nigeria, demo, egypt.')
    parser.add_argument('--keep', default=None,
                        help='Comma-separated org unit uids to keep, with their '
                             'descendants. Default: whichever hold enrolments.')
    parser.add_argument('--level', type=int, default=REGION_LEVEL,
                        help='Hierarchy level the kept units sit at (default: %(default)s).')
    parser.add_argument('--restore', default=None,
                        help='Put a saved assignment back, from a backup file.')
    parser.add_argument('--confirm', default=None,
                        help='Type %s to save the change.' % CONFIRM_PHRASE)
    args = parser.parse_args()

    inst = htn_instances.get(args.instance)
    if inst.env_prefix.upper() in REFUSE_PREFIXES:
        logger.error('%s serves real patients. This script rewrites a programme '
                     'and will not run against it.' % inst.env_prefix)
        sys.exit(2)

    base, user, pw = credentials(inst.env_prefix)
    base = base.rstrip('/')
    session = requests.Session()
    session.auth = (user, pw)

    do_it = args.confirm == CONFIRM_PHRASE
    logger.info('instance %s (%s)' % (args.instance, base))
    logger.info('mode %s' % ('APPLY' if do_it else 'dry run'))

    current = session.get('%s/api/programs/%s' % (base, inst.program), params={
        'fields': 'id,name,organisationUnits[id,name,path]'}, timeout=900).json()
    assigned = current['organisationUnits']
    logger.info('programme %s, assigned to %d org unit(s)'
                % (current.get('name'), len(assigned)))

    stamp = datetime.now().strftime('%Y%m%d-%H%M%S')
    backup = 'program-ou-backup-%s-%s.json' % (args.instance, stamp)
    save_backup(backup, inst.program, current.get('name'), assigned)
    logger.info('current assignment saved to %s' % backup)

    if args.restore:
        with open(args.restore, encoding='utf-8') as f:
            saved = json.load(f)
        ids = [o['id'] for o in saved['organisationUnits']]
        logger.info('restoring %d org unit(s) from %s' % (len(ids), args.restore))
        if not do_it:
            logger.warning('Nothing saved. Re-run with --confirm %s.' % CONFIRM_PHRASE)
            return
        r = patch_org_units(session, base, inst.program, ids)
        logger.info('PATCH HTTP %s %s' % (r.status_code,
                                          'ok' if r.status_code < 400 else r.text[:300]))
        sys.exit(0 if r.status_code < 400 else 1)

    if args.keep:
        wanted = [k.strip() for k in args.keep.split(',') if k.strip()]
        names = session.get('%s/api/organisationUnits' % base, params={
            'filter': 'id:in:[%s]' % ','.join(wanted), 'fields': 'id,name',
            'paging': 'false'}, timeout=300).json()['organisationUnits']
        missing = set(wanted) - {o['id'] for o in names}
        if missing:
            logger.error('not on this instance: %s' % sorted(missing))
            sys.exit(1)
        keep_regions = names
    else:
        logger.info('finding the org units that hold enrolments')
        keep_regions = regions_with_data(session, base, inst.program, args.level)

    if not keep_regions:
        logger.error('nothing holds enrolments; refusing to empty the programme')
        sys.exit(1)
    logger.info('keeping %s' % ', '.join(o['name'] for o in keep_regions))

    keep_ids = {o['id'] for o in keep_regions}
    keep = [o for o in assigned
            if any(k in (o.get('path') or '') for k in keep_ids)]
    logger.info('  keeping  %d org unit(s)' % len(keep))
    logger.info('  removing %d org unit(s)' % (len(assigned) - len(keep)))

    inside = count_enrollments(session, base, inst.program, sorted(keep_ids))
    everywhere = count_enrollments(session, base, inst.program)
    logger.info('enrolments inside the kept units: %s' % inside)
    logger.info('enrolments on the whole instance: %s' % everywhere)
    if inside is None or everywhere is None:
        logger.error('could not count enrolments; stopping without writing')
        sys.exit(1)
    if inside != everywhere:
        logger.error('%s enrolment(s) sit outside the units being kept; stopping '
                     'without writing' % (everywhere - inside))
        sys.exit(1)
    logger.info('every enrolment is inside the units being kept')

    if not do_it:
        logger.warning('Nothing saved. Re-run with --confirm %s to drop %d org '
                       'unit(s).' % (CONFIRM_PHRASE, len(assigned) - len(keep)))
        return

    r = patch_org_units(session, base, inst.program, [o['id'] for o in keep])
    logger.info('PATCH HTTP %s %s' % (r.status_code,
                                      'ok' if r.status_code < 400 else r.text[:300]))
    if r.status_code >= 400:
        sys.exit(1)

    after = session.get('%s/api/programs/%s' % (base, inst.program), params={
        'fields': 'organisationUnits~size'}, timeout=600).json()
    logger.info('assigned after: %s' % after.get('organisationUnits'))
    logger.info('enrolments still readable: %s'
                % count_enrollments(session, base, inst.program))


if __name__ == '__main__':
    main()
