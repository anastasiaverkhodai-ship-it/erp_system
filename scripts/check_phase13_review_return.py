"""Offline completeness check for protected copies of the independent review.

Only aggregate counts and public row IDs leave this process. No signature,
appointment or legal outcome is inferred. No registry or database is written.
"""
import argparse
from collections import Counter
import csv
from datetime import date
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
import re

if __package__:
    from .verify_phase13_review_bundle import TARGET, verify
else:
    from verify_phase13_review_bundle import TARGET, verify


class ReturnError(ValueError):
    pass


def _check(value, reason):
    if not value:
        raise ReturnError(reason)


def _records(raw):
    try:
        table = csv.reader(StringIO(raw.decode('utf-8-sig'), newline=''), strict=True)
        header = next(table)
        _check(header and len(header)==len(set(header)), 'Invalid header')
        rows = [dict(zip(header,line,strict=True)) for line in table]
    except (UnicodeError, ValueError, csv.Error, StopIteration):
        raise ReturnError('Malformed review CSV') from None
    return header, rows


def _table(template, returned, *, identity, first_editable):
    keys, base = _records(template)
    columns, rows = _records(returned)
    _check(keys == columns, 'Column list differs from the verified template')
    _check(len(base)==len(rows), 'Review population differs from the verified template')
    by_id = {row[identity]:row for row in rows}
    _check(len(by_id)==len(rows), 'Duplicate review identifier')
    locked = keys[:keys.index(first_editable)]
    for original in base:
        item = by_id.get(original[identity])
        _check(item and all(item[k]==original[k] for k in locked),
               'Unknown identifier or changed source facts')
        yield item


def _exact_day(value):
    try:
        return date.fromisoformat(value).isoformat()==value
    except ValueError:
        return False


def _verify_files(files):
    fingerprints = set()
    for path in files:
        _check(path.is_file(), 'Evidence supplied for hashing must be a regular file')
        digest = sha256()
        size = 0
        with path.open('rb') as handle:
            for chunk in iter(lambda:handle.read(1024*1024),b''):
                digest.update(chunk)
                size += len(chunk)
        _check(size, 'Empty evidence file')
        fingerprints.add(digest.hexdigest())
    return fingerprints


def inspect_return(root, protected_copy, files=()):
    manifest = verify(root)
    _check(sha256((protected_copy/'review_manifest.json').read_bytes()).hexdigest()==manifest,
           'Returned review targets a different candidate')
    known = _verify_files(files)
    result = dict(review_manifest_sha256=manifest, official_generation='BLOCKED',
                  approval_written=False, signed_identity_verified=False, phase13='OPEN')
    for file, key, start, group in (
        ('field_review.csv','review_id','decision','fields'),
        ('evidence_receipt.csv','id','assigned_owner_ref','evidence'),
    ):
        counts = Counter()
        issues = {}
        for row in _table((root/TARGET/file).read_bytes(),(protected_copy/file).read_bytes(),
                          identity=key,first_editable=start):
            decision = row['decision'].strip()
            _check(decision in ('','pending','approve','reject'), 'Unrecognized decision value')
            counts[decision or 'blank'] += 1
            if decision in ('','pending'):
                continue
            required = ['reviewer_ref','signed_decision_sha256']
            if group=='fields':
                required.append('legal_reason_and_exceptions')
                if decision=='approve':
                    required += ['applicable_from','positive_pg_ref','negative_pg_ref']
            elif decision=='approve':
                required += ['assigned_owner_ref','issuer_authority_ref','private_archive_ref',
                             'document_sha256','scope_and_dates','verification_ref']
            missing = [k for k in required if not row[k].strip()]
            if group=='fields':
                first,last = row['applicable_from'], row['applicable_through']
                if (first and not _exact_day(first)) or (last and (not first or not _exact_day(last) or first>last)):
                    missing.append('interval_invalid')
            for k in ('signed_decision_sha256','document_sha256'):
                token = row.get(k,'').strip()
                if token:
                    if not re.fullmatch('[a-fA-F0-9]{64}',token):
                        missing.append(k+'_invalid')
                    elif token.lower() not in known:
                        missing.append(k+'_bytes_not_verified')
            if missing:
                issues[row[key]]=missing
        result[group]=dict(declared=dict(counts),outstanding=counts['blank']+counts['pending'],
                           needs_correction=issues)
    # Always require authentication by a real independent reviewer. Even a
    # matching binary says nothing about issuer authority or signature validity.
    result['independent_validation_required']=True
    return result


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('protected_copy',type=Path)
    parser.add_argument('--evidence',type=Path,action='append',default=[])
    args=parser.parse_args()
    try:
        result=inspect_return(Path(__file__).resolve().parents[1],args.protected_copy,args.evidence)
    except (OSError,ValueError,csv.Error) as exc:
        parser.exit(2, str(exc)+'\n' if isinstance(exc,ReturnError) else 'Cannot validate the supplied review.\n')
    print(json.dumps(result,ensure_ascii=False,indent=2))
    if any(result[key]['needs_correction'] for key in ('fields','evidence')):
        parser.exit(1)


if __name__=='__main__':
    main()
