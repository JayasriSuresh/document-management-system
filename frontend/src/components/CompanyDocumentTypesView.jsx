import { useState, useEffect, useCallback } from 'react';
import { api } from '../api';

export default function CompanyDocumentTypesView({ showToast }) {
  const [types, setTypes] = useState([]);
  const [templateOptions, setTemplateOptions] = useState([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [searchQuery, setSearchQuery] = useState('');
  const [statusFilter, setStatusFilter] = useState('all');

  // Create / Edit modal state
  const [modalOpen, setModalOpen] = useState(false);
  const [editingType, setEditingType] = useState(null);
  const [form, setForm] = useState({
    name: '',
    description: '',
    supports_invoice_subtype: false,
    extraction_template_type: '',
    sort_order: 100,
  });
  const [saving, setSaving] = useState(false);
  const [formError, setFormError] = useState('');

  const loadData = useCallback(async () => {
    setLoading(true);
    setError('');
    try {
      const [typesRes, templatesRes] = await Promise.all([
        api.getCompanyDocumentTypes('all'),
        api.getTemplates().catch(() => []),
      ]);
      setTypes(Array.isArray(typesRes) ? typesRes : []);
      const distinctTplTypes = Array.from(
        new Set(
          ['gst_invoice', ...(Array.isArray(templatesRes) ? templatesRes.map((t) => t.document_type) : [])].filter(Boolean)
        )
      );
      setTemplateOptions(distinctTplTypes);
    } catch (err) {
      setError(err.message || 'Failed to load company document types.');
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    loadData();
  }, [loadData]);

  const openCreateModal = () => {
    setEditingType(null);
    setForm({
      name: '',
      description: '',
      supports_invoice_subtype: false,
      extraction_template_type: '',
      sort_order: 100,
    });
    setFormError('');
    setModalOpen(true);
  };

  const openEditModal = (t) => {
    setEditingType(t);
    setForm({
      name: t.name || '',
      description: t.description || '',
      supports_invoice_subtype: Boolean(t.supports_invoice_subtype),
      extraction_template_type: t.extraction_template_type || '',
      sort_order: t.sort_order ?? 100,
    });
    setFormError('');
    setModalOpen(true);
  };

  const handleSave = async (e) => {
    e.preventDefault();
    if (!form.name.trim()) {
      setFormError('Document type name is required.');
      return;
    }
    setSaving(true);
    setFormError('');
    try {
      const payload = {
        name: form.name.trim(),
        description: form.description.trim() || null,
        supports_invoice_subtype: Boolean(form.supports_invoice_subtype),
        extraction_template_type: form.extraction_template_type || null,
        sort_order: Number(form.sort_order) || 100,
      };
      if (editingType) {
        await api.updateCompanyDocumentType(editingType.id, payload);
        showToast?.(`Updated document type '${payload.name}'.`, 'success');
      } else {
        await api.createCompanyDocumentType(payload);
        showToast?.(`Created document type '${payload.name}'.`, 'success');
      }
      setModalOpen(false);
      await loadData();
    } catch (err) {
      setFormError(err.message || 'Failed to save document type.');
    } finally {
      setSaving(false);
    }
  };

  const handleToggle = async (t) => {
    try {
      await api.toggleCompanyDocumentType(t.id, !t.is_active);
      showToast?.(
        `${t.name} is now ${!t.is_active ? 'active' : 'inactive'}.`,
        'success'
      );
      await loadData();
    } catch (err) {
      showToast?.(err.message || 'Failed to toggle document type.', 'error');
    }
  };

  const handleDelete = async (t) => {
    try {
      await api.deleteCompanyDocumentType(t.id);
      showToast?.(`Deleted '${t.name}'.`, 'success');
      await loadData();
    } catch (err) {
      showToast?.(err.message || 'Cannot delete document type.', 'error');
    }
  };

  const primaryTypes = types.filter((t) => !t.is_system_fallback);
  const fallbackTypes = types.filter((t) => t.is_system_fallback);

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: '20px' }}>
      <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', flexWrap: 'wrap', gap: '12px' }}>
        <div>
          <h2 style={{ fontSize: '20px', fontWeight: 700, margin: 0, color: '#0f172a' }}>
            Document Types Configuration
          </h2>
        </div>

        <button
          type="button"
          onClick={openCreateModal}
          style={{
            display: 'inline-flex',
            alignItems: 'center',
            gap: '8px',
            backgroundColor: '#ef233c',
            color: '#ffffff',
            padding: '9px 18px',
            borderRadius: '8px',
            border: 'none',
            fontWeight: 600,
            fontSize: '13px',
            cursor: 'pointer',
            boxShadow: '0 2px 8px rgba(239, 35, 60, 0.25)',
          }}
        >
          + Add Document Type
        </button>
      </div>

      {error && (
        <div style={{ padding: '12px 16px', backgroundColor: '#fef2f2', border: '1px solid #fecaca', borderRadius: '8px', color: '#991b1b', fontSize: '13px' }}>
          {error}
        </div>
      )}

      <div style={{ backgroundColor: '#ffffff', borderRadius: '12px', border: '1px solid #e2e8f0', overflow: 'hidden', boxShadow: '0 1px 3px rgba(15, 23, 42, 0.05)' }}>
        <div style={{ padding: '0.85rem 1rem', backgroundColor: '#f8fafc', borderBottom: '1px solid #e2e8f0', display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: '0.65rem' }}>
          <input
            type="search"
            value={searchQuery}
            onChange={(e) => setSearchQuery(e.target.value)}
            placeholder="Search document types..."
            style={{ padding: '0.5rem 0.85rem', border: '1px solid #cbd5e1', borderRadius: '8px', backgroundColor: '#ffffff', fontSize: '13px', flex: '1 1 220px', minWidth: 0, width: '100%', maxWidth: '340px', boxSizing: 'border-box' }}
          />
          <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: '0.75rem', flex: '1 1 180px' }}>
            <select
              value={statusFilter}
              onChange={(e) => setStatusFilter(e.target.value)}
              style={{ padding: '0.5rem 0.75rem', border: '1px solid #cbd5e1', borderRadius: '8px', backgroundColor: '#ffffff', fontSize: '13px', flex: '1 1 auto', maxWidth: '200px', minWidth: 0 }}
            >
              <option value="all">All Statuses</option>
              <option value="active">Active Only</option>
              <option value="inactive">Inactive Only</option>
            </select>
            <span style={{ fontSize: '12px', fontWeight: 600, color: '#64748b', whiteSpace: 'nowrap', flexShrink: 0 }}>
              {primaryTypes.length} {primaryTypes.length === 1 ? 'type' : 'types'}
            </span>
          </div>
        </div>

        {loading ? (
          <div style={{ padding: '40px', textAlign: 'center', color: '#64748b', fontSize: '13px' }}>
            Loading document types...
          </div>
        ) : (
          <div style={{ overflowX: 'auto', WebkitOverflowScrolling: 'touch' }}>
            <table style={{ width: '100%', minWidth: '760px', borderCollapse: 'collapse', fontSize: '13px', textAlign: 'left' }}>
              <thead>
                <tr style={{ backgroundColor: '#f8fafc', borderBottom: '1px solid #e2e8f0', color: '#64748b', fontSize: '11px', textTransform: 'uppercase', letterSpacing: '0.4px', whiteSpace: 'nowrap' }}>
                  <th style={{ padding: '11px 20px' }}>Document Type</th>
                  <th style={{ padding: '11px 16px' }}>Processing &amp; Rules</th>
                  <th style={{ padding: '11px 16px', textAlign: 'right' }}>Documents</th>
                  <th style={{ padding: '11px 16px' }}>Status</th>
                  <th style={{ padding: '11px 20px', textAlign: 'right' }}>Actions</th>
                </tr>
              </thead>
              <tbody>
                {primaryTypes
                  .filter((t) => {
                    if (statusFilter === 'active' && !t.is_active) return false;
                    if (statusFilter === 'inactive' && t.is_active) return false;
                    if (searchQuery.trim()) {
                      const q = searchQuery.trim().toLowerCase();
                      return (
                        (t.name || '').toLowerCase().includes(q) ||
                        (t.description || '').toLowerCase().includes(q) ||
                        (t.code || '').toLowerCase().includes(q)
                      );
                    }
                    return true;
                  })
                  .map((t) => (
                    <tr key={t.id} style={{ borderBottom: '1px solid #f1f5f9' }}>
                      <td style={{ padding: '14px 16px', minWidth: '240px' }}>
                        <div style={{ fontWeight: 700, color: '#0f172a', fontSize: '13.5px' }}>{t.name}</div>
                        {t.description && (
                          <div style={{ fontSize: '12px', color: '#64748b', marginTop: '3px', maxWidth: '400px', lineHeight: 1.45, textAlign: 'left' }}>{t.description}</div>
                        )}
                      </td>
                      <td style={{ padding: '14px 16px', whiteSpace: 'nowrap' }}>
                        <div style={{ display: 'flex', flexDirection: 'column', gap: '5px', alignItems: 'flex-start' }}>
                          {t.supports_invoice_subtype && (
                            <span style={{ display: 'inline-block', whiteSpace: 'nowrap', padding: '2px 8px', borderRadius: '999px', fontSize: '11px', fontWeight: 600, backgroundColor: '#fef2f2', color: '#b91c1c', border: '1px solid #fecaca' }}>
                              GST Invoice Rules
                            </span>
                          )}
                          <span style={{
                            display: 'inline-block',
                            whiteSpace: 'nowrap',
                            padding: '2px 8px',
                            borderRadius: '999px',
                            fontSize: '11px',
                            fontWeight: 600,
                            backgroundColor: t.extraction_template_type ? '#eff6ff' : '#f1f5f9',
                            color: t.extraction_template_type ? '#1d4ed8' : '#475569',
                            border: `1px solid ${t.extraction_template_type ? '#bfdbfe' : '#e2e8f0'}`,
                          }}>
                            {t.extraction_template_type ? `Template: ${t.extraction_template_type}` : 'Standard OCR'}
                          </span>
                        </div>
                      </td>
                      <td style={{ padding: '14px 16px', textAlign: 'right', fontWeight: 700, color: '#0f172a' }}>
                        {t.document_count ?? 0}
                      </td>
                      <td style={{ padding: '14px 16px', whiteSpace: 'nowrap' }}>
                        <span style={{
                          display: 'inline-block',
                          whiteSpace: 'nowrap',
                          padding: '3px 9px',
                          borderRadius: '999px',
                          fontSize: '11.5px',
                          fontWeight: 700,
                          backgroundColor: t.is_active ? '#dcfce7' : '#f1f5f9',
                          color: t.is_active ? '#166534' : '#64748b',
                        }}>
                          {t.is_active ? 'Active' : 'Inactive'}
                        </span>
                      </td>
                      <td style={{ padding: '14px 20px', textAlign: 'right' }}>
                        <div style={{ display: 'inline-flex', gap: '6px' }}>
                          <button
                            type="button"
                            onClick={() => openEditModal(t)}
                            style={{ padding: '5px 11px', borderRadius: '6px', border: '1px solid #cbd5e1', backgroundColor: '#ffffff', color: '#334155', fontSize: '12px', fontWeight: 600, cursor: 'pointer' }}
                          >
                            Edit
                          </button>
                          <button
                            type="button"
                            onClick={() => handleToggle(t)}
                            style={{
                              padding: '5px 11px',
                              borderRadius: '6px',
                              border: t.is_active ? '1px solid #fecaca' : '1px solid #bbf7d0',
                              backgroundColor: t.is_active ? '#fef2f2' : '#f0fdf4',
                              color: t.is_active ? '#b91c1c' : '#166534',
                              fontSize: '12px',
                              fontWeight: 600,
                              cursor: 'pointer',
                            }}
                          >
                            {t.is_active ? 'Deactivate' : 'Activate'}
                          </button>
                          {(t.document_count ?? 0) === 0 && (
                            <button
                              type="button"
                              onClick={() => handleDelete(t)}
                              style={{ padding: '5px 11px', borderRadius: '6px', border: '1px solid #e2e8f0', backgroundColor: '#ffffff', color: '#991b1b', fontSize: '12px', fontWeight: 600, cursor: 'pointer' }}
                            >
                              Delete
                            </button>
                          )}
                        </div>
                      </td>
                    </tr>
                  ))}
              </tbody>
            </table>
          </div>
        )}
      </div>

      {/* Legacy Compatibility Fallback Section */}
      {fallbackTypes.length > 0 && (
        <div className="storage-card-body" style={{ backgroundColor: '#f8fafc', borderRadius: '12px', border: '1px solid #e2e8f0', padding: '14px 18px', display: 'flex', flexDirection: 'column', gap: '10px' }}>
          <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', flexWrap: 'wrap', gap: '6px' }}>
            <span style={{ fontSize: '13px', fontWeight: 700, color: '#0f172a' }}>
              Legacy Compatibility Type
            </span>
            <span style={{ fontSize: '10.5px', fontWeight: 600, padding: '2px 8px', borderRadius: '999px', backgroundColor: '#e2e8f0', color: '#475569', whiteSpace: 'nowrap' }}>
              Hidden in Upload Dropdown
            </span>
          </div>
          {fallbackTypes.map((t) => (
            <div key={t.id} style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', flexWrap: 'wrap', gap: '10px', backgroundColor: '#ffffff', padding: '12px 14px', borderRadius: '8px', border: '1px solid #e2e8f0' }}>
              <div style={{ minWidth: 0, flex: '1 1 200px' }}>
                <div style={{ fontWeight: 700, color: '#0f172a', fontSize: '13.5px' }}>{t.name}</div>
                <div style={{ fontSize: '11.5px', color: '#64748b', marginTop: '3px', overflowWrap: 'anywhere' }}>
                  <code>{t.code}</code> &middot; <strong>{t.document_count ?? 0}</strong> docs &middot; Neutral OCR
                </div>
              </div>
              <div style={{ display: 'flex', gap: '8px', width: '100%', maxWidth: '240px' }}>
                <button
                  type="button"
                  onClick={() => openEditModal(t)}
                  style={{ padding: '5px 12px', borderRadius: '6px', border: '1px solid #cbd5e1', backgroundColor: '#ffffff', color: '#334155', fontSize: '12px', fontWeight: 600, cursor: 'pointer' }}
                >
                  Rename
                </button>
                <button
                  type="button"
                  onClick={() => handleToggle(t)}
                  style={{
                    padding: '5px 12px',
                    borderRadius: '6px',
                    border: '1px solid #cbd5e1',
                    backgroundColor: '#ffffff',
                    color: '#475569',
                    fontSize: '12px',
                    fontWeight: 600,
                    cursor: 'pointer',
                  }}
                >
                  {t.is_active ? 'Hide in Filters' : 'Show in Filters'}
                </button>
              </div>
            </div>
          ))}
        </div>
      )}

      {/* Create / Edit Modal */}
      {modalOpen && (
        <div style={{ position: 'fixed', inset: 0, backgroundColor: 'rgba(15, 23, 42, 0.6)', backdropFilter: 'blur(3px)', display: 'flex', alignItems: 'center', justifyContent: 'center', zIndex: 1000, padding: '16px' }}>
          <div style={{ backgroundColor: '#ffffff', borderRadius: '12px', maxWidth: '500px', width: '100%', padding: '24px', boxShadow: '0 20px 25px -5px rgba(0,0,0,0.2)' }}>
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', borderBottom: '1px solid #e2e8f0', paddingBottom: '12px', marginBottom: '16px' }}>
              <h3 style={{ margin: 0, fontSize: '17px', fontWeight: 700, color: '#0f172a' }}>
                {editingType ? `Edit Document Type (${editingType.code})` : 'Create Document Type'}
              </h3>
              <button type="button" onClick={() => setModalOpen(false)} style={{ background: 'none', border: 'none', fontSize: '20px', cursor: 'pointer', color: '#94a3b8' }}>&times;</button>
            </div>

            {formError && (
              <div style={{ backgroundColor: '#fef2f2', border: '1px solid #fecaca', padding: '10px 12px', borderRadius: '6px', color: '#991b1b', fontSize: '12.5px', marginBottom: '14px' }}>
                {formError}
              </div>
            )}

            <form onSubmit={handleSave} style={{ display: 'flex', flexDirection: 'column', gap: '14px' }}>
              <div>
                <label style={{ display: 'block', fontSize: '12px', fontWeight: 600, color: '#334155', marginBottom: '4px' }}>
                  Display Name *
                </label>
                <input
                  type="text"
                  required
                  maxLength={100}
                  value={form.name}
                  onChange={(e) => setForm({ ...form, name: e.target.value })}
                  placeholder="e.g. Purchase Invoice"
                  style={{ width: '100%', padding: '8px 12px', borderRadius: '6px', border: '1px solid #cbd5e1', fontSize: '13px', boxSizing: 'border-box' }}
                />
              </div>

              <div>
                <label style={{ display: 'block', fontSize: '12px', fontWeight: 600, color: '#334155', marginBottom: '4px' }}>
                  Description
                </label>
                <textarea
                  rows={2}
                  maxLength={1000}
                  value={form.description}
                  onChange={(e) => setForm({ ...form, description: e.target.value })}
                  placeholder="Describe when staff should select this document type..."
                  style={{ width: '100%', padding: '8px 12px', borderRadius: '6px', border: '1px solid #cbd5e1', fontSize: '13px', boxSizing: 'border-box', resize: 'vertical' }}
                />
              </div>

              {!editingType?.is_system_fallback && (
                <>
                  <label style={{ display: 'flex', alignItems: 'flex-start', gap: '8px', cursor: 'pointer', padding: '10px 12px', backgroundColor: '#f8fafc', borderRadius: '8px', border: '1px solid #e2e8f0' }}>
                    <input
                      type="checkbox"
                      checked={form.supports_invoice_subtype}
                      onChange={(e) => setForm({ ...form, supports_invoice_subtype: e.target.checked })}
                      style={{ marginTop: '3px' }}
                    />
                    <div>
                      <div style={{ fontSize: '13px', fontWeight: 600, color: '#0f172a' }}>Supports GST / Invoice Subtype</div>
                      <div style={{ fontSize: '11.5px', color: '#64748b' }}>
                        Enable for invoice classifications (e.g. Purchase Invoice, Sales Invoice) so uploaders can choose Tax Invoice, Credit Note, etc. Leave unchecked for non-invoice docs like Expenses or Leave Letters.
                      </div>
                    </div>
                  </label>

                  <div style={{ display: 'grid', gridTemplateColumns: '1fr 120px', gap: '12px' }}>
                    <div>
                      <label style={{ display: 'block', fontSize: '12px', fontWeight: 600, color: '#334155', marginBottom: '4px' }}>
                        OCR / Extraction Template
                      </label>
                      <select
                        value={form.extraction_template_type}
                        onChange={(e) => setForm({ ...form, extraction_template_type: e.target.value })}
                        style={{ width: '100%', padding: '8px 10px', borderRadius: '6px', border: '1px solid #cbd5e1', fontSize: '13px', backgroundColor: '#ffffff' }}
                      >
                        <option value="">Neutral OCR (No Forced Schema)</option>
                        {templateOptions.map((tpl) => (
                          <option key={tpl} value={tpl}>{tpl}</option>
                        ))}
                      </select>
                    </div>
                    <div>
                      <label style={{ display: 'block', fontSize: '12px', fontWeight: 600, color: '#334155', marginBottom: '4px' }}>
                        Sort Order
                      </label>
                      <input
                        type="number"
                        min={0}
                        max={10000}
                        value={form.sort_order}
                        onChange={(e) => setForm({ ...form, sort_order: e.target.value })}
                        style={{ width: '100%', padding: '8px 10px', borderRadius: '6px', border: '1px solid #cbd5e1', fontSize: '13px', boxSizing: 'border-box' }}
                      />
                    </div>
                  </div>
                </>
              )}

              <div style={{ display: 'flex', justifyContent: 'flex-end', gap: '10px', marginTop: '6px' }}>
                <button
                  type="button"
                  onClick={() => setModalOpen(false)}
                  style={{ padding: '8px 16px', borderRadius: '6px', border: '1px solid #cbd5e1', backgroundColor: '#ffffff', color: '#475569', fontSize: '13px', fontWeight: 600, cursor: 'pointer' }}
                >
                  Cancel
                </button>
                <button
                  type="submit"
                  disabled={saving}
                  style={{ padding: '8px 18px', borderRadius: '6px', border: 'none', backgroundColor: '#ef233c', color: '#ffffff', fontSize: '13px', fontWeight: 600, cursor: saving ? 'not-allowed' : 'pointer' }}
                >
                  {saving ? 'Saving...' : 'Save Document Type'}
                </button>
              </div>
            </form>
          </div>
        </div>
      )}
    </div>
  );
}
