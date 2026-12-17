/**
 * Returns a countdown warning for active documents within the last 10 days of retention.
 */
export function getRetentionWarning(doc) {
  if (!doc || (doc.storage_status && doc.storage_status !== 'active')) {
    return null;
  }
  const rem = doc.retention_days_remaining;
  if (rem === null || rem === undefined || rem > 10) {
    return null;
  }
  if (rem <= 0) {
    return {
      text: 'This will be automatically deleted today',
      urgent: true,
    };
  }
  return {
    text: `This will be automatically deleted in ${rem} ${rem === 1 ? 'day' : 'days'}`,
    urgent: rem <= 3,
  };
}
