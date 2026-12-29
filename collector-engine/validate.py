#!/usr/bin/env python3
"""اعتبارسنج رکورد کاتالوگ موتور کالکتور — قدم ۱ ساخت (طراحی ۲۰۲۶-۱۲-۲۷).

فقط کتابخانهٔ استاندارد پایتون؛ روی سیستم شخصی سبک و GitHub Actions یکسان اجرا می‌شود.
قواعد، همان تصمیم‌های مرور طراحی‌اند:
- پوشش بر اعتماد مقدم است: رکورد تأییدنشده حذف نمی‌شود، ولی باید برچسب هشدار داشته باشد
  و در بخش جدا (unverified) بنشیند؛ رکورد سنددار تاریخ آخرین تأیید و منبع رسمی می‌خواهد.
- دسترسی (مستقیم/VPN) فقط برچسب است، نه فیلتر: هر سه مقدار معتبرند.
- ضد مسموم‌سازی: لینک فعال‌سازی باید روی همان دامنهٔ رسمی رکورد باشد.
- هیچ کلید/راز در کاتالوگ یا موجودی شخصی جا ندارد؛ فیلد مشکوک = خطا.
- موجودی شخصی فایل جدا است و record_id آن باید در کاتالوگ وجود داشته باشد.

اجرا:
    python validate.py catalog.json [inventory.json]
خروجی: خطاها و هشدارها به فارسی؛ کد خروج ۱ اگر خطایی باشد.
"""
from __future__ import annotations

import json
import re
import sys
from datetime import date
from pathlib import Path
from urllib.parse import urlparse

CATEGORIES = {"api_provider", "agent_tool", "credit_program", "voice_media"}
QUOTA_TYPES = {"daily", "monthly", "trial", "gift", "student", "unknown"}
CONDITIONS = {"card", "phone", "identity", "none", "unknown"}
ACCESS_LABELS = {"direct", "vpn", "unknown"}
PRIVACY = {"no_training", "may_train", "unknown"}
EVIDENCE_LEVELS = {"tested_with_key", "official_docs", "unverified"}
LIFECYCLES = {"candidate", "active", "stale", "expired"}
SECTIONS = {"documented", "unverified"}
RECORD_FIELDS = {
    "id", "name", "official_url", "category", "models", "quota",
    "activation_conditions", "access_label", "api_transferable",
    "data_privacy", "activation_url", "evidence", "lifecycle",
    "publish_section", "warning", "notes", "official_domains",
}
REQUIRED_FIELDS = RECORD_FIELDS - {"warning", "notes", "official_domains"}
SECRET_KEY_RE = re.compile(r"(api[_-]?key|secret|password|passwd|token|credential|private[_-]?key)", re.I)
SLUG_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
# جهش غیرعادی سهمیه یعنی بازبینی انسانی (ضد مسموم‌سازی)؛ سقف سخت نیست، هشدار است.
ABSURD_AMOUNT = 10_000_000


def registrable_domain(url: str) -> str:
    host = (urlparse(url).hostname or "").lower()
    parts = host.split(".")
    return ".".join(parts[-2:]) if len(parts) >= 2 else host


def find_secret_fields(obj, path: str, errors: list[str]) -> None:
    if isinstance(obj, dict):
        for key, value in obj.items():
            if SECRET_KEY_RE.search(str(key)):
                errors.append(f"{path}: فیلد مشکوک به راز «{key}» — کلید هرگز وارد کاتالوگ/موجودی نمی‌شود")
            find_secret_fields(value, f"{path}.{key}", errors)
    elif isinstance(obj, list):
        for i, value in enumerate(obj):
            find_secret_fields(value, f"{path}[{i}]", errors)


def valid_date(value) -> bool:
    if not isinstance(value, str):
        return False
    try:
        date.fromisoformat(value)
        return True
    except ValueError:
        return False


