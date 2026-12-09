import { useState, useEffect, useCallback } from 'react';
import { api } from '../api';

export default function MasterAdminDocumentTypesView({ showToast }) {
  const [templates, setTemplates] = useState([]);
  const [loading, setLoading] = useState(true);
  const [modalOpen, setModalOpen] = useState(false);
  const [editing, setEditing] = useState(null);
  const [form, setForm] = useState({
    name: '',
    description: '',
    supports_invoice_subtype: false,
    extraction_template_type: '',
    is_default_for_new_companies: true,
    sort_order: 100,
  });
  const [saving, setSaving] = useState(false);
  const [formError, setFormError] = useState('');

  const loadTemplates = useCallback(async () => {
    setLoading(true);
    try {
      const res = await api.getGlobalDocumentTypeTemplates();
      setTemplates(Array.isArray(res) ? res : []);
    } catch (err) {
      showToast?.(err.message || 'Failed to load global document type templates.', 'error');
    } finally {
      setLoading(false);
    }
  }, [showToast]);

  useEffect(() => {
    loadTemplates();
  }, [loadTemplates]);

  const openCreate = () => {
    setEditing(null);
    setForm({
      name: '',
      description: '',
      supports_invoice_subtype: false,
      extraction_template_type: '',
      is_default_for_new_companies: true,
      sort_order: 100,
    });
    setFormError('');
    setModalOpen(true);
  };

  const openEdit = (tpl) => {
    setEditing(tpl);
    setForm({
      name: tpl.name || '',
      description: tpl.description || '',
      supports_invoice_subtype: Boolean(tpl.supports_invoice_subtype),
      extraction_template_type: tpl.extraction_template_type || '',
      is_default_for_new_companies: Boolean(tpl.is_default_for_new_companies),
      sort_order: tpl.sort_order ?? 100,
    });
    setFormError('');
    setModalOpen(true);
  };

  const handleSave = async (e) => {
    e.preventDefault();
    if (!form.name.trim()) {
      setFormError('Template name is required.');
      return;
    }
    setSaving(true);
    setFormError('');
    try {
      const payload = {
        name: form.name.trim(),
        description: form.description.trim() || null,
        supports_invoice_subtype: Boolean(form.supports_invoice_subtype),
        extraction_template_type: form.extraction_template_type.trim() || null,
        is_default_for_new_companies: Boolean(form.is_default_for_new_companies),
        sort_order: Number(form.sort_order) || 100,
      };
      if (editing) {
        await api.updateGlobalDocumentTypeTemplate(editing.id, payload);
        showToast?.(`Global template '${payload.name}' updated for future companies.`);
      } else {
        await api.createGlobalDocumentTypeTemplate(payload);
        showToast?.(`Created global template '${payload.name}'.`);
      }
      setModalOpen(false);
      await loadTemplates();
    } catch (err) {
      setFormError(err.message || 'Failed to save global template.');
    } finally {
      setSaving(false);
    }
  };

  const handleToggle = async (tpl) => {
    try {
      await api.toggleGlobalDocumentTypeTemplate(tpl.id, !tpl.is_active);
      showToast?.(`Template '${tpl.name}' is now ${!tpl.is_active ? 'active' : 'inactive'}.`);
      await loadTemplates();
    } catch (err) {
      showToast?.(err.message || 'Failed to update template status.', 'error');
    }
  };

  return (
    <div style={{
      backgroundColor: '#ffffff',
      borderRadius: '12px',
      border: '1px solid #e2e8f0',
      padding: '20px',
      boxShadow: '0 1px 3px rgba(0,0,0,0.02)',
    }}>
      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: '12px', marginBottom: '12px' }}>
        <div>
          <h3 style={{ margin: '0 0 4px 0', fontSize: '16px', fontWeight: 700, color: '#0f172a' }}>
            Global Default Document Type Templates
          </h3>
          <p style={{ margin: 0, fontSize: '12.5px', color: '#64748b' }}>
            Starter document classifications automatically copied into newly onboarded companies. Changes here do not overwrite existing companies&apos; custom configurations.
          </p>
        </div>
        <button
          type="button"
          onClick={openCreate}
          style={{
            padding: '8px 14px',
            borderRadius: '8px',
            border: 'none',
            backgroundColor: '#ef233c',
            color: '#ffffff',
            fontSize: '12.5px',
            fontWeight: 600,
            cursor: 'pointer',
          }}
        >
          + Add Global Template
        </button>
      </div>

      {loading ? (
        <div style={{ padding: '24px', textAlign: 'center', color: '#64748b', fontSize: '13px' }}>Loading global templates...</div>
      ) : (
        <div style={{ overflowX: 'auto' }}>
          <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: '12.5px', textAlign: 'left' }}>
            <thead>
              <tr style={{ backgroundColor: '#f8fafc', borderBottom: '1px solid #e2e8f0', color: '#475569', fontSize: '11px', textTransform: 'uppercase' }}>
                <th style={{ padding: '10px 12px' }}>Template</th>
                <th style={{ padding: '10px 12px' }}>Code</th>
                <th style={{ padding: '10px 12px' }}>Invoice Subtype</th>
                <th style={{ padding: '10px 12px' }}>Extraction Template</th>
                <th style={{ padding: '10px 12px' }}>New Company Default</th>
                <th style={{ padding: '10px 12px' }}>Status</th>
                <th style={{ padding: '10px 12px', textAlign: 'right' }}>Actions</th>
              </tr>
            </thead>
            <tbody>
              {templates.map((tpl) => (
                <tr key={tpl.id} style={{ borderBottom: '1px solid #f1f5f9' }}>
                  <td style={{ padding: '10px 12px' }}>
                    <div style={{ fontWeight: 600, color: '#0f172a' }}>{tpl.name}</div>
                    {tpl.description && <div style={{ fontSize: '11.5px', color: '#64748b' }}>{tpl.description}</div>}
                  </td>
                  <td style={{ padding: '10px 12px', fontFamily: 'monospace' }}>{tpl.code}</td>
                  <td style={{ padding: '10px 12px' }}>{tpl.supports_invoice_subtype ? 'Applicable' : 'No'}</td>
                  <td style={{ padding: '10px 12px' }}>
                    {tpl.extraction_template_type ? <code>{tpl.extraction_template_type}</code> : <span style={{ color: '#64748b' }}>Neutral OCR</span>}
                  </td>
                  <td style={{ padding: '10px 12px' }}>{tpl.is_default_for_new_companies ? 'Yes' : 'Optional'}</td>
                  <td style={{ padding: '10px 12px' }}>
                    <span style={{
                      padding: '2px 8px',
                      borderRadius: '10px',
                      fontSize: '11px',
                      fontWeight: 700,
                      backgroundColor: tpl.is_active ? '#dcfce7' : '#f1f5f9',
                      color: tpl.is_active ? '#166534' : '#64748b',
                    }}>
                      {tpl.is_active ? 'Active' : 'Inactive'}
                    </span>
                  </td>
                  <td style={{ padding: '10px 12px', textAlign: 'right' }}>
                    <div style={{ display: 'inline-flex', gap: '6px' }}>
                      <button
                        type="button"
                        onClick={() => openEdit(tpl)}
                        style={{ padding: '4px 10px', borderRadius: '6px', border: '1px solid #cbd5e1', backgroundColor: '#ffffff', color: '#334155', fontSize: '11.5px', fontWeight: 600, cursor: 'pointer' }}
                      >
                        Edit
                      </button>
                      {!tpl.is_system_fallback && (
                        <button
                          type="button"
                          onClick={() => handleToggle(tpl)}
                          style={{ padding: '4px 10px', borderRadius: '6px', border: '1px solid #cbd5e1', backgroundColor: '#ffffff', color: tpl.is_active ? '#b91c1c' : '#166534', fontSize: '11.5px', fontWeight: 600, cursor: 'pointer' }}
                        >
                          {tpl.is_active ? 'Deactivate' : 'Activate'}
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

      {modalOpen && (
        <div style={{ position: 'fixed', inset: 0, backgroundColor: 'rgba(15, 23, 42, 0.6)', display: 'flex', alignItems: 'center', justifyContent: 'center', zIndex: 1000, padding: '16px' }}>
          <div style={{ backgroundColor: '#ffffff', borderRadius: '12px', maxWidth: '480px', width: '100%', padding: '22px' }}>
            <h4 style={{ margin: '0 0 12px 0', fontSize: '16px', fontWeight: 700, color: '#0f172a' }}>
              {editing ? `Edit Global Template (${editing.code})` : 'Add Global Default Template'}
            </h4>
            {formError && (
              <div style={{ padding: '8px 12px', borderRadius: '6px', backgroundColor: '#fef2f2', color: '#991b1b', fontSize: '12px', marginBottom: '12px' }}>
                {formError}
              </div>
            )}
            <form onSubmit={handleSave} style={{ display: 'flex', flexDirection: 'column', gap: '12px' }}>
              <div>
                <label style={{ display: 'block', fontSize: '12px', fontWeight: 600, marginBottom: '4px' }}>Name *</label>
                <input
                  type="text"
                  required
                  value={form.name}
                  onChange={(e) => setForm({ ...form, name: e.target.value })}
                  style={{ width: '100%', padding: '8px 10px', borderRadius: '6px', border: '1px solid #cbd5e1', boxSizing: 'border-box' }}
                />
              </div>
              <div>
                <label style={{ display: 'block', fontSize: '12px', fontWeight: 600, marginBottom: '4px' }}>Description</label>
                <textarea
                  rows={2}
                  value={form.description}
                  onChange={(e) => setForm({ ...form, description: e.target.value })}
                  style={{ width: '100%', padding: '8px 10px', borderRadius: '6px', border: '1px solid #cbd5e1', boxSizing: 'border-box' }}
                />
              </div>
              {!editing?.is_system_fallback && (
                <>
                  <label style={{ display: 'flex', alignItems: 'center', gap: '8px', fontSize: '12.5px' }}>
                    <input
                      type="checkbox"
                      checked={form.supports_invoice_subtype}
                      onChange={(e) => setForm({ ...form, supports_invoice_subtype: e.target.checked })}
                    />
                    Supports GST / Invoice Subtype
                  </label>
                  <label style={{ display: 'flex', alignItems: 'center', gap: '8px', fontSize: '12.5px' }}>
                    <input
                      type="checkbox"
                      checked={form.is_default_for_new_companies}
                      onChange={(e) => setForm({ ...form, is_default_for_new_companies: e.target.checked })}
                    />
                    Include as default for newly onboarded companies
                  </label>
                  <div>
                    <label style={{ display: 'block', fontSize: '12px', fontWeight: 600, marginBottom: '4px' }}>Default Extraction Template Type (optional)</label>
                    <input
                      type="text"
                      placeholder="e.g. gst_invoice or leave empty for neutral OCR"
                      value={form.extraction_template_type}
                      onChange={(e) => setForm({ ...form, extraction_template_type: e.target.value })}
                      style={{ width: '100%', padding: '8px 10px', borderRadius: '6px', border: '1px solid #cbd5e1', boxSizing: 'border-box' }}
                    />
                  </div>
                </>
              )}
              <div style={{ display: 'flex', justifyContent: 'flex-end', gap: '8px', marginTop: '6px' }}>
                <button type="button" onClick={() => setModalOpen(false)} style={{ padding: '7px 14px', borderRadius: '6px', border: '1px solid #cbd5e1', backgroundColor: '#fff', cursor: 'pointer' }}>Cancel</button>
                <button type="submit" disabled={saving} style={{ padding: '7px 16px', borderRadius: '6px', border: 'none', backgroundColor: '#ef233c', color: '#fff', fontWeight: 600, cursor: 'pointer' }}>
                  {saving ? 'Saving...' : 'Save'}
                </button>
              </div>
            </form>
          </div>
        </div>
      )}
    </div>
  );
}
