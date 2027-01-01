/** Applied state from policy_current: true is Applied, false is Not current, null or absent is Unknown. applied_etag is never used to infer it. */
export function appliedLabel(policyCurrent) {
  if (policyCurrent === true) return 'Applied';
  if (policyCurrent === false) return 'Not current';
  return 'Unknown';
}