def validate_record(rec: dict, errors: list[str], warnings: list[str]) -> None:
    rid = rec.get("id", "<بدون شناسه>")
    where = f"رکورد {rid}"
    if not isinstance(rec, dict):
        errors.append(f"{where}: رکورد باید شیء باشد")
        return
    missing = REQUIRED_FIELDS - rec.keys()
    extra = rec.keys() - RECORD_FIELDS
    if missing:
        errors.append(f"{where}: فیلدهای لازم نیستند: {sorted(missing)}")
    if extra:
        errors.append(f"{where}: فیلد ناشناخته: {sorted(extra)}")
    if not SLUG_RE.match(str(rec.get("id", ""))):
        errors.append(f"{where}: شناسه باید slug کوچک باشد (a-z, 0-9, خط تیره)")
    if not str(rec.get("name", "")).strip():
        errors.append(f"{where}: نام خالی است")
    official = rec.get("official_url", "")
    if not (isinstance(official, str) and official.startswith("https://")):
        errors.append(f"{where}: نشانی رسمی باید https باشد")
    if rec.get("category") not in CATEGORIES:
        errors.append(f"{where}: دسته نامعتبر: {rec.get('category')}")
    if not isinstance(rec.get("models"), list):
        errors.append(f"{where}: models باید فهرست باشد (خالی یعنی هنوز استخراج نشده)")

    quota = rec.get("quota") or {}
    if quota.get("type") not in QUOTA_TYPES:
        errors.append(f"{where}: نوع سهمیه نامعتبر: {quota.get('type')}")
    amount = quota.get("amount_value")
    if amount is not None:
        if not isinstance(amount, (int, float)) or amount <= 0:
            errors.append(f"{where}: مقدار عددی سهمیه باید مثبت باشد")
        elif amount > ABSURD_AMOUNT:
            warnings.append(f"{where}: مقدار سهمیه غیرعادی بزرگ است ({amount}) — بازبینی انسانی لازم است")
    if quota.get("type") != "unknown" and not quota.get("amount_text"):
        warnings.append(f"{where}: نوع سهمیه مشخص است ولی متن مقدار خالی است")

    conditions = rec.get("activation_conditions")
    if not isinstance(conditions, list) or not conditions or not set(conditions) <= CONDITIONS:
        errors.append(f"{where}: شرط فعال‌سازی نامعتبر: {conditions}")
    elif "none" in conditions and len(conditions) > 1:
        errors.append(f"{where}: «بدون شرط» با شرط دیگر جمع نمی‌شود")
    if rec.get("access_label") not in ACCESS_LABELS:
        errors.append(f"{where}: برچسب دسترسی نامعتبر: {rec.get('access_label')}")
    if rec.get("api_transferable") not in (True, False, None):
        errors.append(f"{where}: api_transferable باید true/false/null باشد")
    if rec.get("data_privacy") not in PRIVACY:
        errors.append(f"{where}: برچسب حریم خصوصی نامعتبر: {rec.get('data_privacy')}")
    if rec.get("lifecycle") not in LIFECYCLES:
        errors.append(f"{where}: چرخهٔ عمر نامعتبر: {rec.get('lifecycle')}")

    activation = rec.get("activation_url")
    if activation is not None:
        if not (isinstance(activation, str) and activation.startswith("https://")):
            errors.append(f"{where}: لینک فعال‌سازی باید https باشد")
        else:
            # دامنه‌های رسمی اضافی (مثل aistudio.google.com کنار ai.google.dev)
            # فقط وقتی معتبرند که صریح در رکورد اعلام شده باشند؛ از رجیستری انسان‌ساخته می‌آیند.
            allowed = {registrable_domain(official)} | {
                str(d).lower() for d in rec.get("official_domains") or []
            }
            if registrable_domain(activation) not in allowed:
                errors.append(
                    f"{where}: لینک فعال‌سازی روی دامنهٔ رسمی اعلام‌شده نیست "
                    f"({registrable_domain(activation)} ∉ {sorted(allowed)}) — ضد مسموم‌سازی"
                )

    evidence = rec.get("evidence") or {}
    level = evidence.get("level")
    if level not in EVIDENCE_LEVELS:
        errors.append(f"{where}: سطح مدرک نامعتبر: {level}")
    section = rec.get("publish_section")
    if section not in SECTIONS:
        errors.append(f"{where}: بخش انتشار نامعتبر: {section}")
    sources = evidence.get("source_urls")
    if not isinstance(sources, list) or any(
        not (isinstance(u, str) and u.startswith("https://")) for u in sources or []
    ):
        errors.append(f"{where}: منبع‌های مدرک باید فهرست نشانی https باشند")

    # قلب تصمیم پوشش/اعتماد:
    if level == "unverified":
        if section != "unverified":
            errors.append(f"{where}: رکورد تأییدنشده باید در بخش جدا (unverified) منتشر شود")
        if not str(rec.get("warning") or "").strip():
            errors.append(f"{where}: رکورد تأییدنشده برچسب هشدار می‌خواهد")
    elif level in ("official_docs", "tested_with_key"):
        if section != "documented":
            errors.append(f"{where}: رکورد سنددار باید در بخش documented باشد")
        if not valid_date(evidence.get("last_verified")):
            errors.append(f"{where}: رکورد سنددار تاریخ آخرین تأیید معتبر می‌خواهد")
        elif date.fromisoformat(evidence["last_verified"]) > date.today():
            errors.append(f"{where}: تاریخ آخرین تأیید در آینده است")
        if not sources:
            errors.append(f"{where}: رکورد سنددار دست‌کم یک منبع رسمی می‌خواهد")


