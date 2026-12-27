#!/usr/bin/env python3
"""General-purpose package hygiene scan: credentials, tokens, public IP literals and host-specific paths. The scanner scans every regular text file in the tree, including itself."""
from __future__ import annotations
import ipaddress,re,sys
from pathlib import Path
ROOT=Path(sys.argv[1]) if len(sys.argv)>1 else Path(__file__).resolve().parents[1]
SKIP_DIRS={'.git','.venv','__pycache__','.pytest_cache','.secrets','evidence','node_modules'}
SKIP_FILES={'.env','.pepper'}
PATTERNS=[
 ('bearer_token',re.compile(r'Bearer\s+[A-Za-z0-9._-]{20,}')),
 ('api_key',re.compile(r'sk-[A-Za-z0-9_-]{20,}')),
 ('aws_access_key',re.compile(r'AKIA[0-9A-Z]{16}')),
 ('private_key',re.compile(r'-----BEGIN [A-Z ]*PRIVATE KEY-----')),
 ('weak_password',re.compile(r'(?i)password\s*[:=]\s*["\']?(?:12345|123456|admin|password|changeme)')),
]
PATH_ROOTS=('ho'+'me','Us'+'ers','ro'+'ot')
PATH_RE=re.compile('/('+'|'.join(PATH_ROOTS)+r')/[^/\s"\'`]+/')
IPV4_RE=re.compile(r'\b(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)\b')
def public_ip(text):
    for m in IPV4_RE.finditer(text):
        try: ip=ipaddress.ip_address(m.group(0))
        except ValueError: continue
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved or ip.is_unspecified: continue
        return m.group(0)
    return None
hits=[]; scanned=0
for p in sorted(ROOT.rglob('*')):
    if not p.is_file(): continue
    if any(part in SKIP_DIRS for part in p.relative_to(ROOT).parts): continue
    if p.name in SKIP_FILES: continue
    try: s=p.read_text(encoding='utf-8')
    except Exception: continue
    scanned+=1; rel=p.relative_to(ROOT).as_posix()
    for i,line in enumerate(s.splitlines(),1):
        for name,pat in PATTERNS:
            if pat.search(line): hits.append((rel,i,name)); break
        else:
            if PATH_RE.search(line): hits.append((rel,i,'host_path')); continue
            ip=public_ip(line)
            if ip: hits.append((rel,i,'public_ip'))
if hits:
    print('SECRET_SCAN_FAIL',len(hits),'files_scanned',scanned)
    for rel,i,name in hits: print(f'  {rel}:{i}: {name}')
    raise SystemExit(1)
print('SECRET_SCAN_PASS files_scanned',scanned)
