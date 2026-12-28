#!/usr/bin/env python3
"""Harvest pre-checks: what a machine can tell the person who reviews a harvest.

A harvest always goes to a person (``HUMAN_REVIEW_ACTIONS`` in ``main.py``), so nothing here can
approve one. Each check leaves one finding, also when it is satisfied: the reviewer sees what was
checked and what was not, and what is unknown is said as unknown.

The pre-harvest interval is judged by its owner, the platform, from the sprays recorded on the
field. Its answer (``HarvestPhiCheck.to_dict()``) is expected as
``farm_context["harvest_phi_check"]``; the interval is not calculated a second time here.
"""

from datetime import date
from typing import Any

PHI_CHECK = "harvest_phi_check"


def _day(value: Any) -> date | None:
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value.strip())
    except ValueError:
        return None


def _finding(severity: str, rule: str, message: str, message_ar: str) -> dict:
    return {"severity": severity, "rule": rule, "message": message, "message_ar": message_ar}


class HarvestSafetyTier:
    async def validate(self, action_data: dict, farm_context: dict) -> dict:
        harvest_day = _day(action_data.get("harvest_date"))
        findings, suggestions = [], []
        if harvest_day is None:
            findings.append(
                _finding(
                    "MEDIUM",
                    "harvest_date_missing",
                    "No readable harvest date: nothing can be checked against a day",
                    "تاريخ الحصاد غائب أو غير مقروء، فلا يمكن فحص شيء على يوم بعينه",
                )
            )
        findings.append(self._pre_harvest_interval(harvest_day, farm_context.get(PHI_CHECK)))
        if findings[-1]["rule"] == "phi_not_elapsed":
            safe = _day(farm_context[PHI_CHECK].get("earliest_safe_date"))
            # Never an earlier day than the one asked for: the refusal may be of another day.
            if safe and harvest_day and safe > harvest_day:
                suggestions.append(
                    {
                        "field": "harvest_date",
                        "value": safe.isoformat(),
                        "text": "Harvest once the pre-harvest interval has passed",
                        "text_ar": "أجّل الحصاد إلى ما بعد انقضاء فترة الأمان",
                    }
                )
        return {
            "tier": "harvest",
            "passed": not any(f["severity"] == "HIGH" for f in findings),
            "findings": findings,
            "suggestions": suggestions,
        }

    @staticmethod
    def _pre_harvest_interval(harvest_day: date | None, check: Any) -> dict:
        check = check if isinstance(check, dict) else {}
        allowed, safe = check.get("allowed"), _day(check.get("earliest_safe_date"))
        about_this_day = harvest_day is not None and _day(check.get("harvest_date")) == harvest_day
        # A refusal stands whichever day it was given for: the reviewer must see it, and that day.
        if allowed is False or (safe and harvest_day and harvest_day < safe):
            asked = _day(check.get("harvest_date"))
            until = f" قبل {safe.isoformat()}" if safe else ""
            if asked and not about_this_day:
                until += f" (الفحص المرفق ليوم {asked.isoformat()})"
            return _finding(
                "HIGH",
                "phi_not_elapsed",
                "The pre-harvest interval of a recorded spray has not passed"
                + (f" before {safe.isoformat()}" if safe else "")
                + (
                    f" (attached check: {asked.isoformat()})"
                    if asked and not about_this_day
                    else ""
                ),
                f"لم تمضِ فترة الأمان (PHI) لرشّة مسجَّلة على الحقل{until}",
            )
        limits = check.get("limitations")
        # A refusal that somebody overrode, or an answer that contradicts itself, proves nothing.
        clean = all(
            check.get(k) is None for k in ("blocking_spray", "earliest_safe_date", "override")
        )
        if allowed is not True or not about_this_day or limits != [] or not clean:
            return _finding(
                "MEDIUM",
                "phi_not_proven",
                "It is not proven that the pre-harvest interval has passed",
                "لم يثبت انقضاء فترة الأمان (PHI): لا فحص لهذا اليوم، أو رشّة بلا فترة أمان "
                "مسجَّلة. راجع سجلّ الرشّ قبل الموافقة",
            )
        return _finding(
            "PASS",
            "phi_elapsed",
            "The attached platform check: no recorded interval is still running on this day. "
            "It does not name an older spray whose interval was not recorded",
            "بحسب فحص المنصّة المرفق: لا فترة أمان (PHI) مسجَّلة ما زالت سارية في هذا اليوم. "
            "ولا يذكر الفحص رشّةً أقدم لم تُسجَّل فترتها",
        )
