#!/usr/bin/env python3
"""پیش‌نویس کاتالوگ از sources.yaml کالکتور موجود می‌سازد (قدم ۱ روی دادهٔ فعلی).

هر پروایدرِ منابع رسمی یک رکورد پیش‌نویس می‌شود؛ سهمیه و مدل‌ها هنوز استخراج نشده‌اند،
پس «نامشخص» می‌مانند و سطح مدرک «تأییدنشده» با برچسب هشدار است — حدس نمی‌زنیم.
قدم ۲ (خوانندهٔ رجیستری و استخراج از سند رسمی) این فیلدها را پر و مدرک را ارتقا می‌دهد.

    python make_draft_catalog.py <sources.yaml> <catalog.draft.json>
"""
from __future__ import annotations

import json
import sys
from collections import OrderedDict
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse


def parse_sources(text: str) -> list[dict]:
    """پارس سبک همان قالب تخت sources.yaml خودمان (بدون وابستگی به PyYAML)."""
    sources, current = [], None
    for line in text.splitlines():
        if line.startswith("- "):
            current = {}
            sources.append(current)
            line = "  " + line[2:]
        if current is None or ":" not in line or line.lstrip().startswith("#"):
            continue
        key, _, value = line.strip().partition(":")
        value = value.strip().strip('"')
        current[key.strip()] = None if value in ("null", "") else value
    return sources


def draft_catalog(sources: list[dict]) -> dict:
    providers: OrderedDict[str, dict] = OrderedDict()
    for src in sources:
        pid, url = src.get("provider"), src.get("url")
        if not pid or not url or src.get("family") != "official":
            continue
        rec = providers.setdefault(pid, {
            "id": pid,
            "name": src.get("name") or pid,
            "official_url": url,
            "category": "api_provider",
            "models": [],
            "quota": {"type": "unknown", "amount_text": None, "reset_or_expiry": None},
            "activation_conditions": ["unknown"],
            "access_label": "unknown",
            "api_transferable": None,
            "data_privacy": "unknown",
            "activation_url": None,
            "evidence": {"level": "unverified", "last_verified": None, "source_urls": []},
            "lifecycle": "candidate",
            "publish_section": "unverified",
            "warning": "پیش‌نویس: سهمیه هنوز از سند رسمی استخراج و تأیید نشده است",
            "notes": None,
        })
        domain = ".".join((urlparse(url).hostname or "").split(".")[-2:])
        domains = rec.setdefault("official_domains", [])
        if domain and domain not in domains:
            domains.append(domain)
        if url not in rec["evidence"]["source_urls"]:
            rec["evidence"]["source_urls"].append(url)
        if url.endswith(("/apikey", "/keys")) or "api-keys" in url:
            rec["activation_url"] = url
    return {
        "schema_version": 1,
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "records": list(providers.values()),
    }


if __name__ == "__main__":
    sources = parse_sources(Path(sys.argv[1]).read_text(encoding="utf-8"))
    catalog = draft_catalog(sources)
    Path(sys.argv[2]).write_text(
        json.dumps(catalog, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"{len(sources)} منبع ← {len(catalog['records'])} رکورد پیش‌نویس")
