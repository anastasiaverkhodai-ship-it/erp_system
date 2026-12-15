"""Offline provenance and applicability checks. No database or live legal mirror required."""
from datetime import date
from hashlib import sha256
import json
from pathlib import Path
import re
from urllib.parse import quote

ROOT = Path(__file__).resolve().parents[1]
RAW = (ROOT / 'docs/phase23_sources/evidence.json').read_bytes()
DATA = json.loads(RAW)
ACTS = {row['nreg']: row for row in DATA['acts']}
LAWS = {'996-14', '2755-17', '108/95-вр', '2297-17'}
ORIGINAL = {'z0892-99', 'z0893-99', 'z0168-95', 'z0288-00', 'z0751-99',
            'z0860-99', 'z0027-00', 'z0515-00'}
OTHERS = {'z0336-13', 'v0163500-22', 'z1471-26', 'z1386-26', 'z0323-23'}


def dates(key):
    return [s.split('\t')[2] for s in ACTS[key]['history']]


def edition(key, day):
    return f'https://zakon.rada.gov.ua/laws/show/{quote(key)}/ed{day}#Text'


def test_registry_snapshot_and_revision_history():
    assert sha256(RAW).hexdigest() == '06c98f2acb77af5ec92ff9bddf9e46724c07cb12a2c901d3e4b64b2e346adbe3'
    assert DATA['as_of'] == '2026-12-15'
    assert set(ACTS) == LAWS | ORIGINAL | OTHERS
    assert len(ACTS) == len(DATA['acts'])
    assert [item['file'] for item in DATA['catalogs']] == ['doc.zip', 'doc-update.zip']
    for key, row in ACTS.items():
        card = row['card'].split('\t')
        assert card[1] == key and card[3] == ('0' if key in ORIGINAL else '5')
        assert all(record.split('\t')[1] == key for record in row['history'])
        assert dates(key) == sorted(dates(key))
        actual = max(day for day in dates(key) if day <= DATA['as_of'].replace('-', ''))
        assert date.fromisoformat(row['edition']).strftime('%Y%m%d') == actual == card[8]
        assert row['url'] == edition(key, actual) and row['points']


def test_law_markers_and_registered_originals():
    for key, row in ACTS.items():
        if key in LAWS:
            html = row['text']
            assert html['file'] == 'd' + row['card'].split('\t')[0] + '.htm'
            assert html['url'] == 'https://data.rada.gov.ua/ogd/zak/perv/text/' + html['file']
            assert re.fullmatch('[a-f0-9]{64}', html['sha256'])
            assert len(html['anchors']) >= 2
            for mark in html['anchors']:
                assert 0 < mark['offset'] < html['bytes'] - len(mark['marker'].encode())
                assert mark['point'] and mark['marker']
            continue
        meta = row['record']
        raw = (ROOT / meta['file']).read_bytes()
        assert sha256(raw).hexdigest() == meta['file_sha256']
        data = json.loads(raw)
        records = data['entries'] if 'entries' in data else data['justice']['records']
        rec, = [item for item in records if item['nreg'] == key]
        original = rec.get('document', rec.get('original', rec))
        for field in ('start', 'end_exclusive', 'sha256'):
            assert meta[field] == original[field]
        assert rec['excerpts']
        for frag in rec['excerpts']:
            assert meta['start'] <= frag['start'] < frag['end_exclusive'] <= meta['end_exclusive']
            assert sha256(frag['text'].encode()).hexdigest() == frag['sha256']


def test_effective_periods_are_not_replaced_by_latest_editions():
    windows = DATA['periods']
    assert set(windows) == {'budget', 'trade', 'payroll', 'assets', 'vat'}
    guide = (ROOT / 'docs/phase23_rules.md').read_text()
    assert all(f'23.{i}' in guide for i in range(1, 7))
    for module, period in windows.items():
        assert (ROOT / f'tests/test_phase23_{module}_postgresql.py').is_file()
        start, end = [period[k].replace('-', '') for k in ('from', 'to')]
        assert start <= end <= '20261215'
        for key, links in period['editions'].items():
            first = max(day for day in dates(key) if day <= start)
            assert links == [edition(key, d) for d in dates(key) if first <= d <= end]
    assert windows['vat']['editions']['2755-17'] == [
        edition('2755-17', '20260531'), edition('2755-17', '20260917')]
    assert windows['payroll']['editions']['108/95-вр'] == [
        edition('108/95-вр', '20240824'), edition('108/95-вр', '20260923')]
    assert windows['budget']['editions']['996-14'] == [edition('996-14', '20240903')]
    assert windows['trade']['editions']['z0893-99'] == [
        edition('z0893-99', '20251223'), edition('z0893-99', '20261120')]
