"""تست‌های اعتبارسنج — هر تصمیم مرور طراحی یک تست دارد. اجرا: python -m pytest tests/ یا python tests/test_validate.py"""
import copy
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
from validate import validate_catalog, validate_inventory  # noqa: E402

BASE = {
    "id": "groq", "name": "Groq", "official_url": "https://console.groq.com/docs/models",
    "category": "api_provider", "models": [],
    "quota": {"type": "unknown", "amount_text": None, "reset_or_expiry": None},
    "activation_conditions": ["unknown"], "access_label": "unknown",
    "api_transferable": None, "data_privacy": "unknown",
    "activation_url": "https://console.groq.com/keys",
    "evidence": {"level": "unverified", "last_verified": None,
                 "source_urls": ["https://console.groq.com/docs/rate-limits"]},
    "lifecycle": "candidate", "publish_section": "unverified",
    "warning": "تأیید نشده", "notes": None,
}


def catalog(rec):
    return {"schema_version": 1, "generated_at": "2026-12-28T00:00:00Z", "records": [rec]}


def test_unverified_with_warning_is_valid():
    errors, _ = validate_catalog(catalog(copy.deepcopy(BASE)))
    assert errors == [], errors


def test_unverified_without_warning_fails():
    rec = copy.deepcopy(BASE); rec["warning"] = None
    errors, _ = validate_catalog(catalog(rec))
    assert any("هشدار" in e for e in errors)


def test_unverified_in_documented_section_fails():
    rec = copy.deepcopy(BASE); rec["publish_section"] = "documented"
    errors, _ = validate_catalog(catalog(rec))
    assert errors


def test_documented_needs_date_and_source():
    rec = copy.deepcopy(BASE)
    rec["evidence"]["level"] = "official_docs"; rec["publish_section"] = "documented"
    errors, _ = validate_catalog(catalog(rec))
    assert any("تاریخ" in e for e in errors)
    rec["evidence"]["last_verified"] = "2026-12-27"
    errors, _ = validate_catalog(catalog(rec))
    assert errors == [], errors


def test_activation_link_off_domain_fails():
    rec = copy.deepcopy(BASE); rec["activation_url"] = "https://groq-free-keys.example.com/signup"
    errors, _ = validate_catalog(catalog(rec))
    assert any("دامنه" in e for e in errors)


def test_secret_field_fails():
    rec = copy.deepcopy(BASE); rec["notes"] = "x"
    cat = catalog(rec); cat["records"][0]["api_key"] = "should-not-be-here"
    errors, _ = validate_catalog(cat)
    assert any("راز" in e for e in errors)


def test_access_label_is_not_a_filter():
    for label in ("direct", "vpn", "unknown"):
        rec = copy.deepcopy(BASE); rec["access_label"] = label
        errors, _ = validate_catalog(catalog(rec))
        assert errors == [], (label, errors)


def test_duplicate_id_fails():
    cat = catalog(copy.deepcopy(BASE)); cat["records"].append(copy.deepcopy(BASE))
    errors, _ = validate_catalog(cat)
    assert any("تکراری" in e for e in errors)


def test_inventory_must_reference_catalog_and_hold_no_key():
    inv = {"items": [{"record_id": "groq", "activated": True,
                      "activated_on": "2026-12-27", "expiry_or_reset": "2027-01-27",
                      "alert_days_before": 3}]}
    errors, _ = validate_inventory(inv, {"groq"})
    assert errors == [], errors
    inv["items"][0]["record_id"] = "nope"
    errors, _ = validate_inventory(inv, {"groq"})
    assert errors


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_"):
            fn(); print(f"✓ {name}")
    print("همهٔ تست‌ها پاس شدند")
