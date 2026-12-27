#!/usr/bin/env python3
"""社区版初始实例引导：只建空组织与初始真人身份，不设密码、不签令牌。"""
from __future__ import annotations
import argparse
from pathlib import Path
from sqlalchemy import create_engine, text
from cube.config import load_settings
from cube.store import init_schema, transaction

def main():
    ap=argparse.ArgumentParser()
    ap.add_argument('--org-id', required=True)
    ap.add_argument('--org-name', required=True)
    ap.add_argument('--admin-actor', required=True)
    ap.add_argument('--admin-name', default=None)
    args=ap.parse_args()
    settings=load_settings()
    Path(settings.evidence_root).mkdir(parents=True, exist_ok=True)
    engine=create_engine(settings.database_url, future=True)
    init_schema(engine)
    with transaction(engine) as conn:
        org=conn.execute(text('SELECT organization_id FROM organizations WHERE organization_id=:o'), {'o':args.org_id}).one_or_none()
        if org is None:
            conn.execute(text('INSERT INTO organizations (organization_id,name) VALUES (:o,:n)'), {'o':args.org_id,'n':args.org_name})
        actor=conn.execute(text('SELECT actor_id FROM actors WHERE actor_id=:a'), {'a':args.admin_actor}).one_or_none()
        if actor is None:
            conn.execute(text("INSERT INTO actors (actor_id,organization_id,kind,name) VALUES (:a,:o,'human',:n)"), {'a':args.admin_actor,'o':args.org_id,'n':args.admin_name or args.admin_actor})
        else:
            row=conn.execute(text('SELECT organization_id FROM actors WHERE actor_id=:a'), {'a':args.admin_actor}).scalar()
            if row!=args.org_id: raise SystemExit(f'身份 {args.admin_actor} 已属于 {row}，与 --org-id 不符，已中止')
    print(f'INIT_OK org={args.org_id} admin_actor={args.admin_actor}')

if __name__=='__main__': main()
