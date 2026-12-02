"""
Correct two faults in HTN/DM program indicator filters.

FAULT 1 - comparing to a value the option set forbids.

    A{jCRIT4GMMOS} == '1'     HTN - Does patient have hypertension?
    A{v4DnYfXn9Mu} == '1'     HTN - Does patient have diabetes?

Both attributes are bound to the YES/NO option set, so '1' is not a value the
data can hold and each of these returns zero for every period. The data is
sound - htn_engine.py writes yes_no(...) and sync_patients.py sets "YES"
outright - so it is the filters that drifted.

FAULT 2 - a diabetes indicator filtering on the hypertension attribute.

Some indicators named for diabetes select on "Does patient have hypertension?"
instead of "...have diabetes?", so they count the wrong cohort. These are
found by name, which is a guess rather than a proof, so the rule is kept
deliberately tight: the name has to speak of diabetes, the filter has to
mention the hypertension attribute, and it must not mention the diabetes
attribute at all. An indicator that already names both is left alone, because
"diabetic patients who are also hypertensive" is a real thing to measure.

Nothing is rewritten on a guess beyond that. For fault 1 only `==` is
corrected; a `!=` against a forbidden value is reported and left, because
turning an always-true test into a real one changes what is counted, and that
is a person's decision.

    python fix_yes_no_filters.py --target SANDBOX1                  # dry run
    python fix_yes_no_filters.py --target SANDBOX1 --confirm APPLY  # apply it
    python fix_yes_no_filters.py --target EGYPT_SANDBOX3 --export changes.json

Originals are backed up first and every new filter is validated by the server
before it is saved. --export writes a before/after record of every change,
including the aggregate indicators that read the corrected ones, and works in
a dry run so the file can be reviewed before anything is saved.
"""

import argparse
import json
import re
import sys
from datetime import datetime

from dhis2 import RequestException as DHIS2RequestException
from logzero import logger

from tracker_common import load_api

CONFIRM_PHRASE = 'APPLY'

# Fault 1: the only literal rewrites this script will make, and only when the
# option set holds exactly these two codes.
SAFE_MAP = {'1': 'YES', '0': 'NO'}
SAFE_CODES = {'YES', 'NO'}

# Fault 2: an indicator whose name matches this is about diabetes.
DIABETES_NAME = re.compile(r'\bdiabet|\bdm\b|\(dm\)', re.IGNORECASE)

# These rewrite metadata. Keep them off the instances that serve real patients.
REFUSE_PREFIXES = {'NIGERIA_NCD', 'EGYPT_PROD'}

# A{uid} or #{programStageUid.dataElementUid}, then == or != , then a literal.
COMPARISON = re.compile(
    r"(?P<kind>[A#])\{(?P<first>[A-Za-z][A-Za-z0-9]{10})"
    r"(?:\.(?P<second>[A-Za-z][A-Za-z0-9]{10}))?\}"
    r"\s*(?P<op>==|!=)\s*'(?P<literal>[^']*)'")


def load_pis(api):
    return api.get('programIndicators', params={
        'paging': 'false', 'fields': 'id,name,filter,program[id,name]',
    }).json()['programIndicators']


def load_attributes(api):
    return api.get('trackedEntityAttributes', params={
        'paging': 'false', 'fields': 'id,name,optionSet[name,options[code]]',
    }).json()['trackedEntityAttributes']


def load_option_sets(api, attributes):
    """uid -> option codes, for attributes and data elements alike."""
    codes = {}
    sources = [attributes]
    sources.append(api.get('dataElements', params={
        'paging': 'false', 'fields': 'id,name,optionSet[name,options[code]]',
    }).json()['dataElements'])
    for items in sources:
        for item in items:
            option_set = item.get('optionSet') or {}
            options = option_set.get('options') or []
            if options:
                codes[item['id']] = {
                    'name': item.get('name'),
                    'set': option_set.get('name'),
                    'codes': [o['code'] for o in options],
                }
    return codes


def find_flag(attributes, disease):
    """The 'Does patient have <disease>?' attribute on THIS instance.

    Resolved by name rather than hard-coded, because the script is pointed at
    three instances and a uid that matches on one is not a promise about the
    others.
    """
    hits = [a for a in attributes
            if 'have' in (a.get('name') or '').lower()
            and disease in (a.get('name') or '').lower()]
    if len(hits) == 1:
        return hits[0]
    if not hits:
        logger.warning('  no "does patient have %s" attribute found' % disease)
    else:
        logger.warning('  %d attributes look like "have %s": %s - skipping fault 2'
                       % (len(hits), disease, [h['id'] for h in hits]))
    return None


