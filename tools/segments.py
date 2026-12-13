"""Publish metadata-only pages. Legacy clients continue to read version.json."""
import argparse
import base64
import unicodedata
import hashlib
import json
import os
from collections import defaultdict
from pathlib import Path
from urllib.parse import urlencode

import catalog as core

ROOT = core.ROOT / 'segments'
MANIFEST = ROOT / 'manifest.json'
LIMIT = 128 * 1024


def encode(obj):
    return (json.dumps(obj, ensure_ascii=False, separators=(',', ':'), sort_keys=True) + '\n').encode()


def atomic(path, data):
    tmp = path.with_suffix('.tmp')
    tmp.write_bytes(data)
    os.replace(tmp, path)


def load():
    if not MANIFEST.exists():
        return {}, {}
    manifest = json.loads(MANIFEST.read_bytes())
    rows = {}
    for page in manifest['pages']:
        digest = page['sha256']
        core.require(core.re.fullmatch('[a-f0-9]{64}', digest), 'Invalid page name')
        raw = (ROOT / (digest + '.json')).read_bytes()
        core.require(len(raw) <= LIMIT and hashlib.sha256(raw).hexdigest() == digest, 'Damaged page')
        entries = json.loads(raw)
        if 'grams' in page:
            core.require(page['grams']==search_bitmap(entries),'Incorrect search directory')
        core.require(len(entries) == page['count'], 'Page count mismatch')
        for row in entries:
            core.require(row['id'] not in rows, 'Duplicate identity')
            rows[row['id']] = row
    core.require(len(rows) == manifest['count'] and manifest['schema'] == 2, 'Invalid manifest')
    return manifest, rows


def import_batch(rows, cursor, known):
    since, offset = cursor
    params = {'createdAtSince': since, 'offset': offset, 'limit': 32, 'order[createdAt]': 'asc',
              'availableTranslatedLanguage[]': 'ru', 'contentRating[]': ['safe','suggestive'],
              'includes[]': ['author','cover_art']}
    payload = core.api('/manga?' + urlencode(params, doseq=True))
    for item in payload['data']:
        rid, a = item['id'], item['attributes']
        core.require(core.UUID.fullmatch(rid), 'Invalid MangaDex ID')
        if rid in known or a.get('contentRating') not in ('safe','suggestive'):
            continue
        titles = [a['title'], *a.get('altTitles', [])]
        title = next((t['ru'] for t in titles if core.text(t.get('ru'),250) and core.re.search('[А-Яа-яЁё]',t['ru'])), None)
        if not title:
            continue
        aliases = dict.fromkeys(v for t in titles for v in t.values() if core.text(v,250) and v != title)
        key = 'md-' + rid
        row = dict(id=key, mangaDexId=rid, title=title, names=list(aliases)[:24],
                   contentRating=a['contentRating'], status=a.get('status'), year=a.get('year'),
                   description=(a.get('description',{}).get('ru') or '')[:2000],
                   tags=[t['attributes']['name']['en'] for t in a.get('tags',[]) if t['attributes']['name'].get('en')],
                   authors=[r['attributes']['name'] for r in item['relationships'] if r['type']=='author' and r.get('attributes',{}).get('name')])
        cover=next((r['attributes'].get('fileName','') for r in item['relationships'] if r['type']=='cover_art' and r.get('attributes')), '')
        if core.re.fullmatch(r'[a-zA-Z0-9.-]+\.(?:png|jpg|jpeg|webp)',cover):
            row['coverSmall']='https://uploads.mangadex.org/covers/'+rid+'/'+cover+'.256.jpg'
        rows[key]=row
    if not payload['data']:
        return cursor
    last=payload['data'][-1]['attributes']['createdAt'][:19]
    tied=sum(item['attributes']['createdAt'][:19]==last for item in payload['data'])
    return [last,tied+(offset if last==since else 0)]


CYRILLIC=dict(zip("абвгдеёжзийклмнопрстуфхцчшщъыьэюя",
                  "a b v g d e e zh z i y k l m n o p r s t u f kh ts ch sh shch _ y _ e yu ya".split()))


def search_bitmap(records):
    # A missing bit excludes a page. An accidental hash collision only costs a read.
    bits=bytearray(128)
    for row in records:
        fields=[row['title'],*row.get('names',[]),*row.get('authors',[]),*row.get('tags',[]),row.get('description','')]
        for field in fields:
            value=''.join(CYRILLIC.get(ch,ch).replace('_','') for ch in unicodedata.normalize('NFKC',field).lower())
            words=''.join(ch if ch.isalnum() else ' ' for ch in value).split()
            for word in words:
                for a,b in zip(word,word[1:]):
                    h=(ord(a)*31+ord(b))%1024
                    bits[h//8]|=1<<(h%8)
    return base64.b64encode(bits).decode('ascii')


def publish(expand):
    core.verify_version()
    ROOT.mkdir(exist_ok=True)
    old, rows=load()
    legacy=core.load('manga.json')
    known={r['mangaDexId'] for r in legacy if r.get('mangaDexId')}
    rows={k:r for k,r in rows.items() if k.startswith('md-') and r.get('mangaDexId') not in known}
    rows.update((r['id'],r) for r in legacy)
    cursor=old.get('cursor',['2000-01-01T00:00:00',0])
    if expand:
        cursor=import_batch(rows,cursor,known)
    buckets=defaultdict(list)
    for k in sorted(rows):
        buckets[hashlib.sha256(k.encode()).digest()[0]//16].append(rows[k])
    pages=[]
    def emit(records):
        raw=encode(records)
        if len(raw)>LIMIT:
            core.require(len(records)>1,'Metadata record exceeds page budget')
            mid=len(records)//2
            emit(records[:mid])
            emit(records[mid:])
            return
        digest=hashlib.sha256(raw).hexdigest()
        path=ROOT/(digest+'.json')
        if not path.exists():
            atomic(path,raw)
        pages.append(dict(sha256=digest,count=len(records),grams=search_bitmap(records)))
    for bucket in sorted(buckets):
        emit(buckets[bucket])
    if old.get('pages')!=pages or old.get('cursor')!=cursor:
        manifest=dict(schema=2,version=old.get('version',0)+1,count=len(rows),pages=pages,cursor=cursor)
        atomic(MANIFEST,encode(manifest))
    load()


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--expand',action='store_true')
    parser.add_argument('--check',action='store_true')
    args=parser.parse_args()
    if args.check:
        core.require(MANIFEST.exists(),'Missing manifest')
        load()
    else:
        publish(args.expand)