def validate_catalog(catalog: dict) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    warnings: list[str] = []
    find_secret_fields(catalog, "catalog", errors)
    if catalog.get("schema_version") != 1:
        errors.append("schema_version باید ۱ باشد")
    records = catalog.get("records")
    if not isinstance(records, list):
        errors.append("records باید فهرست باشد")
        return errors, warnings
    seen: set[str] = set()
    for rec in records:
        validate_record(rec, errors, warnings)
        rid = rec.get("id") if isinstance(rec, dict) else None
        if rid in seen:
            errors.append(f"شناسهٔ تکراری: {rid}")
        seen.add(rid)
    return errors, warnings


def validate_inventory(inventory: dict, catalog_ids: set[str]) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    warnings: list[str] = []
    find_secret_fields(inventory, "inventory", errors)
    items = inventory.get("items")
    if not isinstance(items, list):
        return ["items در موجودی شخصی باید فهرست باشد"], warnings
    for item in items:
        rid = item.get("record_id", "<بدون شناسه>")
        where = f"موجودی {rid}"
        if set(item) - {"record_id", "activated", "activated_on", "expiry_or_reset", "alert_days_before"}:
            errors.append(f"{where}: فیلد ناشناخته: {sorted(set(item) - {'record_id', 'activated', 'activated_on', 'expiry_or_reset', 'alert_days_before'})}")
        if rid not in catalog_ids:
            errors.append(f"{where}: این شناسه در کاتالوگ نیست")
        if not isinstance(item.get("activated"), bool):
            errors.append(f"{where}: activated باید true/false باشد")
        for field in ("activated_on", "expiry_or_reset"):
            if item.get(field) is not None and not valid_date(item[field]):
                errors.append(f"{where}: {field} تاریخ معتبر نیست")
        alert = item.get("alert_days_before")
        if not isinstance(alert, int) or not 0 <= alert <= 90:
            errors.append(f"{where}: alert_days_before باید عدد صحیح ۰ تا ۹۰ باشد")
        if item.get("activated") and not item.get("expiry_or_reset"):
            warnings.append(f"{where}: فعال است ولی تاریخ انقضا/ریست ندارد — هشدار سوختن اعتبار ممکن نیست")
    return errors, warnings


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print(__doc__)
        return 2
    catalog = json.loads(Path(argv[1]).read_text(encoding="utf-8"))
    errors, warnings = validate_catalog(catalog)
    if len(argv) > 2:
        inventory = json.loads(Path(argv[2]).read_text(encoding="utf-8"))
        ids = {r.get("id") for r in catalog.get("records", []) if isinstance(r, dict)}
        inv_errors, inv_warnings = validate_inventory(inventory, ids)
        errors += inv_errors
        warnings += inv_warnings
    for warning in warnings:
        print(f"هشدار: {warning}")
    for error in errors:
        print(f"خطا: {error}")
    n = len(catalog.get("records", []))
    if errors:
        print(f"نتیجه: {n} رکورد، {len(errors)} خطا، {len(warnings)} هشدار — منتشر نمی‌شود")
        return 1
    print(f"نتیجه: {n} رکورد، بدون خطا، {len(warnings)} هشدار — معتبر است")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