def mismatches(pi, option_sets):
    """Every comparison in this filter against a value the option set forbids."""
    out = []
    for m in COMPARISON.finditer(pi.get('filter') or ''):
        uid = m.group('second') or m.group('first')
        meta = option_sets.get(uid)
        if not meta or m.group('literal') in meta['codes']:
            continue
        out.append({'uid': uid, 'op': m.group('op'), 'literal': m.group('literal'),
                    'meta': meta, 'text': m.group(0)})
    return out


def is_rewritable(hit):
    """True only for the one literal case this script will decide by itself."""
    return (hit['op'] == '=='
            and set(hit['meta']['codes']) == SAFE_CODES
            and hit['literal'] in SAFE_MAP)


def wrong_flag(pi, htn, dm):
    """True when a diabetes indicator selects on the hypertension attribute."""
    if not htn or not dm:
        return False
    if not DIABETES_NAME.search(pi.get('name') or ''):
        return False
    text = pi.get('filter') or ''
    return ('A{%s}' % htn['id']) in text and ('A{%s}' % dm['id']) not in text


def apply_fixes(pi, hits, swap):
    """Return the corrected filter and a list of what changed, in words."""
    text = pi.get('filter') or ''
    notes = []
    for hit in hits:
        replacement = hit['text'].replace("'%s'" % hit['literal'],
                                          "'%s'" % SAFE_MAP[hit['literal']])
        text = text.replace(hit['text'], replacement)
        notes.append("%s: '%s' -> '%s'" % (hit['meta']['name'], hit['literal'],
                                           SAFE_MAP[hit['literal']]))
    if swap:
        htn, dm = swap
        text = text.replace('A{%s}' % htn['id'], 'A{%s}' % dm['id'])
        notes.append('attribute: %s -> %s' % (htn['name'], dm['name']))
    return text, notes


def validate_filter(api, expression):
    """Ask the server whether a filter is valid.

    The endpoint takes the raw expression as the body, so it bypasses
    api.post().
    """
    url = '%s/api/programIndicators/filter/description' % api.base_url
    try:
        r = api.session.post(url, params={'programIndicatorId': ''},
                             data=expression.encode('utf-8'),
                             headers={'Content-Type': 'text/plain'}, timeout=60)
        body = r.json()
        return body.get('status') == 'OK', body.get('message') or body.get('description')
    except Exception as e:
        return False, str(e)[:200]


