"""Secret-free Korean Telegram summary for verified audit exports."""

from money_pipe.audit.export import AuditExport, AuditExportError


def render_audit_summary(export: AuditExport) -> str:
    """Render only period, count, integrity state, and content hash."""
    if not isinstance(export, AuditExport) or export.integrity_verified is not True:
        raise AuditExportError("verified_audit_export_required")
    return (
        "감사 내보내기 검증 완료"
        f" | 기간 {export.start.isoformat()} ~ {export.end.isoformat()}"
        f" | 사건 {len(export.events)}건"
        f" | 무결성 {export.export_hash}"
    )
