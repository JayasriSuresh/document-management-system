import React from 'react';

export function formatStorageBytes(bytes) {
  const b = Number(bytes || 0);
  if (b < 1024) return `${b} B`;
  if (b < 1024 * 1024) return `${(b / 1024).toFixed(1)} KB`;
  if (b < 1024 * 1024 * 1024) return `${(b / (1024 * 1024)).toFixed(2)} MB`;
  return `${(b / (1024 * 1024 * 1024)).toFixed(2)} GB`;
}

const CATEGORY_LABELS = {
  uploaded_document: 'Documents',
  thumbnail: 'Thumbnails',
  supplier_copy_pdf: 'Supplier Copies',
  sales_invoice_pdf: 'Sales Invoices',
  signature_image: 'Signatures',
  company_logo: 'Company Logo',
  onboarding_document: 'Onboarding',
  ocr_artifact: 'OCR Outputs',
};

export default function StorageQuotaBar({
  summary,
  pendingBytes = 0,
  compact = false,
  showBreakdown = false,
  actionSlot = null,
}) {
  if (!summary) return null;

  const limit = Number(summary.limit_bytes || 0);
  const used = Number(summary.used_bytes || 0);
  const reserved = Number(summary.reserved_bytes || 0);
  const effectiveUsed = used + reserved;
  const remaining = Math.max(0, limit - effectiveUsed);
  const projected = effectiveUsed + Number(pendingBytes || 0);
  const isOverQuota = Boolean(summary.is_over_quota) || (limit > 0 && projected > limit);
  const isWarning = isOverQuota || Boolean(summary.is_warning);

  const usedPct = limit > 0 ? Math.min(100, (effectiveUsed / limit) * 100) : 100;
  const projectedPct = limit > 0 ? Math.min(100, (projected / limit) * 100) : 100;

  const barColor = isOverQuota ? '#dc2626' : isWarning ? '#f59e0b' : '#10b981';
  const bgTint = isOverQuota ? '#fef2f2' : isWarning ? '#fffbeb' : '#f8fafc';
  const borderColor = isOverQuota ? '#fecaca' : isWarning ? '#fde68a' : '#e2e8f0';

  const breakdownEntries = Object.entries(summary.category_breakdown || {}).filter(
    ([, info]) => (info?.bytes || 0) > 0
  );

  return (
    <div
      className="storage-quota-card"
      style={{
        backgroundColor: bgTint,
        border: `1px solid ${borderColor}`,
        borderRadius: 10,
        padding: compact ? '10px 14px' : '14px 18px',
        marginBottom: compact ? 12 : 18,
      }}
    >
      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: 8 }}>
        <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
          <span style={{ fontSize: compact ? 12.5 : 13.5, fontWeight: 700, color: '#0f172a' }}>
            Company Storage Quota
          </span>
          {summary.is_over_quota ? (
            <span style={{ fontSize: 11, fontWeight: 700, padding: '2px 8px', borderRadius: 12, backgroundColor: '#fee2e2', color: '#991b1b' }}>
              Over Quota ({formatStorageBytes(summary.overage_bytes)} over limit)
            </span>
          ) : isWarning ? (
            <span style={{ fontSize: 11, fontWeight: 700, padding: '2px 8px', borderRadius: 12, backgroundColor: '#fef3c7', color: '#92400e' }}>
              Near Capacity ({summary.usage_pct}% used)
            </span>
          ) : (
            <span style={{ fontSize: 11, fontWeight: 600, padding: '2px 8px', borderRadius: 12, backgroundColor: '#dcfce7', color: '#166534' }}>
              {summary.usage_pct}% Used
            </span>
          )}
        </div>

        <div style={{ display: 'flex', alignItems: 'center', gap: 12 }}>
          <span style={{ fontSize: compact ? 12 : 13, fontWeight: 600, color: '#334155' }}>
            {formatStorageBytes(effectiveUsed)} / {formatStorageBytes(limit)}
            {reserved > 0 && (
              <span style={{ color: '#64748b', fontWeight: 400, marginLeft: 6 }}>
                ({formatStorageBytes(reserved)} reserved)
              </span>
            )}
          </span>
          {actionSlot}
        </div>
      </div>

      {/* Progress Bar */}
      <div
        style={{
          marginTop: 8,
          height: compact ? 6 : 8,
          width: '100%',
          backgroundColor: '#e2e8f0',
          borderRadius: 99,
          overflow: 'hidden',
          position: 'relative',
        }}
      >
        {pendingBytes > 0 && projectedPct > usedPct && (
          <div
            style={{
              position: 'absolute',
              left: 0,
              top: 0,
              height: '100%',
              width: `${projectedPct}%`,
              backgroundColor: projected > limit ? '#fca5a5' : '#93c5fd',
              transition: 'width 0.2s ease',
            }}
          />
        )}
        <div
          style={{
            position: 'relative',
            height: '100%',
            width: `${usedPct}%`,
            backgroundColor: barColor,
            transition: 'width 0.2s ease',
          }}
        />
      </div>

      <div style={{ display: 'flex', justifyContent: 'space-between', flexWrap: 'wrap', gap: 8, marginTop: 7, fontSize: 11.5, color: '#475569' }}>
        <span>
          Remaining capacity: <strong>{formatStorageBytes(remaining)}</strong>
          {summary.soft_deleted_bytes > 0 && (
            <span style={{ marginLeft: 10, color: '#64748b' }}>
              &middot; Includes <strong>{formatStorageBytes(summary.soft_deleted_bytes)}</strong> in Trash
            </span>
          )}
          {pendingBytes > 0 && (
            <span style={{ marginLeft: 10, color: projected > limit ? '#b91c1c' : '#1d4ed8', fontWeight: 600 }}>
              &middot; Selected upload: +{formatStorageBytes(pendingBytes)}
            </span>
          )}
        </span>
        {summary.trash_retention_days && (
          <span style={{ color: '#64748b' }}>
            Trash auto-purges after {summary.trash_retention_days} days
          </span>
        )}
      </div>

      {isOverQuota && (
        <div style={{ marginTop: 8, fontSize: 12, color: '#991b1b', fontWeight: 600 }}>
          {summary.is_over_quota
            ? 'New file uploads and generated files are blocked because your company is over its storage quota. Permanently delete eligible items in Trash or ask Platform Admin to increase your quota.'
            : `Selected files (${formatStorageBytes(pendingBytes)}) exceed remaining quota (${formatStorageBytes(remaining)}). Remove files or free space in Trash before uploading.`}
        </div>
      )}

      {showBreakdown && breakdownEntries.length > 0 && (
        <div className="storage-breakdown-grid" style={{ display: 'flex', flexWrap: 'wrap', gap: 6, marginTop: 10, paddingTop: 8, borderTop: `1px solid ${borderColor}` }}>
          {breakdownEntries.map(([cat, info]) => (
            <span
              key={cat}
              className="storage-breakdown-chip"
              style={{
                fontSize: 11,
                padding: '2px 8px',
                borderRadius: 6,
                backgroundColor: '#ffffff',
                border: '1px solid #e2e8f0',
                color: '#334155',
              }}
            >
              <span className="storage-breakdown-label">{CATEGORY_LABELS[cat] || cat}: </span>
              <span className="storage-breakdown-val"><strong>{formatStorageBytes(info.bytes)}</strong> ({info.count})</span>
            </span>
          ))}
        </div>
      )}
    </div>
  );
}