def downstream(api, pi_ids):
    """Aggregate indicators that read these program indicators."""
    inds = api.get('indicators', params={
        'paging': 'false', 'fields': 'id,name,numerator,denominator',
    }).json()['indicators']
    out = []
    for i in inds:
        text = (i.get('numerator') or '') + (i.get('denominator') or '')
        used = [p for p in pi_ids if p in text]
        if used:
            out.append({'id': i['id'], 'name': i['name'],
                        'readsProgramIndicators': used})
    return out


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--target', required=True,
                        help='Credential prefix in .env naming the instance to act on, '
                             'e.g. SANDBOX1, HTN_DM_DEMO, EGYPT_SANDBOX3.')
    parser.add_argument('--confirm', default=None,
                        help='Type %s to save the changes.' % CONFIRM_PHRASE)
    parser.add_argument('--export', default=None,
                        help='Write a before/after record of every change to this '
                             'file. Works in a dry run too.')
    args = parser.parse_args()

    if args.target.upper() in REFUSE_PREFIXES:
        logger.error('%s serves real patients. This script rewrites metadata and '
                     'will not run against it.' % args.target)
        sys.exit(2)

    api = load_api(args.target, 'target (%s)' % args.target)
    logger.info('Target DHIS2 %s' % api.version)

    attributes = load_attributes(api)
    option_sets = load_option_sets(api, attributes)
    htn = find_flag(attributes, 'hypertension')
    dm = find_flag(attributes, 'diabetes')
    if htn and dm:
        logger.info('  hypertension flag %s, diabetes flag %s' % (htn['id'], dm['id']))

    pis = load_pis(api)
    logger.info('%d program indicator(s), %d item(s) bound to an option set'
                % (len(pis), len(option_sets)))

    planned, parked = [], []
    for pi in pis:
        hits = [h for h in mismatches(pi, option_sets) if is_rewritable(h)]
        for h in mismatches(pi, option_sets):
            if not is_rewritable(h):
                parked.append((pi, h))
        swap = (htn, dm) if wrong_flag(pi, htn, dm) else None
        if hits or swap:
            planned.append((pi, hits, swap))

    for pi, hit in parked:
        logger.warning("  left alone: %s %s - compares %s %s '%s' but %s allows %s"
                       % (pi['id'], pi['name'][:36], hit['uid'], hit['op'],
                          hit['literal'], hit['meta']['set'], hit['meta']['codes']))

    literal_only = [p for p in planned if p[1] and not p[2]]
    swap_any = [p for p in planned if p[2]]
    logger.info('%d to correct: %d wrong literal, %d wrong attribute'
                % (len(planned), len(literal_only), len(swap_any)))
    for pi, hits, swap in planned:
        _, notes = apply_fixes(pi, hits, swap)
        logger.info('  %s  %-48s %s' % (pi['id'], pi['name'][:48], '; '.join(notes)))

    if not planned:
        logger.info('Nothing to change.')
        if args.export:
            with open(args.export, 'w', encoding='utf-8') as f:
                json.dump({'instance': api.base_url, 'target': args.target,
                           'generated': datetime.now().isoformat(timespec='seconds'),
                           'programIndicators': [], 'indicatorsAffected': []},
                          f, indent=2)
            logger.info('Wrote %s' % args.export)
        return

    record = []
    for pi, hits, swap in planned:
        new_filter, notes = apply_fixes(pi, hits, swap)
        record.append({
            'id': pi['id'], 'name': pi['name'],
            'program': (pi.get('program') or {}).get('name'),
            'filterBefore': pi.get('filter'), 'filterAfter': new_filter,
            'changes': notes,
            'fault': ('wrong attribute' if swap else 'wrong literal'),
        })

    stamp = datetime.now().strftime('%Y%m%d-%H%M%S')
    backup = 'filter-backup-%s-%s.json' % (args.target.lower(), stamp)
    with open(backup, 'w', encoding='utf-8') as f:
        json.dump(record, f, indent=2)
    logger.info('Originals backed up to %s' % backup)

    reads = downstream(api, [pi['id'] for pi, _, _ in planned])
    for r in reads:
        logger.info('  downstream indicator: %s %s' % (r['id'], r['name'][:56]))

    if args.export:
        with open(args.export, 'w', encoding='utf-8') as f:
            json.dump({
                'instance': api.base_url, 'target': args.target,
                'generated': datetime.now().isoformat(timespec='seconds'),
                'applied': args.confirm == CONFIRM_PHRASE,
                'programIndicators': record,
                'indicatorsAffected': reads,
            }, f, indent=2)
        logger.info('Wrote %s' % args.export)

    if args.confirm != CONFIRM_PHRASE:
        logger.warning('Nothing saved. Re-run with --confirm %s to change %d '
                       'program indicator(s).' % (CONFIRM_PHRASE, len(planned)))
        return

    updated = failed = 0
    for pi, hits, swap in planned:
        new_filter, _ = apply_fixes(pi, hits, swap)

        ok, message = validate_filter(api, new_filter)
        if not ok:
            logger.error('  %s %s: server rejected the new filter (%s); left unchanged'
                         % (pi['id'], pi['name'][:40], message))
            failed += 1
            continue

        try:
            full = api.get('programIndicators/%s' % pi['id'],
                           params={'fields': ':owner'}).json()
            full['filter'] = new_filter
            api.put('programIndicators/%s' % pi['id'], json=full)
            updated += 1
        except DHIS2RequestException as e:
            logger.error('  %s %s: save failed (%s)'
                         % (pi['id'], pi['name'][:40], str(e)[:140]))
            failed += 1

    logger.info('Updated %d, failed %d' % (updated, failed))

    after = load_pis(api)
    left = [pi for pi in after
            if any(is_rewritable(h) for h in mismatches(pi, option_sets))
            or wrong_flag(pi, htn, dm)]
    logger.info('Still wrong after the run: %d' % len(left))


if __name__ == '__main__':
    main()
